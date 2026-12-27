"""Deterministic Kanban Transition Guards for GlassReef Software Factory.

Enforces hard code-level transition invariants inside `PATCH /api/plugins/kanban/tasks/{id}`
and `reef_kanban.move_card` (replacing prompt-only guidance):
- `todo -> ready | running` (legacy `backlog -> in_progress`): requires non-empty card title & body
  (acceptance criteria). `ready` counts as starting work because it auto-dispatches a worker.
- `running -> review`: requires a recorded evidence manifest (`evidence_uri` or `evidence_summary`)
  and zero `--frozen` path violations.
- `review -> done`: requires evidence + an independent `factory-qa` `PASS` verdict (distinct from builder).
- `todo -> done` (skipping review): blocked unless `force_override` is explicitly granted by an admin.

Every code path that sets a card's column must go through these guards, not only explicit moves:
card creation uses `evaluate_creation` (a card born in `ready` is a `todo -> ready` transition), and the
dispatcher's own `ready -> running -> review` steps call `evaluate_transition` like any other mover.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import Any


# Columns where work starts. Canonical boards use `ready` (queued, auto-dispatches a worker) and
# `running`; `in_progress` is the legacy name for `running`.
START_STATUSES = frozenset({"ready", "running", "in_progress"})


@dataclass(frozen=True)
class GateResult:
    allowed: bool
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "violations": list(self.violations),
        }


def _normalize_repo_path(path: Any) -> str:
    """Canonical repo-relative POSIX path; `""` when blank and `"."` for the repo root.

    Only path *syntax* is removed (`./`, `//`, `a/../`, a leading `/`, backslashes). Leading dots that
    belong to a name are kept, so `.env` and `env` stay different files.
    """
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    return posixpath.normpath(raw).lstrip("/") or "."


def validate_frozen_paths(frozen_paths: list[str], touched_paths: list[str]) -> list[str]:
    """Mirror software-factory `factory.frozen` checks: refuse mutations to frozen files/subtrees.

    A frozen entry protects that exact path and everything beneath it, compared by whole path
    segments. A trailing `/` is optional; `.` or `./` freezes the whole repository.
    """
    frozen = [norm for norm in (_normalize_repo_path(f) for f in frozen_paths) if norm]
    violations: list[str] = []
    for touched in touched_paths:
        norm_t = _normalize_repo_path(touched)
        if not norm_t:
            continue
        for norm_f in frozen:
            if norm_t == norm_f and norm_f != ".":
                violations.append(f"Frozen file modified: `{norm_t}`")
            elif norm_f == "." or norm_t.startswith(norm_f + "/"):
                subtree = "./" if norm_f == "." else norm_f + "/"
                violations.append(f"Frozen subtree modified: `{norm_t}` matches `{subtree}`")
    return violations


def evaluate_transition(
    task: dict[str, Any],
    to_status: str,
    *,
    force_override: bool = False,
    gate_policy: dict[str, Any] | None = None,
) -> GateResult:
    # Legacy Matrix Commons cards recorded their column under `column` with no `status`;
    # fall back to it so they are never mistaken for `backlog` and released from quarantine.
    from_status = str(task.get("status") or task.get("column") or "backlog").strip().lower()
    to_status = str(to_status or "").strip().lower()
    if force_override or to_status == from_status:
        return GateResult(allowed=True)

    # Moving backwards (e.g. review -> running on QA FAIL, or anything -> todo) is always allowed
    order = {
        "triage": -1,
        "backlog": 0,
        "todo": 0,
        "ready": 0,
        "in_progress": 1,
        "running": 1,
        "review": 2,
        "done": 3,
    }
    if order.get(to_status, 0) < order.get(from_status, 0):
        return GateResult(allowed=True)

    policy = gate_policy or {}
    mode = str(policy.get("mode", "strict_software_factory"))
    require_body_for_start = bool(policy.get("require_body_for_start", mode == "strict_software_factory"))
    require_evidence_for_review = bool(policy.get("require_evidence_for_review", mode == "strict_software_factory"))
    require_review_before_done = bool(policy.get("require_review_before_done", mode == "strict_software_factory"))
    require_qa_pass_for_done = bool(policy.get("require_qa_pass_for_done", mode == "strict_software_factory"))

    violations: list[str] = []

    # Deterministic DMZ quarantine gate: external_commons and peer_webhook cards cannot leave `triage` without human triage (H4)
    source_tag = str(task.get("source") or "").strip().lower()
    if (
        from_status == "triage"
        and to_status != "triage"
        and source_tag in {"external_commons", "peer_webhook"}
        and not bool(task.get("human_triaged", False))
    ):
        violations.append(
            f"Quarantined `source={source_tag}` card cannot leave `triage` without explicit human admin triage (`human_triaged=true`)."
        )

    if to_status in START_STATUSES:
        if not str(task.get("title") or "").strip():
            violations.append("Card must have a non-empty title before starting work.")
        if require_body_for_start and not str(task.get("body") or "").strip():
            violations.append(
                f"Card must include scope/acceptance criteria (`body`) before moving to `{to_status}`."
            )

    elif to_status == "review":
        evidence = task.get("evidence") or {}
        if require_evidence_for_review and not evidence.get("summary") and not task.get("evidence_uri"):
            violations.append(
                "Missing build evidence: call `submit_evidence` with test counts/logs before moving to `review`."
            )
        frozen_hits = validate_frozen_paths(
            list(task.get("frozen_paths") or []),
            list(evidence.get("touched_paths") or []),
        )
        violations.extend(frozen_hits)

    elif to_status == "done":
        if require_review_before_done and from_status != "review":
            violations.append(
                f"Cannot skip review (`{from_status} -> done` blocked). Move to `review` first."
            )
        evidence = task.get("evidence") or {}
        if require_evidence_for_review and not evidence.get("summary") and not task.get("evidence_uri"):
            violations.append("Missing build evidence manifest required for promotion to `done`.")
        if require_qa_pass_for_done:
            qa = task.get("qa_verdict") or {}
            if str(qa.get("verdict", "")).upper() != "PASS":
                violations.append(
                    "Missing independent `factory-qa` PASS verdict: call `submit_qa_verdict(verdict='PASS')` before moving to `done`."
                )
            if qa.get("reviewer") and evidence.get("builder") and qa["reviewer"] == evidence["builder"]:
                violations.append(
                    f"Role separation violation: builder `{evidence['builder']}` cannot self-approve QA verdict."
                )

    return GateResult(allowed=len(violations) == 0, violations=tuple(violations))


def evaluate_creation(
    task: dict[str, Any],
    *,
    force_override: bool = False,
    gate_policy: dict[str, Any] | None = None,
) -> GateResult:
    """Gate a card being created directly in a column, as a move there from `todo`.

    Without this, creating a card in `ready`/`running`/`review`/`done` would skip every guard that
    moving an existing card into that column enforces.
    """
    to_status = str(task.get("status") or "todo").strip().lower()
    return evaluate_transition(
        {**task, "status": "todo"},
        to_status,
        force_override=force_override,
        gate_policy=gate_policy,
    )
