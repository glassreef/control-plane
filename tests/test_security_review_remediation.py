"""Regression tests for all findings in the Dec 27, 2026 Claude architecture & security review."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

import auth
import factory_pipeline
import gates
import langgraph_engine
import main
import mcp_servers
import vault
from routers import deps


def _make_rsa():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return priv, priv.public_key()


def _enable_oidc(monkeypatch, pub, issuer="https://kc.example.com/realms/glassreef", aud="glassreef-web"):
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", issuer)
    monkeypatch.setenv("GLASSREEF_OIDC_AUDIENCE", aud)
    monkeypatch.setenv("GLASSREEF_VAULT_MASTER_KEY", Fernet.generate_key().decode("utf-8"))
    vault._fernet_for_key.cache_clear()
    monkeypatch.setattr(
        auth,
        "_get_jwks_client",
        lambda _iss, jwks_uri=None: SimpleNamespace(
            get_signing_key_from_jwt=lambda _tok: SimpleNamespace(key=pub)
        ),
    )


def _mint_jwt(priv, *, issuer="https://kc.example.com/realms/glassreef", aud="glassreef-web", **extra):
    now = int(time.time())
    claims = {"iss": issuer, "aud": aud, "sub": "user-1", "tenant_id": "t-sec", "iat": now, "exp": now + 300}
    claims.update(extra)
    return jwt.encode(claims, priv, algorithm="RS256")


# --- H1 & M5: Startup secrets blocklist & explicit open-mode opt-in ---


def test_h1_startup_rejects_known_default_secrets(monkeypatch):
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")
    monkeypatch.setenv("GLASSREEF_VAULT_MASTER_KEY", Fernet.generate_key().decode("utf-8"))
    monkeypatch.setenv("WS_TICKET_SECRET", "reef-k8s-ws-secret")
    monkeypatch.delenv("GLASSREEF_ALLOW_DEV_DEFAULTS", raising=False)
    vault._fernet_for_key.cache_clear()
    with pytest.raises(RuntimeError, match="known default"):
        main.validate_startup_secrets()


def test_m5_startup_refuses_silent_open_mode(monkeypatch):
    monkeypatch.delenv("GLASSREEF_OIDC_ISSUER", raising=False)
    monkeypatch.delenv("GLASSREEF_OIDC_FEDERATED_ISSUERS", raising=False)
    monkeypatch.delenv("GLASSREEF_ALLOW_OPEN_MODE", raising=False)
    with pytest.raises(RuntimeError, match="GLASSREEF_ALLOW_OPEN_MODE"):
        main.validate_startup_secrets()

    monkeypatch.setenv("GLASSREEF_ALLOW_OPEN_MODE", "true")
    main.validate_startup_secrets()


# --- H2, H3, M1, M4: Unified RBAC, WS ticket roles, agent role stripping ---


def test_m4_agent_token_strips_all_admin_roles(monkeypatch):
    priv, pub = _make_rsa()
    _enable_oidc(monkeypatch, pub)
    tok = _mint_jwt(
        priv,
        azp="agent-chief-of-staff",
        actor_type="agent",
        roles=["owner", "admin", "reef-admin", "realm-admin", "platform-admin", "member"],
    )
    ctx = auth.verify_oidc_token(tok)
    assert ctx.actor_type == "agent"
    assert not (set(ctx.roles) & auth.ADMIN_ROLES)
    assert "agent" in ctx.roles


def test_h3_and_m1_routes_require_human_admin(monkeypatch):
    priv, pub = _make_rsa()
    _enable_oidc(monkeypatch, pub)
    member_tok = _mint_jwt(priv, sub="member-1", email="m@example.com", roles=["member"])
    agent_tok = _mint_jwt(priv, sub="svc-1", azp="agent-chief-of-staff", actor_type="agent", roles=["reef-admin"])
    client = TestClient(main.app)

    for tok in (member_tok, agent_tok):
        hdrs = {"Authorization": f"Bearer {tok}"}
        assert client.post("/api/factory/qa/verify", json={"command": "id"}, headers=hdrs).status_code == 403
        assert client.post("/api/plugins/kanban/boards", json={"slug": "x"}, headers=hdrs).status_code == 403
        assert client.post("/api/plugins/kanban/dispatch", headers=hdrs).status_code == 403
        assert client.delete("/api/plugins/kanban/tasks/NOPE", headers=hdrs).status_code == 403
        assert client.post("/api/factory/incidents", json={"title": "t", "symptom": "s"}, headers=hdrs).status_code == 403
        assert client.post("/api/audit/export/gcs", headers=hdrs).status_code == 403
        assert client.get("/api/spike/state", headers=hdrs).status_code == 403

    # Blueprint interview rejects agent tokens (M1)
    assert client.post(
        "/api/tenant/blueprint/interview",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": f"Bearer {agent_tok}"},
    ).status_code == 403


@pytest.mark.asyncio
async def test_h2_ws_ticket_preserves_roles_and_blocks_member_slash_commands(monkeypatch):
    priv, pub = _make_rsa()
    _enable_oidc(monkeypatch, pub)
    ticket = main._mint_ws_ticket("t-sec", "m@example.com", roles=("member",), actor_type="human", user_id="m1")
    info = main._verify_ws_ticket_full(ticket)
    assert info is not None
    assert info["roles"] == ("member",)
    assert info["actor_type"] == "human"

    member_ctx = auth.AuthContext(user_id="m1", tenant_id="t-sec", roles=("member",), authenticated=True, actor_type="human")
    for cmd in ("/run-sandbox id", "/approve-skill foo", "/rollback-skill foo", "/mcp-connect x https://x.test", "/refine"):
        out = await main._execute_slash_command(cmd, base_url="https://api.example.com", auth_ctx=member_ctx)
        assert "Permission denied" in out


# --- H4 & L1: Peer webhook quarantine, untrusted tool stripping, and replay protection ---


def test_h4_and_l1_peer_webhook_quarantined_and_replay_rejected(monkeypatch):
    tenant = "t-wh-sec"
    peer_secret = "super-secret-peer-hmac-key-123456"
    monkeypatch.setattr(
        "routers.federation_routes.find_trusted_peer",
        lambda _t, _p, required_scope=None: {"webhook_secret": peer_secret, "peer_name": "PeerX"},
    )
    raw = json.dumps({"title": "Peer task", "body": "Run shell", "auto_dispatch": True, "assignee": "factory-runner"}).encode()
    ts = str(int(time.time()))
    sig = f"sha256={hmac.new(peer_secret.encode(), f'{ts}.'.encode() + raw, hashlib.sha256).hexdigest()}"
    hdrs = {
        "X-Webhook-Peer": "peer-x",
        "X-Webhook-Timestamp": ts,
        "X-Webhook-Signature": sig,
        "X-Webhook-Nonce": "nonce-unique-1",
        "Content-Type": "application/json",
    }
    client = TestClient(main.app)
    r1 = client.post(f"/api/webhooks/{tenant}/dispatch", content=raw, headers=hdrs)
    assert r1.status_code == 202
    data = r1.json()
    assert data["status"] == "triage"
    assert data["quarantined"] is True
    assert data["dispatched"] is False

    # Replay with identical nonce/signature within 300s is rejected (L1)
    r2 = client.post(f"/api/webhooks/{tenant}/dispatch", content=raw, headers=hdrs)
    assert r2.status_code == 401
    assert r2.json()["detail"]["error"] == "replay_detected"

    # Gate blocks leaving triage without human_triaged=True
    gate_res = gates.evaluate_transition(
        {"id": data["created_card_id"], "title": "Peer task", "body": "Run shell", "status": "triage", "source": "peer_webhook", "human_triaged": False},
        "ready",
    )
    assert gate_res.allowed is False

    # Untrusted peer_federation turns strip mutating & memory tools
    orch = {"name": "reef", "allowed_tools": ["*"], "denied_tools": []}
    assert langgraph_engine.is_tool_allowed_for_profile(orch, "move_card", untrusted_source="peer_federation") is False
    assert langgraph_engine.is_tool_allowed_for_profile(orch, "memory_search", untrusted_source="peer_webhook") is False
    assert langgraph_engine.is_tool_allowed_for_profile(orch, "list_cards", untrusted_source="peer_federation") is True


# --- M2 & qa_verdict bug ---


def test_m2_mcp_caller_identity_and_qa_verdict_dict_shape(monkeypatch):
    state = main.store.load()
    board = next(iter(state["boards"].values()))
    task_id = "SEC-QA-1"
    board["tasks"].append(
        {
            "id": task_id,
            "title": "Test card",
            "body": "Acceptance criteria",
            "status": "review",
            "assignee": "factory-runner",
            "comments": [],
        }
    )
    main.store.save(state)

    # Bound MCP builder cannot spoof builder name and cannot self-approve QA
    toks = mcp_servers.set_active_mcp_caller("runner-bot", "factory-runner")
    try:
        ev_res = json.loads(
            mcp_servers.submit_evidence(
                card_id=task_id,
                summary="All tests pass",
                tests_passed=12,
                builder="spoofed-builder",
            )
        )
        assert ev_res["recorded_evidence"]["builder"] == "factory-runner"
        assert ev_res["evidence_uri"] is None  # No fabricated gcs:// URI

        # factory-runner is denied submit_qa_verdict by profile tool policy
        qa_denied = json.loads(
            mcp_servers.submit_qa_verdict(
                card_id=task_id,
                verdict="PASS",
                findings="Self-approved",
                reviewer="factory-qa",
            )
        )
        assert qa_denied["error"] == "tool_policy_denied"
    finally:
        mcp_servers.reset_active_mcp_caller(toks)

    # factory_pipeline writes a structured dict qa_verdict that passes gates.evaluate_transition(..., "done")
    monkeypatch.setattr(
        factory_pipeline,
        "get_sandbox_job_result",
        lambda tenant_id, run_id: {
            "artifact": {
                "exit_code": 0,
                "stdout": "ok",
                "stderr": "",
                "duration_ms": 42,
            }
        },
    )
    monkeypatch.setattr(
        factory_pipeline,
        "validate_sandbox_evidence",
        lambda artifact: {
            "ok": True,
            "digest": "sha256:abcdef1234567890abcdef1234567890",
            "duration_ms": 42,
            "reason": "ok",
        },
    )
    import asyncio

    res = asyncio.run(factory_pipeline.verify_sandbox_run_for_card(tenant_id="reef-default", run_id="run-1", task_id=task_id))
    assert res["ok"] is True
    updated_state = main.store.load()
    updated_task = next(t for t in next(iter(updated_state["boards"].values()))["tasks"] if t["id"] == task_id)
    assert isinstance(updated_task["qa_verdict"], dict)
    assert updated_task["qa_verdict"]["verdict"] == "PASS"
    done_gate = gates.evaluate_transition(updated_task, "done")
    assert done_gate.allowed is True


# --- M3, M6, M7, M8 ---


def test_m3_federated_issuer_requires_tenant_binding(monkeypatch):
    priv, pub = _make_rsa()
    fed_iss = "https://unbound.okta.com/oauth2/default"
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "")
    monkeypatch.setenv(
        "GLASSREEF_OIDC_FEDERATED_ISSUERS",
        json.dumps([{"issuer": fed_iss, "provider_type": "okta", "audience": "glassreef-web"}]),
    )
    monkeypatch.setattr(
        auth,
        "_get_jwks_client",
        lambda _iss, jwks_uri=None: SimpleNamespace(
            get_signing_key_from_jwt=lambda _tok: SimpleNamespace(key=pub)
        ),
    )
    tok = _mint_jwt(priv, issuer=fed_iss, aud="glassreef-web", org_id="any-tenant")
    with pytest.raises(Exception) as exc:
        auth.verify_oidc_token(tok)
    assert getattr(exc.value, "status_code", None) == 403


def test_m6_public_base_ignores_x_forwarded_host_without_trust_proxy(monkeypatch):
    monkeypatch.delenv("GLASSREEF_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("GLASSREEF_TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")
    fake_req = SimpleNamespace(
        headers={"x-forwarded-host": "evil.attacker.test", "x-forwarded-proto": "https", "host": "api.example.com"},
        url=SimpleNamespace(scheme="https"),
    )
    assert deps.resolve_public_base(fake_req) == ""


def test_m7_federation_redeem_blocks_ssrf_private_peer_url():
    client = TestClient(main.app)
    r = client.post(
        "/api/federation/invites/redeem",
        json={
            "invite_token": "reefpeer_fake",
            "peer_tenant_id": "evil",
            "peer_url": "http://169.254.169.254/latest/meta-data/",
        },
    )
    assert r.status_code == 400
    assert "Blocked unsafe peer_url" in r.json()["detail"]


def test_m8_vault_key_rotation_and_versioned_ciphertext(monkeypatch):
    old_key = Fernet.generate_key().decode("utf-8")
    new_key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setenv("GLASSREEF_VAULT_MASTER_KEY", old_key)
    monkeypatch.delenv("GLASSREEF_VAULT_PREVIOUS_KEYS", raising=False)
    vault._fernet_for_key.cache_clear()

    ct_v1 = vault.encrypt_secret("top-secret-token")
    assert ct_v1.startswith("v1:")

    # Rotate to new_key while keeping old_key in GLASSREEF_VAULT_PREVIOUS_KEYS
    monkeypatch.setenv("GLASSREEF_VAULT_MASTER_KEY", new_key)
    monkeypatch.setenv("GLASSREEF_VAULT_PREVIOUS_KEYS", old_key)
    vault._fernet_for_key.cache_clear()

    assert vault.decrypt_secret(ct_v1) == "top-secret-token"
    ct_new = vault.encrypt_secret("rotated-secret")
    assert vault.decrypt_secret(ct_new) == "rotated-secret"


def test_auth_logout_clears_cookie_and_returns_end_session_url(monkeypatch):
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")
    monkeypatch.setenv("GLASSREEF_OIDC_CLIENT_ID", "glassreef-web")
    monkeypatch.setenv("GLASSREEF_WEB_PUBLIC_URL", "https://reef.example.com")
    client = TestClient(main.app)
    r = client.post("/auth/logout", json={})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["logged_out"] is True
    assert data["end_session_url"].startswith("https://kc.example.com/realms/glassreef/protocol/openid-connect/logout?")
    assert "reef_session=" in (r.headers.get("set-cookie") or "")
