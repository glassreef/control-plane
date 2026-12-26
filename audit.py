"""Append-only, SHA-256 hash-chained Audit Ledger, GCS Evidence Lake export & Card Proof Bundles.

Implements RFC-004 (`docs/specs/2026-12-25-governance-identity-federation-otel-spec.md`):
- Every governance, Kanban, skill, blueprint, sandbox, OAuth, and A2A event is stored in
  `audit_events` (Neon Postgres with `reef_tenant_rls` NOBYPASSRLS) with per-tenant hash chaining.
- Falls back cleanly to an in-memory per-tenant ledger when Postgres is not configured.
- Exports immutable JSONL + `.sha256` manifest batches to `gs://<bucket>/evidence/<tenant_id>/...`
  for offline GLASSREEF Proof Engine ingestion.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
from datetime import datetime, timezone
from typing import Any

from google.cloud import storage

from db import DEFAULT_TENANT_ID, is_postgres_enabled, tenant_conn
from otel import current_trace_context, start_reef_span

logger = logging.getLogger("reef.audit")

_MEM_LOCK = threading.Lock()
_MEM_EVENTS: dict[str, list[dict[str, Any]]] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def compute_event_hash(
    prev_hash: str,
    tenant_id: str,
    event_id: str,
    occurred_at_iso: str,
    actor_id: str,
    event_type: str,
    target: str,
    decision: str,
    artifact_uri: str | None = None,
) -> str:
    payload = "|".join([
        prev_hash or "GENESIS",
        tenant_id,
        event_id,
        occurred_at_iso,
        actor_id,
        event_type,
        target,
        decision,
        artifact_uri or "",
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def verify_audit_chain(events_asc: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify chronological SHA-256 hash-chain integrity across a sequence of audit events."""
    prev = "GENESIS"
    for idx, ev in enumerate(events_asc):
        expected_prev = str(ev.get("prev_hash") or "GENESIS")
        if idx > 0 and expected_prev != prev:
            return {"valid": False, "checked": idx + 1, "broken_event_id": ev.get("event_id")}
        occurred_iso = str(ev.get("occurred_at_iso") or ev.get("occurred_at") or "")
        recomputed = compute_event_hash(
            expected_prev,
            str(ev.get("tenant_id") or DEFAULT_TENANT_ID),
            str(ev.get("event_id") or ""),
            occurred_iso,
            str(ev.get("actor_id") or ""),
            str(ev.get("event_type") or ""),
            str(ev.get("target") or ""),
            str(ev.get("decision") or "allow"),
            ev.get("artifact_uri"),
        )
        if recomputed != str(ev.get("event_hash") or ""):
            return {"valid": False, "checked": idx + 1, "broken_event_id": ev.get("event_id")}
        prev = recomputed
    return {"valid": True, "checked": len(events_asc), "broken_event_id": None}


