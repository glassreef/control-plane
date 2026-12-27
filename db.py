"""Multi-tenant Postgres (Neon) store with Row-Level Security (`tenant_id`) + `pgvector` 3-Tier Memory.

Tables (all protected by ENABLE + FORCE ROW LEVEL SECURITY on `tenant_id`):
1. `tenant_state`    — durable tenant JSONB state (boards, crons, skills, rooms, sessions, curator)
2. `memory_entries`  — 3-tier shared memory (`facts`, `logbook`, `lessons`) with `private | project | org`
                       visibility, 768-dim `pgvector` embeddings, and Postgres FTS hybrid recall
3. `session_events`  — durable append-only event log for WS catch-up replay & offline Proof Engine export
"""

from __future__ import annotations

import json
import os
import queue
import secrets
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from google import genai
from google.genai import types as genai_types
from psycopg.rows import dict_row

DEFAULT_TENANT_ID = os.getenv("GLASSREEF_DEFAULT_TENANT_ID", "reef-default")
EMBED_MODEL = os.getenv("GLASSREEF_EMBED_MODEL", "gemini-embedding-001")
EMBED_DIM = 768


def get_database_url() -> str:
    """Owner/migration Postgres connection URL (used by `init_db()`)."""
    return os.getenv("DATABASE_URL", "").strip()


def has_dedicated_runtime_db_url() -> bool:
    """Return True when a dedicated non-owner `NOBYPASSRLS` runtime URL is configured."""
    return bool(os.getenv("GLASSREEF_DB_RUNTIME_URL", "").strip())


def get_runtime_database_url() -> str:
    """Runtime Postgres connection URL: prefers `GLASSREEF_DB_RUNTIME_URL`, falls back to `DATABASE_URL`."""
    return os.getenv("GLASSREEF_DB_RUNTIME_URL", "").strip() or get_database_url()


def is_postgres_enabled() -> bool:
    return bool(get_runtime_database_url())


def _embed_text(text: str) -> list[float] | None:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key or not text.strip():
        return None
    try:
        client = genai.Client(api_key=api_key)
        resp = client.models.embed_content(
            model=EMBED_MODEL,
            contents=text[:2000],
            config=genai_types.EmbedContentConfig(output_dimensionality=EMBED_DIM),
        )
        embs = getattr(resp, "embeddings", None) or []
        if embs and getattr(embs[0], "values", None):
            return list(embs[0].values)
    except Exception:
        return None
    return None


def _vec_literal(vec: list[float] | None) -> str | None:
    if not vec:
        return None
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


_PG_POOL_LOCK = threading.Lock()
_PG_POOL_URL: str = ""
_PG_POOL: queue.LifoQueue[tuple[psycopg.Connection[Any], float]] = queue.LifoQueue(maxsize=12)


def _checkout_pg_conn() -> psycopg.Connection[Any]:
    global _PG_POOL_URL
    url = get_runtime_database_url()
    if not url:
        raise RuntimeError("DATABASE_URL / GLASSREEF_DB_RUNTIME_URL is not configured")
    with _PG_POOL_LOCK:
        if _PG_POOL_URL != url:
            while not _PG_POOL.empty():
                try:
                    old_conn, _ = _PG_POOL.get_nowait()
                    old_conn.close()
                except Exception:
                    pass
            _PG_POOL_URL = url

    now = time.monotonic()
    while True:
        try:
            conn, last_used = _PG_POOL.get_nowait()
        except queue.Empty:
            break
        if conn.closed or conn.broken:
            continue
        if (now - last_used) > 20.0:
            try:
                conn.execute("SELECT 1")
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                continue
        return conn

    return psycopg.connect(url, autocommit=True, row_factory=dict_row)


def _return_pg_conn(conn: psycopg.Connection[Any]) -> None:
    if conn.closed or conn.broken:
        return
    try:
        _PG_POOL.put_nowait((conn, time.monotonic()))
    except queue.Full:
        try:
            conn.close()
        except Exception:
            pass


@contextmanager
def raw_pg_conn() -> Iterator[psycopg.Connection[Any]]:
    """Checkout a pooled autocommit Postgres connection (non-RLS global tables only)."""
    conn = _checkout_pg_conn()
    try:
        yield conn
    except psycopg.OperationalError:
        try:
            conn.close()
        except Exception:
            pass
        raise
    else:
        _return_pg_conn(conn)


@contextmanager
def tenant_conn(tenant_id: str = DEFAULT_TENANT_ID) -> Iterator[psycopg.Connection[Any]]:
    """Checkout a pooled Postgres connection inside an RLS-enforced transaction (`reef_tenant_rls` NOBYPASSRLS).

    When `GLASSREEF_DB_RUNTIME_URL` is configured, the connection is already authenticated
    as a dedicated `NOBYPASSRLS` runtime login role (inheriting `reef_tenant_rls` grants),
    so `SET LOCAL ROLE` is skipped and only `app.current_tenant_id` is bound.
    When falling back to owner `DATABASE_URL`, `SET LOCAL ROLE reef_tenant_rls` drops
    owner/BYPASSRLS privileges for the duration of the transaction.
    """
    conn = _checkout_pg_conn()
    try:
        with conn.transaction():
            with conn.cursor() as cur:
                if not has_dedicated_runtime_db_url():
                    cur.execute("SET LOCAL ROLE reef_tenant_rls")
                cur.execute("SELECT set_config('app.current_tenant_id', %s, true)", (tenant_id,))
            yield conn
    except psycopg.OperationalError:
        try:
            conn.close()
        except Exception:
            pass
        raise
    else:
        _return_pg_conn(conn)


