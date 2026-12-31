"""GlassReef Control Plane (Cloud Run + Python LangGraph + GCS + Streamable HTTP MCP + Google Managed Agents)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
import tomllib
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger("reef.control_plane")

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from audit import (
    export_audit_batch_to_gcs,
    record_audit_event,
)
from auth import (
    build_keycloak_authorize_url,
    build_oidc_end_session_url,
    exchange_keycloak_code,
    exchange_keycloak_password,
    is_oidc_enabled,
    oidc_client_id,
    oidc_issuer,
    refresh_keycloak_token,
    resolve_request_auth,
    verify_mcp_tenant_token,
    verify_oidc_token,
)
from curator_graph import run_curator_graph
from db import (
    add_memory_entry,
    append_session_event,
    claim_single_use_nonce,
    delete_kanban_task_pg,
    init_db,
    is_postgres_enabled,
    list_all_tenant_ids_pg,
    list_chat_messages_pg,
    list_kanban_tasks_pg,
    list_memories,
    list_room_events_pg,
    pop_ephemeral_state,
    put_ephemeral_state,
    search_memories,
    seed_initial_memories,
)
from federation import find_trusted_peer
from dispatch_queue import (
    claim_durable_job,
    complete_durable_job,
    enqueue_and_trigger_dispatch,
    find_due_cron_bucket,
    heartbeat_durable_job,
    list_durable_jobs,
    reclaim_stale_jobs,
    trigger_existing_job,
    verify_dispatch_signature,
)
from langgraph_checkpointer import is_postgres_checkpointing_enabled, list_session_checkpoints
from mcp_oauth_client import (
    register_remote_mcp_server,
    start_remote_mcp_oauth,
)
from otel import bind_incoming_traceparent, format_traceparent, init_otel
from sandbox_jobs import launch_sandbox_job
from vault import get_vault_master_key, validate_vault_key
from gates import evaluate_creation, evaluate_transition
from langgraph_engine import (
    FAST_MODEL,
    MANAGED_AGENT_ID,
    register_kanban_dispatcher,
    resolve_profile_approval_tools,
    resolve_profile_model,
    resolve_profile_tool_policy,
    resume_durable_approval_graph,
    run_fast_langgraph_chat,
    run_managed_agent_turn,
    run_room_supervisor_graph,
    start_durable_approval_graph,
)
from state_store import (
    get_active_sponsor_sub,
    get_active_tenant_id,
    set_active_sponsor_sub,
    set_active_tenant_id,
    store,
)

PUBLIC_BASE_URL = (os.getenv("GLASSREEF_PUBLIC_BASE_URL") or os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")

# Tracks rooms currently being driven by LangGraph Supervisor
_working_rooms: set[str] = set()
# Session-idle auto-Curator debounce timers & tool-call counters (GlassReef creation_nudge_interval pattern)
_session_tool_counts: dict[str, int] = {}
_session_idle_timers: dict[str, asyncio.Task[Any]] = {}
CURATOR_TOOL_THRESHOLD = int(os.getenv("CURATOR_TOOL_THRESHOLD", "3"))
CURATOR_IDLE_SECONDS = int(os.getenv("CURATOR_IDLE_SECONDS", "120"))


def _schedule_idle_curator(session_id: str) -> None:
    if _session_tool_counts.get(session_id, 0) < CURATOR_TOOL_THRESHOLD:
        return
    prev = _session_idle_timers.pop(session_id, None)
    if prev and not prev.done():
        prev.cancel()

    eff_tenant = get_active_tenant_id()

    async def _debounced_run() -> None:
        from state_store import _ACTIVE_TENANT_CTX

        tok = set_active_tenant_id(eff_tenant)
        try:
            await asyncio.sleep(CURATOR_IDLE_SECONDS)
            _session_tool_counts[session_id] = 0
            await run_curator_graph(force=False)
        except asyncio.CancelledError:
            return
        except Exception:
            return
        finally:
            _ACTIVE_TENANT_CTX.reset(tok)

    _session_idle_timers[session_id] = asyncio.create_task(_debounced_run())


def _now_ms() -> int:
    return int(time.time() * 1000)


from mcp_servers import (
    cron_mcp,
    kanban_mcp,
    ops_mcp,
    profiles_mcp,
    register_mcp_card_dispatcher,
    skills_mcp,
)
from routers.blueprints_routes import router as blueprints_router
from routers.commons_routes import router as commons_router
from routers.dmz_routes import router as dmz_router
from routers.connectors_routes import router as connectors_router
from routers.deps import (
    MCP_TOKEN,
    is_human_admin_ctx as _is_human_admin_ctx,
    is_human_ctx as _is_human_ctx,
    request_tenant_id as _request_tenant_id,
    require_tenant_admin as _require_tenant_admin,
    safe_json_body as _safe_json_body,
    verified_actor_label as _verified_actor_label,
)
from routers.federation_routes import register_webhook_dispatcher, router as federation_router
from routers.matrix_routes import router as matrix_router
from routers.ops_routes import router as ops_router
from mcp.server.transport_security import TransportSecuritySettings

# ---------------------------------------------------------------------------
# 2. FastAPI App + Lifespan + MCP Mounting
# ---------------------------------------------------------------------------
def _build_mcp_transport_security() -> TransportSecuritySettings:
    """Enable DNS-rebinding protection on MCP mounts with configured + internal hosts (M5)."""
    import urllib.parse as _up

    allowed: list[str] = [
        "127.0.0.1:*",
        "localhost:*",
        "[::1]:*",
        "testserver",
        "testserver:*",
        "control-plane",
        "control-plane:*",
    ]
    for env_key in ("GLASSREEF_PUBLIC_BASE_URL", "PUBLIC_BASE_URL"):
        raw = os.getenv(env_key, "").strip()
        if raw:
            p = _up.urlsplit(raw)
            if p.netloc:
                allowed.append(p.netloc)
            if p.hostname:
                allowed.append(f"{p.hostname}:*")
    extra = os.getenv("GLASSREEF_ALLOWED_HOSTS", "").strip()
    if extra:
        allowed.extend(h.strip() for h in extra.split(",") if h.strip())
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(dict.fromkeys(allowed)),
    )


_transport_sec = _build_mcp_transport_security()
_kanban_app = kanban_mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    transport_security=_transport_sec,
)
_ops_app = ops_mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    transport_security=_transport_sec,
)
_skills_app = skills_mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    transport_security=_transport_sec,
)
_cron_app = cron_mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    transport_security=_transport_sec,
)
_profiles_app = profiles_mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,
    json_response=True,
    transport_security=_transport_sec,
)


class McpAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if any(path.startswith(p) for p in ("/kanban/", "/ops/", "/skills/", "/cron/", "/profiles/")):
            auth = request.headers.get("authorization", "")
            raw_tok = auth.split(" ", 1)[1].strip() if auth.lower().startswith("bearer ") else ""
            verified_mcp = verify_mcp_tenant_token(raw_tok) if raw_tok else None
            if verified_mcp is not None:
                from auth import AuthContext

                request.state.auth = AuthContext(
                    user_id=f"mcp:{verified_mcp['actor']}",
                    tenant_id=verified_mcp["tenant_id"],
                    roles=("mcp_agent",),
                    authenticated=True,
                    actor_type="agent",
                    agent_profile=verified_mcp.get("agent_profile"),
                )
            elif (
                raw_tok
                and secrets.compare_digest(raw_tok, MCP_TOKEN)
                and (
                    not is_oidc_enabled()
                    or os.getenv("GLASSREEF_ALLOW_STATIC_MCP_TOKEN", "").strip().lower() in {"1", "true", "yes"}
                )
            ):
                from auth import AuthContext

                static_tenant = (
                    (request.headers.get("x-glassreef-tenant-id") or "").strip() or os.getenv("GLASSREEF_DEFAULT_TENANT_ID", "reef-default")
                    if not is_oidc_enabled()
                    else os.getenv("GLASSREEF_DEFAULT_TENANT_ID", "reef-default")
                )
                request.state.auth = AuthContext(
                    user_id="mcp:static-token",
                    tenant_id=static_tenant,
                    roles=("mcp_agent",),
                    authenticated=True,
                    actor_type="agent",
                )
            else:
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        elif (
            request.method != "OPTIONS"
            and (path.startswith("/api/") or path.startswith("/a2a"))
            and path not in {"/api/status", "/api/health", "/api/federation/invites/redeem"}
            and not path.startswith("/api/webhooks/")
            and not (path.startswith("/api/federation/rooms/") and path.endswith("/messages"))
            and is_oidc_enabled()
        ):
            connect_tok = os.getenv("GLASSREEF_CONNECT_API_TOKEN", "").strip()
            auth_hdr = request.headers.get("authorization", "")
            if (
                path.startswith("/api/connectors")
                and connect_tok
                and auth_hdr.lower().startswith("bearer ")
                and secrets.compare_digest(auth_hdr.split(" ", 1)[1].strip(), connect_tok)
            ):
                from auth import AuthContext

                request.state.auth = AuthContext(
                    user_id="reef-relay-connect",
                    tenant_id=os.getenv("GLASSREEF_DEFAULT_TENANT_ID", "reef-default"),
                    roles=("connector_relay",),
                    authenticated=True,
                )
                return await call_next(request)
            else:
                try:
                    request.state.auth = resolve_request_auth(request)
                except HTTPException as exc:
                    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        tid, sid = bind_incoming_traceparent(request.headers.get("traceparent"))
        auth_ctx = getattr(request.state, "auth", None)
        base_tenant = auth_ctx.tenant_id if auth_ctx is not None else ((request.headers.get("x-glassreef-tenant-id") or "reef-default").strip() or "reef-default")
        resolved_tenant = base_tenant
        request.state.effective_tenant_id = resolved_tenant
        request.state.base_tenant_id = base_tenant
        ctx_tok = set_active_tenant_id(resolved_tenant)
        sponsor_val = (getattr(auth_ctx, "email", None) or getattr(auth_ctx, "subject", None)) if auth_ctx is not None else None
        sponsor_tok = set_active_sponsor_sub(sponsor_val)
        mcp_tokens = None
        if any(path.startswith(p) for p in ("/kanban/", "/ops/", "/skills/", "/cron/", "/profiles/")) and auth_ctx is not None:
            from mcp_servers import set_active_mcp_caller

            mcp_actor_name = str(auth_ctx.user_id).removeprefix("mcp:")
            mcp_tokens = set_active_mcp_caller(mcp_actor_name, getattr(auth_ctx, "agent_profile", None))
        try:
            response = await call_next(request)
        finally:
            if mcp_tokens is not None:
                from mcp_servers import reset_active_mcp_caller

                reset_active_mcp_caller(mcp_tokens)
            from state_store import _ACTIVE_SPONSOR_CTX, _ACTIVE_TENANT_CTX
            _ACTIVE_SPONSOR_CTX.reset(sponsor_tok)
            _ACTIVE_TENANT_CTX.reset(ctx_tok)
        response.headers.setdefault("traceparent", format_traceparent(tid, sid))
        return response


_KNOWN_DEFAULT_SECRET_PREFIXES = (
    "reef-k8s-",
    "reef-dev-",
    "reef-local-",
)
_KNOWN_DEFAULT_SECRETS = frozenset(
    {
        "dev-placeholder",
        "change-me",
        "changeme",
        "secret",
        "password",
        "reef-s3-admin",
        "reef-dev-ticket",
        "reef-dev-dispatch-secret-change-me",
        "reef-dev-profile-jwt-secret",
        "reef-dev-mcp-signing-secret",
    }
)


def _is_known_default_secret(value: str) -> bool:
    low = (value or "").strip().lower()
    if not low:
        return False
    if low in _KNOWN_DEFAULT_SECRETS:
        return True
    return any(low.startswith(p) for p in _KNOWN_DEFAULT_SECRET_PREFIXES)


def validate_startup_secrets() -> None:
    from auth import is_open_mode_allowed

    validate_vault_key()
    if not is_oidc_enabled():
        if not is_open_mode_allowed():
            raise RuntimeError(
                "No OIDC issuer is configured (GLASSREEF_OIDC_ISSUER / GLASSREEF_OIDC_FEDERATED_ISSUERS). "
                "Refusing to start in open unauthenticated mode unless GLASSREEF_ALLOW_OPEN_MODE=true is explicitly set."
            )
        return
    allow_dev_defaults = os.getenv("GLASSREEF_ALLOW_DEV_DEFAULTS", "").strip().lower() in {"1", "true", "yes"}
    if not allow_dev_defaults:
        for env_name in (
            "GLASSREEF_MCP_TOKEN",
            "GLASSREEF_MCP_SIGNING_SECRET",
            "GLASSREEF_PROFILE_JWT_SECRET",
            "GLASSREEF_DISPATCH_SECRET",
            "WS_TICKET_SECRET",
            "GLASSREEF_SCHEDULER_TOKEN",
            "GLASSREEF_VAULT_MASTER_KEY",
        ):
            val = os.getenv(env_name, "").strip()
            if val and _is_known_default_secret(val):
                raise RuntimeError(
                    f"{env_name} is set to a known default/placeholder value; "
                    "generate a unique secret (or set GLASSREEF_ALLOW_DEV_DEFAULTS=true for local dev only)."
                )
    vault_key = get_vault_master_key()
    if not (os.getenv("GLASSREEF_PROFILE_JWT_SECRET", "").strip() or vault_key):
        raise RuntimeError(
            "GLASSREEF_PROFILE_JWT_SECRET or GLASSREEF_VAULT_MASTER_KEY is required when OIDC authentication is enabled"
        )
    if not (
        os.getenv("GLASSREEF_DISPATCH_SECRET", "").strip()
        or os.getenv("WS_TICKET_SECRET", "").strip()
        or os.getenv("GLASSREEF_VAULT_KEY", "").strip()
        or vault_key
    ):
        raise RuntimeError(
            "GLASSREEF_DISPATCH_SECRET (or WS_TICKET_SECRET / GLASSREEF_VAULT_KEY / GLASSREEF_VAULT_MASTER_KEY) "
            "is required when OIDC authentication is enabled"
        )
    if not (
        os.getenv("WS_TICKET_SECRET", "").strip()
        or vault_key
        or os.getenv("GLASSREEF_MCP_TOKEN", "").strip()
    ):
        raise RuntimeError(
            "WS_TICKET_SECRET, GLASSREEF_VAULT_MASTER_KEY, or GLASSREEF_MCP_TOKEN "
            "is required when OIDC authentication is enabled"
        )


_MATRIX_POLL_LOCK = asyncio.Lock()


async def _poll_matrix_once() -> None:
    """Poll Matrix rooms across all tenants (like ai-companions' background poll loop)."""
    if _MATRIX_POLL_LOCK.locked():
        return
    async with _MATRIX_POLL_LOCK:
        from dmz.adapters.matrix import MatrixAdapter
        from dmz.engine import sync_dmz_channel
        from routers.deps import broadcast_tenant_ws_event
        from state_store import _ACTIVE_TENANT_CTX

        adapter = MatrixAdapter()
        if not adapter.is_configured() or not adapter.resolve_sync_targets():
            return

        tenant_ids = list_all_tenant_ids_pg() if is_postgres_enabled() else [get_active_tenant_id()]
        for tid in tenant_ids:
            tok = set_active_tenant_id(tid)
            try:
                res = await sync_dmz_channel(adapter, tid)
                fetched = int(res.get("fetched") or 0)
                invites = int(res.get("invites_discovered") or 0)
                if fetched > 0 or invites > 0:
                    logger.info(
                        "Matrix poll tenant=%s fetched=%d invites=%d results=%d",
                        tid,
                        fetched,
                        invites,
                        len(res.get("results") or []),
                    )
                    await broadcast_tenant_ws_event(
                        tid,
                        "dmz.updated",
                        {
                            "channel": "matrix",
                            "fetched": fetched,
                            "invites_discovered": invites,
                        },
                    )
            except Exception as exc:
                logger.warning("Matrix background poll failed for tenant %s: %s", tid, exc)
            finally:
                _ACTIVE_TENANT_CTX.reset(tok)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    validate_startup_secrets()
    init_otel()
    if is_postgres_enabled():
        init_db()
        seed_initial_memories(os.getenv("GLASSREEF_DEFAULT_TENANT_ID", "reef-default"))
    store.load()
    poll_task: asyncio.Task[None] | None = None
    try:
        poll_interval = int(os.getenv("GLASSREEF_MATRIX_POLL_INTERVAL_SECONDS", "15"))
    except ValueError:
        poll_interval = 15
    if poll_interval > 0 and not os.getenv("PYTEST_CURRENT_TEST"):
        from dmz.adapters.matrix import MatrixAdapter

        _mx = MatrixAdapter()
        if _mx.is_configured() and _mx.resolve_sync_targets():
            async def _matrix_poll_loop() -> None:
                await asyncio.sleep(3)
                while True:
                    try:
                        await _poll_matrix_once()
                    except Exception as exc:
                        logger.warning("Matrix poll loop error: %s", exc)
                    await asyncio.sleep(poll_interval)

            poll_task = asyncio.create_task(_matrix_poll_loop())
            logger.info("Started background Matrix poll loop (interval=%ds)", poll_interval)
    try:
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(kanban_mcp.session_manager.run())
            await stack.enter_async_context(ops_mcp.session_manager.run())
            await stack.enter_async_context(skills_mcp.session_manager.run())
            await stack.enter_async_context(cron_mcp.session_manager.run())
            await stack.enter_async_context(profiles_mcp.session_manager.run())
            yield
    finally:
        if poll_task is not None:
            poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poll_task


def _normalize_origin(raw: str) -> str:
    val = (raw or "").strip().rstrip("/")
    if not val:
        return ""
    parsed = urllib.parse.urlsplit(val)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return val.lower()


def _is_cors_origin_allowed(origin: str) -> bool:
    norm = _normalize_origin(origin)
    if not norm:
        return False
    allowed: set[str] = set()
    for env_name in ("GLASSREEF_WEB_PUBLIC_URL", "GLASSREEF_PUBLIC_BASE_URL"):
        v = _normalize_origin(os.getenv(env_name, ""))
        if v:
            allowed.add(v)
    for part in os.getenv("GLASSREEF_ALLOWED_ORIGINS", "").split(","):
        v = _normalize_origin(part)
        if v:
            allowed.add(v)
    if norm in allowed:
        return True
    allow_loopback = os.getenv("GLASSREEF_ALLOW_LOOPBACK_CORS", "true").strip().lower() not in {"0", "false", "no"}
    if allow_loopback:
        parsed = urllib.parse.urlsplit(norm)
        if parsed.scheme in {"http", "https"} and parsed.hostname in {"localhost", "127.0.0.1"}:
            return True
    return False


class DynamicCORSMiddleware(CORSMiddleware):
    def is_allowed_origin(self, origin: str) -> bool:
        return _is_cors_origin_allowed(origin)


app = FastAPI(title="GlassReef Control Plane", lifespan=lifespan)
app.add_middleware(McpAuthMiddleware)
app.add_middleware(
    DynamicCORSMiddleware,
    allow_origins=[],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/kanban", _kanban_app)
app.mount("/ops", _ops_app)
app.mount("/skills", _skills_app)
app.mount("/cron", _cron_app)
app.mount("/profiles", _profiles_app)


def _resolve_public_base(request: Request | WebSocket) -> str:
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return f"{proto}://{host}" if host else ""


# --- Status, Health & Auth ---


def _load_pyproject_version() -> str:
    try:
        raw = (Path(__file__).resolve().parent / "pyproject.toml").read_bytes()
        return str(tomllib.loads(raw.decode("utf-8")).get("project", {}).get("version") or "1.1.0")
    except Exception:
        return "1.1.0"


_DEFAULT_APP_VERSION = _load_pyproject_version()


def _resolve_app_version() -> str:
    return (os.getenv("GLASSREEF_APP_VERSION") or "").strip() or _DEFAULT_APP_VERSION


def _resolve_app_commit() -> str:
    for env_name in ("GLASSREEF_GIT_COMMIT", "GIT_SHA", "COMMIT_SHA", "K_REVISION"):
        val = (os.getenv(env_name) or "").strip()
        if val and val.lower() != "unknown":
            return val
    return "dev"


@app.get("/api/status")
async def api_status():
    state = store.load()
    oidc_on = is_oidc_enabled()
    profile_summaries = [
        {
            "name": name,
            "display_name": p.get("display_name") or name,
            "active": name == "reef",
            "model": resolve_profile_model(p),
            "description": p.get("description") or "",
            "has_avatar": False,
            "skill_count": len(p.get("skills") or []),
        }
        for name, p in state.get("profiles", {}).items()
    ]
    return {
        "ok": True,
        "version": _resolve_app_version(),
        "install_id": state["install_id"],
        "auth_required": oidc_on,
        "auth_providers": ["keycloak"] if oidc_on else [],
        "auth_flows": ["native_pkce", "password"] if oidc_on else ["none"],
        "oidc_issuer": oidc_issuer() if oidc_on else None,
        "active_profile": "reef",
        "profiles": profile_summaries,
    }


@app.get("/api/health")
async def api_health():
    oidc_on = is_oidc_enabled()
    base: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "version": _resolve_app_version(),
        "postgres_rls": is_postgres_enabled(),
        "pgvector": is_postgres_enabled(),
        "oidc_enabled": oidc_on,
    }
    if not oidc_on:
        base.update(
            {
                "commit": _resolve_app_commit(),
                "runtime": "python-langgraph+managed-agents",
                "fast_model": FAST_MODEL,
                "sandbox_agent": MANAGED_AGENT_ID,
                "storage_backend": "neon-postgres-rls+pgvector" if is_postgres_enabled() else "gcs",
            }
        )
    return base


_WS_TICKET_TTL_SEC = 120


def _ws_ticket_secret() -> bytes:
    from vault import derive_purpose_key

    return derive_purpose_key(
        "ws_ticket",
        explicit_env="WS_TICKET_SECRET",
        dev_fallback=MCP_TOKEN or "reef-dev-ticket",
    )


def _mint_ws_ticket(
    tenant_id: str,
    sponsor_sub: str | None = None,
    *,
    roles: tuple[str, ...] | list[str] = (),
    actor_type: str = "human",
    user_id: str | None = None,
) -> str:
    import base64
    import hashlib
    import hmac

    exp = int(time.time()) + _WS_TICKET_TTL_SEC
    nonce = secrets.token_hex(6)
    payload_obj = {
        "t": tenant_id,
        "e": exp,
        "n": nonce,
        "s": sponsor_sub or "",
        "r": [str(r) for r in roles],
        "a": str(actor_type or "human"),
        "u": user_id or sponsor_sub or "ws-user",
    }
    payload = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(_ws_ticket_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()[:24]
    return f"{b64}.{sig}"


def _verify_ws_ticket_full(ticket: str) -> dict[str, Any] | None:
    import base64
    import hashlib
    import hmac

    if "." not in ticket:
        return None
    b64, sig = ticket.rsplit(".", 1)
    expected = hmac.new(_ws_ticket_secret(), b64.encode("ascii"), hashlib.sha256).hexdigest()[:24]
    if not secrets.compare_digest(sig, expected):
        return None
    try:
        padded = b64 + "=" * (-len(b64) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        if raw.startswith("{"):
            obj = json.loads(raw)
            tenant_id = str(obj.get("t") or "")
            exp = int(obj.get("e") or 0)
            nonce = str(obj.get("n") or "")
            sponsor_sub = str(obj.get("s") or "") or None
            roles = tuple(str(r) for r in (obj.get("r") or []))
            actor_type = str(obj.get("a") or "human")
            user_id = str(obj.get("u") or sponsor_sub or "ws-user")
        else:
            parts = raw.split("|", 3)
            if len(parts) < 3:
                return None
            tenant_id, exp, nonce = parts[0], int(parts[1]), parts[2]
            sponsor_sub = parts[3] if len(parts) > 3 and parts[3] else None
            roles = ()
            actor_type = "human"
            user_id = sponsor_sub or "ws-user"
        if not tenant_id or not nonce or exp < int(time.time()):
            return None
        # Consume nonce atomically so WS tickets are strictly single-use (M9)
        if not claim_single_use_nonce("ws_ticket", nonce, ttl_seconds=_WS_TICKET_TTL_SEC + 30):
            return None
        return {
            "tenant_id": tenant_id,
            "sponsor_sub": sponsor_sub,
            "roles": roles,
            "actor_type": actor_type,
            "user_id": user_id,
        }
    except Exception:
        return None


def _verify_ws_ticket(ticket: str) -> tuple[str, str | None] | None:
    info = _verify_ws_ticket_full(ticket)
    if info is None:
        return None
    return (info["tenant_id"], info["sponsor_sub"])


@app.post("/api/webapp/socket-ticket")
async def api_socket_ticket(request: Request):
    auth_ctx = getattr(request.state, "auth", None)
    roles = tuple(getattr(auth_ctx, "roles", ()) or ()) if auth_ctx is not None else ()
    actor_type = str(getattr(auth_ctx, "actor_type", "human")) if auth_ctx is not None else "human"
    user_id = str(getattr(auth_ctx, "user_id", "") or "") if auth_ctx is not None else None
    return {
        "ok": True,
        "ticket": _mint_ws_ticket(
            get_active_tenant_id(),
            get_active_sponsor_sub(),
            roles=roles,
            actor_type=actor_type,
            user_id=user_id,
        ),
    }


# --- A2A Federation (Agent Card + JSON-RPC 2.0 Chief-of-Staff Mesh) ---

_A2A_TASKS: dict[str, dict[str, Any]] = {}
_A2A_MAX_TASKS = 500


def _store_a2a_task(key: str, task_obj: dict[str, Any]) -> None:
    _A2A_TASKS[key] = task_obj
    while len(_A2A_TASKS) > _A2A_MAX_TASKS:
        _A2A_TASKS.pop(next(iter(_A2A_TASKS)))
GATEWAY_PUBLIC_URL = os.getenv(
    "GLASSREEF_GATEWAY_PUBLIC_URL",
    "http://localhost:8082",
).rstrip("/")
WEB_PUBLIC_URL = os.getenv(
    "GLASSREEF_WEB_PUBLIC_URL",
    "http://localhost:4173",
).rstrip("/")
A2A_GATEWAY_URL = os.getenv(
    "GLASSREEF_A2A_GATEWAY_URL",
    f"{GATEWAY_PUBLIC_URL}/a2a",
).rstrip("/")


@app.get("/.well-known/agent.json")
async def a2a_agent_card():
    state = store.load()
    active_skills = [
        {
            "id": s["name"],
            "name": s["name"],
            "description": s.get("description", ""),
            "tags": ["glassreef", "chief-of-staff"],
        }
        for s in state.get("skills", [])
        if s.get("status", "active") == "active"
    ]
    return {
        "name": "GlassReef Chief of Staff",
        "description": "Federated GlassReef Chief-of-Staff agent for spec intake, Kanban triage, cross-team handoffs, and governed software factory delegation.",
        "url": A2A_GATEWAY_URL,
        "version": "1.0.0",
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "stateTransitionHistory": True,
        },
        "authentication": {
            "schemes": ["Bearer"],
            "credentials": None,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "agents": [
            {
                "profile": str(p.get("name") or p.get("profile") or "reef"),
                "display_name": str(p.get("display_name") or p.get("name") or "Chief of Staff"),
                "role": str(p.get("role") or p.get("description") or "Specialist Agent"),
            }
            for p in (state.get("profiles") or [])
            if isinstance(p, dict)
        ] or [{"profile": "reef", "display_name": "Chief of Staff", "role": "Orchestrator"}],
        "skills": active_skills,
    }


@app.post("/a2a")
async def a2a_rpc(request: Request):
    raw = await request.body()
    if not raw:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            status_code=400,
        )
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            status_code=400,
        )
    if not isinstance(body, dict):
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
            status_code=400,
        )
    rpc_id = body.get("id")
    method = str(body.get("method") or "")
    params = body.get("params") or {}
    auth_ctx = getattr(request.state, "auth", None)
    tenant_id = auth_ctx.tenant_id if auth_ctx else "reef-default"
    caller_sub = auth_ctx.user_id if auth_ctx else "anonymous"

    if method == "tasks/get":
        task_id = str(params.get("id") or "")
        task = _A2A_TASKS.get(f"{tenant_id}:{task_id}")
        if not task:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32001, "message": f"Task not found: {task_id}"}},
                status_code=404,
            )
        return {"jsonrpc": "2.0", "id": rpc_id, "result": task}

    if method in ("tasks/send", "message/send"):
        task_id = str(params.get("id") or f"a2a-{secrets.token_hex(6)}")
        msg = params.get("message") or {}
        parts = msg.get("parts") or []
        user_text = "\n".join(
            str(p.get("text") or "")
            for p in parts
            if isinstance(p, dict) and p.get("text")
        ).strip()
        if not user_text:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32602, "message": "Missing message text part"}},
                status_code=400,
            )
        meta_in = params.get("metadata") or {}
        target_profile = str(meta_in.get("profile") or "reef")
        target_tenant = str(meta_in.get("target_tenant") or tenant_id).strip() or tenant_id

        async def _noop_emit(_event: str, _payload: dict[str, Any]) -> None:
            return None

        async def _deny_a2a_mutation(req_payload: dict[str, Any]) -> dict[str, Any]:
            return {
                "approved": False,
                "reason": "Federated A2A calls cannot auto-approve privileged mutations; queued for human operator review.",
                "tool": req_payload.get("tool"),
            }

        federated_prompt = (
            f"[Federated A2A Handoff from tenant `{tenant_id}` to `{target_tenant}` Chief of Staff]\n"
            f"{user_text}"
        )
        reply = await run_fast_langgraph_chat(
            profile_name=target_profile,
            session_id=f"a2a-{target_tenant}-{task_id}",
            user_text=federated_prompt,
            emit_event=_noop_emit,
            request_approval=_deny_a2a_mutation,
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        task_obj = {
            "id": task_id,
            "sessionId": params.get("sessionId") or f"a2a-{task_id}",
            "status": {
                "state": "completed",
                "timestamp": now_iso,
                "message": {"role": "agent", "parts": [{"type": "text", "text": reply}]},
            },
            "artifacts": [
                {
                    "name": "chief-of-staff-response",
                    "parts": [{"type": "text", "text": reply}],
                }
            ],
            "metadata": {
                "tenant_id": tenant_id,
                "sender_tenant": tenant_id,
                "target_tenant": target_tenant,
                "caller": caller_sub,
                "profile": target_profile,
                "mutation_guardrail": "fail_closed",
            },
        }
        _store_a2a_task(f"{tenant_id}:{task_id}", task_obj)
        append_session_event(
            session_id=f"a2a-mesh-{task_id}",
            profile_name=target_profile,
            event_type="a2a.federated_handoff",
            payload={
                "task_id": task_id,
                "sender_tenant": tenant_id,
                "target_tenant": target_tenant,
                "cross_tenant": tenant_id != target_tenant,
            },
            tenant_id=tenant_id,
        )
        return {"jsonrpc": "2.0", "id": rpc_id, "result": task_obj}

    return JSONResponse(
        {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
        status_code=400,
    )


@app.post("/api/a2a/delegate")
async def api_a2a_delegate(request: Request):
    """Delegate a task through glassreef-gateway /a2a to a peer tenant's Chief of Staff."""
    import httpx

    body = await request.json()
    target_tenant = str(body.get("target_tenant") or body.get("targetTenant") or "reef-partner").strip()
    message = str(body.get("message") or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="message is required")
    auth_hdr = request.headers.get("authorization", "")
    task_id = f"a2a-del-{secrets.token_hex(4)}"
    rpc_payload = {
        "jsonrpc": "2.0",
        "id": task_id,
        "method": "tasks/send",
        "params": {
            "id": task_id,
            "metadata": {"target_tenant": target_tenant, "profile": "reef"},
            "message": {"role": "user", "parts": [{"type": "text", "text": message}]},
        },
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            A2A_GATEWAY_URL,
            json=rpc_payload,
            headers={"Authorization": auth_hdr, "Content-Type": "application/json"},
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=resp.text[:300])
    return resp.json()


_PKCE_STATE_TTL_SECONDS = 300
_pkce_pending_states: dict[str, dict[str, Any]] = {}


def _prune_pkce_states() -> None:
    now = time.time()
    expired = [k for k, v in _pkce_pending_states.items() if now - v.get("created_at", 0) > _PKCE_STATE_TTL_SECONDS]
    for k in expired:
        _pkce_pending_states.pop(k, None)


def _effective_port(sp: urllib.parse.SplitResult) -> int | None:
    try:
        port = sp.port
    except ValueError:
        return None
    if port is not None:
        if port <= 0 or port > 65535:
            return None
        return port
    scheme = sp.scheme.lower()
    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    return None


def _is_allowed_client_redirect(uri: str) -> bool:
    u = (uri or "").strip()
    if not u:
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in u) or "\\" in u or "#" in u:
        return False
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None or parsed.fragment != "":
        return False

    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    eff_port = _effective_port(parsed) if scheme in {"http", "https"} else None

    if scheme in {"http", "https"}:
        if not host or eff_port is None:
            return False
        # Loopback callbacks (RFC 8252 §7.3)
        if scheme == "http" and host in {"localhost", "127.0.0.1"}:
            return True
        # Configured public web origins (read dynamically)
        for env_key in ("GLASSREEF_WEB_PUBLIC_URL",):
            raw_pub = os.getenv(env_key, "").strip()
            if not raw_pub:
                continue
            try:
                ep = urllib.parse.urlsplit(raw_pub)
            except ValueError:
                continue
            if ep.username is not None or ep.password is not None or ep.fragment != "":
                continue
            ep_scheme = ep.scheme.lower()
            ep_host = (ep.hostname or "").lower()
            ep_port = _effective_port(ep) if ep_scheme in {"http", "https"} else None
            if ep_scheme not in {"http", "https"} or not ep_host or ep_port is None:
                continue
            if (scheme, host, eff_port) == (ep_scheme, ep_host, ep_port):
                ep_path = ep.path.rstrip("/")
                if not ep_path:
                    return True
                if parsed.path == ep_path or parsed.path.startswith(ep_path + "/"):
                    return True

    # Explicit comma-separated allowlist (read dynamically)
    for raw_entry in os.getenv("GLASSREEF_ALLOWED_REDIRECT_URIS", "").split(","):
        entry = raw_entry.strip()
        if not entry or any(ord(c) < 0x20 or ord(c) == 0x7F for c in entry) or "\\" in entry or "#" in entry:
            continue
        try:
            ep = urllib.parse.urlsplit(entry)
        except ValueError:
            continue
        if ep.username is not None or ep.password is not None or ep.fragment != "":
            continue
        ep_scheme = ep.scheme.lower()
        if ep_scheme in {"http", "https"} and ep.hostname:
            ep_port = _effective_port(ep)
            if ep_port is None or scheme not in {"http", "https"}:
                continue
            if (scheme, host, eff_port) != (ep_scheme, ep.hostname.lower(), ep_port):
                continue
            if ep.path.endswith("/*"):
                if parsed.path.startswith(ep.path[:-1]):
                    return True
            elif ep.path and ep.path != "/":
                if parsed.path == ep.path:
                    return True
            else:
                return True
        elif ep_scheme in {"glassreef", "reef"}:
            if scheme != ep_scheme:
                continue
            if parsed.netloc.lower() != ep.netloc.lower():
                continue
            if ep.path.endswith("/*"):
                if parsed.path.startswith(ep.path[:-1]):
                    return True
            elif parsed.path == ep.path:
                return True

    return False


import threading as _threading

_PASSWORD_LOGIN_LOCK = _threading.Lock()
_PASSWORD_LOGIN_ATTEMPTS: dict[str, list[float]] = {}


def _reset_password_login_rate_limits() -> None:
    with _PASSWORD_LOGIN_LOCK:
        _PASSWORD_LOGIN_ATTEMPTS.clear()


def _check_password_login_rate_limit(request: Request, username: str) -> tuple[bool, int]:
    """Sliding-window rate limiter on POST /auth/password-login keyed by IP and username (M9, N3)."""
    max_attempts = max(1, int(os.getenv("GLASSREEF_PASSWORD_LOGIN_MAX_ATTEMPTS", "10")))
    window_sec = max(1, int(os.getenv("GLASSREEF_PASSWORD_LOGIN_WINDOW_SEC", "60")))
    trust_proxy = os.getenv("GLASSREEF_TRUST_PROXY_HEADERS", "").strip().lower() in {"1", "true", "yes"}
    client_ip = (request.client.host if request.client else "") or "unknown"
    if trust_proxy:
        xff_parts = [p.strip() for p in (request.headers.get("x-forwarded-for") or "").split(",") if p.strip()]
        if xff_parts:
            # Rightmost entry is appended by the trusted reverse proxy (cannot be spoofed by client)
            client_ip = xff_parts[-1]
    # L5: Key by client IP and (client IP, username) so a remote attacker cannot lock out a known user from another IP.
    keys = (f"ip:{client_ip}", f"ip_user:{client_ip}:{username.strip().lower()}")
    now = time.monotonic()
    cutoff = now - window_sec

    with _PASSWORD_LOGIN_LOCK:
        # Periodically evict expired keys so the rate-limit table stays bounded (N3)
        if len(_PASSWORD_LOGIN_ATTEMPTS) > 1000:
            stale_keys = [k for k, vals in _PASSWORD_LOGIN_ATTEMPTS.items() if not vals or vals[-1] <= cutoff]
            for sk in stale_keys:
                _PASSWORD_LOGIN_ATTEMPTS.pop(sk, None)
            while len(_PASSWORD_LOGIN_ATTEMPTS) > 10000:
                _PASSWORD_LOGIN_ATTEMPTS.pop(next(iter(_PASSWORD_LOGIN_ATTEMPTS)))
        for k in keys:
            bucket = [ts for ts in _PASSWORD_LOGIN_ATTEMPTS.get(k, []) if ts > cutoff]
            if bucket:
                _PASSWORD_LOGIN_ATTEMPTS[k] = bucket
            else:
                _PASSWORD_LOGIN_ATTEMPTS.pop(k, None)
            if len(bucket) >= max_attempts:
                retry_after = max(1, int(window_sec - (now - bucket[0])) + 1)
                return False, retry_after
        for k in keys:
            _PASSWORD_LOGIN_ATTEMPTS.setdefault(k, []).append(now)
    return True, 0


@app.post("/auth/password-login")
async def auth_password_login(request: Request):
    body = await request.json()
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    if not username or not password:
        return JSONResponse({"ok": False, "error": "Username and password are required."}, status_code=400)
    allowed, retry_after = _check_password_login_rate_limit(request, username)
    if not allowed:
        return JSONResponse(
            {"ok": False, "error": "Too many sign-in attempts. Please wait and try again."},
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    try:
        data = await exchange_keycloak_password(username, password)
        resp = JSONResponse(data)
        resp.set_cookie(
            key="reef_session",
            value=data["access_token"],
            httponly=True,
            secure=True,
            samesite="lax",
            max_age=int(data.get("expires_in") or 900),
            path="/",
        )
        return resp
    except HTTPException as exc:
        return JSONResponse({"ok": False, "error": exc.detail}, status_code=exc.status_code)


@app.get("/auth/native/authorize")
async def auth_native_authorize(
    request: Request,
    code_challenge: str = Query(...),
    code_challenge_method: str = Query("S256"),
    state: str = Query(...),
    redirect_uri: str = Query(...),
):
    if not is_oidc_enabled():
        raise HTTPException(status_code=400, detail="OIDC is not enabled on this server")
    if code_challenge_method.strip().upper() != "S256":
        raise HTTPException(status_code=400, detail="code_challenge_method must be S256")
    if not _is_allowed_client_redirect(redirect_uri):
        raise HTTPException(status_code=400, detail="Invalid redirect_uri")
    kc_state = secrets.token_urlsafe(24)
    put_ephemeral_state(
        "pkce",
        kc_state,
        {
            "client_state": state,
            "client_redirect_uri": redirect_uri.strip(),
            "created_at": time.time(),
        },
        ttl_seconds=600,
    )
    callback_uri = f"{_resolve_public_base(request)}/auth/oidc/callback"
    kc_url = build_keycloak_authorize_url(
        redirect_uri=callback_uri,
        state=kc_state,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
    )
    return RedirectResponse(url=kc_url, status_code=302)


@app.get("/auth/oidc/callback")
async def auth_oidc_callback(
    code: str = Query(""),
    state: str = Query(""),
    error: str = Query(""),
    error_description: str = Query(""),
):
    pending = pop_ephemeral_state("pkce", state)
    if not pending:
        return HTMLResponse("<h3>Sign-in session expired. Please close this tab and try again.</h3>", status_code=400)
    client_redirect_uri = str(pending.get("client_redirect_uri") or "")
    if not _is_allowed_client_redirect(client_redirect_uri):
        raise HTTPException(status_code=400, detail="Invalid redirect_uri")

    sep = "&" if "?" in client_redirect_uri else "?"
    params: dict[str, str] = {"state": pending["client_state"]}
    if error:
        params["error"] = error
        if error_description:
            params["error_description"] = error_description
    else:
        params["code"] = code
    return RedirectResponse(url=f"{client_redirect_uri}{sep}{urllib.parse.urlencode(params)}", status_code=302)


@app.post("/auth/native/token")
async def auth_native_token(request: Request):
    body = await request.json()
    redirect_uri = str(body.get("redirect_uri") or "").strip()
    if redirect_uri and not _is_allowed_client_redirect(redirect_uri):
        raise HTTPException(status_code=400, detail="Invalid redirect_uri")
    code = str(body.get("code") or "").strip()
    code_verifier = str(body.get("code_verifier") or "").strip()
    if not code or not code_verifier:
        raise HTTPException(status_code=400, detail="code and code_verifier are required")
    callback_uri = f"{_resolve_public_base(request)}/auth/oidc/callback"
    return await exchange_keycloak_code(code, code_verifier, callback_uri)


@app.post("/auth/native/refresh")
async def auth_native_refresh(request: Request):
    body = await request.json()
    refresh_token = str(body.get("refresh_token") or "").strip()
    if not refresh_token:
        raise HTTPException(status_code=400, detail="refresh_token is required")
    return await refresh_keycloak_token(refresh_token)


@app.post("/auth/logout")
async def auth_logout(request: Request):
    """Clear the `reef_session` HttpOnly cookie and return an OIDC end_session_endpoint URL if configured."""
    body = await _safe_json_body(request)
    requested_redirect = str(body.get("post_logout_redirect_uri") or "").strip()
    end_session_url: str | None = None
    if is_oidc_enabled():
        post_logout = (
            requested_redirect
            if (requested_redirect and _is_allowed_client_redirect(requested_redirect))
            else (os.getenv("GLASSREEF_WEB_PUBLIC_URL") or WEB_PUBLIC_URL or "").strip()
        )
        end_session_url = build_oidc_end_session_url(
            post_logout_redirect_uri=post_logout or None,
            client_id=oidc_client_id(),
        )
    resp = JSONResponse({"ok": True, "logged_out": True, "end_session_url": end_session_url})
    resp.delete_cookie(
        key="reef_session",
        path="/",
        httponly=True,
        secure=True,
        samesite="lax",
    )
    return resp


@app.get("/api/spike/state")
async def api_spike_state(request: Request):
    _require_tenant_admin(request)
    return store.load()


# --- Profiles & SOUL.md ---


@app.get("/api/profiles/{profile}/soul")
async def get_profile_soul(profile: str):
    state = store.load()
    p = state["profiles"].get(profile)
    if not p:
        return {"content": "", "exists": False}
    return {"content": p.get("soul", ""), "exists": True}


@app.put("/api/profiles/{profile}/soul")
async def put_profile_soul(profile: str, request: Request):
    _require_tenant_admin(request)
    body = await request.json()
    state = store.load()
    if profile not in state["profiles"]:
        raise HTTPException(status_code=404, detail="Profile not found")
    state["profiles"][profile]["soul"] = body.get("content", "")
    store.save(state)
    return {"ok": True, "content": state["profiles"][profile]["soul"], "exists": True}


@app.get("/api/profiles/{profile}/policy")
async def get_profile_policy(profile: str):
    state = store.load()
    p = state["profiles"].get(profile)
    if not p:
        raise HTTPException(status_code=404, detail="Profile not found")
    allowed, denied = resolve_profile_tool_policy(p)
    approval_required = resolve_profile_approval_tools(p)
    return {
        "profile": profile,
        "is_orchestrator": bool(p.get("is_orchestrator", profile == "reef")),
        "allowed_tools": allowed,
        "denied_tools": denied,
        "approval_required_tools": approval_required,
    }


@app.put("/api/profiles/{profile}/policy")
async def put_profile_policy(profile: str, request: Request):
    _require_tenant_admin(request)
    body = await request.json()
    state = store.load()
    if profile not in state["profiles"]:
        raise HTTPException(status_code=404, detail="Profile not found")
    if isinstance(body.get("allowed_tools"), list):
        state["profiles"][profile]["allowed_tools"] = [str(x).strip() for x in body["allowed_tools"] if str(x).strip()]
    if isinstance(body.get("denied_tools"), list):
        state["profiles"][profile]["denied_tools"] = [str(x).strip() for x in body["denied_tools"] if str(x).strip()]
    if isinstance(body.get("approval_required_tools"), list):
        state["profiles"][profile]["approval_required_tools"] = [
            str(x).strip() for x in body["approval_required_tools"] if str(x).strip()
        ]
    store.save(state)
    allowed, denied = resolve_profile_tool_policy(state["profiles"][profile])
    approval_required = resolve_profile_approval_tools(state["profiles"][profile])
    return {
        "ok": True,
        "profile": profile,
        "allowed_tools": allowed,
        "denied_tools": denied,
        "approval_required_tools": approval_required,
    }


@app.post("/api/approvals/request")
async def api_request_durable_approval(request: Request):
    body = await _safe_json_body(request)
    tool_name = str(body.get("tool_name") or body.get("action") or "").strip()
    if not tool_name:
        raise HTTPException(status_code=400, detail="tool_name is required")
    return await start_durable_approval_graph(
        profile_name=str(body.get("profile") or "reef"),
        tool_name=tool_name,
        arguments=dict(body.get("arguments") or {}),
        summary=str(body.get("summary") or f"Approve {tool_name}"),
        risk_tier=str(body.get("risk_tier") or "medium"),
    )


@app.post("/api/approvals/{approval_id}/decide")
async def api_decide_durable_approval(approval_id: str, request: Request):
    _require_tenant_admin(request)
    body = await _safe_json_body(request)
    decision = str(body.get("decision") or "deny").strip().lower()
    auth_ctx = getattr(request.state, "auth", None)
    decided_by = (auth_ctx.email or auth_ctx.user_id) if auth_ctx else "operator"
    res = await resume_durable_approval_graph(
        approval_id=approval_id,
        decision=decision,
        decided_by=str(decided_by),
    )
    if not res.get("ok"):
        code = 403 if res.get("error") == "approval_thread_forbidden" else 404
        raise HTTPException(status_code=code, detail=res.get("error"))
    if res.get("status") == "approved" and res.get("card_id"):
        card_id = str(res["card_id"])
        tenant_id = _request_tenant_id(request)
        state = store.load()
        target_slug = str(res.get("board_slug") or "")
        board = state.get("boards", {}).get(target_slug) or next(iter((state.get("boards") or {}).values()), None)
        if board is not None:
            task = next((t for t in board.get("tasks", []) if str(t.get("id", "")).upper() == card_id.upper()), None)
            if task is not None:
                now_ms = _now_ms()
                cur_status = str(task.get("status") or "").strip().lower()
                # Approving a tool call re-queues the card; that is a transition to `ready` and is gated
                # like one. The approval itself stands, only the automatic re-queue is refused.
                gate = evaluate_transition(task, "ready", gate_policy=state.get("gate_policy"))
                if cur_status in {"blocked", "ready", "running"} and not gate.allowed:
                    task.setdefault("comments", []).append(
                        {
                            "author": str(decided_by),
                            "body": f"Durable approval `{approval_id}` approved (`{decision}`), but the card was not "
                            "re-queued; transition gate refused:\n" + "\n".join(f"- {v}" for v in gate.violations),
                            "created_at": now_ms,
                        }
                    )
                    task["updated_at"] = now_ms
                    store.save(state)
                    record_audit_event(
                        tenant_id=tenant_id,
                        actor_type="human",
                        actor_id=str(decided_by),
                        sponsor_sub=getattr(auth_ctx, "subject", None),
                        event_type="kanban.transition",
                        target=f"{cur_status}->ready",
                        risk_tier="write",
                        decision="deny",
                        card_id=task["id"],
                        metadata={"approval_id": approval_id, "violations": list(gate.violations)},
                    )
                    res["resumed_card_id"] = task["id"]
                    res["redispatched"] = False
                    res["dispatch_job_id"] = None
                    res["blocked_by_gate"] = True
                    res["violations"] = list(gate.violations)
                    return res
                task.setdefault("comments", []).append(
                    {
                        "author": str(decided_by),
                        "body": f"Durable approval `{approval_id}` approved (`{decision}`). Re-queuing card for execution.",
                        "created_at": now_ms,
                    }
                )
                if cur_status in {"blocked", "ready", "running"}:
                    task["status"] = "ready"
                task["latest_summary"] = f"Approval {approval_id} granted — re-queued for execution"
                task["updated_at"] = now_ms
                store.save(state)
                prof = _resolve_dispatch_profile(state, task.get("assignee") or res.get("profile"))
                job, dispatched = await enqueue_and_trigger_dispatch(
                    tenant_id=tenant_id,
                    board_slug=str(board.get("slug") or target_slug or "glassreef"),
                    task_id=str(task["id"]),
                    assigned_profile=prof,
                    sponsor_sub=str(decided_by),
                    public_base_url=_resolve_public_base(request),
                    local_executor=_execute_dispatch_job,
                )
                res["resumed_card_id"] = task["id"]
                res["redispatched"] = bool(dispatched)
                res["dispatch_job_id"] = job["job_id"] if job else None
    return res


@app.get("/api/checkpoints/{session_id}")
async def api_list_session_checkpoints(session_id: str, limit: int = 10):
    eff_tenant = get_active_tenant_id()
    items = await list_session_checkpoints(eff_tenant, session_id, limit=max(1, min(limit, 50)))
    return {
        "tenant_id": eff_tenant,
        "session_id": session_id,
        "postgres_checkpointing": is_postgres_checkpointing_enabled(),
        "checkpoints": items,
    }


# --- Kanban Plugin REST API (hermes-agent v1.0.7 contract) ---


@app.get("/api/plugins/kanban/boards")
async def kanban_list_boards():
    state = store.load()
    boards = [
        {"slug": b["slug"], "name": b["name"], "description": b.get("description", ""), "task_count": len(b["tasks"])}
        for b in state["boards"].values()
    ]
    cur = state.get("current_board")
    if cur not in state["boards"]:
        cur = next(iter(state["boards"].keys()), "glassreef")
    return {"boards": boards, "current": cur}


@app.post("/api/plugins/kanban/boards")
async def kanban_create_board(request: Request):
    _require_tenant_admin(request)
    body = await request.json()
    slug = body.get("slug", "glassreef")
    state = store.load()
    if slug not in state["boards"]:
        state["boards"][slug] = {
            "slug": slug,
            "name": body.get("name") or slug,
            "description": body.get("description", ""),
            "columns": ["backlog", "in_progress", "review", "done"],
            "tasks": [],
        }
        store.save(state)
    b = state["boards"][slug]
    return {"board": {"slug": b["slug"], "name": b["name"], "description": b.get("description", "")}, "current": slug}


_LEGACY_COLUMN_MAP = {
    "backlog": "todo",
    "in_progress": "running",
}


@app.get("/api/plugins/kanban/board")
async def kanban_get_board(request: Request, board: str = Query("glassreef")):
    tenant_id = _request_tenant_id(request)
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    rel_tasks = list_kanban_tasks_pg(tenant_id, b["slug"])
    task_list = rel_tasks if rel_tasks else b["tasks"]
    default_cols = ["triage", "todo", "ready", "running", "review", "blocked", "done"]
    columns: dict[str, list[dict[str, Any]]] = {col: [] for col in default_cols}
    for t in task_list:
        raw_col = str(t.get("status") or "todo").strip().lower()
        col = _LEGACY_COLUMN_MAP.get(raw_col, raw_col)
        item = dict(t)
        item["status"] = col
        if "comment_count" not in item:
            item["comment_count"] = len(item.get("comments") or [])
        columns.setdefault(col, []).append(item)
    return {"board": b["slug"], "name": b["name"], "columns": columns}


@app.get("/api/plugins/kanban/tasks/{task_id}")
async def kanban_get_task(task_id: str, request: Request, board: str = Query("glassreef")):
    tenant_id = _request_tenant_id(request)
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    rel_tasks = list_kanban_tasks_pg(tenant_id, b["slug"])
    task_list = rel_tasks if rel_tasks else b["tasks"]
    for t in task_list:
        if t["id"].upper() == task_id.upper():
            return {"task": t, "comments": t.get("comments", []), "runs": []}
    raise HTTPException(status_code=404, detail="Task not found")


# --- Durable Kanban Auto-Dispatcher (Postgres Outbox + Cloud Tasks / Local Worker) ---


def _resolve_dispatch_profile(state: dict[str, Any], assignee: str | None) -> str:
    profiles = state.get("profiles") or {}
    if assignee and assignee in profiles:
        return assignee
    for candidate in ("factory-runner", "reef", "default"):
        if candidate in profiles:
            return candidate
    if profiles:
        return next(iter(profiles.keys()))
    return assignee or "reef"


async def _execute_cron_routine_job(
    *,
    tenant_id: str,
    job_id: str,
    cron_id: str,
    sponsor_sub: str | None,
) -> dict[str, Any]:
    """Execute a scheduled user/blueprint routine and deliver its report into Routine Inbox."""
    state = store.load()
    cron_job = next((j for j in state.get("cron_jobs", []) if j.get("id") == cron_id), None)
    if not cron_job:
        complete_durable_job(tenant_id, job_id, "succeeded", "Cron routine deleted before execution")
        return {"ok": True, "skipped": True, "reason": "cron_not_found"}
    if cron_job.get("paused"):
        complete_durable_job(tenant_id, job_id, "succeeded", "Cron routine paused before execution")
        return {"ok": True, "skipped": True, "reason": "cron_paused"}

    prof = _resolve_dispatch_profile(state, cron_job.get("profile"))
    now_ms = _now_ms()
    cron_sid = f"cron-{cron_id}-{now_ms}"
    state.setdefault("sessions", {})[cron_sid] = {
        "id": cron_sid,
        "profile": prof,
        "source": "cron",
        "title": str(cron_job.get("name") or cron_id),
        "created_at": now_ms,
        "updated_at": now_ms,
        "messages": [
            {
                "id": f"msg-cron-prompt-{now_ms}",
                "role": "user",
                "content": f"[Scheduled Routine: {cron_job.get('name', cron_id)}]\n{cron_job.get('prompt', '')}",
                "created_at": now_ms,
            }
        ],
    }
    store.save(state)

    async def _noop_emit(_ev: str, _payload: dict[str, Any]) -> None:
        return None

    async def _queue_cron_approval(req_info: dict[str, Any]) -> dict[str, Any]:
        await start_durable_approval_graph(
            profile_name=prof,
            tool_name=str(req_info.get("tool_name") or "approval_required"),
            arguments=dict(req_info.get("arguments") or {}),
            summary=str(req_info.get("description") or req_info.get("title") or f"Routine {cron_id} requested approval"),
            risk_tier=str(req_info.get("risk_tier") or "medium"),
        )
        return {"decision": "deny", "queued_durable_approval": True}

    reply = await run_fast_langgraph_chat(
        profile_name=prof,
        session_id=cron_sid,
        user_text=str(cron_job.get("prompt") or "Run scheduled routine summary."),
        emit_event=_noop_emit,
        request_approval=_queue_cron_approval,
    )

    fresh = store.load()
    if cron_sid in fresh.get("sessions", {}):
        fresh["sessions"][cron_sid]["source"] = "cron"
        fresh["sessions"][cron_sid]["title"] = str(cron_job.get("name") or cron_id)
    for j in fresh.get("cron_jobs", []):
        if j.get("id") == cron_id:
            j["last_run"] = _now_ms()
            j["last_run_at"] = _now_ms()
            j["last_status"] = "completed"
            j["last_output"] = (reply or "")[:2000]
            j["last_session_id"] = cron_sid
    store.save(fresh)
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="agent",
        actor_id=prof,
        sponsor_sub=sponsor_sub,
        event_type="cron.routine.run",
        target=cron_id,
        risk_tier="write",
        decision="allow",
        metadata={"job_id": job_id, "session_id": cron_sid},
    )
    complete_durable_job(tenant_id, job_id, "succeeded")
    return {"ok": True, "job_id": job_id, "cron_id": cron_id, "session_id": cron_sid, "status": "succeeded"}


def _block_card_on_gate(
    task: dict[str, Any], violations: tuple[str, ...], *, author: str, attempted: str, now_ms: int
) -> None:
    """Park a card in `blocked` when the dispatcher's own status step is refused by `gates.py`."""
    task["status"] = "blocked"
    task["latest_summary"] = f"Blocked by transition gate before `{attempted}`"[:180]
    task["updated_at"] = now_ms
    task.setdefault("comments", []).append(
        {
            "author": author,
            "body": f"Dispatcher could not move this card to `{attempted}`; transition gate refused:\n"
            + "\n".join(f"- {v}" for v in violations),
            "created_at": now_ms,
        }
    )


async def _execute_dispatch_job(tenant_id: str, job_id: str) -> dict[str, Any]:
    """Claim and execute a durable Kanban or Cron Routine dispatch job with lease heartbeats."""
    from state_store import _ACTIVE_SPONSOR_CTX, _ACTIVE_TENANT_CTX

    job = claim_durable_job(tenant_id, job_id)
    if not job:
        return {"ok": True, "skipped": True, "reason": "already_claimed_or_finished", "job_id": job_id}

    job_kind = str(job.get("job_kind") or "kanban_card")
    board_slug = str(job["board_slug"])
    task_id = str(job["task_id"])
    sponsor_sub = job.get("sponsor_sub")
    prof = str(job.get("assigned_profile") or "factory-runner")

    tenant_tok = set_active_tenant_id(tenant_id)
    sponsor_tok = set_active_sponsor_sub(sponsor_sub)

    stop_heartbeat = asyncio.Event()

    async def _lease_heartbeat() -> None:
        while not stop_heartbeat.is_set():
            try:
                await asyncio.wait_for(stop_heartbeat.wait(), timeout=60.0)
            except asyncio.TimeoutError:
                heartbeat_durable_job(tenant_id, job_id)

    hb_task = asyncio.create_task(_lease_heartbeat())
    try:
        if job_kind == "cron_routine":
            return await _execute_cron_routine_job(
                tenant_id=tenant_id,
                job_id=job_id,
                cron_id=task_id,
                sponsor_sub=sponsor_sub,
            )

        state = store.load()
        b = state.get("boards", {}).get(board_slug) or next(iter(state.get("boards", {}).values()), None)
        if not b:
            complete_durable_job(tenant_id, job_id, "failed", "Board not found")
            return {"ok": False, "error": "board_not_found"}
        task = next((t for t in b.get("tasks", []) if str(t.get("id", "")).upper() == task_id.upper()), None)
        if not task:
            complete_durable_job(tenant_id, job_id, "succeeded", "Task deleted before execution")
            return {"ok": True, "skipped": True, "reason": "task_not_found"}
        cur_status = str(task.get("status") or "").strip().lower()
        if cur_status not in ("ready", "running"):
            complete_durable_job(tenant_id, job_id, "succeeded", f"Task already in {cur_status}")
            return {"ok": True, "skipped": True, "reason": f"status_{cur_status}"}

        prof = _resolve_dispatch_profile(state, task.get("assignee") or prof)
        now_ms = _now_ms()
        # The dispatcher is a mover like any other: a card that reached `ready` without passing the
        # gates (direct state edit, scope removed after queuing, legacy data) must not start running.
        gate = evaluate_transition(task, "running", gate_policy=state.get("gate_policy"))
        if not gate.allowed:
            _block_card_on_gate(task, gate.violations, author=prof, attempted="running", now_ms=now_ms)
            store.save(state)
            record_audit_event(
                tenant_id=tenant_id,
                actor_type="agent",
                actor_id=prof,
                sponsor_sub=sponsor_sub,
                event_type="kanban.transition",
                target=f"{cur_status}->running",
                risk_tier="write",
                decision="deny",
                card_id=task["id"],
                metadata={"job_id": job_id, "violations": list(gate.violations)},
            )
            complete_durable_job(tenant_id, job_id, "succeeded", "Blocked by transition gate")
            return {
                "ok": True,
                "skipped": True,
                "reason": "blocked_by_gate",
                "blocked_by_gate": True,
                "violations": list(gate.violations),
            }
        task["status"] = "running"
        task["assignee"] = prof
        task["latest_summary"] = f"Picked up by {prof} — running..."
        task["updated_at"] = now_ms
        task.setdefault("comments", []).append(
            {
                "author": prof,
                "body": f"Auto-dispatched to `{prof}` (job `{job_id}`, attempt {job.get('attempts', 1)}). Starting execution.",
                "created_at": now_ms,
            }
        )
        store.save(state)
        record_audit_event(
            tenant_id=tenant_id,
            actor_type="agent",
            actor_id=prof,
            sponsor_sub=sponsor_sub,
            event_type="kanban.dispatch",
            target=f"{board_slug}/{task_id}",
            risk_tier="write",
            decision="allow",
            card_id=task["id"],
            metadata={"job_id": job_id, "attempt": job.get("attempts", 1), "from": cur_status, "to": "running"},
        )

        existing_comments = "\n".join(
            f"- {c.get('author', 'user')}: {c.get('body', '')}"
            for c in (task.get("comments") or [])[-6:]
        )
        prompt = (
            f"You have been automatically dispatched Kanban card `{task['id']}` on board `{b['slug']}`.\n"
            f"Title: {task.get('title', '')}\n"
            f"Acceptance criteria / body:\n{task.get('body') or '(none provided)'}\n"
            + (f"\nRecent comments:\n{existing_comments}\n" if existing_comments else "")
            + "\nExecute this card using your available tools (GitHub, MCP, memory, etc.). "
            "Provide a concise, concrete summary of what you completed or found, and any next steps for human review."
        )

        approval_requested = False

        async def _noop_emit(_ev: str, _payload: dict[str, Any]) -> None:
            return None

        async def _queue_card_approval(req_info: dict[str, Any]) -> dict[str, Any]:
            nonlocal approval_requested
            approval_requested = True
            await start_durable_approval_graph(
                profile_name=prof,
                tool_name=str(req_info.get("tool_name") or "approval_required"),
                arguments=dict(req_info.get("arguments") or {}),
                summary=str(req_info.get("description") or req_info.get("title") or f"Card {task_id} requested approval"),
                risk_tier=str(req_info.get("risk_tier") or "medium"),
                card_id=str(task["id"]),
                board_slug=str(b["slug"]),
            )
            return {"decision": "deny", "queued_durable_approval": True}

        session_id = f"kanban-{task['id'].lower()}-{now_ms}"
        reply = await run_fast_langgraph_chat(
            profile_name=prof,
            session_id=session_id,
            user_text=prompt,
            emit_event=_noop_emit,
            request_approval=_queue_card_approval,
        )

        fresh = store.load()
        fb = fresh.get("boards", {}).get(board_slug) or next(iter(fresh.get("boards", {}).values()), None)
        if fb:
            ft = next((t for t in fb.get("tasks", []) if str(t.get("id", "")).upper() == task_id.upper()), None)
            if ft:
                done_ms = _now_ms()
                clean_reply = (reply or "").strip() or f"{prof} finished execution."
                ft.setdefault("comments", []).append(
                    {
                        "author": prof,
                        "body": clean_reply,
                        "created_at": done_ms,
                    }
                )
                first_line = next((ln.strip() for ln in clean_reply.splitlines() if ln.strip()), clean_reply)
                ft["latest_summary"] = first_line[:180]
                ft["updated_at"] = done_ms

                if str(ft.get("status") or "").strip().lower() == "running":
                    next_status = "blocked" if approval_requested else "review"
                    if next_status == "review" and not ft.get("evidence"):
                        ft["evidence"] = {
                            "summary": clean_reply[:400],
                            "builder": prof,
                            "recorded_at": done_ms,
                        }
                    gate = evaluate_transition(ft, next_status, gate_policy=fresh.get("gate_policy"))
                    if gate.allowed:
                        ft["status"] = next_status
                    else:
                        _block_card_on_gate(ft, gate.violations, author=prof, attempted=next_status, now_ms=done_ms)
                    record_audit_event(
                        tenant_id=tenant_id,
                        actor_type="agent",
                        actor_id=prof,
                        sponsor_sub=sponsor_sub,
                        event_type="kanban.transition",
                        target=f"running->{next_status}",
                        risk_tier="write",
                        decision="allow" if gate.allowed else "deny",
                        card_id=ft["id"],
                        metadata=None if gate.allowed else {"violations": list(gate.violations)},
                    )
                store.save(fresh)

        complete_durable_job(tenant_id, job_id, "succeeded")
        return {"ok": True, "job_id": job_id, "task_id": task_id, "status": "succeeded"}
    except Exception as exc:
        logger.exception("Kanban dispatch job %s (%s/%s) failed: %s", job_id, board_slug, task_id, exc)
        complete_durable_job(tenant_id, job_id, "failed", str(exc)[:500])
        try:
            fresh = store.load()
            fb = fresh.get("boards", {}).get(board_slug) or next(iter(fresh.get("boards", {}).values()), None)
            if fb:
                ft = next((t for t in fb.get("tasks", []) if str(t.get("id", "")).upper() == task_id.upper()), None)
                if ft:
                    err_ms = _now_ms()
                    ft["status"] = "blocked"
                    ft["latest_summary"] = f"Dispatch error: {str(exc)[:140]}"
                    ft["updated_at"] = err_ms
                    ft.setdefault("comments", []).append(
                        {
                            "author": prof,
                            "body": f"Auto-dispatch failed (job `{job_id}`): {exc}",
                            "created_at": err_ms,
                        }
                    )
                    store.save(fresh)
            record_audit_event(
                tenant_id=tenant_id,
                actor_type="agent",
                actor_id=prof,
                sponsor_sub=sponsor_sub,
                event_type="kanban.dispatch",
                target=f"{board_slug}/{task_id}",
                risk_tier="write",
                decision="error",
                card_id=task_id,
                metadata={"job_id": job_id, "error": str(exc)[:300]},
            )
        except Exception:
            pass
        return {"ok": False, "job_id": job_id, "error": str(exc)[:300]}
    finally:
        stop_heartbeat.set()
        hb_task.cancel()
        _ACTIVE_SPONSOR_CTX.reset(sponsor_tok)
        _ACTIVE_TENANT_CTX.reset(tenant_tok)


def _schedule_card_dispatch(
    tenant_id: str,
    board_slug: str,
    task_id: str,
    sponsor_sub: str | None = None,
    assignee: str | None = None,
    public_base_url: str = "",
) -> bool:
    """Synchronous trigger helper (used by sync MCP tools); schedules durable enqueue on the event loop."""
    if os.getenv("GLASSREEF_DISABLE_AUTO_DISPATCH", "").lower() in ("1", "true", "yes"):
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    state = store.load()
    prof = _resolve_dispatch_profile(state, assignee)

    async def _kick() -> None:
        await enqueue_and_trigger_dispatch(
            tenant_id=tenant_id,
            board_slug=board_slug,
            task_id=task_id,
            assigned_profile=prof,
            sponsor_sub=sponsor_sub,
            public_base_url=public_base_url or PUBLIC_BASE_URL,
            local_executor=_execute_dispatch_job,
        )

    loop.create_task(_kick())
    return True


async def _dispatch_from_agent_tool(
    *,
    tenant_id: str,
    board_slug: str,
    task_id: str,
    assignee: str | None,
    sponsor_sub: str | None = None,
) -> dict[str, Any]:
    state = store.load()
    prof = _resolve_dispatch_profile(state, assignee)
    job, dispatched = await enqueue_and_trigger_dispatch(
        tenant_id=tenant_id,
        board_slug=board_slug,
        task_id=task_id,
        assigned_profile=prof,
        sponsor_sub=sponsor_sub,
        public_base_url=PUBLIC_BASE_URL,
        local_executor=_execute_dispatch_job,
    )
    return {
        "dispatched": dispatched,
        "dispatch_job_id": job["job_id"] if job else None,
        "assigned_profile": prof,
    }


register_kanban_dispatcher(_dispatch_from_agent_tool)
register_webhook_dispatcher(_dispatch_from_agent_tool)
register_mcp_card_dispatcher(_schedule_card_dispatch)


@app.post("/internal/dispatch/{job_id}")
async def internal_dispatch_worker(job_id: str, request: Request):
    """Cloud Tasks / internal worker callback — executes a durable Kanban dispatch job synchronously."""
    tenant_id = request.headers.get("x-glassreef-tenant-id", "").strip()
    sig = request.headers.get("x-glassreef-dispatch-sig", "").strip()
    if not verify_dispatch_signature(job_id, tenant_id, sig):
        raise HTTPException(status_code=401, detail="Invalid or missing dispatch signature")
    return await _execute_dispatch_job(tenant_id, job_id)


@app.get("/api/plugins/kanban/dispatch/jobs")
async def kanban_list_dispatch_jobs(request: Request, limit: int = Query(50, ge=1, le=200)):
    """List durable Kanban dispatch jobs for the active tenant."""
    tenant_id = _request_tenant_id(request)
    return {"jobs": list_durable_jobs(tenant_id, limit=limit)}


@app.post("/api/plugins/kanban/dispatch")
async def kanban_dispatch_sweep(request: Request, board: str | None = Query(None)):
    """Reclaim stale leases and dispatch any queued `ready` Kanban cards not already in-flight."""
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    sponsor_sub = getattr(auth_ctx, "email", None) or getattr(auth_ctx, "subject", None)
    public_base = _resolve_public_base(request)
    reclaimed = reclaim_stale_jobs(tenant_id)
    state = store.load()
    boards_map = state.get("boards", {})
    target_boards = [boards_map[board]] if (board and board in boards_map) else list(boards_map.values())
    dispatched: list[str] = []
    for b in target_boards:
        slug = b.get("slug") or "software-factory"
        for t in b.get("tasks", []):
            if str(t.get("status") or "").strip().lower() == "ready":
                prof = _resolve_dispatch_profile(state, t.get("assignee"))
                _, created = await enqueue_and_trigger_dispatch(
                    tenant_id=tenant_id,
                    board_slug=slug,
                    task_id=t["id"],
                    assigned_profile=prof,
                    sponsor_sub=sponsor_sub,
                    public_base_url=public_base,
                    local_executor=_execute_dispatch_job,
                )
                if created:
                    dispatched.append(t["id"])
    return {
        "ok": True,
        "dispatched": dispatched,
        "count": len(dispatched),
        "reclaimed": [r.get("job_id") for r in reclaimed],
    }


@app.post("/api/plugins/kanban/tasks")
async def kanban_create_task(request: Request, board: str = Query("glassreef")):
    body = await request.json()
    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    sponsor_sub = getattr(auth_ctx, "email", None) or getattr(auth_ctx, "subject", None)
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    now = _now_ms()
    max_num = 100
    for existing in b["tasks"]:
        eid = str(existing.get("id") or "")
        if "-" in eid:
            try:
                max_num = max(max_num, int(eid.rsplit("-", 1)[1]))
            except ValueError:
                pass
    initial_status = "triage" if body.get("triage") else str(body.get("status") or "todo").strip().lower()
    task = {
        "id": f"REEF-{max_num + 1}",
        "title": body.get("title", "Untitled Task"),
        "body": body.get("body", ""),
        "status": initial_status,
        "priority": body.get("priority", 2),
        "assignee": body.get("assignee", "reef"),
        "created_at": now,
        "updated_at": now,
        "comments": [],
    }
    # Creating a card directly in a later column is a transition into it: same gates as PATCH.
    force_override = bool(body.get("force_override", False))
    if force_override:
        _require_tenant_admin(request)
    gate = evaluate_creation(task, force_override=force_override, gate_policy=state.get("gate_policy"))
    if not gate.allowed:
        record_audit_event(
            tenant_id=tenant_id,
            actor_type="human",
            actor_id=str(sponsor_sub or "operator"),
            sponsor_sub=getattr(auth_ctx, "subject", None),
            event_type="kanban.transition",
            target=f"create->{initial_status}",
            risk_tier="write",
            decision="deny",
            metadata={"violations": list(gate.violations)},
        )
        raise HTTPException(
            status_code=409,
            detail={
                "blocked_by_gate": True,
                "from": "todo",
                "to": initial_status,
                "violations": list(gate.violations),
            },
        )
    b["tasks"].append(task)
    store.save(state)
    dispatched = False
    dispatch_job_id: str | None = None
    if initial_status == "ready" and body.get("auto_dispatch", True) is not False:
        prof = _resolve_dispatch_profile(state, task.get("assignee"))
        job, dispatched = await enqueue_and_trigger_dispatch(
            tenant_id=tenant_id,
            board_slug=b["slug"],
            task_id=task["id"],
            assigned_profile=prof,
            sponsor_sub=sponsor_sub,
            public_base_url=_resolve_public_base(request),
            local_executor=_execute_dispatch_job,
        )
        dispatch_job_id = job["job_id"] if job else None
    return {"task": task, "dispatched": dispatched, "dispatch_job_id": dispatch_job_id}


@app.patch("/api/plugins/kanban/tasks/{task_id}")
async def kanban_update_task(task_id: str, request: Request, board: str = Query("glassreef")):
    body = await request.json()
    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    sponsor_sub = getattr(auth_ctx, "email", None) or getattr(auth_ctx, "subject", None)
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    for t in b["tasks"]:
        if t["id"].upper() == task_id.upper():
            previous_status = str(t.get("status") or "").strip().lower()
            is_human_admin = (
                auth_ctx is not None
                and auth_ctx.authenticated
                and getattr(auth_ctx, "actor_type", "human") == "human"
                and bool({"owner", "admin"}.intersection(auth_ctx.roles or ()))
            )
            if body.get("human_triaged") is True:
                _require_tenant_admin(request)
                t["human_triaged"] = True
            elif (
                is_human_admin
                and previous_status == "triage"
                and str(t.get("source") or "").strip().lower() == "external_commons"
                and "status" in body
                and body["status"] is not None
                and str(body["status"]).strip().lower() != "triage"
            ):
                # Human owner/admin explicitly dragging a quarantined card out of Triage in the UI
                # constitutes human triage; agents and non-admin members remain blocked by gates.py.
                t["human_triaged"] = True
                t["human_triaged_by"] = str(sponsor_sub or auth_ctx.user_id)
                record_audit_event(
                    tenant_id=tenant_id,
                    actor_type="human",
                    actor_id=str(sponsor_sub or auth_ctx.user_id),
                    sponsor_sub=getattr(auth_ctx, "subject", None),
                    event_type="kanban.quarantine.human_triaged",
                    target=f"triage->{body['status']}",
                    risk_tier="write",
                    decision="allow",
                    card_id=t["id"],
                    metadata={"source": "external_commons"},
                )
            if "status" in body and body["status"] is not None:
                force_override = bool(body.get("force_override", False))
                if force_override:
                    _require_tenant_admin(request)
                # Gate the card as it will be after this request: `title`/`body` in the same payload are
                # applied below, so they must not be able to blank the scope after the gate has passed.
                candidate = {**t, **{f: body[f] for f in ("title", "body") if body.get(f) is not None}}
                gate = evaluate_transition(
                    candidate,
                    str(body["status"]),
                    force_override=force_override,
                    gate_policy=state.get("gate_policy"),
                )
                actor_id = getattr(auth_ctx, "email", None) or getattr(auth_ctx, "subject", None) or "operator"
                if not gate.allowed:
                    record_audit_event(
                        tenant_id=tenant_id,
                        actor_type="human",
                        actor_id=str(actor_id),
                        sponsor_sub=getattr(auth_ctx, "subject", None),
                        event_type="kanban.transition",
                        target=f"{t['status']}->{body['status']}",
                        risk_tier="write",
                        decision="deny",
                        card_id=t["id"],
                        metadata={"violations": list(gate.violations)},
                    )
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "blocked_by_gate": True,
                            "card_id": t["id"],
                            "from": t["status"],
                            "to": body["status"],
                            "violations": list(gate.violations),
                        },
                    )
                record_audit_event(
                    tenant_id=tenant_id,
                    actor_type="human",
                    actor_id=str(actor_id),
                    sponsor_sub=getattr(auth_ctx, "subject", None),
                    event_type="kanban.transition",
                    target=f"{t['status']}->{body['status']}",
                    risk_tier="write",
                    decision="allow",
                    card_id=t["id"],
                )
            for field in ("status", "assignee", "title", "body", "priority"):
                if field in body and body[field] is not None:
                    t[field] = body[field]
            t["updated_at"] = _now_ms()
            store.save(state)
            new_status = str(t.get("status") or "").strip().lower()
            dispatched = False
            dispatch_job_id: str | None = None
            if new_status == "ready" and previous_status != "ready" and body.get("auto_dispatch", True) is not False:
                prof = _resolve_dispatch_profile(state, t.get("assignee"))
                job, dispatched = await enqueue_and_trigger_dispatch(
                    tenant_id=tenant_id,
                    board_slug=b["slug"],
                    task_id=t["id"],
                    assigned_profile=prof,
                    sponsor_sub=sponsor_sub,
                    public_base_url=_resolve_public_base(request),
                    local_executor=_execute_dispatch_job,
                )
                dispatch_job_id = job["job_id"] if job else None
            return {"task": t, "dispatched": dispatched, "dispatch_job_id": dispatch_job_id}
    raise HTTPException(status_code=404, detail="Task not found")


