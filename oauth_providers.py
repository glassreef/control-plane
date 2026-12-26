"""Real 3-legged OAuth 2.0 (+ PKCE S256) connector flows for GitHub, Google Calendar/Workspace, and Slack.

When a provider's `GLASSREEF_OAUTH_<PROVIDER>_CLIENT_ID` and `GLASSREEF_OAUTH_<PROVIDER>_CLIENT_SECRET`
are configured (via GCP Secret Manager), `start_provider_oauth()` returns the live upstream
consent URL and `complete_provider_oauth()` exchanges the authorization code for real
OAuth access/refresh tokens, storing them Fernet-encrypted in Neon Postgres RLS (`connector_tokens`).
When credentials are not yet configured for a provider, callers fall back cleanly to `/sandbox/authorize`.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import time
import urllib.parse
from typing import Any

import httpx

from db import pop_ephemeral_state, put_ephemeral_state, upsert_connector_token

PROVIDER_SPECS: dict[str, dict[str, Any]] = {
    "github": {
        "env_prefix": "GLASSREEF_OAUTH_GITHUB",
        "authorize_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "scopes": ["read:user", "user:email", "repo"],
        "userinfo_url": "https://api.github.com/user",
        "pkce": False,
    },
    "google-calendar": {
        "env_prefix": "GLASSREEF_OAUTH_GOOGLE",
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "scopes": [
            "openid",
            "email",
            "profile",
            "https://www.googleapis.com/auth/calendar.readonly",
            "https://www.googleapis.com/auth/calendar.events",
        ],
        "userinfo_url": "https://www.googleapis.com/oauth2/v3/userinfo",
        "pkce": True,
        "extra_auth_params": {"access_type": "offline", "prompt": "consent"},
    },
    "slack": {
        "env_prefix": "GLASSREEF_OAUTH_SLACK",
        "authorize_url": "https://slack.com/oauth/v2/authorize",
        "token_url": "https://slack.com/api/oauth.v2.access",
        "scopes": ["channels:read", "chat:write", "users:read"],
        "userinfo_url": "",
        "pkce": False,
    },
}

_STATE_TTL = 600


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _provider_creds(provider: str) -> tuple[str, str] | None:
    spec = PROVIDER_SPECS.get(provider)
    if not spec:
        return None
    prefix = spec["env_prefix"]
    cid = os.getenv(f"{prefix}_CLIENT_ID", "").strip()
    csec = os.getenv(f"{prefix}_CLIENT_SECRET", "").strip()
    if cid and csec:
        return cid, csec
    return None


def is_live_oauth_configured(provider: str) -> bool:
    return _provider_creds(provider) is not None


def start_live_provider_oauth(
    *,
    provider: str,
    tenant_id: str,
    callback_url: str,
    return_url: str = "/",
) -> dict[str, Any] | None:
    creds = _provider_creds(provider)
    if not creds:
        return None
    spec = PROVIDER_SPECS[provider]
    client_id, _ = creds

    now = time.time()
    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    put_ephemeral_state(
        "connector_oauth",
        state,
        {
            "provider": provider,
            "tenant_id": tenant_id,
            "callback_url": callback_url,
            "return_url": return_url,
            "code_verifier": verifier,
            "created_at": now,
        },
        ttl_seconds=_STATE_TTL,
    )

    params: dict[str, str] = {
        "client_id": client_id,
        "redirect_uri": callback_url,
        "response_type": "code",
        "scope": " ".join(spec["scopes"]),
        "state": state,
    }
    if spec.get("pkce"):
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
    params.update(spec.get("extra_auth_params") or {})

    return {
        "authorizeUrl": f"{spec['authorize_url']}?{urllib.parse.urlencode(params)}",
        "state": state,
        "sandbox": False,
        "oauthMode": "live",
    }


async def complete_live_provider_oauth(
    *,
    provider: str,
    code: str,
    state: str,
) -> dict[str, Any]:
    pending = pop_ephemeral_state("connector_oauth", state)
    if not pending or pending["provider"] != provider:
        raise ValueError("OAuth state expired or does not match provider")
    creds = _provider_creds(provider)
    if not creds:
        raise ValueError(f"OAuth credentials are not configured for {provider}")
    client_id, client_secret = creds
    spec = PROVIDER_SPECS[provider]

    form: dict[str, str] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": pending["callback_url"],
        "grant_type": "authorization_code",
    }
    if spec.get("pkce"):
        form["code_verifier"] = pending["code_verifier"]

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            spec["token_url"],
            data=form,
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        tok_data = resp.json()

        access_token = str(tok_data.get("access_token") or "")
        if not access_token:
            raise ValueError(f"Token exchange failed for {provider}: {tok_data.get('error') or 'no access_token'}")
        refresh_token = tok_data.get("refresh_token")

        account_label = f"operator@{provider}.reef"
        if spec.get("userinfo_url"):
            try:
                u_resp = await client.get(
                    spec["userinfo_url"],
                    headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                )
                if u_resp.status_code == 200:
                    u = u_resp.json()
                    account_label = str(u.get("email") or u.get("login") or u.get("name") or account_label)
            except Exception:
                pass
        elif provider == "slack":
            team = (tok_data.get("team") or {}).get("name")
            if team:
                account_label = f"{team} (Slack)"

    saved = upsert_connector_token(
        tenant_id=pending["tenant_id"],
        provider=provider,
        access_token=access_token,
        refresh_token=str(refresh_token) if refresh_token else None,
        account_label=account_label,
        granted_scopes=spec["scopes"],
    )
    return {
        "ok": True,
        "returnUrl": pending["return_url"],
        "tenantId": pending["tenant_id"],
        **saved,
    }
