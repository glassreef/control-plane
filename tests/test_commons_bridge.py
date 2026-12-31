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
        "GLASSREEF_AEGISPUB_URL",
        "GLASSREEF_AEGISPUB_ADMIN_KEY",
        "GLASSREEF_AEGISPUB_WEBHOOK_SECRET",
        "GLASSREEF_AEGISPUB_SPONSOR_ID",
        "AEGIS_WEBHOOK_SECRET",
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


def test_activitypub_adapter_configured_for_aegispub_only_and_native_poll_post_health(monkeypatch):
    import httpx as _httpx
    from dmz.adapters.activitypub import ActivityPubAdapter, observe_commons_instance_health
    from dmz.base import OutboundDmzMessage

    monkeypatch.setenv("GLASSREEF_AEGISPUB_URL", "http://aegispub.local:8080")
    monkeypatch.setenv("GLASSREEF_AEGISPUB_ADMIN_KEY", "aegis-admin-secret")

    adapter = ActivityPubAdapter()
    assert adapter.is_configured() is True
    meta = adapter.status_metadata()
    assert meta["base_url"] == "http://aegispub.local:8080"
    assert "chief_of_staff" in meta["configured_profiles"]

    captured: list[tuple[str, str, dict]] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self._payload = payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise _httpx.HTTPStatusError("err", request=_httpx.Request("GET", "http://aegispub.local"), response=self)

        def json(self) -> dict:
            return self._payload

    async def _fake_get(self, url: str, **kwargs):
        captured.append(("GET", url, kwargs))
        if url.endswith("/api/v1/instance"):
            return _FakeResp(404, {"error": "not found"})
        if url.endswith("/nodeinfo/2.0"):
            return _FakeResp(
                200,
                {
                    "software": {"name": "aegispub", "version": "0.1.2"},
                    "openRegistrations": False,
                    "usage": {"users": {"total": 3}, "localPosts": 42},
                    "metadata": {"nodeName": "GlassReef Commons"},
                },
            )
        if "/api/v1/actors/chief_of_staff/inbox" in url:
            return _FakeResp(
                200,
                {
                    "items": [
                        {
                            "uri": "https://remote.example/notes/1",
                            "actor_uri": "https://remote.example/users/alice",
                            "actor_handle": "@alice@remote.example",
                            "content_text": "@chief_of_staff@commons.local check this diagram",
                            "visibility": "public",
                            "created_at": "2026-12-29T12:00:00Z",
                            "attachments": [
                                {"url": "https://remote.example/media/1.png", "media_type": "image/png", "alt_text": "Arch diagram"}
                            ],
                        }
                    ]
                },
            )
        return _FakeResp(404, {})

    async def _fake_post(self, url: str, **kwargs):
        captured.append(("POST", url, kwargs))
        return _FakeResp(201, {"status": "published", "note": {"uri": "https://commons.local/statuses/n1"}})

    monkeypatch.setattr(_httpx.AsyncClient, "get", _fake_get)
    monkeypatch.setattr(_httpx.AsyncClient, "post", _fake_post)

    import asyncio

    # 1. Health observation falls back to /nodeinfo/2.0 when /api/v1/instance returns 404
    health = asyncio.run(observe_commons_instance_health(base_url="http://aegispub.local:8080"))
    assert health["ok"] is True
    assert health["version"] == "aegispub 0.1.2"
    assert health["stats"]["user_count"] == 3
    assert health["stats"]["status_count"] == 42

    # 2. Native poll_inbound ignores legacy ULID cursor, preserves RFC3339 cursor and attachments
    cursor, msgs = asyncio.run(
        adapter.poll_inbound(profile="chief_of_staff", access_token="", cursor="01JLEGACYULID", limit=10)
    )
    assert cursor == "2026-12-29T12:00:00Z"
    assert len(msgs) == 1
    assert msgs[0].sender_id == "alice@remote.example"
    assert msgs[0].raw_metadata["attachments"][0]["alt_text"] == "Arch diagram"
    inbox_call = next(c for c in captured if "/inbox" in c[1])
    assert "since" not in (inbox_call[2].get("params") or {})

    # 3. Native send_message maps private -> followers and extracts @user@host mentions
    posted = asyncio.run(
        adapter.send_message(
            OutboundDmzMessage(
                text="@alice@remote.example Thanks for the diagram!",
                target_profile="chief_of_staff",
                in_reply_to_id="https://remote.example/notes/1",
                visibility="private",
            ),
            access_token="",
        )
    )
    assert posted["id"] == "https://commons.local/statuses/n1"
    post_call = next(c for c in captured if c[0] == "POST")
    assert post_call[2]["json"]["visibility"] == "followers"
    assert post_call[2]["json"]["in_reply_to"] == "https://remote.example/notes/1"
    assert post_call[2]["json"]["mentions"] == ["@alice@remote.example"]