@app.delete("/api/plugins/kanban/tasks/{task_id}")
async def kanban_delete_task(task_id: str, request: Request, board: str = Query("glassreef")):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    before = len(b["tasks"])
    b["tasks"] = [t for t in b["tasks"] if t["id"].upper() != task_id.upper()]
    deleted_pg = delete_kanban_task_pg(tenant_id, task_id, b["slug"])
    if len(b["tasks"]) == before and deleted_pg == 0:
        raise HTTPException(status_code=404, detail="Task not found")
    store.save(state)
    record_audit_event(
        tenant_id=tenant_id,
        dept_id=tenant_id,
        actor_type="human",
        actor_id=_verified_actor_label(request, "operator"),
        event_type="kanban.delete_task",
        target=task_id,
        risk_tier="write",
        decision="allow",
        metadata={"board": b["slug"]},
    )
    return {"ok": True, "deleted": task_id}


@app.post("/api/plugins/kanban/tasks/{task_id}/comments")
async def kanban_add_comment(task_id: str, request: Request, board: str = Query("glassreef")):
    body = await request.json()
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    author = (
        _verified_actor_label(request, "user")
        if is_oidc_enabled()
        else str(body.get("author") or "user")
    )
    for t in b["tasks"]:
        if t["id"].upper() == task_id.upper():
            t.setdefault("comments", []).append(
                {"author": author, "body": body.get("body", ""), "created_at": _now_ms()}
            )
            t["updated_at"] = _now_ms()
            store.save(state)
            return {"ok": True}
    raise HTTPException(status_code=404, detail="Task not found")


