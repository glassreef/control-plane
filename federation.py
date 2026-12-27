"""Federated Department Peering, Scoped Trust Grants & Signed HMAC-SHA256 Webhooks (Sprint C).

Implements RFC-004 §2 (`docs/specs/2026-12-25-governance-identity-federation-otel-spec.md`):
- Intra-owner departments (sharing the same base tenant prefix, e.g. `reef-default` and
  `reef-default:gtm-sales`) are auto-trusted while still audited and OTel-traced.
- Inter-owner / cross-tenant peering requires an explicit one-time Peering Invite handshake
  creating scoped `federation_peers` grants (`a2a:status`, `a2a:intake`, `webhook:inbound`).
- Instant revocation immediately rejects subsequent A2A / webhook traffic with HTTP 403.
- Signed inbound webhooks verify HMAC-SHA256 over `<timestamp>.<raw_body>` with ±300s skew protection.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from db import DEFAULT_TENANT_ID, is_postgres_enabled, raw_pg_conn, tenant_conn
from vault import decrypt_secret, encrypt_secret

logger = logging.getLogger("reef.federation")

_MEM_LOCK = threading.Lock()
_MEM_INVITES: dict[str, dict[str, Any]] = {}
_MEM_PEERS: dict[str, list[dict[str, Any]]] = {}

DEFAULT_SCOPES = ["a2a:status", "a2a:intake", "webhook:inbound"]
_ENC_PREFIX = "enc:"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _encrypt_webhook_secret(secret: str) -> str:
    if not secret:
        return ""
    if secret.startswith(_ENC_PREFIX):
        return secret
    return f"{_ENC_PREFIX}{encrypt_secret(secret)}"


def _decrypt_webhook_secret(stored: str | None) -> str:
    if not stored:
        return ""
    if stored.startswith(_ENC_PREFIX):
        return decrypt_secret(stored[len(_ENC_PREFIX):])
    # Legacy unprefixed plaintext secret support for seamless upgrade
    return stored


def verify_webhook_hmac(
    secret: str,
    timestamp_str: str | None,
    raw_body: bytes,
    signature_hex: str | None,
    *,
    max_skew_seconds: int = 300,
    nonce: str | None = None,
    enforce_replay: bool = True,
) -> tuple[bool, str]:
    """Verify V2 generic HMAC-SHA256 webhook signature (`<timestamp>.<raw_body>`) with ±300s + single-use replay guard (L1)."""
    if not timestamp_str or not signature_hex:
        return False, "missing_signature_headers"
    try:
        ts = int(timestamp_str)
    except ValueError:
        return False, "invalid_timestamp"
    if abs(int(time.time()) - ts) > max_skew_seconds:
        return False, "timestamp_out_of_window"
    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    provided = signature_hex.strip().lower().removeprefix("sha256=")
    if not hmac.compare_digest(expected, provided):
        return False, "signature_mismatch"
    if enforce_replay:
        from db import claim_single_use_nonce

        replay_token = (nonce or "").strip() or hashlib.sha256(signed_payload + expected.encode("ascii")).hexdigest()[:32]
        if not claim_single_use_nonce("webhook_hmac", replay_token, ttl_seconds=max_skew_seconds * 2 + 60):
            return False, "replay_detected"
    return True, "ok"


def sign_webhook_payload(secret: str, raw_body: bytes, *, timestamp: int | None = None) -> tuple[str, str]:
    """Generate `(timestamp_str, signature_hex)` for outbound HMAC-SHA256 signed peer traffic."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    sig = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return str(ts), f"sha256={sig}"