def init_db() -> bool:
    url = get_database_url()
    if not url:
        return False

    with psycopg.connect(url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS tenant_state (
                    tenant_id TEXT PRIMARY KEY,
                    state JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                """
            )

            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS memory_entries (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    profile_name TEXT NOT NULL,
                    tier TEXT NOT NULL CHECK (tier IN ('facts', 'logbook', 'lessons')),
                    visibility TEXT NOT NULL DEFAULT 'org' CHECK (visibility IN ('private', 'project', 'org')),
                    content TEXT NOT NULL,
                    embedding vector({EMBED_DIM}),
                    fts tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_memory_tenant_tier ON memory_entries (tenant_id, tier);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_memory_fts ON memory_entries USING GIN (fts);")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS session_events (
                    id BIGSERIAL PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    profile_name TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_session_events_lookup ON session_events (tenant_id, session_id, id);")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS connector_tokens (
                    tenant_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    connection_id TEXT NOT NULL,
                    account_label TEXT NOT NULL DEFAULT '',
                    granted_scopes JSONB NOT NULL DEFAULT '[]'::jsonb,
                    access_token_enc TEXT NOT NULL,
                    refresh_token_enc TEXT,
                    token_preview TEXT NOT NULL DEFAULT '',
                    expires_at TIMESTAMPTZ,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (tenant_id, provider)
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_connector_tokens_conn_id ON connector_tokens (tenant_id, connection_id);")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    id BIGSERIAL PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    tenant_id TEXT NOT NULL,
                    dept_id TEXT NOT NULL DEFAULT 'default',
                    occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    actor_type TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    sponsor_sub TEXT,
                    event_type TEXT NOT NULL,
                    target TEXT NOT NULL,
                    risk_tier TEXT NOT NULL DEFAULT 'read',
                    decision TEXT NOT NULL DEFAULT 'allow',
                    approval_jti TEXT,
                    trace_id TEXT,
                    span_id TEXT,
                    session_id TEXT,
                    card_id TEXT,
                    model TEXT,
                    tokens_in INTEGER,
                    tokens_out INTEGER,
                    estimated_usd DOUBLE PRECISION,
                    latency_ms INTEGER,
                    artifact_uri TEXT,
                    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                    prev_hash TEXT NOT NULL DEFAULT 'GENESIS',
                    event_hash TEXT NOT NULL
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_events_tenant_time ON audit_events (tenant_id, occurred_at DESC);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_events_card ON audit_events (tenant_id, card_id) WHERE card_id IS NOT NULL;")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_events_trace ON audit_events (tenant_id, trace_id) WHERE trace_id IS NOT NULL;")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS federation_peers (
                    peer_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    peer_tenant_id TEXT NOT NULL,
                    peer_name TEXT NOT NULL,
                    scopes JSONB NOT NULL DEFAULT '[]'::jsonb,
                    webhook_secret TEXT NOT NULL,
                    agent_card_url TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    UNIQUE (tenant_id, peer_tenant_id)
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_federation_peers_tenant ON federation_peers (tenant_id, status);")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS peering_invites (
                    invite_id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL UNIQUE,
                    inviter_tenant_id TEXT NOT NULL,
                    inviter_name TEXT NOT NULL,
                    scopes JSONB NOT NULL DEFAULT '[]'::jsonb,
                    agent_card_url TEXT NOT NULL DEFAULT '',
                    expires_at TIMESTAMPTZ NOT NULL,
                    accepted_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                """
            )

            # Normalized relational RLS tables for high-write entities (Gap #2)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS kanban_tasks (
                    tenant_id TEXT NOT NULL,
                    board_slug TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'backlog',
                    assignee TEXT NOT NULL DEFAULT 'reef',
                    priority TEXT NOT NULL DEFAULT 'medium',
                    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
                    qa_verdict JSONB NOT NULL DEFAULT '{}'::jsonb,
                    comments JSONB NOT NULL DEFAULT '[]'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (tenant_id, board_slug, task_id)
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_kanban_tasks_status ON kanban_tasks (tenant_id, board_slug, status);")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS kanban_dispatch_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    board_slug TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    job_kind TEXT NOT NULL DEFAULT 'kanban_card',
                    assigned_profile TEXT NOT NULL DEFAULT 'factory-runner',
                    sponsor_sub TEXT,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    lease_until TIMESTAMPTZ,
                    last_error TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    started_at TIMESTAMPTZ,
                    finished_at TIMESTAMPTZ
                );
                """
            )
            cur.execute(
                "ALTER TABLE kanban_dispatch_jobs ADD COLUMN IF NOT EXISTS job_kind TEXT NOT NULL DEFAULT 'kanban_card';"
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_kanban_dispatch_active_card
                ON kanban_dispatch_jobs (tenant_id, board_slug, UPPER(task_id))
                WHERE status IN ('queued', 'running');
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_kanban_dispatch_status_lease ON kanban_dispatch_jobs (tenant_id, status, lease_until);"
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id BIGSERIAL PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    profile_name TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    UNIQUE (tenant_id, session_id, message_id)
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages (tenant_id, session_id, id);")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS room_events (
                    id BIGSERIAL PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    event_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    actor JSONB NOT NULL DEFAULT '{}'::jsonb,
                    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    UNIQUE (tenant_id, room_id, event_id)
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_room_events_room ON room_events (tenant_id, room_id, seq);")

            # Global non-RLS table for short-lived OAuth/PKCE state & single-use WS ticket nonces (M4, M9)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS oauth_pending_states (
                    flow_kind TEXT NOT NULL,
                    state_key TEXT NOT NULL,
                    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                    expires_at TIMESTAMPTZ NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (flow_kind, state_key)
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_oauth_pending_states_expires ON oauth_pending_states (expires_at);")

            # Create non-BYPASSRLS runtime role so Postgres physically enforces RLS
            # even when the connection pool logs in as neondb_owner.
            cur.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'reef_tenant_rls') THEN
                        CREATE ROLE reef_tenant_rls NOLOGIN NOBYPASSRLS;
                    END IF;
                END $$;
                """
            )
            cur.execute("GRANT USAGE ON SCHEMA public TO reef_tenant_rls;")
            cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO reef_tenant_rls;")
            cur.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO reef_tenant_rls;")
            cur.execute("GRANT reef_tenant_rls TO CURRENT_USER;")

            # Enforce Postgres Row-Level Security on all 10 tenant-scoped tables
            for tbl in (
                "tenant_state",
                "memory_entries",
                "session_events",
                "connector_tokens",
                "audit_events",
                "federation_peers",
                "kanban_tasks",
                "kanban_dispatch_jobs",
                "chat_messages",
                "room_events",
            ):
                cur.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY;")
                cur.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY;")
                cur.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {tbl};")
                cur.execute(
                    f"""
                    CREATE POLICY tenant_isolation ON {tbl}
                    USING (tenant_id = current_setting('app.current_tenant_id', true))
                    WITH CHECK (tenant_id = current_setting('app.current_tenant_id', true));
                    """
                )

            # Narrow SECURITY DEFINER helper so a NOBYPASSRLS runtime login role
            # can enumerate active tenant IDs for the internal routine ticker without
            # holding BYPASSRLS or reading tenant_state payloads.
            cur.execute(
                """
                CREATE OR REPLACE FUNCTION list_active_tenant_ids()
                RETURNS TABLE(tenant_id TEXT)
                LANGUAGE sql
                SECURITY DEFINER
                SET search_path = public, pg_temp
                AS $$
                    SELECT DISTINCT ts.tenant_id
                    FROM public.tenant_state ts
                    ORDER BY ts.tenant_id;
                $$;
                """
            )
            cur.execute("REVOKE ALL ON FUNCTION list_active_tenant_ids() FROM PUBLIC;")
            cur.execute("GRANT EXECUTE ON FUNCTION list_active_tenant_ids() TO reef_tenant_rls;")
    return True