def test_aegispub_proxy_pause_resume_flag_resolve_theme_and_rbac(monkeypatch):
    import httpx as _httpx

    monkeypatch.setenv("GLASSREEF_AEGISPUB_URL", "http://aegispub.local:8080")
    monkeypatch.setenv("GLASSREEF_AEGISPUB_ADMIN_KEY", "aegis-admin-secret")

    calls: list[tuple[str, str, dict | None]] = []

    class _FakeResp:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"status": "ok", "preset": "forest", "mode": "dark"}

    async def _fake_post(self, url: str, **kwargs):
        calls.append(("POST", url, kwargs.get("json")))
        return _FakeResp()

    async def _fake_patch(self, url: str, **kwargs):
        calls.append(("PATCH", url, kwargs.get("json")))
        return _FakeResp()

    monkeypatch.setattr(_httpx.AsyncClient, "post", _fake_post)
    monkeypatch.setattr(_httpx.AsyncClient, "patch", _fake_patch)

    client = TestClient(main.app)

    r_pause = client.post("/api/commons/aegispub/actors/chief_of_staff/pause")
    assert r_pause.status_code == 200
    assert calls[-1][1].endswith("/api/v1/actors/chief_of_staff/pause")

    r_resume = client.post("/api/commons/aegispub/actors/chief_of_staff/resume")
    assert r_resume.status_code == 200
    assert calls[-1][1].endswith("/api/v1/actors/chief_of_staff/resume")

    r_bad_flag = client.post("/api/commons/aegispub/flags/flag-1/resolve", json={"status": "bogus"})
    assert r_bad_flag.status_code == 400

    r_flag = client.post("/api/commons/aegispub/flags/flag-1/resolve", json={"status": "resolved"})
    assert r_flag.status_code == 200
    assert calls[-1] == ("POST", "http://aegispub.local:8080/api/v1/flags/flag-1/resolve", {"status": "resolved"})

    r_bad_theme = client.patch("/api/commons/aegispub/theme", json={"theme": "neon", "mode": "dark"})
    assert r_bad_theme.status_code == 400

    r_theme = client.patch("/api/commons/aegispub/theme", json={"theme": "forest", "mode": "dark"})
    assert r_theme.status_code == 200
    assert calls[-1] == ("PATCH", "http://aegispub.local:8080/api/v1/admin/theme", {"preset": "forest", "mode": "dark"})

    # Non-admin gets 403 when OIDC is active
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.test.local/realms/glassreef")
    monkeypatch.setattr(
        main,
        "resolve_request_auth",
        lambda _req: auth.AuthContext(user_id="m1", tenant_id="reef-default", roles=("member",), authenticated=True),
    )
    hdrs = {"Authorization": "Bearer fake"}
    assert client.post("/api/commons/aegispub/actors/chief_of_staff/pause", headers=hdrs).status_code == 403
    assert client.post("/api/commons/aegispub/flags/flag-1/resolve", json={"status": "resolved"}, headers=hdrs).status_code == 403
    assert client.patch("/api/commons/aegispub/theme", json={"theme": "slate", "mode": "auto"}, headers=hdrs).status_code == 403


