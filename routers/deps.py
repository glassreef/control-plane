"""Shared request helpers and runtime configuration for GlassReef Control Plane routers."""

from __future__ import annotations

import json
import os
import secrets
import time
from typing import Any

from fastapi import HTTPException, Request, WebSocket

from auth import is_oidc_enabled

MCP_TOKEN = os.getenv("GLASSREEF_MCP_TOKEN") or secrets.token_urlsafe(24)
PUBLIC_BASE_URL = (os.getenv("GLASSREEF_PUBLIC_BASE_URL") or os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
GATEWAY_PUBLIC_URL = (os.getenv("GLASSREEF_GATEWAY_PUBLIC_URL") or "").strip().rstrip("/")
ADMIN_ROLES = frozenset({"owner", "admin", "reef-admin", "realm-admin", "platform-admin"})


def require_tenant_admin(request: Request) -> None:
    """Enforce owner/admin RBAC on privileged tenant-mutation routes when OIDC is enabled (H4)."""
    if not is_oidc_enabled():
        return
    auth_ctx = getattr(request.state, "auth", None)
    if auth_ctx is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    caller_roles = {str(r).strip().lower() for r in (getattr(auth_ctx, "roles", ()) or ())}
    if not (caller_roles & ADMIN_ROLES):
        raise HTTPException(
            status_code=403,
            detail="Admin or owner role is required for this operation.",
        )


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
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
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