def load_tenant_state_pg(tenant_id: str = DEFAULT_TENANT_ID) -> dict[str, Any] | None:
    if not is_postgres_enabled():
        return None
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM tenant_state WHERE tenant_id = %s", (tenant_id,))
            row = cur.fetchone()
            return dict(row["state"]) if row else None


from collections import OrderedDict


class StateConflictError(RuntimeError):
    """Raised when optimistic concurrency check on state_rev fails (R3)."""


_LAST_SYNCED_DIGESTS: OrderedDict[str, OrderedDict[str, str]] = OrderedDict()
_MAX_SYNCED_TENANTS = 256
_MAX_SYNCED_KEYS_PER_TENANT = 5000


def _get_tenant_sync_cache(tenant_id: str) -> OrderedDict[str, str]:
    cache = _LAST_SYNCED_DIGESTS.get(tenant_id)
    if cache is None:
        cache = OrderedDict()
        _LAST_SYNCED_DIGESTS[tenant_id] = cache
        while len(_LAST_SYNCED_DIGESTS) > _MAX_SYNCED_TENANTS:
            _LAST_SYNCED_DIGESTS.popitem(last=False)
    else:
        _LAST_SYNCED_DIGESTS.move_to_end(tenant_id)
    return cache


def _mark_synced_key(cache: OrderedDict[str, str], key: str, val: str = "1") -> None:
    cache[key] = val
    cache.move_to_end(key)
    while len(cache) > _MAX_SYNCED_KEYS_PER_TENANT:
        cache.popitem(last=False)


def save_tenant_state_pg(
    state: dict[str, Any],
    tenant_id: str = DEFAULT_TENANT_ID,
    *,
    expected_rev: int | None = None,
) -> None:
    if not is_postgres_enabled():
        return
    synced = _get_tenant_sync_cache(tenant_id)
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            state_json = json.dumps(state)
            if expected_rev is not None and expected_rev > 0:
                cur.execute(
                    """
                    UPDATE tenant_state
                    SET state = %s::jsonb, updated_at = now()
                    WHERE tenant_id = %s
                      AND COALESCE((state->>'state_rev')::int, 0) = %s
                    """,
                    (state_json, tenant_id, int(expected_rev)),
                )
                if (cur.rowcount or 0) == 0:
                    cur.execute("SELECT (state->>'state_rev')::int AS rev FROM tenant_state WHERE tenant_id = %s", (tenant_id,))
                    existing = cur.fetchone()
                    if existing is not None:
                        raise StateConflictError(
                            f"Concurrent state update for tenant '{tenant_id}' (expected rev {expected_rev}, found {existing['rev']})"
                        )
                    cur.execute(
                        """
                        INSERT INTO tenant_state (tenant_id, state, updated_at)
                        VALUES (%s, %s::jsonb, now())
                        ON CONFLICT (tenant_id)
                        DO UPDATE SET state = EXCLUDED.state, updated_at = now()
                        """,
                        (tenant_id, state_json),
                    )
            else:
                cur.execute(
                    """
                    INSERT INTO tenant_state (tenant_id, state, updated_at)
                    VALUES (%s, %s::jsonb, now())
                    ON CONFLICT (tenant_id)
                    DO UPDATE SET state = EXCLUDED.state, updated_at = now()
                    """,
                    (tenant_id, state_json),
                )
            # N2: Always upsert kanban_tasks with SQL IS DISTINCT FROM guard (multi-instance safe)
            for bslug, board in (state.get("boards") or {}).items():
                if not isinstance(board, dict):
                    continue
                for t in board.get("tasks") or []:
                    if not isinstance(t, dict) or not t.get("id"):
                        continue
                    cur.execute(
                        """
                        INSERT INTO kanban_tasks (
                            tenant_id, board_slug, task_id, title, body, status, assignee, priority,
                            evidence, qa_verdict, comments, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, now())
                        ON CONFLICT (tenant_id, board_slug, task_id) DO UPDATE SET
                            title = EXCLUDED.title,
                            body = EXCLUDED.body,
                            status = EXCLUDED.status,
                            assignee = EXCLUDED.assignee,
                            priority = EXCLUDED.priority,
                            evidence = EXCLUDED.evidence,
                            qa_verdict = EXCLUDED.qa_verdict,
                            comments = EXCLUDED.comments,
                            updated_at = now()
                        WHERE kanban_tasks.title IS DISTINCT FROM EXCLUDED.title
                           OR kanban_tasks.body IS DISTINCT FROM EXCLUDED.body
                           OR kanban_tasks.status IS DISTINCT FROM EXCLUDED.status
                           OR kanban_tasks.assignee IS DISTINCT FROM EXCLUDED.assignee
                           OR kanban_tasks.priority IS DISTINCT FROM EXCLUDED.priority
                           OR kanban_tasks.evidence IS DISTINCT FROM EXCLUDED.evidence
                           OR kanban_tasks.qa_verdict IS DISTINCT FROM EXCLUDED.qa_verdict
                           OR kanban_tasks.comments IS DISTINCT FROM EXCLUDED.comments
                        """,
                        (
                            tenant_id,
                            str(bslug),
                            str(t["id"]),
                            str(t.get("title") or ""),
                            str(t.get("body") or ""),
                            str(t.get("status") or "todo"),
                            str(t.get("assignee") or "reef"),
                            str(t.get("priority") or "medium"),
                            json.dumps(t.get("evidence") or {}),
                            json.dumps(t.get("qa_verdict") or {}),
                            json.dumps(t.get("comments") or []),
                        ),
                    )
            for sid, sess in (state.get("sessions") or {}).items():
                if not isinstance(sess, dict):
                    continue
                prof = str(sess.get("profile") or "reef")
                for idx, m in enumerate(sess.get("messages") or []):
                    if not isinstance(m, dict):
                        continue
                    mid = str(m.get("id") or f"{sid}-{idx}")
                    cache_key = f"msg:{sid}:{mid}"
                    if cache_key in synced:
                        continue
                    cur.execute(
                        """
                        INSERT INTO chat_messages (tenant_id, session_id, profile_name, message_id, role, content)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (tenant_id, session_id, message_id) DO NOTHING
                        """,
                        (tenant_id, str(sid), prof, mid, str(m.get("role") or "user"), str(m.get("content") or "")),
                    )
                    _mark_synced_key(synced, cache_key)
            for rid, evs in (state.get("room_events") or {}).items():
                if not isinstance(evs, list):
                    continue
                for idx, ev in enumerate(evs):
                    if not isinstance(ev, dict):
                        continue
                    eid = str(ev.get("event_id") or ev.get("id") or f"{rid}-{idx}")
                    cache_key = f"room:{rid}:{eid}"
                    if cache_key in synced:
                        continue
                    cur.execute(
                        """
                        INSERT INTO room_events (tenant_id, room_id, seq, event_id, kind, actor, payload)
                        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                        ON CONFLICT (tenant_id, room_id, event_id) DO NOTHING
                        """,
                        (
                            tenant_id,
                            str(rid),
                            int(ev.get("seq") or (idx + 1)),
                            eid,
                            str(ev.get("kind") or "agent_message"),
                            json.dumps(ev.get("actor") or {}),
                            json.dumps(ev.get("payload") or {}),
                        ),
                    )
                    _mark_synced_key(synced, cache_key)