def test_aegispub_webhook_attachments_replay_and_governance_events(monkeypatch):
    import hashlib
    import hmac
    import json
    import time

    client = TestClient(main.app)

    # 1. Missing webhook secret fails closed with 503
    assert client.post("/api/webhooks/aegispub", content=b"{}").status_code == 503

    secret = "wh-secret-edge"
    monkeypatch.setenv("GLASSREEF_AEGISPUB_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("GLASSREEF_DEFAULT_TENANT_ID", "tenant-wh-edge")

    def _sign(body: bytes, ts_val: int) -> dict[str, str]:
        sig = "sha256=" + hmac.new(secret.encode(), f"{ts_val}.".encode() + body, hashlib.sha256).hexdigest()
        return {
            "Content-Type": "application/json",
            "X-Aegis-Timestamp": str(ts_val),
            "X-Aegis-Signature-256": sig,
        }

    # 2. Expired timestamp (>300s old) is rejected with 401
    old_body = json.dumps({"event_type": "note.received"}).encode()
    r_old = client.post(
        "/api/webhooks/aegispub",
        content=old_body,
        headers={**_sign(old_body, int(time.time()) - 600), "X-Aegis-Event": "note.received"},
    )
    assert r_old.status_code == 401

    # 3. Inbound image attachments are preserved on both draft and quarantined triage card
    att_payload = {
        "event_id": "evt_att_1",
        "event_type": "note.received",
        "recipient_handle": "@chief_of_staff@commons.glassreef.net",
        "note_id": "https://mastodon.social/users/alice/statuses/1001",
        "sender_handle": "@alice@mastodon.social",
        "content_text": "@chief_of_staff see attached screenshot",
        "attachments": [
            {"url": "https://mastodon.social/media/snap.png", "media_type": "image/png", "alt_text": "Error trace"}
        ],
    }
    raw_att = json.dumps(att_payload).encode()
    r_att = client.post(
        "/api/webhooks/aegispub",
        content=raw_att,
        headers={**_sign(raw_att, int(time.time())), "X-Aegis-Event": "note.received", "X-Aegis-Delivery-Id": "d-att"},
    )
    assert r_att.status_code == 200
    res = r_att.json()["result"]
    assert res["draft"]["attachments"][0]["alt_text"] == "Error trace"
    state = store.load(tenant_id="tenant-wh-edge")
    card = next(t for t in state["boards"]["glassreef"]["tasks"] if t["id"] == res["card_id"])
    assert "**Attachments:**" in card["body"]
    assert "https://mastodon.social/media/snap.png" in card["body"]

    # 4. Non-note.received governance event (flag.created) triggers dmz.updated WS broadcast
    ws_events: list[tuple[str, str, dict]] = []

    async def _fake_ws(tenant_id: str, event_name: str, data: dict):
        ws_events.append((tenant_id, event_name, data))

    import routers.deps as deps

    monkeypatch.setattr(deps, "broadcast_tenant_ws_event", _fake_ws)
    flag_raw = json.dumps({"event_id": "evt_flag_1", "event_type": "flag.created", "flag_id": "flg-9"}).encode()
    r_flag = client.post(
        "/api/webhooks/aegispub",
        content=flag_raw,
        headers={**_sign(flag_raw, int(time.time())), "X-Aegis-Event": "flag.created", "X-Aegis-Delivery-Id": "d-flg"},
    )
    assert r_flag.status_code == 200
    assert ws_events == [("tenant-wh-edge", "dmz.updated", {"channel": "commons", "event": "flag.created", "delivery_id": "d-flg"})]

    # 5. Unaddressed followed-timeline note.received (directly_addressed=False) is ignored without queuing a card
    tasks_before = len(store.load(tenant_id="tenant-wh-edge")["boards"]["glassreef"]["tasks"])
    timeline_payload = {
        "event_id": "evt_tl_1",
        "event_type": "note.received",
        "recipient_handle": "@chief_of_staff@commons.glassreef.net",
        "note_id": "https://mastodon.social/users/alice/statuses/1002",
        "sender_handle": "@alice@mastodon.social",
        "directly_addressed": False,
        "content_text": "Just sharing a general update to my followers",
    }
    raw_tl = json.dumps(timeline_payload).encode()
    r_tl = client.post(
        "/api/webhooks/aegispub",
        content=raw_tl,
        headers={**_sign(raw_tl, int(time.time())), "X-Aegis-Event": "note.received", "X-Aegis-Delivery-Id": "d-tl"},
    )
    assert r_tl.status_code == 200
    assert r_tl.json()["result"] == {
        "action": "ignored_unaddressed_timeline_post",
        "directly_addressed": False,
    }
    assert len(store.load(tenant_id="tenant-wh-edge")["boards"]["glassreef"]["tasks"]) == tasks_before


def test_aegispub_governance_limits_closed_flags_and_follow_routes(monkeypatch):
    import httpx as _httpx

    monkeypatch.delenv("GLASSREEF_OIDC_ISSUER", raising=False)
    monkeypatch.setenv("GLASSREEF_AEGISPUB_URL", "http://aegispub.local:8080")
    monkeypatch.setenv("GLASSREEF_AEGISPUB_ADMIN_KEY", "aegis-secret")
    monkeypatch.setenv("GLASSREEF_AEGISPUB_SPONSOR_ID", "sponsor-test")

    calls: list[tuple[str, str, dict | None]] = []

    class _Resp:
        def __init__(self, body: dict):
            self.status_code = 200
            self._body = body

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    async def _fake_get(self, url: str, **kwargs):
        calls.append(("GET", url, None))
        if url.endswith("/dashboard"):
            return _Resp({
                "sponsor": {"id": "sponsor-test", "display_name": "Mark"},
                "agents": [],
                "open_flags": [],
                "closed_flags": [{"id": "flag-closed-1", "status": "resolved", "content": "Spam"}],
            })
        if url.endswith("/following"):
            return _Resp({"following": [{"handle": "alice@mastodon.social", "state": "accepted"}]})
        return _Resp({})

    async def _fake_patch(self, url: str, **kwargs):
        calls.append(("PATCH", url, kwargs.get("json")))
        return _Resp({"autonomy_mode": "bounded_autonomous", "daily_post_limit": 25, "allow_cold_dms": False})

    async def _fake_post(self, url: str, **kwargs):
        calls.append(("POST", url, kwargs.get("json")))
        return _Resp({"state": "pending"})

    async def _fake_request(self, method: str, url: str, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        return _Resp({"status": "unfollowed"})

    monkeypatch.setattr(_httpx.AsyncClient, "get", _fake_get)
    monkeypatch.setattr(_httpx.AsyncClient, "patch", _fake_patch)
    monkeypatch.setattr(_httpx.AsyncClient, "post", _fake_post)
    monkeypatch.setattr(_httpx.AsyncClient, "request", _fake_request)

    client = TestClient(main.app)

    # Dashboard surfaces closed_flags
    dash = client.get("/api/commons/aegispub/dashboard")
    assert dash.status_code == 200
    assert dash.json()["closed_flags"] == [{"id": "flag-closed-1", "status": "resolved", "content": "Spam"}]

    # Governance validation
    assert client.patch("/api/commons/aegispub/actors/chief_of_staff/governance", json={}).status_code == 400
    assert client.patch(
        "/api/commons/aegispub/actors/chief_of_staff/governance",
        json={"autonomy_mode": "invalid"},
    ).status_code == 400
    assert client.patch(
        "/api/commons/aegispub/actors/chief_of_staff/governance",
        json={"daily_post_limit": 999},
    ).status_code == 400

    # Governance valid update
    r_gov = client.patch(
        "/api/commons/aegispub/actors/chief_of_staff/governance",
        json={"autonomy_mode": "bounded_autonomous", "daily_post_limit": 25, "allow_cold_dms": False},
    )
    assert r_gov.status_code == 200
    assert calls[-1] == (
        "PATCH",
        "http://aegispub.local:8080/api/v1/actors/chief_of_staff/governance",
        {"autonomy_mode": "bounded_autonomous", "daily_post_limit": 25, "allow_cold_dms": False},
    )

    # Following list, follow, and unfollow
    r_list = client.get("/api/commons/aegispub/actors/chief_of_staff/following")
    assert r_list.status_code == 200
    assert r_list.json()["following"][0]["handle"] == "alice@mastodon.social"

    assert client.post(
        "/api/commons/aegispub/actors/chief_of_staff/follow",
        json={"target_handle": "@bad:matrix.org"},
    ).status_code == 400

    r_follow = client.post(
        "/api/commons/aegispub/actors/chief_of_staff/follow",
        json={"target_handle": "@Alice@Mastodon.Social"},
    )
    assert r_follow.status_code == 200
    assert calls[-1] == (
        "POST",
        "http://aegispub.local:8080/api/v1/actors/chief_of_staff/follow",
        {"target_handle": "alice@mastodon.social"},
    )

    r_unfollow = client.delete(
        "/api/commons/aegispub/actors/chief_of_staff/follow?target_handle=@alice@mastodon.social",
    )
    assert r_unfollow.status_code == 200
    assert calls[-1] == (
        "DELETE",
        "http://aegispub.local:8080/api/v1/actors/chief_of_staff/follow",
        {"target_handle": "alice@mastodon.social"},
    )


@pytest.mark.asyncio
async def test_aegispub_poll_inbound_sorts_oldest_first_and_advances_cursor(monkeypatch):
    from dmz.adapters import activitypub as ap

    monkeypatch.setenv("GLASSREEF_AEGISPUB_URL", "http://aegispub.local:8080")
    monkeypatch.setenv("GLASSREEF_AEGISPUB_ADMIN_KEY", "aegis-secret")

    async def _fake_poll(**_kwargs):
        # Simulate AegisPub DESC response when `since` is omitted
        return [
            {
                "uri": "https://example.org/notes/2",
                "actor_handle": "bob@example.org",
                "content_text": "Second message",
                "created_at": "2026-12-30T12:05:00Z",
                "visibility": "unlisted",
            },
            {
                "uri": "https://example.org/notes/1",
                "actor_handle": "alice@example.org",
                "content_text": "First message",
                "created_at": "2026-12-30T12:00:00Z",
                "visibility": "unlisted",
            },
        ]

    monkeypatch.setattr(ap, "poll_aegispub_inbox", _fake_poll)
    adapter = ap.ActivityPubAdapter()
    cursor, messages = await adapter.poll_inbound(profile="chief_of_staff", access_token="aegis-secret")
    assert cursor == "2026-12-30T12:05:00Z"
    assert [m.message_id for m in messages] == [
        "https://example.org/notes/1",
        "https://example.org/notes/2",
    ]



