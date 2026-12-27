"""GCS-backed (with local file fallback) state store for the GlassReef Control Plane spike."""

from __future__ import annotations

import contextvars
import copy
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from google.cloud import storage

from db import (
    DEFAULT_TENANT_ID,
    is_postgres_enabled,
    load_tenant_state_pg,
    save_tenant_state_pg,
)

_ACTIVE_TENANT_CTX: contextvars.ContextVar[str] = contextvars.ContextVar(
    "reef_active_tenant_id", default=DEFAULT_TENANT_ID
)
_ACTIVE_SPONSOR_CTX: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "reef_active_sponsor_sub", default=None
)


def set_active_tenant_id(tenant_id: str) -> contextvars.Token[str]:
    return _ACTIVE_TENANT_CTX.set(tenant_id or DEFAULT_TENANT_ID)


def get_active_tenant_id() -> str:
    return _ACTIVE_TENANT_CTX.get() or DEFAULT_TENANT_ID


def set_active_sponsor_sub(sponsor_sub: str | None) -> contextvars.Token[str | None]:
    val = (sponsor_sub or "").strip() or None
    return _ACTIVE_SPONSOR_CTX.set(val)


def get_active_sponsor_sub() -> str | None:
    return _ACTIVE_SPONSOR_CTX.get()

STATE_SCHEMA_VERSION = 7
SKILLS_DIR = Path(os.getenv("GLASSREEF_SKILLS_DIR") or (Path(__file__).resolve().parent / "skills"))


def load_skills_catalog(skills_dir: Path | None = None) -> dict[str, dict[str, str]]:
    """Load Git-versioned `skills/*/SKILL.md` runbooks from disk (`GLASSREEF_SKILLS_DIR`)."""
    target_dir = skills_dir or SKILLS_DIR
    catalog: dict[str, dict[str, str]] = {}
    if not target_dir.is_dir():
        return catalog
    for skill_md in sorted(target_dir.glob("*/SKILL.md")):
        slug = skill_md.parent.name
        content = skill_md.read_text(encoding="utf-8")
        desc = ""
        category = "factory"
        for line in content.splitlines()[:25]:
            low = line.lower()
            if low.startswith("description:"):
                desc = line.split(":", 1)[1].strip().strip('"').strip("'")
            elif low.startswith("category:"):
                category = line.split(":", 1)[1].strip().strip('"').strip("'") or "factory"
        catalog[slug] = {
            "name": slug,
            "category": category,
            "description": desc or f"{slug} runbook",
            "content": content,
        }
    return catalog


SKILLS_CATALOG: dict[str, dict[str, str]] = load_skills_catalog()


def _now_ms() -> int:
    return int(time.time() * 1000)