# --- Sessions, Cron, Skills, MCP & Usage ---


@app.get("/api/sessions")
async def list_sessions(
    request: Request,
    profile: str | None = None,
    archived: str | None = None,
    include_deleted: bool = False,
    limit: int | None = None,
):
    if include_deleted:
        _require_tenant_admin(request)
    state = store.load()
    out = []
    for s in state["sessions"].values():
        if profile and s.get("profile") != profile:
            continue
        is_deleted = bool(s.get("deleted", False))
        if is_deleted and not include_deleted:
            continue
        is_archived = bool(s.get("archived", False))
        if archived == "exclude" and is_archived:
            continue
        if archived == "only" and not is_archived:
            continue
        msgs = s.get("messages", [])
        item: dict[str, Any] = {
            "id": s["id"],
            "session_id": s["id"],
            "stored_session_id": s["id"],
            "resolved_id": s["id"],
            "profile": s["profile"],
            "profile_name": s["profile"],
            "source": s.get("source"),
            "created_source": s.get("source"),
            "title": s.get("title", "GlassReef Chat"),
            "preview": msgs[-1]["content"][:160] if msgs else "",
            "pinned": bool(s.get("pinned", False)),
            "archived": is_archived,
            "revision": int(s.get("revision", 1)),
            "started_at": s.get("created_at", _now_ms()),
            "last_active": s.get("updated_at", _now_ms()),
            "ended_at": s.get("updated_at", _now_ms()),
            "message_count": len(msgs),
        }
        if include_deleted:
            item["deleted"] = is_deleted
            item["deleted_at"] = s.get("deleted_at")
            item["deleted_by"] = s.get("deleted_by")
        out.append(item)
    out.sort(key=lambda item: item["last_active"], reverse=True)
    if limit is not None and limit > 0:
        out = out[:limit]
    return {"sessions": out}