def get_relational_db_stats(tenant_id: str = DEFAULT_TENANT_ID) -> dict[str, Any]:
    if not is_postgres_enabled():
        return {"postgres_enabled": False, "rls_tables": 0, "counts": {}}
    tables = (
        "tenant_state",
        "kanban_tasks",
        "chat_messages",
        "room_events",
        "memory_entries",
        "session_events",
        "connector_tokens",
        "audit_events",
        "federation_peers",
    )
    counts: dict[str, int] = {}
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            for tbl in tables:
                cur.execute(f"SELECT COUNT(*) AS c FROM {tbl}")
                row = cur.fetchone()
                counts[tbl] = int(row["c"]) if row else 0
    return {"postgres_enabled": True, "tenant_id": tenant_id, "rls_tables": len(tables), "counts": counts}


def delete_kanban_task_pg(
    tenant_id: str,
    task_id: str,
    board_slug: str | None = None,
) -> int:
    if not is_postgres_enabled():
        return 0
    try:
        with tenant_conn(tenant_id) as conn:
            with conn.cursor() as cur:
                if board_slug:
                    cur.execute(
                        "DELETE FROM kanban_tasks WHERE UPPER(task_id) = UPPER(%s) AND board_slug = %s",
                        (task_id, board_slug),
                    )
                else:
                    cur.execute(
                        "DELETE FROM kanban_tasks WHERE UPPER(task_id) = UPPER(%s)",
                        (task_id,),
                    )
                return cur.rowcount or 0
    except Exception:
        return 0


def list_kanban_tasks_pg(tenant_id: str = DEFAULT_TENANT_ID, board_slug: str | None = None) -> list[dict[str, Any]]:
    if not is_postgres_enabled():
        return []
    try:
        with tenant_conn(tenant_id) as conn:
            with conn.cursor() as cur:
                if board_slug:
                    cur.execute(
                        "SELECT * FROM kanban_tasks WHERE board_slug = %s ORDER BY task_id ASC",
                        (board_slug,),
                    )
                else:
                    cur.execute("SELECT * FROM kanban_tasks ORDER BY board_slug ASC, task_id ASC")
                out: list[dict[str, Any]] = []
                for r in cur.fetchall():
                    out.append(
                        {
                            "id": r["task_id"],
                            "board_slug": r["board_slug"],
                            "title": r["title"],
                            "body": r["body"],
                            "status": r["status"],
                            "assignee": r["assignee"],
                            "priority": r["priority"],
                            "evidence": r["evidence"] if isinstance(r["evidence"], dict) else {},
                            "qa_verdict": r["qa_verdict"] if isinstance(r["qa_verdict"], dict) else {},
                            "comments": r["comments"] if isinstance(r["comments"], list) else [],
                            "updated_at": int(r["updated_at"].timestamp() * 1000) if hasattr(r["updated_at"], "timestamp") else 0,
                        }
                    )
                return out
    except Exception:
        return []


