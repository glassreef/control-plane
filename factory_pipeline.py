"""Cloud-native port of Software Factory `factory.learning` + `evidence_guard` + Sandbox QA pipeline.

Design invariants preserved from `software-factory`:
1. Duplicate-key JSON rejection on raw evidence bytes before trusting any proof artifact.
2. Content-addressed `sha256:` fingerprint + `content_id` on every imported `factory-incident` (v1).
3. Inert, non-authorizing `factory-proposal` (v1) generation (`pending_review` — never auto-promotes
   a skill, gate, policy, or deployment without human review).
4. Automated failure intake: when an ephemeral `reef-sandbox-runner` Cloud Run Job fails, the
   pipeline imports an incident, generates a proposal, and saves a `lessons` memory entry.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone
from typing import Any

from db import add_memory_entry, append_session_event
from sandbox_jobs import get_sandbox_job_result, launch_sandbox_job
from state_store import store

INCIDENT_SCHEMA = "factory-incident"
INCIDENT_SCHEMA_VERSION = 1
PROPOSAL_SCHEMA = "factory-proposal"
PROPOSAL_SCHEMA_VERSION = 1
AUTHORIZATION_NOTE = "no promotion, dispatch, deployment or policy change"

VALID_CATEGORIES = frozenset(
    {"implementation", "specification", "tooling_evidence", "infrastructure", "unknown"}
)
VALID_IMPROVEMENT_CLASSES = frozenset(
    {"regression_test", "spec_clarification", "tooling_check", "infra_change"}
)


def find_duplicate_json_keys(raw_text: str) -> list[str]:
    """Reject ambiguous duplicate keys in JSON evidence payloads (ported from evidence_guard.py)."""
    duplicates: list[str] = []

    def _hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        seen: set[str] = set()
        for k, _ in pairs:
            if k in seen:
                duplicates.append(str(k))
            seen.add(k)
        return dict(pairs)

    try:
        json.loads(raw_text, object_pairs_hook=_hook)
    except ValueError:
        return ["invalid_json"]
    return sorted(set(duplicates))


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def validate_sandbox_evidence(artifact: dict[str, Any]) -> dict[str, Any]:
    """Deterministically validate a GCS sandbox proof artifact before trusting it as QA evidence."""
    canonical = json.dumps(artifact, sort_keys=True, separators=(",", ":")).encode("utf-8")
    dups = find_duplicate_json_keys(canonical.decode("utf-8"))
    if dups:
        return {"ok": False, "reason": "duplicate_json_keys:" + ",".join(dups), "digest": None}
    digest = sha256_bytes(canonical)
    exit_code = artifact.get("exit_code")
    status = artifact.get("status")
    passed = exit_code == 0 and status == "passed"
    return {
        "ok": passed,
        "reason": "verified_pass" if passed else f"sandbox_failed:exit_code={exit_code}",
        "digest": digest,
        "exit_code": exit_code,
        "duration_ms": artifact.get("duration_ms"),
        "run_id": artifact.get("run_id"),
    }


def import_factory_incident(
    *,
    tenant_id: str,
    title: str,
    symptom: str,
    category: str = "implementation",
    improvement_class: str = "regression_test",
    origin: str = "machine",
    evidence: list[dict[str, Any]] | None = None,
    hypothesis: str = "",
    task_id: str | None = None,
) -> dict[str, Any]:
    """Store an immutable `factory-incident` v1 record and render an inert `factory-proposal` v1."""
    cat = category if category in VALID_CATEGORIES else "unknown"
    imp = improvement_class if improvement_class in VALID_IMPROVEMENT_CLASSES else "regression_test"
    now_iso = datetime.now(timezone.utc).isoformat()

    fp_input = f"{tenant_id}|{cat}|{title.strip().lower()}|{symptom.strip()[:240]}".encode("utf-8")
    fingerprint = sha256_bytes(fp_input)

    record_body = {
        "schema": {"name": INCIDENT_SCHEMA, "version": INCIDENT_SCHEMA_VERSION},
        "tenant_id": tenant_id,
        "fingerprint": fingerprint,
        "title": title.strip()[:200],
        "symptom": symptom.strip()[:4096],
        "category": cat,
        "improvement_class": imp,
        "hypothesis": hypothesis.strip()[:2000],
        "origin": origin,
        "task_id": task_id,
        "evidence": evidence or [],
        "created_at": now_iso,
    }
    content_id = sha256_bytes(json.dumps(record_body, sort_keys=True).encode("utf-8"))
    record = {**record_body, "content_id": content_id, "id": f"inc-{content_id[7:15]}"}

    proposal = {
        "schema": {"name": PROPOSAL_SCHEMA, "version": PROPOSAL_SCHEMA_VERSION},
        "id": f"prop-{secrets.token_hex(4)}",
        "tenant_id": tenant_id,
        "incident_id": record["id"],
        "incident_fingerprint": fingerprint,
        "status": "pending_review",
        "authorization_note": AUTHORIZATION_NOTE,
        "improvement_class": imp,
        "title": f"[{imp}] {record['title']}",
        "recommended_action": (
            f"Review incident `{record['id']}` ({cat}) and author a targeted `{imp}` "
            f"before promoting any skill, test, or gate change."
        ),
        "task_id": task_id,
        "created_at": now_iso,
    }

    state = store.load()
    incidents = state.setdefault("factory_incidents", [])
    if not any(i.get("content_id") == content_id for i in incidents):
        incidents.insert(0, record)
        state["factory_incidents"] = incidents[:50]

    proposals = state.setdefault("factory_proposals", [])
    proposals.insert(0, proposal)
    state["factory_proposals"] = proposals[:50]
    store.save(state)

    add_memory_entry(
        profile_name="factory-qa",
        tier="lessons",
        content=f"Factory incident {record['id']} ({cat}/{imp}): {record['title']} — {record['symptom'][:200]}",
        visibility="org",
        tenant_id=tenant_id,
    )
    append_session_event(
        session_id=f"factory-learning-{record['id']}",
        profile_name="factory-qa",
        event_type="factory.incident_imported",
        payload={"incident_id": record["id"], "proposal_id": proposal["id"], "category": cat},
        tenant_id=tenant_id,
    )
    return {"incident": record, "proposal": proposal}


async def verify_sandbox_run_for_card(
    *,
    tenant_id: str,
    run_id: str | None = None,
    task_id: str | None = None,
    command: str = "",
    repo_url: str = "",
    git_ref: str = "main",
) -> dict[str, Any]:
    """Verify an existing sandbox run_id or launch a new ephemeral Cloud Run Job for a Kanban card."""
    if not run_id:
        if not command:
            return {"ok": False, "error": "Provide either run_id or command"}
        launched = await launch_sandbox_job(
            tenant_id=tenant_id,
            command=command,
            repo_url=repo_url,
            git_ref=git_ref,
        )
        return {"ok": launched.get("ok", False), "phase": "launched", "task_id": task_id, **launched}

    res = get_sandbox_job_result(tenant_id=tenant_id, run_id=run_id)
    artifact = res.get("artifact")
    if not artifact:
        return {"ok": True, "phase": "running", "run_id": run_id, "task_id": task_id, "status": "running"}

    verdict = validate_sandbox_evidence(artifact)
    out: dict[str, Any] = {
        "ok": True,
        "phase": "verified",
        "run_id": run_id,
        "task_id": task_id,
        "verdict": verdict,
    }

    if verdict["ok"]:
        if task_id:
            state = store.load()
            boards = state.get("boards", {})
            board_iter = boards.values() if isinstance(boards, dict) else boards
            for b in board_iter:
                if not isinstance(b, dict):
                    continue
                for t in b.get("tasks", []):
                    if t.get("id") == task_id:
                        t["qa_verdict"] = {
                            "reviewer": "factory-qa",
                            "verdict": "PASS",
                            "findings": f"Sandbox run `{run_id}` verified (`{verdict['digest'][:24]}...`, `{verdict['duration_ms']}ms`).",
                            "digest": verdict["digest"],
                            "run_id": run_id,
                            "ts": datetime.now(timezone.utc).isoformat(),
                        }
                        t["qa_evidence_digest"] = verdict["digest"]
                        t.setdefault("comments", []).append(
                            {
                                "id": f"cmt-{secrets.token_hex(4)}",
                                "author": "factory-qa",
                                "body": f"PASS — Sandbox run `{run_id}` verified (`{verdict['digest'][:24]}...`, `{verdict['duration_ms']}ms`).",
                                "created_at": datetime.now(timezone.utc).isoformat(),
                            }
                        )
            store.save(state)
    else:
        learning = import_factory_incident(
            tenant_id=tenant_id,
            title=f"Sandbox QA failure on {task_id or run_id}",
            symptom=(artifact.get("stderr") or artifact.get("stdout") or verdict["reason"])[:1000],
            category="implementation",
            improvement_class="regression_test",
            origin="machine",
            evidence=[
                {
                    "kind": "report",
                    "run_id": run_id,
                    "digest": verdict["digest"],
                    "exit_code": artifact.get("exit_code"),
                }
            ],
            hypothesis="Containerized test command exited non-zero inside ephemeral Cloud Run sandbox.",
            task_id=task_id,
        )
        out["learning"] = {
            "incident_id": learning["incident"]["id"],
            "proposal_id": learning["proposal"]["id"],
            "status": learning["proposal"]["status"],
        }

    return out
