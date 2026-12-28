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
import json
import os
import re
import secrets
import socket
import time
import urllib.parse
from typing import Any

import httpx

from db import (
    delete_connector_token,
    get_connector_token_decrypted,
    pop_ephemeral_state,
    put_ephemeral_state,
    upsert_connector_token,
)
from state_store import store

_STATE_TTL = 600
_RESOURCE_META_RE = re.compile(r'resource_metadata="([^"]+)"', re.IGNORECASE)
_VALID_AUTH_MODES = frozenset({"oauth2", "bearer", "headers", "none"})
_DISALLOWED_CUSTOM_HEADER_NAMES = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "te",
        "keep-alive",
        "proxy-connection",
    }
)

# Single-source-of-truth curated catalog of hosted Streamable HTTP MCP servers.
REMOTE_MCP_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "name": "notion",
        "label": "Notion",
        "category": "Knowledge & Docs",
        "description": "Pages, databases & workspace search",
        "url": "https://mcp.notion.com/mcp",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "atlassian",
        "label": "Atlassian",
        "category": "Knowledge & Docs",
        "description": "Jira issues & Confluence pages",
        "url": "https://mcp.atlassian.com/v1/mcp",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "context7",
        "label": "Context7 Docs",
        "category": "Knowledge & Docs",
        "description": "Up-to-date library & SDK documentation (Public)",
        "url": "https://mcp.context7.com/mcp",
        "authMode": "none",
        "requiresOAuth": False,
    },
    {
        "name": "deepwiki",
        "label": "DeepWiki",
        "category": "Knowledge & Docs",
        "description": "GitHub repository wiki & architecture Q&A (Public)",
        "url": "https://mcp.deepwiki.com/mcp",
        "authMode": "none",
        "requiresOAuth": False,
    },
    {
        "name": "linear",
        "label": "Linear",
        "category": "Issue Tracking & Code",
        "description": "Issues, cycles, projects & roadmaps",
        "url": "https://mcp.linear.app/mcp",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "github",
        "label": "GitHub",
        "category": "Issue Tracking & Code",
        "description": "Repositories, pull requests, issues & workflows",
        "url": "https://api.githubcopilot.com/mcp/",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "sentry",
        "label": "Sentry",
        "category": "Issue Tracking & Code",
        "description": "Production errors, stack traces & releases",
        "url": "https://mcp.sentry.dev/mcp",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "cloudflare",
        "label": "Cloudflare",
        "category": "Cloud & Infrastructure",
        "description": "Workers, D1, R2, KV & edge bindings",
        "url": "https://bindings.mcp.cloudflare.com/mcp",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "vercel",
        "label": "Vercel",
        "category": "Cloud & Infrastructure",
        "description": "Deployments, build logs & projects",
        "url": "https://mcp.vercel.com",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "supabase",
        "label": "Supabase",
        "category": "Cloud & Infrastructure",
        "description": "Postgres, Auth, Storage & Edge Functions",
        "url": "https://mcp.supabase.com/mcp",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "neon",
        "label": "Neon",
        "category": "Cloud & Infrastructure",
        "description": "Serverless Postgres databases & branches",
        "url": "https://mcp.neon.tech/mcp",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "figma",
        "label": "Figma",
        "category": "Design & Business",
        "description": "Design files, components & variables",
        "url": "https://mcp.figma.com/mcp",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
    {
        "name": "stripe",
        "label": "Stripe",
        "category": "Design & Business",
        "description": "Payments, customers, invoices & billing",
        "url": "https://mcp.stripe.com",
        "authMode": "oauth2",
        "requiresOAuth": True,
    },
)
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


def validate_remote_mcp_url(
    raw_url: str,
    *,
    resolve_dns: bool = True,
    extra_allowed_hosts_env: str | None = None,
) -> str:
    """Validate that a remote URL resolves strictly to public global IP addresses (M1/M7 SSRF defense)."""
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
    if extra_allowed_hosts_env:
        allowed_hosts |= {h.strip().lower() for h in os.getenv(extra_allowed_hosts_env, "").split(",") if h.strip()}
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


def get_mcp_egress_url() -> str:
    """Return optional AgentGateway internal egress proxy base URL (e.g. http://agentgateway:8086)."""
    return (os.getenv("GLASSREEF_MCP_EGRESS_URL") or "").strip().rstrip("/")