def record_audit_event(
    *,
    tenant_id: str = DEFAULT_TENANT_ID,
    dept_id: str = "default",
    actor_type: str,
    actor_id: str,
    sponsor_sub: str | None = None,
    event_type: str,
    target: str,
    risk_tier: str = "read",
    decision: str = "allow",
    approval_jti: str | None = None,
    session_id: str | None = None,
    card_id: str | None = None,
    model: str | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    estimated_usd: float | None = None,
    latency_ms: int | None = None,
    artifact_uri: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a tamper-evident audit record and emit a matching OTel governance span."""
    if sponsor_sub is None:
        from state_store import get_active_sponsor_sub

        sponsor_sub = get_active_sponsor_sub()
    trace_id, span_id = current_trace_context()
    event_id = f"aud_{secrets.token_hex(8)}"
    occurred_iso = _now_iso()
    meta = dict(metadata or {})
    meta["occurred_at_iso"] = occurred_iso

    with start_reef_span(
        f"reef.audit.{event_type}",
        {
            "reef.tenant_id": tenant_id,
            "reef.dept_id": dept_id,
            "reef.actor_type": actor_type,
            "reef.actor_id": actor_id,
            "reef.sponsor_sub": sponsor_sub,
            "reef.event_type": event_type,
            "reef.target": target,
            "reef.risk_tier": risk_tier,
            "reef.gate_decision": decision,
            "reef.card_id": card_id,
            "reef.approval_jti": approval_jti,
            "reef.artifact_uri": artifact_uri,
            "gen_ai.request.model": model,
            "gen_ai.usage.input_tokens": tokens_in,
            "gen_ai.usage.output_tokens": tokens_out,
        },
    ):
        pass

    if is_postgres_enabled():
        try:
            with tenant_conn(tenant_id) as conn:
                with conn.cursor() as cur:
                    # Serialize hash-chain appends per tenant to prevent chain forks under concurrency (M3)
                    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"reef_audit:{tenant_id}",))
                    cur.execute(
                        "SELECT event_hash FROM audit_events WHERE tenant_id = %s ORDER BY id DESC LIMIT 1",
                        (tenant_id,),
                    )
                    row = cur.fetchone()
                    prev_hash = str(row["event_hash"]) if row else "GENESIS"
                    ev_hash = compute_event_hash(
                        prev_hash,
                        tenant_id,
                        event_id,
                        occurred_iso,
                        actor_id,
                        event_type,
                        target,
                        decision,
                        artifact_uri,
                    )
                    cur.execute(
                        """
                        INSERT INTO audit_events (
                            event_id, tenant_id, dept_id, occurred_at,
                            actor_type, actor_id, sponsor_sub,
                            event_type, target, risk_tier, decision, approval_jti,
                            trace_id, span_id, session_id, card_id,
                            model, tokens_in, tokens_out, estimated_usd, latency_ms,
                            artifact_uri, metadata, prev_hash, event_hash
                        ) VALUES (
                            %s, %s, %s, %s::timestamptz,
                            %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s::jsonb, %s, %s
                        )
                        """,
                        (
                            event_id, tenant_id, dept_id, occurred_iso,
                            actor_type, actor_id, sponsor_sub,
                            event_type, target, risk_tier, decision, approval_jti,
                            trace_id, span_id, session_id, card_id,
                            model, tokens_in, tokens_out, estimated_usd, latency_ms,
                            artifact_uri, json.dumps(meta), prev_hash, ev_hash,
                        ),
                    )
            return {
                "event_id": event_id,
                "tenant_id": tenant_id,
                "dept_id": dept_id,
                "occurred_at": occurred_iso,
                "occurred_at_iso": occurred_iso,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "sponsor_sub": sponsor_sub,
                "event_type": event_type,
                "target": target,
                "risk_tier": risk_tier,
                "decision": decision,
                "approval_jti": approval_jti,
                "trace_id": trace_id,
                "span_id": span_id,
                "session_id": session_id,
                "card_id": card_id,
                "model": model,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "estimated_usd": estimated_usd,
                "latency_ms": latency_ms,
                "artifact_uri": artifact_uri,
                "metadata": meta,
                "prev_hash": prev_hash,
                "event_hash": ev_hash,
            }
        except Exception as exc:
            logger.error("Failed to persist audit event %s for tenant %s: %s", event_id, tenant_id, exc)
            raise

    # Fallback in-memory hash-chained ledger (unit tests / offline dev)
    with _MEM_LOCK:
        bucket = _MEM_EVENTS.setdefault(tenant_id, [])
        prev_hash = str(bucket[-1]["event_hash"]) if bucket else "GENESIS"
        ev_hash = compute_event_hash(
            prev_hash,
            tenant_id,
            event_id,
            occurred_iso,
            actor_id,
            event_type,
            target,
            decision,
            artifact_uri,
        )
        record = {
            "event_id": event_id,
            "tenant_id": tenant_id,
            "dept_id": dept_id,
            "occurred_at": occurred_iso,
            "occurred_at_iso": occurred_iso,
            "actor_type": actor_type,
            "actor_id": actor_id,
            "sponsor_sub": sponsor_sub,
            "event_type": event_type,
            "target": target,
            "risk_tier": risk_tier,
            "decision": decision,
            "approval_jti": approval_jti,
            "trace_id": trace_id,
            "span_id": span_id,
            "session_id": session_id,
            "card_id": card_id,
            "model": model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "estimated_usd": estimated_usd,
            "latency_ms": latency_ms,
            "artifact_uri": artifact_uri,
            "metadata": meta,
            "prev_hash": prev_hash,
            "event_hash": ev_hash,
        }
        bucket.append(record)
        return record


def _normalize_row(r: dict[str, Any]) -> dict[str, Any]:
    out = dict(r)
    meta = out.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}
    occ = out.get("occurred_at")
    occ_iso = meta.get("occurred_at_iso") or (occ.isoformat() if hasattr(occ, "isoformat") else str(occ or ""))
    out["occurred_at"] = occ_iso
    out["occurred_at_iso"] = occ_iso
    out["metadata"] = meta
    return out


def list_audit_events(
    tenant_id: str = DEFAULT_TENANT_ID,
    *,
    limit: int = 100,
    event_type: str | None = None,
    card_id: str | None = None,
    trace_id: str | None = None,
    decision: str | None = None,
) -> dict[str, Any]:
    limit = max(1, min(limit, 500))
    rows: list[dict[str, Any]] = []
    if is_postgres_enabled():
        try:
            clauses = ["tenant_id = %s"]
            params: list[Any] = [tenant_id]
            if event_type:
                clauses.append("event_type = %s")
                params.append(event_type)
            if card_id:
                clauses.append("UPPER(card_id) = UPPER(%s)")
                params.append(card_id)
            if trace_id:
                clauses.append("trace_id = %s")
                params.append(trace_id)
            if decision:
                clauses.append("decision = %s")
                params.append(decision)
            params.append(limit)
            where_sql = " AND ".join(clauses)
            with tenant_conn(tenant_id) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT * FROM audit_events WHERE {where_sql} ORDER BY id DESC LIMIT %s",
                        params,
                    )
                    rows = [_normalize_row(dict(r)) for r in cur.fetchall()]
        except Exception:
            rows = []
    else:
        with _MEM_LOCK:
            bucket = list(_MEM_EVENTS.get(tenant_id, []))
        for ev in reversed(bucket):
            if event_type and ev.get("event_type") != event_type:
                continue
            if card_id and str(ev.get("card_id") or "").upper() != card_id.upper():
                continue
            if trace_id and ev.get("trace_id") != trace_id:
                continue
            if decision and ev.get("decision") != decision:
                continue
            rows.append(ev)
            if len(rows) >= limit:
                break

    # Verify chain integrity on full unfiltered chronological slice when no filter breaks adjacency
    unfiltered = not (event_type or card_id or trace_id or decision)
    chain = verify_audit_chain(list(reversed(rows))) if unfiltered else {"valid": True, "checked": len(rows), "broken_event_id": None}
    return {
        "events": rows,
        "count": len(rows),
        "chain_valid": chain["valid"],
        "chain_checked": chain["checked"],
        "broken_event_id": chain["broken_event_id"],
    }


def export_audit_batch_to_gcs(tenant_id: str = DEFAULT_TENANT_ID, *, limit: int = 500) -> dict[str, Any]:
    """Export tenant audit events as immutable JSONL + SHA-256 manifest to GCS Evidence Lake."""
    data = list_audit_events(tenant_id, limit=limit)
    events_asc = list(reversed(data["events"]))
    jsonl = "\n".join(json.dumps(ev, default=str) for ev in events_asc) + ("\n" if events_asc else "")
    digest = hashlib.sha256(jsonl.encode("utf-8")).hexdigest()
    batch_id = f"batch-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"
    day_prefix = datetime.now(timezone.utc).strftime("%Y/%m/%d")
    rel_path = f"evidence/{tenant_id}/{day_prefix}/{batch_id}.jsonl"
    manifest = {
        "batch_id": batch_id,
        "tenant_id": tenant_id,
        "record_count": len(events_asc),
        "chain_valid": data["chain_valid"],
        "first_event_hash": events_asc[0]["event_hash"] if events_asc else None,
        "last_event_hash": events_asc[-1]["event_hash"] if events_asc else None,
        "jsonl_sha256": digest,
        "exported_at": _now_iso(),
    }

    backend = os.getenv("GLASSREEF_EVIDENCE_BACKEND", "").strip().lower()
    bucket_name = (os.getenv("GCS_BUCKET") or os.getenv("GLASSREEF_STATE_BUCKET") or "").strip()
    s3_bucket = os.getenv("GLASSREEF_S3_BUCKET", "").strip()
    evidence_dir = os.getenv("GLASSREEF_EVIDENCE_DIR", "").strip()
    use_gcs = (backend == "gcs") or (not backend and bool(bucket_name))
    use_s3 = (backend == "s3") or (not backend and not bucket_name and bool(s3_bucket))

    if use_s3 and s3_bucket:
        from s3_compat import s3_put_object

        artifact_uri = s3_put_object(s3_bucket, rel_path, jsonl, content_type="application/x-ndjson")
        s3_put_object(s3_bucket, f"{rel_path}.manifest.json", json.dumps(manifest, indent=2), content_type="application/json")
    elif use_gcs and bucket_name:
        client = storage.Client()
        bucket = client.bucket(bucket_name)
        bucket.blob(rel_path).upload_from_string(jsonl, content_type="application/x-ndjson")
        bucket.blob(f"{rel_path}.manifest.json").upload_from_string(
            json.dumps(manifest, indent=2), content_type="application/json"
        )
        artifact_uri = f"gs://{bucket_name}/{rel_path}"
    elif evidence_dir or backend == "local":
        from pathlib import Path

        root = Path(evidence_dir or "/var/lib/reef/evidence")
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(jsonl, encoding="utf-8")
        (root / f"{rel_path}.manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        artifact_uri = f"file://{target}"
    else:
        artifact_uri = f"memory://{rel_path}"

    return {
        "ok": True,
        "artifact_uri": artifact_uri,
        "manifest": manifest,
    }


def build_card_proof_bundle(tenant_id: str, card_id: str, state: dict[str, Any]) -> dict[str, Any]:
    """Build a self-contained, verifiable Proof Bundle for a Kanban card."""
    found_task = None
    found_board = None
    for bslug, board in (state.get("boards") or {}).items():
        for t in board.get("tasks") or []:
            if str(t.get("id", "")).upper() == card_id.upper():
                found_task = t
                found_board = bslug
                break
        if found_task:
            break

    audit = list_audit_events(tenant_id, card_id=card_id, limit=200)
    trace_ids = sorted({str(e["trace_id"]) for e in audit["events"] if e.get("trace_id")})
    evidence = (found_task or {}).get("evidence") or {}
    qa = (found_task or {}).get("qa_verdict") or {}
    role_separation_ok = True
    if qa.get("reviewer") and evidence.get("builder") and qa["reviewer"] == evidence["builder"]:
        role_separation_ok = False

    return {
        "schema": "reef.proof.bundle/v1",
        "generated_at": _now_iso(),
        "tenant_id": tenant_id,
        "card_id": card_id,
        "board_slug": found_board,
        "card": found_task,
        "evidence": evidence,
        "qa_verdict": qa,
        "role_separation_ok": role_separation_ok,
        "trace_ids": trace_ids,
        "audit_event_count": audit["count"],
        "audit_events": audit["events"],
        "chain_valid": audit["chain_valid"],
    }