@app.patch("/api/sessions/{session_id}")
async def patch_session(session_id: str, request: Request):
    body = await request.json()
    tenant_id = _request_tenant_id(request)
    actor_id = _verified_actor_label(request, "operator")
    state = store.load()
    s = state["sessions"].get(session_id)
    if not s or s.get("deleted"):
        raise HTTPException(status_code=404, detail="Session not found")

    current_rev = int(s.get("revision", 1))
    expected_rev = body.get("expected_revision")
    if expected_rev is not None and int(expected_rev) != current_rev:
        return JSONResponse(
            status_code=409,
            content={
                "session_id": session_id,
                "revision": current_rev,
                "detail": "Revision conflict",
            },
        )

    prev_archived = bool(s.get("archived", False))
    if "title" in body and isinstance(body["title"], str) and body["title"].strip():
        s["title"] = body["title"].strip()
    if "pinned" in body:
        s["pinned"] = bool(body["pinned"])
    if "archived" in body:
        s["archived"] = bool(body["archived"])
    s["revision"] = current_rev + 1
    s["updated_at"] = _now_ms()
    store.save(state)

    if "archived" in body and bool(body["archived"]) != prev_archived:
        record_audit_event(
            tenant_id=tenant_id,
            dept_id=tenant_id,
            actor_type="human",
            actor_id=actor_id,
            event_type="session.archive" if s["archived"] else "session.restore",
            target=session_id,
            risk_tier="write",
            decision="allow",
            metadata={"profile": s.get("profile"), "revision": s["revision"]},
        )

    return {
        "ok": True,
        "session_id": session_id,
        "revision": s["revision"],
        "title": s.get("title", "GlassReef Chat"),
        "pinned": bool(s.get("pinned", False)),
        "archived": bool(s.get("archived", False)),
    }