def _resolve_egress_request(
    url: str,
    headers: dict[str, str] | None,
    *,
    tenant_id: str = "",
    server_name: str = "",
) -> tuple[str, dict[str, str]]:
    """Route validated HTTPS outbound Remote MCP requests through AgentGateway when configured.

    AgentGateway's internal dynamic egress listener (port 8086) terminates the internal HTTP hop,
    enforces egress authorization + SSRF protection + unified telemetry, strips internal
    `X-GlassReef-*` headers, and opens TLS (`backendTLS: {}`) upstream to `Host`.
    """
    out_headers = dict(headers or {})
    egress_base = get_mcp_egress_url()
    if not egress_base:
        return url, out_headers

    parsed = urllib.parse.urlparse(url)
    if (parsed.scheme or "").lower() != "https" or not parsed.hostname:
        return url, out_headers

    host = parsed.hostname
    port = parsed.port or 443
    host_header = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    path_and_query = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")

    out_headers = {k: v for k, v in out_headers.items() if str(k).lower() != "host"}
    out_headers["Host"] = host_header
    out_headers["X-GlassReef-Egress-Target"] = host_header
    if tenant_id:
        out_headers["X-GlassReef-Tenant-Id"] = tenant_id
    if server_name:
        out_headers["X-GlassReef-Mcp-Server"] = server_name
    return f"{egress_base}{path_and_query}", out_headers


async def _safe_mcp_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_redirects: int = 3,
    tenant_id: str = "",
    server_name: str = "",
    **kwargs: Any,
) -> httpx.Response:
    cur_method = method.upper()
    current_url = url
    req_kwargs = dict(kwargs)
    for hop in range(max_redirects + 1):
        current_url = validate_remote_mcp_url(current_url)
        target_url, hop_headers = _resolve_egress_request(
            current_url,
            req_kwargs.get("headers") if isinstance(req_kwargs.get("headers"), dict) else None,
            tenant_id=tenant_id,
            server_name=server_name,
        )
        hop_kwargs = dict(req_kwargs)
        if hop_headers:
            hop_kwargs["headers"] = hop_headers
        if cur_method == "POST":
            resp = await client.post(target_url, **hop_kwargs)
        else:
            resp = await client.get(target_url, **hop_kwargs)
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


def _normalize_auth_mode(raw: str | None) -> str:
    mode = str(raw or "oauth2").strip().lower()
    if mode not in _VALID_AUTH_MODES:
        raise ValueError(f"Unsupported auth_mode '{mode}'. Expected one of: {', '.join(sorted(_VALID_AUTH_MODES))}")
    return mode


def _sanitize_custom_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    if not headers:
        return {}
    if not isinstance(headers, dict):
        raise ValueError("custom_headers must be an object mapping header names to string values")
    clean: dict[str, str] = {}
    for raw_k, raw_v in headers.items():
        k = str(raw_k or "").strip()
        v = str(raw_v or "").strip()
        if not k or not v:
            continue
        if any(c in k for c in "\r\n:") or any(c in v for c in "\r\n"):
            raise ValueError(f"Invalid header name or value for '{k}'")
        if k.lower() in _DISALLOWED_CUSTOM_HEADER_NAMES:
            raise ValueError(f"Header '{k}' is not allowed in custom MCP headers")
        clean[k] = v
    return clean


def invalidate_remote_mcp_tools_cache(tenant_id: str | None = None) -> None:
    if tenant_id is None:
        _REMOTE_TOOLS_CACHE.clear()
    else:
        _REMOTE_TOOLS_CACHE.pop(tenant_id, None)


