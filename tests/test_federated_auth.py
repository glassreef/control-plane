"""Unit tests for Multi-Issuer OIDC Federation (Entra ID, Okta, Keycloak, RFC 8693 sub+act)."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

import auth


def _make_rsa_keypair():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return priv, priv.public_key()


def test_entra_id_federated_issuer_and_rfc8693_act(monkeypatch):
    priv, pub = _make_rsa_keypair()
    entra_iss = "https://login.microsoftonline.com/contoso-tid/v2.0"
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")
    monkeypatch.setenv(
        "GLASSREEF_OIDC_FEDERATED_ISSUERS",
        json.dumps([
            {
                "issuer": entra_iss,
                "provider_type": "entra",
                "label": "Contoso Entra ID",
                "audience": "api://glassreef-api",
                "tenant_id_override": "contoso-tid",
            }
        ]),
    )
    monkeypatch.setattr(
        auth,
        "_get_jwks_client",
        lambda issuer, jwks_uri=None: SimpleNamespace(
            get_signing_key_from_jwt=lambda _tok: SimpleNamespace(key=pub)
        ),
    )

    now = int(time.time())
    token = jwt.encode(
        {
            "iss": entra_iss,
            "aud": "api://glassreef-api",
            "sub": "entra-user-sub-1",
            "tid": "contoso-tid",
            "upn": "ciso@contoso.com",
            "roles": ["ai-security-reviewer"],
            "act": {"sub": "entra-agent-01"},
            "iat": now,
            "exp": now + 300,
        },
        priv,
        algorithm="RS256",
    )

    ctx = auth.verify_oidc_token(token)
    assert ctx.authenticated is True
    assert ctx.provider_type == "entra"
    assert ctx.tenant_id == "contoso-tid"
    assert ctx.email == "ciso@contoso.com"
    assert ctx.acting_agent == "entra-agent-01"
    assert "ai-security-reviewer" in ctx.roles


def test_okta_federated_issuer_with_groups_and_org_id(monkeypatch):
    priv, pub = _make_rsa_keypair()
    okta_iss = "https://acme.okta.com/oauth2/default"
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "")
    monkeypatch.setenv(
        "GLASSREEF_OIDC_FEDERATED_ISSUERS",
        json.dumps([
            {
                "issuer": okta_iss,
                "provider_type": "okta",
                "label": "Acme Okta Workforce",
                "audience": "glassreef-web",
                "allowed_tenants": ["acme-corp"],
            }
        ]),
    )
    monkeypatch.setattr(
        auth,
        "_get_jwks_client",
        lambda issuer, jwks_uri=None: SimpleNamespace(
            get_signing_key_from_jwt=lambda _tok: SimpleNamespace(key=pub)
        ),
    )

    now = int(time.time())
    token = jwt.encode(
        {
            "iss": okta_iss,
            "aud": "glassreef-web",
            "sub": "00u12345",
            "org_id": "acme-corp",
            "email": "auditor@acme.com",
            "groups": ["ai-governance", "internal-audit"],
            "iat": now,
            "exp": now + 300,
        },
        priv,
        algorithm="RS256",
    )

    ctx = auth.verify_oidc_token(token)
    assert ctx.provider_type == "okta"
    assert ctx.tenant_id == "acme-corp"
    assert ctx.email == "auditor@acme.com"
    assert "ai-governance" in ctx.roles
    assert "internal-audit" in ctx.roles


def test_untrusted_issuer_rejected_401(monkeypatch):
    priv, _ = _make_rsa_keypair()
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")
    monkeypatch.setenv("GLASSREEF_OIDC_FEDERATED_ISSUERS", "[]")

    now = int(time.time())
    token = jwt.encode(
        {
            "iss": "https://evil.example.com",
            "sub": "attacker",
            "iat": now,
            "exp": now + 300,
        },
        priv,
        algorithm="RS256",
    )

    with pytest.raises(HTTPException) as exc:
        auth.verify_oidc_token(token)
    assert exc.value.status_code == 401
    assert "Untrusted OIDC issuer" in str(exc.value.detail)