@app.delete("/api/sessions/{session_id}")
async def delete_session(
    session_id: str,
    request: Request,
    expected_revision: int | None = None,
):
    """Soft-delete a chat session for governance and compliance retention."""
    tenant_id = _request_tenant_id(request)
    actor_id = _verified_actor_label(request, "operator")
    state = store.load()
    s = state["sessions"].get(session_id)
    if not s:
        return {"ok": True, "session_id": session_id, "deleted": False, "soft_deleted": True}
    if s.get("deleted"):
        return {
            "ok": True,
            "session_id": session_id,
            "deleted": True,
            "soft_deleted": True,
            "deleted_at": s.get("deleted_at"),
        }

    current_rev = int(s.get("revision", 1))
    if expected_revision is not None and int(expected_revision) != current_rev:
        return JSONResponse(
            status_code=409,
            content={
                "session_id": session_id,
                "revision": current_rev,
                "detail": "Revision conflict",
            },
        )

    now = _now_ms()
    s["deleted"] = True
    s["deleted_at"] = now
    s["deleted_by"] = actor_id
    s["archived"] = True
    s["revision"] = current_rev + 1
    s["updated_at"] = now
    state["usage"]["total_sessions"] = sum(
        1 for sess in state["sessions"].values() if not sess.get("deleted")
    )
    store.save(state)
    record_audit_event(
        tenant_id=tenant_id,
        dept_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="session.soft_delete",
        target=session_id,
        risk_tier="write",
        decision="allow",
        metadata={
            "profile": s.get("profile"),
            "title": s.get("title"),
            "message_count": len(s.get("messages", [])),
            "deleted_at": now,
        },
    )
    return {
        "ok": True,
        "session_id": session_id,
        "deleted": True,
        "soft_deleted": True,
        "deleted_at": now,
    }