def register_remote_mcp_server(
    *,
    tenant_id: str,
    name: str,
    url: str,
    client_id: str = "",
    auth_mode: str = "oauth2",
    bearer_token: str = "",
    custom_headers: dict[str, Any] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    clean_url = validate_remote_mcp_url(url)
    mode = _normalize_auth_mode(auth_mode)
    clean_headers = _sanitize_custom_headers(custom_headers)
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-") or f"mcp-{secrets.token_hex(3)}"
    state = store.load()
    remotes = state.setdefault("remote_mcp_servers", [])
    existing = next((r for r in remotes if r["name"] == slug and r.get("tenant_id", "reef-default") == tenant_id), None)

    header_keys = sorted(clean_headers.keys()) if clean_headers else (list(existing.get("header_keys") or []) if existing and mode == "headers" else [])
    entry = {
        "name": slug,
        "tenant_id": tenant_id,
        "url": clean_url,
        "client_id": client_id.strip() or None,
        "auth_mode": mode,
        "enabled": bool(enabled),
        "header_keys": header_keys,
        "transport": "streamable_http",
        "updated_at": int(time.time() * 1000),
    }
    if existing:
        existing.update(entry)
    else:
        remotes.append(entry)
    store.save(state)

    if mode == "bearer" and bearer_token.strip():
        upsert_connector_token(
            tenant_id=tenant_id,
            provider=f"mcp:{slug}",
            access_token=bearer_token.strip(),
            account_label=f"{slug} (Bearer)",
            granted_scopes=["bearer"],
        )
    elif mode == "headers" and clean_headers:
        upsert_connector_token(
            tenant_id=tenant_id,
            provider=f"mcp-headers:{slug}",
            access_token=json.dumps(clean_headers),
            account_label=f"{slug} ({len(clean_headers)} header{'s' if len(clean_headers) != 1 else ''})",
            granted_scopes=header_keys,
        )

    invalidate_remote_mcp_tools_cache(tenant_id)
    return entry


def update_remote_mcp_server(
    *,
    tenant_id: str,
    server_name: str,
    url: str | None = None,
    client_id: str | None = None,
    auth_mode: str | None = None,
    bearer_token: str | None = None,
    custom_headers: dict[str, Any] | None = None,
    enabled: bool | None = None,
) -> dict[str, Any]:
    state = store.load()
    remotes = state.setdefault("remote_mcp_servers", [])
    existing = next(
        (r for r in remotes if r["name"] == server_name and r.get("tenant_id", "reef-default") == tenant_id),
        None,
    )
    if not existing:
        raise KeyError(f"Remote MCP server '{server_name}' not found")

    if url is not None and url.strip():
        existing["url"] = validate_remote_mcp_url(url)
    if client_id is not None:
        existing["client_id"] = client_id.strip() or None
    if auth_mode is not None:
        existing["auth_mode"] = _normalize_auth_mode(auth_mode)
    if enabled is not None:
        existing["enabled"] = bool(enabled)

    eff_mode = str(existing.get("auth_mode") or "oauth2")
    if custom_headers is not None:
        clean_headers = _sanitize_custom_headers(custom_headers)
        existing["header_keys"] = sorted(clean_headers.keys())
        if clean_headers:
            upsert_connector_token(
                tenant_id=tenant_id,
                provider=f"mcp-headers:{server_name}",
                access_token=json.dumps(clean_headers),
                account_label=f"{server_name} ({len(clean_headers)} header{'s' if len(clean_headers) != 1 else ''})",
                granted_scopes=existing["header_keys"],
            )
    if bearer_token is not None and bearer_token.strip():
        upsert_connector_token(
            tenant_id=tenant_id,
            provider=f"mcp:{server_name}",
            access_token=bearer_token.strip(),
            account_label=f"{server_name} (Bearer)",
            granted_scopes=["bearer"],
        )
    if eff_mode == "none":
        delete_connector_token(f"mcp:{server_name}", tenant_id=tenant_id)
        delete_connector_token(f"mcp-headers:{server_name}", tenant_id=tenant_id)
        existing["header_keys"] = []

    existing["updated_at"] = int(time.time() * 1000)
    store.save(state)
    invalidate_remote_mcp_tools_cache(tenant_id)
    return dict(existing)


def delete_remote_mcp_server(*, tenant_id: str, server_name: str) -> bool:
    state = store.load()
    remotes = state.get("remote_mcp_servers", [])
    remaining = [
        r for r in remotes
        if not (r["name"] == server_name and r.get("tenant_id", "reef-default") == tenant_id)
    ]
    removed = len(remaining) != len(remotes)
    if removed:
        state["remote_mcp_servers"] = remaining
        store.save(state)
    delete_connector_token(f"mcp:{server_name}", tenant_id=tenant_id)
    delete_connector_token(f"mcp-headers:{server_name}", tenant_id=tenant_id)
    invalidate_remote_mcp_tools_cache(tenant_id)
    return removed


def list_remote_mcp_servers(tenant_id: str) -> list[dict[str, Any]]:
    state = store.load()
    out: list[dict[str, Any]] = []
    for r in state.get("remote_mcp_servers", []):
        if r.get("tenant_id", "reef-default") != tenant_id:
            continue
        mode = str(r.get("auth_mode") or "oauth2")
        enabled = r.get("enabled", True) is not False
        tok = get_connector_token_decrypted(f"mcp:{r['name']}", tenant_id=tenant_id)
        hdr_tok = get_connector_token_decrypted(f"mcp-headers:{r['name']}", tenant_id=tenant_id) if mode == "headers" else None
        if mode == "none":
            connected = True
            token_preview = None
            account_label = "Public (no auth)"
        elif mode == "headers":
            connected = bool(hdr_tok)
            token_preview = hdr_tok["tokenPreview"] if hdr_tok else None
            account_label = hdr_tok["accountLabel"] if hdr_tok else None
        else:
            connected = bool(tok)
            token_preview = tok["tokenPreview"] if tok else None
            account_label = tok["accountLabel"] if tok else None
        out.append(
            {
                **r,
                "authMode": mode,
                "auth_mode": mode,
                "enabled": enabled,
                "headerKeys": list(r.get("header_keys") or []),
                "connected": connected,
                "tokenPreview": token_preview,
                "accountLabel": account_label,
            }
        )
    return out


def get_remote_mcp_catalog(tenant_id: str) -> list[dict[str, Any]]:
    """Return the curated Remote MCP catalog enriched with tenant registration/connection state."""
    registered = {s["name"]: s for s in list_remote_mcp_servers(tenant_id)}
    items: list[dict[str, Any]] = []
    for preset in REMOTE_MCP_CATALOG:
        srv = registered.get(preset["name"])
        items.append(
            {
                **preset,
                "registered": srv is not None,
                "connected": bool(srv and srv.get("connected")),
                "enabled": bool(srv.get("enabled", True)) if srv else False,
            }
        )
    return items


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
    # Persist discovered token_endpoint & client_id for transparent refresh_token retries.
    try:
        st = store.load(pending["tenant_id"])
        for srv in st.get("remote_mcp_servers", []):
            if srv.get("name") == server_name and srv.get("tenant_id", "reef-default") == pending["tenant_id"]:
                srv["token_endpoint"] = pending["token_endpoint"]
                if pending.get("client_id"):
                    srv["oauth_client_id"] = pending["client_id"]
                store.save(st, pending["tenant_id"])
                break
    except Exception:
        pass
    invalidate_remote_mcp_tools_cache(pending["tenant_id"])
    return {"ok": True, "returnUrl": pending["return_url"], **saved}


# ---------------------------------------------------------------------------
# Dynamic Remote MCP Tool Discovery (`tools/list`), Testing & Execution (`tools/call`)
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


def _build_remote_mcp_headers(tenant_id: str, srv_name: str, auth_mode: str = "oauth2") -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    mode = str(auth_mode or "oauth2").strip().lower()
    if mode == "none":
        return headers
    if mode == "headers":
        hdr_tok = get_connector_token_decrypted(f"mcp-headers:{srv_name}", tenant_id=tenant_id)
        if hdr_tok and hdr_tok.get("accessToken"):
            try:
                parsed = json.loads(hdr_tok["accessToken"])
                if isinstance(parsed, dict):
                    headers.update(_sanitize_custom_headers(parsed))
            except Exception:
                pass
        return headers
    tok = get_connector_token_decrypted(f"mcp:{srv_name}", tenant_id=tenant_id)
    if tok and tok.get("accessToken"):
        headers["Authorization"] = f"Bearer {tok['accessToken']}"
    return headers


def _lookup_remote_mcp_server(tenant_id: str, server_name: str) -> dict[str, Any] | None:
    try:
        state = store.load(tenant_id)
    except Exception:
        return None
    return next(
        (
            r
            for r in state.get("remote_mcp_servers", [])
            if r.get("name") == server_name and r.get("tenant_id", "reef-default") == tenant_id
        ),
        None,
    )


async def _try_refresh_remote_mcp_oauth(client: httpx.AsyncClient, tenant_id: str, srv: dict[str, Any] | None) -> str | None:
    if not srv or str(srv.get("auth_mode") or "oauth2") != "oauth2":
        return None
    token_endpoint = str(srv.get("token_endpoint") or "").strip()
    if not token_endpoint:
        return None
    srv_name = str(srv.get("name") or "").strip()
    tok = get_connector_token_decrypted(f"mcp:{srv_name}", tenant_id=tenant_id)
    refresh_token = str((tok or {}).get("refreshToken") or "").strip()
    if not refresh_token:
        return None
    client_id = str(srv.get("oauth_client_id") or srv.get("client_id") or "glassreef-web").strip()
    try:
        resp = await _safe_mcp_request(
            client,
            "POST",
            token_endpoint,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            },
            headers={"Accept": "application/json"},
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        new_access = str(data.get("access_token") or "").strip()
        if not new_access:
            return None
        upsert_connector_token(
            tenant_id=tenant_id,
            provider=f"mcp:{srv_name}",
            access_token=new_access,
            refresh_token=str(data.get("refresh_token") or refresh_token),
            account_label=str((tok or {}).get("accountLabel") or f"{srv_name}"),
            granted_scopes=list((tok or {}).get("grantedScopes") or ["openid"]),
        )
        return new_access
    except Exception:
        return None


def _needs_session_handshake(resp: httpx.Response) -> bool:
    if resp.status_code in (400, 404, 406):
        low = (resp.text or "").lower()
        if any(k in low for k in ("session", "initialize", "mcp-session-id")):
            return True
    if 200 <= resp.status_code < 300:
        rpc = _parse_mcp_jsonrpc_response(resp)
        err = rpc.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or "").lower()
            if any(k in msg for k in ("session", "initialize", "not initialized")):
                return True
    return False


