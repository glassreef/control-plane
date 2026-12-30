"""Tests for Tier-1 DMZ Management APIs (unified approvals, compose, activity, contacts, identities)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import auth
import dmz.engine as dmz_engine
import main
from dmz.base import InboundDmzMessage
from dmz.registry import get_dmz_adapter
from state_store import store


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch, tmp_path):
    monkeypatch.setenv("GLASSREEF_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("GLASSREEF_AUTH_REQUIRED", "false")
    store.save({}, tenant_id="reef-default")
    dmz_engine.reset_dmz_guard_state()
    yield
    store.save({}, tenant_id="reef-default")
    dmz_engine.reset_dmz_guard_state()


def _client() -> TestClient:
    return TestClient(main.app)


def test_unified_approvals_activity_and_contacts_from_ingest():
    commons = get_dmz_adapter("commons")
    res = dmz_engine.ingest_dmz_message(
        commons,
        "reef-default",
        InboundDmzMessage(
            channel_id="commons",
            message_id="notif-101",
            sender_id="@alice@mastodon.social",
            sender_domain="mastodon.social",
            sender_is_bot=False,
            target_profile="chief_of_staff",
            thread_key="thread-101",
            text="Hello Reef Commons! How do approvals work?",
            visibility="unlisted",
        ),
    )
    assert res["ok"] is True

    client = _client()
    approvals = client.get("/api/dmz/approvals").json()
    assert approvals["ok"] is True
    assert approvals["counts"]["total_pending"] == 1
    assert approvals["counts"]["replies_pending"] == 1
    assert approvals["pending"][0]["channel"] == "commons"
    assert approvals["pending"][0]["proposal_kind"] == "reply"

    activity = client.get("/api/dmz/activity").json()
    assert activity["ok"] is True
    assert len(activity["items"]) == 1
    assert activity["items"][0]["direction"] == "inbound"
    assert activity["items"][0]["actor_handle"] == "@alice@mastodon.social"

    contacts = client.get("/api/dmz/contacts").json()
    assert contacts["ok"] is True
    assert len(contacts["contacts"]) == 1
    assert contacts["contacts"][0]["display_name"] == "Alice"
    assert contacts["contacts"][0]["is_muted"] is False


def test_mute_sender_blocks_future_ingest_deterministically():
    commons = get_dmz_adapter("commons")
    first = dmz_engine.ingest_dmz_message(
        commons,
        "reef-default",
        InboundDmzMessage(
            channel_id="commons",
            message_id="notif-201",
            sender_id="@spammer@example.social",
            sender_domain="example.social",
            sender_is_bot=True,
            target_profile="chief_of_staff",
            thread_key="thread-201",
            text="Buy crypto now!",
            visibility="public",
        ),
    )
    draft_id = first["draft"]["id"]

    client = _client()
    mute_resp = client.post(f"/api/dmz/commons/drafts/{draft_id}/mute")
    assert mute_resp.status_code == 200
    assert mute_resp.json()["draft"]["status"] == "rejected"
    assert mute_resp.json()["contact"]["is_muted"] is True

    # Subsequent inbound message from muted sender is deterministically dropped
    second = dmz_engine.ingest_dmz_message(
        commons,
        "reef-default",
        InboundDmzMessage(
            channel_id="commons",
            message_id="notif-202",
            sender_id="@spammer@example.social",
            sender_domain="example.social",
            sender_is_bot=True,
            target_profile="chief_of_staff",
            thread_key="thread-202",
            text="Second spam message",
            visibility="public",
        ),
    )
    assert second["ok"] is False
    assert second["action"] == "muted_sender"


def test_compose_outbound_draft_and_contacts_merge_unlink():
    client = _client()
    # Compose an outbound Fediverse draft queued for approval
    r1 = client.post(
        "/api/dmz/commons/drafts/compose",
        json={
            "target_handle": "@kai@mastodon.social",
            "text": "Sharing our weekly GlassReef release notes.",
            "profile": "chief_of_staff",
            "visibility": "unlisted",
            "use_agent_draft": False,
        },
    )
    assert r1.status_code == 200
    assert r1.json()["draft"]["proposal_kind"] == "outbound"
    assert r1.json()["draft"]["status"] == "pending_approval"

    # Compose a Matrix draft for the same person's Matrix handle so we have 2 contacts
    r2 = client.post(
        "/api/dmz/matrix/drafts/compose",
        json={
            "target_handle": "@kai:matrix.org",
            "room_id": "!joint:matrix.glassreef.net",
            "text": "Hey Kai on Matrix!",
            "profile": "chief_of_staff",
            "use_agent_draft": False,
        },
    )
    assert r2.status_code == 200

    contacts = client.get("/api/dmz/contacts").json()["contacts"]
    assert len(contacts) == 2
    target_id = contacts[0]["id"]
    source_id = contacts[1]["id"]

    # Trust + add note
    patched = client.patch(
        f"/api/dmz/contacts/{target_id}",
        json={"is_trusted": True, "note": "Core contributor"},
    )
    assert patched.status_code == 200
    assert patched.json()["contact"]["is_trusted"] is True
    assert patched.json()["contact"]["note"] == "Core contributor"

    # Merge source into target
    merged = client.post(
        f"/api/dmz/contacts/{target_id}/merge",
        json={"source_contact_id": source_id},
    )
    assert merged.status_code == 200
    handles = merged.json()["contact"]["handles"]
    assert len(handles) == 2

    # Unlink second handle
    unlinked = client.post(f"/api/dmz/contacts/{target_id}/unlink/{handles[1]['id']}")
    assert unlinked.status_code == 200
    assert len(unlinked.json()["contact"]["handles"]) == 1
    assert len(unlinked.json()["new_contact"]["handles"]) == 1


def test_identities_list_update_and_agent_token_403(monkeypatch):
    client = _client()
    listed = client.get("/api/dmz/identities").json()
    assert listed["ok"] is True
    assert len(listed["identities"]) >= 1

    updated = client.patch(
        "/api/dmz/identities/chief_of_staff",
        json={
            "public_persona": "Helpful engineering coordinator.",
            "public_bio": "GlassReef Chief of Staff bot.",
            "enabled": False,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["identity"]["enabled"] is False

    # Verify agent service accounts cannot mutate DMZ identities or contacts (HTTP 403)
    agent_ctx = auth.AuthContext(
        user_id="agent-chief-of-staff",
        tenant_id="reef-default",
        roles=("agent",),
        authenticated=True,
        actor_type="agent",
    )
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.example.com/realms/glassreef")
    monkeypatch.setattr(main, "resolve_request_auth", lambda _req: agent_ctx)
    resp = client.patch(
        "/api/dmz/identities/chief_of_staff",
        headers={"Authorization": "Bearer fake-agent-token"},
        json={"enabled": True},
    )
    assert resp.status_code == 403