def encode_remote_invite_token(inviter_url: str, raw_token: str) -> str:
    payload = json.dumps({"url": inviter_url.rstrip("/"), "token": raw_token}, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"reefpeer_remote.{b64}"


def decode_remote_invite_token(token: str) -> tuple[str, str] | None:
    """Return `(inviter_url, raw_token)` if `token` is a self-describing remote invite, else None."""
    cleaned = (token or "").strip()
    if not cleaned.startswith("reefpeer_remote."):
        return None
    b64 = cleaned.split(".", 1)[1]
    pad = "=" * ((4 - len(b64) % 4) % 4)
    try:
        parsed = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        url = str(parsed.get("url") or "").strip().rstrip("/")
        raw = str(parsed.get("token") or "").strip()
        if url.startswith(("http://", "https://")) and raw.startswith("reefpeer_"):
            return url, raw
    except Exception:
        return None
    return None


def _remote_peer_key(peer_tenant_id: str, peer_url: str) -> str:
    host = urllib.parse.urlparse(peer_url).netloc.lower() if peer_url else ""
    if host and "@" not in peer_tenant_id:
        return f"{peer_tenant_id}@{host}"
    return peer_tenant_id


def redeem_remote_peering_invite(
    *,
    invite_token: str,
    peer_tenant_id: str,
    peer_name: str,
    peer_url: str,
) -> dict[str, Any]:
    """Atomically redeem a one-time invite on the inviter server for a remote GlassReef server."""
    cleaned_token = invite_token.strip()
    if not cleaned_token:
        raise ValueError("Invalid or unknown peering invite token.")
    token_hash = _sha256_hex(cleaned_token)
    invite: dict[str, Any] | None = None

    if is_postgres_enabled():
        with raw_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE peering_invites
                    SET accepted_at = now()
                    WHERE token_hash = %s
                      AND accepted_at IS NULL
                      AND expires_at > now()
                    RETURNING *
                    """,
                    (token_hash,),
                )
                updated = cur.fetchone()
                if updated:
                    invite = dict(updated)
                else:
                    cur.execute("SELECT * FROM peering_invites WHERE token_hash = %s", (token_hash,))
                    existing = cur.fetchone()
                    if not existing:
                        raise ValueError("Invalid or unknown peering invite token.")
                    if existing.get("accepted_at") is not None:
                        raise ValueError("Peering invite has already been redeemed.")
                    raise ValueError("Peering invite has expired.")
    else:
        with _MEM_LOCK:
            mem_inv = _MEM_INVITES.get(token_hash)
            if not mem_inv:
                raise ValueError("Invalid or unknown peering invite token.")
            if mem_inv.get("accepted_at"):
                raise ValueError("Peering invite has already been redeemed.")
            mem_inv["accepted_at"] = _now_iso()
            invite = dict(mem_inv)

    scopes = invite.get("scopes") or list(DEFAULT_SCOPES)
    if isinstance(scopes, str):
        scopes = json.loads(scopes)
    webhook_secret = f"whsec_{secrets.token_hex(16)}"
    remote_key = _remote_peer_key(peer_tenant_id, peer_url)
    peer_card_url = f"{peer_url.rstrip('/')}/.well-known/agent.json" if peer_url else ""

    peer_row = _upsert_peer(
        tenant_id=invite["inviter_tenant_id"],
        peer_tenant_id=remote_key,
        peer_name=peer_name or remote_key,
        scopes=list(scopes),
        webhook_secret=webhook_secret,
        agent_card_url=peer_card_url,
    )
    return {
        "ok": True,
        "inviter_tenant_id": invite["inviter_tenant_id"],
        "inviter_name": invite.get("inviter_name") or invite["inviter_tenant_id"],
        "inviter_agent_card_url": invite.get("agent_card_url") or "",
        "assigned_peer_key": remote_key,
        "scopes": list(scopes),
        "webhook_secret": webhook_secret,
        "peer": {k: v for k, v in peer_row.items() if k != "webhook_secret"},
    }


def register_remote_peer(
    *,
    local_tenant_id: str,
    remote_tenant_id: str,
    remote_name: str,
    remote_url: str,
    scopes: list[str],
    webhook_secret: str,
) -> dict[str, Any]:
    """Store a verified remote peer + encrypted shared HMAC secret on the accepting server."""
    remote_key = _remote_peer_key(remote_tenant_id, remote_url)
    card_url = f"{remote_url.rstrip('/')}/.well-known/agent.json" if remote_url else ""
    peer_row = _upsert_peer(
        tenant_id=local_tenant_id,
        peer_tenant_id=remote_key,
        peer_name=remote_name or remote_key,
        scopes=list(scopes),
        webhook_secret=webhook_secret,
        agent_card_url=card_url,
    )
    return {k: v for k, v in peer_row.items() if k != "webhook_secret"}


def create_peering_invite(
    *,
    inviter_tenant_id: str,
    inviter_name: str,
    scopes: list[str] | None = None,
    agent_card_url: str = "",
    ttl_hours: int = 24,
) -> dict[str, Any]:
    token = f"reefpeer_{secrets.token_urlsafe(24)}"
    token_hash = _sha256_hex(token)
    norm_scopes = [str(s).strip() for s in (scopes or DEFAULT_SCOPES) if str(s).strip()] or list(DEFAULT_SCOPES)
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=max(1, min(ttl_hours, 168)))).isoformat()
    invite_id = f"inv_{secrets.token_hex(6)}"

    record = {
        "invite_id": invite_id,
        "token_hash": token_hash,
        "inviter_tenant_id": inviter_tenant_id,
        "inviter_name": inviter_name or inviter_tenant_id,
        "scopes": norm_scopes,
        "agent_card_url": agent_card_url,
        "expires_at": expires_at,
        "accepted_at": None,
        "created_at": _now_iso(),
    }

    if is_postgres_enabled():
        with raw_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO peering_invites (
                        invite_id, token_hash, inviter_tenant_id, inviter_name,
                        scopes, agent_card_url, expires_at
                    ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s::timestamptz)
                    """,
                    (
                        invite_id,
                        token_hash,
                        inviter_tenant_id,
                        record["inviter_name"],
                        json.dumps(norm_scopes),
                        agent_card_url,
                        expires_at,
                    ),
                )
        return {
            "invite_id": invite_id,
            "invite_token": token,
            "inviter_tenant_id": inviter_tenant_id,
            "scopes": norm_scopes,
            "expires_at": expires_at,
        }

    with _MEM_LOCK:
        _MEM_INVITES[token_hash] = record
    return {
        "invite_id": invite_id,
        "invite_token": token,
        "inviter_tenant_id": inviter_tenant_id,
        "scopes": norm_scopes,
        "expires_at": expires_at,
    }


