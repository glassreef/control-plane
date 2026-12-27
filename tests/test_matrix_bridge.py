"""Unit & HTTP tests for Matrix Commons (Tier-1 DMZ Federated Group Chat) Phase 1 Bridge."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import auth
import commons_bridge
import main
import matrix_bridge
import routers.matrix_routes as matrix_routes
from state_store import store


@pytest.fixture(autouse=True)
def _isolated_matrix_env(monkeypatch, tmp_path):
    for key in (
        "DATABASE_URL",
        "GLASSREEF_OIDC_ISSUER",
        "GLASSREEF_MATRIX_URL",
        "GLASSREEF_MATRIX_TOKEN",
        "GLASSREEF_MATRIX_BOT_USER_ID",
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


def _sample_matrix_event(
    *,
    event_id: str = "$evt_100",
    sender: str = "@alice:partner.org",
    body: str = "Can your fleet review the joint release checklist?",
    msgtype: str = "m.text",
    extra_content: dict | None = None,
) -> dict:
    content = {"msgtype": msgtype, "body": body}
    if extra_content:
        content.update(extra_content)
    return {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "content": content,
    }


def test_matrix_domain_extraction_and_filtering(monkeypatch):
    assert matrix_bridge.extract_matrix_server_domain("@alice:partner.org") == "partner.org"
    assert matrix_bridge.extract_matrix_server_domain("@bot:Matrix.ORG") == "matrix.org"
    assert matrix_bridge.extract_matrix_server_domain("local_user") == "local"

    monkeypatch.setenv("GLASSREEF_COMMONS_BLOCKED_DOMAINS", "spam.net, bad.org")
    assert matrix_bridge.is_matrix_domain_allowed("@alice:partner.org")[0] is True
    assert matrix_bridge.is_matrix_domain_allowed("@bot:bad.org")[0] is False

    monkeypatch.setenv("GLASSREEF_COMMONS_FEDERATION_MODE", "allowlist")
    monkeypatch.setenv("GLASSREEF_COMMONS_ALLOWED_DOMAINS", "partner.org")
    assert matrix_bridge.is_matrix_domain_allowed("@alice:partner.org")[0] is True
    assert matrix_bridge.is_matrix_domain_allowed("@bob:other.org")[0] is False


def test_matrix_ingest_quarantines_and_deduplicates(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MATRIX_BOT_USER_ID", "@chief_of_staff:commons.glassreef.net")
    room_id = "!jointops:commons.glassreef.net"

    # Self-echo ignored
    self_res = matrix_bridge.ingest_matrix_event(
        "reef-default",
        room_id,
        _sample_matrix_event(event_id="$self1", sender="@chief_of_staff:commons.glassreef.net"),
    )
    assert self_res["action"] == "ignored_self_echo"

    # Tuwunel / Conduit server notices ignored so they never pollute HITL queue
    srv_res = matrix_bridge.ingest_matrix_event(
        "reef-default",
        "!admin:localhost",
        _sample_matrix_event(event_id="$srv1", sender="@conduit:localhost", body="Thank you for trying out tuwunel!"),
    )
    assert srv_res["action"] == "ignored_server_notice"

    # Non-message event ignored
    join_res = matrix_bridge.ingest_matrix_event(
        "reef-default",
        room_id,
        {"type": "m.room.member", "event_id": "$m1", "sender": "@alice:partner.org", "content": {}},
    )
    assert join_res["action"] == "ignored_event_type"

    # External message quarantined into MTX-* Triage card + pending HITL draft
    res = matrix_bridge.ingest_matrix_event("reef-default", room_id, _sample_matrix_event())
    assert res["ok"] is True
    assert res["action"] == "quarantined_and_drafted"
    assert res["card_id"].startswith("MTX-")
    assert res["draft"]["id"].startswith("mdraft-")
    assert res["draft"]["status"] == "pending_approval"
    assert res["draft"]["room_id"] == room_id

    state = store.load(tenant_id="reef-default")
    tasks = state["boards"]["glassreef"]["tasks"]
    card = next(t for t in tasks if t["id"] == res["card_id"])
    # Kanban readers and gates key on `status`; a card without it lands in To Do unquarantined
    assert card["status"] == "triage"
    assert "column" not in card
    assert card["source"] == "external_commons"
    assert card["external_commons"]["channel"] == "matrix_commons"

    # Duplicate event_id does not create a second card or draft
    dup = matrix_bridge.ingest_matrix_event("reef-default", room_id, _sample_matrix_event())
    assert dup["ok"] is True
    assert dup["action"] == "duplicate"
    assert dup["draft"]["id"] == res["draft"]["id"]


def test_matrix_persistent_rate_limit_and_bot_loop_guard(monkeypatch):
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_PER_HOUR", "2")
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_BOT_HOPS", "2")
    room_id = "!ops:partner.org"

    # 2 messages allowed, 3rd rate-limited even after clearing in-memory counters
    r1 = matrix_bridge.ingest_matrix_event("reef-default", room_id, _sample_matrix_event(event_id="$e1"))
    r2 = matrix_bridge.ingest_matrix_event("reef-default", room_id, _sample_matrix_event(event_id="$e2"))
    assert r1["ok"] is True and r2["ok"] is True

    commons_bridge.reset_commons_guard_state()
    r3 = matrix_bridge.ingest_matrix_event("reef-default", room_id, _sample_matrix_event(event_id="$e3"))
    assert r3["ok"] is False
    assert r3["action"] == "rate_limited"

    # Bot loop cap: 2 consecutive bot events allowed, 3rd stopped across restart
    monkeypatch.setenv("GLASSREEF_COMMONS_MAX_PER_HOUR", "10")
    b1 = matrix_bridge.ingest_matrix_event(
        "reef-default",
        room_id,
        _sample_matrix_event(event_id="$b1", sender="@helper_bot:partner.org", msgtype="m.notice"),
    )
    b2 = matrix_bridge.ingest_matrix_event(
        "reef-default",
        room_id,
        _sample_matrix_event(event_id="$b2", sender="@helper_bot:partner.org", msgtype="m.notice"),
    )
    assert b1["ok"] is True and b2["ok"] is True

    commons_bridge.reset_commons_guard_state()
    b3 = matrix_bridge.ingest_matrix_event(
        "reef-default",
        room_id,
        _sample_matrix_event(event_id="$b3", sender="@helper_bot:partner.org", msgtype="m.notice"),
    )
    assert b3["ok"] is False
    assert b3["action"] == "bot_loop_stopped"


def test_matrix_http_sync_approve_reject_and_rbac(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MATRIX_URL", "http://tuwunel:6167")
    monkeypatch.setenv("GLASSREEF_MATRIX_TOKEN", "syt_test_token")
    room_id = "!joint:commons.glassreef.net"

    monkeypatch.setattr(
        matrix_routes,
        "sync_matrix_rooms",
        AsyncMock(
            return_value=(
                "s123_batch",
                [
                    (room_id, _sample_matrix_event(event_id="$ev_sync_1", body="Need Q4 summary")),
                    (room_id, _sample_matrix_event(event_id="$ev_sync_2", body="Spam offer")),
                ],
            )
        ),
    )
    send_mock = AsyncMock(return_value={"event_id": "$posted_999"})
    monkeypatch.setattr(matrix_routes, "send_matrix_room_message", send_mock)
    monkeypatch.setattr(
        matrix_bridge,
        "_call_zero_tool_draft_llm",
        AsyncMock(return_value="We received your Q4 summary request and quarantined it for review."),
    )

    client = TestClient(main.app)

    # 1. Status before sync
    st = client.get("/api/matrix/status")
    assert st.status_code == 200
    assert st.json()["configured"] is True
    assert st.json()["pending_drafts"] == []

    # 2. Sync creates 2 pending drafts & persists next_batch
    sync_resp = client.post("/api/matrix/sync", json={})
    assert sync_resp.status_code == 200
    sync_data = sync_resp.json()
    assert sync_data["fetched"] == 2
    assert sync_data["next_batch"] == "s123_batch"
    d1 = sync_data["results"][0]["draft"]["id"]
    d2 = sync_data["results"][1]["draft"]["id"]

    # 2b. Zero-tool Agent Draft generation updates draft_text without posting
    gen_resp = client.post(f"/api/matrix/drafts/{d1}/generate")
    assert gen_resp.status_code == 200
    gen_draft = gen_resp.json()["draft"]
    assert gen_draft["drafted_by_agent"] is True
    assert "Q4 summary" in gen_draft["draft_text"]
    send_mock.assert_not_awaited()

    # 3. Approve draft 1 -> posts to Matrix room
    app_resp = client.post(f"/api/matrix/drafts/{d1}/approve", json={"text": "Here is the Q4 summary!"})
    assert app_resp.status_code == 200
    assert app_resp.json()["draft"]["status"] == "posted"
    assert app_resp.json()["posted"]["event_id"] == "$posted_999"
    send_mock.assert_awaited_once()

    # 4. Reject draft 2
    rej_resp = client.post(f"/api/matrix/drafts/{d2}/reject")
    assert rej_resp.status_code == 200
    assert rej_resp.json()["draft"]["status"] == "rejected"

    # 5. RBAC: non-admin member receives 403 on admin routes when OIDC is enabled
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.example.com/realms/glassreef")
    monkeypatch.setattr(
        main,
        "resolve_request_auth",
        lambda _req: auth.AuthContext(
            user_id="member-1",
            tenant_id="reef-default",
            roles=("member",),
            authenticated=True,
        ),
    )
    assert client.post("/api/matrix/sync", json={}).status_code == 403
    assert client.post(f"/api/matrix/drafts/{d1}/approve", json={}).status_code == 403
    assert client.post("/api/matrix/send", json={"room_id": room_id, "text": "hi"}).status_code == 403


def test_matrix_card_is_listed_in_triage_and_quarantine_gate_holds(monkeypatch):
    import gates
    import langgraph_engine

    monkeypatch.setenv("GLASSREEF_MATRIX_BOT_USER_ID", "@chief_of_staff:commons.glassreef.net")
    res = matrix_bridge.ingest_matrix_event(
        "reef-default", "!jointops:commons.glassreef.net", _sample_matrix_event(event_id="$evt_gate")
    )
    card_id = res["card_id"]

    # Board API shows the card in Triage (not To Do)
    monkeypatch.setattr(auth, "is_oidc_enabled", lambda: False)
    board = TestClient(main.app).get("/api/plugins/kanban/board").json()
    assert card_id in [t["id"] for t in board["columns"]["triage"]]
    assert card_id not in [t["id"] for t in board["columns"]["todo"]]

    # Agent kanban tools can still list the board and cannot move the card out of Triage
    listed = json.loads(langgraph_engine._exec_kanban_tool("list_cards", {"column": "triage"}, "chief_of_staff"))
    assert card_id in [c["id"] for c in listed["cards"]]
    moved = json.loads(
        langgraph_engine._exec_kanban_tool("move_card", {"card_id": card_id, "to_column": "ready"}, "chief_of_staff")
    )
    assert moved.get("blocked_by_gate") is True
    assert any("human_triaged=true" in v for v in moved["violations"])

    # `dispatch_card` is a second route to `ready` and must hit the same quarantine gate
    for dispatch_args in ({"card_id": card_id}, {"card_id": card_id, "assignee": "builder"}):
        dispatched = json.loads(langgraph_engine._exec_kanban_tool("dispatch_card", dispatch_args, "chief_of_staff"))
        assert dispatched.get("blocked_by_gate") is True
        assert any("human_triaged=true" in v for v in dispatched["violations"])
        assert "_dispatch" not in dispatched
        assert "queued_for_dispatch" not in dispatched

    state = store.load(tenant_id="reef-default")
    card = next(t for t in state["boards"]["glassreef"]["tasks"] if t["id"] == card_id)
    assert card["status"] == "triage"
    assert card["assignee"] == "chief_of_staff"
    assert gates.evaluate_transition(card, "ready").allowed is False


def test_legacy_matrix_cards_with_only_column_are_healed_and_stay_quarantined():
    import gates

    legacy = {
        "id": "MTX-0LD001",
        "title": "[Matrix] @alice:partner.org: hello",
        "body": "Untrusted inbound Matrix message",
        "column": "triage",
        "assignee": "chief_of_staff",
        "source": "external_commons",
    }
    # The gate itself treats a legacy `column`-only card as still in Triage
    assert gates.evaluate_transition(dict(legacy), "ready").allowed is False

    # Loading stored state back-fills `status` so every Kanban reader sees the card in Triage
    state = store.load(tenant_id="reef-default")
    state["boards"]["glassreef"]["tasks"].append(dict(legacy))
    store.save(state, tenant_id="reef-default")
    healed = store.load(tenant_id="reef-default")
    card = next(t for t in healed["boards"]["glassreef"]["tasks"] if t["id"] == "MTX-0LD001")
    assert card["status"] == "triage"