def upsert_kanban_task_pg(tenant_id: str, board_slug: str, task: dict[str, Any]) -> None:
    if not is_postgres_enabled() or not task.get("id"):
        return
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO kanban_tasks (
                    tenant_id, board_slug, task_id, title, body, status, assignee, priority,
                    evidence, qa_verdict, comments, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, now())
                ON CONFLICT (tenant_id, board_slug, task_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    body = EXCLUDED.body,
                    status = EXCLUDED.status,
                    assignee = EXCLUDED.assignee,
                    priority = EXCLUDED.priority,
                    evidence = EXCLUDED.evidence,
                    qa_verdict = EXCLUDED.qa_verdict,
                    comments = EXCLUDED.comments,
                    updated_at = now()
                """,
                (
                    tenant_id,
                    str(board_slug),
                    str(task["id"]),
                    str(task.get("title") or ""),
                    str(task.get("body") or ""),
                    str(task.get("status") or "backlog"),
                    str(task.get("assignee") or "reef"),
                    str(task.get("priority") or "medium"),
                    json.dumps(task.get("evidence") or {}),
                    json.dumps(task.get("qa_verdict") or {}),
                    json.dumps(task.get("comments") or []),
                ),
            )


def list_chat_messages_pg(tenant_id: str = DEFAULT_TENANT_ID, session_id: str = "") -> list[dict[str, Any]]:
    if not is_postgres_enabled() or not session_id:
        return []
    try:
        with tenant_conn(tenant_id) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT message_id, role, content, created_at FROM chat_messages WHERE session_id = %s ORDER BY id ASC",
                    (session_id,),
                )
                out: list[dict[str, Any]] = []
                for r in cur.fetchall():
                    out.append(
                        {
                            "id": r["message_id"],
                            "role": r["role"],
                            "content": r["content"],
                            "created_at": int(r["created_at"].timestamp() * 1000) if hasattr(r["created_at"], "timestamp") else 0,
                        }
                    )
                return out
    except Exception:
        return []


def append_chat_message_pg(tenant_id: str, session_id: str, profile_name: str, msg: dict[str, Any]) -> None:
    if not is_postgres_enabled():
        return
    mid = str(msg.get("id") or f"{session_id}-{int(msg.get('created_at') or 0)}")
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO chat_messages (tenant_id, session_id, profile_name, message_id, role, content)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, session_id, message_id) DO NOTHING
                """,
                (tenant_id, str(session_id), str(profile_name), mid, str(msg.get("role") or "user"), str(msg.get("content") or "")),
            )


def list_room_events_pg(tenant_id: str = DEFAULT_TENANT_ID, room_id: str = "", since_seq: int = 0) -> list[dict[str, Any]]:
    if not is_postgres_enabled() or not room_id:
        return []
    try:
        with tenant_conn(tenant_id) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT room_id, seq, event_id, kind, actor, payload, created_at FROM room_events WHERE room_id = %s AND seq > %s ORDER BY seq ASC",
                    (room_id, int(since_seq)),
                )
                out: list[dict[str, Any]] = []
                for r in cur.fetchall():
                    out.append(
                        {
                            "room_id": r["room_id"],
                            "seq": int(r["seq"]),
                            "event_id": r["event_id"],
                            "kind": r["kind"],
                            "actor": r["actor"] if isinstance(r["actor"], dict) else {},
                            "payload": r["payload"] if isinstance(r["payload"], dict) else {},
                            "created_at": int(r["created_at"].timestamp() * 1000) if hasattr(r["created_at"], "timestamp") else 0,
                        }
                    )
                return out
    except Exception:
        return []


def seed_initial_memories(tenant_id: str) -> None:
    if not tenant_id or not str(tenant_id).strip():
        raise ValueError("tenant_id is required")
    if not is_postgres_enabled():
        return
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) AS cnt FROM memory_entries")
            row = cur.fetchone()
            if row and row["cnt"] > 0:
                return

    defaults = [
        ("reef", "facts", "org", "GlassReef Control Plane enforces strict tenant_id Row-Level Security in Postgres and routes all external OAuth tools through agentgateway.dev + reef-connect."),
        ("factory-architect", "facts", "org", "Cards with >3 acceptance areas show 2.4x higher QA bounce-back rate and should be split at staging."),
        ("factory-qa", "lessons", "org", "Always verify both SAFETY (data loss, tenant leak, security) and LIVENESS (stalls, UX regressions) with deterministic evidence before issuing PASS."),
        ("reef", "lessons", "org", "Gate risky production promotions and agent-created cron schedules behind explicit human tool.approval popups."),
    ]
    for prof, tier, vis, content in defaults:
        add_memory_entry(prof, tier, content, visibility=vis, tenant_id=tenant_id)