def _upsert_peer(
    *,
    tenant_id: str,
    peer_tenant_id: str,
    peer_name: str,
    scopes: list[str],
    webhook_secret: str,
    agent_card_url: str = "",
) -> dict[str, Any]:
    peer_id = f"peer_{secrets.token_hex(6)}"
    encrypted_secret = _encrypt_webhook_secret(webhook_secret)
    row = {
        "peer_id": peer_id,
        "tenant_id": tenant_id,
        "peer_tenant_id": peer_tenant_id,
        "peer_name": peer_name or peer_tenant_id,
        "scopes": scopes,
        "webhook_secret": encrypted_secret,
        "agent_card_url": agent_card_url,
        "status": "active",
        "created_at": _now_iso(),
    }
    if is_postgres_enabled():
        with tenant_conn(tenant_id) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO federation_peers (
                        peer_id, tenant_id, peer_tenant_id, peer_name,
                        scopes, webhook_secret, agent_card_url, status
                    ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, 'active')
                    ON CONFLICT (tenant_id, peer_tenant_id) DO UPDATE SET
                        peer_name = EXCLUDED.peer_name,
                        scopes = EXCLUDED.scopes,
                        webhook_secret = EXCLUDED.webhook_secret,
                        agent_card_url = EXCLUDED.agent_card_url,
                        status = 'active'
                    RETURNING peer_id
                    """,
                    (
                        peer_id,
                        tenant_id,
                        peer_tenant_id,
                        row["peer_name"],
                        json.dumps(scopes),
                        encrypted_secret,
                        agent_card_url,
                    ),
                )
                res = cur.fetchone()
                if res:
                    row["peer_id"] = res["peer_id"]
        return row

    with _MEM_LOCK:
        items = _MEM_PEERS.setdefault(tenant_id, [])
        items[:] = [i for i in items if i["peer_tenant_id"] != peer_tenant_id]
        items.append(row)
        return row


def accept_peering_invite(
    *,
    accepter_tenant_id: str,
    accepter_name: str,
    invite_token: str,
) -> dict[str, Any]:
    cleaned_token = invite_token.strip()
    if not cleaned_token:
        raise ValueError("Invalid or unknown peering invite token.")
    token_hash = _sha256_hex(cleaned_token)
    invite: dict[str, Any] | None = None

    if is_postgres_enabled():
        with raw_pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE peering_invites
                    SET accepted_at = now()
                    WHERE token_hash = %s
                      AND accepted_at IS NULL
                      AND expires_at > now()
                      AND inviter_tenant_id <> %s
                    RETURNING *
                    """,
                    (token_hash, accepter_tenant_id),
                )
                updated = cur.fetchone()
                if updated:
                    invite = dict(updated)
                else:
                    cur.execute("SELECT * FROM peering_invites WHERE token_hash = %s", (token_hash,))
                    existing = cur.fetchone()
                    if not existing:
                        raise ValueError("Invalid or unknown peering invite token.")
                    if existing.get("accepted_at") is not None:
                        raise ValueError("Peering invite has already been redeemed.")
                    if existing.get("inviter_tenant_id") == accepter_tenant_id:
                        raise ValueError("Cannot peer a tenant with itself.")
                    raise ValueError("Peering invite has expired.")
    else:
        with _MEM_LOCK:
            mem_inv = _MEM_INVITES.get(token_hash)
            if not mem_inv:
                raise ValueError("Invalid or unknown peering invite token.")
            if mem_inv.get("accepted_at"):
                raise ValueError("Peering invite has already been redeemed.")
            if mem_inv["inviter_tenant_id"] == accepter_tenant_id:
                raise ValueError("Cannot peer a tenant with itself.")
            exp_raw = mem_inv.get("expires_at")
            if exp_raw:
                try:
                    exp_dt = datetime.fromisoformat(str(exp_raw)) if isinstance(exp_raw, str) else exp_raw
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    if exp_dt <= datetime.now(timezone.utc):
                        raise ValueError("Peering invite has expired.")
                except ValueError:
                    raise
                except Exception:
                    logger.warning("Invalid expires_at on in-memory peering invite %s", mem_inv.get("invite_id"))
                    raise ValueError("Peering invite has expired.")
            mem_inv["accepted_at"] = _now_iso()
            invite = dict(mem_inv)

    scopes = invite.get("scopes") or list(DEFAULT_SCOPES)
    if isinstance(scopes, str):
        scopes = json.loads(scopes)
    webhook_secret = f"whsec_{secrets.token_hex(16)}"

    # Create mutual peer trust grants
    peer_for_accepter = _upsert_peer(
        tenant_id=accepter_tenant_id,
        peer_tenant_id=invite["inviter_tenant_id"],
        peer_name=invite.get("inviter_name") or invite["inviter_tenant_id"],
        scopes=list(scopes),
        webhook_secret=webhook_secret,
        agent_card_url=invite.get("agent_card_url") or "",
    )
    _upsert_peer(
        tenant_id=invite["inviter_tenant_id"],
        peer_tenant_id=accepter_tenant_id,
        peer_name=accepter_name or accepter_tenant_id,
        scopes=list(scopes),
        webhook_secret=webhook_secret,
        agent_card_url="",
    )
    return {
        "ok": True,
        "peer": {k: v for k, v in peer_for_accepter.items() if k != "webhook_secret"},
        "webhook_secret": webhook_secret,
    }


