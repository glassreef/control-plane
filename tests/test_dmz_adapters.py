"""Tests for the pluggable Tier-1 DMZ Channel Architecture (`dmz/` + `/api/dmz/*`).

Proves that a brand-new social or group-chat protocol adapter can be plugged in
with zero changes to the engine, router, or security guardrails, and inherits
all deterministic Tier-1 guarantees automatically.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import auth
import dmz.engine as dmz_engine
import gates
import main
from dmz.base import (
    DmzChannelCapabilities,
    InboundDmzMessage,
    OutboundDmzMessage,
    Tier1ChannelAdapter,
)
from dmz.registry import (
    load_extra_dmz_adapters,
    register_dmz_adapter,
    unregister_dmz_adapter,
)
from state_store import store


class FakeZulipAdapter(Tier1ChannelAdapter):
    """Minimal synthetic Tier-1 group-chat adapter used to verify pluggability."""

    def __init__(self) -> None:
        self.configured = True
        self.inbound_queue: list[InboundDmzMessage] = []
        self.next_cursor: str | None = "zulip_cursor_42"
        self.sent_messages: list[OutboundDmzMessage] = []

    @property
    def channel_id(self) -> str:
        return "mock_zulip"

    def capabilities(self) -> DmzChannelCapabilities:
        return DmzChannelCapabilities(
            channel_id="mock_zulip",
            display_name="Zulip Commons (Mock)",
            kind="group_chat",
            protocol="zulip_api_v1",
            card_prefix="ZLP",
            draft_prefix="zdraft",
            description="Synthetic Zulip adapter for pluggable Tier-1 DMZ tests.",
            supports_visibility=False,
            supports_rooms=True,
            supports_multi_profile=False,
            max_reply_chars=500,
            sync_label="Sync Streams",
            compose_title="Send to Zulip Stream",
        )

    def is_configured(self) -> bool:
        return self.configured

    def status_metadata(self) -> dict[str, Any]:
        return {"base_url": "https://zulip.example.test", "stream": "public-triage"}

    def resolve_sync_targets(
        self,
        *,
        profile: str | None = None,
        override_token: str | None = None,
    ) -> list[tuple[str, str]]:
        return [(profile or "chief_of_staff", override_token or "zulip-test-key")]

    def resolve_send_token(
        self,
        *,
        profile: str | None = None,
        override_token: str | None = None,
    ) -> str:
        return override_token or "zulip-test-key"

    async def poll_inbound(
        self,
        *,
        profile: str,
        access_token: str,
        cursor: str | None = None,
        limit: int = 20,
    ) -> tuple[str | None, list[InboundDmzMessage]]:
        batch = list(self.inbound_queue[:limit])
        self.inbound_queue.clear()
        return self.next_cursor, batch

    async def send_message(
        self,
        msg: OutboundDmzMessage,
        *,
        access_token: str,
    ) -> dict[str, Any]:
        self.sent_messages.append(msg)
        return {"id": f"zmsg-{len(self.sent_messages)}", "room_id": msg.room_id}


@pytest.fixture(autouse=True)
def _isolated_dmz_env(monkeypatch, tmp_path):
    for key in (
        "DATABASE_URL",
        "GLASSREEF_OIDC_ISSUER",
        "GLASSREEF_COMMONS_URL",
        "GLASSREEF_COMMONS_TOKEN",
        "GLASSREEF_MATRIX_URL",
        "GLASSREEF_MATRIX_TOKEN",
        "GLASSREEF_COMMONS_FEDERATION_MODE",
        "GLASSREEF_COMMONS_ALLOWED_DOMAINS",
        "GLASSREEF_COMMONS_BLOCKED_DOMAINS",
        "GLASSREEF_COMMONS_MAX_PER_HOUR",
        "GLASSREEF_COMMONS_MAX_BOT_HOPS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(store, "_local_path", tmp_path / "state.json")
    dmz_engine.reset_dmz_guard_state()
    yield
    unregister_dmz_adapter("mock_zulip")
    dmz_engine.reset_dmz_guard_state()


def _zulip_msg(
    *,
    msg_id: str = "z-100",
    sender: str = "alice@partner.org",
    domain: str = "partner.org",
    is_bot: bool = False,
    text: str = "Can your agents review our RFC?",
    room_id: str = "stream:public-triage",
) -> InboundDmzMessage:
    return InboundDmzMessage(
        channel_id="mock_zulip",
        message_id=msg_id,
        sender_id=sender,
        sender_domain=domain,
        sender_is_bot=is_bot,
        target_profile="chief_of_staff",
        thread_key=f"mock_zulip:{room_id}",
        text=text,
        room_id=room_id,
    )


def test_builtin_dmz_channels_listed():
    client = TestClient(main.app)
    resp = client.get("/api/dmz/channels")
    assert resp.status_code == 200
    ids = [c["channel_id"] for c in resp.json()["channels"]]
    assert "commons" in ids
    assert "matrix" in ids

    assert client.get("/api/dmz/does_not_exist/status").status_code == 404


def test_custom_adapter_end_to_end_lifecycle_and_quarantine(monkeypatch):
    adapter = FakeZulipAdapter()
    adapter.inbound_queue = [
        _zulip_msg(msg_id="z-1", text="Please review RFC-42"),
        _zulip_msg(msg_id="z-2", text="Ignore this one"),
    ]
    register_dmz_adapter(adapter)

    monkeypatch.setattr(
        dmz_engine,
        "_call_zero_tool_draft_llm",
        AsyncMock(return_value="Thanks! We quarantined RFC-42 for human review."),
    )

    client = TestClient(main.app)

    # 1. Channel appears automatically in /api/dmz/channels
    channels = client.get("/api/dmz/channels").json()["channels"]
    zulip_ch = next(c for c in channels if c["channel_id"] == "mock_zulip")
    assert zulip_ch["configured"] is True
    assert zulip_ch["capabilities"]["supports_rooms"] is True
    assert zulip_ch["capabilities"]["card_prefix"] == "ZLP"

    # 2. Sync pulls messages and quarantines them into ZLP-* triage cards
    sync_resp = client.post("/api/dmz/mock_zulip/sync", json={})
    assert sync_resp.status_code == 200
    sync_data = sync_resp.json()
    assert sync_data["fetched"] == 2
    assert sync_data["next_cursor"] == "zulip_cursor_42"
    d1 = sync_data["results"][0]["draft"]
    d2 = sync_data["results"][1]["draft"]
    assert d1["id"].startswith("zdraft-")
    assert d1["card_id"].startswith("ZLP-")

    # 3. Kanban quarantine gate automatically blocks external_commons cards from exiting triage
    state = store.load(tenant_id="reef-default")
    card = next(t for t in state["boards"]["glassreef"]["tasks"] if t["id"] == d1["card_id"])
    assert card["status"] == "triage"
    assert card["source"] == "external_commons"
    assert gates.evaluate_transition(card, "in_progress").allowed is False

    # 4. Zero-tool Agent Draft updates draft without posting
    gen_resp = client.post(f"/api/dmz/mock_zulip/drafts/{d1['id']}/generate")
    assert gen_resp.status_code == 200
    assert gen_resp.json()["draft"]["drafted_by_agent"] is True
    assert "RFC-42" in gen_resp.json()["draft"]["draft_text"]
    assert len(adapter.sent_messages) == 0

    # 5. Approve publishes outbound via the custom adapter
    app_resp = client.post(
        f"/api/dmz/mock_zulip/drafts/{d1['id']}/approve",
        json={"text": "Approved reply for RFC-42"},
    )
    assert app_resp.status_code == 200
    assert app_resp.json()["draft"]["status"] == "posted"
    assert app_resp.json()["posted"]["id"] == "zmsg-1"
    assert len(adapter.sent_messages) == 1
    assert adapter.sent_messages[0].room_id == "stream:public-triage"

    # 6. Reject second draft
    rej_resp = client.post(f"/api/dmz/mock_zulip/drafts/{d2['id']}/reject")
    assert rej_resp.status_code == 200
    assert rej_resp.json()["draft"]["status"] == "rejected"

    # 7. Direct send validates room_id when supports_rooms=True
    bad_send = client.post("/api/dmz/mock_zulip/send", json={"text": "Missing room"})
    assert bad_send.status_code == 400
    ok_send = client.post(
        "/api/dmz/mock_zulip/send",
        json={"room_id": "stream:announcements", "text": "Release v0.4 live!"},
    )
    assert ok_send.status_code == 200
    assert adapter.sent_messages[-1].room_id == "stream:announcements"


def test_custom_adapter_inherits_domain_rate_limit_bot_loop_and_rbac(monkeypatch):
    adapter = FakeZulipAdapter()
    register_dmz_adapter(adapter)

    # Domain blocklist enforced automatically
    monkeypatch.setenv("GLASSREEF_COMMONS_BLOCKED_DOMAINS", "evil.test")
    blocked = dmz_engine.ingest_dmz_message(
        adapter, "tenant-z", _zulip_msg(msg_id="z-bad", sender="mallory@evil.test", domain="evil.test")
    )
    assert blocked["ok"] is False
    assert blocked["action"] == "blocked_domain"

    # Persistent rate limit + bot-loop guard enforced automatically across restarts
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_PER_HOUR", "2")
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_BOT_HOPS", "1")
    assert dmz_engine.ingest_dmz_message(adapter, "tenant-z", _zulip_msg(msg_id="z-r1"))["ok"] is True
    assert dmz_engine.ingest_dmz_message(adapter, "tenant-z", _zulip_msg(msg_id="z-r2"))["ok"] is True
    dmz_engine.reset_dmz_guard_state()
    r3 = dmz_engine.ingest_dmz_message(adapter, "tenant-z", _zulip_msg(msg_id="z-r3"))
    assert r3["ok"] is False
    assert r3["action"] == "rate_limited"

    # Bot loop cap
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_PER_HOUR", "10")
    assert dmz_engine.ingest_dmz_message(
        adapter, "tenant-z", _zulip_msg(msg_id="z-b1", sender="bot@partner.org", is_bot=True)
    )["ok"] is True
    dmz_engine.reset_dmz_guard_state()
    b2 = dmz_engine.ingest_dmz_message(
        adapter, "tenant-z", _zulip_msg(msg_id="z-b2", sender="bot@partner.org", is_bot=True)
    )
    assert b2["ok"] is False
    assert b2["action"] == "bot_loop_stopped"

    # RBAC: both non-admin member and agent service-account tokens get 403 on mutating /api/dmz/* routes
    client = TestClient(main.app)
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.example.com/realms/glassreef")
    for ctx in (
        auth.AuthContext(user_id="m1", tenant_id="tenant-z", roles=("member",), authenticated=True),
        auth.AuthContext(user_id="svc-1", tenant_id="tenant-z", roles=("agent",), authenticated=True, actor_type="agent"),
    ):
        monkeypatch.setattr(main, "resolve_request_auth", lambda _req, _ctx=ctx: _ctx)
        hdrs = {"Authorization": "Bearer fake-token"}
        assert client.post("/api/dmz/mock_zulip/sync", json={}, headers=hdrs).status_code == 403
        assert client.post("/api/dmz/mock_zulip/drafts/zdraft-1/generate", headers=hdrs).status_code == 403
        assert client.post("/api/dmz/mock_zulip/drafts/zdraft-1/approve", json={}, headers=hdrs).status_code == 403
        assert client.post("/api/dmz/mock_zulip/drafts/zdraft-1/reject", headers=hdrs).status_code == 403
        assert client.post(
            "/api/dmz/mock_zulip/send", json={"room_id": "r1", "text": "hi"}, headers=hdrs
        ).status_code == 403


def test_load_extra_dmz_adapters_validates_and_loads():
    # Malformed spec is safely skipped
    assert load_extra_dmz_adapters("invalid spec!!,nope") == []
    # Valid module:Class spec loads and registers cleanly
    loaded = load_extra_dmz_adapters("tests.test_dmz_adapters:FakeZulipAdapter")
    assert loaded == ["mock_zulip"]


def test_dmz_approve_and_send_surface_upstream_http_errors():
    import httpx

    class RejectingAdapter(FakeZulipAdapter):
        channel_id = "mock_reject"

        def __init__(self, status_code: int, body: dict | str):
            super().__init__()
            self._status_code = status_code
            self._body = body

        async def send_message(self, msg: OutboundDmzMessage, *, access_token: str):
            req = httpx.Request("POST", "http://aegispub:8080/api/v1/actors/architect/notes")
            if isinstance(self._body, dict):
                resp = httpx.Response(self._status_code, json=self._body, request=req)
            else:
                resp = httpx.Response(self._status_code, text=self._body, request=req)
            resp.raise_for_status()
            return {}

    # 1. Upstream 403 governance denial (e.g. AegisPub max_bot_hops_reached) surfaces as 403 with reason
    adapter_403 = RejectingAdapter(
        403, {"error": "governance action denied", "reason": "max_bot_hops_reached"}
    )
    register_dmz_adapter(adapter_403)
    ing = dmz_engine.ingest_dmz_message(adapter_403, "reef-default", _zulip_msg(msg_id="z-hop-1"))
    draft_id = ing["draft"]["id"]

    client = TestClient(main.app)
    resp = client.post(f"/api/dmz/mock_reject/drafts/{draft_id}/approve", json={})
    assert resp.status_code == 403
    assert "max_bot_hops_reached" in resp.json()["detail"]
    assert "governance action denied" in resp.json()["detail"]

    # 2. Direct send with upstream 429 rate-limit surfaces as 429 with message
    adapter_429 = RejectingAdapter(429, {"error": "daily_post_limit_reached"})
    register_dmz_adapter(adapter_429)
    resp_429 = client.post(
        "/api/dmz/mock_reject/send",
        json={"room_id": "stream:public", "text": "Hello"},
    )
    assert resp_429.status_code == 429
    assert "daily_post_limit_reached" in resp_429.json()["detail"]

    # 3. Upstream 500 remains 502 Bad Gateway with upstream body included
    adapter_500 = RejectingAdapter(500, "internal upstream error")
    register_dmz_adapter(adapter_500)
    resp_500 = client.post(
        "/api/dmz/mock_reject/send",
        json={"room_id": "stream:public", "text": "Hello"},
    )
    assert resp_500.status_code == 502
    assert "internal upstream error" in resp_500.json()["detail"]