def add_memory_entry(
    profile_name: str,
    tier: str,
    content: str,
    visibility: str = "org",
    *,
    tenant_id: str,
) -> dict[str, Any]:
    if not tenant_id or not str(tenant_id).strip():
        raise ValueError("tenant_id is required")
    entry_id = f"mem-{secrets.token_hex(6)}"
    tier_clean = tier if tier in {"facts", "logbook", "lessons"} else "lessons"
    vis_clean = visibility if visibility in {"private", "project", "org"} else "org"

    if not is_postgres_enabled():
        return {"id": entry_id, "profile_name": profile_name, "tier": tier_clean, "visibility": vis_clean, "content": content}

    vec = _vec_literal(_embed_text(content))
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO memory_entries (id, tenant_id, profile_name, tier, visibility, content, embedding)
                VALUES (%s, %s, %s, %s, %s, %s, %s::vector)
                RETURNING id, profile_name, tier, visibility, content, created_at::text
                """,
                (entry_id, tenant_id, profile_name, tier_clean, vis_clean, content, vec),
            )
            row = cur.fetchone()
            return dict(row) if row else {"id": entry_id, "content": content}


def list_memories(
    tenant_id: str,
    tier: str | None = None,
    profile_name: str | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    if not tenant_id or not str(tenant_id).strip():
        raise ValueError("tenant_id is required")
    if not is_postgres_enabled():
        return []
    clauses = ["1=1"]
    params: list[Any] = []
    if tier:
        clauses.append("tier = %s")
        params.append(tier)
    if profile_name:
        clauses.append("(profile_name = %s OR visibility IN ('project', 'org'))")
        params.append(profile_name)
    params.append(limit)
    sql = f"""
        SELECT id, profile_name, tier, visibility, content, created_at::text
        FROM memory_entries
        WHERE {' AND '.join(clauses)}
        ORDER BY created_at DESC
        LIMIT %s
    """
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


def search_memories(
    query: str,
    tenant_id: str,
    profile_name: str | None = None,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Hybrid pgvector cosine similarity + Postgres FTS recall under strict tenant_id RLS."""
    if not tenant_id or not str(tenant_id).strip():
        raise ValueError("tenant_id is required")
    if not is_postgres_enabled() or not query.strip():
        return []

    q_vec = _vec_literal(_embed_text(query))
    scope_clause = "(profile_name = %s OR visibility IN ('project', 'org'))" if profile_name else "TRUE"

    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            if q_vec:
                params: list[Any] = [q_vec, query]
                if profile_name:
                    params.append(profile_name)
                params.append(limit)
                cur.execute(
                    f"""
                    SELECT id, profile_name, tier, visibility, content, created_at::text,
                           (COALESCE(1.0 - (embedding <=> %s::vector), 0.0) * 0.7
                            + COALESCE(ts_rank(fts, plainto_tsquery('english', %s)), 0.0) * 0.3) AS score
                    FROM memory_entries
                    WHERE {scope_clause}
                    ORDER BY score DESC, created_at DESC
                    LIMIT %s
                    """,
                    params,
                )
            else:
                params = [query]
                if profile_name:
                    params.append(profile_name)
                params.append(limit)
                cur.execute(
                    f"""
                    SELECT id, profile_name, tier, visibility, content, created_at::text,
                           COALESCE(ts_rank(fts, plainto_tsquery('english', %s)), 0.0) AS score
                    FROM memory_entries
                    WHERE {scope_clause}
                    ORDER BY score DESC, created_at DESC
                    LIMIT %s
                    """,
                    params,
                )
            return [dict(r) for r in cur.fetchall()]


def append_session_event(
    session_id: str,
    profile_name: str,
    event_type: str,
    payload: dict[str, Any],
    *,
    tenant_id: str,
) -> None:
    if not tenant_id or not str(tenant_id).strip():
        raise ValueError("tenant_id is required")
    if not is_postgres_enabled():
        return
    try:
        with tenant_conn(tenant_id) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO session_events (tenant_id, session_id, profile_name, event_type, payload)
                    VALUES (%s, %s, %s, %s, %s::jsonb)
                    """,
                    (tenant_id, session_id, profile_name, event_type, json.dumps(payload)),
                )
    except Exception:
        pass


# --- Encrypted Per-Tenant Connector Token Vault (RLS-enforced) ---


def upsert_connector_token(
    *,
    tenant_id: str,
    provider: str,
    access_token: str,
    refresh_token: str | None = None,
    account_label: str = "",
    granted_scopes: list[str] | None = None,
    connection_id: str | None = None,
) -> dict[str, Any]:
    from vault import encrypt_secret, mask_token

    conn_id = connection_id or f"conn-{provider}-{secrets.token_hex(4)}"
    scopes = granted_scopes or ["read", "write"]
    access_enc = encrypt_secret(access_token)
    refresh_enc = encrypt_secret(refresh_token) if refresh_token else None
    preview = mask_token(access_token)

    if not is_postgres_enabled():
        return {
            "provider": provider,
            "connectionId": conn_id,
            "accountLabel": account_label,
            "grantedScopes": scopes,
            "tokenPreview": preview,
            "encrypted": True,
            "storage": "memory-fernet",
        }

    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO connector_tokens (
                    tenant_id, provider, connection_id, account_label, granted_scopes,
                    access_token_enc, refresh_token_enc, token_preview, updated_at
                )
                VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, now())
                ON CONFLICT (tenant_id, provider)
                DO UPDATE SET
                    connection_id = EXCLUDED.connection_id,
                    account_label = EXCLUDED.account_label,
                    granted_scopes = EXCLUDED.granted_scopes,
                    access_token_enc = EXCLUDED.access_token_enc,
                    refresh_token_enc = EXCLUDED.refresh_token_enc,
                    token_preview = EXCLUDED.token_preview,
                    updated_at = now()
                RETURNING provider, connection_id, account_label, granted_scopes, token_preview, updated_at
                """,
                (
                    tenant_id,
                    provider,
                    conn_id,
                    account_label,
                    json.dumps(scopes),
                    access_enc,
                    refresh_enc,
                    preview,
                ),
            )
            row = dict(cur.fetchone())
    return {
        "provider": row["provider"],
        "connectionId": row["connection_id"],
        "accountLabel": row["account_label"],
        "grantedScopes": row["granted_scopes"] or [],
        "tokenPreview": row["token_preview"],
        "lastRefreshedAt": row["updated_at"].isoformat() if row.get("updated_at") else None,
        "encrypted": True,
        "storage": "neon-postgres-rls-fernet",
    }