def list_federation_peers(tenant_id: str = DEFAULT_TENANT_ID, *, include_secret: bool = False) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if is_postgres_enabled():
        with tenant_conn(tenant_id) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM federation_peers WHERE tenant_id = %s AND status = 'active' ORDER BY created_at DESC",
                    (tenant_id,),
                )
                for r in cur.fetchall():
                    d = dict(r)
                    scopes = d.get("scopes") or []
                    if isinstance(scopes, str):
                        scopes = json.loads(scopes)
                    d["scopes"] = scopes
                    d["created_at"] = d["created_at"].isoformat() if hasattr(d["created_at"], "isoformat") else str(d["created_at"])
                    if include_secret:
                        d["webhook_secret"] = _decrypt_webhook_secret(d.get("webhook_secret"))
                    else:
                        d.pop("webhook_secret", None)
                    rows.append(d)
        return rows

    with _MEM_LOCK:
        for r in _MEM_PEERS.get(tenant_id, []):
            if r.get("status") != "active":
                continue
            item = dict(r)
            if include_secret:
                item["webhook_secret"] = _decrypt_webhook_secret(item.get("webhook_secret"))
            else:
                item.pop("webhook_secret", None)
            rows.append(item)
    return rows


def revoke_federation_peer(tenant_id: str, peer_id: str) -> bool:
    if is_postgres_enabled():
        with tenant_conn(tenant_id) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM federation_peers WHERE tenant_id = %s AND (peer_id = %s OR peer_tenant_id = %s)",
                    (tenant_id, peer_id, peer_id),
                )
                return cur.rowcount > 0

    with _MEM_LOCK:
        items = _MEM_PEERS.get(tenant_id, [])
        before = len(items)
        items[:] = [i for i in items if i["peer_id"] != peer_id and i["peer_tenant_id"] != peer_id]
        return len(items) < before


def find_trusted_peer(target_tenant: str, caller_tenant: str, required_scope: str = "a2a:intake") -> dict[str, Any] | None:
    """Return peer record if caller is explicitly trusted by target for required_scope."""
    if not caller_tenant or not target_tenant:
        return None
    if target_tenant == caller_tenant and required_scope != "webhook:inbound":
        return {
            "peer_id": "self",
            "tenant_id": target_tenant,
            "peer_tenant_id": caller_tenant,
            "scopes": list(DEFAULT_SCOPES),
            "intra_owner": True,
        }
    peers = list_federation_peers(target_tenant, include_secret=True)
    for p in peers:
        if p.get("peer_tenant_id") == caller_tenant and required_scope in (p.get("scopes") or []):
            return p
    return None
