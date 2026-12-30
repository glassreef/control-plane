"""Shared request helpers and runtime configuration for GlassReef Control Plane routers."""

from __future__ import annotations

import json
import os
import secrets
import time
from typing import Any, Awaitable, Callable

from fastapi import HTTPException, Request, WebSocket

from auth import ADMIN_ROLES, AuthContext, is_oidc_enabled

MCP_TOKEN = os.getenv("GLASSREEF_MCP_TOKEN") or secrets.token_urlsafe(24)
PUBLIC_BASE_URL = (os.getenv("GLASSREEF_PUBLIC_BASE_URL") or os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
GATEWAY_PUBLIC_URL = (os.getenv("GLASSREEF_GATEWAY_PUBLIC_URL") or "").strip().rstrip("/")


def is_human_admin_ctx(auth_ctx: AuthContext | None) -> bool:
    """Return True iff the principal is a human holding at least one canonical admin role (H2, M4)."""
    if not is_oidc_enabled():
        return True
    if auth_ctx is None:
        return False
    if str(getattr(auth_ctx, "actor_type", "human")).strip().lower() != "human":
        return False
    caller_roles = {str(r).strip().lower() for r in (getattr(auth_ctx, "roles", ()) or ())}
    return bool(caller_roles & ADMIN_ROLES)


def is_human_ctx(auth_ctx: AuthContext | None) -> bool:
    """Return True iff the principal is a verified human (rejects agent service accounts and MCP tokens)."""
    if not is_oidc_enabled():
        return True
    if auth_ctx is None:
        return False
    return str(getattr(auth_ctx, "actor_type", "human")).strip().lower() == "human"


def require_tenant_admin(request: Request) -> None:
    """Enforce human owner/admin RBAC on privileged tenant-mutation routes when OIDC is enabled (H2, H3, M1, M4)."""
    if not is_oidc_enabled():
        return
    auth_ctx = getattr(request.state, "auth", None)
    if auth_ctx is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    if str(getattr(auth_ctx, "actor_type", "human")).strip().lower() != "human":
        raise HTTPException(
            status_code=403,
            detail="Human admin or owner role is required for this operation (agent principals are not permitted).",
        )
    caller_roles = {str(r).strip().lower() for r in (getattr(auth_ctx, "roles", ()) or ())}
    if not (caller_roles & ADMIN_ROLES):
        raise HTTPException(
            status_code=403,
            detail="Admin or owner role is required for this operation.",
        )


def require_human_member(request: Request) -> None:
    """Require an authenticated human caller (rejecting agent service accounts and MCP tokens, M1)."""
    if not is_oidc_enabled():
        return
    auth_ctx = getattr(request.state, "auth", None)
    if auth_ctx is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    if str(getattr(auth_ctx, "actor_type", "human")).strip().lower() != "human":
        raise HTTPException(
            status_code=403,
            detail="Human operator authentication is required for this operation.",
        )


def verified_actor_label(request: Request, fallback: str = "user") -> str:
    """Return a verified actor display label derived from AuthContext when OIDC is enabled (M1)."""
    auth_ctx = getattr(request.state, "auth", None)
    if auth_ctx is None:
        return fallback
    if str(getattr(auth_ctx, "actor_type", "human")).strip().lower() == "agent":
        return str(getattr(auth_ctx, "agent_profile", None) or getattr(auth_ctx, "acting_agent", None) or auth_ctx.user_id)
    return str(getattr(auth_ctx, "email", None) or getattr(auth_ctx, "subject", None) or auth_ctx.user_id or fallback)


def now_ms() -> int:
    return int(time.time() * 1000)


async def safe_json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def resolve_public_base(request: Request | WebSocket) -> str:
    configured = (
        os.getenv("GLASSREEF_PUBLIC_BASE_URL")
        or os.getenv("PUBLIC_BASE_URL")
        or PUBLIC_BASE_URL
        or ""
    ).strip().rstrip("/")
    if configured:
        return configured
    # M6: Never trust attacker-supplied X-Forwarded-Host unless explicitly behind a trusted reverse proxy.
    trust_proxy = os.getenv("GLASSREEF_TRUST_PROXY_HEADERS", "").strip().lower() in {"1", "true", "yes"}
    if trust_proxy:
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
        host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
        return f"{proto}://{host}" if host else ""
    if is_oidc_enabled():
        return ""
    proto = request.url.scheme or "http"
    host = request.headers.get("host", "")
    return f"{proto}://{host}" if host else ""


def resolve_web_public_url() -> str:
    return (os.getenv("GLASSREEF_WEB_PUBLIC_URL") or "").strip().rstrip("/")


def request_tenant_id(request: Request) -> str:
    eff = getattr(request.state, "effective_tenant_id", None)
    if eff:
        return str(eff)
    auth_ctx = getattr(request.state, "auth", None)
    if auth_ctx is not None:
        return auth_ctx.tenant_id
    return (request.headers.get("x-glassreef-tenant-id") or "reef-default").strip() or "reef-default"


def request_base_tenant_id(request: Request) -> str:
    base = getattr(request.state, "base_tenant_id", None)
    if base:
        return str(base)
    auth_ctx = getattr(request.state, "auth", None)
    if auth_ctx is not None:
        return auth_ctx.tenant_id
    return (request.headers.get("x-glassreef-tenant-id") or "reef-default").strip() or "reef-default"


# ---------------------------------------------------------------------------
# Tenant-Scoped Live WebSocket Event Broadcast (e.g. AegisPub push webhooks)
# ---------------------------------------------------------------------------

_WsSender = Callable[[dict[str, Any]], Awaitable[None]]
_TENANT_WS_SENDERS: dict[str, set[_WsSender]] = {}


def register_tenant_ws_sender(tenant_id: str, sender: _WsSender) -> None:
    _TENANT_WS_SENDERS.setdefault(tenant_id, set()).add(sender)


def unregister_tenant_ws_sender(tenant_id: str, sender: _WsSender) -> None:
    bucket = _TENANT_WS_SENDERS.get(tenant_id)
    if not bucket:
        return
    bucket.discard(sender)
    if not bucket:
        _TENANT_WS_SENDERS.pop(tenant_id, None)


async def broadcast_tenant_ws_event(
    tenant_id: str,
    method: str,
    params: dict[str, Any] | None = None,
) -> int:
    """Push a JSON-RPC 2.0 notification to all active WebSocket clients for `tenant_id`."""
    senders = list(_TENANT_WS_SENDERS.get(tenant_id) or ())
    if not senders:
        return 0
    payload: dict[str, Any] = {
        "jsonrpc": "2.0",
        "method": method,
        "params": params or {},
    }
    delivered = 0
    for sender in senders:
        try:
            await sender(payload)
            delivered += 1
        except Exception:
            unregister_tenant_ws_sender(tenant_id, sender)
    return delivered
