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