async def _mcp_jsonrpc_post(
    client: httpx.AsyncClient,
    srv_url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    tenant_id: str = "",
    srv: dict[str, Any] | None = None,
) -> httpx.Response:
    req_headers = dict(headers)
    srv_name = str((srv or {}).get("name") or "")
    resp = await _safe_mcp_request(
        client,
        "POST",
        srv_url,
        json=payload,
        headers=req_headers,
        tenant_id=tenant_id,
        server_name=srv_name,
    )
    if resp.status_code == 401 and tenant_id and srv:
        refreshed = await _try_refresh_remote_mcp_oauth(client, tenant_id, srv)
        if refreshed:
            req_headers["Authorization"] = f"Bearer {refreshed}"
            resp = await _safe_mcp_request(
                client,
                "POST",
                srv_url,
                json=payload,
                headers=req_headers,
                tenant_id=tenant_id,
                server_name=srv_name,
            )
    if _needs_session_handshake(resp):
        init_resp = await _safe_mcp_request(
            client,
            "POST",
            srv_url,
            json={
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "glassreef-mcp", "version": "1.0"},
                },
            },
            headers=req_headers,
            tenant_id=tenant_id,
            server_name=srv_name,
        )
        session_id = init_resp.headers.get("mcp-session-id") or init_resp.headers.get("Mcp-Session-Id")
        if session_id:
            req_headers["Mcp-Session-Id"] = session_id
        if 200 <= init_resp.status_code < 300:
            resp = await _safe_mcp_request(
                client,
                "POST",
                srv_url,
                json=payload,
                headers=req_headers,
                tenant_id=tenant_id,
                server_name=srv_name,
            )
    return resp