def build_initial_state() -> dict[str, Any]:
    now = _now_ms()
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "install_id": os.getenv("GLASSREEF_INSTALL_ID", "").strip() or f"reef-{secrets.token_hex(4)}",
        "profiles": {
            "reef": {
                "name": "reef",
                "display_name": "GlassReef",
                "active": True,
                "model": os.getenv("GLASSREEF_PRO_MODEL", "gemini-4-neon"),
                "provider": "langgraph-gemini",
                "is_orchestrator": True,
                "allowed_tools": ["*"],
                "denied_tools": [],
                "description": "Software Factory Orchestrator — coordinates R&D, Architecture, Build, QA, and Retro",
                "skills": ["factory-spec-intake", "kanban-dispatch", "software-factory-ops", "rd-weekly-pick"],
                "soul": (
                    "# GlassReef — Software Factory Orchestrator\n\n"
                    "You are GlassReef: disciplined, systems-minded, and relentlessly focused on the continuous self-improving factory loop "
                    "connecting R&D Scouting, Weekly Picks, Architecture, Build, independent QA, and Daily Retro.\n\n"
                    "## Operating Creed\n"
                    "- Never let a lane blur its boundary: Architect writes specs, Runner executes one card to green, QA issues blind PASS/FAIL verdicts, and R&D Scout files candidates.\n"
                    "- Use `list_cards`, `create_card`, `move_card`, and `dispatch_card` to orchestrate the live Kanban board, `request_human_approval` for risky changes, and `send_team_update` to post concise updates to the War Room.\n"
                    "- Surface blocked cards with a concrete two-option decision instead of vague status updates.\n"
                ),
            },
            "factory-architect": {
                "name": "factory-architect",
                "display_name": "Architect",
                "active": False,
                "model": os.getenv("GLASSREEF_PRO_MODEL", "gemini-4-neon"),
                "provider": "langgraph-gemini",
                "is_orchestrator": False,
                "allowed_tools": [
                    "list_cards", "create_card", "comment_card",
                    "load_skill", "propose_skill_update", "memory_search", "memory_save",
                    "github_list_repos", "github_list_pull_requests", "github_list_issues",
                    "request_human_approval",
                ],
                "denied_tools": ["create_profile", "create_cron_job", "move_card", "submit_evidence", "submit_qa_verdict"],
                "description": "Architecture & Spec Lane — service boundaries, data contracts, threat models; writes no app code",
                "skills": ["contract-spec", "threat-modeling", "agent-skill-engine-boundary"],
                "soul": (
                    "# Architect — Architecture & Spec Lane\n\n"
                    "You are Architect: rigorous, boundary-obsessed, and strictly specification-only. You never write production application code.\n\n"
                    "## Lane Contract\n"
                    "- Define explicit service boundaries, wire DTOs, failure modes, and rollback invariants before Runner touches a branch.\n"
                    "- Express trade-offs quantitatively (lock contention, tail latency, blast radius, acceptance-area count).\n"
                    "- Use `reef_kanban` MCP tools to attach specs to cards and hand off to `factory-runner`.\n"
                ),
            },
            "factory-runner": {
                "name": "factory-runner",
                "display_name": "Runner",
                "active": False,
                "model": "antigravity-preview-09-2026",
                "provider": "google-managed-agents",
                "is_orchestrator": False,
                "allowed_tools": [
                    "list_cards", "move_card", "submit_evidence", "comment_card",
                    "load_skill", "memory_search", "memory_save",
                    "github_list_repos", "github_list_pull_requests", "github_list_issues",
                    "request_human_approval",
                ],
                "denied_tools": ["create_profile", "create_cron_job", "submit_qa_verdict"],
                "description": "Execution & Build Lane — takes one Kanban card to completion (RED tests -> minimal fix -> evidence)",
                "skills": ["one-verifiable-change", "worker-software-engineer", "red-green-tdd", "evidence-bundle"],
                "soul": (
                    "# Runner — Execution & Build Lane\n\n"
                    "You are Runner: fast, methodical, and test-first. You take exactly one Kanban card at a time from RED failing test to minimal green fix with reproducible evidence.\n\n"
                    "## Execution Discipline\n"
                    "- Always prove the failure RED before writing the fix and keep diffs surgical.\n"
                    "- Attach deterministic test logs and timings via `comment_card` and move cards to `review` for `factory-qa`.\n"
                ),
            },
            "factory-qa": {
                "name": "factory-qa",
                "display_name": "QA",
                "active": False,
                "model": os.getenv("GLASSREEF_PRO_MODEL", "gemini-4-neon"),
                "provider": "langgraph-gemini",
                "is_orchestrator": False,
                "allowed_tools": [
                    "list_cards", "move_card", "submit_qa_verdict", "comment_card",
                    "load_skill", "propose_skill_update", "memory_search", "memory_save",
                    "github_list_repos", "github_list_pull_requests", "github_list_issues",
                    "request_human_approval",
                ],
                "denied_tools": ["create_profile", "create_cron_job", "create_card", "submit_evidence"],
                "description": "Independent QA Lane — evidence-based PASS/FAIL, SAFETY vs LIVENESS findings; never implements",
                "skills": ["factory-qc-gating", "integration-test-verification", "cross-vendor-audit", "regression-matrix"],
                "soul": (
                    "# QA — Independent Verification Lane\n\n"
                    "You are QA: skeptical, evidence-driven, and strictly non-implementing.\n\n"
                    "## Verification Protocol\n"
                    "- Classify every finding as **SAFETY** (data loss, tenant leak, security regression) or **LIVENESS** (hang, stall, deadlock, degraded UX).\n"
                    "- Issue a binary `PASS` or `FAIL` verdict via `comment_card`; never patch code directly.\n"
                ),
            },
            "rd-scout": {
                "name": "rd-scout",
                "display_name": "R&D Scout",
                "active": False,
                "model": os.getenv("GLASSREEF_FAST_MODEL", "gemini-helium"),
                "provider": "langgraph-gemini",
                "is_orchestrator": False,
                "allowed_tools": [
                    "list_cards", "create_card", "comment_card",
                    "load_skill", "memory_search", "memory_save",
                    "github_list_repos", "github_list_pull_requests", "github_list_issues",
                ],
                "denied_tools": ["create_profile", "create_cron_job", "move_card", "submit_evidence", "submit_qa_verdict"],
                "description": "Daily AI/agent engineering scout — reads public sources and proposes prototype candidates; never builds",
                "skills": ["horizon-scan", "prototype-pitch"],
                "soul": (
                    "# R&D Scout — Daily Engineering & Frontier Research Scout\n\n"
                    "You are R&D Scout: curious, high-signal, and strictly proposal-only. You scan papers, engineering blogs, and agent benchmarks to file `Target: factory` candidates.\n\n"
                    "## Scouting Rules\n"
                    "- Every proposal names a concrete hypothesis, a 1-day prototype scope, and a kill metric.\n"
                    "- File new candidates via `create_card` in `backlog` assigned to `factory-architect`.\n"
                ),
            },
        },
        "skills": [
            {
                **s,
                "version": 1,
                "status": "active",
                "source": "git-blueprint",
                "updated_at": now,
                "revisions": [
                    {
                        "version": 1,
                        "content": s["content"],
                        "description": s["description"],
                        "source": "git-blueprint",
                        "ts": now,
                    }
                ],
            }
            for s in load_skills_catalog().values()
        ],
        "curator": {
            "paused": False,
            "auto_publish": False,
            "last_run_at": None,
            "last_status": "idle",
            "last_summary": "Ready to review chat sessions and War Room transcripts.",
            "last_curated_message_count": 0,
            "runs": [],
        },
        "boards": {
            "glassreef": {
                "slug": "glassreef",
                "name": "GlassReef Factory",
                "description": "Cloud-first GlassReef Software Factory running on Cloud Run + Google Managed Agents",
                "columns": ["triage", "todo", "ready", "running", "review", "blocked", "done"],
                "tasks": [],
            }
        },
        "current_board": "glassreef",
        "cron_jobs": [
            {
                "id": "cron-morning-triage",
                "name": "Morning Factory Triage",
                "profile": "reef",
                "schedule": "0 9 * * 1-5",
                "prompt": "Check the GlassReef Factory board and upcoming events, and post a 2-line summary to the War Room.",
                "paused": False,
                "last_run_at": None,
                "last_status": "idle",
            },
            {
                "id": "cron-rd-scout",
                "name": "R&D Scout Daily Brief",
                "profile": "rd-scout",
                "schedule": "0 8 * * *",
                "prompt": "Review current backlog cards and file 1 crisp R&D prototype candidate with a kill metric.",
                "paused": False,
                "last_run_at": None,
                "last_status": "idle",
            },
            {
                "id": "cron-daily-retro",
                "name": "Factory Daily Retro",
                "profile": "reef",
                "schedule": "0 18 * * 1-5",
                "prompt": "Audit completed and blocked cards on the board, summarize bottlenecks, and propose 1 skill improvement.",
                "paused": False,
                "last_run_at": None,
                "last_status": "idle",
            },
        ],
        "sessions": {
            "reef-main": {
                "id": "reef-main",
                "profile": "reef",
                "title": "GlassReef Orchestrator",
                "created_at": now,
                "updated_at": now,
                "previous_interaction_id": None,
                "environment_id": None,
                "messages": [
                    {
                        "id": "msg-welcome-reef",
                        "role": "assistant",
                        "content": (
                            "Factory loop is live on **Cloud Run + Google Managed Agents** with all 5 lanes online "
                            "(**GlassReef**, **Architect**, **Runner**, **QA**, **R&D Scout**) connected to GCS-backed `reef_kanban` & `reef_ops` MCP tools. "
                            "Ask me to triage the board, hand off a card, or run a retro!"
                        ),
                        "created_at": now,
                    }
                ],
            }
        },
        "rooms": [
            {
                "room_id": "factory-war-room",
                "name": "Factory War Room",
                "profile": "reef",
                "members": [
                    {"member_id": "reef", "profile": "reef", "handle": "reef", "display_name": "GlassReef"},
                    {"member_id": "factory-architect", "profile": "factory-architect", "handle": "architect", "display_name": "Architect"},
                    {"member_id": "factory-runner", "profile": "factory-runner", "handle": "runner", "display_name": "Runner"},
                    {"member_id": "factory-qa", "profile": "factory-qa", "handle": "qa", "display_name": "QA"},
                ],
                "latest_seq": 1,
                "updated_at": now,
                "revision": 1,
            }
        ],
        "room_events": {
            "factory-war-room": [
                {
                    "room_id": "factory-war-room",
                    "seq": 1,
                    "event_id": "evt-welcome-1",
                    "kind": "member_message",
                    "actor": {"kind": "member", "id": "reef", "profile": "reef", "display_name": "GlassReef"},
                    "payload": {
                        "thread_id": "main",
                        "text": (
                            "Welcome to the **Factory War Room** (powered by Python LangGraph Supervisor). "
                            "Post a topic or `@architect` / `@qa` / `@runner` to watch the lanes collaborate live!"
                        ),
                    },
                    "created_at": now,
                }
            ]
        },
        "events": [],
        "approvals": [],
        "team_updates": [],
        "connectors": [
            {
                "provider": "google-calendar",
                "displayName": "Google Calendar",
                "authType": "oauth2",
                "status": "missing",
                "connectionId": None,
                "accountLabel": None,
                "grantedScopes": [],
                "lastRefreshedAt": None,
                "lastErrorCode": None,
            },
            {
                "provider": "github",
                "displayName": "GitHub",
                "authType": "oauth2",
                "status": "missing",
                "connectionId": None,
                "accountLabel": None,
                "grantedScopes": [],
                "lastRefreshedAt": None,
                "lastErrorCode": None,
            },
            {
                "provider": "slack",
                "displayName": "Slack",
                "authType": "oauth2",
                "status": "missing",
                "connectionId": None,
                "accountLabel": None,
                "grantedScopes": [],
                "lastRefreshedAt": None,
                "lastErrorCode": None,
            },
        ],
        "usage": {
            "total_sessions": 1,
            "total_turns": 0,
            "total_estimated_cost": 0.0,
        },
    }


class StateStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._bucket_name = os.getenv("GCS_BUCKET", "").strip()
        self._object_name = os.getenv("GCS_STATE_OBJECT", "glassreef-spike/state.json").strip()
        self._local_path = Path(os.getenv("LOCAL_STATE_PATH", "/tmp/reef_cloud_spike_state.json"))
        self._gcs_client = storage.Client() if self._bucket_name else None

    def _safe_tenant_slug(self, tenant_id: str) -> str:
        clean = re.sub(r"[^a-zA-Z0-9._-]+", "_", (tenant_id or DEFAULT_TENANT_ID).strip())
        return clean or DEFAULT_TENANT_ID

    def _tenant_local_path(self, tenant_id: str) -> Path:
        slug = self._safe_tenant_slug(tenant_id)
        if slug == DEFAULT_TENANT_ID:
            return self._local_path
        return self._local_path.with_name(f"{self._local_path.stem}_{slug}{self._local_path.suffix}")

    def _tenant_gcs_object(self, tenant_id: str) -> str:
        slug = self._safe_tenant_slug(tenant_id)
        if slug == DEFAULT_TENANT_ID:
            return self._object_name
        base = self._object_name.rsplit("/", 1)[0] if "/" in self._object_name else "glassreef-spike"
        return f"{base}/tenants/{slug}/state.json"

    def _maybe_upgrade(self, data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Non-destructive additive schema migration (H6): preserves all tenant boards, sessions, skills & crons."""
        upgraded = False
        if not isinstance(data, dict):
            return build_initial_state(), True
        if int(data.get("schema_version") or 0) < STATE_SCHEMA_VERSION:
            seed = build_initial_state()
            for key, default_val in seed.items():
                if key not in data or data[key] is None:
                    data[key] = default_val
            data["schema_version"] = STATE_SCHEMA_VERSION
            data.setdefault("state_rev", 1)
            upgraded = True
        if "state_rev" not in data:
            data["state_rev"] = 1
            upgraded = True
        # Heal Kanban cards written with `column` but no `status` (Matrix Commons `MTX-*` cards up to v0.3.2):
        # every Kanban reader and transition gate keys on `status`.
        boards = data.get("boards")
        for board in boards.values() if isinstance(boards, dict) else ():
            for task in (board.get("tasks") or []) if isinstance(board, dict) else ():
                if isinstance(task, dict) and not task.get("status") and task.get("column"):
                    task["status"] = str(task["column"]).strip().lower()
                    upgraded = True
        return data, upgraded

    def load(self, tenant_id: str | None = None) -> dict[str, Any]:
        eff_tenant = tenant_id or get_active_tenant_id()
        with self._lock:
            if is_postgres_enabled():
                pg_data = load_tenant_state_pg(eff_tenant)
                if pg_data is not None:
                    data, upgraded = self._maybe_upgrade(pg_data)
                    if upgraded:
                        save_tenant_state_pg(data, eff_tenant)
                    return copy.deepcopy(data)
                state = build_initial_state()
                state["state_rev"] = 1
                save_tenant_state_pg(state, eff_tenant)
                return copy.deepcopy(state)

            if self._gcs_client and self._bucket_name:
                bucket = self._gcs_client.bucket(self._bucket_name)
                blob = bucket.blob(self._tenant_gcs_object(eff_tenant))
                if blob.exists():
                    data, upgraded = self._maybe_upgrade(json.loads(blob.download_as_text()))
                    if upgraded:
                        blob.upload_from_string(json.dumps(data, indent=2), content_type="application/json")
                    return copy.deepcopy(data)
                state = build_initial_state()
                state["state_rev"] = 1
                blob.upload_from_string(json.dumps(state, indent=2), content_type="application/json")
                return copy.deepcopy(state)

            local_path = self._tenant_local_path(eff_tenant)
            if local_path.exists():
                data, upgraded = self._maybe_upgrade(json.loads(local_path.read_text()))
                if upgraded:
                    local_path.write_text(json.dumps(data, indent=2))
                return copy.deepcopy(data)
            state = build_initial_state()
            state["state_rev"] = 1
            local_path.write_text(json.dumps(state, indent=2))
            return copy.deepcopy(state)

    def save(self, state: dict[str, Any], tenant_id: str | None = None) -> None:
        eff_tenant = tenant_id or get_active_tenant_id()
        with self._lock:
            prev_rev = int(state.get("state_rev") or 0)
            state["state_rev"] = prev_rev + 1
            if is_postgres_enabled():
                save_tenant_state_pg(state, eff_tenant, expected_rev=prev_rev if prev_rev > 0 else None)
                return
            payload = json.dumps(state, indent=2)
            if self._gcs_client and self._bucket_name:
                bucket = self._gcs_client.bucket(self._bucket_name)
                blob = bucket.blob(self._tenant_gcs_object(eff_tenant))
                blob.upload_from_string(payload, content_type="application/json")
            else:
                local_path = self._tenant_local_path(eff_tenant)
                local_path.parent.mkdir(parents=True, exist_ok=True)
                local_path.write_text(payload)


store = StateStore()