def list_connector_tokens(tenant_id: str = DEFAULT_TENANT_ID) -> dict[str, dict[str, Any]]:
    if not is_postgres_enabled():
        return {}
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT provider, connection_id, account_label, granted_scopes, token_preview, updated_at
                FROM connector_tokens
                ORDER BY provider ASC
                """
            )
            rows = cur.fetchall()
    result: dict[str, dict[str, Any]] = {}
    for r in rows:
        result[r["provider"]] = {
            "provider": r["provider"],
            "connectionId": r["connection_id"],
            "accountLabel": r["account_label"],
            "grantedScopes": r["granted_scopes"] or [],
            "tokenPreview": r["token_preview"],
            "lastRefreshedAt": r["updated_at"].isoformat() if r.get("updated_at") else None,
            "encrypted": True,
            "storage": "neon-postgres-rls-fernet",
        }
    return result


def get_connector_token_decrypted(
    provider_or_conn_id: str,
    tenant_id: str = DEFAULT_TENANT_ID,
) -> dict[str, Any] | None:
    if not is_postgres_enabled():
        return None
    from vault import decrypt_secret

    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT provider, connection_id, account_label, granted_scopes,
                       access_token_enc, refresh_token_enc, token_preview, updated_at
                FROM connector_tokens
                WHERE provider = %s OR connection_id = %s
                LIMIT 1
                """,
                (provider_or_conn_id, provider_or_conn_id),
            )
            row = cur.fetchone()
            if not row:
                return None
    return {
        "provider": row["provider"],
        "connectionId": row["connection_id"],
        "accountLabel": row["account_label"],
        "grantedScopes": row["granted_scopes"] or [],
        "accessToken": decrypt_secret(row["access_token_enc"]),
        "refreshToken": decrypt_secret(row["refresh_token_enc"]) if row.get("refresh_token_enc") else None,
        "tokenPreview": row["token_preview"],
        "lastRefreshedAt": row["updated_at"].isoformat() if row.get("updated_at") else None,
    }


def delete_connector_token(provider_or_conn_id: str, tenant_id: str = DEFAULT_TENANT_ID) -> bool:
    if not is_postgres_enabled():
        return False
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM connector_tokens
                WHERE provider = %s OR connection_id = %s
                """,
                (provider_or_conn_id, provider_or_conn_id),
            )
            return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Durable Kanban Dispatch Jobs (Postgres RLS + SKIP LOCKED + Lease Reaper)
# ---------------------------------------------------------------------------

def _serialize_dispatch_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for k in ("lease_until", "created_at", "updated_at", "started_at", "finished_at"):
        if out.get(k) is not None and hasattr(out[k], "isoformat"):
            out[k] = out[k].isoformat()
    return out


def enqueue_dispatch_job_pg(
    *,
    tenant_id: str,
    board_slug: str,
    task_id: str,
    assigned_profile: str,
    sponsor_sub: str | None = None,
    max_attempts: int = 3,
    job_kind: str = "kanban_card",
) -> tuple[dict[str, Any] | None, bool]:
    """Insert a durable `queued` dispatch job unless an active (`queued`/`running`) job already exists.

    Returns `(job_dict, created_new)`.
    """
    if not is_postgres_enabled():
        return None, False
    job_id = f"dj-{secrets.token_hex(6)}"
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO kanban_dispatch_jobs (
                    job_id, tenant_id, board_slug, task_id, job_kind,
                    assigned_profile, sponsor_sub, status, max_attempts
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'queued', %s)
                ON CONFLICT (tenant_id, board_slug, UPPER(task_id))
                WHERE status IN ('queued', 'running')
                DO NOTHING
                RETURNING *
                """,
                (job_id, tenant_id, board_slug, task_id, job_kind, assigned_profile, sponsor_sub, max_attempts),
            )
            row = cur.fetchone()
            if row:
                return _serialize_dispatch_row(row), True
            cur.execute(
                """
                SELECT * FROM kanban_dispatch_jobs
                WHERE tenant_id = %s AND board_slug = %s AND UPPER(task_id) = UPPER(%s)
                  AND status IN ('queued', 'running')
                LIMIT 1
                """,
                (tenant_id, board_slug, task_id),
            )
            existing = cur.fetchone()
            return (_serialize_dispatch_row(existing) if existing else None), False


def claim_dispatch_job_pg(
    *,
    tenant_id: str,
    job_id: str,
    lease_seconds: int = 300,
) -> dict[str, Any] | None:
    """Atomically claim a queued (or expired-lease) dispatch job via `FOR UPDATE SKIP LOCKED`."""
    if not is_postgres_enabled():
        return None
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH target AS (
                    SELECT job_id FROM kanban_dispatch_jobs
                    WHERE job_id = %s
                      AND tenant_id = %s
                      AND (
                          status = 'queued'
                          OR (status = 'running' AND lease_until IS NOT NULL AND lease_until < now())
                      )
                      AND attempts < max_attempts
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE kanban_dispatch_jobs j
                SET status = 'running',
                    attempts = j.attempts + 1,
                    started_at = COALESCE(j.started_at, now()),
                    lease_until = now() + (%s || ' seconds')::interval,
                    updated_at = now()
                FROM target
                WHERE j.job_id = target.job_id
                RETURNING j.*
                """,
                (job_id, tenant_id, int(lease_seconds)),
            )
            row = cur.fetchone()
            return _serialize_dispatch_row(row) if row else None


def heartbeat_dispatch_job_pg(
    *,
    tenant_id: str,
    job_id: str,
    lease_seconds: int = 300,
) -> bool:
    if not is_postgres_enabled():
        return False
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE kanban_dispatch_jobs
                SET lease_until = now() + (%s || ' seconds')::interval,
                    updated_at = now()
                WHERE job_id = %s AND tenant_id = %s AND status = 'running'
                """,
                (int(lease_seconds), job_id, tenant_id),
            )
            return cur.rowcount > 0


def complete_dispatch_job_pg(
    *,
    tenant_id: str,
    job_id: str,
    status: str,
    last_error: str | None = None,
) -> bool:
    if not is_postgres_enabled():
        return False
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE kanban_dispatch_jobs
                SET status = %s,
                    last_error = %s,
                    lease_until = NULL,
                    finished_at = now(),
                    updated_at = now()
                WHERE job_id = %s AND tenant_id = %s
                """,
                (status, last_error, job_id, tenant_id),
            )
            return cur.rowcount > 0


def reclaim_stale_dispatch_jobs_pg(tenant_id: str) -> list[dict[str, Any]]:
    """Reclaim `running` jobs whose lease expired: requeue if attempts < max_attempts, else mark failed."""
    if not is_postgres_enabled():
        return []
    reclaimed: list[dict[str, Any]] = []
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE kanban_dispatch_jobs
                SET status = CASE WHEN attempts < max_attempts THEN 'queued' ELSE 'failed' END,
                    lease_until = NULL,
                    last_error = COALESCE(last_error, 'Lease expired — worker terminated mid-run'),
                    finished_at = CASE WHEN attempts < max_attempts THEN NULL ELSE now() END,
                    updated_at = now()
                WHERE tenant_id = %s
                  AND status = 'running'
                  AND lease_until IS NOT NULL
                  AND lease_until < now()
                RETURNING *
                """,
                (tenant_id,),
            )
            for row in cur.fetchall():
                reclaimed.append(_serialize_dispatch_row(row))
    return reclaimed


