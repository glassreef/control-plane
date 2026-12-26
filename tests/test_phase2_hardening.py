"""Phase 2 multi-tenant hardening tests (H3 signed MCP tokens, H4 RBAC, H5 OIDC strictness, H6 state safety)."""

from __future__ import annotations

from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

import auth
import main
from state_store import STATE_SCHEMA_VERSION, StateStore


# ---------------------------------------------------------------------------
# H3: Per-tenant signed MCP tokens
# ---------------------------------------------------------------------------


def test_h3_mcp_tenant_token_roundtrip_and_tamper(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MCP_TOKEN", "test-mcp-signing-secret-32bytes!!")
    tok = auth.mint_mcp_tenant_token(tenant_id="tenant-alpha", actor="factory-runner", ttl_seconds=300)
    verified = auth.verify_mcp_tenant_token(tok)
    assert verified is not None
    assert verified["tenant_id"] == "tenant-alpha"
    assert verified["actor"] == "factory-runner"

    # Tampered token must fail verification
    tampered = tok[:-4] + "XXXX"
    assert auth.verify_mcp_tenant_token(tampered) is None

    # Wrong audience must fail verification
    bad_aud = jwt.encode(
        {"iss": "reef-control-plane", "aud": "wrong-aud", "sub": "x", "tenant_id": "tenant-alpha", "exp": 9999999999},
        "test-mcp-signing-secret-32bytes!!",
        algorithm="HS256",
    )
    assert auth.verify_mcp_tenant_token(bad_aud) is None


def test_h3_mcp_middleware_rejects_static_token_when_oidc_enabled(monkeypatch):
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.example.com/realms/glassreef")
    monkeypatch.setenv("GLASSREEF_OIDC_AUDIENCE", "glassreef-web")
    monkeypatch.delenv("GLASSREEF_ALLOW_STATIC_MCP_TOKEN", raising=False)

    client = TestClient(main.app, raise_server_exceptions=False)
    resp = client.post(
        "/kanban/mcp",
        headers={"Authorization": f"Bearer {main.MCP_TOKEN}", "X-GlassReef-Tenant-Id": "victim-tenant"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# H4: RBAC owner/admin enforcement on privileged routes
# ---------------------------------------------------------------------------


def _mock_oidc_user(monkeypatch, roles: tuple[str, ...], tenant_id: str = "tenant-rbac"):
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.example.com/realms/glassreef")
    monkeypatch.setenv("GLASSREEF_OIDC_AUDIENCE", "glassreef-web")
    ctx = auth.AuthContext(
        user_id="user-1",
        tenant_id=tenant_id,
        roles=roles,
        authenticated=True,
        subject="user-1",
        email="user@example.com",
    )
    monkeypatch.setattr(main, "resolve_request_auth", lambda req: ctx)


def test_h4_member_blocked_on_privileged_routes(monkeypatch):
    _mock_oidc_user(monkeypatch, roles=("member",))
    client = TestClient(main.app, raise_server_exceptions=False)
    hdrs = {"Authorization": "Bearer fake"}

    assert client.put("/api/profiles/reef/policy", headers=hdrs, json={"allowed_tools": ["*"]}).status_code == 403
    assert client.put("/api/profiles/reef/soul", headers=hdrs, json={"content": "hacked"}).status_code == 403
    assert client.post("/api/approvals/appr-1/decide", headers=hdrs, json={"decision": "approve"}).status_code == 403
    assert client.post("/api/skills/kanban-dispatch/approve", headers=hdrs, json={}).status_code == 403
    assert client.post("/api/skills/kanban-dispatch/rollback", headers=hdrs).status_code == 403
    assert client.post("/api/tenant/bootstrap", headers=hdrs, json={"preset_id": "software-factory"}).status_code == 403
    assert client.post("/api/federation/invites", headers=hdrs, json={"name": "peer"}).status_code == 403


def test_h4_owner_allowed_on_privileged_routes(monkeypatch):
    _mock_oidc_user(monkeypatch, roles=("owner",))
    client = TestClient(main.app, raise_server_exceptions=False)
    hdrs = {"Authorization": "Bearer fake"}

    resp = client.put("/api/profiles/reef/policy", headers=hdrs, json={"allowed_tools": ["*"]})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


# ---------------------------------------------------------------------------
# H5: Strict OIDC tenant claim & audience enforcement
# ---------------------------------------------------------------------------


def test_h5_require_tenant_claim_rejects_unclaimed_token(monkeypatch):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = priv.public_key()
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.example.com/realms/glassreef")
    monkeypatch.setenv("GLASSREEF_OIDC_AUDIENCE", "glassreef-web")
    monkeypatch.setenv("GLASSREEF_REQUIRE_TENANT_CLAIM", "true")

    token = jwt.encode(
        {"iss": "https://auth.example.com/realms/glassreef", "aud": "glassreef-web", "sub": "u-no-tenant", "exp": 9999999999},
        priv,
        algorithm="RS256",
    )
    with pytest.raises(main.HTTPException) as exc:
        auth.verify_oidc_token(token, public_key=pub, issuer="https://auth.example.com/realms/glassreef", audience="glassreef-web")
    assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# H6: Non-destructive schema migration & per-tenant file isolation
# ---------------------------------------------------------------------------


def test_h6_non_destructive_upgrade_and_per_tenant_file_isolation(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    monkeypatch.setenv("LOCAL_STATE_PATH", str(tmp_path / "state.json"))

    st = StateStore()

    # 1. Legacy schema_version=1 state must NOT wipe custom boards/cards on upgrade
    legacy = {
        "schema_version": 1,
        "boards": {"custom-board": {"slug": "custom-board", "name": "Custom", "columns": ["todo"], "tasks": [{"id": "C-1", "title": "Keep Me"}]}},
    }
    upgraded, did_upgrade = st._maybe_upgrade(legacy)
    assert did_upgrade is True
    assert upgraded["schema_version"] == STATE_SCHEMA_VERSION
    assert upgraded["boards"]["custom-board"]["tasks"][0]["title"] == "Keep Me"
    assert "profiles" in upgraded  # missing keys filled additively

    # 2. Tenant A and Tenant B must persist to separate local state files
    sa = st.load("tenant-a")
    sa["custom_marker"] = "only-a"
    st.save(sa, "tenant-a")

    sb = st.load("tenant-b")
    assert sb.get("custom_marker") is None
    sb["custom_marker"] = "only-b"
    st.save(sb, "tenant-b")

    assert st.load("tenant-a")["custom_marker"] == "only-a"
    assert st.load("tenant-b")["custom_marker"] == "only-b"
    assert st.load("tenant-a")["state_rev"] >= 2
