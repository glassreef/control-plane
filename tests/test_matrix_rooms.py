"""Tests for Matrix multi-profile group rooms, Go E2EE sidecar client, participation gate, and invites."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import dmz.adapters.matrix as matrix_adapter
import dmz.adapters.matrix_e2ee as matrix_e2ee
import dmz.engine as dmz_engine
import main as cp_main
from state_store import store


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch, tmp_path):
    orig_state = store.load(tenant_id="reef-default")
    monkeypatch.setenv("GLASSREEF_MATRIX_URL", "https://matrix.glassreef.net")
    monkeypatch.delenv("GLASSREEF_MATRIX_E2EE_URL", raising=False)
    monkeypatch.delenv("GLASSREEF_MATRIX_E2EE_SECRET", raising=False)
    monkeypatch.delenv("GLASSREEF_MATRIX_E2EE_ENABLED", raising=False)
    monkeypatch.delenv("GLASSREEF_MATRIX_TOKENS_JSON", raising=False)
    monkeypatch.delenv("GLASSREEF_MATRIX_USER_IDS_JSON", raising=False)
    monkeypatch.delenv("GLASSREEF_MATRIX_GROUP_REPLY_POLICY", raising=False)
    monkeypatch.delenv("GLASSREEF_MATRIX_DAILY_ROOM_GATE_QUOTA", raising=False)
    monkeypatch.delenv("GLASSREEF_MATRIX_ROOM_MAX_BOT_HOPS", raising=False)
    store.save(
        {"boards": {"glassreef": {"slug": "glassreef", "name": "GlassReef", "tasks": []}}},
        tenant_id="reef-default",
    )
    dmz_engine.reset_dmz_guard_state()
    yield
    store.save(orig_state, tenant_id="reef-default")
    dmz_engine.reset_dmz_guard_state()


def _room_msg(
    *,
    event_id: str,
    room_id: str = "!ops:matrix.glassreef.net",
    sender: str = "@alice:matrix.org",
    body: str = "Hello team",
    member_count: int | None = 4,
    room_name: str | None = "Joint Ops",
    sender_is_bot: bool = False,
    target_profile: str = "chief_of_staff",
    bot_user_id: str | None = None,
) -> dmz_engine.InboundDmzMessage:
    ev: dict[str, Any] = {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "content": {
            "msgtype": "m.text",
            "body": body,
            **({"org.glassreef.bot": True} if sender_is_bot else {}),
        },
        "_room_member_count": member_count,
        "_room_name": room_name,
    }
    return matrix_adapter.MatrixAdapter().event_to_message(
        room_id,
        ev,
        target_profile=target_profile,
        bot_user_id=bot_user_id,
    )


def test_fail_closed_group_room_detection():
    assert matrix_adapter.is_matrix_group_room(None) is True
    assert matrix_adapter.is_matrix_group_room(0) is True
    assert matrix_adapter.is_matrix_group_room(3) is True
    assert matrix_adapter.is_matrix_group_room(2) is False
    assert matrix_adapter.is_matrix_group_room(1) is False


@pytest.mark.asyncio
async def test_go_sidecar_sync_send_and_join(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MATRIX_E2EE_URL", "http://matrix-e2ee:8092")
    monkeypatch.setenv("GLASSREEF_MATRIX_E2EE_SECRET", "sidecar-secret-123")
    monkeypatch.setenv("GLASSREEF_MATRIX_BOT_USER_ID", "@chief_of_staff:matrix.glassreef.net")

    status = matrix_e2ee.get_matrix_e2ee_status()
    assert status["e2ee_enabled"] is True
    assert status["e2ee_backend"] == "go_sidecar"
    assert status["sidecar_configured"] is True

    captured: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        captured.append((request.url.path, body, dict(request.headers)))
        if request.url.path == "/internal/sync":
            return httpx.Response(
                200,
                json={
                    "next_batch": "s_sidecar_2",
                    "events": [
                        {
                            "event_id": "$enc_ev_1",
                            "room_id": "!secret:matrix.glassreef.net",
                            "sender": "@alice:matrix.org",
                            "sender_name": "alice",
                            "body": "@chief_of_staff please review",
                            "origin_server_ts": 1700000000000,
                            "room_member_count": 4,
                            "room_name": "Secret Ops",
                            "is_direct_mention": True,
                            "was_encrypted": True,
                        }
                    ],
                    "invites": [
                        {
                            "room_id": "!invited:matrix.org",
                            "inviter": "@bob:matrix.org",
                            "room_name": "Partner Room",
                            "is_encrypted": True,
                        }
                    ],
                },
            )
        if request.url.path == "/internal/send":
            return httpx.Response(
                200,
                json={"event_id": "$sent_enc_1", "room_id": body["room_id"], "encrypted": True},
            )
        if request.url.path == "/internal/join":
            return httpx.Response(
                200,
                json={
                    "room_id": "!invited:matrix.org",
                    "room_name": "Partner Room",
                    "room_member_count": 3,
                    "encrypted": True,
                    "events": [
                        {
                            "event_id": "$bf1",
                            "room_id": "!invited:matrix.org",
                            "sender": "@bob:matrix.org",
                            "body": "Welcome!",
                            "room_member_count": 3,
                            "room_name": "Partner Room",
                            "was_encrypted": True,
                        }
                    ],
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        matrix_e2ee.httpx,
        "AsyncClient",
        lambda *a, **kw: orig_client(*a, transport=transport, **kw),
    )

    next_batch, events, invites = await matrix_e2ee.sync_matrix_rooms_e2ee_with_invites(
        base_url="https://matrix.glassreef.net",
        access_token="tok_1",
        since="s_sidecar_1",
    )
    assert next_batch == "s_sidecar_2"
    assert len(events) == 1
    assert events[0][1]["content"]["org.glassreef.e2ee"] is True
    assert events[0][1]["_room_member_count"] == 4
    assert len(invites) == 1
    assert invites[0]["room_id"] == "!invited:matrix.org"
    assert captured[0][2]["x-matrix-e2ee-secret"] == "sidecar-secret-123"
    assert captured[0][1]["auto_join_invites"] is False

    sent = await matrix_e2ee.send_matrix_room_message_e2ee(
        base_url="https://matrix.glassreef.net",
        access_token="tok_1",
        room_id="!secret:matrix.glassreef.net",
        body_text="Approved reply",
        in_reply_to_event_id="$enc_ev_1",
    )
    assert sent["event_id"] == "$sent_enc_1"
    assert sent["encrypted"] is True
    assert captured[1][1]["extra_content"] == {"org.glassreef.bot": True}

    joined = await matrix_e2ee.join_matrix_room(
        base_url="https://matrix.glassreef.net",
        access_token="tok_1",
        room_id_or_alias="!invited:matrix.org",
    )
    assert joined["room_id"] == "!invited:matrix.org"
    assert joined["encrypted"] is True
    assert len(joined["backfill_events"]) == 1


@pytest.mark.asyncio
async def test_multi_profile_mention_routing_and_gate_quota(monkeypatch):
    monkeypatch.setenv(
        "GLASSREEF_MATRIX_TOKENS_JSON",
        json.dumps({"chief_of_staff": "tok_cos", "research": "tok_res"}),
    )
    monkeypatch.setenv(
        "GLASSREEF_MATRIX_USER_IDS_JSON",
        json.dumps(
            {
                "chief_of_staff": "@chief_of_staff:matrix.glassreef.net",
                "research": "@research:matrix.glassreef.net",
            }
        ),
    )
    monkeypatch.setenv("GLASSREEF_MATRIX_DAILY_ROOM_GATE_QUOTA", "1")

    adapter = matrix_adapter.MatrixAdapter()
    assert adapter.capabilities().supports_multi_profile is True

    async def fake_poll(*, profile: str, access_token: str, cursor: str | None = None, limit: int = 20):
        # Message 1 mentions @research explicitly; Message 2 is unmentioned
        m1 = _room_msg(
            event_id="$m_mention",
            body="@research can you look up this CVE?",
            target_profile=profile,
            bot_user_id=matrix_adapter.get_matrix_profile_user_id(profile),
        )
        m2 = _room_msg(
            event_id="$m_open",
            body="Anyone free to review the roadmap?",
            target_profile=profile,
            bot_user_id=matrix_adapter.get_matrix_profile_user_id(profile),
        )
        return f"next_{profile}", [m1, m2], []

    monkeypatch.setattr(adapter, "poll_inbound_with_invites", fake_poll)

    gate_calls: list[str] = []

    async def fake_gate(*, profile: str, msg, room_turns):
        gate_calls.append(f"{profile}:{msg.message_id}")
        return ("silent", "gate_silent")

    res = await dmz_engine.sync_dmz_channel(adapter, "reef-default", gate_decider=fake_gate)
    assert res["profiles_synced"] == ["chief_of_staff", "research"]

    # Quota was 1/day: chief_of_staff uses gate on $m_mention (not mentioned) -> silent;
    # $m_open hits quota_exceeded; research fast-paths $m_mention WITHOUT calling gate!
    assert gate_calls == ["chief_of_staff:$m_mention"]
    actions = [r["action"] for r in res["results"]]
    assert "room_gate_silent" in actions
    assert "room_gate_quota_exceeded" in actions
    assert actions.count("quarantined_and_drafted") == 1

    st = store.load(tenant_id="reef-default")
    assert st["matrix"]["next_batches"] == {
        "chief_of_staff": "next_chief_of_staff",
        "research": "next_research",
    }
    drafts = st["matrix"]["drafts"]
    assert len(drafts) == 1
    assert drafts[0]["target_profile"] == "research"


@pytest.mark.asyncio
async def test_mention_only_policy_skips_unmentioned_without_llm(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MATRIX_TOKEN", "tok_cos")
    monkeypatch.setenv("GLASSREEF_MATRIX_BOT_USER_ID", "@chief_of_staff:matrix.glassreef.net")
    monkeypatch.setenv("GLASSREEF_MATRIX_GROUP_REPLY_POLICY", "mention_only")

    adapter = matrix_adapter.MatrixAdapter()

    async def fake_poll(*, profile: str, access_token: str, cursor: str | None = None, limit: int = 20):
        return "next_1", [_room_msg(event_id="$unm1", body="General chatter in room")], []

    monkeypatch.setattr(adapter, "poll_inbound_with_invites", fake_poll)
    gate_mock = AsyncMock(return_value=("speak", "gate_speak"))

    res = await dmz_engine.sync_dmz_channel(adapter, "reef-default", gate_decider=gate_mock)
    assert gate_mock.await_count == 0
    assert res["results"][0]["action"] == "skipped_unmentioned_group_room"


@pytest.mark.asyncio
async def test_room_scoped_transcript_isolation(monkeypatch):
    adapter = matrix_adapter.MatrixAdapter()
    r_a = dmz_engine.ingest_dmz_message(
        adapter,
        "reef-default",
        _room_msg(event_id="$a1", room_id="!roomA:matrix.org", body="Secret topic ALPHA", room_name="Room A"),
    )
    r_b = dmz_engine.ingest_dmz_message(
        adapter,
        "reef-default",
        _room_msg(event_id="$b1", room_id="!roomB:matrix.org", body="Unrelated topic BETA", room_name="Room B"),
    )
    assert r_a["ok"] is True and r_b["ok"] is True

    prompts_seen: list[str] = []

    async def fake_llm(*, system_prompt: str, user_prompt: str, model: str) -> str:
        prompts_seen.append(user_prompt)
        return "Acknowledged."

    await dmz_engine.generate_dmz_agent_draft(
        adapter,
        "reef-default",
        r_b["draft"]["id"],
        llm_caller=fake_llm,
    )
    assert len(prompts_seen) == 1
    assert "BETA" in prompts_seen[0]
    assert "ALPHA" not in prompts_seen[0]


def test_matrix_group_room_6_hop_cap_and_human_reset(monkeypatch):
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_PER_HOUR", "50")
    adapter = matrix_adapter.MatrixAdapter()
    room_id = "!family:matrix.glassreef.net"

    # Confirmed 4-member group room allows 6 consecutive bot hops, stops on 7th
    for i in range(1, 7):
        res = dmz_engine.ingest_dmz_message(
            adapter,
            "reef-default",
            _room_msg(
                event_id=f"$bot_{i}",
                room_id=room_id,
                sender="@peer_bot:matrix.org",
                body=f"Bot turn {i}",
                member_count=4,
                sender_is_bot=True,
            ),
        )
        assert res["ok"] is True, f"bot turn {i} should be allowed"

    res7 = dmz_engine.ingest_dmz_message(
        adapter,
        "reef-default",
        _room_msg(
            event_id="$bot_7",
            room_id=room_id,
            sender="@peer_bot:matrix.org",
            body="Bot turn 7",
            member_count=4,
            sender_is_bot=True,
        ),
    )
    assert res7["ok"] is False
    assert res7["action"] == "bot_loop_stopped"

    # Human turn resets the consecutive bot-hop counter back to 0
    human_res = dmz_engine.ingest_dmz_message(
        adapter,
        "reef-default",
        _room_msg(
            event_id="$human_1",
            room_id=room_id,
            sender="@alice:matrix.org",
            body="Hey bots, continue please",
            member_count=4,
            sender_is_bot=False,
        ),
    )
    assert human_res["ok"] is True

    after_reset = dmz_engine.ingest_dmz_message(
        adapter,
        "reef-default",
        _room_msg(
            event_id="$bot_8",
            room_id=room_id,
            sender="@peer_bot:matrix.org",
            body="Bot turn after human reset",
            member_count=4,
            sender_is_bot=True,
        ),
    )
    assert after_reset["ok"] is True


@pytest.mark.asyncio
async def test_pending_invites_surfaced_and_cleared_on_dmz_join(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MATRIX_TOKEN", "tok_cos")
    monkeypatch.setenv("GLASSREEF_MATRIX_BOT_USER_ID", "@chief_of_staff:matrix.glassreef.net")

    adapter = matrix_adapter.MatrixAdapter()

    async def fake_poll(*, profile: str, access_token: str, cursor: str | None = None, limit: int = 20):
        return (
            "next_inv",
            [],
            [
                {
                    "room_id": "!newroom:matrix.org",
                    "inviter": "@alice:matrix.org",
                    "room_name": "Design Review",
                    "is_encrypted": True,
                }
            ],
        )

    monkeypatch.setattr(adapter, "poll_inbound_with_invites", fake_poll)
    sync_res = await dmz_engine.sync_dmz_channel(adapter, "reef-default")
    assert sync_res["invites_discovered"] == 1

    st_resp = dmz_engine.get_dmz_channel_status(adapter, "reef-default")
    assert len(st_resp["pending_invites"]) == 1
    assert st_resp["pending_invites"][0]["room_id"] == "!newroom:matrix.org"

    # Admin calls POST /api/dmz/matrix/rooms/join -> clears pending invite & saves backfill
    fake_join = AsyncMock(
        return_value={
            "room_id": "!newroom:matrix.org",
            "room_name": "Design Review",
            "room_member_count": 3,
            "encrypted": True,
            "e2ee_enabled": True,
            "backfill_events": [
                (
                    "!newroom:matrix.org",
                    {
                        "event_id": "$bf_1",
                        "sender": "@alice:matrix.org",
                        "content": {"body": "Pre-join context message"},
                    },
                )
            ],
        }
    )
    monkeypatch.setattr(matrix_e2ee, "join_matrix_room", fake_join)

    client = TestClient(cp_main.app)
    resp = client.post(
        "/api/dmz/matrix/rooms/join",
        json={"room_id": "!newroom:matrix.org", "profile": "chief_of_staff"},
    )
    assert resp.status_code == 200
    assert resp.json()["joined"]["room_id"] == "!newroom:matrix.org"

    st_after = dmz_engine.get_dmz_channel_status(adapter, "reef-default")
    assert st_after["pending_invites"] == []
    raw_st = store.load(tenant_id="reef-default")
    history = raw_st["matrix"]["room_history"]["!newroom:matrix.org"]
    assert len(history) == 1
    assert history[0]["text"] == "Pre-join context message"


@pytest.mark.asyncio
async def test_matrix_auto_reply_sandbox_drafts_and_posts_automatically(monkeypatch):
    """When matrix_reply_mode='auto_reply_sandbox', sync_dmz_channel drafts & sends automatically."""
    monkeypatch.setenv("GLASSREEF_MATRIX_TOKEN", "syt_chief")
    monkeypatch.setenv("GLASSREEF_MATRIX_BOT_USER_ID", "@chief_of_staff:matrix.glassreef.net")
    monkeypatch.setenv("GLASSREEF_MATRIX_REPLY_MODE", "draft_for_approval")

    from dmz.management import update_dmz_identity

    update_dmz_identity("reef-default", "chief_of_staff", matrix_reply_mode="auto_reply_sandbox")

    adapter = matrix_adapter.MatrixAdapter()
    msg = _room_msg(
        body="@chief_of_staff hi there!",
        event_id="$ev_auto_1",
        bot_user_id="@chief_of_staff:matrix.glassreef.net",
    )

    async def fake_poll(*, profile, access_token, cursor=None, limit=20):
        return "batch_auto_1", [msg], []

    sent_payloads: list[dict] = []

    async def fake_send(outbound, *, access_token):
        sent_payloads.append({"room_id": outbound.room_id, "text": outbound.text, "token": access_token})
        return {"event_id": "$ev_reply_auto_1", "room_id": outbound.room_id}

    async def fake_llm(*, system_prompt, user_prompt, model):
        return "Hello from GlassReef Chief of Staff!"

    monkeypatch.setattr(adapter, "poll_inbound_with_invites", fake_poll)
    monkeypatch.setattr(adapter, "send_message", fake_send)

    res = await dmz_engine.sync_dmz_channel(adapter, "reef-default", llm_caller=fake_llm)
    assert res["fetched"] == 1
    assert len(res["results"]) == 1
    assert res["results"][0]["action"] == "auto_replied"
    assert res["results"][0]["draft"]["status"] == "posted"
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["text"] == "Hello from GlassReef Chief of Staff!"
    assert sent_payloads[0]["token"] == "syt_chief"


def test_dmz_identity_patch_updates_matrix_reply_mode(monkeypatch):
    """PATCH /api/dmz/identities/{profile} validates and persists matrix_reply_mode."""
    import main as cp_main
    from fastapi.testclient import TestClient

    client = TestClient(cp_main.app)
    bad = client.patch(
        "/api/dmz/identities/chief_of_staff",
        json={"matrix_reply_mode": "invalid_mode"},
    )
    assert bad.status_code == 400

    ok = client.patch(
        "/api/dmz/identities/chief_of_staff",
        json={"reply_mode": "auto_reply_sandbox", "matrix_reply_mode": "auto_reply_sandbox"},
    )
    assert ok.status_code == 200
    assert ok.json()["identity"]["reply_mode"] == "auto_reply_sandbox"
    assert ok.json()["identity"]["matrix_reply_mode"] == "auto_reply_sandbox"

    listed = client.get("/api/dmz/identities").json()["identities"]
    chief = next(i for i in listed if i["profile"] == "chief_of_staff")
    assert chief["reply_mode"] == "auto_reply_sandbox"
    assert chief["matrix_reply_mode"] == "auto_reply_sandbox"
