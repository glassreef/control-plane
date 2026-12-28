"""Custom Keycloak / Multi-Issuer OIDC JWKS authentication & tenant context extraction.

- Strictly keeps `GET /api/status` and `GET /api/health` anonymous (GlassReef wire contract).
- When `GLASSREEF_OIDC_ISSUER` (primary) and/or `GLASSREEF_OIDC_FEDERATED_ISSUERS` (JSON array) are set,
  enforces Bearer JWT verification against the matching trusted issuer's JWKS endpoint
  (Keycloak, Microsoft Entra ID, Okta, Google, or custom OIDC/SPIFFE) on all `/api/*` REST routes
  and `/api/ws` ticket minting.
- Extracts `sub`, `email`, `tenant_id`, `roles`, and RFC 8693 `act.sub` (acting agent workload)
  so every Postgres transaction runs under `SET LOCAL app.current_tenant_id = <tenant_id>`.
- When no issuer is configured (spike open mode), resolves `tenant_id` from
  `X-GlassReef-Tenant-Id` header or `GLASSREEF_DEFAULT_TENANT_ID`.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Any
import urllib.parse

import httpx
import jwt
from fastapi import HTTPException, Request

from db import DEFAULT_TENANT_ID
from vault import derive_purpose_key

ADMIN_ROLES = frozenset({"owner", "admin", "reef-admin", "realm-admin", "platform-admin"})


@dataclass(frozen=True)
class TrustedOidcIssuer:
    issuer: str
    jwks_uri: str
    audience: str = ""
    provider_type: str = "custom"  # keycloak | entra | okta | google | custom
    label: str = ""
    tenant_id_override: str | None = None
    tenant_claim: str | None = None
    sponsor_claim: str | None = None
    role_claim: str | None = None
    is_federated: bool = False
    allowed_tenants: tuple[str, ...] = ()


@dataclass(frozen=True)
class AuthContext:
    user_id: str
    tenant_id: str
    roles: tuple[str, ...]
    authenticated: bool
    subject: str | None = None
    email: str | None = None
    issuer: str | None = None
    provider_type: str = "keycloak"
    acting_agent: str | None = None
    actor_type: str = "human"  # human | agent
    agent_profile: str | None = None


_jwks_client_cache: dict[str, jwt.PyJWKClient] = {}
_agent_token_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _infer_provider_type(issuer: str) -> str:
    low = issuer.lower()
    if "login.microsoftonline.com" in low or "sts.windows.net" in low:
        return "entra"
    if ".okta.com" in low or ".oktapreview.com" in low:
        return "okta"
    if "accounts.google.com" in low:
        return "google"
    if "/realms/" in low:
        return "keycloak"
    return "custom"


def _default_jwks_uri(issuer: str, provider_type: str | None = None) -> str:
    iss = issuer.rstrip("/")
    ptype = provider_type or _infer_provider_type(iss)
    if ptype == "keycloak":
        return f"{iss}/protocol/openid-connect/certs"
    if ptype == "entra":
        return f"{iss}/discovery/v2.0/keys"
    if ptype == "okta":
        return f"{iss}/v1/keys"
    return f"{iss}/.well-known/jwks.json"


def oidc_issuer() -> str:
    return os.getenv("GLASSREEF_OIDC_ISSUER", "").strip().rstrip("/")


def oidc_audience() -> str:
    return os.getenv("GLASSREEF_OIDC_AUDIENCE", "").strip()


def oidc_client_id() -> str:
    return os.getenv("GLASSREEF_OIDC_CLIENT_ID", "").strip() or oidc_audience() or "glassreef-web"


def get_trusted_issuers() -> list[TrustedOidcIssuer]:
    """Return the primary OIDC issuer plus any federated BYO IdPs from `GLASSREEF_OIDC_FEDERATED_ISSUERS`."""
    issuers: list[TrustedOidcIssuer] = []
    primary = oidc_issuer()
    if primary:
        ptype = _infer_provider_type(primary)
        explicit_jwks = os.getenv("GLASSREEF_OIDC_JWKS_URL", "").strip()
        issuers.append(
            TrustedOidcIssuer(
                issuer=primary,
                jwks_uri=explicit_jwks or _default_jwks_uri(primary, ptype),
                audience=oidc_audience(),
                provider_type=ptype,
                label="Primary SSO (Keycloak)" if ptype == "keycloak" else f"Primary SSO ({ptype.title()})",
            )
        )

    raw_fed = os.getenv("GLASSREEF_OIDC_FEDERATED_ISSUERS", "").strip()
    if raw_fed:
        try:
            parsed = json.loads(raw_fed)
        except Exception:
            parsed = []
        if isinstance(parsed, list):
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                iss = str(item.get("issuer") or "").strip().rstrip("/")
                if not iss:
                    continue
                ptype = str(item.get("provider_type") or _infer_provider_type(iss)).strip().lower()
                jwks_uri = str(item.get("jwks_uri") or "").strip() or _default_jwks_uri(iss, ptype)
                raw_allowed = item.get("allowed_tenants")
                allowed_tenants: tuple[str, ...] = ()
                if isinstance(raw_allowed, list):
                    allowed_tenants = tuple(str(t).strip() for t in raw_allowed if str(t).strip())
                elif isinstance(raw_allowed, str) and raw_allowed.strip():
                    allowed_tenants = tuple(t.strip() for t in raw_allowed.split(",") if t.strip())
                issuers.append(
                    TrustedOidcIssuer(
                        issuer=iss,
                        jwks_uri=jwks_uri,
                        audience=str(item.get("audience") or "").strip(),
                        provider_type=ptype,
                        label=str(item.get("label") or f"Federated {ptype.title()}"),
                        tenant_id_override=(str(item["tenant_id_override"]).strip() if item.get("tenant_id_override") else None),
                        tenant_claim=(str(item["tenant_claim"]).strip() if item.get("tenant_claim") else None),
                        sponsor_claim=(str(item["sponsor_claim"]).strip() if item.get("sponsor_claim") else None),
                        role_claim=(str(item["role_claim"]).strip() if item.get("role_claim") else None),
                        is_federated=True,
                        allowed_tenants=allowed_tenants,
                    )
                )
    return issuers


def is_oidc_enabled() -> bool:
    return bool(get_trusted_issuers())


def is_open_mode_allowed() -> bool:
    """Explicit opt-in required to run without OIDC authentication (M5)."""
    return os.getenv("GLASSREEF_ALLOW_OPEN_MODE", "").strip().lower() in {"1", "true", "yes"}


def list_identity_providers_public() -> dict[str, Any]:
    """Non-secret metadata for configured trusted OIDC issuers & supported federation patterns."""
    issuers = get_trusted_issuers()
    return {
        "oidc_enabled": bool(issuers),
        "trusted_issuers": [
            {
                "issuer": item.issuer,
                "provider_type": item.provider_type,
                "label": item.label or item.provider_type.title(),
                "audience": item.audience or None,
                "jwks_uri": item.jwks_uri,
                "tenant_claim": item.tenant_claim or ("tid" if item.provider_type == "entra" else "tenant_id/org_id"),
                "role_claim": item.role_claim or ("groups" if item.provider_type == "okta" else "roles/realm_access.roles"),
                "supports_rfc8693_act": True,
            }
            for item in issuers
        ],
        "federation_modes": [
            {
                "id": "direct_byo_oidc",
                "name": "Direct BYO OIDC (Zero Keycloak)",
                "providers": ["Microsoft Entra ID", "Okta", "Google Workspace", "Custom OIDC"],
                "description": "Register customer issuer & JWKS in GLASSREEF_OIDC_FEDERATED_ISSUERS; tokens verify directly at the edge.",
            },
            {
                "id": "brokered_keycloak_idp",
                "name": "Brokered Multi-IdP Federation",
                "providers": ["Keycloak 26 Broker", "Entra SAML/OIDC", "Okta OIDC"],
                "description": "Federate multiple enterprise IdPs behind one realm with normalized tenant_id & role claims.",
            },
            {
                "id": "rfc8693_sub_act",
                "name": "RFC 8693 Workload Delegation (sub + act)",
                "providers": ["Entra Agent ID", "SPIFFE/SPIRE", "GlassReef Fleet Clients"],
                "description": "Binds accountable human sponsor (sub) distinctly from acting agent workload (act.sub / azp).",
            },
        ],
        "enterprise_adapter_targets": [
            {"id": "entra", "name": "Microsoft Entra ID + Agent ID", "status": "multi_issuer_ready"},
            {"id": "okta", "name": "Okta Workforce & Workload Identity", "status": "multi_issuer_ready"},
            {"id": "google", "name": "Google Workspace / IAM Workload Identity", "status": "multi_issuer_ready"},
            {"id": "spiffe", "name": "SPIFFE / SPIRE Workload Identities", "status": "spec_supported"},
        ],
    }


def oidc_internal_issuer() -> str:
    """Internal issuer base URL for server-to-IdP calls (e.g. `http://keycloak:8080/realms/glassreef` in Docker)."""
    return (os.getenv("GLASSREEF_OIDC_INTERNAL_ISSUER") or oidc_issuer()).strip().rstrip("/")


_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def clear_oidc_discovery_cache() -> None:
    """Test helper to clear cached OIDC discovery documents."""
    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE.clear()


def _rewrite_issuer_prefix(url: str, from_base: str, to_base: str) -> str:
    clean = (url or "").strip()
    fb = (from_base or "").strip().rstrip("/")
    tb = (to_base or "").strip().rstrip("/")
    if clean and fb and tb and fb != tb and clean.startswith(fb):
        return tb + clean[len(fb):]
    return clean


def get_oidc_discovery_document(
    issuer: str | None = None,
    *,
    ttl_sec: int = 3600,
) -> dict[str, Any]:
    """Fetch and TTL-cache `{issuer}/.well-known/openid-configuration` (returns `{}` if unreachable)."""
    base = (issuer or oidc_internal_issuer() or oidc_issuer()).strip().rstrip("/")
    if not base or os.getenv("GLASSREEF_OIDC_DISABLE_DISCOVERY", "").strip().lower() in {"1", "true", "yes"}:
        return {}

    now = time.time()
    with _DISCOVERY_LOCK:
        cached = _DISCOVERY_CACHE.get(base)
        if cached and cached[0] > now:
            return dict(cached[1])

    doc: dict[str, Any] = {}
    cache_ttl = 60.0
    try:
        resp = httpx.get(f"{base}/.well-known/openid-configuration", timeout=2.0)
        if resp.status_code == 200:
            parsed = resp.json()
            if isinstance(parsed, dict):
                doc = parsed
                cache_ttl = float(max(30, ttl_sec))
    except Exception:
        doc = {}

    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE[base] = (now + cache_ttl, doc)
    return dict(doc)


def _fallback_oidc_endpoint(base: str, kind: str) -> str:
    iss = (base or "").strip().rstrip("/")
    ptype = _infer_provider_type(iss)
    if ptype == "keycloak":
        suffix = {"authorize": "auth", "token": "token", "end_session": "logout"}[kind]
        return f"{iss}/protocol/openid-connect/{suffix}"
    if ptype == "entra":
        root = iss[:-5] if iss.endswith("/v2.0") else iss
        suffix = {"authorize": "authorize", "token": "token", "end_session": "logout"}[kind]
        return f"{root}/oauth2/v2.0/{suffix}"
    if ptype == "okta":
        suffix = {"authorize": "authorize", "token": "token", "end_session": "logout"}[kind]
        return f"{iss}/v1/{suffix}"
    if ptype == "google":
        if kind == "authorize":
            return "https://accounts.google.com/o/oauth2/v2/auth"
        if kind == "token":
            return "https://oauth2.googleapis.com/token"
        return ""
    suffix = {"authorize": "authorize", "token": "token", "end_session": "logout"}[kind]
    return f"{iss}/oauth2/{suffix}"


def oidc_token_endpoint() -> str:
    override = (os.getenv("GLASSREEF_OIDC_TOKEN_ENDPOINT") or "").strip()
    if override:
        return override
    internal = oidc_internal_issuer()
    public = oidc_issuer()
    doc = get_oidc_discovery_document(internal)
    discovered = str(doc.get("token_endpoint") or "").strip()
    if discovered:
        return _rewrite_issuer_prefix(discovered, public, internal)
    return _fallback_oidc_endpoint(internal, "token")


def oidc_authorize_endpoint() -> str:
    override = (os.getenv("GLASSREEF_OIDC_AUTHORIZE_ENDPOINT") or "").strip()
    if override:
        return override
    internal = oidc_internal_issuer()
    public = oidc_issuer()
    doc = get_oidc_discovery_document(internal)
    discovered = str(doc.get("authorization_endpoint") or "").strip()
    if discovered:
        return _rewrite_issuer_prefix(discovered, internal, public)
    return _fallback_oidc_endpoint(public, "authorize")


def oidc_end_session_endpoint() -> str:
    override = (os.getenv("GLASSREEF_OIDC_END_SESSION_ENDPOINT") or "").strip()
    if override:
        return override
    internal = oidc_internal_issuer()
    public = oidc_issuer()
    doc = get_oidc_discovery_document(internal)
    discovered = str(doc.get("end_session_endpoint") or "").strip()
    if discovered:
        return _rewrite_issuer_prefix(discovered, internal, public)
    return _fallback_oidc_endpoint(public, "end_session")


def build_oidc_end_session_url(
    *,
    post_logout_redirect_uri: str | None = None,
    client_id: str | None = None,
) -> str | None:
    """Build a provider-agnostic OIDC RP-Initiated Logout URL."""
    endpoint = oidc_end_session_endpoint()
    if not endpoint:
        return None
    params: dict[str, str] = {"client_id": (client_id or oidc_client_id()).strip()}
    if post_logout_redirect_uri and post_logout_redirect_uri.strip():
        params["post_logout_redirect_uri"] = post_logout_redirect_uri.strip()
    return f"{endpoint}?{urllib.parse.urlencode(params)}"


def _format_bearer_payload(tok_data: dict[str, Any]) -> dict[str, Any]:
    access_token = str(tok_data.get("access_token") or "")
    if not access_token:
        raise HTTPException(status_code=502, detail="Keycloak did not return an access_token")
    expires_in = int(tok_data.get("expires_in") or 900)
    claims = verify_oidc_token(access_token)
    return {
        "ok": True,
        "access_token": access_token,
        "refresh_token": tok_data.get("refresh_token"),
        "token_type": tok_data.get("token_type") or "Bearer",
        "expires_in": expires_in,
        "expires_at": int(time.time()) + expires_in,
        "provider": claims.provider_type,
        "user_id": claims.user_id,
        "email": claims.email,
        "tenant_id": claims.tenant_id,
    }


async def _post_oidc_token(form_data: dict[str, str]) -> dict[str, Any]:
    if not is_oidc_enabled():
        raise HTTPException(status_code=400, detail="OIDC is not enabled on this server")
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            oidc_token_endpoint(),
            data=form_data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if resp.status_code != 200:
        try:
            err = resp.json()
            msg = err.get("error_description") or err.get("error") or resp.text
        except Exception:
            msg = resp.text
        raise HTTPException(status_code=401 if resp.status_code in (400, 401) else 502, detail=str(msg))
    return _format_bearer_payload(resp.json())


async def exchange_keycloak_password(username: str, password: str) -> dict[str, Any]:
    return await _post_oidc_token({
        "client_id": oidc_client_id(),
        "grant_type": "password",
        "username": username,
        "password": password,
        "scope": "openid profile email",
    })


async def exchange_keycloak_code(code: str, code_verifier: str, redirect_uri: str) -> dict[str, Any]:
    return await _post_oidc_token({
        "client_id": oidc_client_id(),
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
    })


async def refresh_keycloak_token(refresh_token: str) -> dict[str, Any]:
    return await _post_oidc_token({
        "client_id": oidc_client_id(),
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    })


def build_keycloak_authorize_url(
    *,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    code_challenge_method: str = "S256",
) -> str:
    params = urllib.parse.urlencode({
        "client_id": oidc_client_id(),
        "response_type": "code",
        "scope": "openid profile email",
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
    })
    return f"{oidc_authorize_endpoint()}?{params}"


def _get_jwks_client(issuer: str, jwks_uri: str | None = None) -> jwt.PyJWKClient:
    jwks_url = (jwks_uri or "").strip() or os.getenv("GLASSREEF_OIDC_JWKS_URL", "").strip() or _default_jwks_uri(issuer)
    client = _jwks_client_cache.get(jwks_url)
    if client is None:
        client = jwt.PyJWKClient(jwks_url, cache_keys=True)
        _jwks_client_cache[jwks_url] = client
    return client


def verify_oidc_token(
    token: str,
    *,
    issuer: str | None = None,
    audience: str | None = None,
    public_key: Any = None,
    algorithms: list[str] | None = None,
) -> AuthContext:
    algs = algorithms or ["RS256", "ES256"]
    matched_cfg: TrustedOidcIssuer | None = None

    if issuer is not None:
        iss = issuer.rstrip("/")
        aud = audience if audience is not None else oidc_audience()
    else:
        trusted = get_trusted_issuers()
        try:
            unverified = jwt.decode(token, options={"verify_signature": False})
            token_iss = str(unverified.get("iss") or "").strip().rstrip("/")
        except jwt.InvalidTokenError as exc:
            raise HTTPException(status_code=401, detail=f"Invalid OIDC token: {exc}") from exc

        if trusted:
            matched_cfg = next((item for item in trusted if item.issuer == token_iss), None)
            if matched_cfg is None:
                raise HTTPException(status_code=401, detail=f"Untrusted OIDC issuer: {token_iss or 'missing'}")
            iss = matched_cfg.issuer
            aud = audience if audience is not None else matched_cfg.audience
        else:
            iss = token_iss
            aud = audience if audience is not None else oidc_audience()

    try:
        if public_key is not None:
            key = public_key
        else:
            jwks_uri = matched_cfg.jwks_uri if matched_cfg else None
            signing_key = _get_jwks_client(iss, jwks_uri=jwks_uri).get_signing_key_from_jwt(token)
            key = signing_key.key

        require_aud = os.getenv("GLASSREEF_OIDC_REQUIRE_AUDIENCE", "true").strip().lower() not in {"0", "false", "no"}
        if require_aud and not aud and is_oidc_enabled():
            raise HTTPException(
                status_code=401,
                detail="OIDC audience is not configured for this issuer; refusing unverified audience (H5).",
            )
        decode_kwargs: dict[str, Any] = {
            "algorithms": algs,
            "options": {"verify_aud": bool(aud)},
        }
        if iss:
            decode_kwargs["issuer"] = iss
        if aud:
            decode_kwargs["audience"] = aud

        claims = jwt.decode(token, key, **decode_kwargs)
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=f"Invalid OIDC token: {exc}") from exc

    sub = str(claims.get("sub") or claims.get("oid") or "anonymous")
    sponsor_claim = matched_cfg.sponsor_claim if matched_cfg else None
    email = (
        claims.get(sponsor_claim)
        if sponsor_claim and claims.get(sponsor_claim)
        else (claims.get("email") or claims.get("preferred_username") or claims.get("upn"))
    )
    email_str = str(email) if email else None

    if matched_cfg and matched_cfg.is_federated:
        # M3: Federated OIDC issuers must be explicitly bound to a tenant (tenant_id_override or allowed_tenants).
        if not matched_cfg.tenant_id_override and not matched_cfg.allowed_tenants:
            raise HTTPException(
                status_code=403,
                detail="Federated OIDC issuer is not bound to a tenant (configure tenant_id_override or allowed_tenants).",
            )

    if matched_cfg and matched_cfg.tenant_id_override:
        tenant = matched_cfg.tenant_id_override
    elif matched_cfg and matched_cfg.tenant_claim and claims.get(matched_cfg.tenant_claim):
        tenant = str(claims[matched_cfg.tenant_claim])
    else:
        raw_tenant = (
            claims.get("tenant_id")
            or claims.get("org_id")
            or claims.get("organization")
            or claims.get("tid")
        )
        if raw_tenant:
            tenant = str(raw_tenant).strip()
        elif os.getenv("GLASSREEF_REQUIRE_TENANT_CLAIM", "true").strip().lower() not in {"0", "false", "no"}:
            raise HTTPException(
                status_code=403,
                detail="OIDC token is missing a required tenant claim (tenant_id / org_id / tid).",
            )
        else:
            tenant = DEFAULT_TENANT_ID

    if matched_cfg and matched_cfg.is_federated and matched_cfg.allowed_tenants:
        if tenant not in matched_cfg.allowed_tenants:
            raise HTTPException(
                status_code=403,
                detail=f"Tenant '{tenant}' is not allowed for federated issuer '{matched_cfg.issuer}'.",
            )

    realm_roles = (claims.get("realm_access") or {}).get("roles") or []
    direct_roles = claims.get("roles") or []
    group_roles = claims.get("groups") or []
    custom_roles = claims.get(matched_cfg.role_claim) if (matched_cfg and matched_cfg.role_claim) else []
    if isinstance(custom_roles, str):
        custom_roles = [custom_roles]
    if isinstance(group_roles, str):
        group_roles = [group_roles]
    roles = tuple(sorted({str(r) for r in (*realm_roles, *direct_roles, *(group_roles or []), *(custom_roles or []))}))

    act_claim = claims.get("act")
    acting_agent: str | None = None
    if isinstance(act_claim, dict) and act_claim.get("sub"):
        acting_agent = str(act_claim["sub"])
    elif claims.get("appid"):
        acting_agent = str(claims["appid"])

    raw_actor_type = str(claims.get("actor_type") or "").strip().lower()
    raw_agent_profile = str(claims.get("agent_profile") or "").strip() or None
    azp = str(claims.get("azp") or "").strip()
    is_agent_principal = (
        raw_actor_type == "agent"
        or bool(raw_agent_profile)
        or azp.startswith("agent-")
    )
    actor_type = "agent" if is_agent_principal else "human"
    if is_agent_principal:
        # Deterministic invariant: Keycloak agent service accounts can NEVER hold any admin role (M4).
        roles = tuple(sorted({*(r for r in roles if str(r).strip().lower() not in ADMIN_ROLES), "agent"}))
        if not raw_agent_profile and azp.startswith("agent-"):
            raw_agent_profile = azp[len("agent-"):].replace("-", "_")
        if not acting_agent and raw_agent_profile:
            acting_agent = f"agent:{raw_agent_profile}"

    provider_type = matched_cfg.provider_type if matched_cfg else _infer_provider_type(iss)
    return AuthContext(
        user_id=sub,
        tenant_id=tenant,
        roles=roles,
        authenticated=True,
        subject=sub,
        email=email_str,
        issuer=iss or None,
        provider_type=provider_type,
        acting_agent=acting_agent,
        actor_type=actor_type,
        agent_profile=raw_agent_profile,
    )


def resolve_request_auth(request: Request) -> AuthContext:
    if not is_oidc_enabled():
        tenant = (request.headers.get("x-glassreef-tenant-id") or DEFAULT_TENANT_ID).strip() or DEFAULT_TENANT_ID
        return AuthContext(user_id="spike-user", tenant_id=tenant, roles=("admin",), authenticated=False)

    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        return verify_oidc_token(token)

    cookie_token = (request.cookies.get("reef_session") or "").strip()
    if cookie_token:
        return verify_oidc_token(cookie_token)

    raise HTTPException(status_code=401, detail="Missing Bearer token")


def mint_profile_identity_jwt(
    *,
    tenant_id: str,
    dept_id: str,
    sponsor_sub: str,
    profile_name: str,
    blueprint_id: str = "software-factory",
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    """Mint a short-lived RFC 8693 Profile Identity JWT carrying `sub` (human sponsor) + `act` (agent)."""
    import secrets
    import time

    secret = derive_purpose_key(
        "profile_identity_jwt",
        explicit_env="GLASSREEF_PROFILE_JWT_SECRET",
        dev_fallback="reef-dev-profile-jwt-secret",
    )
    now = int(time.time())
    claims = {
        "iss": "reef-control-plane",
        "aud": "reef-gateway",
        "sub": sponsor_sub or "user:operator",
        "act": {
            "sub": f"profile:{profile_name}",
            "dept": dept_id,
            "bp": blueprint_id,
            "fleet_client": f"reef-fleet-{dept_id}",
        },
        "tid": tenant_id,
        "jti": f"pjwt_{secrets.token_hex(8)}",
        "iat": now,
        "exp": now + max(60, min(ttl_seconds, 600)),
    }
    token = jwt.encode(claims, secret, algorithm="HS256")
    return {"token": token, "claims": claims}


def _mcp_token_signing_secret() -> str:
    # M8: Dedicated MCP signing key or HKDF domain-separated derivation from vault master key.
    explicit = os.getenv("GLASSREEF_MCP_SIGNING_SECRET", "").strip()
    if explicit:
        return explicit
    import base64

    derived = derive_purpose_key(
        "mcp_tenant_token",
        explicit_env="GLASSREEF_MCP_SIGNING_SECRET",
        dev_fallback="reef-dev-mcp-signing-secret",
    )
    return base64.urlsafe_b64encode(derived).decode("ascii")


def mint_mcp_tenant_token(
    *,
    tenant_id: str,
    actor: str = "mcp-agent",
    agent_profile: str | None = None,
    ttl_seconds: int = 3600,
) -> str:
    """Mint an HS256-signed per-tenant MCP Bearer token binding `tenant_id` and `agent_profile` (H3, M2)."""
    import time

    clean_tenant = (tenant_id or "").strip()
    if not clean_tenant:
        raise ValueError("tenant_id is required to mint an MCP tenant token")
    now = int(time.time())
    clean_actor = (actor or "mcp-agent").strip()
    clean_profile = (agent_profile or "").strip() or None
    claims: dict[str, Any] = {
        "iss": "reef-control-plane",
        "aud": "reef-mcp",
        "sub": clean_actor,
        "tenant_id": clean_tenant,
        "iat": now,
        "exp": now + max(60, int(ttl_seconds)),
    }
    if clean_profile:
        claims["agent_profile"] = clean_profile
    return str(jwt.encode(claims, _mcp_token_signing_secret(), algorithm="HS256"))


def verify_mcp_tenant_token(token: str) -> dict[str, Any] | None:
    """Verify an HS256 per-tenant MCP Bearer token and return its claims, or None."""
    tok = (token or "").strip()
    if not tok or tok.count(".") != 2:
        return None
    try:
        claims = jwt.decode(
            tok,
            _mcp_token_signing_secret(),
            algorithms=["HS256"],
            audience="reef-mcp",
            issuer="reef-control-plane",
        )
    except (jwt.InvalidTokenError, RuntimeError):
        return None
    tid = str(claims.get("tenant_id") or "").strip()
    if not tid:
        return None
    return {
        "tenant_id": tid,
        "actor": str(claims.get("sub") or "mcp-agent"),
        "agent_profile": (str(claims.get("agent_profile") or "").strip() or None),
        "exp": claims.get("exp"),
    }


# ---------------------------------------------------------------------------
# Per-Agent Keycloak Service Account Identities (OAuth 2.1 client_credentials)
# ---------------------------------------------------------------------------

_DEFAULT_AGENT_PROFILES = ("chief_of_staff", "research", "architect")


def get_agent_keycloak_client_id(profile_slug: str) -> str:
    clean = (profile_slug or "").strip().lower().replace("_", "-")
    if not clean:
        raise ValueError("profile_slug is required")
    return clean if clean.startswith("agent-") else f"agent-{clean}"


def _load_agent_client_secrets() -> dict[str, str]:
    secrets_map: dict[str, str] = {}
    raw_json = os.getenv("GLASSREEF_AGENT_CLIENT_SECRETS_JSON", "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if str(v or "").strip():
                        secrets_map[str(k).strip().lower()] = str(v).strip()
        except Exception:
            pass
    for key, val in os.environ.items():
        if key.startswith("GLASSREEF_AGENT_SECRET_") and val.strip():
            prof = key[len("GLASSREEF_AGENT_SECRET_"):].strip().lower()
            secrets_map[prof] = val.strip()
    return secrets_map


def list_agent_keycloak_identities() -> dict[str, Any]:
    """Return non-secret metadata for per-agent Keycloak service-account identities."""
    secrets_map = _load_agent_client_secrets()
    all_profiles = list(dict.fromkeys([*_DEFAULT_AGENT_PROFILES, *secrets_map.keys()]))
    iss = oidc_issuer()
    agents = []
    for prof in all_profiles:
        cid = get_agent_keycloak_client_id(prof)
        configured = bool(secrets_map.get(prof) or secrets_map.get(cid))
        agents.append({
            "profile": prof,
            "client_id": cid,
            "actor_type": "agent",
            "grant_type": "client_credentials",
            "configured": configured,
        })
    return {
        "ok": True,
        "oidc_enabled": is_oidc_enabled(),
        "issuer": iss or None,
        "jwks_uri": _default_jwks_uri(iss) if iss else None,
        "agents": agents,
    }


async def mint_keycloak_agent_token(
    profile_slug: str,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Mint a real Keycloak RS256 OAuth 2.1 `client_credentials` token for an AI agent."""
    if not is_oidc_enabled():
        raise HTTPException(status_code=400, detail="OIDC is not enabled on this server.")
    prof = (profile_slug or "").strip().lower()
    cid = get_agent_keycloak_client_id(prof)
    secrets_map = _load_agent_client_secrets()
    client_secret = secrets_map.get(prof) or secrets_map.get(cid)
    if not client_secret:
        raise HTTPException(
            status_code=404,
            detail=f"No Keycloak service-account secret configured for agent '{prof}' (client_id='{cid}').",
        )

    now = time.time()
    cached = _agent_token_cache.get(cid)
    if not force_refresh and cached and cached[0] > now + 30:
        return cached[1]

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            oidc_token_endpoint(),
            data={
                "grant_type": "client_credentials",
                "client_id": cid,
                "client_secret": client_secret,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"Keycloak agent token request failed ({resp.status_code}): {resp.text[:200]}")

    tok_data = resp.json()
    access_token = str(tok_data.get("access_token") or "")
    if not access_token:
        raise HTTPException(status_code=502, detail="Keycloak did not return an agent access_token.")
    expires_in = int(tok_data.get("expires_in") or 900)
    ctx = verify_oidc_token(access_token)
    result = {
        "ok": True,
        "access_token": access_token,
        "token_type": tok_data.get("token_type") or "Bearer",
        "expires_in": expires_in,
        "expires_at": int(now) + expires_in,
        "client_id": cid,
        "actor_type": ctx.actor_type,
        "agent_profile": ctx.agent_profile or prof,
        "subject": ctx.subject,
        "tenant_id": ctx.tenant_id,
        "roles": list(ctx.roles),
        "issuer": ctx.issuer,
    }
    _agent_token_cache[cid] = (now + expires_in, result)
    return result
