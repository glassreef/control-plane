"""Streamable HTTP MCP Servers (/kanban/mcp, /ops/mcp, /skills/mcp, /cron/mcp, /profiles/mcp)."""

from __future__ import annotations

import contextvars
import json
from datetime import datetime, timezone
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from db import add_memory_entry, search_memories
from factory_pipeline import verify_sandbox_run_for_card
from gates import evaluate_creation, evaluate_transition
from routers.deps import now_ms as _now_ms
from sandbox_jobs import launch_sandbox_job
from state_store import get_active_sponsor_sub, get_active_tenant_id, store

_ACTIVE_MCP_ACTOR_CTX: contextvars.ContextVar[str | None] = contextvars.ContextVar("active_mcp_actor", default=None)
_ACTIVE_MCP_PROFILE_CTX: contextvars.ContextVar[str | None] = contextvars.ContextVar("active_mcp_profile", default=None)


def set_active_mcp_caller(actor: str | None, agent_profile: str | None = None) -> tuple[contextvars.Token[str | None], contextvars.Token[str | None]]:
    return (_ACTIVE_MCP_ACTOR_CTX.set(actor), _ACTIVE_MCP_PROFILE_CTX.set(agent_profile))


def reset_active_mcp_caller(tokens: tuple[contextvars.Token[str | None], contextvars.Token[str | None]]) -> None:
    _ACTIVE_MCP_ACTOR_CTX.reset(tokens[0])
    _ACTIVE_MCP_PROFILE_CTX.reset(tokens[1])


def get_active_mcp_caller() -> tuple[str | None, str | None]:
    return (_ACTIVE_MCP_ACTOR_CTX.get(), _ACTIVE_MCP_PROFILE_CTX.get())


def _enforce_mcp_profile_tool_policy(tool_name: str, state: dict[str, Any]) -> str | None:
    """Enforce per-profile tool allow/deny policy on mounted MCP servers when an agent profile is bound (M2)."""
    _, prof_name = get_active_mcp_caller()
    if not prof_name:
        return None
    profile_obj = (state.get("profiles") or {}).get(prof_name)
    if not isinstance(profile_obj, dict):
        return None
    from langgraph_engine import is_tool_allowed_for_profile

    if not is_tool_allowed_for_profile(profile_obj, tool_name):
        return json.dumps(
            {
                "error": "tool_policy_denied",
                "profile": prof_name,
                "tool": tool_name,
                "detail": f"Profile '{prof_name}' is not permitted to invoke '{tool_name}' over MCP.",
            }
        )
    return None

_mcp_card_dispatcher: Any = None


def register_mcp_card_dispatcher(fn: Any) -> None:
    global _mcp_card_dispatcher
    _mcp_card_dispatcher = fn


def _schedule_card_dispatch(*args: Any, **kwargs: Any) -> bool:
    if _mcp_card_dispatcher is not None:
        return bool(_mcp_card_dispatcher(*args, **kwargs))
    return False

# ---------------------------------------------------------------------------
# 1. Streamable HTTP MCP Servers (/kanban/mcp & /ops/mcp)
# ---------------------------------------------------------------------------
kanban_mcp = MCPServer("reef_kanban")
ops_mcp = MCPServer("reef_ops")
skills_mcp = MCPServer("reef_skills")
cron_mcp = MCPServer("reef_cron")
profiles_mcp = MCPServer("reef_profiles")

_READ_ONLY_ANNOT = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
_WRITE_ANNOT = ToolAnnotations(readOnlyHint=False, destructiveHint=False)
_EXEC_ANNOT = ToolAnnotations(readOnlyHint=False, destructiveHint=True)


@kanban_mcp.tool(annotations=_READ_ONLY_ANNOT)
def list_cards(column: str | None = None, board: str = "glassreef") -> str:
    """List Kanban cards on the GlassReef Factory board. Optionally filter by column."""
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    tasks = b["tasks"]
    if column:
        tasks = [t for t in tasks if t["status"] == column]
    return json.dumps({"board": b["name"], "columns": b["columns"], "cards": tasks}, indent=2)


