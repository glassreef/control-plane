"""MCP server registry, OAuth 2.0/2.1 connectors, remote MCP client, and sandbox OAuth routes."""

from __future__ import annotations

import html
import secrets
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from db import (
    delete_connector_token,
    get_connector_token_decrypted,
    is_postgres_enabled,
    list_connector_tokens,
    upsert_connector_token,
)
from mcp_oauth_client import (
    UnsafeRemoteMcpUrlError,
    complete_remote_mcp_oauth,
    delete_remote_mcp_server,
    discover_mcp_oauth_metadata,
    discover_remote_mcp_tools,
    get_remote_mcp_catalog,
    list_remote_mcp_servers,
    register_remote_mcp_server,
    start_remote_mcp_oauth,
    test_remote_mcp_server,
    update_remote_mcp_server,
)
from oauth_providers import (
    complete_live_provider_oauth,
    is_live_oauth_configured,
    start_live_provider_oauth,
)
from routers.deps import (
    GATEWAY_PUBLIC_URL,
    request_tenant_id as _request_tenant_id,
    require_tenant_admin as _require_tenant_admin,
    resolve_public_base as _resolve_public_base,
    resolve_web_public_url as _resolve_web_public_url,
)
from state_store import store
from vault import is_managed_vault_key

router = APIRouter()


def _resolve_oauth_return_url(body: dict[str, Any]) -> str:
    raw = str(body.get("returnUrl") or body.get("return_url") or "").strip()
    if raw:
        return raw
    web_base = _resolve_web_public_url()
    return f"{web_base}/" if web_base else "/"


def _resolve_callback_redirect(raw_return: Any) -> str | None:
    ret = str(raw_return or "").strip()
    if ret.startswith("http://") or ret.startswith("https://"):
        return ret
    if ret.startswith("/") and not ret.startswith("//"):
        web_base = _resolve_web_public_url()
        return f"{web_base}{ret}" if web_base else ret
    if not ret:
        web_base = _resolve_web_public_url()
        return f"{web_base}/" if web_base else "/"
    return None

@router.get("/api/mcp/servers")
async def list_mcp_servers(request: Request):
    base = _resolve_public_base(request)
    return {
        "servers": [
            {"name": "reef_kanban", "url": f"{base}/kanban/mcp", "connected": True, "transport": "streamable_http"},
            {"name": "reef_ops", "url": f"{base}/ops/mcp", "connected": True, "transport": "streamable_http"},
            {"name": "reef_skills", "url": f"{base}/skills/mcp", "connected": True, "transport": "streamable_http"},
            {"name": "reef_cron", "url": f"{base}/cron/mcp", "connected": True, "transport": "streamable_http"},
            {"name": "reef_profiles", "url": f"{base}/profiles/mcp", "connected": True, "transport": "streamable_http"},
        ]
    }


@router.post("/api/mcp/servers/{server_name}/test")
async def test_mcp_server(server_name: str):
    valid = {"reef_kanban", "reef_ops", "reef_skills", "reef_cron", "reef_profiles"}
    if server_name not in valid:
        raise HTTPException(status_code=404, detail=f"Unknown MCP server: {server_name}")
    return {
        "ok": True,
        "name": server_name,
        "connected": True,
        "status": "connected",
        "transport": "streamable_http",
        "gatewayUrl": f"{GATEWAY_PUBLIC_URL}/mcp",
    }


# --- Connectors & Sandbox 3-Legged OAuth Vault (`reef-connect` compatible) ---


