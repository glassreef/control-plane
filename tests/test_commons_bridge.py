"""Unit & HTTP tests for Reef Commons (Tier-1 DMZ ActivityPub / GoToSocial) Phase 2 Bridge."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import auth
import commons_bridge
import main
import routers.commons_routes as commons_routes
from state_store import store


@pytest.fixture(autouse=True)
def _isolated_commons_env(monkeypatch, tmp_path):
    for key in (
        "DATABASE_URL",
        "GLASSREEF_OIDC_ISSUER",
        "GLASSREEF_COMMONS_URL",
        "GLASSREEF_COMMONS_TOKEN",
        "GLASSREEF_COMMONS_REPLY_MODE",
        "GLASSREEF_COMMONS_FEDERATION_MODE",
        "GLASSREEF_COMMONS_ALLOWED_DOMAINS",
        "GLASSREEF_COMMONS_BLOCKED_DOMAINS",
        "GLASSREEF_COMMONS_MAX_PER_HOUR",
        "GLASSREEF_COMMONS_MAX_BOT_HOPS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(store, "_local_path", tmp_path / "state.json")
    commons_bridge.reset_commons_guard_state()
    yield
    commons_bridge.reset_commons_guard_state()


def _sample_mention(
    *,
    notif_id: str = "notif-1",
    status_id: str = "st-100",
    acct: str = "alice@partner.social",
    bot: bool = False,
    html_content: str = "<p>@chief_of_staff Can you summarize Q3 roadmap &amp; risks?</p>",
    in_reply_to_id: str | None = None,
) -> dict:
    return {
        "id": notif_id,
        "type": "mention",
        "account": {"acct": acct, "username": acct.split("@")[0], "bot": bot},
        "status": {
            "id": status_id,
            "content": html_content,
            "visibility": "public",
            "in_reply_to_id": in_reply_to_id,
        },
    }


def test_strip_html_and_quarantine_envelope():
    plain = commons_bridge.strip_status_html(
        '<p>Hello <a class="u-url mention">@<span>chief_of_staff</span></a> &amp; <b>team</b>!</p>'
    )
    assert plain == "Hello @chief_of_staff & team!"

    env = commons_bridge.wrap_external_commons_input(
        sender_acct="alice@example.org",
        status_id="st-1",
        visibility="public",
        plain_text=plain,
        sender_is_bot=True,
    )
    assert env["source"] == "external_commons"
    assert env["trust_tier"] == "untrusted_dmz"
    assert env["sender_is_bot"] is True
    assert "UNTRUSTED EXTERNAL COMMONS INPUT" in env["policy_notice"]


def test_domain_allowlist_and_blocklist(monkeypatch):
    # Default blocklist mode allows unlisted domains, blocks listed ones
    monkeypatch.setenv("GLASSREEF_COMMONS_BLOCKED_DOMAINS", "spam.example, evil.net")
    assert commons_bridge.is_remote_domain_allowed("alice@good.org")[0] is True
    assert commons_bridge.is_remote_domain_allowed("bot@evil.net")[0] is False
    # Local handles always allowed
    assert commons_bridge.is_remote_domain_allowed("local_user")[0] is True

    # Allowlist mode denies anything outside allowlist
    monkeypatch.setenv("GLASSREEF_COMMONS_FEDERATION_MODE", "allowlist")
    monkeypatch.setenv("GLASSREEF_COMMONS_ALLOWED_DOMAINS", "partner.social")
    assert commons_bridge.is_remote_domain_allowed("alice@partner.social")[0] is True
    assert commons_bridge.is_remote_domain_allowed("bob@other.social")[0] is False


def test_ingest_creates_quarantined_triage_card_and_pending_draft():
    res = commons_bridge.ingest_commons_notification(
        "tenant-a", _sample_mention(), target_profile="chief_of_staff"
    )
    assert res["ok"] is True
    assert res["action"] == "queued_for_approval"
    assert res["card_id"].startswith("CMN-")
    assert res["draft"]["status"] == "pending_approval"
    assert res["draft"]["envelope"]["source"] == "external_commons"

    state = store.load(tenant_id="tenant-a")
    tasks = state["boards"]["glassreef"]["tasks"]
    card = next(t for t in tasks if t["id"] == res["card_id"])
    assert card["status"] == "triage"
    assert card["source"] == "external_commons"
    assert "Q3 roadmap & risks?" in card["body"]

    # Re-ingesting the same status_id deduplicates cleanly
    dup = commons_bridge.ingest_commons_notification("tenant-a", _sample_mention())
    assert dup["ok"] is True
    assert dup["action"] == "duplicate"


def test_bot_loop_guard_caps_at_max_hops(monkeypatch):
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_BOT_HOPS", "2")
    r1 = commons_bridge.ingest_commons_notification(
        "tenant-a",
        _sample_mention(status_id="st-b1", acct="bot@other.reef", bot=True, in_reply_to_id="thread-1"),
    )
    r2 = commons_bridge.ingest_commons_notification(
        "tenant-a",
        _sample_mention(status_id="st-b2", acct="bot@other.reef", bot=True, in_reply_to_id="thread-1"),
    )
    r3 = commons_bridge.ingest_commons_notification(
        "tenant-a",
        _sample_mention(status_id="st-b3", acct="bot@other.reef", bot=True, in_reply_to_id="thread-1"),
    )
    assert r1["ok"] is True
    assert r2["ok"] is True
    assert r3["ok"] is False
    assert r3["action"] == "bot_loop_stopped"
    assert r3["hops"] == 3


def test_per_sender_rate_limit(monkeypatch):
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_PER_HOUR", "2")
    for idx in range(2):
        ok_res = commons_bridge.ingest_commons_notification(
            "tenant-a", _sample_mention(status_id=f"st-r{idx}", acct="noisy@partner.social")
        )
        assert ok_res["ok"] is True
    denied = commons_bridge.ingest_commons_notification(
        "tenant-a", _sample_mention(status_id="st-r2", acct="noisy@partner.social")
    )
    assert denied["ok"] is False
    assert denied["action"] == "rate_limited"
    assert denied["retry_after"] >= 1


def test_http_sync_approve_reject_and_rbac(monkeypatch):
    monkeypatch.setenv("GLASSREEF_COMMONS_URL", "https://commons.test.local")
    monkeypatch.setenv("GLASSREEF_COMMONS_TOKEN", "gts-test-token")

    monkeypatch.setattr(
        commons_routes,
        "poll_commons_mentions",
        AsyncMock(return_value=[_sample_mention(status_id="st-http-1")]),
    )
    post_mock = AsyncMock(return_value={"id": "st-posted-99", "url": "https://commons.test.local/statuses/99"})
    monkeypatch.setattr(commons_routes, "post_commons_status", post_mock)

    client = TestClient(main.app)

    # 1. Status endpoint works and reports configured=True
    r_status = client.get("/api/commons/status", headers={"X-GlassReef-Tenant-Id": "tenant-http"})
    assert r_status.status_code == 200
    assert r_status.json()["configured"] is True
    assert r_status.json()["reply_mode"] == "draft_for_approval"

    # 2. Sync fetches mention and queues a draft for approval
    r_sync = client.post("/api/commons/sync", json={}, headers={"X-GlassReef-Tenant-Id": "tenant-http"})
    assert r_sync.status_code == 200
    body = r_sync.json()
    assert body["fetched"] == 1
    draft_id = body["results"][0]["draft"]["id"]

    # 3. Approve draft publishes reply to GoToSocial
    r_approve = client.post(
        f"/api/commons/drafts/{draft_id}/approve",
        json={"text": "@alice@partner.social Approved summary reply!"},
        headers={"X-GlassReef-Tenant-Id": "tenant-http"},
    )
    assert r_approve.status_code == 200
    assert r_approve.json()["draft"]["status"] == "posted"
    assert r_approve.json()["posted"]["id"] == "st-posted-99"
    post_mock.assert_awaited_once()

    # Approving again returns 409
    r_dup = client.post(
        f"/api/commons/drafts/{draft_id}/approve",
        json={},
        headers={"X-GlassReef-Tenant-Id": "tenant-http"},
    )
    assert r_dup.status_code == 409

    # 4. Reject a second draft
    second = commons_bridge.ingest_commons_notification(
        "tenant-http", _sample_mention(status_id="st-http-2")
    )
    draft2_id = second["draft"]["id"]
    r_reject = client.post(
        f"/api/commons/drafts/{draft2_id}/reject",
        headers={"X-GlassReef-Tenant-Id": "tenant-http"},
    )
    assert r_reject.status_code == 200
    assert r_reject.json()["draft"]["status"] == "rejected"

    # 5. Non-admin member gets 403 on mutating /api/commons/sync when OIDC is enabled
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.test.local/realms/glassreef")
    monkeypatch.setattr(
        main,
        "resolve_request_auth",
        lambda req: auth.AuthContext(
            user_id="member-1",
            tenant_id="tenant-http",
            roles=("member",),
            authenticated=True,
            email="member@test.local",
            issuer="https://auth.test.local/realms/glassreef",
        ),
    )
    r_denied = client.post(
        "/api/commons/sync",
        json={},
        headers={"X-GlassReef-Tenant-Id": "tenant-http", "Authorization": "Bearer fake-token"},
    )
    assert r_denied.status_code == 403


def test_rate_limit_and_bot_hops_persist_across_worker_restart(monkeypatch):
    """Ensure rate-limit and bot-loop counters live in persisted tenant_state, not just RAM."""
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_PER_HOUR", "2")
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_BOT_HOPS", "1")

    # 1. Hit rate limit=2, simulate worker restart by clearing RAM dicts, verify 3rd is still denied
    assert commons_bridge.ingest_commons_notification(
        "tenant-persist", _sample_mention(status_id="p-1", acct="persistent@partner.social")
    )["ok"] is True
    assert commons_bridge.ingest_commons_notification(
        "tenant-persist", _sample_mention(status_id="p-2", acct="persistent@partner.social")
    )["ok"] is True

    commons_bridge.reset_commons_guard_state()

    third = commons_bridge.ingest_commons_notification(
        "tenant-persist", _sample_mention(status_id="p-3", acct="persistent@partner.social")
    )
    assert third["ok"] is False
    assert third["action"] == "rate_limited"

    # 2. Bot hop=1 allowed, simulate worker restart, 2nd bot hop on same thread still stopped
    assert commons_bridge.ingest_commons_notification(
        "tenant-persist",
        _sample_mention(status_id="b-1", acct="bot@other.reef", bot=True, in_reply_to_id="t-persist"),
    )["ok"] is True

    commons_bridge.reset_commons_guard_state()

    hop2 = commons_bridge.ingest_commons_notification(
        "tenant-persist",
        _sample_mention(status_id="b-2", acct="bot@other.reef", bot=True, in_reply_to_id="t-persist"),
    )
    assert hop2["ok"] is False
    assert hop2["action"] == "bot_loop_stopped"
    assert hop2["hops"] == 2


def test_auto_public_readonly_fails_closed_to_draft_for_approval(monkeypatch, caplog):
    monkeypatch.setenv("GLASSREEF_COMMONS_REPLY_MODE", "auto_public_readonly")
    mode = commons_bridge.get_commons_reply_mode()
    assert mode == "draft_for_approval"
    assert any("failing closed to draft_for_approval" in rec.message for rec in caplog.records)

    res = commons_bridge.ingest_commons_notification("tenant-fc", _sample_mention(status_id="st-fc"))
    assert res["ok"] is True
    assert res["draft"]["status"] == "pending_approval"
    assert res["draft"]["reply_mode"] == "draft_for_approval"


def test_seed_commons_agents_script_requires_explicit_secret_and_no_silent_true():
    import pathlib
    import subprocess

    script = pathlib.Path(__file__).resolve().parents[1] / "deploy" / "compose" / "seed-commons-agents.sh"
    text = script.read_text(encoding="utf-8")
    assert "ReefBot-Local" not in text
    assert "|| true" not in text

    # Running without GLASSREEF_COMMONS_BOT_PASSWORD must fail loudly with non-zero exit
    proc = subprocess.run(
        ["bash", str(script)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "GLASSREEF_COMMONS_BOT_PASSWORD is required" in proc.stderr


def test_deterministic_inert_flag_and_distribution_transition_invariants():
    import time

    # 1. Attaching an internal flag succeeds ONLY as inert metadata (no distribution changes)
    flag = commons_bridge.attach_internal_flag(
        "tenant-inv",
        target_id="st-900",
        reason="needs human review for tone",
        actor_id="chief_of_staff",
        actor_type="agent",
    )
    assert flag["inert_metadata"] is True
    assert flag["affects_distribution"] is False

    # 2. Attempting to smuggle a visibility/ranking/status mutation via attach_internal_flag raises deterministically
    with pytest.raises(commons_bridge.CommonsFlagInvariantError):
        commons_bridge.attach_internal_flag(
            "tenant-inv",
            target_id="st-900",
            reason="shadow demote",
            actor_id="chief_of_staff",
            mutated_distribution_fields={"visibility": "private", "ranking": -10},
        )

    # 3. Attempting a distribution transition driven by internal_flag is deterministically denied
    with pytest.raises(commons_bridge.CommonsFlagInvariantError):
        commons_bridge.assert_distribution_transition_authorized(
            "tenant-inv",
            target_id="st-900",
            requested_field="visibility",
            transition_type="internal_flag",
            actor_type="agent",
            actor_id="chief_of_staff",
        )

    # 4. Agent cannot forge human_moderation_decision
    with pytest.raises(commons_bridge.CommonsFlagInvariantError):
        commons_bridge.assert_distribution_transition_authorized(
            "tenant-inv",
            target_id="st-900",
            requested_field="status",
            transition_type="human_moderation_decision",
            actor_type="agent",
            actor_id="chief_of_staff",
            human_approval_id="fake-1",
        )

    # 5. authorized_safety_pause without a future hard expiry is denied; with policy + future expiry is allowed
    with pytest.raises(commons_bridge.CommonsFlagInvariantError):
        commons_bridge.assert_distribution_transition_authorized(
            "tenant-inv",
            target_id="st-900",
            requested_field="delivery",
            transition_type="authorized_safety_pause",
            actor_type="agent",
            actor_id="chief_of_staff",
            owner_policy_id="pol-safety-1",
            pause_expires_at=time.time() - 10,
        )

    ok_pause = commons_bridge.assert_distribution_transition_authorized(
        "tenant-inv",
        target_id="st-900",
        requested_field="delivery",
        transition_type="authorized_safety_pause",
        actor_type="agent",
        actor_id="chief_of_staff",
        owner_policy_id="pol-safety-1",
        pause_expires_at=time.time() + 1800,
    )
    assert ok_pause["authorized"] is True
    assert ok_pause["auto_resume_on_expiry"] is True

    # 6. Signed human moderation decision is allowed
    ok_human = commons_bridge.assert_distribution_transition_authorized(
        "tenant-inv",
        target_id="st-900",
        requested_field="visibility",
        transition_type="human_moderation_decision",
        actor_type="human",
        actor_id="owner-mark",
        human_approval_id="appr-42",
    )
    assert ok_human["authorized"] is True


def test_external_commons_triage_exit_blocked_without_human_triage():
    import gates

    card = {
        "id": "CMN-AABB11",
        "title": "[Commons] @alice@partner.social: hello",
        "body": "Untrusted inbound mention",
        "status": "triage",
        "source": "external_commons",
    }
    blocked = gates.evaluate_transition(card, "in_progress")
    assert blocked.allowed is False
    assert any("human_triaged=true" in v for v in blocked.violations)

    # Once a human admin sets human_triaged=True, moving out of triage to in_progress is allowed
    card["human_triaged"] = True
    allowed = gates.evaluate_transition(card, "in_progress")
    assert allowed.allowed is True


def test_untrusted_external_commons_strips_memory_and_mutating_tools():
    import langgraph_engine

    orchestrator = {"name": "reef", "is_orchestrator": True, "allowed_tools": ["*"], "denied_tools": []}
    # Normally orchestrator has access to everything
    assert langgraph_engine.is_tool_allowed_for_profile(orchestrator, "memory_search") is True
    assert langgraph_engine.is_tool_allowed_for_profile(orchestrator, "move_card") is True
    assert langgraph_engine.is_tool_allowed_for_profile(orchestrator, "mcp__github__create_issue") is True

    # Under untrusted_source="external_commons", private memory, mutating tools, and remote MCP are deterministically blocked
    assert langgraph_engine.is_tool_allowed_for_profile(
        orchestrator, "memory_search", untrusted_source="external_commons"
    ) is False
    assert langgraph_engine.is_tool_allowed_for_profile(
        orchestrator, "memory_save", untrusted_source="external_commons"
    ) is False
    assert langgraph_engine.is_tool_allowed_for_profile(
        orchestrator, "move_card", untrusted_source="external_commons"
    ) is False
    assert langgraph_engine.is_tool_allowed_for_profile(
        orchestrator, "mcp__github__create_issue", untrusted_source="external_commons"
    ) is False
    # Safe public/approval tools remain allowed
    assert langgraph_engine.is_tool_allowed_for_profile(
        orchestrator, "load_skill", untrusted_source="external_commons"
    ) is True
    assert langgraph_engine.is_tool_allowed_for_profile(
        orchestrator, "request_human_approval", untrusted_source="external_commons"
    ) is True


def test_generate_commons_agent_draft_zero_tool_and_rbac(monkeypatch):
    ingested = commons_bridge.ingest_commons_notification(
        "tenant-gen", _sample_mention(status_id="st-gen-1", acct="alice@mastodon.social")
    )
    draft_id = ingested["draft"]["id"]

    llm_mock = AsyncMock(return_value="Hey! Yes, GlassReef Commons federation is live and human-governed.")
    monkeypatch.setattr(commons_bridge, "_call_zero_tool_draft_llm", llm_mock)

    client = TestClient(main.app)
    resp = client.post(
        f"/api/commons/drafts/{draft_id}/generate",
        headers={"X-GlassReef-Tenant-Id": "tenant-gen"},
    )
    assert resp.status_code == 200
    draft = resp.json()["draft"]
    assert draft["status"] == "pending_approval"
    assert draft["drafted_by_agent"] is True
    assert draft["draft_text"].startswith("@alice@mastodon.social ")
    assert "GlassReef Commons federation is live" in draft["draft_text"]
    assert len(draft["draft_text"]) <= 450
    llm_mock.assert_awaited_once()

    # Non-admin member cannot trigger LLM draft spend when OIDC is enabled
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.test.local/realms/glassreef")
    monkeypatch.setattr(
        main,
        "resolve_request_auth",
        lambda req: auth.AuthContext(
            user_id="member-1",
            tenant_id="tenant-gen",
            roles=("member",),
            authenticated=True,
            email="member@test.local",
            issuer="https://auth.test.local/realms/glassreef",
        ),
    )
    r_denied = client.post(
        f"/api/commons/drafts/{draft_id}/generate",
        headers={"X-GlassReef-Tenant-Id": "tenant-gen", "Authorization": "Bearer fake-token"},
    )
    assert r_denied.status_code == 403


def test_aegispub_dashboard_propagates_w3c_traceparent(monkeypatch):
    import httpx as _httpx

    monkeypatch.setenv("GLASSREEF_AEGISPUB_URL", "http://aegispub.local:8080")
    monkeypatch.setenv("GLASSREEF_AEGISPUB_ADMIN_KEY", "aegis-test-admin-key")
    monkeypatch.setenv("GLASSREEF_AEGISPUB_SPONSOR_ID", "sponsor-test")

    captured_headers: dict[str, str] = {}

    class _FakeResp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"sponsor": {"id": "sponsor-test"}, "agents": []}

    async def _fake_get(self, url: str, **kwargs):
        captured_headers.update(kwargs.get("headers") or {})
        return _FakeResp()

    monkeypatch.setattr(_httpx.AsyncClient, "get", _fake_get)

    upstream_tid = "4bf92f3577b34da6a3ce929d0e0e4736"
    upstream_sid = "00f067aa0ba902b7"
    client = TestClient(main.app)
    resp = client.get(
        "/api/commons/aegispub/dashboard",
        headers={
            "X-GlassReef-Tenant-Id": "tenant-trace",
            "traceparent": f"00-{upstream_tid}-{upstream_sid}-01",
        },
    )
    assert resp.status_code == 200
    tp = captured_headers.get("traceparent", "")
    assert tp.startswith(f"00-{upstream_tid}-")
    parts = tp.split("-")
    assert len(parts) == 4
    assert len(parts[2]) == 16


def test_aegispub_push_webhook_verifies_hmac_and_ingests_mention(monkeypatch):
    import hashlib
    import hmac
    import json
    import time

    secret = "test-aegis-webhook-secret"
    monkeypatch.setenv("GLASSREEF_AEGISPUB_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("GLASSREEF_DEFAULT_TENANT_ID", "tenant-wh")

    payload = {
        "event_id": "evt_wh_1",
        "event_type": "note.received",
        "recipient_handle": "@chief_of_staff@commons.glassreef.net",
        "note_id": "https://mastodon.social/users/alice/statuses/999",
        "sender_handle": "@alice@mastodon.social",
        "sender_name": "Alice",
        "sender_is_bot": False,
        "visibility": "direct",
        "content_text": "@chief_of_staff hello via instant webhook!",
    }
    raw = json.dumps(payload).encode("utf-8")
    ts = str(int(time.time()))
    sig = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()

    client = TestClient(main.app)

    # Bad signature must be rejected with 401
    bad = client.post(
        "/api/webhooks/aegispub",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Aegis-Event": "note.received",
            "X-Aegis-Timestamp": ts,
            "X-Aegis-Signature-256": "sha256=0000",
        },
    )
    assert bad.status_code == 401

    # Valid signature ingests into quarantined triage & pending draft
    ok = client.post(
        "/api/webhooks/aegispub",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Aegis-Event": "note.received",
            "X-Aegis-Delivery-Id": "deliv-1",
            "X-Aegis-Timestamp": ts,
            "X-Aegis-Signature-256": sig,
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["ok"] is True
    assert body["result"]["action"] == "queued_for_approval"
    assert body["result"]["draft"]["target_profile"] == "chief_of_staff"
    assert body["result"]["draft"]["sender_acct"] == "alice@mastodon.social"

    # Re-delivering the same note_id deduplicates cleanly
    dup = client.post(
        "/api/webhooks/aegispub",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Aegis-Event": "note.received",
            "X-Aegis-Delivery-Id": "deliv-2",
            "X-Aegis-Timestamp": ts,
            "X-Aegis-Signature-256": sig,
        },
    )
    assert dup.status_code == 200
    assert dup.json()["result"]["action"] == "duplicate"


