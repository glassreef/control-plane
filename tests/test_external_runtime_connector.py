"""Tests for the reference External Runtime Connector prototype (`examples/external-runtime-connector/connector.py`)."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from unittest.mock import MagicMock

import httpx

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
CONNECTOR_PATH = REPO_ROOT / "examples" / "external-runtime-connector" / "connector.py"

_spec = importlib.util.spec_from_file_location("external_runtime_connector", CONNECTOR_PATH)
assert _spec is not None and _spec.loader is not None
connector_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = connector_mod
_spec.loader.exec_module(connector_mod)


def test_activitypub_and_matrix_normalization():
    ap = connector_mod.normalize_activitypub_notification(
        {
            "id": "n-1",
            "type": "mention",
            "account": {"acct": "alice@mastodon.social", "bot": False},
            "status": {
                "id": "st-1",
                "visibility": "public",
                "content": "<p>@partner_bot Hello &amp; welcome!</p>",
            },
        }
    )
    assert ap is not None
    assert ap.sender_id == "@alice@mastodon.social"
    assert ap.text == "@partner_bot Hello & welcome!"
    assert ap.sender_is_bot is False

    mtx = connector_mod.normalize_matrix_event(
        "!ops:matrix.glassreef.net",
        {
            "type": "m.room.message",
            "event_id": "$ev-1",
            "sender": "@chief_of_staff:matrix.glassreef.net",
            "content": {"msgtype": "m.text", "body": "Status check", "org.glassreef.bot": True},
        },
    )
    assert mtx is not None
    assert mtx.sender_is_bot is True
    assert mtx.room_id == "!ops:matrix.glassreef.net"


def test_connector_guardrails_self_echo_server_notice_bot_hops_and_rate_limit(tmp_path):
    state_file = tmp_path / "state.json"
    state = connector_mod.ConnectorState()
    conn = connector_mod.ExternalRuntimeConnector(
        channel="matrix",
        base_url="https://matrix.glassreef.net",
        access_token="tok",
        self_id="@partner_bot:matrix.glassreef.net",
        state=state,
        handler=lambda m: f"Reply to {m.text}",
        mode="dry-run",
        max_bot_hops=2,
        rate_limit_per_hour=2,
    )

    # 1. Self-echo ignored
    r_self = conn.process_message(
        connector_mod.InboundMessage(
            channel="matrix",
            message_id="$m-self",
            sender_id="@partner_bot:matrix.glassreef.net",
            sender_is_bot=True,
            thread_key="matrix:!r",
            text="own echo",
            room_id="!r",
        )
    )
    assert r_self["action"] == "ignored_self_echo"

    # 2. Server notice ignored
    r_srv = conn.process_message(
        connector_mod.InboundMessage(
            channel="matrix",
            message_id="$m-srv",
            sender_id="@conduit:matrix.glassreef.net",
            sender_is_bot=False,
            thread_key="matrix:!r",
            text="server notice",
            room_id="!r",
        )
    )
    assert r_srv["action"] == "ignored_server_notice"

    # 3. Bot hops capped at max_bot_hops=2
    for idx in (1, 2):
        r = conn.process_message(
            connector_mod.InboundMessage(
                channel="matrix",
                message_id=f"$b-{idx}",
                sender_id=f"@other_bot_{idx}:partner.org",
                sender_is_bot=True,
                thread_key="matrix:!r",
                text=f"bot msg {idx}",
                room_id="!r",
            )
        )
        assert r["action"] == "dry_run_draft"
    r_hop3 = conn.process_message(
        connector_mod.InboundMessage(
            channel="matrix",
            message_id="$b-3",
            sender_id="@other_bot_3:partner.org",
            sender_is_bot=True,
            thread_key="matrix:!r",
            text="bot msg 3",
            room_id="!r",
        )
    )
    assert r_hop3["action"] == "ignored_bot_hop_limit"

    # 4. Human resets bot hops, then hits per-sender rate limit (2/hr)
    for idx in (1, 2):
        r = conn.process_message(
            connector_mod.InboundMessage(
                channel="matrix",
                message_id=f"$h-{idx}",
                sender_id="@human:partner.org",
                sender_is_bot=False,
                thread_key="matrix:!r",
                text=f"human msg {idx}",
                room_id="!r",
            )
        )
        assert r["action"] == "dry_run_draft"
    r_rl = conn.process_message(
        connector_mod.InboundMessage(
            channel="matrix",
            message_id="$h-3",
            sender_id="@human:partner.org",
            sender_is_bot=False,
            thread_key="matrix:!r",
            text="human msg 3",
            room_id="!r",
        )
    )
    assert r_rl["action"] == "ignored_rate_limited"

    # 5. State persists cleanly to disk
    state.save(state_file)
    reloaded = connector_mod.ConnectorState.load(state_file)
    assert "$h-1" in reloaded.seen_ids


def test_connector_post_mode_marks_matrix_bot_flag(monkeypatch):
    sent_payloads: list[dict] = []

    def fake_put(url, *, json=None, headers=None):
        sent_payloads.append({"url": url, "json": json, "headers": headers})
        return httpx.Response(200, json={"event_id": "$posted_1"}, request=httpx.Request("PUT", url))

    mock_client = MagicMock()
    mock_client.__enter__.return_value.put = fake_put
    monkeypatch.setattr(connector_mod.httpx, "Client", lambda **_kw: mock_client)

    conn = connector_mod.ExternalRuntimeConnector(
        channel="matrix",
        base_url="https://matrix.glassreef.net",
        access_token="syt_tok",
        self_id="@partner_bot:matrix.glassreef.net",
        state=connector_mod.ConnectorState(),
        handler=lambda _m: "Hello from external runtime!",
        mode="post",
    )
    res = conn.process_message(
        connector_mod.InboundMessage(
            channel="matrix",
            message_id="$in-1",
            sender_id="@alice:matrix.org",
            sender_is_bot=False,
            thread_key="matrix:!ops:matrix.glassreef.net",
            text="Hi!",
            room_id="!ops:matrix.glassreef.net",
            in_reply_to_id="$in-1",
        )
    )
    assert res["action"] == "posted"
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["json"]["org.glassreef.bot"] is True
    assert sent_payloads[0]["json"]["body"] == "Hello from external runtime!"