@kanban_mcp.tool(annotations=_WRITE_ANNOT)
def create_card(
    title: str,
    column: str = "backlog",
    priority: int = 2,
    assignee: str = "reef",
    body: str = "",
    board: str = "glassreef",
) -> str:
    """Create a new Kanban card on the GlassReef board."""
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    valid_cols = set(b.get("columns") or []) | {"triage", "todo", "ready", "running", "review", "blocked", "done"}
    col = str(column or "todo").strip().lower()
    if col not in valid_cols:
        col = "todo"
    now = _now_ms()
    max_num = 100
    for existing in b["tasks"]:
        eid = str(existing.get("id") or "")
        if "-" in eid:
            try:
                max_num = max(max_num, int(eid.rsplit("-", 1)[1]))
            except ValueError:
                pass
    task = {
        "id": f"REEF-{max_num + 1}",
        "title": title,
        "body": body,
        "status": col,
        "priority": priority,
        "assignee": assignee,
        "created_at": now,
        "updated_at": now,
        "comments": [],
    }
    # Creating a card directly in a later column is a transition into it: same gates as `move_card`.
    gate = evaluate_creation(task, gate_policy=state.get("gate_policy"))
    if not gate.allowed:
        return json.dumps(
            {
                "blocked_by_gate": True,
                "from": "todo",
                "to": col,
                "violations": list(gate.violations),
            }
        )
    b["tasks"].append(task)
    store.save(state)
    dispatched = False
    if col == "ready":
        dispatched = _schedule_card_dispatch(get_active_tenant_id(), b["slug"], task["id"], sponsor_sub=get_active_sponsor_sub())
    return json.dumps({"created": task, "dispatched": dispatched}, indent=2)


@kanban_mcp.tool(annotations=_WRITE_ANNOT)
def move_card(card_id: str, to_column: str, board: str = "glassreef") -> str:
    """Move an existing Kanban card to a new column (enforces deterministic transition gates)."""
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    valid_cols = set(b.get("columns") or []) | {"triage", "todo", "ready", "running", "review", "blocked", "done"}
    target_col = str(to_column or "").strip().lower()
    if target_col not in valid_cols:
        return json.dumps({"error": f"Invalid column '{to_column}'. Valid: {sorted(valid_cols)}"})
    for t in b["tasks"]:
        if t["id"].upper() == card_id.upper():
            gate = evaluate_transition(t, target_col, gate_policy=state.get("gate_policy"))
            if not gate.allowed:
                return json.dumps(
                    {
                        "blocked_by_gate": True,
                        "card_id": t["id"],
                        "from": t["status"],
                        "to": target_col,
                        "violations": list(gate.violations),
                    }
                )
            old = t["status"]
            t["status"] = target_col
            t["updated_at"] = _now_ms()
            store.save(state)
            dispatched = False
            if target_col == "ready" and str(old).strip().lower() != "ready":
                dispatched = _schedule_card_dispatch(get_active_tenant_id(), b["slug"], t["id"], sponsor_sub=get_active_sponsor_sub())
            return json.dumps({"moved": t["id"], "from": old, "to": target_col, "dispatched": dispatched})
    return json.dumps({"error": f"Card '{card_id}' not found"})


@kanban_mcp.tool(annotations=_WRITE_ANNOT)
def comment_card(card_id: str, body: str, author: str = "reef", board: str = "glassreef") -> str:
    """Add a comment to a Kanban card."""
    state = store.load()
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    for t in b["tasks"]:
        if t["id"].upper() == card_id.upper():
            comment = {"author": author, "body": body, "created_at": _now_ms()}
            t.setdefault("comments", []).append(comment)
            t["updated_at"] = _now_ms()
            store.save(state)
            return json.dumps({"card_id": t["id"], "comment_added": comment})
    return json.dumps({"error": f"Card '{card_id}' not found"})