@app.get("/api/sessions/{session_id}/messages")
async def get_session_messages(session_id: str, request: Request):
    tenant_id = _request_tenant_id(request)
    rel_msgs = list_chat_messages_pg(tenant_id, session_id)
    if rel_msgs:
        return {"messages": rel_msgs}
    state = store.load()
    s = state["sessions"].get(session_id)
    return {"messages": s.get("messages", []) if s else []}


@app.get("/api/cron/jobs")
async def list_cron_jobs():
    state = store.load()
    return {"jobs": state.get("cron_jobs", [])}


@app.post("/api/cron/jobs")
async def create_cron_job_rest(request: Request):
    _require_tenant_admin(request)
    body = await request.json()
    state = store.load()
    job = {
        "id": f"cron-{secrets.token_hex(4)}",
        "name": body.get("name", "Scheduled Routine"),
        "profile": body.get("profile", "reef"),
        "schedule": body.get("schedule", "0 9 * * 1-5"),
        "prompt": body.get("prompt", ""),
        "paused": False,
        "last_run_at": None,
        "last_status": "idle",
    }
    state.setdefault("cron_jobs", []).append(job)
    store.save(state)
    return {"ok": True, "job": job}


@app.put("/api/cron/jobs/{job_id}")
async def update_cron_job_rest(job_id: str, request: Request):
    _require_tenant_admin(request)
    body = await request.json()
    state = store.load()
    for j in state.get("cron_jobs", []):
        if j["id"] == job_id:
            for field in ("name", "schedule", "prompt", "profile"):
                if field in body and body[field] is not None:
                    j[field] = body[field]
            store.save(state)
            return {"ok": True, "job": j}
    raise HTTPException(status_code=404, detail="Cron job not found")


@app.post("/api/cron/jobs/{job_id}/pause")
async def pause_cron_job(job_id: str, request: Request):
    _require_tenant_admin(request)
    state = store.load()
    for j in state.get("cron_jobs", []):
        if j["id"] == job_id:
            j["paused"] = True
            store.save(state)
            return {"ok": True, "job": j}
    raise HTTPException(status_code=404, detail="Cron job not found")


@app.post("/api/cron/jobs/{job_id}/resume")
async def resume_cron_job(job_id: str, request: Request):
    _require_tenant_admin(request)
    state = store.load()
    for j in state.get("cron_jobs", []):
        if j["id"] == job_id:
            j["paused"] = False
            store.save(state)
            return {"ok": True, "job": j}
    raise HTTPException(status_code=404, detail="Cron job not found")


@app.delete("/api/cron/jobs/{job_id}")
async def delete_cron_job(job_id: str, request: Request):
    _require_tenant_admin(request)
    state = store.load()
    before = len(state.get("cron_jobs", []))
    state["cron_jobs"] = [j for j in state.get("cron_jobs", []) if j["id"] != job_id]
    if len(state["cron_jobs"]) == before:
        raise HTTPException(status_code=404, detail="Cron job not found")
    store.save(state)
    return {"ok": True, "deleted": job_id}


@app.post("/api/cron/jobs/{job_id}/trigger")
@app.post("/api/cron/jobs/{job_id}/run")
async def trigger_cron_job(job_id: str, request: Request):
    _require_tenant_admin(request)
    state = store.load()
    job = next((j for j in state.get("cron_jobs", []) if j["id"] == job_id), None)
    if not job:
        raise HTTPException(status_code=404, detail="Cron job not found")
    prof = str(job.get("profile") or "reef")
    now_ms = _now_ms()
    cron_sid = f"cron-{job_id}-{now_ms}"

    # Pre-create the cron delivery session so Routine Inbox links directly to this run
    state.setdefault("sessions", {})[cron_sid] = {
        "id": cron_sid,
        "profile": prof,
        "source": "cron",
        "title": str(job.get("name") or job_id),
        "created_at": now_ms,
        "updated_at": now_ms,
        "messages": [
            {
                "id": f"msg-cron-prompt-{now_ms}",
                "role": "user",
                "content": f"[Scheduled Routine: {job.get('name', job_id)}]\n{job.get('prompt', '')}",
                "created_at": now_ms,
            }
        ],
    }
    store.save(state)

    async def _noop_cron_emit(_ev: str, _payload: dict[str, Any]) -> None:
        return None

    async def _queue_cron_approval(req_info: dict[str, Any]) -> dict[str, Any]:
        # Crons run headlessly: queue a durable Postgres HITL approval instead of blocking
        await start_durable_approval_graph(
            profile_name=prof,
            tool_name=str(req_info.get("tool_name") or "approval_required"),
            arguments=dict(req_info.get("arguments") or {}),
            summary=str(req_info.get("description") or req_info.get("title") or "Routine requested approval"),
            risk_tier=str(req_info.get("risk_tier") or "medium"),
        )
        return {"decision": "deny", "queued_durable_approval": True}

    reply = await run_fast_langgraph_chat(
        profile_name=prof,
        session_id=cron_sid,
        user_text=str(job.get("prompt") or "Run scheduled routine summary."),
        emit_event=_noop_cron_emit,
        request_approval=_queue_cron_approval,
    )

    fresh = store.load()
    if cron_sid in fresh.get("sessions", {}):
        fresh["sessions"][cron_sid]["source"] = "cron"
        fresh["sessions"][cron_sid]["title"] = str(job.get("name") or job_id)
    for j in fresh.get("cron_jobs", []):
        if j["id"] == job_id:
            j["last_run_at"] = _now_ms()
            j["last_status"] = "completed"
            j["last_output"] = reply[:2000]
    store.save(fresh)
    return {"ok": True, "job_id": job_id, "session_id": cron_sid, "output": reply}


# --- GCP Cloud Scheduler Autonomous Self-Learning & Daily Retro Triggers ---

SCHEDULER_TOKEN = os.getenv("GLASSREEF_SCHEDULER_TOKEN", "").strip()


def _verify_scheduler_token(request: Request) -> None:
    expected = os.getenv("GLASSREEF_SCHEDULER_TOKEN", "").strip() or SCHEDULER_TOKEN
    provided = (request.headers.get("x-glassreef-scheduler-token") or "").strip()
    if not expected or not provided or not secrets.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing X-GlassReef-Scheduler-Token")


def _run_daily_retro_cycle(tenant_id: str | None = None) -> dict[str, Any]:
    eff_tenant = (tenant_id or "").strip() or get_active_tenant_id()
    state = store.load()
    tasks: list[dict[str, Any]] = []
    boards = state.get("boards", {})
    board_iter = boards.values() if isinstance(boards, dict) else boards
    for b in board_iter:
        if isinstance(b, dict):
            tasks.extend(b.get("tasks", []))
    if not tasks:
        tasks = state.get("tasks", [])
    by_col: dict[str, int] = {}
    for t in tasks:
        col = str(t.get("column") or t.get("status") or "backlog")
        by_col[col] = by_col.get(col, 0) + 1
    skills = state.get("skills", [])
    active_skills = [s["name"] for s in skills if s.get("status", "active") == "active"]
    draft_skills = [s["name"] for s in skills if s.get("status") == "draft"]
    pending_approvals = [a for a in state.get("approvals", []) if a.get("status") == "pending_human_review"]

    now_iso = datetime.now(timezone.utc).isoformat()
    report = {
        "id": f"retro-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}",
        "tenant_id": eff_tenant,
        "generated_at": now_iso,
        "kanban_counts": by_col,
        "total_cards": len(tasks),
        "active_skills_count": len(active_skills),
        "draft_skills_pending_approval": draft_skills,
        "pending_approvals_count": len(pending_approvals),
        "summary": (
            f"Daily Retro ({now_iso[:10]}): {len(tasks)} Kanban cards ({by_col}), "
            f"{len(active_skills)} active skills, {len(draft_skills)} draft skills awaiting review, "
            f"{len(pending_approvals)} pending human approvals."
        ),
    }
    state.setdefault("retros", []).insert(0, report)
    state["retros"] = state["retros"][:30]

    # Post the Daily Retro report to the Daily Factory Retro room so @reef/ui's Retro tab displays it live
    rooms = state.setdefault("rooms", [])
    retro_room = next(
        (r for r in rooms if "retro" in str(r.get("room_id", "")).lower() or "retro" in str(r.get("name", "")).lower()),
        None,
    )
    now_ms = _now_ms()
    if retro_room is None:
        members = []
        for p_name in ("reef", "factory-qa", "factory-architect"):
            prof = state.get("profiles", {}).get(p_name)
            members.append(
                {
                    "member_id": p_name,
                    "profile": p_name,
                    "handle": p_name,
                    "display_name": prof["display_name"] if prof else p_name,
                }
            )
        retro_room = {
            "room_id": "room-daily-retro",
            "name": "Daily Factory Retro",
            "profile": "reef",
            "members": members,
            "latest_seq": 0,
            "updated_at": now_ms,
            "revision": 1,
        }
        rooms.append(retro_room)
    rid = retro_room["room_id"]
    raw_evts = state.setdefault("room_events", {}).setdefault(rid, [])
    # Prune any legacy events missing payload so @reef/ui renders cleanly
    evts = [e for e in raw_evts if isinstance(e.get("payload"), dict) and "text" in e["payload"]]
    state["room_events"][rid] = evts
    next_seq = (evts[-1]["seq"] if evts else 0) + 1
    evts.append(
        {
            "room_id": rid,
            "seq": next_seq,
            "event_id": f"evt-retro-{secrets.token_hex(4)}",
            "kind": "agent_message",
            "actor": {
                "kind": "agent",
                "id": "reef",
                "profile": "reef",
                "display_name": "GlassReef (Chief of Staff)",
            },
            "payload": {
                "thread_id": "main",
                "text": (
                    f"**{report['summary']}**\n\n"
                    f"- Draft skills awaiting review: `{', '.join(draft_skills) if draft_skills else 'none'}`"
                ),
            },
            "created_at": now_ms,
        }
    )
    retro_room["latest_seq"] = next_seq
    retro_room["updated_at"] = now_ms
    store.save(state)
    add_memory_entry(
        profile_name="reef",
        tier="logbook",
        content=report["summary"],
        visibility="org",
        tenant_id=eff_tenant,
    )
    append_session_event(
        session_id="cron-daily-retro",
        profile_name="reef",
        event_type="cron.daily_retro",
        payload=report,
        tenant_id=eff_tenant,
    )
    return report


@app.get("/api/retros")
async def list_retros():
    state = store.load()
    return {"retros": state.get("retros", [])}


@app.post("/internal/cron/tick")
async def internal_cron_tick(request: Request, window_minutes: int = Query(5, ge=1, le=60)):
    """Unified multi-tenant routine ticker + stale-lease reaper (called by Cloud Scheduler / cron).

    1. Reclaims any expired `running` dispatch jobs across all tenants and re-triggers them.
    2. Evaluates all unpaused user/blueprint routines (`cron_jobs`) due in the current window,
       records `last_scheduled_bucket` to prevent double-fires, and enqueues them into Cloud Tasks.
    """
    _verify_scheduler_token(request)
    from state_store import _ACTIVE_TENANT_CTX

    public_base = _resolve_public_base(request)
    tenant_ids = list_all_tenant_ids_pg()
    reclaimed_ids: list[str] = []
    dispatched_routines: list[dict[str, str]] = []

    for tid in tenant_ids:
        tok = set_active_tenant_id(tid)
        try:
            # 1. Reap stale leases & re-trigger requeued jobs
            reclaimed = reclaim_stale_jobs(tid)
            for r in reclaimed:
                reclaimed_ids.append(str(r.get("job_id")))
                if r.get("status") == "queued" and r.get("job_id"):
                    await trigger_existing_job(
                        job_id=str(r["job_id"]),
                        tenant_id=tid,
                        public_base_url=public_base,
                        local_executor=_execute_dispatch_job,
                    )

            # 2. Evaluate due cron routines for this tenant
            state = store.load()
            dirty = False
            for cron_job in state.get("cron_jobs", []):
                if cron_job.get("paused") or cron_job.get("enabled") is False:
                    continue
                bucket = find_due_cron_bucket(cron_job.get("schedule"), window_minutes=window_minutes)
                if not bucket or cron_job.get("last_scheduled_bucket") == bucket:
                    continue
                cron_job["last_scheduled_bucket"] = bucket
                dirty = True
                prof = _resolve_dispatch_profile(state, cron_job.get("profile"))
                job, created = await enqueue_and_trigger_dispatch(
                    tenant_id=tid,
                    board_slug="__cron__",
                    task_id=str(cron_job.get("id")),
                    assigned_profile=prof,
                    sponsor_sub="system:cron-ticker",
                    public_base_url=public_base,
                    local_executor=_execute_dispatch_job,
                    job_kind="cron_routine",
                )
                if created and job:
                    dispatched_routines.append(
                        {"tenant_id": tid, "cron_id": str(cron_job.get("id")), "job_id": str(job["job_id"])}
                    )
            if dirty:
                store.save(state)
        finally:
            _ACTIVE_TENANT_CTX.reset(tok)

    return {
        "ok": True,
        "tenants_checked": len(tenant_ids),
        "reclaimed_jobs": reclaimed_ids,
        "dispatched_routines": dispatched_routines,
    }


@app.post("/internal/cron/{job_id}/run")
async def internal_scheduler_run(job_id: str, request: Request):
    _verify_scheduler_token(request)
    from state_store import _ACTIVE_TENANT_CTX

    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        pass
    tenant_id = str(body.get("tenant_id") or "").strip() or get_active_tenant_id()
    tok = set_active_tenant_id(tenant_id)
    try:
        if job_id == "self-review-curator":
            outcome = await run_curator_graph(
                force=bool(body.get("force", False)),
                focus=str(body.get("focus") or "scheduled self-review"),
            )
            fresh = store.load()
            for j in fresh.get("cron_jobs", []):
                if "curator" in j.get("id", "").lower() or "self-review" in j.get("name", "").lower():
                    j["last_run_at"] = _now_ms()
                    j["last_status"] = str(outcome.get("action") or outcome.get("status") or "completed")
            store.save(fresh)
            append_session_event(
                session_id="cron-self-review-curator",
                profile_name="reef",
                event_type="cron.self_review_curator",
                payload=outcome,
                tenant_id=tenant_id,
            )
            return {"ok": True, "job_id": job_id, "trigger": "cloud-scheduler", "outcome": outcome}

        if job_id == "audit-gcs-flush":
            exported = export_audit_batch_to_gcs(tenant_id)
            return {"ok": True, "job_id": job_id, "trigger": "cloud-scheduler", **exported}

        if job_id == "daily-retro":
            report = _run_daily_retro_cycle(tenant_id=tenant_id)
            fresh = store.load()
            for j in fresh.get("cron_jobs", []):
                if "retro" in j.get("id", "").lower() or "retro" in j.get("name", "").lower():
                    j["last_run_at"] = _now_ms()
                    j["last_status"] = "completed"
            store.save(fresh)
            return {"ok": True, "job_id": job_id, "trigger": "cloud-scheduler", "report": report}

        return await trigger_cron_job(job_id, request)
    finally:
        _ACTIVE_TENANT_CTX.reset(tok)


# --- Skills Registry & Self-Review Curator ---


@app.get("/api/skills")
async def list_skills():
    state = store.load()
    return {"skills": state.get("skills", [])}


@app.post("/api/skills/{name}/approve")
async def approve_skill(name: str, request: Request):
    _require_tenant_admin(request)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    state = store.load()
    skill = next((s for s in state.get("skills", []) if s["name"].lower() == name.lower()), None)
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    skill["status"] = "active"
    skill["updated_at"] = _now_ms()
    target_profiles = body.get("profiles") or ["reef"]
    for pname in target_profiles:
        if pname in state.get("profiles", {}):
            pskills = state["profiles"][pname].setdefault("skills", [])
            if skill["name"] not in pskills:
                pskills.append(skill["name"])
    store.save(state)
    auth_ctx = getattr(request.state, "auth", None)
    record_audit_event(
        tenant_id=_request_tenant_id(request),
        actor_type="human",
        actor_id=str(getattr(auth_ctx, "email", None) or "operator"),
        sponsor_sub=getattr(auth_ctx, "subject", None),
        event_type="skill.approve",
        target=skill["name"],
        risk_tier="write",
        decision="allow",
    )
    return {"ok": True, "skill": skill}


