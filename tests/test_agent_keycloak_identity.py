"""Tests for per-agent Keycloak OAuth 2.1 Service Account identities (distinct from human users)."""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

import auth
import main


@pytest.fixture(autouse=True)
def _clean_agent_auth_env(monkeypatch):
    for k in (
        "GLASSREEF_OIDC_ISSUER",
        "GLASSREEF_OIDC_INTERNAL_ISSUER",
        "GLASSREEF_OIDC_AUDIENCE",
        "GLASSREEF_AGENT_CLIENT_SECRETS_JSON",
        "GLASSREEF_AGENT_SECRET_CHIEF_OF_STAFF",
    ):
        monkeypatch.delenv(k, raising=False)
    auth._agent_token_cache.clear()
    yield
    auth._agent_token_cache.clear()


def _make_rsa_keypair():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return priv, priv.public_key()


def test_agent_keycloak_jwt_isolated_from_human_admin_roles(monkeypatch):
    priv, pub = _make_rsa_keypair()
    issuer = "https://auth.example.com/realms/glassreef"
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", issuer)
    monkeypatch.setenv("GLASSREEF_OIDC_AUDIENCE", "glassreef-web")

    now = int(time.time())
    # Even if a misconfigured Keycloak agent token accidentally includes owner/admin,
    # GlassReef deterministically strips human admin roles from actor_type=agent tokens.
    token = jwt.encode(
        {
            "iss": issuer,
            "aud": "glassreef-web",
            "sub": "service-account-agent-chief-of-staff",
            "azp": "agent-chief-of-staff",
            "actor_type": "agent",
            "agent_profile": "chief_of_staff",
            "tenant_id": "reef-default",
            "realm_access": {"roles": ["owner", "admin", "agent"]},
            "iat": now,
            "exp": now + 300,
        },
        priv,
        algorithm="RS256",
    )

    ctx = auth.verify_oidc_token(token, issuer=issuer, audience="glassreef-web", public_key=pub)
    assert ctx.actor_type == "agent"
    assert ctx.agent_profile == "chief_of_staff"
    assert ctx.acting_agent == "agent:chief_of_staff"
    assert ctx.tenant_id == "reef-default"
    assert "agent" in ctx.roles
    assert "owner" not in ctx.roles
    assert "admin" not in ctx.roles

    # Confirm the agent identity is blocked (403) from human-admin routes
    monkeypatch.setattr(main, "resolve_request_auth", lambda _req: ctx)
    client = TestClient(main.app)
    resp = client.post("/api/identity/agents/chief_of_staff/token")
    assert resp.status_code == 403


def test_mint_keycloak_agent_token_client_credentials_and_cache(monkeypatch):
    priv, pub = _make_rsa_keypair()
    issuer = "https://auth.example.com/realms/glassreef"
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", issuer)
    monkeypatch.setenv("GLASSREEF_OIDC_AUDIENCE", "glassreef-web")
    monkeypatch.setenv(
        "GLASSREEF_AGENT_CLIENT_SECRETS_JSON",
        json.dumps({"chief_of_staff": "super-secret-cos"}),
    )

    now = int(time.time())
    fake_jwt = jwt.encode(
        {
            "iss": issuer,
            "aud": "glassreef-web",
            "sub": "svc-cos-123",
            "azp": "agent-chief-of-staff",
            "actor_type": "agent",
            "agent_profile": "chief_of_staff",
            "tenant_id": "reef-default",
            "realm_access": {"roles": ["agent"]},
            "iat": now,
            "exp": now + 600,
        },
        priv,
        algorithm="RS256",
    )

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"access_token": fake_jwt, "token_type": "Bearer", "expires_in": 600}

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post = AsyncMock(return_value=mock_resp)
    monkeypatch.setattr(auth.httpx, "AsyncClient", lambda **_kw: mock_client)
    monkeypatch.setattr(
        auth,
        "_get_jwks_client",
        lambda *_a, **_kw: MagicMock(get_signing_key_from_jwt=lambda _t: MagicMock(key=pub)),
    )

    # First call hits Keycloak token endpoint
    client = TestClient(main.app)
    monkeypatch.setattr(
        main,
        "resolve_request_auth",
        lambda _req: auth.AuthContext(
            user_id="mark",
            tenant_id="reef-default",
            roles=("owner", "admin"),
            authenticated=True,
        ),
    )

    list_resp = client.get("/api/identity/agents")
    assert list_resp.status_code == 200
    agents = {a["profile"]: a for a in list_resp.json()["agents"]}
    assert agents["chief_of_staff"]["client_id"] == "agent-chief-of-staff"
    assert agents["chief_of_staff"]["configured"] is True
    assert agents["research"]["configured"] is False

    r1 = client.post("/api/identity/agents/chief_of_staff/token")
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["actor_type"] == "agent"
    assert d1["agent_profile"] == "chief_of_staff"
    assert d1["roles"] == ["agent"]
    assert d1["client_id"] == "agent-chief-of-staff"

    # Second call uses cache (still only 1 POST to Keycloak)
    r2 = client.post("/api/identity/agents/chief_of_staff/token")
    assert r2.status_code == 200
    assert mock_client.__aenter__.return_value.post.await_count == 1