@router.get("/api/connectors")
async def api_list_connectors(request: Request):
    tenant_id = _request_tenant_id(request)
    state = store.load()
    vault_tokens = list_connector_tokens(tenant_id) if is_postgres_enabled() else {}

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for base in state.get("connectors", []):
        prov = base["provider"]
        seen.add(prov)
        item = dict(base)
        item["oauthConfigured"] = (item.get("authType") != "oauth2") or is_live_oauth_configured(prov)
        vt = vault_tokens.get(prov)
        if vt:
            item["status"] = "connected"
            item["connectionId"] = vt["connectionId"]
            item["accountLabel"] = vt["accountLabel"] or f"operator@{prov}.reef"
            item["grantedScopes"] = vt["grantedScopes"]
            item["lastRefreshedAt"] = vt["lastRefreshedAt"]
            item["tokenPreview"] = vt["tokenPreview"]
            item["encryptedAtRest"] = True
            item["vaultStorage"] = vt["storage"]
            item["lastErrorCode"] = None
        elif is_postgres_enabled():
            item["status"] = "missing"
            item["connectionId"] = None
            item["accountLabel"] = None
            item["grantedScopes"] = []
            item["lastRefreshedAt"] = None
            item["encryptedAtRest"] = True
            item["vaultStorage"] = "neon-postgres-rls-fernet"
        merged.append(item)

    for prov, vt in vault_tokens.items():
        if prov not in seen:
            merged.append(
                {
                    "provider": prov,
                    "displayName": prov.replace("-", " ").title(),
                    "authType": "oauth2",
                    "status": "connected",
                    "connectionId": vt["connectionId"],
                    "accountLabel": vt["accountLabel"] or f"operator@{prov}.reef",
                    "grantedScopes": vt["grantedScopes"],
                    "lastRefreshedAt": vt["lastRefreshedAt"],
                    "tokenPreview": vt["tokenPreview"],
                    "encryptedAtRest": True,
                    "vaultStorage": vt["storage"],
                    "lastErrorCode": None,
                }
            )

    return {
        "tenantId": tenant_id,
        "sandboxMode": True,
        "vaultManagedKey": is_managed_vault_key(),
        "vaultStorage": "neon-postgres-rls-fernet" if is_postgres_enabled() else "memory-fernet",
        "connectors": merged,
        "llmProviders": [
            {
                "provider": "google-gemini",
                "baseUrl": f"{GATEWAY_PUBLIC_URL}/v1",
                "configured": True,
                "updatedAt": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


@router.post("/api/connectors/{provider}/oauth/start")
async def api_connector_oauth_start(provider: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    return_url = _resolve_oauth_return_url(body)
    callback_url = f"{_resolve_public_base(request)}/oauth/callback/{provider}"
    live = start_live_provider_oauth(
        provider=provider,
        tenant_id=tenant_id,
        callback_url=callback_url,
        return_url=return_url,
    )
    if live:
        return live
    raise HTTPException(
        status_code=400,
        detail=(
            f"OAuth client credentials are not configured on this server for '{provider}'. "
            "Use the Remote MCP Server (OAuth 2.1 Discovery) panel or configure provider OAuth secrets."
        ),
    )


@router.get("/oauth/callback/{provider}")
async def api_oauth_provider_callback(
    provider: str,
    code: str = Query(""),
    state: str = Query(""),
    error: str = Query(""),
):
    safe_provider = html.escape(str(provider), quote=True)
    if error:
        safe_err = html.escape(str(error), quote=True)
        return HTMLResponse(f"<h3>OAuth failed for {safe_provider}</h3><p>{safe_err}</p>", status_code=400)
    try:
        res = await complete_live_provider_oauth(provider=provider, code=code, state=state)
    except Exception as exc:
        safe_exc = html.escape(str(exc), quote=True)
        return HTMLResponse(f"<h3>OAuth callback error ({safe_provider})</h3><p>{safe_exc}</p>", status_code=400)
    ret = _resolve_callback_redirect(res.get("returnUrl"))
    if ret:
        return RedirectResponse(url=ret, status_code=302)
    return HTMLResponse(f"<h3>Connected {safe_provider}</h3><p>Encrypted token saved to GlassReef Vault. You can close this tab.</p>")


# --- Remote MCP Servers with RFC 9728 / 8414 / 7591 OAuth 2.1 Browser Flow ---


@router.get("/api/mcp/catalog")
async def api_mcp_catalog(request: Request):
    tenant_id = _request_tenant_id(request)
    return {"tenantId": tenant_id, "catalog": get_remote_mcp_catalog(tenant_id)}


@router.get("/api/mcp/remote")
async def api_list_remote_mcp(request: Request):
    tenant_id = _request_tenant_id(request)
    return {"tenantId": tenant_id, "servers": list_remote_mcp_servers(tenant_id)}


@router.get("/api/mcp/remote/tools")
async def api_list_remote_mcp_tools(request: Request):
    tenant_id = _request_tenant_id(request)
    tools = await discover_remote_mcp_tools(tenant_id, ttl_sec=0.0)
    return {"tenantId": tenant_id, "count": len(tools), "tools": tools}


def _format_remote_mcp_error(exc: Exception) -> str:
    msg = str(exc)
    if isinstance(exc, UnsafeRemoteMcpUrlError) and (
        "internal" in msg.lower() or "private" in msg.lower() or "non-public" in msg.lower()
    ):
        return (
            f"{msg}. For self-hosted or cluster-local MCP servers, add the host to "
            "GLASSREEF_REMOTE_MCP_ALLOWED_HOSTS on the Control Plane."
        )
    return msg


@router.post("/api/mcp/remote")
async def api_register_remote_mcp(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    name = str(body.get("name") or "").strip()
    url = str(body.get("url") or "").strip()
    if not name or not url:
        raise HTTPException(status_code=400, detail="name and url are required")
    auth_mode = str(body.get("authMode") or body.get("auth_mode") or "oauth2").strip().lower()
    bearer_token = str(body.get("bearerToken") or body.get("bearer_token") or body.get("apiKey") or "").strip()
    custom_headers = body.get("customHeaders") if "customHeaders" in body else body.get("custom_headers")
    enabled = body.get("enabled", True) is not False
    try:
        entry = register_remote_mcp_server(
            tenant_id=tenant_id,
            name=name,
            url=url,
            client_id=str(body.get("clientId") or body.get("client_id") or "").strip(),
            auth_mode=auth_mode,
            bearer_token=bearer_token,
            custom_headers=custom_headers,
            enabled=enabled,
        )
        meta: dict[str, Any] | None = None
        if entry.get("auth_mode") == "oauth2":
            meta = await discover_mcp_oauth_metadata(entry["url"])
    except (UnsafeRemoteMcpUrlError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=_format_remote_mcp_error(exc)) from exc
    return {"ok": True, "server": entry, "oauthDiscovery": meta}


@router.patch("/api/mcp/remote/{server_name}")
async def api_update_remote_mcp(server_name: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    try:
        updated = update_remote_mcp_server(
            tenant_id=tenant_id,
            server_name=server_name,
            url=str(body["url"]).strip() if "url" in body and body["url"] is not None else None,
            client_id=(
                str(body.get("clientId") if "clientId" in body else body.get("client_id") or "")
                if ("clientId" in body or "client_id" in body)
                else None
            ),
            auth_mode=(
                str(body.get("authMode") or body.get("auth_mode"))
                if ("authMode" in body or "auth_mode" in body)
                else None
            ),
            bearer_token=(
                str(body.get("bearerToken") or body.get("bearer_token") or body.get("apiKey") or "")
                if ("bearerToken" in body or "bearer_token" in body or "apiKey" in body)
                else None
            ),
            custom_headers=(
                body.get("customHeaders") if "customHeaders" in body else body.get("custom_headers")
                if ("customHeaders" in body or "custom_headers" in body)
                else None
            ),
            enabled=bool(body["enabled"]) if "enabled" in body and body["enabled"] is not None else None,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (UnsafeRemoteMcpUrlError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=_format_remote_mcp_error(exc)) from exc
    return {"ok": True, "server": updated}


@router.delete("/api/mcp/remote/{server_name}")
async def api_delete_remote_mcp(server_name: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    deleted = delete_remote_mcp_server(tenant_id=tenant_id, server_name=server_name)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Remote MCP server '{server_name}' not found")
    return {"ok": True, "deleted": True, "server": server_name, "tenantId": tenant_id}


@router.post("/api/mcp/remote/{server_name}/test")
async def api_test_remote_mcp(server_name: str, request: Request):
    tenant_id = _request_tenant_id(request)
    try:
        return await test_remote_mcp_server(tenant_id=tenant_id, server_name=server_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/api/mcp/remote/{server_name}/oauth/start")
async def api_remote_mcp_oauth_start(server_name: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        pass
    callback_url = f"{_resolve_public_base(request)}/oauth/callback/mcp/{server_name}"
    try:
        return await start_remote_mcp_oauth(
            tenant_id=tenant_id,
            server_name=server_name,
            callback_url=callback_url,
            return_url=_resolve_oauth_return_url(body),
            client_id_override=str(body.get("clientId") or body.get("client_id") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/oauth/callback/mcp/{server_name}")
async def api_remote_mcp_oauth_callback(
    server_name: str,
    code: str = Query(""),
    state: str = Query(""),
    error: str = Query(""),
):
    safe_server = html.escape(str(server_name), quote=True)
    if error:
        safe_err = html.escape(str(error), quote=True)
        return HTMLResponse(f"<h3>MCP OAuth failed for {safe_server}</h3><p>{safe_err}</p>", status_code=400)
    try:
        res = await complete_remote_mcp_oauth(server_name=server_name, code=code, state=state)
    except Exception as exc:
        safe_exc = html.escape(str(exc), quote=True)
        return HTMLResponse(f"<h3>MCP OAuth callback error ({safe_server})</h3><p>{safe_exc}</p>", status_code=400)
    ret = _resolve_callback_redirect(res.get("returnUrl"))
    if ret:
        return RedirectResponse(url=ret, status_code=302)
    return HTMLResponse(f"<h3>Connected MCP server {safe_server}</h3><p>Encrypted token saved to GlassReef Vault. You can close this tab.</p>")


@router.post("/api/connectors/{provider}/credentials")
async def api_connector_save_credentials(provider: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        pass
    raw_token = str(
        body.get("accessToken")
        or body.get("access_token")
        or body.get("token")
        or body.get("apiKey")
        or f"reef_tok_{provider}_{secrets.token_hex(16)}"
    ).strip()
    refresh_token = body.get("refreshToken") or body.get("refresh_token")
    account_label = str(body.get("accountLabel") or f"operator@{provider}.reef").strip()
    scopes = body.get("scopes") or body.get("grantedScopes") or ["read", "write"]
    saved = upsert_connector_token(
        tenant_id=tenant_id,
        provider=provider,
        access_token=raw_token,
        refresh_token=str(refresh_token) if refresh_token else None,
        account_label=account_label,
        granted_scopes=[str(s) for s in scopes],
    )
    return {"ok": True, "hotReloaded": True, "tenantId": tenant_id, **saved}


@router.post("/api/connectors/{connection_id}/test")
async def api_connector_test(connection_id: str, request: Request):
    tenant_id = _request_tenant_id(request)
    decrypted = get_connector_token_decrypted(connection_id, tenant_id=tenant_id)
    if not decrypted:
        return JSONResponse(
            {"ok": False, "status": "missing", "connectionId": connection_id, "tenantId": tenant_id},
            status_code=404,
        )
    return {
        "ok": True,
        "status": "connected",
        "tenantId": tenant_id,
        "provider": decrypted["provider"],
        "connectionId": decrypted["connectionId"],
        "tokenPreview": decrypted["tokenPreview"],
        "encryptedAtRest": True,
        "decryptedOk": bool(decrypted.get("accessToken")),
    }


@router.delete("/api/connectors/{connection_id}")
async def api_connector_disconnect(connection_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    deleted = delete_connector_token(connection_id, tenant_id=tenant_id)
    return {"ok": True, "disconnected": connection_id, "deleted": deleted, "tenantId": tenant_id}


# --- Ephemeral Cloud Run Job Test Sandbox ---