@app.post("/api/skills/{name}/rollback")
async def rollback_skill(name: str, request: Request):
    _require_tenant_admin(request)
    state = store.load()
    skill = next((s for s in state.get("skills", []) if s["name"].lower() == name.lower()), None)
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    revs = skill.get("revisions", [])
    if len(revs) < 2:
        raise HTTPException(status_code=400, detail="No previous revision to roll back to")
    prev = revs[-2]
    skill["content"] = prev["content"]
    skill["description"] = prev.get("description", skill["description"])
    skill["version"] = prev["version"]
    skill["status"] = "active"
    skill["updated_at"] = _now_ms()
    skill["revisions"] = revs[:-1]
    store.save(state)
    return {"ok": True, "rolled_back_to": prev["version"], "skill": skill}


@app.get("/api/curator/status")
async def curator_status():
    state = store.load()
    return state.get("curator", {"paused": False, "last_status": "idle"})


@app.post("/api/curator/pause")
async def curator_pause(request: Request):
    _require_tenant_admin(request)
    state = store.load()
    c = state.setdefault("curator", {"paused": False})
    c["paused"] = not bool(c.get("paused", False))
    store.save(state)
    return {"ok": True, "paused": c["paused"]}


@app.post("/api/curator/run")
async def curator_run(request: Request, force: bool = Query(True), focus: str = Query("")):
    _require_tenant_admin(request)
    outcome = await run_curator_graph(force=force, focus=focus)
    return {"ok": True, "outcome": outcome}


# --- 3-Tier Postgres + pgvector Memory & Session Search ---


@app.get("/api/memory")
async def api_list_memory(request: Request, tier: str | None = None, profile: str | None = None):
    tenant_id = _request_tenant_id(request)
    return {"tenantId": tenant_id, "memories": list_memories(tier=tier, profile_name=profile, tenant_id=tenant_id)}