def list_dispatch_jobs_pg(tenant_id: str, limit: int = 50) -> list[dict[str, Any]]:
    if not is_postgres_enabled():
        return []
    with tenant_conn(tenant_id) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM kanban_dispatch_jobs
                WHERE tenant_id = %s
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (tenant_id, int(limit)),
            )
            return [_serialize_dispatch_row(r) for r in cur.fetchall()]


def list_all_tenant_ids_pg() -> list[str]:
    """List distinct tenant IDs in `tenant_state` (used by the internal system routine ticker).

    Uses the narrow `list_active_tenant_ids()` SECURITY DEFINER function so a dedicated
    `NOBYPASSRLS` runtime role (`GLASSREEF_DB_RUNTIME_URL`) can enumerate tenant IDs
    without bypassing RLS on `tenant_state` payloads. Falls back to a direct query if the
    helper function has not been migrated yet on an owner connection.
    """
    if not is_postgres_enabled():
        return [DEFAULT_TENANT_ID]
    with raw_pg_conn() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            try:
                cur.execute("SELECT tenant_id FROM list_active_tenant_ids();")
            except psycopg.errors.UndefinedFunction:
                cur.execute("SELECT DISTINCT tenant_id FROM tenant_state ORDER BY tenant_id;")
            rows = cur.fetchall()
            tids = [str(r["tenant_id"]) for r in rows if r.get("tenant_id")]
            return tids or [DEFAULT_TENANT_ID]


# ---------------------------------------------------------------------------
# Ephemeral OAuth/PKCE State & Single-Use Nonce Store (`oauth_pending_states`)
# ---------------------------------------------------------------------------

_EPHEMERAL_LOCK = threading.Lock()
_MEM_EPHEMERAL_STATES: dict[tuple[str, str], tuple[dict[str, Any], float]] = {}


def put_ephemeral_state(
    flow_kind: str,
    state_key: str,
    payload: dict[str, Any],
    ttl_seconds: int = 600,
) -> None:
    """Persist short-lived OAuth/PKCE state in Postgres (with thread-safe in-memory fallback)."""
    fk = (flow_kind or "").strip()
    sk = (state_key or "").strip()
    if not fk or not sk:
        raise ValueError("flow_kind and state_key must be non-empty")
    ttl = max(1, int(ttl_seconds))
    if is_postgres_enabled():
        with raw_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM oauth_pending_states WHERE expires_at <= now()")
                cur.execute(
                    """
                    INSERT INTO oauth_pending_states (flow_kind, state_key, payload, expires_at)
                    VALUES (%s, %s, %s::jsonb, now() + make_interval(secs => %s))
                    ON CONFLICT (flow_kind, state_key)
                    DO UPDATE SET payload = EXCLUDED.payload, expires_at = EXCLUDED.expires_at
                    """,
                    (fk, sk, json.dumps(payload or {}), ttl),
                )
        return
    now = time.time()
    with _EPHEMERAL_LOCK:
        expired = [k for k, (_, exp) in _MEM_EPHEMERAL_STATES.items() if exp <= now]
        for k in expired:
            _MEM_EPHEMERAL_STATES.pop(k, None)
        _MEM_EPHEMERAL_STATES[(fk, sk)] = (dict(payload or {}), now + ttl)


def pop_ephemeral_state(flow_kind: str, state_key: str) -> dict[str, Any] | None:
    """Atomically fetch and delete a live ephemeral state entry (single-use)."""
    fk = (flow_kind or "").strip()
    sk = (state_key or "").strip()
    if not fk or not sk:
        return None
    if is_postgres_enabled():
        with raw_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM oauth_pending_states
                    WHERE flow_kind = %s AND state_key = %s AND expires_at > now()
                    RETURNING payload
                    """,
                    (fk, sk),
                )
                row = cur.fetchone()
                return dict(row["payload"]) if row and isinstance(row.get("payload"), dict) else None
    now = time.time()
    with _EPHEMERAL_LOCK:
        entry = _MEM_EPHEMERAL_STATES.pop((fk, sk), None)
        if not entry:
            return None
        payload, exp = entry
        if exp <= now:
            return None
        return dict(payload)


def claim_single_use_nonce(flow_kind: str, nonce: str, ttl_seconds: int = 180) -> bool:
    """Atomically claim a single-use nonce; returns True on first claim, False on replay."""
    fk = (flow_kind or "").strip()
    nc = (nonce or "").strip()
    if not fk or not nc:
        return False
    ttl = max(1, int(ttl_seconds))
    if is_postgres_enabled():
        with raw_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM oauth_pending_states WHERE flow_kind = %s AND expires_at <= now()",
                    (fk,),
                )
                cur.execute(
                    """
                    INSERT INTO oauth_pending_states (flow_kind, state_key, payload, expires_at)
                    VALUES (%s, %s, '{}'::jsonb, now() + make_interval(secs => %s))
                    ON CONFLICT (flow_kind, state_key) DO NOTHING
                    RETURNING state_key
                    """,
                    (fk, nc, ttl),
                )
                return cur.fetchone() is not None
    now = time.time()
    with _EPHEMERAL_LOCK:
        expired = [k for k, (_, exp) in _MEM_EPHEMERAL_STATES.items() if exp <= now]
        for k in expired:
            _MEM_EPHEMERAL_STATES.pop(k, None)
        key = (fk, nc)
        existing = _MEM_EPHEMERAL_STATES.get(key)
        if existing and existing[1] > now:
            return False
        _MEM_EPHEMERAL_STATES[key] = ({}, now + ttl)
        return True
