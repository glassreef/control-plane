"""Transition gates on the paths that set a card's column without a `move`:

card creation (REST, agent tool, MCP tool) and the dispatcher's own status steps.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import dispatch_queue as dq
import gates
import langgraph_engine
import main as app_main
import mcp_servers
from state_store import store


STRICT = {"mode": "strict_software_factory"}
TENANT = "reef-default"


@pytest.fixture
def isolated_store(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "_local_path", tmp_path / "state.json")
    state = store.load()
    state["gate_policy"] = dict(STRICT)
    store.save(state)


def _board(state):
    return state["boards"].get("glassreef") or next(iter(state["boards"].values()))


def _card_ids():
    return {t["id"] for t in _board(store.load())["tasks"]}


def _seed_card(**fields):
    state = store.load()
    card = {
        "id": "REEF-9901",
        "title": "Ship it",
        "body": "Acceptance: tests pass",
        "status": "ready",
        "assignee": "factory-runner",
        "comments": [],
    }
    card.update(fields)
    board = _board(state)
    board["tasks"] = [t for t in board["tasks"] if t["id"] != card["id"]] + [card]
    store.save(state)
    return card["id"]


def _load_card(card_id):
    return next(t for t in _board(store.load())["tasks"] if t["id"] == card_id)


# ---------------------------------------------------------------------------
# gates.evaluate_creation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["ready", "running", "in_progress"])
def test_creation_in_a_start_column_requires_body(status):
    result = gates.evaluate_creation({"title": "Ship it", "body": " ", "status": status}, gate_policy=STRICT)
    assert result.allowed is False
    assert any("`body`" in v for v in result.violations)


def test_creation_in_review_requires_evidence():
    result = gates.evaluate_creation({"title": "Ship it", "body": "Scope", "status": "review"}, gate_policy=STRICT)
    assert result.allowed is False
    assert any("evidence" in v for v in result.violations)


def test_creation_in_done_cannot_skip_review():
    result = gates.evaluate_creation({"title": "Ship it", "body": "Scope", "status": "done"}, gate_policy=STRICT)
    assert result.allowed is False
    assert any("skip review" in v for v in result.violations)


@pytest.mark.parametrize("status", ["triage", "todo", "backlog", "blocked", None])
def test_creation_before_work_starts_is_not_gated(status):
    assert gates.evaluate_creation({"title": "", "body": "", "status": status}, gate_policy=STRICT).allowed is True


def test_creation_in_ready_allowed_with_title_and_body():
    card = {"title": "Ship it", "body": "Acceptance: tests pass", "status": "ready"}
    assert gates.evaluate_creation(card, gate_policy=STRICT).allowed is True


def test_creation_force_override_bypasses_gate():
    card = {"title": "Ship it", "body": "", "status": "done"}
    assert gates.evaluate_creation(card, gate_policy=STRICT, force_override=True).allowed is True


# ---------------------------------------------------------------------------
# REST: POST /api/plugins/kanban/tasks
# ---------------------------------------------------------------------------


def test_rest_create_in_ready_without_body_is_blocked(isolated_store, monkeypatch):
    enqueue = AsyncMock(return_value=({"job_id": "dj-x"}, True))
    monkeypatch.setattr(app_main, "enqueue_and_trigger_dispatch", enqueue)
    before = _card_ids()

    resp = TestClient(app_main.app).post(
        "/api/plugins/kanban/tasks?board=glassreef", json={"title": "No scope", "status": "ready"}
    )

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["blocked_by_gate"] is True
    assert detail["to"] == "ready"
    assert _card_ids() == before
    enqueue.assert_not_awaited()


def test_rest_create_in_done_is_blocked(isolated_store):
    before = _card_ids()
    resp = TestClient(app_main.app).post(
        "/api/plugins/kanban/tasks?board=glassreef",
        json={"title": "Already finished", "body": "Trust me", "status": "done"},
    )
    assert resp.status_code == 409
    assert _card_ids() == before


def test_rest_create_in_ready_with_body_still_dispatches(isolated_store, monkeypatch):
    enqueue = AsyncMock(return_value=({"job_id": "dj-x"}, True))
    monkeypatch.setattr(app_main, "enqueue_and_trigger_dispatch", enqueue)

    resp = TestClient(app_main.app).post(
        "/api/plugins/kanban/tasks?board=glassreef",
        json={"title": "Scoped", "body": "Acceptance: tests pass", "status": "ready"},
    )

    assert resp.status_code == 200
    assert resp.json()["task"]["status"] == "ready"
    assert resp.json()["dispatched"] is True
    enqueue.assert_awaited_once()


def test_rest_create_in_todo_without_body_is_allowed(isolated_store):
    resp = TestClient(app_main.app).post("/api/plugins/kanban/tasks?board=glassreef", json={"title": "Idea"})
    assert resp.status_code == 200
    assert resp.json()["task"]["status"] == "todo"


# ---------------------------------------------------------------------------
# REST: PATCH /api/plugins/kanban/tasks/{id} gates the card as it will be after the edit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["title", "body"])
def test_rest_patch_cannot_start_a_card_while_blanking_its_scope(isolated_store, monkeypatch, field):
    enqueue = AsyncMock(return_value=({"job_id": "dj-x"}, True))
    monkeypatch.setattr(app_main, "enqueue_and_trigger_dispatch", enqueue)
    card_id = _seed_card(status="todo")

    resp = TestClient(app_main.app).patch(
        f"/api/plugins/kanban/tasks/{card_id}?board=glassreef", json={"status": "ready", field: "  "}
    )

    assert resp.status_code == 409
    assert resp.json()["detail"]["blocked_by_gate"] is True
    card = _load_card(card_id)
    assert card["status"] == "todo"
    assert card[field].strip()
    enqueue.assert_not_awaited()


def test_rest_patch_can_add_scope_and_start_in_one_request(isolated_store, monkeypatch):
    enqueue = AsyncMock(return_value=({"job_id": "dj-x"}, True))
    monkeypatch.setattr(app_main, "enqueue_and_trigger_dispatch", enqueue)
    card_id = _seed_card(status="todo", body="")

    resp = TestClient(app_main.app).patch(
        f"/api/plugins/kanban/tasks/{card_id}?board=glassreef",
        json={"status": "ready", "body": "Acceptance: tests pass"},
    )

    assert resp.status_code == 200
    card = _load_card(card_id)
    assert card["status"] == "ready"
    assert card["body"] == "Acceptance: tests pass"
    enqueue.assert_awaited_once()


# ---------------------------------------------------------------------------
# Agent tool and MCP tool: create_card
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("column", ["ready", "running", "done"])
def test_agent_create_card_is_gated(isolated_store, column):
    before = _card_ids()
    out = json.loads(
        langgraph_engine._exec_kanban_tool(
            "create_card", {"title": "No scope", "column": column, "assignee": "builder"}, "chief_of_staff"
        )
    )
    assert out.get("blocked_by_gate") is True
    assert "_dispatch" not in out
    assert _card_ids() == before


def test_agent_create_card_in_ready_with_body_still_dispatches(isolated_store):
    out = json.loads(
        langgraph_engine._exec_kanban_tool(
            "create_card",
            {"title": "Scoped", "body": "Acceptance: tests pass", "column": "ready", "assignee": "builder"},
            "chief_of_staff",
        )
    )
    assert out["created"]["status"] == "ready"
    assert out["_dispatch"]["task_id"] == out["created"]["id"]


@pytest.mark.parametrize("column", ["ready", "running", "done"])
def test_mcp_create_card_is_gated(isolated_store, monkeypatch, column):
    dispatcher = MagicMock(return_value=True)
    monkeypatch.setattr(mcp_servers, "_schedule_card_dispatch", dispatcher)
    before = _card_ids()

    out = json.loads(mcp_servers.create_card(title="No scope", column=column))

    assert out.get("blocked_by_gate") is True
    assert _card_ids() == before
    dispatcher.assert_not_called()


def test_mcp_create_card_in_todo_is_allowed(isolated_store):
    out = json.loads(mcp_servers.create_card(title="Idea", column="todo"))
    assert out["created"]["status"] == "todo"


# ---------------------------------------------------------------------------
# Dispatcher status steps
# ---------------------------------------------------------------------------


def _enqueue(card_id):
    job, created = dq.create_durable_job(
        tenant_id=TENANT,
        board_slug="glassreef",
        task_id=card_id,
        assigned_profile="factory-runner",
        sponsor_sub="test@reef.local",
    )
    assert created and job is not None
    return job["job_id"]


@pytest.mark.asyncio
async def test_dispatcher_does_not_run_an_unscoped_ready_card(isolated_store, monkeypatch):
    chat = AsyncMock(return_value="did things")
    monkeypatch.setattr(app_main, "run_fast_langgraph_chat", chat)
    card_id = _seed_card(body="")

    result = await app_main._execute_dispatch_job(TENANT, _enqueue(card_id))

    chat.assert_not_awaited()
    assert result.get("blocked_by_gate") is True
    card = _load_card(card_id)
    assert card["status"] == "blocked"
    assert any("`body`" in c.get("body", "") for c in card["comments"])


@pytest.mark.asyncio
async def test_dispatcher_runs_a_scoped_ready_card_through_to_review(isolated_store, monkeypatch):
    chat = AsyncMock(return_value="12/12 tests passing")
    monkeypatch.setattr(app_main, "run_fast_langgraph_chat", chat)
    card_id = _seed_card()

    result = await app_main._execute_dispatch_job(TENANT, _enqueue(card_id))

    chat.assert_awaited_once()
    assert result["status"] == "succeeded"
    assert _load_card(card_id)["status"] == "review"


@pytest.mark.asyncio
async def test_dispatcher_does_not_promote_frozen_path_violation_to_review(isolated_store, monkeypatch):
    monkeypatch.setattr(app_main, "run_fast_langgraph_chat", AsyncMock(return_value="edited the chart"))
    card_id = _seed_card(
        frozen_paths=["deploy/"],
        evidence={"summary": "edited chart", "builder": "factory-runner", "touched_paths": ["deploy/helm/values.yaml"]},
    )

    await app_main._execute_dispatch_job(TENANT, _enqueue(card_id))

    card = _load_card(card_id)
    assert card["status"] == "blocked"
    assert any("Frozen subtree" in c.get("body", "") for c in card["comments"])


def test_approval_does_not_requeue_an_unscoped_card(isolated_store, monkeypatch):
    card_id = _seed_card(status="blocked", body="")
    monkeypatch.setattr(
        app_main,
        "resume_durable_approval_graph",
        AsyncMock(
            return_value={
                "ok": True,
                "approval_id": "APR-G-1",
                "status": "approved",
                "decision": "allow_once",
                "profile": "factory-runner",
                "card_id": card_id,
                "board_slug": "glassreef",
            }
        ),
    )
    enqueue = AsyncMock(return_value=({"job_id": "dj-x"}, True))
    monkeypatch.setattr(app_main, "enqueue_and_trigger_dispatch", enqueue)

    resp = TestClient(app_main.app).post("/api/approvals/APR-G-1/decide", json={"decision": "allow_once"})

    assert resp.status_code == 200
    data = resp.json()
    assert data["redispatched"] is False
    assert data["blocked_by_gate"] is True
    enqueue.assert_not_awaited()
    assert _load_card(card_id)["status"] == "blocked"