async def test_remote_mcp_server(*, tenant_id: str, server_name: str) -> dict[str, Any]:
    """Probe a registered remote MCP server (`tools/list` with session handshake fallback)."""
    srv = _lookup_remote_mcp_server(tenant_id, server_name)
    if not srv:
        raise KeyError(f"Remote MCP server '{server_name}' not found")
    srv_url = str(srv.get("url") or "").strip()
    auth_mode = str(srv.get("auth_mode") or "oauth2")
    headers = _build_remote_mcp_headers(tenant_id, server_name, auth_mode)
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            resp = await _mcp_jsonrpc_post(
                client,
                srv_url,
                headers,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                tenant_id=tenant_id,
                srv=srv,
            )
    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "server": server_name,
            "url": srv_url,
            "authMode": auth_mode,
            "statusCode": None,
            "latencyMs": latency_ms,
            "toolCount": 0,
            "toolsPreview": [],
            "authRequired": False,
            "error": str(exc) or type(exc).__name__,
        }

    latency_ms = int((time.monotonic() - t0) * 1000)
    if resp.status_code in (401, 403):
        return {
            "ok": False,
            "server": server_name,
            "url": srv_url,
            "authMode": auth_mode,
            "statusCode": resp.status_code,
            "latencyMs": latency_ms,
            "toolCount": 0,
            "toolsPreview": [],
            "authRequired": True,
            "error": f"HTTP {resp.status_code}: authorization required ({auth_mode}).",
        }
    if resp.status_code >= 400:
        return {
            "ok": False,
            "server": server_name,
            "url": srv_url,
            "authMode": auth_mode,
            "statusCode": resp.status_code,
            "latencyMs": latency_ms,
            "toolCount": 0,
            "toolsPreview": [],
            "authRequired": False,
            "error": f"HTTP {resp.status_code}: {(resp.text or '')[:200]}",
        }
    rpc = _parse_mcp_jsonrpc_response(resp)
    if "error" in rpc:
        return {
            "ok": False,
            "server": server_name,
            "url": srv_url,
            "authMode": auth_mode,
            "statusCode": resp.status_code,
            "latencyMs": latency_ms,
            "toolCount": 0,
            "toolsPreview": [],
            "authRequired": False,
            "error": str(rpc["error"]),
        }
    tools = [t for t in ((rpc.get("result") or {}).get("tools") or []) if isinstance(t, dict) and t.get("name")]
    return {
        "ok": True,
        "server": server_name,
        "url": srv_url,
        "authMode": auth_mode,
        "statusCode": resp.status_code,
        "latencyMs": latency_ms,
        "toolCount": len(tools),
        "toolsPreview": [str(t["name"]) for t in tools[:8]],
        "authRequired": False,
        "error": None,
    }


