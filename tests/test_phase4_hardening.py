"""Phase 4 hardening tests: M2 deterministic tool approval/card resume, M8 federation/webhooks, M10 CORS, M11 Compose/Helm."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi.testclient import TestClient

import federation
import langgraph_engine
import main
from routers import federation_routes
from state_store import store


# ---------------------------------------------------------------------------
# M2: Deterministic Tool Approval Policy & Headless Kanban Card Resume
# ---------------------------------------------------------------------------


def test_m2_approval_required_tools_policy_and_api(monkeypatch):
    monkeypatch.delenv("GLASSREEF_OIDC_ISSUER", raising=False)
    prof = {"name": "factory-runner", "is_orchestrator": False}
    assert langgraph_engine.resolve_profile_approval_tools(prof) == ["create_cron_job", "create_profile"]
    assert langgraph_engine.is_tool_approval_required(prof, "create_cron_job") is True
    assert langgraph_engine.is_tool_approval_required(prof, "list_cards") is False

    custom = {"name": "factory-runner", "approval_required_tools": ["mcp_*", "move_card"]}
    assert langgraph_engine.is_tool_approval_required(custom, "mcp_github_merge_pr") is True
    assert langgraph_engine.is_tool_approval_required(custom, "move_card") is True
    assert langgraph_engine.is_tool_approval_required(custom, "list_cards") is False

    # Explicit empty list disables extra tool prompts
    empty = {"name": "factory-runner", "approval_required_tools": []}
    assert langgraph_engine.resolve_profile_approval_tools(empty) == []

    client = TestClient(main.app)
    get_r = client.get("/api/profiles/factory-runner/policy")
    assert get_r.status_code == 200
    assert "approval_required_tools" in get_r.json()

    put_r = client.put(
        "/api/profiles/factory-runner/policy",
        json={"approval_required_tools": ["mcp_*", "dispatch_card"]},
    )
    assert put_r.status_code == 200
    assert put_r.json()["approval_required_tools"] == ["mcp_*", "dispatch_card"]


def test_m2_decide_approval_resumes_and_redispatches_linked_card(monkeypatch):
    monkeypatch.delenv("GLASSREEF_OIDC_ISSUER", raising=False)
    st = store.load()
    board = next(iter(st["boards"].values()))
    board_slug = board["slug"]
    card_id = "TEST-M2-1"
    board["tasks"] = [t for t in board.get("tasks", []) if t.get("id") != card_id]
    board["tasks"].append(
        {
            "id": card_id,
            "title": "Needs approval before deploy",
            "body": "Waiting on human approval",
            "status": "blocked",
            "assignee": "factory-runner",
            "priority": "high",
            "comments": [],
            "created_at": 1,
            "updated_at": 1,
        }
    )
    store.save(st)

    monkeypatch.setattr(
        main,
        "resume_durable_approval_graph",
        AsyncMock(
            return_value={
                "ok": True,
                "approval_id": "APR-M2-1",
                "thread_id": "reef-default:hitl-APR-M2-1",
                "status": "approved",
                "decision": "allow_once",
                "profile": "factory-runner",
                "card_id": card_id,
                "board_slug": board_slug,
                "execution_result": {"approved": True},
            }
        ),
    )
    enqueue_mock = AsyncMock(return_value=({"job_id": "job-m2-1"}, True))
    monkeypatch.setattr(main, "enqueue_and_trigger_dispatch", enqueue_mock)

    client = TestClient(main.app)
    resp = client.post("/api/approvals/APR-M2-1/decide", json={"decision": "allow_once"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["resumed_card_id"] == card_id
    assert data["redispatched"] is True
    assert data["dispatch_job_id"] == "job-m2-1"
    enqueue_mock.assert_awaited_once()

    updated_board = store.load()["boards"][board_slug]
    updated_task = next(t for t in updated_board["tasks"] if t["id"] == card_id)
    assert updated_task["status"] == "ready"
    assert any("APR-M2-1" in c.get("body", "") for c in updated_task["comments"])


# ---------------------------------------------------------------------------
# M8: Federation Trust, Atomic Invites, Encrypted Secrets & Webhook Dispatch
# ---------------------------------------------------------------------------


def test_m8_no_prefix_trust_shortcut(monkeypatch):
    monkeypatch.setattr(federation, "is_postgres_enabled", lambda: False)
    federation._MEM_PEERS.clear()

    # Tenants sharing a ':' prefix must NOT be auto-trusted
    assert federation.find_trusted_peer("acme:sales", "acme:engineering", "a2a:intake") is None
    assert federation.find_trusted_peer("acme:sales", "acme", "a2a:intake") is None
    assert federation.find_trusted_peer("acme", "acme:sub", "webhook:inbound") is None

    # Exact self match allowed for non-webhook scopes only
    assert federation.find_trusted_peer("acme", "acme", "a2a:intake") is not None
    assert federation.find_trusted_peer("acme", "acme", "webhook:inbound") is None


def test_m8_invite_atomic_single_redeem_and_encrypted_webhook_secret(monkeypatch):
    monkeypatch.setattr(federation, "is_postgres_enabled", lambda: False)
    federation._MEM_INVITES.clear()
    federation._MEM_PEERS.clear()

    # Empty token rejected
    with pytest.raises(ValueError):
        federation.accept_peering_invite(accepter_tenant_id="tenant-b", accepter_name="B", invite_token="   ")

    inv = federation.create_peering_invite(inviter_tenant_id="tenant-a", inviter_name="A")
    tok = inv["invite_token"]

    # Self-peering rejected
    with pytest.raises(ValueError, match="itself"):
        federation.accept_peering_invite(accepter_tenant_id="tenant-a", accepter_name="A", invite_token=tok)

    # First redemption succeeds
    res = federation.accept_peering_invite(accepter_tenant_id="tenant-b", accepter_name="B", invite_token=tok)
    assert res["ok"] is True
    raw_secret = res["webhook_secret"]
    assert raw_secret.startswith("whsec_")

    # Second redemption MUST fail
    with pytest.raises(ValueError, match="already been redeemed"):
        federation.accept_peering_invite(accepter_tenant_id="tenant-c", accepter_name="C", invite_token=tok)

    # Expired invite MUST fail
    exp_inv = federation.create_peering_invite(inviter_tenant_id="tenant-a", inviter_name="A")
    exp_hash = federation._sha256_hex(exp_inv["invite_token"])
    federation._MEM_INVITES[exp_hash]["expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with pytest.raises(ValueError, match="expired"):
        federation.accept_peering_invite(accepter_tenant_id="tenant-d", accepter_name="D", invite_token=exp_inv["invite_token"])

    # Stored secret MUST be Fernet-encrypted with `enc:` prefix
    stored_b = federation._MEM_PEERS["tenant-b"][0]["webhook_secret"]
    assert stored_b.startswith("enc:")
    assert raw_secret not in stored_b

    # Public list hides secret; include_secret=True decrypts it
    public_peers = federation.list_federation_peers("tenant-b", include_secret=False)
    assert "webhook_secret" not in public_peers[0]
    priv_peers = federation.list_federation_peers("tenant-b", include_secret=True)
    assert priv_peers[0]["webhook_secret"] == raw_secret


def test_m8_pg_invite_redeem_uses_atomic_update(monkeypatch):
    executed: list[str] = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=()):
            executed.append(" ".join(sql.split()))

        def fetchone(self):
            return {
                "invite_id": "inv_1",
                "inviter_tenant_id": "tenant-a",
                "inviter_name": "A",
                "scopes": ["a2a:intake"],
                "agent_card_url": "",
                "peer_id": "peer_1",
            }

    class FakeConn:
        def cursor(self):
            return FakeCursor()

    @contextlib.contextmanager
    def fake_raw_conn():
        yield FakeConn()

    @contextlib.contextmanager
    def fake_tenant_conn(_tid):
        yield FakeConn()

    monkeypatch.setattr(federation, "is_postgres_enabled", lambda: True)
    monkeypatch.setattr(federation, "raw_pg_conn", fake_raw_conn)
    monkeypatch.setattr(federation, "tenant_conn", fake_tenant_conn)

    res = federation.accept_peering_invite(accepter_tenant_id="tenant-b", accepter_name="B", invite_token="reefpeer_test")
    assert res["ok"] is True
    assert any(
        "UPDATE peering_invites SET accepted_at = now() WHERE token_hash = %s AND accepted_at IS NULL AND expires_at > now() AND inviter_tenant_id <> %s RETURNING *"
        in q
        for q in executed
    )


def test_m8_verified_webhook_creates_kanban_card_and_dispatches(monkeypatch):
    secret = "whsec_unit_test_1234"
    monkeypatch.setattr(
        federation_routes,
        "find_trusted_peer",
        lambda target, caller, required_scope="a2a:intake": {
            "peer_id": "peer-test",
            "peer_tenant_id": caller,
            "scopes": ["webhook:inbound"],
            "webhook_secret": secret,
        },
    )
    recorded = []
    monkeypatch.setattr(
        federation_routes,
        "record_audit_event",
        lambda **kw: recorded.append(kw) or {"trace_id": "trace-wh-1"},
    )
    dispatch_mock = AsyncMock(return_value={"dispatched": True, "dispatch_job_id": "job-wh-1"})
    monkeypatch.setattr(federation_routes, "_webhook_dispatch_callback", dispatch_mock)

    def _sign(raw: bytes, ts: str) -> str:
        mac = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
        return f"sha256={mac}"

    client = TestClient(main.app)
    ts = str(int(time.time()))

    # 1. Default route creates `todo` card without dispatching
    body1 = json.dumps({"title": "CI alert from peer", "body": "Build #42 failed"}).encode("utf-8")
    r1 = client.post(
        "/api/webhooks/reef-default/ci-alert",
        headers={
            "X-Webhook-Peer": "partner-co",
            "X-Webhook-Timestamp": ts,
            "X-Webhook-Signature": _sign(body1, ts),
            "Content-Type": "application/json",
        },
        content=body1,
    )
    assert r1.status_code == 202
    d1 = r1.json()
    assert d1["created_card_id"].startswith("WH-")
    assert d1["dispatched"] is False
    dispatch_mock.assert_not_awaited()

    # 2. Even with auto_dispatch=True on /dispatch route, peer webhooks are quarantined in `triage` and NEVER auto-dispatched (H4)
    body2 = json.dumps({"title": "Urgent triage", "body": "Please investigate", "auto_dispatch": True}).encode("utf-8")
    r2 = client.post(
        "/api/webhooks/reef-default/dispatch",
        headers={
            "X-Webhook-Peer": "partner-co",
            "X-Webhook-Timestamp": ts,
            "X-Webhook-Signature": _sign(body2, ts),
            "Content-Type": "application/json",
        },
        content=body2,
    )
    assert r2.status_code == 202
    d2 = r2.json()
    assert d2["created_card_id"].startswith("WH-")
    assert d2["status"] == "triage"
    assert d2["quarantined"] is True
    assert d2["dispatched"] is False
    assert d2["dispatch_job_id"] is None
    dispatch_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# M10: Dynamic CORS Allowlist
# ---------------------------------------------------------------------------


def test_m10_dynamic_cors_allowlist(monkeypatch):
    monkeypatch.setenv("GLASSREEF_WEB_PUBLIC_URL", "https://reef.example.com")
    monkeypatch.setenv("GLASSREEF_ALLOWED_ORIGINS", "https://partner.example.org")
    monkeypatch.setenv("GLASSREEF_ALLOW_LOOPBACK_CORS", "true")

    client = TestClient(main.app)

    evil = client.options(
        "/api/health",
        headers={"Origin": "https://evil.example.com", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in evil.headers

    web = client.get("/api/health", headers={"Origin": "https://reef.example.com"})
    assert web.headers.get("access-control-allow-origin") == "https://reef.example.com"

    extra = client.get("/api/health", headers={"Origin": "https://partner.example.org"})
    assert extra.headers.get("access-control-allow-origin") == "https://partner.example.org"

    local = client.get("/api/health", headers={"Origin": "http://localhost:4173"})
    assert local.headers.get("access-control-allow-origin") == "http://localhost:4173"

    monkeypatch.setenv("GLASSREEF_ALLOW_LOOPBACK_CORS", "false")
    blocked_local = client.get("/api/health", headers={"Origin": "http://localhost:4173"})
    assert "access-control-allow-origin" not in blocked_local.headers


# ---------------------------------------------------------------------------
# M11: Compose Loopback Port Binding & Pinned RustFS Digest
# ---------------------------------------------------------------------------


def test_m11_compose_and_helm_pin_images_and_bind_loopback():
    root = Path(__file__).resolve().parent.parent
    compose = yaml.safe_load((root / "deploy" / "compose" / "docker-compose.yml").read_text(encoding="utf-8"))
    for svc_name, svc in compose.get("services", {}).items():
        img = str(svc.get("image") or "")
        assert ":latest" not in img, f"Compose service {svc_name} must not use :latest ({img})"
        for port in svc.get("ports") or []:
            assert str(port).startswith("${GLASSREEF_BIND_ADDR:-127.0.0.1}:"), (
                f"Compose service {svc_name} port {port!r} must bind to ${{GLASSREEF_BIND_ADDR:-127.0.0.1}}:"
            )

    helm_vals = yaml.safe_load((root / "deploy" / "helm" / "glassreef-stack" / "values.yaml").read_text(encoding="utf-8"))
    rustfs_img = str(helm_vals["rustfs"]["image"])
    assert ":latest" not in rustfs_img
    assert "@sha256:" in rustfs_img
