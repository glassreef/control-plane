"""Scope gate (`title` + `body` required before work starts) on the canonical Kanban columns."""

import pytest

import gates


STRICT = {"mode": "strict_software_factory"}
RELAXED = {"mode": "standard_cos", "require_body_for_start": False}


def _card(**overrides):
    card = {"id": "REEF-1", "title": "Ship it", "body": "Acceptance: tests pass", "status": "todo"}
    card.update(overrides)
    return card


@pytest.mark.parametrize("to_status", ["ready", "running", "in_progress"])
@pytest.mark.parametrize("from_status", ["todo", "backlog", "triage", "blocked"])
def test_start_requires_body_on_every_start_column(from_status, to_status):
    result = gates.evaluate_transition(_card(status=from_status, body="  "), to_status, gate_policy=STRICT)
    assert result.allowed is False
    assert any("`body`" in v and f"`{to_status}`" in v for v in result.violations)


@pytest.mark.parametrize("to_status", ["ready", "running", "in_progress"])
def test_start_requires_title_even_when_body_not_required(to_status):
    result = gates.evaluate_transition(_card(title=""), to_status, gate_policy=RELAXED)
    assert result.allowed is False
    assert any("title" in v for v in result.violations)


def test_ready_to_running_still_requires_body():
    result = gates.evaluate_transition(_card(status="ready", body=""), "running", gate_policy=STRICT)
    assert result.allowed is False


@pytest.mark.parametrize("to_status", ["ready", "running", "in_progress"])
def test_start_allowed_with_title_and_body(to_status):
    assert gates.evaluate_transition(_card(), to_status, gate_policy=STRICT).allowed is True


@pytest.mark.parametrize("to_status", ["ready", "running"])
def test_body_not_required_when_policy_disables_it(to_status):
    assert gates.evaluate_transition(_card(body=""), to_status, gate_policy=RELAXED).allowed is True


@pytest.mark.parametrize("to_status", [" Running ", "READY", "In_Progress"])
def test_target_status_is_normalized(to_status):
    result = gates.evaluate_transition(_card(body=""), to_status, gate_policy=STRICT)
    assert result.allowed is False


def test_none_title_and_body_are_treated_as_empty():
    result = gates.evaluate_transition(_card(title=None, body=None), "running", gate_policy=STRICT)
    assert result.allowed is False
    assert len(result.violations) == 2


@pytest.mark.parametrize("to_status", ["todo", "ready", "backlog"])
def test_moving_back_from_running_is_not_gated(to_status):
    card = _card(status="running", title="", body="")
    assert gates.evaluate_transition(card, to_status, gate_policy=STRICT).allowed is True


def test_review_back_to_running_is_not_gated():
    card = _card(status="review", body="")
    assert gates.evaluate_transition(card, "running", gate_policy=STRICT).allowed is True


def test_running_cannot_skip_review():
    result = gates.evaluate_transition(_card(status="running"), "done", gate_policy=STRICT)
    assert result.allowed is False
    assert any("skip review" in v for v in result.violations)


@pytest.fixture
def isolated_store(monkeypatch, tmp_path):
    from state_store import store

    monkeypatch.setattr(store, "_local_path", tmp_path / "state.json")


def _seed_card(**fields):
    from state_store import store

    state = store.load()
    board = state["boards"].get("glassreef") or next(iter(state["boards"].values()))
    card = {"id": "REEF-9901", "title": "Ship it", "body": "", "status": "todo", "assignee": "builder", "comments": []}
    card.update(fields)
    board["tasks"] = [t for t in board["tasks"] if t["id"] != card["id"]] + [card]
    state["gate_policy"] = dict(STRICT)
    store.save(state)
    return card["id"]


def _load_card(card_id):
    from state_store import store

    state = store.load()
    board = state["boards"].get("glassreef") or next(iter(state["boards"].values()))
    return next(t for t in board["tasks"] if t["id"] == card_id)


def test_dispatch_card_is_blocked_by_scope_gate(isolated_store):
    import json

    import langgraph_engine

    card_id = _seed_card(body="")
    out = json.loads(langgraph_engine._exec_kanban_tool("dispatch_card", {"card_id": card_id}, "chief_of_staff"))
    assert out.get("blocked_by_gate") is True
    assert "_dispatch" not in out
    assert _load_card(card_id)["status"] == "todo"


def test_dispatch_card_still_dispatches_a_scoped_card(isolated_store):
    import json

    import langgraph_engine

    card_id = _seed_card(body="Acceptance: tests pass")
    out = json.loads(
        langgraph_engine._exec_kanban_tool("dispatch_card", {"card_id": card_id, "assignee": "qa"}, "chief_of_staff")
    )
    assert out["queued_for_dispatch"] == card_id
    assert out["_dispatch"]["assignee"] == "qa"
    card = _load_card(card_id)
    assert card["status"] == "ready"
    assert card["assignee"] == "qa"


def test_dispatch_card_can_redispatch_a_card_already_ready(isolated_store):
    import json

    import langgraph_engine

    card_id = _seed_card(status="ready", body="")
    out = json.loads(langgraph_engine._exec_kanban_tool("dispatch_card", {"card_id": card_id}, "chief_of_staff"))
    assert out["queued_for_dispatch"] == card_id