async def discover_remote_mcp_tools(tenant_id: str, ttl_sec: float = 60.0) -> list[dict[str, Any]]:
    """Discover tools from all registered, enabled remote MCP servers for this tenant (cached)."""
    now = time.time()
    cached = _REMOTE_TOOLS_CACHE.get(tenant_id)
    if cached and cached[0] > now:
        return cached[1]

    servers = list_remote_mcp_servers(tenant_id)
    discovered: list[dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
        for srv in servers:
            if srv.get("enabled", True) is False:
                continue
            srv_name = str(srv.get("name") or "").strip()
            srv_url = str(srv.get("url") or "").strip()
            if not srv_name or not srv_url.startswith(("http://", "https://")):
                continue
            auth_mode = str(srv.get("auth_mode") or srv.get("authMode") or "oauth2")
            headers = _build_remote_mcp_headers(tenant_id, srv_name, auth_mode)
            try:
                resp = await _mcp_jsonrpc_post(
                    client,
                    srv_url,
                    headers,
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    tenant_id=tenant_id,
                    srv=srv,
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
    from audit import record_audit_event

    srv = _lookup_remote_mcp_server(tenant_id, server_name)
    auth_mode = str((srv or {}).get("auth_mode") or "oauth2")
    headers = _build_remote_mcp_headers(tenant_id, server_name, auth_mode)

    egress_mode = "agentgateway" if (get_mcp_egress_url() and server_url.lower().startswith("https://")) else "direct"
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            resp = await _mcp_jsonrpc_post(
                client,
                server_url,
                headers,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments or {}},
                },
                tenant_id=tenant_id,
                srv=srv,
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
                metadata={"server": server_name, "tool": tool_name, "egress_mode": egress_mode, "error": type(exc).__name__},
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
            metadata={"server": server_name, "tool": tool_name, "egress_mode": egress_mode, "status_code": resp.status_code},
        )
    except Exception:
        pass

    if not ok:
        return json.dumps({"error": "remote_mcp_http_error", "status_code": resp.status_code, "detail": resp.text[:300]})

    rpc = _parse_mcp_jsonrpc_response(resp)
    if "error" in rpc:
        return json.dumps({"error": "remote_mcp_rpc_error", "detail": rpc["error"]})
    return json.dumps(rpc.get("result") or {})