@app.post("/api/memory")
async def api_add_memory(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    saved = add_memory_entry(
        profile_name=body.get("profile", "reef"),
        tier=body.get("tier", "lessons"),
        content=body.get("content", ""),
        visibility=body.get("visibility", "org"),
        tenant_id=tenant_id,
    )
    return {"ok": True, "tenantId": tenant_id, "memory": saved}


@app.get("/api/memory/search")
async def api_search_memory(request: Request, q: str = Query(...), profile: str | None = None, limit: int = Query(6)):
    tenant_id = _request_tenant_id(request)
    return {"query": q, "tenantId": tenant_id, "hits": search_memories(q, tenant_id=tenant_id, profile_name=profile, limit=limit)}


@app.get("/api/sessions/search")
async def api_search_sessions(q: str = Query(""), profile: str | None = None):
    state = store.load()
    q_low = q.lower().strip()
    hits: list[dict[str, Any]] = []
    for s in state.get("sessions", {}).values():
        if s.get("deleted"):
            continue
        if profile and s.get("profile") != profile:
            continue
        for m in s.get("messages", []):
            txt = str(m.get("content", ""))
            if not q_low or q_low in txt.lower():
                hits.append(
                    {
                        "id": m.get("id"),
                        "session_id": s["id"],
                        "profile": s.get("profile", "reef"),
                        "title": s.get("title", "GlassReef Chat"),
                        "role": m.get("role", "assistant"),
                        "snippet": txt[:200],
                        "last_active": s.get("updated_at", _now_ms()),
                    }
                )
    return {"hits": hits[:25]}



# --- Modular Domain Routers (connectors, blueprints/audit, ops, federation/webhooks, commons, matrix) ---
app.include_router(connectors_router)
app.include_router(blueprints_router)
app.include_router(ops_router)
app.include_router(federation_router)
app.include_router(commons_router)
app.include_router(matrix_router)
app.include_router(dmz_router)

_KNOWN_SLASH_PREFIXES = (
    "/refine",
    "/skills",
    "/memory",
    "/factory",
    "/delegate",
    "/mcp-connect",
    "/approve-skill",
    "/rollback-skill",
    "/run-sandbox",
    "/help",
    "/commands",
)


def _is_direct_slash_command(text: str) -> bool:
    low = (text or "").strip().lower()
    if not low.startswith("/"):
        return False
    first = low.split(None, 1)[0]
    return first in _KNOWN_SLASH_PREFIXES


async def _execute_slash_command(
    cmd_text: str,
    *,
    base_url: str,
    emit: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    auth_ctx: Any = None,
) -> str:
    raw = (cmd_text or "").strip()
    low = raw.lower()

    def _require_ws_admin(action_name: str) -> str | None:
        if _is_human_admin_ctx(auth_ctx):
            return None
        actor = str(
            getattr(auth_ctx, "email", None)
            or getattr(auth_ctx, "subject", None)
            or getattr(auth_ctx, "user_id", None)
            or "unknown"
        )
        record_audit_event(
            tenant_id=get_active_tenant_id(),
            dept_id=get_active_tenant_id(),
            actor_type=str(getattr(auth_ctx, "actor_type", "unknown")),
            actor_id=actor,
            event_type=f"ws.slash.{action_name}",
            target=action_name,
            risk_tier="high",
            decision="deny",
            metadata={"reason": "human_admin_required"},
        )
        return f"Permission denied: `{action_name}` requires a human tenant admin or owner role."

    async def _start(name: str, args: dict[str, Any] | None = None) -> None:
        if emit is not None:
            payload: dict[str, Any] = {"tool_name": name, "name": name}
            if args is not None:
                payload["arguments"] = args
            await emit("tool.start", payload)

    async def _done(name: str, result: str | None = None) -> None:
        if emit is not None:
            payload: dict[str, Any] = {"tool_name": name, "name": name}
            if result is not None:
                payload["result"] = result[:500]
            await emit("tool.complete", payload)

    if low.startswith("/refine"):
        denied = _require_ws_admin("/refine")
        if denied:
            return denied
        focus = raw[7:].strip()
        await _start("self_review_curator", {"focus": focus or "general"})
        outcome = await run_curator_graph(force=True, focus=focus)
        await _done("self_review_curator", json.dumps(outcome))
        return (
            f"**Self-Review Curator complete** (`{outcome.get('action', outcome.get('status'))}`):\n\n"
            f"- **Skill:** `{outcome.get('skill_name', 'n/a')}` (`v{outcome.get('version', 1)}`, status: `{outcome.get('skill_status', 'draft')}`)\n"
            f"- **Rationale:** {outcome.get('rationale', outcome.get('summary', ''))}\n"
            + (f"- **3-Tier Memory Lesson saved:** {outcome.get('memory_lesson')}\n" if outcome.get("memory_lesson") else "")
        )

    if low.startswith("/skills"):
        await _start("list_skills_registry")
        st = store.load()
        lines = ["**Skills Registry (Postgres RLS):**\n"]
        for s in st.get("skills", []):
            lines.append(f"- `{s['name']}` (`v{s.get('version', 1)}`, **{s.get('status', 'active')}**) — {s['description']}")
        await _done("list_skills_registry")
        return "\n".join(lines)

    if low.startswith("/memory"):
        q = raw[7:].strip()
        await _start("search_3tier_memory")
        eff_tenant = get_active_tenant_id()
        mems = search_memories(q, tenant_id=eff_tenant, limit=6) if q else list_memories(tenant_id=eff_tenant, limit=8)
        lines = [f"**3-Tier Memory ({'Search: ' + q if q else 'Recent'}):**\n"]
        for m in mems:
            lines.append(f"- `[{m['tier']}/{m['profile_name']}]` {m['content']}")
        await _done("search_3tier_memory")
        return "\n".join(lines)

    if low.startswith("/factory"):
        await _start("factory_learning_status")
        st = store.load()
        incs = st.get("factory_incidents", [])
        props = st.get("factory_proposals", [])
        lines = [
            "**Software Factory Learning Pipeline (`factory-incident` v1 / `factory-proposal` v1):**\n",
            f"- **Incidents:** `{len(incs)}`",
            f"- **Proposals (`pending_review`):** `{len(props)}`",
        ]
        for p in props[:5]:
            lines.append(f"  - `{p['id']}` — **{p['title']}** (`{p['status']}` · _{p['authorization_note']}_)")
        await _done("factory_learning_status")
        return "\n".join(lines)

    if low.startswith("/delegate"):
        parts = raw.split(None, 2)
        if len(parts) < 3:
            return "Usage: `/delegate <target_tenant> <message>`"
        tgt_tenant, msg_text = parts[1].strip(), parts[2].strip()
        eff_tenant = get_active_tenant_id()
        peer = find_trusted_peer(tgt_tenant, eff_tenant, required_scope="a2a:intake")
        if peer is None:
            return f"Delegation denied: `{tgt_tenant}` has not granted `a2a:intake` peering trust to `{eff_tenant}`."
        task_id = f"a2a-ws-{secrets.token_hex(4)}"
        await _start(f"a2a_delegate({tgt_tenant})", {"target_tenant": tgt_tenant})

        async def _noop_del(_e: str, _p: dict[str, Any]) -> None:
            return None

        async def _deny_del(req_p: dict[str, Any]) -> dict[str, Any]:
            return {"approved": False, "reason": "Federated A2A mutation guardrails are fail-closed.", "tool": req_p.get("tool")}

        peer_reply = await run_fast_langgraph_chat(
            profile_name="reef",
            session_id=f"a2a-{tgt_tenant}-{task_id}",
            user_text=f"[Federated A2A Handoff from `{eff_tenant}` to `{tgt_tenant}` Chief of Staff]\n{msg_text}",
            emit_event=_noop_del,
            request_approval=_deny_del,
        )
        await _done(f"a2a_delegate({tgt_tenant})")
        return (
            f"**GLASSREEF A2A Mesh Handoff (`{task_id}`)**\n"
            f"- **Route:** `{eff_tenant}` → `agentgateway /a2a` → **`{tgt_tenant}`** (`mutation_guardrail: fail_closed`)\n\n"
            f"{peer_reply}"
        )

    if low.startswith("/mcp-connect"):
        denied = _require_ws_admin("/mcp-connect")
        if denied:
            return denied
        parts = raw.split()
        if len(parts) < 3:
            return (
                "Usage: `/mcp-connect <name> <mcp_url> [client_id]`\n"
                f"Example: `/mcp-connect reef-gateway {GATEWAY_PUBLIC_URL}/mcp glassreef-web`"
            )
        srv_name, srv_url = parts[1].strip(), parts[2].strip()
        cid = parts[3].strip() if len(parts) > 3 else ""
        await _start(f"mcp_oauth_discover({srv_name})", {"url": srv_url})
        eff_tenant = get_active_tenant_id()
        register_remote_mcp_server(tenant_id=eff_tenant, name=srv_name, url=srv_url, client_id=cid)
        cb_url = f"{base_url}/oauth/callback/mcp/{srv_name}"
        try:
            started = await start_remote_mcp_oauth(
                tenant_id=eff_tenant,
                server_name=srv_name,
                callback_url=cb_url,
                return_url=f"{WEB_PUBLIC_URL}/",
                client_id_override=cid,
            )
            out_md = (
                f"**Remote MCP OAuth 2.1 Ready (`{srv_name}`)**\n\n"
                f"- **MCP URL:** `{srv_url}`\n"
                f"- **Discovered Issuer:** `{started['issuer']}`\n"
                f"- **PKCE:** `S256` (`client_id`: `{started['clientId']}`)\n"
                f"- **Authorize:** [Authorize `{srv_name}` in Browser]({started['authorizeUrl']})"
            )
        except Exception as exc:
            out_md = f"Registered `{srv_name}` (`{srv_url}`), but OAuth 2.1 discovery reported: `{exc}`"
        await _done(f"mcp_oauth_discover({srv_name})")
        return out_md

    if low.startswith("/approve-skill"):
        denied = _require_ws_admin("/approve-skill")
        if denied:
            return denied
        skill_name = raw[14:].strip()
        if not skill_name:
            return "Usage: `/approve-skill <skill_name>` (run `/skills` to see draft skills)."
        await _start(f"approve_skill({skill_name})")
        st = store.load()
        skill = next((s for s in st.get("skills", []) if s["name"].lower() == skill_name.lower()), None)
        if not skill:
            out_md = f"Skill `{skill_name}` not found. Run `/skills` to list available skills."
        else:
            skill["status"] = "active"
            skill["updated_at"] = _now_ms()
            if "reef" in st.get("profiles", {}):
                pskills = st["profiles"]["reef"].setdefault("skills", [])
                if skill["name"] not in pskills:
                    pskills.append(skill["name"])
            store.save(st)
            out_md = f"**Approved skill `{skill['name']}`** (`v{skill.get('version', 1)}` → **`active`**) and bound it to `reef`."
        await _done(f"approve_skill({skill_name})")
        return out_md

    if low.startswith("/rollback-skill"):
        denied = _require_ws_admin("/rollback-skill")
        if denied:
            return denied
        skill_name = raw[15:].strip()
        if not skill_name:
            return "Usage: `/rollback-skill <skill_name>`"
        await _start(f"rollback_skill({skill_name})")
        st = store.load()
        skill = next((s for s in st.get("skills", []) if s["name"].lower() == skill_name.lower()), None)
        if not skill:
            out_md = f"Skill `{skill_name}` not found."
        else:
            skill["status"] = "draft"
            skill["updated_at"] = _now_ms()
            store.save(st)
            out_md = f"**Rolled back skill `{skill['name']}`** → **`draft`**."
        await _done(f"rollback_skill({skill_name})")
        return out_md

    if low.startswith("/run-sandbox"):
        denied = _require_ws_admin("/run-sandbox")
        if denied:
            return denied
        cmd = raw[12:].strip()
        if not cmd:
            return "Usage: `/run-sandbox <shell_command>` (e.g. `/run-sandbox python3 --version && pytest --version`)"
        await _start("reef_sandbox_runner")
        launched = await launch_sandbox_job(tenant_id=get_active_tenant_id(), command=cmd)
        await _done("reef_sandbox_runner")
        if launched.get("ok"):
            return (
                f"**Ephemeral Cloud Run Sandbox Launched (`{launched['runId']}`)**\n\n"
                f"- **Job:** `{launched['jobName']}`\n"
                f"- **Proof Artifact:** `{launched['resultUri']}`\n"
                f"- **Command:** `{cmd}`"
            )
        return f"Sandbox launch error: `{launched.get('error')}`"

    return (
        "**GlassReef Control Plane Commands:**\n\n"
        "- `/skills` — list active & draft skills in Postgres\n"
        "- `/approve-skill <name>` — promote a curated draft skill to `active`\n"
        "- `/rollback-skill <name>` — revert a skill to `draft`\n"
        "- `/memory [query]` — search 3-tier `pgvector` memory\n"
        "- `/factory` — inspect `factory-incident` & `factory-proposal` pipeline\n"
        "- `/refine [focus]` — run the LangGraph Self-Review Curator now\n"
        "- `/run-sandbox <cmd>` — run an isolated Sandbox Job container\n"
        "- `/delegate <tenant> <msg>` — cross-tenant A2A handoff via `agentgateway`\n"
        "- `/mcp-connect <name> <url>` — connect a remote MCP via OAuth 2.1\n"
        "- `/sandbox <task>` — run task via Managed Agents sandbox"
    )


# ---------------------------------------------------------------------------
# 3. WebSocket Gateway (`hermes-gateway-v1` JSON-RPC 2.0 + Bidirectional HITL)
# ---------------------------------------------------------------------------
def _is_ws_origin_allowed(ws: WebSocket) -> bool:
    """Validate WebSocket Origin header to prevent cross-site WebSocket hijacking (M5)."""
    origin = (ws.headers.get("origin") or "").strip().rstrip("/")
    if not origin:
        return True
    import urllib.parse as _up

    parsed = _up.urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    allowed_origins: set[str] = set()
    for raw in (
        os.getenv("GLASSREEF_WEB_PUBLIC_URL", ""),
        os.getenv("GLASSREEF_PUBLIC_BASE_URL", ""),
        WEB_PUBLIC_URL,
        PUBLIC_BASE_URL,
    ):
        clean = raw.strip().rstrip("/")
        if clean:
            p = _up.urlsplit(clean)
            if p.scheme and p.netloc:
                allowed_origins.add(f"{p.scheme}://{p.netloc}".lower())
    for raw in os.getenv("GLASSREEF_ALLOWED_WS_ORIGINS", "").split(","):
        clean = raw.strip().rstrip("/").lower()
        if clean:
            allowed_origins.add(clean)
    host_hdr = (ws.headers.get("host") or "").strip().lower()
    if host_hdr:
        allowed_origins.add(f"http://{host_hdr}")
        allowed_origins.add(f"https://{host_hdr}")
    if f"{parsed.scheme}://{parsed.netloc}".lower() in allowed_origins:
        return True
    if not is_oidc_enabled() and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        return True
    return False


@app.websocket("/api/ws")
async def gateway_ws(ws: WebSocket):
    if not _is_ws_origin_allowed(ws):
        await ws.close(code=4403, reason="Disallowed WebSocket Origin")
        return
    requested = ws.headers.get("sec-websocket-protocol", "")
    offered_protocols = [p.strip() for p in requested.split(",") if p.strip()]
    subprotocol = "hermes-gateway-v1" if "hermes-gateway-v1" in offered_protocols else None

    # Authenticate WebSocket connection and bind strict per-tenant RLS + human sponsor + RBAC context (H2)
    ticket_info: dict[str, Any] | None = None
    for proto in offered_protocols:
        if proto.startswith("hermes-gateway-ticket."):
            raw_ticket = proto.split(".", 1)[1].strip()
            ticket_info = _verify_ws_ticket_full(raw_ticket)
            break

    # Reject ?token= query-string secrets so tokens never leak into access logs (M9)
    if (ws.query_params.get("token") or "").strip():
        await ws.close(code=4401, reason="Query token parameter is not supported; use socket-ticket")
        return

    auth_header = ws.headers.get("authorization", "")
    ws_token = ""
    if auth_header.lower().startswith("bearer "):
        ws_token = auth_header.split(" ", 1)[1].strip()
    if not ws_token:
        ws_token = (ws.cookies.get("reef_session") or "").strip()

    from auth import AuthContext

    resolved_sponsor: str | None = None
    ws_auth: AuthContext
    if ticket_info:
        resolved_tenant = ticket_info["tenant_id"]
        resolved_sponsor = ticket_info["sponsor_sub"]
        ws_auth = AuthContext(
            user_id=ticket_info["user_id"],
            tenant_id=resolved_tenant,
            roles=tuple(ticket_info.get("roles") or ()),
            authenticated=True,
            subject=resolved_sponsor or ticket_info["user_id"],
            email=resolved_sponsor,
            actor_type=str(ticket_info.get("actor_type") or "human"),
        )
    elif is_oidc_enabled():
        if not ws_token:
            await ws.close(code=4401, reason="Missing Bearer token")
            return
        try:
            ws_auth = verify_oidc_token(ws_token)
        except HTTPException:
            await ws.close(code=4401, reason="Invalid OIDC token")
            return
        resolved_tenant = ws_auth.tenant_id
        resolved_sponsor = ws_auth.email or ws_auth.subject
    else:
        resolved_tenant = (
            ws.headers.get("x-glassreef-tenant-id")
            or ws.query_params.get("tenant_id")
            or "reef-default"
        ).strip() or "reef-default"
        ws_auth = AuthContext(
            user_id="spike-user",
            tenant_id=resolved_tenant,
            roles=("admin",),
            authenticated=False,
            actor_type="human",
        )

    ctx_tok = set_active_tenant_id(resolved_tenant)
    sponsor_tok = set_active_sponsor_sub(resolved_sponsor)
    await ws.accept(subprotocol=subprotocol)
    base_url = _resolve_public_base(ws)

    send_lock = asyncio.Lock()
    pending_server_requests: dict[str, asyncio.Future[dict[str, Any]]] = {}
    background_tasks: set[asyncio.Task[Any]] = set()

    async def safe_send(payload: dict[str, Any]) -> None:
        async with send_lock:
            await ws.send_json(payload)

    from routers.deps import register_tenant_ws_sender, unregister_tenant_ws_sender
    register_tenant_ws_sender(resolved_tenant, safe_send)

    await safe_send(
        {
            "jsonrpc": "2.0",
            "method": "gateway.ready",
            "params": {"replay_epoch": "glassreef-v2", "heartbeat": True},
        }
    )

    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)

            # 1) Check if this is a client response to our server-initiated `tool.approval` request!
            if "method" not in msg and "id" in msg:
                resp_id = str(msg["id"])
                fut = pending_server_requests.pop(resp_id, None)
                if fut and not fut.done():
                    if not _is_human_ctx(ws_auth):
                        fut.set_result({"decision": "deny", "reason": "Only verified human operators may approve tool executions."})
                    else:
                        result_obj = msg.get("result") or {"decision": "deny"}
                        fut.set_result(result_obj)
                continue

            rpc_id = msg.get("id")
            method = msg.get("method", "")
            params = msg.get("params") or {}

            if method == "profiles.list":
                state = store.load()
                profiles = [
                    {
                        "name": p["name"],
                        "display_name": p["display_name"],
                        "active": p.get("active", False),
                        "model": MANAGED_AGENT_ID if p["name"] == "factory-runner" else resolve_profile_model(p),
                        "provider": "google-managed-agents" if p["name"] == "factory-runner" else "langgraph-gemini",
                        "description": p.get("description", ""),
                        "has_avatar": False,
                        "skill_count": len(p.get("skills", [])),
                    }
                    for p in state["profiles"].values()
                ]
                await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"profiles": profiles, "active": "reef"}})

            elif method == "profiles.get_asset":
                await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"found": False}})

            # --- Multi-Agent Group Rooms (`groups.*`) ---
            elif method == "groups.list_all":
                state = store.load()
                await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"rooms": state.get("rooms", [])}})

            elif method == "groups.create":
                state = store.load()
                name = (params.get("name") or "New War Room").strip()
                room_id = f"room-{secrets.token_hex(4)}"
                member_profiles = params.get("members") or ["reef", "factory-architect", "factory-qa"]
                members = []
                for mp in member_profiles:
                    p_name = mp if isinstance(mp, str) else mp.get("profile", "reef")
                    prof = state["profiles"].get(p_name)
                    members.append(
                        {
                            "member_id": p_name,
                            "profile": p_name,
                            "handle": p_name,
                            "display_name": prof["display_name"] if prof else p_name,
                        }
                    )
                now = _now_ms()
                room = {
                    "room_id": room_id,
                    "name": name,
                    "profile": params.get("profile") or "reef",
                    "members": members,
                    "latest_seq": 0,
                    "updated_at": now,
                    "revision": 1,
                }
                state.setdefault("rooms", []).append(room)
                state.setdefault("room_events", {})[room_id] = []
                store.save(state)
                await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"room": room}})

            elif method == "groups.log":
                state = store.load()
                room_id = params.get("room_id", "")
                since_seq = int(params.get("since_seq", 0))
                rel_events = list_room_events_pg(get_active_tenant_id(), room_id, since_seq=since_seq)
                events = rel_events if rel_events else [e for e in state.get("room_events", {}).get(room_id, []) if e.get("seq", 0) > since_seq]
                await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"events": events}})

            elif method == "groups.state":
                state = store.load()
                room_id = params.get("room_id", "")
                room = next((r for r in state.get("rooms", []) if r["room_id"] == room_id), None)
                working = room_id in _working_rooms
                await safe_send(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "room": room,
                            "driver_status": {
                                "running": working,
                                "working": working,
                                "blocked": False,
                                "member_activity": [],
                                "pending_actions": [],
                            },
                        },
                    }
                )

            elif method == "groups.send":
                room_id = params.get("room_id", "factory-war-room")
                payload_obj = params.get("payload") or {}
                text = (payload_obj.get("text") or params.get("text") or "").strip()
                event_id = params.get("event_id") or f"evt-user-{secrets.token_hex(4)}"

                state = store.load()
                events = state.setdefault("room_events", {}).setdefault(room_id, [])
                next_seq = (events[-1]["seq"] if events else 0) + 1
                now = _now_ms()
                events.append(
                    {
                        "room_id": room_id,
                        "seq": next_seq,
                        "event_id": event_id,
                        "kind": "user_message",
                        "actor": {"kind": "user", "id": "user", "display_name": "You"},
                        "payload": {"thread_id": "main", "text": text},
                        "created_at": now,
                    }
                )
                for r in state.get("rooms", []):
                    if isinstance(r, dict) and (r.get("room_id") or r.get("id")) == room_id:
                        r["latest_seq"] = next_seq
                        r["updated_at"] = now
                store.save(state)

                await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"ok": True, "seq": next_seq}})

                async def _drive_room(rid: str, msg_text: str) -> None:
                    _working_rooms.add(rid)
                    try:
                        async def _notify(target_rid: str) -> None:
                            await safe_send({"jsonrpc": "2.0", "method": "groups.changed", "params": {"room_id": target_rid}})

                        await run_room_supervisor_graph(rid, msg_text, _notify)
                    finally:
                        _working_rooms.discard(rid)
                        await safe_send({"jsonrpc": "2.0", "method": "groups.changed", "params": {"room_id": rid}})

                t = asyncio.create_task(_drive_room(room_id, text))
                background_tasks.add(t)
                t.add_done_callback(background_tasks.discard)

            # --- 1:1 Sessions & Streaming Chat (LangGraph Fast Path + Managed Agents Sandbox Path) ---
            elif method == "session.create":
                state = store.load()
                profile = params.get("profile") or "reef"
                raw_title = (params.get("title") or "").strip()
                source = params.get("source") or "gui"
                explicit_sid = (params.get("session_id") or "").strip()

                sid: str | None = explicit_sid or None
                # Titled lookup-or-create: reuse an existing non-archived session with the same
                # (profile, title) when an explicit non-default title is provided. Omit title
                # (or pass "New Chat") to always mint a fresh empty session.
                if not sid and raw_title and raw_title.lower() != "new chat":
                    for existing_sid, existing in state["sessions"].items():
                        if (
                            existing.get("profile") == profile
                            and not existing.get("archived")
                            and not existing.get("deleted")
                            and (existing.get("title") or "").strip().lower() == raw_title.lower()
                        ):
                            sid = existing_sid
                            break

                if not sid:
                    sid = f"{profile}-{_now_ms()}-{secrets.token_hex(3)}"

                title = raw_title or "New Chat"
                if sid not in state["sessions"]:
                    now = _now_ms()
                    state["sessions"][sid] = {
                        "id": sid,
                        "profile": profile,
                        "title": title,
                        "source": source,
                        "created_at": now,
                        "updated_at": now,
                        "previous_interaction_id": None,
                        "environment_id": None,
                        "messages": [],
                    }
                    state["usage"]["total_sessions"] = len(state["sessions"])
                    store.save(state)
                await safe_send(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "session_id": sid,
                            "stored_session_id": sid,
                            "resolved_id": sid,
                            "profile": profile,
                            "title": state["sessions"][sid].get("title", title),
                        },
                    }
                )

            elif method == "session.resume":
                state = store.load()
                profile = params.get("profile") or "reef"
                title = params.get("title") or f"{profile} Chat"
                sid = params.get("session_id") or f"{profile}-main"
                if sid not in state["sessions"]:
                    now = _now_ms()
                    state["sessions"][sid] = {
                        "id": sid,
                        "profile": profile,
                        "title": title,
                        "source": params.get("source") or "gui",
                        "created_at": now,
                        "updated_at": now,
                        "previous_interaction_id": None,
                        "environment_id": None,
                        "messages": [],
                    }
                    state["usage"]["total_sessions"] = len(state["sessions"])
                    store.save(state)
                await safe_send(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "session_id": sid,
                            "stored_session_id": sid,
                            "resolved_id": sid,
                            "profile": profile,
                            "title": state["sessions"][sid].get("title", title),
                        },
                    }
                )

            elif method == "prompt.submit":
                sid = params.get("session_id") or "reef-main"
                text = (params.get("text") or "").strip()
                admission_id = f"adm-{secrets.token_hex(4)}"

                state = store.load()
                existing_sess = state["sessions"].get(sid)
                inferred_profile = (
                    params.get("profile")
                    or (existing_sess.get("profile") if existing_sess else None)
                    or (sid[:-5] if sid.endswith("-main") and sid[:-5] in state.get("profiles", {}) else None)
                    or "reef"
                )
                profile = str(inferred_profile)
                sess = state["sessions"].setdefault(
                    sid,
                    {"id": sid, "profile": profile, "title": f"{profile} Chat", "created_at": _now_ms(), "updated_at": _now_ms(), "messages": []},
                )
                sess["messages"].append({"id": f"msg-user-{_now_ms()}", "role": "user", "content": text, "created_at": _now_ms()})
                sess["updated_at"] = _now_ms()
                store.save(state)

                await safe_send(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {"admission_id": admission_id, "status": "started", "session_id": sid},
                    }
                )

                # Run turn in a background task so the WS receive loop stays unblocked to receive `tool.approval` clicks!
                async def _run_turn(target_profile: str, target_sid: str, target_text: str) -> None:
                    await safe_send(
                        {"jsonrpc": "2.0", "method": "message.start", "params": {"session_id": target_sid, "profile": target_profile}}
                    )

                    async def _emit(event_name: str, extra: dict[str, Any]) -> None:
                        if event_name == "tool.start":
                            _session_tool_counts[target_sid] = _session_tool_counts.get(target_sid, 0) + 1
                        if event_name in {"tool.start", "tool.complete"}:
                            append_session_event(target_sid, target_profile, event_name, extra, tenant_id=get_active_tenant_id())
                        await safe_send(
                            {
                                "jsonrpc": "2.0",
                                "method": event_name,
                                "params": {"session_id": target_sid, "profile": target_profile, **extra},
                            }
                        )

                    async def _request_approval(req_info: dict[str, Any]) -> dict[str, Any]:
                        req_id = f"apr-{secrets.token_hex(4)}"
                        loop = asyncio.get_running_loop()
                        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
                        pending_server_requests[req_id] = fut
                        await safe_send(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "method": "tool.approval",
                                "params": {
                                    "request_id": req_id,
                                    "session_id": target_sid,
                                    "profile": target_profile,
                                    "tool_name": req_info.get("tool_name", "action"),
                                    "title": req_info.get("title", "Approval Required"),
                                    "description": req_info.get("description", ""),
                                    "command": req_info.get("description", ""),
                                    "arguments": req_info.get("arguments", {}),
                                },
                            }
                        )
                        try:
                            return await asyncio.wait_for(fut, timeout=180.0)
                        except asyncio.TimeoutError:
                            pending_server_requests.pop(req_id, None)
                            return {"decision": "deny", "reason": "Timed out waiting for human approval"}

                    try:
                        # Single shared slash-command handler for prompt.submit & slash.exec (L3)
                        if _is_direct_slash_command(target_text):
                            reply = await _execute_slash_command(target_text, base_url=base_url, emit=_emit, auth_ctx=ws_auth)
                            await _emit("message.delta", {"delta": reply, "text": reply})
                        else:
                            use_sandbox = target_profile == "factory-runner" or target_text.lower().startswith("/sandbox")
                            if use_sandbox:
                                clean_text = target_text[8:].strip() if target_text.lower().startswith("/sandbox") else target_text
                                reply = await run_managed_agent_turn(
                                    target_profile, target_sid, clean_text, base_url, MCP_TOKEN, _emit
                                )
                            else:
                                reply = await run_fast_langgraph_chat(
                                    target_profile, target_sid, target_text, _emit, _request_approval
                                )
                            _schedule_idle_curator(target_sid)

                        append_session_event(target_sid, target_profile, "message.complete", {"text": reply[:500]}, tenant_id=get_active_tenant_id())
                        await safe_send(
                            {
                                "jsonrpc": "2.0",
                                "method": "message.complete",
                                "params": {"session_id": target_sid, "profile": target_profile, "text": reply, "content": reply},
                            }
                        )
                    except Exception as exc:
                        err_text = f"Agent error: {exc}"
                        await safe_send(
                            {
                                "jsonrpc": "2.0",
                                "method": "message.complete",
                                "params": {"session_id": target_sid, "profile": target_profile, "text": err_text, "content": err_text, "is_error": True},
                            }
                        )

                t = asyncio.create_task(_run_turn(profile, sid, text))
                background_tasks.add(t)
                t.add_done_callback(background_tasks.discard)

            elif method in {"slash.exec", "command.dispatch"}:
                cmd_raw = str(params.get("command") or "").strip()
                if not cmd_raw and params.get("name"):
                    arg = str(params.get("arg") or "").strip()
                    cmd_raw = f"/{params['name']} {arg}".strip()
                cmd_lower = cmd_raw.lower()

                if cmd_lower == "/sandbox" or cmd_lower.startswith("/sandbox "):
                    await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"type": "send", "text": cmd_raw}})
                elif _is_direct_slash_command(cmd_raw):
                    out_md = await _execute_slash_command(cmd_raw, base_url=_resolve_public_base(ws), emit=None, auth_ctx=ws_auth)
                    await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"output": out_md}})
                else:
                    out_md = await _execute_slash_command("/help", base_url=_resolve_public_base(ws), emit=None, auth_ctx=ws_auth)
                    await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"output": out_md}})

            else:
                if rpc_id is not None:
                    await safe_send({"jsonrpc": "2.0", "id": rpc_id, "result": {"ok": True}})
    except WebSocketDisconnect:
        for task in list(background_tasks):
            task.cancel()
        return
    finally:
        unregister_tenant_ws_sender(resolved_tenant, safe_send)
        from state_store import _ACTIVE_SPONSOR_CTX, _ACTIVE_TENANT_CTX
        _ACTIVE_SPONSOR_CTX.reset(sponsor_tok)
        _ACTIVE_TENANT_CTX.reset(ctx_tok)