@kanban_mcp.tool(annotations=_WRITE_ANNOT)
def submit_evidence(
    card_id: str,
    summary: str,
    tests_passed: int = 0,
    touched_paths: list[str] | None = None,
    builder: str = "factory-runner",
    evidence_uri: str | None = None,
    board: str = "glassreef",
) -> str:
    """Attach build & test evidence to a Kanban card so it can pass the deterministic gate into `review`."""
    state = store.load()
    denied = _enforce_mcp_profile_tool_policy("submit_evidence", state)
    if denied:
        return denied
    mcp_actor, mcp_profile = get_active_mcp_caller()
    verified_builder = mcp_profile or mcp_actor or builder
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    for t in b["tasks"]:
        if t["id"].upper() == card_id.upper():
            ev = {
                "builder": verified_builder,
                "summary": summary,
                "tests_passed": int(tests_passed),
                "touched_paths": list(touched_paths or []),
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            t["evidence"] = ev
            if evidence_uri and str(evidence_uri).strip():
                t["evidence_uri"] = str(evidence_uri).strip()
            t.setdefault("comments", []).append(
                {"author": verified_builder, "body": f"[Evidence] {ev['summary']} (tests_passed={ev['tests_passed']})", "created_at": _now_ms()}
            )
            t["updated_at"] = _now_ms()
            store.save(state)
            return json.dumps({"recorded_evidence": ev, "evidence_uri": t.get("evidence_uri")})
    return json.dumps({"error": f"Card '{card_id}' not found"})


@kanban_mcp.tool(annotations=_WRITE_ANNOT)
def submit_qa_verdict(
    card_id: str,
    verdict: str,
    findings: str,
    reviewer: str = "factory-qa",
    board: str = "glassreef",
) -> str:
    """Record an independent QA PASS or FAIL verdict on a Kanban card in `review`."""
    state = store.load()
    denied = _enforce_mcp_profile_tool_policy("submit_qa_verdict", state)
    if denied:
        return denied
    mcp_actor, mcp_profile = get_active_mcp_caller()
    verified_reviewer = mcp_profile or mcp_actor or reviewer
    b = state["boards"].get(board) or next(iter(state["boards"].values()))
    v = verdict.strip().upper()
    for t in b["tasks"]:
        if t["id"].upper() == card_id.upper():
            existing_builder = str((t.get("evidence") or {}).get("builder") or "").strip()
            if existing_builder and verified_reviewer == existing_builder:
                return json.dumps(
                    {
                        "error": "role_separation_violation",
                        "detail": f"Builder '{existing_builder}' cannot record its own QA verdict.",
                    }
                )
            qa = {
                "reviewer": verified_reviewer,
                "verdict": v,
                "findings": findings,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            t["qa_verdict"] = qa
            t.setdefault("comments", []).append(
                {"author": verified_reviewer, "body": f"[QA {v}] {findings}", "created_at": _now_ms()}
            )
            t["updated_at"] = _now_ms()
            store.save(state)
            return json.dumps({"recorded_qa_verdict": qa})
    return json.dumps({"error": f"Card '{card_id}' not found"})


@ops_mcp.tool(annotations=_READ_ONLY_ANNOT)
def list_upcoming_events() -> str:
    """List upcoming team calendar events."""
    state = store.load()
    return json.dumps({"events": state.get("events", [])}, indent=2)


@ops_mcp.tool(annotations=_READ_ONLY_ANNOT)
def list_available_connectors() -> str:
    """List connected and available MCP connectors, native OAuth integrations, and catalog presets."""
    from db import is_postgres_enabled, list_connector_tokens
    from mcp_oauth_client import get_remote_mcp_catalog, list_remote_mcp_servers

    tenant_id = get_active_tenant_id()
    state = store.load()
    vault_tokens = list_connector_tokens(tenant_id) if is_postgres_enabled() else {}
    native = [
        {
            "provider": c["provider"],
            "displayName": c.get("displayName") or c["provider"],
            "connected": c["provider"] in vault_tokens or c.get("status") == "connected",
        }
        for c in state.get("connectors", [])
    ]
    remotes = [
        {
            "name": s["name"],
            "url": s["url"],
            "authMode": s.get("authMode") or s.get("auth_mode") or "oauth2",
            "enabled": s.get("enabled", True) is not False,
            "connected": bool(s.get("connected")),
        }
        for s in list_remote_mcp_servers(tenant_id)
    ]
    catalog = get_remote_mcp_catalog(tenant_id)
    return json.dumps(
        {
            "native_connectors": native,
            "registered_remote_mcp": remotes,
            "catalog": catalog,
            "custom_mcp_supported": True,
            "custom_mcp_auth_modes": ["oauth2", "bearer", "headers", "none"],
            "how_to_connect": "Open Connected Apps & MCP in the GlassReef UI or run /mcp-connect <name> <url>.",
        },
        indent=2,
    )


@ops_mcp.tool(annotations=_READ_ONLY_ANNOT)
def memory_search(query: str, profile_name: str = "reef", limit: int = 6) -> str:
    """Hybrid pgvector + full-text search over 3-tier shared Postgres memory (facts, logbook, lessons)."""
    hits = search_memories(
        query.strip(),
        tenant_id=get_active_tenant_id(),
        profile_name=profile_name,
        limit=max(1, min(limit, 20)),
    )
    return json.dumps({"hits": hits}, indent=2)


@ops_mcp.tool(annotations=_WRITE_ANNOT)
def memory_save(content: str, tier: str = "lessons", profile_name: str = "reef", visibility: str = "org") -> str:
    """Save a durable fact, logbook note, or principle lesson into 3-tier Postgres memory."""
    saved = add_memory_entry(
        profile_name,
        tier,
        content.strip(),
        visibility=visibility,
        tenant_id=get_active_tenant_id(),
    )
    return json.dumps({"saved": saved}, indent=2)


@ops_mcp.tool(annotations=_WRITE_ANNOT)
def request_human_approval(action: str, summary: str, risk_tier: str = "medium") -> str:
    """Queue a human-in-the-loop approval request in the GlassReef Control Plane."""
    state = store.load()
    approval = {
        "id": f"APR-{len(state.get('approvals', [])) + 1:03d}",
        "action": action,
        "risk_tier": risk_tier,
        "summary": summary,
        "status": "pending_human_review",
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    state.setdefault("approvals", []).append(approval)
    store.save(state)
    return json.dumps({"queued": approval}, indent=2)


@ops_mcp.tool(annotations=_WRITE_ANNOT)
def send_team_update(message: str, room_id: str = "war-room") -> str:
    """Post a short status update directly to the workspace War Room (or specified room_id)."""
    state = store.load()
    raw_target = (room_id or "war-room").strip().lstrip("#").lower()
    rooms_list = state.get("rooms") or []
    target_room = next((r for r in rooms_list if str(r.get("room_id") or "").lower() == raw_target), None)
    if target_room is None:
        target_room = next((r for r in rooms_list if str(r.get("room_id") or "").lower() == "war-room"), None)
    if target_room is None and rooms_list:
        target_room = rooms_list[0]
    now_ms = _now_ms()
    if target_room is not None:
        rid = str(target_room.get("room_id") or "war-room")
        events = state.setdefault("room_events", {}).setdefault(rid, [])
        next_seq = max((int(e.get("seq") or 0) for e in events), default=int(target_room.get("latest_seq") or 0)) + 1
        events.append({
            "room_id": rid,
            "seq": next_seq,
            "event_id": f"evt-ops-{rid}-{next_seq}-{now_ms}",
            "kind": "agent_message",
            "actor": {"kind": "agent", "id": "reef", "display_name": "Chief of Staff"},
            "created_at": now_ms,
            "payload": {"thread_id": "main", "text": message},
        })
        target_room["latest_seq"] = next_seq
        target_room["updated_at"] = now_ms
        target_room["revision"] = int(target_room.get("revision") or 1) + 1
        store.save(state)
        return json.dumps({"posted_to_room": rid, "seq": next_seq, "message": message}, indent=2)
    update = {"channel": raw_target, "message": message, "ts": datetime.now(timezone.utc).isoformat()}
    state.setdefault("team_updates", []).append(update)
    store.save(state)
    return json.dumps({"sent": update}, indent=2)


@ops_mcp.tool(annotations=_EXEC_ANNOT)
async def run_ephemeral_sandbox_job(command: str, repo_url: str = "", git_ref: str = "main", tenant_id: str = "") -> str:
    """Launch an isolated ephemeral GCP Cloud Run Job container to execute tests or build verification."""
    # Always enforce the authenticated tenant context (ignore untrusted caller tenant_id overrides, H3)
    res = await launch_sandbox_job(
        tenant_id=get_active_tenant_id(),
        command=command,
        repo_url=repo_url,
        git_ref=git_ref,
    )
    return json.dumps(res, indent=2)


@ops_mcp.tool(annotations=_EXEC_ANNOT)
async def verify_card_in_sandbox(
    run_id: str = "",
    task_id: str = "",
    command: str = "",
    repo_url: str = "",
    tenant_id: str = "",
) -> str:
    """Verify a Kanban card using an ephemeral Cloud Run Job proof artifact (auto-records factory-incident + proposal on failure)."""
    res = await verify_sandbox_run_for_card(
        tenant_id=get_active_tenant_id(),
        run_id=run_id or None,
        task_id=task_id or None,
        command=command,
        repo_url=repo_url,
    )
    return json.dumps(res, indent=2)


@skills_mcp.tool(annotations=_READ_ONLY_ANNOT)
def list_skills_registry(include_drafts: bool = True) -> str:
    """List versioned skills in the GlassReef Skills Registry."""
    state = store.load()
    skills = state.get("skills", [])
    if not include_drafts:
        skills = [s for s in skills if s.get("status", "active") == "active"]
    return json.dumps(
        [{"name": s["name"], "version": s.get("version", 1), "status": s.get("status", "active"), "description": s["description"]} for s in skills],
        indent=2,
    )


@skills_mcp.tool(annotations=_READ_ONLY_ANNOT)
def load_skill_runbook(name: str) -> str:
    """Load the full SKILL.md content for a skill by slug."""
    state = store.load()
    skill = next((s for s in state.get("skills", []) if s["name"].lower() == name.lower()), None)
    if not skill:
        return json.dumps({"error": f"Skill '{name}' not found"})
    return json.dumps({"name": skill["name"], "version": skill.get("version", 1), "content": skill["content"]}, indent=2)


@cron_mcp.tool(annotations=_READ_ONLY_ANNOT)
def list_cron_routines() -> str:
    """List all scheduled cron routines."""
    state = store.load()
    return json.dumps({"jobs": state.get("cron_jobs", [])}, indent=2)


@profiles_mcp.tool(annotations=_READ_ONLY_ANNOT)
def list_profiles_mcp() -> str:
    """List all agent profiles, models, and assigned skills."""
    state = store.load()
    return json.dumps(
        [
            {
                "name": p["name"],
                "display_name": p["display_name"],
                "model": p.get("model"),
                "skills": p.get("skills", []),
                "is_orchestrator": p.get("is_orchestrator", False),
            }
            for p in state.get("profiles", {}).values()
        ],
        indent=2,
    )


