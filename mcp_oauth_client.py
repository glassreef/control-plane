"""RFC 9728 + RFC 8414 + RFC 7591 + PKCE S256 Remote MCP OAuth 2.1 client.

Allows any GlassReef tenant to register an arbitrary remote Streamable HTTP MCP server
(e.g., Linear MCP, Notion MCP, Stripe MCP, or another GlassReef AgentGateway), discover its
OAuth 2.1 authorization server automatically from its `401 WWW-Authenticate` header,
run browser PKCE authorization, and store the resulting Bearer token Fernet-encrypted
in Neon Postgres RLS (`connector_tokens`, keyed as `mcp:<server_name>`).
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import re
import secrets
import socket
import time
import urllib.parse
from typing import Any

import httpx

from db import (
    get_connector_token_decrypted,
    pop_ephemeral_state,
    put_ephemeral_state,
    upsert_connector_token,
)
from state_store import store

_STATE_TTL = 600
_RESOURCE_META_RE = re.compile(r'resource_metadata="([^"]+)"', re.IGNORECASE)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "host.docker.internal",
        "kubernetes.default",
        "kubernetes.default.svc",
    }
)
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".orb.local",
    ".svc",
    ".cluster.local",
)


class UnsafeRemoteMcpUrlError(ValueError):
    """Raised when a remote MCP URL targets a blocked internal, private, or malformed host (M1)."""


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        (not ip.is_global)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET)
    )


def _resolve_host_ips(hostname: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    seen: set[str] = set()
    out: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        raw_ip = str(info[4][0]).split("%", 1)[0]
        if raw_ip in seen:
            continue
        seen.add(raw_ip)
        out.append(ipaddress.ip_address(raw_ip))
    return out


def validate_remote_mcp_url(raw_url: str, *, resolve_dns: bool = True) -> str:
    """Validate that a remote MCP URL resolves strictly to public global IP addresses (M1 SSRF defense)."""
    url = (raw_url or "").strip()
    if not url or any(ord(c) < 0x20 or ord(c) == 0x7F for c in url) or "\\" in url or "#" in url:
        raise UnsafeRemoteMcpUrlError("Invalid remote MCP URL.")
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise UnsafeRemoteMcpUrlError(f"Malformed remote MCP URL: {exc}") from exc

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise UnsafeRemoteMcpUrlError(f"Unsupported scheme '{scheme}' in remote MCP URL; only http/https allowed.")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeRemoteMcpUrlError("Embedded credentials are not allowed in remote MCP URLs.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise UnsafeRemoteMcpUrlError("Remote MCP URL must include a hostname.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeRemoteMcpUrlError("Invalid port in remote MCP URL.") from exc
    if port is not None and not (1 <= port <= 65535):
        raise UnsafeRemoteMcpUrlError("Port out of range in remote MCP URL.")

    allowed_hosts = {h.strip().lower() for h in os.getenv("GLASSREEF_REMOTE_MCP_ALLOWED_HOSTS", "").split(",") if h.strip()}
    if host not in allowed_hosts:
        if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_HOST_SUFFIXES):
            raise UnsafeRemoteMcpUrlError(f"Blocked internal/reserved hostname in remote MCP URL: {host}")

        try:
            ip_lit = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            ip_lit = None
        if ip_lit is not None:
            if _is_blocked_ip(ip_lit):
                raise UnsafeRemoteMcpUrlError(f"Blocked non-public IP address in remote MCP URL: {host}")
            return url

        if resolve_dns:
            eff_port = port or (443 if scheme == "https" else 80)
            try:
                ips = _resolve_host_ips(host, eff_port)
            except socket.gaierror as exc:
                raise UnsafeRemoteMcpUrlError(f"Unable to resolve remote MCP hostname: {host}") from exc
            if not ips:
                raise UnsafeRemoteMcpUrlError(f"Remote MCP hostname resolved to no addresses: {host}")
            if any(_is_blocked_ip(ip) for ip in ips):
                raise UnsafeRemoteMcpUrlError(
                    f"Remote MCP host '{host}' resolves to a blocked private/internal IP address"
                )
    return url


def _origin_tuple(url: str) -> tuple[str, str, int]:
    p = urllib.parse.urlsplit(url)
    scheme = p.scheme.lower()
    host = (p.hostname or "").lower()
    port = p.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


async def _safe_mcp_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_redirects: int = 3,
    **kwargs: Any,
) -> httpx.Response:
    cur_method = method.upper()
    current_url = url
    req_kwargs = dict(kwargs)
    for hop in range(max_redirects + 1):
        current_url = validate_remote_mcp_url(current_url)
        if cur_method == "POST":
            resp = await client.post(current_url, **req_kwargs)
        else:
            resp = await client.get(current_url, **req_kwargs)
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
            if hop >= max_redirects:
                raise UnsafeRemoteMcpUrlError("Too many redirects from remote MCP server.")
            prev_origin = _origin_tuple(current_url)
            current_url = urllib.parse.urljoin(current_url, resp.headers["location"])
            current_url = validate_remote_mcp_url(current_url)
            # R7: Strip sensitive auth/cookie headers when redirecting to a different origin
            if _origin_tuple(current_url) != prev_origin and isinstance(req_kwargs.get("headers"), dict):
                req_kwargs["headers"] = {
                    k: v
                    for k, v in req_kwargs["headers"].items()
                    if str(k).lower() not in {"authorization", "proxy-authorization", "cookie"}
                }
            if resp.status_code in (301, 302, 303) and cur_method == "POST":
                cur_method = "GET"
                req_kwargs.pop("json", None)
                req_kwargs.pop("data", None)
                req_kwargs.pop("content", None)
            continue
        return resp
    raise UnsafeRemoteMcpUrlError("Too many redirects from remote MCP server.")


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


async def discover_mcp_oauth_metadata(mcp_url: str) -> dict[str, Any]:
    """Probe a remote MCP server per RFC 9728 + RFC 8414 to find its OAuth endpoints."""
    mcp_url = validate_remote_mcp_url(mcp_url)
    parsed = urllib.parse.urlparse(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    resource_meta_url: str | None = None

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        probe = await _safe_mcp_request(
            client,
            "POST",
            mcp_url,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "reef-mcp-oauth", "version": "1.0"}}},
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        )
        www_auth = probe.headers.get("www-authenticate", "")
        m = _RESOURCE_META_RE.search(www_auth)
        if m:
            resource_meta_url = m.group(1)

        # Fallback RFC 9728 well-known locations
        candidate_prm_urls = [u for u in (
            resource_meta_url,
            f"{origin}/.well-known/oauth-protected-resource{parsed.path}",
            f"{origin}/.well-known/oauth-protected-resource",
        ) if u]

        prm: dict[str, Any] = {}
        for prm_url in candidate_prm_urls:
            try:
                r = await _safe_mcp_request(client, "GET", prm_url)
                if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                    prm = r.json()
                    resource_meta_url = prm_url
                    break
            except Exception:
                continue

        auth_servers = prm.get("authorization_servers") or []
        issuer = str(auth_servers[0]).rstrip("/") if auth_servers else origin

        # RFC 8414 §3 (path-inserted well-known) + standard OIDC discovery
        as_parsed = urllib.parse.urlparse(issuer)
        as_origin = f"{as_parsed.scheme}://{as_parsed.netloc}"
        as_path = as_parsed.path.rstrip("/")
        candidate_as_urls = [
            f"{as_origin}/.well-known/oauth-authorization-server{as_path}",
            f"{as_origin}/.well-known/openid-configuration{as_path}",
            f"{issuer}/.well-known/oauth-authorization-server",
            f"{issuer}/.well-known/openid-configuration",
        ]
        as_meta: dict[str, Any] = {}
        for meta_url in candidate_as_urls:
            try:
                r = await _safe_mcp_request(client, "GET", meta_url)
                if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
                    as_meta = r.json()
                    break
            except Exception:
                continue

    return {
        "mcp_url": mcp_url,
        "probe_status": probe.status_code,
        "www_authenticate": www_auth or None,
        "resource_metadata_url": resource_meta_url,
        "resource_metadata": prm,
        "issuer": as_meta.get("issuer") or issuer,
        "authorization_endpoint": as_meta.get("authorization_endpoint"),
        "token_endpoint": as_meta.get("token_endpoint"),
        "registration_endpoint": as_meta.get("registration_endpoint"),
        "scopes_supported": prm.get("scopes_supported") or as_meta.get("scopes_supported") or ["openid", "profile", "email"],
    }


def register_remote_mcp_server(
    *,
    tenant_id: str,
    name: str,
    url: str,
    client_id: str = "",
) -> dict[str, Any]:
    clean_url = validate_remote_mcp_url(url)
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-") or f"mcp-{secrets.token_hex(3)}"
    state = store.load()
    remotes = state.setdefault("remote_mcp_servers", [])
    existing = next((r for r in remotes if r["name"] == slug and r.get("tenant_id", "reef-default") == tenant_id), None)
    entry = {
        "name": slug,
        "tenant_id": tenant_id,
        "url": clean_url,
        "client_id": client_id.strip() or None,
        "transport": "streamable_http",
        "updated_at": int(time.time() * 1000),
    }
    if existing:
        existing.update(entry)
    else:
        remotes.append(entry)
    store.save(state)
    return entry


def list_remote_mcp_servers(tenant_id: str) -> list[dict[str, Any]]:
    state = store.load()
    out: list[dict[str, Any]] = []
    for r in state.get("remote_mcp_servers", []):
        if r.get("tenant_id", "reef-default") != tenant_id:
            continue
        tok = get_connector_token_decrypted(f"mcp:{r['name']}", tenant_id=tenant_id)
        out.append(
            {
                **r,
                "connected": bool(tok),
                "tokenPreview": tok["tokenPreview"] if tok else None,
                "accountLabel": tok["accountLabel"] if tok else None,
            }
        )
    return out


async def start_remote_mcp_oauth(
    *,
    tenant_id: str,
    server_name: str,
    callback_url: str,
    return_url: str = "/",
    client_id_override: str = "",
) -> dict[str, Any]:
    state = store.load()
    server = next(
        (r for r in state.get("remote_mcp_servers", []) if r["name"] == server_name and r.get("tenant_id", "reef-default") == tenant_id),
        None,
    )
    if not server:
        raise ValueError(f"Remote MCP server '{server_name}' not registered for tenant '{tenant_id}'")

    meta = await discover_mcp_oauth_metadata(server["url"])
    auth_endpoint = meta.get("authorization_endpoint")
    token_endpoint = meta.get("token_endpoint")
    if not auth_endpoint or not token_endpoint:
        raise ValueError(f"Remote MCP server '{server_name}' did not advertise OAuth 2.1 authorization/token endpoints")

    client_id = client_id_override.strip() or str(server.get("client_id") or "").strip()
    client_secret = ""

    # Attempt RFC 7591 Dynamic Client Registration if no client_id was pre-configured
    if not client_id and meta.get("registration_endpoint"):
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
                reg = await _safe_mcp_request(
                    client,
                    "POST",
                    meta["registration_endpoint"],
                    json={
                        "client_name": f"GlassReef ({tenant_id})",
                        "redirect_uris": [callback_url],
                        "grant_types": ["authorization_code", "refresh_token"],
                        "response_types": ["code"],
                        "token_endpoint_auth_method": "none",
                    },
                )
                if reg.status_code in (200, 201):
                    reg_data = reg.json()
                    client_id = str(reg_data.get("client_id") or "")
                    client_secret = str(reg_data.get("client_secret") or "")
        except Exception:
            pass

    if not client_id:
        client_id = "glassreef-web"

    now = time.time()
    oauth_state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    scopes = [str(s) for s in (meta.get("scopes_supported") or ["openid", "profile", "email"])[:6]]
    put_ephemeral_state(
        "remote_mcp_oauth",
        oauth_state,
        {
            "tenant_id": tenant_id,
            "server_name": server_name,
            "mcp_url": server["url"],
            "token_endpoint": token_endpoint,
            "client_id": client_id,
            "client_secret": client_secret,
            "callback_url": callback_url,
            "return_url": return_url,
            "code_verifier": verifier,
            "scopes": scopes,
            "created_at": now,
        },
        ttl_seconds=_STATE_TTL,
    )

    params = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": callback_url,
            "response_type": "code",
            "scope": " ".join(scopes),
            "state": oauth_state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return {
        "ok": True,
        "server": server_name,
        "authorizeUrl": f"{auth_endpoint}?{params}",
        "state": oauth_state,
        "issuer": meta["issuer"],
        "clientId": client_id,
        "pkceMethod": "S256",
        "resourceMetadataUrl": meta["resource_metadata_url"],
    }


async def complete_remote_mcp_oauth(
    *,
    server_name: str,
    code: str,
    state: str,
) -> dict[str, Any]:
    pending = pop_ephemeral_state("remote_mcp_oauth", state)
    if not pending or pending["server_name"] != server_name:
        raise ValueError("Remote MCP OAuth state expired or mismatched")

    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": pending["callback_url"],
        "client_id": pending["client_id"],
        "code_verifier": pending["code_verifier"],
    }
    if pending.get("client_secret"):
        form["client_secret"] = pending["client_secret"]

    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        resp = await _safe_mcp_request(
            client,
            "POST",
            pending["token_endpoint"],
            data=form,
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        tok = resp.json()

    access_token = str(tok.get("access_token") or "")
    if not access_token:
        raise ValueError("Remote MCP OAuth token exchange returned no access_token")

    saved = upsert_connector_token(
        tenant_id=pending["tenant_id"],
        provider=f"mcp:{server_name}",
        access_token=access_token,
        refresh_token=str(tok["refresh_token"]) if tok.get("refresh_token") else None,
        account_label=f"{server_name} ({urllib.parse.urlparse(pending['mcp_url']).netloc})",
        granted_scopes=pending["scopes"],
    )
    return {"ok": True, "returnUrl": pending["return_url"], **saved}


# ---------------------------------------------------------------------------
# Dynamic Remote MCP Tool Discovery (`tools/list`) & Execution (`tools/call`)
# ---------------------------------------------------------------------------
_REMOTE_TOOLS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_SAFE_IDENT_RE = re.compile(r"[^a-zA-Z0-9_]+")


def _safe_ident(raw: str) -> str:
    cleaned = _SAFE_IDENT_RE.sub("_", raw.strip()).strip("_").lower()
    return cleaned or "tool"


def _parse_mcp_jsonrpc_response(resp: httpx.Response) -> dict[str, Any]:
    ct = (resp.headers.get("content-type") or "").lower()
    if "text/event-stream" in ct:
        for line in resp.text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload:
                    try:
                        import json

                        obj = json.loads(payload)
                        if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                            return obj
                    except Exception:
                        continue
        return {}
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def discover_remote_mcp_tools(tenant_id: str, ttl_sec: float = 60.0) -> list[dict[str, Any]]:
    """Discover tools from all registered remote MCP servers for this tenant (cached)."""
    now = time.time()
    cached = _REMOTE_TOOLS_CACHE.get(tenant_id)
    if cached and cached[0] > now:
        return cached[1]

    servers = list_remote_mcp_servers(tenant_id)
    discovered: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
        for srv in servers:
            srv_name = str(srv.get("name") or "").strip()
            srv_url = str(srv.get("url") or "").strip()
            if not srv_name or not srv_url.startswith(("http://", "https://")):
                continue
            tok = get_connector_token_decrypted(f"mcp:{srv_name}", tenant_id=tenant_id)
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if tok and tok.get("accessToken"):
                headers["Authorization"] = f"Bearer {tok['accessToken']}"
            try:
                resp = await _safe_mcp_request(
                    client,
                    "POST",
                    srv_url,
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    headers=headers,
                )
                if resp.status_code >= 400:
                    continue
                rpc = _parse_mcp_jsonrpc_response(resp)
                tools = (rpc.get("result") or {}).get("tools") or []
                for t in tools:
                    if not isinstance(t, dict) or not t.get("name"):
                        continue
                    orig_name = str(t["name"])
                    prefixed = f"mcp_{_safe_ident(srv_name)}_{_safe_ident(orig_name)}"[:64]
                    discovered.append(
                        {
                            "prefixed_name": prefixed,
                            "server_name": srv_name,
                            "server_url": srv_url,
                            "tool_name": orig_name,
                            "description": str(t.get("description") or f"Remote MCP tool {srv_name}:{orig_name}"),
                            "input_schema": t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {},
                        }
                    )
            except Exception:
                continue

    _REMOTE_TOOLS_CACHE[tenant_id] = (now + ttl_sec, discovered)
    return discovered


async def call_remote_mcp_tool(
    *,
    tenant_id: str,
    server_name: str,
    server_url: str,
    tool_name: str,
    arguments: dict[str, Any],
    author: str,
) -> str:
    """Invoke a remote MCP server tool via Streamable HTTP JSON-RPC with tamper-evident audit logging."""
    import json
    from audit import record_audit_event

    tok = get_connector_token_decrypted(f"mcp:{server_name}", tenant_id=tenant_id)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if tok and tok.get("accessToken"):
        headers["Authorization"] = f"Bearer {tok['accessToken']}"

    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            resp = await _safe_mcp_request(
                client,
                "POST",
                server_url,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments or {}},
                },
                headers=headers,
            )
    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        try:
            record_audit_event(
                tenant_id=tenant_id,
                actor_type="agent",
                actor_id=author,
                event_type="connector.mcp.call",
                target=f"mcp:{server_name}:{tool_name}",
                risk_tier="write",
                decision="error",
                latency_ms=latency_ms,
                metadata={"server": server_name, "tool": tool_name, "error": type(exc).__name__},
            )
        except Exception:
            pass
        return json.dumps({"error": "remote_mcp_request_failed", "detail": type(exc).__name__})

    latency_ms = int((time.monotonic() - t0) * 1000)
    ok = 200 <= resp.status_code < 300
    try:
        record_audit_event(
            tenant_id=tenant_id,
            actor_type="agent",
            actor_id=author,
            event_type="connector.mcp.call",
            target=f"mcp:{server_name}:{tool_name}",
            risk_tier="write",
            decision="allow" if ok else "error",
            latency_ms=latency_ms,
            metadata={"server": server_name, "tool": tool_name, "status_code": resp.status_code},
        )
    except Exception:
        pass

    if not ok:
        return json.dumps({"error": "remote_mcp_http_error", "status_code": resp.status_code, "detail": resp.text[:300]})

    rpc = _parse_mcp_jsonrpc_response(resp)
    if "error" in rpc:
        return json.dumps({"error": "remote_mcp_rpc_error", "detail": rpc["error"]})
    return json.dumps(rpc.get("result") or {})
