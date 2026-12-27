"""Python LangGraph engine for GlassReef Control Plane.

Provides three execution paths behind one clean interface:
1. Fast 1:1 Chat (`StateGraph` + `gemini-4-neon`): ~1-2s live streaming (`message.delta`),
   live `tool.start`/`tool.complete` events over Kanban/Ops tools, and interactive
   HITL `tool.approval` round-trips over WebSocket.
2. Multi-Agent Group Room Supervisor (`StateGraph`): routes `@mentions` or multi-lane
   discussions across `reef`, `factory-architect`, `factory-runner`, and `factory-qa`.
3. Sandboxed Execution (`antigravity-preview-09-2026` Managed Agent): used for
   `factory-runner` or `/sandbox ...` prompts with live step/text streaming.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, TypedDict

import httpx
from google import genai
from google.genai import types as genai_types
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from llm_adapter import is_openai_compatible_enabled, stream_openai_compatible_chat

from audit import record_audit_event
from db import add_memory_entry, get_connector_token_decrypted, list_memories, search_memories
from gates import evaluate_creation, evaluate_transition
from langgraph_checkpointer import (
    make_thread_id,
    open_async_checkpointer,
    verify_thread_belongs_to_tenant,
)
from mcp_oauth_client import call_remote_mcp_tool, discover_remote_mcp_tools
from state_store import get_active_sponsor_sub, get_active_tenant_id, store

FAST_MODEL = os.getenv("GLASSREEF_FAST_MODEL", "gemini-helium")
PRO_MODEL = os.getenv("GLASSREEF_PRO_MODEL", "gemini-4-neon")
MANAGED_AGENT_ID = os.getenv("MANAGED_AGENT_ID", "antigravity-preview-09-2026")


def resolve_profile_model(profile: dict[str, Any]) -> str:
    m = str(profile.get("model") or "").strip()
    if m and m != MANAGED_AGENT_ID:
        return m
    if profile.get("name") in {"reef", "factory-architect", "factory-qa"}:
        return PRO_MODEL
    return FAST_MODEL


def _now_ms() -> int:
    return int(time.time() * 1000)


def _get_genai_client(api_version: str | None = None) -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    eff_version = api_version or os.getenv("GEMINI_API_VERSION", "v1beta")
    return genai.Client(api_key=api_key, http_options={"api_version": eff_version})


def _resolve_github_token() -> tuple[dict[str, Any] | None, str]:
    eff_tenant = get_active_tenant_id()
    tok = get_connector_token_decrypted("github", tenant_id=eff_tenant)
    if not tok and ":" in eff_tenant:
        base_tenant = eff_tenant.split(":", 1)[0]
        tok = get_connector_token_decrypted("github", tenant_id=base_tenant)
    return tok, eff_tenant


def _is_valid_gh_segment(val: str) -> bool:
    return bool(val) and "/" not in val and ".." not in val and " " not in val


def _is_valid_gh_repo(repo: str) -> bool:
    parts = repo.strip().split("/")
    return len(parts) == 2 and all(_is_valid_gh_segment(p) for p in parts)


def _github_api_get(
    path: str,
    params: dict[str, Any] | None,
    author: str,
    action_label: str,
) -> tuple[Any | None, str | None]:
    tok, eff_tenant = _resolve_github_token()
    if not tok or not tok.get("accessToken"):
        try:
            record_audit_event(
                tenant_id=eff_tenant,
                actor_type="agent",
                actor_id=author,
                event_type="connector.github.read",
                target=action_label,
                risk_tier="read",
                decision="deny",
                metadata={"reason": "not_connected", "endpoint": path},
            )
        except Exception:
            pass
        return None, json.dumps(
            {
                "error": "github_not_connected",
                "message": "GitHub is not connected for this tenant. Open Go-Live Setup & Connectors to authorize GitHub via OAuth.",
            }
        )

    t0 = time.monotonic()
    try:
        resp = httpx.get(
            f"https://api.github.com{path}",
            params=params or {},
            headers={
                "Authorization": f"Bearer {tok['accessToken']}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "glassreef-control-plane",
            },
            timeout=10.0,
        )
    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        try:
            record_audit_event(
                tenant_id=eff_tenant,
                actor_type="agent",
                actor_id=author,
                event_type="connector.github.read",
                target=action_label,
                risk_tier="read",
                decision="error",
                latency_ms=latency_ms,
                metadata={"account": tok.get("accountLabel"), "endpoint": path, "error": type(exc).__name__},
            )
        except Exception:
            pass
        return None, json.dumps({"error": "github_request_failed", "detail": type(exc).__name__})

    latency_ms = int((time.monotonic() - t0) * 1000)
    ok = 200 <= resp.status_code < 300
    try:
        record_audit_event(
            tenant_id=eff_tenant,
            actor_type="agent",
            actor_id=author,
            event_type="connector.github.read",
            target=action_label,
            risk_tier="read",
            decision="allow" if ok else "error",
            latency_ms=latency_ms,
            metadata={
                "account": tok.get("accountLabel"),
                "status_code": resp.status_code,
                "endpoint": path,
            },
        )
    except Exception:
        pass

    if not ok:
        msg = ""
        try:
            msg = str((resp.json() or {}).get("message") or "")
        except Exception:
            msg = resp.text[:200]
        return None, json.dumps(
            {
                "error": "github_api_error",
                "status_code": resp.status_code,
                "message": msg,
            }
        )

    return resp.json(), None


# ---------------------------------------------------------------------------
# Direct Control Plane Tool Executors (shared by LangGraph fast chat)
# ---------------------------------------------------------------------------
_kanban_dispatch_callback: Any = None


def register_kanban_dispatcher(callback: Any) -> None:
    """Register an async callback `(tenant_id, board_slug, task_id, assignee, sponsor_sub)`
    invoked whenever an agent creates or moves a Kanban card into `ready`."""
    global _kanban_dispatch_callback
    _kanban_dispatch_callback = callback


_CANONICAL_KANBAN_COLUMNS = ["triage", "todo", "ready", "running", "review", "blocked", "done"]
_VALID_KANBAN_COLUMNS = frozenset(
    {"triage", "todo", "backlog", "ready", "in_progress", "running", "review", "blocked", "done"}
)


def _exec_kanban_tool(name: str, args: dict[str, Any], author: str) -> str:
    state = store.load()
    b = state["boards"].get("glassreef") or next(iter(state["boards"].values()))
    valid_cols = set(b.get("columns") or []) | set(_VALID_KANBAN_COLUMNS)

    if name == "list_cards":
        col = args.get("column")
        tasks = [t for t in b["tasks"] if not col or t["status"] == col]
        return json.dumps({
            "board": b["name"],
            "columns": _CANONICAL_KANBAN_COLUMNS,
            "dispatch_hint": "Call dispatch_card(card_id) or move_card(card_id, to_column='ready') to launch the assigned specialist worker asynchronously via the durable Kanban worker queue.",
            "cards": tasks,
        })

    if name == "dispatch_card":
        card_id = str(args.get("card_id", ""))
        override_assignee = str(args.get("assignee") or "").strip()
        for t in b["tasks"]:
            if t["id"].upper() == card_id.upper():
                # Same deterministic gates as `move_card`: dispatch is a transition to `ready`,
                # so it must not release quarantined cards or start unscoped work.
                gate = evaluate_transition(t, "ready", gate_policy=state.get("gate_policy"))
                if not gate.allowed:
                    return json.dumps(
                        {
                            "blocked_by_gate": True,
                            "card_id": t["id"],
                            "from": t["status"],
                            "to": "ready",
                            "violations": list(gate.violations),
                        }
                    )
                if override_assignee:
                    t["assignee"] = override_assignee
                assignee = str(t.get("assignee") or author).strip() or author
                old = t["status"]
                t["status"] = "ready"
                t["updated_at"] = _now_ms()
                store.save(state)
                return json.dumps({
                    "queued_for_dispatch": t["id"],
                    "from": old,
                    "to": "ready",
                    "assignee": assignee,
                    "_dispatch": {
                        "board_slug": b.get("slug") or "glassreef",
                        "task_id": t["id"],
                        "assignee": assignee,
                    },
                })
        return json.dumps({"error": f"Card '{card_id}' not found"})

    if name == "create_card":
        col = str(args.get("column") or "todo").strip().lower()
        if col not in valid_cols:
            col = "todo"
        assignee = str(args.get("assignee") or author).strip() or author
        should_dispatch = False
        if col == "ready" or (col in ("in_progress", "running") and assignee.lower() != author.lower()):
            col = "ready"
            should_dispatch = True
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
            "title": args.get("title", "Untitled Card"),
            "body": args.get("body", ""),
            "status": col,
            "priority": int(args.get("priority", 2)),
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
        out: dict[str, Any] = {"created": task}
        if should_dispatch:
            out["_dispatch"] = {
                "board_slug": b.get("slug") or "glassreef",
                "task_id": task["id"],
                "assignee": assignee,
            }
        return json.dumps(out)

    if name == "move_card":
        card_id = str(args.get("card_id", ""))
        to_col = str(args.get("to_column", "")).strip().lower()
        if to_col not in valid_cols:
            return json.dumps({"error": f"Invalid column '{to_col}'. Valid: {sorted(valid_cols)}"})
        for t in b["tasks"]:
            if t["id"].upper() == card_id.upper():
                assignee = str(t.get("assignee") or author).strip() or author
                should_dispatch = False
                if to_col == "ready" or (to_col in ("in_progress", "running") and assignee.lower() != author.lower()):
                    to_col = "ready"
                    should_dispatch = True
                gate = evaluate_transition(t, to_col, gate_policy=state.get("gate_policy"))
                if not gate.allowed:
                    return json.dumps(
                        {
                            "blocked_by_gate": True,
                            "card_id": t["id"],
                            "from": t["status"],
                            "to": to_col,
                            "violations": list(gate.violations),
                        }
                    )
                old = t["status"]
                t["status"] = to_col
                t["updated_at"] = _now_ms()
                store.save(state)
                out = {"moved": t["id"], "from": old, "to": to_col}
                if should_dispatch:
                    out["_dispatch"] = {
                        "board_slug": b.get("slug") or "glassreef",
                        "task_id": t["id"],
                        "assignee": assignee,
                    }
                return json.dumps(out)
        return json.dumps({"error": f"Card '{card_id}' not found"})

    if name == "submit_evidence":
        card_id = str(args.get("card_id", ""))
        for t in b["tasks"]:
            if t["id"].upper() == card_id.upper():
                ev = {
                    "builder": author,
                    "summary": str(args.get("summary", "")),
                    "tests_passed": int(args.get("tests_passed", 0)),
                    "touched_paths": list(args.get("touched_paths") or []),
                    "ts": datetime.now(timezone.utc).isoformat(),
                }
                t["evidence"] = ev
                t["evidence_uri"] = f"gcs://reef-evidence/{t['id']}/manifest.json"
                t.setdefault("comments", []).append(
                    {"author": author, "body": f"[Evidence] {ev['summary']} (tests_passed={ev['tests_passed']})", "created_at": _now_ms()}
                )
                t["updated_at"] = _now_ms()
                store.save(state)
                return json.dumps({"recorded_evidence": ev, "evidence_uri": t["evidence_uri"]})
        return json.dumps({"error": f"Card '{card_id}' not found"})

    if name == "submit_qa_verdict":
        card_id = str(args.get("card_id", ""))
        verdict = str(args.get("verdict", "FAIL")).upper()
        findings = str(args.get("findings", ""))
        for t in b["tasks"]:
            if t["id"].upper() == card_id.upper():
                qa = {
                    "reviewer": author,
                    "verdict": verdict,
                    "findings": findings,
                    "ts": datetime.now(timezone.utc).isoformat(),
                }
                t["qa_verdict"] = qa
                t.setdefault("comments", []).append(
                    {"author": author, "body": f"[QA {verdict}] {findings}", "created_at": _now_ms()}
                )
                t["updated_at"] = _now_ms()
                store.save(state)
                return json.dumps({"recorded_qa_verdict": qa})
        return json.dumps({"error": f"Card '{card_id}' not found"})

    if name == "comment_card":
        card_id = str(args.get("card_id", ""))
        body = str(args.get("body", ""))
        for t in b["tasks"]:
            if t["id"].upper() == card_id.upper():
                comment = {"author": author, "body": body, "created_at": _now_ms()}
                t.setdefault("comments", []).append(comment)
                t["updated_at"] = _now_ms()
                store.save(state)
                return json.dumps({"card_id": t["id"], "comment_added": comment})
        return json.dumps({"error": f"Card '{card_id}' not found"})

    if name == "list_upcoming_events":
        return json.dumps({"events": state.get("events", [])})

    if name == "list_available_connectors":
        from db import is_postgres_enabled, list_connector_tokens
        from mcp_oauth_client import get_remote_mcp_catalog, list_remote_mcp_servers

        eff_tenant = get_active_tenant_id()
        vault_tokens = list_connector_tokens(eff_tenant) if is_postgres_enabled() else {}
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
            for s in list_remote_mcp_servers(eff_tenant)
        ]
        catalog = get_remote_mcp_catalog(eff_tenant)
        return json.dumps(
            {
                "native_connectors": native,
                "registered_remote_mcp": remotes,
                "catalog": catalog,
                "custom_mcp_supported": True,
                "custom_mcp_auth_modes": ["oauth2", "bearer", "headers", "none"],
                "how_to_connect": "Open Connected Apps & MCP in the GlassReef UI or run /mcp-connect <name> <url>.",
            }
        )

    if name == "send_team_update":
        raw_target = str(args.get("room_id") or args.get("channel") or "war-room").strip().lstrip("#").lower()
        msg = str(args.get("message") or "").strip()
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
            prof = (state.get("profiles") or {}).get(author) or {}
            display_name = str(prof.get("display_name") or author)
            evt = {
                "room_id": rid,
                "seq": next_seq,
                "event_id": f"evt-update-{rid}-{next_seq}-{now_ms}",
                "kind": "agent_message",
                "actor": {"kind": "agent", "id": author, "display_name": display_name},
                "created_at": now_ms,
                "payload": {"thread_id": "main", "text": msg},
            }
            events.append(evt)
            target_room["latest_seq"] = next_seq
            target_room["updated_at"] = now_ms
            target_room["revision"] = int(target_room.get("revision") or 1) + 1
            store.save(state)
            return json.dumps({"posted_to_room": rid, "room_name": target_room.get("name", rid), "seq": next_seq, "message": msg})
        update = {
            "channel": raw_target or "war-room",
            "message": msg,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        state.setdefault("team_updates", []).append(update)
        store.save(state)
        return json.dumps({"sent": update})

    if name == "load_skill":
        slug = str(args.get("name", "")).strip().lower()
        skill = next((s for s in state.get("skills", []) if s["name"].lower() == slug), None)
        if not skill:
            return json.dumps({"error": f"Skill '{slug}' not found", "available": [s["name"] for s in state.get("skills", [])]})
        return json.dumps({"name": skill["name"], "version": skill.get("version", 1), "status": skill.get("status", "active"), "content": skill["content"]})

    if name == "propose_skill_update":
        slug = str(args.get("name", "learned-skill")).strip().lower()
        desc = str(args.get("description", "Agent-authored skill"))
        content = str(args.get("content", ""))
        now = _now_ms()
        existing = next((s for s in state.get("skills", []) if s["name"].lower() == slug), None)
        if existing:
            nv = int(existing.get("version", 1)) + 1
            existing["description"] = desc
            existing["content"] = content
            existing["version"] = nv
            existing["status"] = "draft"
            existing["source"] = f"agent:{author}"
            existing["updated_at"] = now
            existing.setdefault("revisions", []).append({"version": nv, "content": content, "description": desc, "source": f"agent:{author}", "ts": now})
        else:
            nv = 1
            state.setdefault("skills", []).append(
                {
                    "name": slug,
                    "category": "ops",
                    "description": desc,
                    "content": content,
                    "version": 1,
                    "status": "draft",
                    "source": f"agent:{author}",
                    "updated_at": now,
                    "revisions": [{"version": 1, "content": content, "description": desc, "source": f"agent:{author}", "ts": now}],
                }
            )
        store.save(state)
        return json.dumps({"staged_draft": slug, "version": nv, "status": "draft"})

    if name == "memory_search":
        q = str(args.get("query", "")).strip()
        hits = search_memories(q, tenant_id=get_active_tenant_id(), profile_name=author, limit=6)
        return json.dumps({"hits": hits})

    if name == "memory_save":
        tier = str(args.get("tier", "lessons"))
        content = str(args.get("content", "")).strip()
        vis = str(args.get("visibility", "org"))
        saved = add_memory_entry(author, tier, content, visibility=vis, tenant_id=get_active_tenant_id())
        return json.dumps({"saved": saved})

    if name == "github_list_repos":
        org = str(args.get("org") or "").strip()
        limit = max(1, min(int(args.get("limit") or 15), 50))
        if org:
            if not _is_valid_gh_segment(org):
                return json.dumps({"error": f"Invalid GitHub org/user name '{org}'"})
            data, err = _github_api_get(
                f"/orgs/{org}/repos",
                {"sort": "updated", "per_page": limit},
                author=author,
                action_label=f"github:repos:{org}",
            )
            if err and '"status_code": 404' in err:
                data, err = _github_api_get(
                    f"/users/{org}/repos",
                    {"sort": "updated", "per_page": limit},
                    author=author,
                    action_label=f"github:repos:{org}",
                )
        else:
            data, err = _github_api_get(
                "/user/repos",
                {"sort": "updated", "per_page": limit, "affiliation": "owner,collaborator,organization_member"},
                author=author,
                action_label="github:repos:self",
            )
        if err:
            return err
        repos = [
            {
                "full_name": r.get("full_name"),
                "private": bool(r.get("private")),
                "description": r.get("description") or "",
                "language": r.get("language") or "",
                "default_branch": r.get("default_branch") or "main",
                "open_issues_count": int(r.get("open_issues_count") or 0),
                "updated_at": r.get("updated_at"),
                "html_url": r.get("html_url"),
            }
            for r in (data or [])[:limit]
            if isinstance(r, dict)
        ]
        return json.dumps({"org": org or "authenticated_user", "count": len(repos), "repos": repos})

    if name == "github_list_pull_requests":
        repo = str(args.get("repo") or "").strip()
        if not _is_valid_gh_repo(repo):
            return json.dumps({"error": "Invalid repo format. Expected 'owner/repo'."})
        state_filter = str(args.get("state") or "open").strip().lower()
        if state_filter not in {"open", "closed", "all"}:
            state_filter = "open"
        limit = max(1, min(int(args.get("limit") or 15), 50))
        data, err = _github_api_get(
            f"/repos/{repo}/pulls",
            {"state": state_filter, "per_page": limit, "sort": "updated", "direction": "desc"},
            author=author,
            action_label=f"github:pulls:{repo}",
        )
        if err:
            return err
        prs = [
            {
                "number": p.get("number"),
                "title": p.get("title"),
                "state": p.get("state"),
                "draft": bool(p.get("draft")),
                "author": (p.get("user") or {}).get("login"),
                "head": (p.get("head") or {}).get("ref"),
                "base": (p.get("base") or {}).get("ref"),
                "updated_at": p.get("updated_at"),
                "html_url": p.get("html_url"),
            }
            for p in (data or [])[:limit]
            if isinstance(p, dict)
        ]
        return json.dumps({"repo": repo, "state": state_filter, "count": len(prs), "pull_requests": prs})

    if name == "github_list_issues":
        repo = str(args.get("repo") or "").strip()
        if not _is_valid_gh_repo(repo):
            return json.dumps({"error": "Invalid repo format. Expected 'owner/repo'."})
        state_filter = str(args.get("state") or "open").strip().lower()
        if state_filter not in {"open", "closed", "all"}:
            state_filter = "open"
        limit = max(1, min(int(args.get("limit") or 15), 50))
        data, err = _github_api_get(
            f"/repos/{repo}/issues",
            {"state": state_filter, "per_page": min(limit + 10, 50), "sort": "updated", "direction": "desc"},
            author=author,
            action_label=f"github:issues:{repo}",
        )
        if err:
            return err
        issues = [
            {
                "number": i.get("number"),
                "title": i.get("title"),
                "state": i.get("state"),
                "author": (i.get("user") or {}).get("login"),
                "labels": [lb.get("name") for lb in (i.get("labels") or []) if isinstance(lb, dict) and lb.get("name")],
                "comments": int(i.get("comments") or 0),
                "updated_at": i.get("updated_at"),
                "html_url": i.get("html_url"),
            }
            for i in (data or [])
            if isinstance(i, dict) and "pull_request" not in i
        ][:limit]
        return json.dumps({"repo": repo, "state": state_filter, "count": len(issues), "issues": issues})

    return json.dumps({"error": f"Unknown tool {name}"})


TOOL_DECLARATIONS = [
    genai_types.Tool(
        function_declarations=[
            genai_types.FunctionDeclaration(
                name="list_cards",
                description="List Kanban cards on the GlassReef Factory board. Optional column filter.",
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={"column": genai_types.Schema(type=genai_types.Type.STRING)},
                ),
            ),
            genai_types.FunctionDeclaration(
                name="create_card",
                description=(
                    "Create a new Kanban card on the active board. Set column='ready' to immediately "
                    "dispatch the assigned specialist agent asynchronously via the durable Kanban worker queue "
                    "(or 'todo'/'backlog' to queue it without running yet)."
                ),
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "title": genai_types.Schema(type=genai_types.Type.STRING),
                        "column": genai_types.Schema(type=genai_types.Type.STRING),
                        "priority": genai_types.Schema(type=genai_types.Type.INTEGER),
                        "assignee": genai_types.Schema(type=genai_types.Type.STRING),
                        "body": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["title"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="move_card",
                description=(
                    "Move an existing Kanban card to triage, todo, ready, review, blocked, or done "
                    "(enforces deterministic transition gates). Moving a card to 'ready' automatically "
                    "dispatches the assigned specialist agent via the durable worker queue, which claims "
                    "the card into 'running' and posts its deliverable before moving it to 'review'."
                ),
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "card_id": genai_types.Schema(type=genai_types.Type.STRING),
                        "to_column": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["card_id", "to_column"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="dispatch_card",
                description=(
                    "Dispatch a Kanban card to its assigned specialist agent via the durable background worker queue "
                    "(moves the card to 'ready' and immediately launches the specialist worker, which transitions it "
                    "to 'running', executes the task, posts evidence/deliverable, and moves it to 'review')."
                ),
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "card_id": genai_types.Schema(type=genai_types.Type.STRING),
                        "assignee": genai_types.Schema(
                            type=genai_types.Type.STRING,
                            description="Optional specialist profile slug to assign before dispatching.",
                        ),
                    },
                    required=["card_id"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="submit_evidence",
                description="Attach build & test evidence to a Kanban card so it can pass the deterministic gate into `review`.",
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "card_id": genai_types.Schema(type=genai_types.Type.STRING),
                        "summary": genai_types.Schema(type=genai_types.Type.STRING),
                        "tests_passed": genai_types.Schema(type=genai_types.Type.INTEGER),
                    },
                    required=["card_id", "summary"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="submit_qa_verdict",
                description="Record an independent QA PASS or FAIL verdict on a Kanban card in `review`.",
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "card_id": genai_types.Schema(type=genai_types.Type.STRING),
                        "verdict": genai_types.Schema(type=genai_types.Type.STRING),
                        "findings": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["card_id", "verdict", "findings"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="comment_card",
                description="Add a status comment to a Kanban card.",
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "card_id": genai_types.Schema(type=genai_types.Type.STRING),
                        "body": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["card_id", "body"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="list_upcoming_events",
                description="List upcoming team calendar events.",
                parameters=genai_types.Schema(type=genai_types.Type.OBJECT, properties={}),
            ),
            genai_types.FunctionDeclaration(
                name="list_available_connectors",
                description=(
                    "Inspect currently connected native OAuth apps and Remote MCP servers, plus the full curated "
                    "GlassReef MCP connector catalog (including unconnected integrations and supported custom MCP auth modes)."
                ),
                parameters=genai_types.Schema(type=genai_types.Type.OBJECT, properties={}),
            ),
            genai_types.FunctionDeclaration(
                name="send_team_update",
                description=(
                    "Post a concise status update or escalation directly into the workspace War Room "
                    "(or another workspace room such as 'daily-retro'). Only use external Slack/Teams channels "
                    "if a dedicated Slack/Teams MCP tool is connected."
                ),
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "room_id": genai_types.Schema(
                            type=genai_types.Type.STRING,
                            description="Target workspace room id (defaults to 'war-room'; e.g. 'war-room' or 'daily-retro').",
                        ),
                        "message": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["message"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="request_human_approval",
                description=(
                    "Request live human approval in the GlassReef UI before executing a risky action "
                    "(e.g. deploying to prod, promoting a card, changing permissions, or creating a cron)."
                ),
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "action": genai_types.Schema(type=genai_types.Type.STRING),
                        "summary": genai_types.Schema(type=genai_types.Type.STRING),
                        "risk_tier": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["action", "summary"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="load_skill",
                description="Progressive Skills Loader: fetch the full SKILL.md runbook for a skill by slug.",
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={"name": genai_types.Schema(type=genai_types.Type.STRING)},
                    required=["name"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="propose_skill_update",
                description="Draft a new SKILL.md or propose a revision to an existing skill (saved as draft for human review).",
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "name": genai_types.Schema(type=genai_types.Type.STRING),
                        "description": genai_types.Schema(type=genai_types.Type.STRING),
                        "content": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["name", "description", "content"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="create_cron_job",
                description="Create a new scheduled cron routine (always triggers a live human consent approval popup first).",
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "name": genai_types.Schema(type=genai_types.Type.STRING),
                        "schedule": genai_types.Schema(type=genai_types.Type.STRING),
                        "prompt": genai_types.Schema(type=genai_types.Type.STRING),
                        "profile": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["name", "schedule", "prompt"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="memory_search",
                description="Hybrid pgvector + full-text search over 3-tier shared memory (facts, logbook, lessons).",
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={"query": genai_types.Schema(type=genai_types.Type.STRING)},
                    required=["query"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="memory_save",
                description="Save a durable fact, logbook note, or principle lesson into 3-tier Postgres memory.",
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "tier": genai_types.Schema(type=genai_types.Type.STRING),
                        "content": genai_types.Schema(type=genai_types.Type.STRING),
                        "visibility": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["tier", "content"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="create_profile",
                description=(
                    "Orchestrator-only governed admin tool: propose and create a new specialist agent profile "
                    "in Neon Postgres (always triggers a live human tool.approval consent popup first)."
                ),
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "name": genai_types.Schema(type=genai_types.Type.STRING),
                        "display_name": genai_types.Schema(type=genai_types.Type.STRING),
                        "description": genai_types.Schema(type=genai_types.Type.STRING),
                        "soul_md": genai_types.Schema(type=genai_types.Type.STRING),
                        "skills": genai_types.Schema(
                            type=genai_types.Type.ARRAY,
                            items=genai_types.Schema(type=genai_types.Type.STRING),
                        ),
                        "model": genai_types.Schema(type=genai_types.Type.STRING),
                    },
                    required=["name", "display_name", "description"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="github_list_repos",
                description=(
                    "Read-only GitHub tool (uses the tenant's connected GitHub OAuth token): list repositories "
                    "for a GitHub org/user (optional `org`) or the authenticated user, sorted by recently updated."
                ),
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "org": genai_types.Schema(type=genai_types.Type.STRING),
                        "limit": genai_types.Schema(type=genai_types.Type.INTEGER),
                    },
                ),
            ),
            genai_types.FunctionDeclaration(
                name="github_list_pull_requests",
                description=(
                    "Read-only GitHub tool (uses the tenant's connected GitHub OAuth token): list pull requests "
                    "for an `owner/repo` (optional `state`: open, closed, all)."
                ),
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "repo": genai_types.Schema(type=genai_types.Type.STRING),
                        "state": genai_types.Schema(type=genai_types.Type.STRING),
                        "limit": genai_types.Schema(type=genai_types.Type.INTEGER),
                    },
                    required=["repo"],
                ),
            ),
            genai_types.FunctionDeclaration(
                name="github_list_issues",
                description=(
                    "Read-only GitHub tool (uses the tenant's connected GitHub OAuth token): list issues "
                    "(excluding PRs) for an `owner/repo` (optional `state`: open, closed, all)."
                ),
                parameters=genai_types.Schema(
                    type=genai_types.Type.OBJECT,
                    properties={
                        "repo": genai_types.Schema(type=genai_types.Type.STRING),
                        "state": genai_types.Schema(type=genai_types.Type.STRING),
                        "limit": genai_types.Schema(type=genai_types.Type.INTEGER),
                    },
                    required=["repo"],
                ),
            ),
        ]
    )
]


# ---------------------------------------------------------------------------
# Per-Profile Tool Governance (Layer 1 Control-Plane Allowlist + Deny Override)
# ---------------------------------------------------------------------------
DEFAULT_PROFILE_TOOL_POLICIES: dict[str, dict[str, list[str]]] = {
    "reef": {
        "allowed_tools": ["*"],
        "denied_tools": [],
    },
    "factory-architect": {
        "allowed_tools": [
            "list_cards", "create_card", "comment_card",
            "load_skill", "propose_skill_update", "memory_search", "memory_save",
            "github_list_repos", "github_list_pull_requests", "github_list_issues",
            "request_human_approval",
        ],
        "denied_tools": ["create_profile", "create_cron_job", "move_card", "submit_evidence", "submit_qa_verdict"],
    },
    "factory-runner": {
        "allowed_tools": [
            "list_cards", "move_card", "submit_evidence", "comment_card",
            "load_skill", "memory_search", "memory_save",
            "github_list_repos", "github_list_pull_requests", "github_list_issues",
            "request_human_approval",
        ],
        "denied_tools": ["create_profile", "create_cron_job", "submit_qa_verdict"],
    },
    "factory-qa": {
        "allowed_tools": [
            "list_cards", "move_card", "submit_qa_verdict", "comment_card",
            "load_skill", "propose_skill_update", "memory_search", "memory_save",
            "github_list_repos", "github_list_pull_requests", "github_list_issues",
            "request_human_approval",
        ],
        "denied_tools": ["create_profile", "create_cron_job", "create_card", "submit_evidence"],
    },
    "rd-scout": {
        "allowed_tools": [
            "list_cards", "create_card", "comment_card",
            "load_skill", "memory_search", "memory_save",
            "github_list_repos", "github_list_pull_requests", "github_list_issues",
        ],
        "denied_tools": ["create_profile", "create_cron_job", "move_card", "submit_evidence", "submit_qa_verdict"],
    },
}


def resolve_profile_tool_policy(profile: dict[str, Any]) -> tuple[list[str], list[str]]:
    name = str(profile.get("name") or "")
    defaults = DEFAULT_PROFILE_TOOL_POLICIES.get(name)
    if defaults is None:
        if profile.get("is_orchestrator"):
            defaults = {"allowed_tools": ["*"], "denied_tools": []}
        else:
            defaults = {
                "allowed_tools": [
                    "list_cards", "comment_card", "load_skill", "memory_search", "memory_save",
                    "github_list_repos", "github_list_pull_requests", "github_list_issues",
                    "request_human_approval",
                ],
                "denied_tools": ["create_profile", "create_cron_job"],
            }
    allowed = list(profile.get("allowed_tools") or defaults["allowed_tools"])
    denied = list(profile.get("denied_tools") if profile.get("denied_tools") is not None else defaults["denied_tools"])
    return allowed, denied


def _pattern_matches(pattern: str, tool_name: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith("*"):
        return tool_name.startswith(pattern[:-1])
    return pattern == tool_name


EXTERNAL_COMMONS_ALLOWED_TOOLS = frozenset({"load_skill", "list_cards", "request_human_approval"})
UNTRUSTED_TOOL_STRIP_SOURCES = frozenset({"external_commons", "peer_webhook", "peer_federation"})


def is_tool_allowed_for_profile(
    profile: dict[str, Any],
    tool_name: str,
    *,
    untrusted_source: str | None = None,
) -> bool:
    # Deterministic untrusted-source containment: external_commons and peer_federation turns cannot access
    # private memory, mutating Kanban/cron/profile tools, or remote MCP connectors (H4).
    if (untrusted_source or "").strip().lower() in UNTRUSTED_TOOL_STRIP_SOURCES:
        if tool_name not in EXTERNAL_COMMONS_ALLOWED_TOOLS:
            return False
    allowed, denied = resolve_profile_tool_policy(profile)
    # Deny always overrides allow
    if any(_pattern_matches(p, tool_name) for p in denied):
        return False
    return any(_pattern_matches(p, tool_name) for p in allowed)


ALWAYS_APPROVAL_TOOLS = frozenset({"request_human_approval", "create_cron_job", "create_profile"})
DEFAULT_APPROVAL_REQUIRED_TOOLS = ["create_cron_job", "create_profile"]
_READ_ONLY_REMOTE_MCP_PREFIXES = (
    "list_",
    "get_",
    "search_",
    "read_",
    "describe_",
    "fetch_",
    "find_",
    "query_",
    "view_",
    "show_",
    "inspect_",
    "check_",
    "lookup_",
    "memory_search",
    "whoami",
)
_READ_ONLY_REMOTE_MCP_EXACT = frozenset({"search", "fetch", "list", "get", "read", "query", "find", "whoami"})
_MAX_CHAT_TOOL_STEPS = 8


def resolve_profile_approval_tools(profile: dict[str, Any]) -> list[str]:
    configured = profile.get("approval_required_tools")
    if isinstance(configured, list):
        return [str(x).strip() for x in configured if str(x).strip()]
    return list(DEFAULT_APPROVAL_REQUIRED_TOOLS)


def _is_mutating_remote_mcp_tool(tool_name: str) -> bool:
    """Return True if a remote MCP tool (`mcp_<server>_<tool>` or `mcp__<server>__<tool>`) is not read-only (R6)."""
    low = (tool_name or "").strip().lower()
    if low.startswith("mcp__"):
        parts = low.split("__", 2)
        server = parts[1] if len(parts) == 3 else ""
        inner = parts[2] if len(parts) == 3 else low
    elif low.startswith("mcp_"):
        parts = low.split("_", 2)
        server = parts[1] if len(parts) == 3 else ""
        inner = parts[2] if len(parts) == 3 else low
    else:
        return False
    # Strip redundant server-name prefix (e.g., `mcp_notion_notion_search` -> `search`).
    if server and inner.startswith(f"{server}_"):
        inner = inner[len(server) + 1 :]
    if inner in _READ_ONLY_REMOTE_MCP_EXACT or inner.startswith(_READ_ONLY_REMOTE_MCP_PREFIXES):
        return False
    return True


def is_tool_approval_required(profile: dict[str, Any], tool_name: str) -> bool:
    configured = profile.get("approval_required_tools")
    required = resolve_profile_approval_tools(profile)
    if any(_pattern_matches(p, tool_name) for p in required):
        return True
    # R6: Unless a profile explicitly overrides approval_required_tools, mutating remote MCP tools require approval.
    if not isinstance(configured, list) and _is_mutating_remote_mcp_tool(tool_name):
        return True
    return False


_JSON_SCHEMA_TYPE_MAP: dict[str, genai_types.Type] = {
    "string": genai_types.Type.STRING,
    "integer": genai_types.Type.INTEGER,
    "number": genai_types.Type.NUMBER,
    "boolean": genai_types.Type.BOOLEAN,
    "object": genai_types.Type.OBJECT,
    "array": genai_types.Type.ARRAY,
}


def _json_schema_to_genai(node: Any, *, depth: int = 0) -> genai_types.Schema:
    """Recursively convert an MCP JSON Schema node to a google-genai Schema."""
    if not isinstance(node, dict) or depth > 8:
        return genai_types.Schema(type=genai_types.Type.STRING)

    nullable = bool(node.get("nullable"))
    effective = node

    # Handle anyOf / oneOf nullable patterns (e.g. [{"type": "array", ...}, {"type": "null"}])
    for union_key in ("anyOf", "oneOf"):
        variants = node.get(union_key)
        if isinstance(variants, list) and variants:
            non_null = [v for v in variants if isinstance(v, dict) and v.get("type") != "null"]
            if len(non_null) < len(variants):
                nullable = True
            if non_null:
                merged = dict(non_null[0])
                if node.get("description") and not merged.get("description"):
                    merged["description"] = node["description"]
                effective = merged
                break

    raw_type = effective.get("type")
    if isinstance(raw_type, list):
        non_null_types = [str(t).lower() for t in raw_type if str(t).lower() != "null"]
        if len(non_null_types) < len(raw_type):
            nullable = True
        type_str = non_null_types[0] if non_null_types else "string"
    elif isinstance(raw_type, str):
        type_str = raw_type.lower()
    elif isinstance(effective.get("properties"), dict):
        type_str = "object"
    elif "items" in effective:
        type_str = "array"
    else:
        type_str = "string"

    gtype = _JSON_SCHEMA_TYPE_MAP.get(type_str, genai_types.Type.STRING)
    kwargs: dict[str, Any] = {"type": gtype}
    desc = effective.get("description") or node.get("description")
    if desc:
        kwargs["description"] = str(desc)
    if nullable:
        kwargs["nullable"] = True

    if gtype == genai_types.Type.OBJECT:
        raw_props = effective.get("properties")
        if isinstance(raw_props, dict) and raw_props:
            props = {
                str(k): _json_schema_to_genai(v, depth=depth + 1)
                for k, v in raw_props.items()
                if isinstance(v, dict)
            }
            kwargs["properties"] = props
            req = [str(r) for r in (effective.get("required") or []) if str(r) in props]
            if req:
                kwargs["required"] = req
    elif gtype == genai_types.Type.ARRAY:
        items_def = effective.get("items")
        kwargs["items"] = (
            _json_schema_to_genai(items_def, depth=depth + 1)
            if isinstance(items_def, dict)
            else genai_types.Schema(type=genai_types.Type.STRING)
        )
    elif gtype == genai_types.Type.STRING:
        enum_vals = effective.get("enum")
        if isinstance(enum_vals, list) and enum_vals:
            kwargs["enum"] = [str(v) for v in enum_vals]

    return genai_types.Schema(**kwargs)


def _remote_mcp_to_declaration(entry: dict[str, Any]) -> genai_types.FunctionDeclaration:
    schema = entry.get("input_schema") or {}
    props: dict[str, genai_types.Schema] = {}
    for pname, pdef in (schema.get("properties") or {}).items():
        if isinstance(pdef, dict):
            props[str(pname)] = _json_schema_to_genai(pdef, depth=1)
    req = [str(r) for r in (schema.get("required") or []) if str(r) in props]
    return genai_types.FunctionDeclaration(
        name=entry["prefixed_name"],
        description=f"[Remote MCP: {entry['server_name']}] {entry['description']}",
        parameters=genai_types.Schema(
            type=genai_types.Type.OBJECT,
            properties=props,
            required=req or None,
        ),
    )


def build_tool_declarations_for_profile(
    profile: dict[str, Any],
    extra_declarations: list[genai_types.FunctionDeclaration] | None = None,
) -> list[genai_types.Tool]:
    base_decls = list(TOOL_DECLARATIONS[0].function_declarations or [])
    if extra_declarations:
        base_decls.extend(extra_declarations)
    filtered = [d for d in base_decls if is_tool_allowed_for_profile(profile, d.name)]
    return [genai_types.Tool(function_declarations=filtered)] if filtered else []


def _contents_to_genai(contents: list[dict[str, Any]]) -> list[genai_types.Content]:
    out: list[genai_types.Content] = []
    for item in contents:
        role = str(item.get("role") or "user")
        parts: list[Any] = []
        for p in item.get("parts") or []:
            if not isinstance(p, dict):
                continue
            try:
                parts.append(genai_types.Part.model_validate(p))
            except Exception:
                if "text" in p:
                    parts.append(genai_types.Part.from_text(text=str(p["text"])))
                elif "function_call" in p:
                    fc = p["function_call"]
                    parts.append(genai_types.Part.from_function_call(name=str(fc["name"]), args=dict(fc.get("args") or {})))
                elif "function_response" in p:
                    fr = p["function_response"]
                    parts.append(genai_types.Part.from_function_response(name=str(fr["name"]), response=dict(fr.get("response") or {})))
        if parts:
            out.append(genai_types.Content(role=role, parts=parts))
    return out


# ---------------------------------------------------------------------------
# 1. Fast 1:1 Chat via Python LangGraph StateGraph (Live Streaming + HITL)
# ---------------------------------------------------------------------------
class ChatGraphState(TypedDict):
    profile_name: str
    model_name: str
    session_id: str
    system_prompt: str
    contents: list[Any]
    pending_calls: list[dict[str, Any]]
    final_text: str
    step_count: int


async def run_fast_langgraph_chat(
    profile_name: str,
    session_id: str,
    user_text: str,
    emit_event: Callable[[str, dict[str, Any]], Awaitable[None]],
    request_approval: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
) -> str:
    state_data = store.load()
    profile = state_data["profiles"].get(profile_name) or state_data["profiles"]["reef"]
    skills_by_name = {s["name"]: s for s in state_data.get("skills", [])}
    skill_lines = [
        f"- **{name}**: {skills_by_name[name]['description']}"
        for name in profile.get("skills", [])
        if name in skills_by_name
    ]
    # Hydrate 3-Tier Memory (pinned facts + top hybrid recall for this user message)
    eff_tenant_mem = get_active_tenant_id()
    facts = await asyncio.to_thread(list_memories, tier="facts", profile_name=profile_name, limit=5, tenant_id=eff_tenant_mem)
    recalled = await asyncio.to_thread(search_memories, user_text, profile_name=profile_name, limit=4, tenant_id=eff_tenant_mem)
    memory_lines = [f"- [fact] {f['content']}" for f in facts]
    seen_ids = {f["id"] for f in facts}
    for r in recalled:
        if r["id"] not in seen_ids:
            memory_lines.append(f"- [{r['tier']}] {r['content']}")
    memory_block = "\n".join(memory_lines) if memory_lines else "- (no memories stored yet)"

    system_prompt = (
        f"{profile['soul']}\n\n"
        f"## Assigned Skills (use `load_skill` for full runbook)\n"
        + ("\n".join(skill_lines) if skill_lines else "- general")
        + f"\n\n## Shared Workspace Memory (3-Tier Postgres + pgvector)\n{memory_block}\n\n"
        "You have live Kanban, Ops, Skills, Cron, 3-Tier Memory, and read-only GitHub (`github_list_repos`, `github_list_pull_requests`, `github_list_issues`) tools. If the user asks for an approval or a risky/production action, "
        "call `request_human_approval` so a live Approve/Deny card pops up in the GlassReef UI."
    )

    # Build recent conversation history (plain JSON-serializable dicts for PostgresSaver)
    sess = state_data["sessions"].get(session_id, {})
    history_contents: list[dict[str, Any]] = []
    for m in sess.get("messages", [])[-10:]:
        role = "user" if m.get("role") == "user" else "model"
        text = str(m.get("content", "")).strip()
        if text:
            history_contents.append({"role": role, "parts": [{"text": text}]})
    if not history_contents or history_contents[-1]["role"] != "user":
        history_contents.append({"role": "user", "parts": [{"text": user_text}]})

    use_openai_compat = is_openai_compatible_enabled()
    client = None if use_openai_compat else _get_genai_client()
    chosen_model = resolve_profile_model(profile)
    eff_tenant_init = get_active_tenant_id()
    remote_tools = await discover_remote_mcp_tools(eff_tenant_init)
    remote_tool_map = {rt["prefixed_name"]: rt for rt in remote_tools}
    remote_decls = [_remote_mcp_to_declaration(rt) for rt in remote_tools]
    profile_tools = build_tool_declarations_for_profile(profile, extra_declarations=remote_decls)

    async def llm_node(gstate: ChatGraphState) -> dict[str, Any]:
        if use_openai_compat:
            async def _on_delta(delta: str) -> None:
                await emit_event("message.delta", {"delta": delta, "text": delta})

            accumulated, fn_calls, model_parts = await stream_openai_compatible_chat(
                model=gstate["model_name"],
                system_prompt=gstate["system_prompt"],
                contents=gstate["contents"],
                profile_tools=profile_tools or None,
                on_text_delta=_on_delta,
                temperature=0.3,
            )
            new_contents = list(gstate["contents"])
            if model_parts:
                new_contents.append({"role": "model", "parts": model_parts})
            return {
                "contents": new_contents,
                "pending_calls": fn_calls,
                "final_text": accumulated or gstate["final_text"],
                "step_count": gstate["step_count"] + 1,
            }

        assert client is not None
        cfg = genai_types.GenerateContentConfig(
            system_instruction=gstate["system_prompt"],
            tools=profile_tools or None,
            temperature=0.3,
        )

        # Stream chunks in a worker thread via queue so WebSocket stays responsive
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def _stream_worker() -> None:
            try:
                stream = client.models.generate_content_stream(
                    model=gstate["model_name"],
                    contents=_contents_to_genai(gstate["contents"]),
                    config=cfg,
                )
                for chunk in stream:
                    loop.call_soon_threadsafe(q.put_nowait, ("chunk", chunk))
                loop.call_soon_threadsafe(q.put_nowait, ("done", None))
            except Exception as exc:
                loop.call_soon_threadsafe(q.put_nowait, ("err", exc))

        worker_task = asyncio.create_task(asyncio.to_thread(_stream_worker))

        accumulated = ""
        fn_calls: list[dict[str, Any]] = []
        model_parts: list[dict[str, Any]] = []

        while True:
            kind, payload = await q.get()
            if kind == "err":
                await worker_task
                raise payload
            if kind == "done":
                break
            chunk = payload
            candidates = getattr(chunk, "candidates", None) or []
            if not candidates:
                continue
            parts = getattr(candidates[0].content, "parts", None) or []
            for p in parts:
                if getattr(p, "text", None) and not getattr(p, "thought", False):
                    accumulated += p.text
                    model_parts.append(p.model_dump(mode="json", exclude_none=True))
                    await emit_event("message.delta", {"delta": p.text, "text": p.text})
                elif getattr(p, "function_call", None):
                    fc = p.function_call
                    fc_args = dict(fc.args or {})
                    model_parts.append(p.model_dump(mode="json", exclude_none=True))
                    fn_calls.append({"name": fc.name, "args": fc_args})
                elif getattr(p, "thought", False) or getattr(p, "thought_signature", None):
                    model_parts.append(p.model_dump(mode="json", exclude_none=True))

        await worker_task

        new_contents = list(gstate["contents"])
        if model_parts:
            new_contents.append({"role": "model", "parts": model_parts})

        return {
            "contents": new_contents,
            "pending_calls": fn_calls,
            "final_text": accumulated or gstate["final_text"],
            "step_count": gstate["step_count"] + 1,
        }

    async def tool_node(gstate: ChatGraphState) -> dict[str, Any]:
        response_parts: list[Any] = []
        for call in gstate["pending_calls"]:
            tool_name = call["name"]
            tool_args = call["args"]
            await emit_event("tool.start", {"tool_name": tool_name, "name": tool_name, "arguments": tool_args})

            if not is_tool_allowed_for_profile(profile, tool_name):
                try:
                    record_audit_event(
                        tenant_id=get_active_tenant_id(),
                        actor_type="agent",
                        actor_id=gstate["profile_name"],
                        event_type="policy.tool.deny",
                        target=tool_name,
                        risk_tier="write",
                        decision="deny",
                        session_id=gstate["session_id"],
                        metadata={"reason": "profile_tool_policy_denied", "profile": gstate["profile_name"]},
                    )
                except Exception:
                    pass
                result_str = json.dumps(
                    {
                        "policy_denied": True,
                        "tool": tool_name,
                        "profile": gstate["profile_name"],
                        "error": f"Tool '{tool_name}' is not permitted by profile '{gstate['profile_name']}' governance policy.",
                    }
                )
            elif tool_name == "request_human_approval":
                # Push REAL interactive tool.approval card to the GlassReef UI and await user click!
                decision = await request_approval(
                    {
                        "tool_name": tool_args.get("action", "approval_required"),
                        "title": tool_args.get("action", "Approval Required"),
                        "description": tool_args.get("summary", "Approve this agent action?"),
                        "risk_tier": tool_args.get("risk_tier", "medium"),
                        "arguments": tool_args,
                    }
                )
                choice = decision.get("decision", "deny")
                # Persist decision record to GCS
                st = store.load()
                st.setdefault("approvals", []).append(
                    {
                        "id": f"APR-{len(st.get('approvals', [])) + 1:03d}",
                        "action": tool_args.get("action"),
                        "summary": tool_args.get("summary"),
                        "risk_tier": tool_args.get("risk_tier", "medium"),
                        "status": "approved" if choice in {"allow_once", "allow_always"} else "denied",
                        "decision": choice,
                        "ts": datetime.now(timezone.utc).isoformat(),
                    }
                )
                store.save(st)
                result_str = json.dumps({"decision": choice, "approved": choice in {"allow_once", "allow_always"}})
            elif tool_name == "create_cron_job":
                # Governed Cron Consent (like GlassReef cronjob_consent.py): always ask human before scheduling!
                decision = await request_approval(
                    {
                        "tool_name": "create_cron_job",
                        "title": f"Create Cron Routine: {tool_args.get('name', 'Routine')}",
                        "description": f"Schedule `{tool_args.get('schedule')}` for `{tool_args.get('profile', gstate['profile_name'])}`: {tool_args.get('prompt')}",
                        "risk_tier": "medium",
                        "arguments": tool_args,
                    }
                )
                choice = decision.get("decision", "deny")
                if choice in {"allow_once", "allow_always"}:
                    st = store.load()
                    job = {
                        "id": f"cron-{secrets.token_hex(4)}",
                        "name": tool_args.get("name", "Agent Routine"),
                        "profile": tool_args.get("profile") or gstate["profile_name"],
                        "schedule": tool_args.get("schedule", "0 9 * * 1-5"),
                        "prompt": tool_args.get("prompt", ""),
                        "paused": False,
                        "last_run_at": None,
                        "last_status": "idle",
                    }
                    st.setdefault("cron_jobs", []).append(job)
                    store.save(st)
                    result_str = json.dumps({"approved": True, "created_job": job})
                else:
                    result_str = json.dumps({"approved": False, "error": "User denied cron creation"})
            elif tool_name == "create_profile":
                st_check = store.load()
                caller_prof = st_check.get("profiles", {}).get(gstate["profile_name"], {})
                is_orch = bool(caller_prof.get("is_orchestrator", gstate["profile_name"] == "reef"))
                if not is_orch:
                    result_str = json.dumps(
                        {
                            "permission_denied": True,
                            "error": f"Profile '{gstate['profile_name']}' is not an orchestrator and cannot create new agent profiles.",
                        }
                    )
                else:
                    slug = str(tool_args.get("name", "specialist")).strip().lower().replace(" ", "-")
                    disp = str(tool_args.get("display_name") or slug.title())
                    desc = str(tool_args.get("description") or "Specialist agent")
                    skills = list(tool_args.get("skills") or ["kanban-dispatch"])
                    model = str(tool_args.get("model") or FAST_MODEL)
                    soul_md = str(
                        tool_args.get("soul_md")
                        or f"# {disp}\n\nYou are {disp}: {desc}\n\n## Operating Rules\n- Stay strictly within your domain boundary and use connected MCP tools.\n"
                    )
                    decision = await request_approval(
                        {
                            "tool_name": "create_profile",
                            "title": f"Create Agent Profile: {disp} ({slug})",
                            "description": f"Role: {desc} | Model: {model} | Skills: {', '.join(skills)}",
                            "risk_tier": "medium",
                            "arguments": {"name": slug, "display_name": disp, "model": model, "skills": skills},
                        }
                    )
                    choice = decision.get("decision", "deny")
                    if choice in {"allow_once", "allow_always"}:
                        st = store.load()
                        new_prof = {
                            "name": slug,
                            "display_name": disp,
                            "active": False,
                            "is_orchestrator": False,
                            "model": model,
                            "provider": "langgraph-gemini",
                            "description": desc,
                            "skills": skills,
                            "soul": soul_md,
                        }
                        st.setdefault("profiles", {})[slug] = new_prof
                        store.save(st)
                        result_str = json.dumps({"approved": True, "created_profile": {"name": slug, "display_name": disp, "model": model, "skills": skills}})
                    else:
                        result_str = json.dumps({"approved": False, "error": "User denied agent profile creation"})
            else:
                approval_denied = False
                if tool_name not in ALWAYS_APPROVAL_TOOLS and is_tool_approval_required(profile, tool_name):
                    decision = await request_approval(
                        {
                            "tool_name": tool_name,
                            "title": f"Approve Tool Execution: {tool_name}",
                            "description": f"Profile `{gstate['profile_name']}` requested `{tool_name}` with args: {json.dumps(tool_args)[:400]}",
                            "risk_tier": "write",
                            "arguments": tool_args,
                        }
                    )
                    choice = str(decision.get("decision", "deny")).lower()
                    if choice not in {"allow_once", "allow_always", "approve", "approved"}:
                        approval_denied = True
                        result_str = json.dumps(
                            {
                                "approval_required": True,
                                "approved": False,
                                "queued_durable_approval": bool(decision.get("queued_durable_approval")),
                                "tool": tool_name,
                                "error": f"Tool '{tool_name}' requires human approval before execution (decision={choice}).",
                            }
                        )
                if approval_denied:
                    pass
                elif tool_name in remote_tool_map:
                    rt = remote_tool_map[tool_name]
                    result_str = await call_remote_mcp_tool(
                        tenant_id=get_active_tenant_id(),
                        server_name=rt["server_name"],
                        server_url=rt["server_url"],
                        tool_name=rt["tool_name"],
                        arguments=tool_args,
                        author=gstate["profile_name"],
                    )
                else:
                    result_str = await asyncio.to_thread(_exec_kanban_tool, tool_name, tool_args, gstate["profile_name"])
                    if _kanban_dispatch_callback is not None and tool_name in ("create_card", "move_card", "dispatch_card"):
                        try:
                            parsed_res = json.loads(result_str)
                            req = parsed_res.pop("_dispatch", None) if isinstance(parsed_res, dict) else None
                            if isinstance(req, dict):
                                disp = await _kanban_dispatch_callback(
                                    tenant_id=get_active_tenant_id(),
                                    board_slug=str(req.get("board_slug") or "glassreef"),
                                    task_id=str(req.get("task_id") or ""),
                                    assignee=req.get("assignee"),
                                    sponsor_sub=get_active_sponsor_sub(),
                                )
                                parsed_res["dispatched"] = bool(disp.get("dispatched"))
                                parsed_res["dispatch_job_id"] = disp.get("dispatch_job_id")
                                parsed_res["assigned_profile"] = disp.get("assigned_profile")
                                result_str = json.dumps(parsed_res)
                        except Exception as exc:
                            print(f"[kanban-dispatch] agent tool hook error: {exc}", flush=True)

            await emit_event("tool.complete", {"tool_name": tool_name, "name": tool_name, "result": result_str[:500]})
            response_parts.append(
                {"function_response": {"name": tool_name, "response": {"result": result_str}}}
            )

        new_contents = list(gstate["contents"]) + [{"role": "user", "parts": response_parts}]
        return {"contents": new_contents, "pending_calls": []}

    async def synthesize_node(gstate: ChatGraphState) -> dict[str, Any]:
        """Force a final tool-free answer if max tool steps were reached with no text yet."""
        synth_contents = list(gstate["contents"])
        if gstate["pending_calls"]:
            limit_parts = [
                {
                    "function_response": {
                        "name": c["name"],
                        "response": {
                            "result": (
                                "Tool call limit reached for this turn. "
                                "Do not call any more tools; summarize what you have gathered so far and answer the user directly."
                            )
                        },
                    }
                }
                for c in gstate["pending_calls"]
            ]
            synth_contents.append({"role": "user", "parts": limit_parts})
        else:
            synth_contents.append(
                {
                    "role": "user",
                    "parts": [{"text": "Please provide a clear final answer summarizing what you found."}],
                }
            )

        if use_openai_compat:
            async def _on_delta(delta: str) -> None:
                await emit_event("message.delta", {"delta": delta, "text": delta})

            accumulated, _, model_parts = await stream_openai_compatible_chat(
                model=gstate["model_name"],
                system_prompt=gstate["system_prompt"],
                contents=synth_contents,
                profile_tools=None,
                on_text_delta=_on_delta,
                temperature=0.3,
            )
            if model_parts:
                synth_contents.append({"role": "model", "parts": model_parts})
            return {
                "contents": synth_contents,
                "pending_calls": [],
                "final_text": accumulated or gstate["final_text"],
                "step_count": gstate["step_count"] + 1,
            }

        assert client is not None
        cfg = genai_types.GenerateContentConfig(
            system_instruction=gstate["system_prompt"],
            tools=None,
            temperature=0.3,
        )
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

        def _synth_worker() -> None:
            try:
                stream = client.models.generate_content_stream(
                    model=gstate["model_name"],
                    contents=_contents_to_genai(synth_contents),
                    config=cfg,
                )
                for chunk in stream:
                    loop.call_soon_threadsafe(q.put_nowait, ("chunk", chunk))
                loop.call_soon_threadsafe(q.put_nowait, ("done", None))
            except Exception as exc:
                loop.call_soon_threadsafe(q.put_nowait, ("err", exc))

        worker_task = asyncio.create_task(asyncio.to_thread(_synth_worker))
        accumulated = ""
        model_parts: list[dict[str, Any]] = []
        while True:
            kind, payload = await q.get()
            if kind == "err":
                await worker_task
                raise payload
            if kind == "done":
                break
            candidates = getattr(payload, "candidates", None) or []
            if not candidates:
                continue
            parts = getattr(candidates[0].content, "parts", None) or []
            for p in parts:
                if getattr(p, "text", None) and not getattr(p, "thought", False):
                    accumulated += p.text
                    model_parts.append(p.model_dump(mode="json", exclude_none=True))
                    await emit_event("message.delta", {"delta": p.text, "text": p.text})
        await worker_task
        if model_parts:
            synth_contents.append({"role": "model", "parts": model_parts})
        return {
            "contents": synth_contents,
            "pending_calls": [],
            "final_text": accumulated or gstate["final_text"],
            "step_count": gstate["step_count"] + 1,
        }

    def should_continue(gstate: ChatGraphState) -> str:
        if gstate["pending_calls"] and gstate["step_count"] < _MAX_CHAT_TOOL_STEPS:
            return "tools"
        if not (gstate.get("final_text") or "").strip():
            return "synthesize"
        return END

    graph = StateGraph(ChatGraphState)
    graph.add_node("llm", llm_node)
    graph.add_node("tools", tool_node)
    graph.add_node("synthesize", synthesize_node)
    graph.add_edge(START, "llm")
    graph.add_conditional_edges("llm", should_continue, {"tools": "tools", "synthesize": "synthesize", END: END})
    graph.add_edge("tools", "llm")
    graph.add_edge("synthesize", END)

    eff_tenant = get_active_tenant_id()
    thread_id = make_thread_id(eff_tenant, session_id)
    async with open_async_checkpointer() as checkpointer:
        compiled = graph.compile(checkpointer=checkpointer)
        result = await compiled.ainvoke(
            {
                "profile_name": profile_name,
                "model_name": chosen_model,
                "session_id": session_id,
                "system_prompt": system_prompt,
                "contents": history_contents,
                "pending_calls": [],
                "final_text": "",
                "step_count": 0,
            },
            config={"configurable": {"thread_id": thread_id}},
        )
    reply_text = result["final_text"] or "(Completed)"

    fresh = store.load()
    s = fresh["sessions"].setdefault(
        session_id,
        {"id": session_id, "profile": profile_name, "title": f"{profile_name} Chat", "created_at": _now_ms(), "updated_at": _now_ms(), "messages": []},
    )
    s["updated_at"] = _now_ms()
    s["messages"].append({"id": f"msg-asst-{_now_ms()}", "role": "assistant", "content": reply_text, "created_at": _now_ms()})
    fresh["usage"]["total_turns"] = fresh["usage"].get("total_turns", 0) + 1
    store.save(fresh)
    return reply_text


# ---------------------------------------------------------------------------
# 2. Multi-Agent Group Room Supervisor via Python LangGraph StateGraph
# ---------------------------------------------------------------------------
class RoomGraphState(TypedDict):
    room_id: str
    user_text: str
    speakers: list[str]
    speaker_idx: int
    transcript_summary: list[str]


async def run_room_supervisor_graph(
    room_id: str,
    user_text: str,
    on_room_updated: Callable[[str], Awaitable[None]],
) -> None:
    client = _get_genai_client()

    async def route_speakers(rstate: RoomGraphState) -> dict[str, Any]:
        st = store.load()
        room = next((r for r in st.get("rooms", []) if r["room_id"] == rstate["room_id"]), None)
        members = [m.get("profile") for m in (room.get("members", []) if room else []) if m.get("profile")]
        if not members:
            members = ["reef", "factory-architect", "factory-qa"]

        lower = rstate["user_text"].lower()
        mentioned: list[str] = []
        alias_map = {
            "reef": "reef",
            "architect": "factory-architect",
            "runner": "factory-runner",
            "qa": "factory-qa",
            "scout": "rd-scout",
        }
        for alias, prof in alias_map.items():
            if f"@{alias}" in lower or alias in lower.split():
                if prof in members and prof not in mentioned:
                    mentioned.append(prof)

        if mentioned:
            speakers = mentioned[:3]
        else:
            # Default War Room choreography: GlassReef frames -> Architect specs -> QA checks
            preferred = [p for p in ("reef", "factory-architect", "factory-qa") if p in members]
            speakers = preferred[:3] if preferred else members[:2]

        return {"speakers": speakers, "speaker_idx": 0, "transcript_summary": []}

    async def speaker_turn(rstate: RoomGraphState) -> dict[str, Any]:
        prof_name = rstate["speakers"][rstate["speaker_idx"]]
        st = store.load()
        prof = st["profiles"].get(prof_name) or st["profiles"]["reef"]
        board = st["boards"].get("glassreef") or next(iter(st["boards"].values()))
        board_summary = ", ".join(f"{t['id']} ({t['status']}, {t['assignee']})" for t in board["tasks"][:8])

        prior_replies = "\n".join(rstate["transcript_summary"])
        prompt = (
            f"Room: Factory War Room\n"
            f"Current Kanban Board: {board_summary}\n"
            f"User message: {rstate['user_text']}\n"
            + (f"\nTeammate replies so far:\n{prior_replies}\n" if prior_replies else "")
            + f"\nReply as {prof['display_name']} in 2-4 crisp sentences strictly within your lane boundary. Do not repeat teammates."
        )

        resp = await asyncio.to_thread(
            client.models.generate_content,
            model=FAST_MODEL,
            contents=prompt,
            config=genai_types.GenerateContentConfig(system_instruction=prof["soul"], temperature=0.4),
        )
        reply_text = (resp.text or "").strip() or f"{prof['display_name']} acknowledged."

        # Append RoomEventDto to GCS
        fresh = store.load()
        events = fresh.setdefault("room_events", {}).setdefault(rstate["room_id"], [])
        next_seq = (events[-1]["seq"] if events else 0) + 1
        now = _now_ms()
        events.append(
            {
                "room_id": rstate["room_id"],
                "seq": next_seq,
                "event_id": f"evt-{secrets.token_hex(4)}",
                "kind": "member_message",
                "actor": {
                    "kind": "member",
                    "id": prof_name,
                    "profile": prof_name,
                    "display_name": prof["display_name"],
                },
                "payload": {"thread_id": "main", "text": reply_text},
                "created_at": now,
            }
        )
        for r in fresh.get("rooms", []):
            if r["room_id"] == rstate["room_id"]:
                r["latest_seq"] = next_seq
                r["updated_at"] = now
        store.save(fresh)

        await on_room_updated(rstate["room_id"])
        return {
            "speaker_idx": rstate["speaker_idx"] + 1,
            "transcript_summary": rstate["transcript_summary"] + [f"{prof['display_name']}: {reply_text}"],
        }

    def has_more_speakers(rstate: RoomGraphState) -> str:
        if rstate["speaker_idx"] < len(rstate["speakers"]):
            return "speak"
        return END

    graph = StateGraph(RoomGraphState)
    graph.add_node("route", route_speakers)
    graph.add_node("speak", speaker_turn)
    graph.add_edge(START, "route")
    graph.add_conditional_edges("route", has_more_speakers, {"speak": "speak", END: END})
    graph.add_conditional_edges("speak", has_more_speakers, {"speak": "speak", END: END})
    compiled = graph.compile()

    await compiled.ainvoke(
        {
            "room_id": room_id,
            "user_text": user_text,
            "speakers": [],
            "speaker_idx": 0,
            "transcript_summary": [],
        }
    )


# ---------------------------------------------------------------------------
# 3. Sandboxed Execution Path via Google Managed Agents (antigravity-preview)
# ---------------------------------------------------------------------------
async def run_managed_agent_turn(
    profile_name: str,
    session_id: str,
    user_text: str,
    base_url: str,
    mcp_token: str,
    emit_event: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
) -> str:
    state = store.load()
    profile = state["profiles"].get(profile_name) or state["profiles"]["reef"]
    session = state["sessions"].get(session_id)
    prev_id = session.get("previous_interaction_id") if session else None
    env_id = session.get("environment_id") if session else None

    if emit_event:
        await emit_event("tool.start", {"tool_name": "managed_agent_sandbox", "name": "managed_agent_sandbox", "arguments": {"agent": MANAGED_AGENT_ID}})

    tools: list[dict[str, Any]] = []
    if base_url.startswith("https://"):
        from auth import mint_mcp_tenant_token

        scoped_mcp_token = mint_mcp_tenant_token(
            tenant_id=get_active_tenant_id(),
            actor=profile_name,
        )
        headers = {"Authorization": f"Bearer {scoped_mcp_token}"}
        tools = [
            {
                "type": "mcp_server",
                "name": "reef_kanban",
                "url": f"{base_url}/kanban/mcp",
                "headers": headers,
                "allowed_tools": [{"mode": "auto", "tools": ["list_cards", "create_card", "move_card", "comment_card"]}],
            },
            {
                "type": "mcp_server",
                "name": "reef_ops",
                "url": f"{base_url}/ops/mcp",
                "headers": headers,
                "allowed_tools": [{"mode": "auto", "tools": ["list_upcoming_events", "request_human_approval", "send_team_update"]}],
            },
        ]

    client = _get_genai_client(api_version="v1beta")
    skills_by_name = {s["name"]: s for s in state.get("skills", [])}
    profile_skill_names = profile.get("skills") or list(skills_by_name.keys())[:2]

    kwargs: dict[str, Any] = {"agent": MANAGED_AGENT_ID, "input": user_text}
    if tools:
        kwargs["tools"] = tools

    if prev_id and env_id:
        kwargs["previous_interaction_id"] = prev_id
        kwargs["environment"] = env_id
    else:
        sources = [{"type": "inline", "target": ".agents/AGENTS.md", "content": profile["soul"]}]
        for skill_name in profile_skill_names:
            skill_obj = skills_by_name.get(skill_name)
            if skill_obj and skill_obj.get("content"):
                sources.append({"type": "inline", "target": f".agents/skills/{skill_name}/SKILL.md", "content": skill_obj["content"]})
        kwargs["environment"] = {"type": "remote", "sources": sources}

    resp = await asyncio.to_thread(client.interactions.create, **kwargs)
    reply_text = resp.output_text or "(No output returned)"

    if emit_event:
        await emit_event("tool.complete", {"tool_name": "managed_agent_sandbox", "name": "managed_agent_sandbox", "result": f"Sandbox {resp.environment_id or env_id} completed"})
        await emit_event("message.delta", {"delta": reply_text, "text": reply_text})

    fresh = store.load()
    sess = fresh["sessions"].setdefault(
        session_id,
        {"id": session_id, "profile": profile_name, "title": f"{profile_name} Chat", "created_at": _now_ms(), "updated_at": _now_ms(), "messages": []},
    )
    sess["previous_interaction_id"] = resp.id
    sess["environment_id"] = resp.environment_id or env_id
    sess["updated_at"] = _now_ms()
    sess["messages"].append({"id": f"msg-asst-{_now_ms()}", "role": "assistant", "content": reply_text, "created_at": _now_ms()})
    fresh["usage"]["total_turns"] = fresh["usage"].get("total_turns", 0) + 1
    store.save(fresh)
    return reply_text


# ---------------------------------------------------------------------------
# 4. Durable Async HITL Graph (LangGraph interrupt() + PostgresSaver Resume)
# ---------------------------------------------------------------------------
class DurableHitlState(TypedDict):
    approval_id: str
    tenant_id: str
    profile_name: str
    tool_name: str
    arguments: dict[str, Any]
    summary: str
    risk_tier: str
    decision: str
    decided_by: str
    execution_result: dict[str, Any]


def _build_durable_hitl_graph() -> StateGraph:
    def pause_for_human(state: DurableHitlState) -> dict[str, Any]:
        human_reply = interrupt(
            {
                "approval_id": state["approval_id"],
                "profile": state["profile_name"],
                "tool_name": state["tool_name"],
                "arguments": state["arguments"],
                "summary": state["summary"],
                "risk_tier": state["risk_tier"],
            }
        )
        if isinstance(human_reply, dict):
            decision = str(human_reply.get("decision") or "deny")
            decided_by = str(human_reply.get("decided_by") or "operator")
        else:
            decision = str(human_reply or "deny")
            decided_by = "operator"
        return {"decision": decision, "decided_by": decided_by}

    async def execute_after_decision(state: DurableHitlState) -> dict[str, Any]:
        choice = state.get("decision", "deny")
        approved = choice in {"allow_once", "allow_always", "approve", "approved"}
        tool_name = state["tool_name"]
        tool_args = dict(state.get("arguments") or {})
        author = state.get("profile_name") or "reef"

        if not approved:
            exec_res: dict[str, Any] = {"approved": False, "decision": choice, "tool_name": tool_name}
        elif tool_name == "create_cron_job":
            st = store.load()
            job = {
                "id": f"cron-{secrets.token_hex(4)}",
                "name": tool_args.get("name", "Agent Routine"),
                "profile": tool_args.get("profile") or author,
                "schedule": tool_args.get("schedule", "0 9 * * 1-5"),
                "prompt": tool_args.get("prompt", ""),
                "paused": False,
                "last_run_at": None,
                "last_status": "idle",
            }
            st.setdefault("cron_jobs", []).append(job)
            store.save(st)
            exec_res = {"approved": True, "decision": choice, "created_job": job}
        elif tool_name == "create_profile":
            st = store.load()
            slug = str(tool_args.get("name", "specialist")).strip().lower().replace(" ", "-")
            disp = str(tool_args.get("display_name") or slug.title())
            desc = str(tool_args.get("description") or "Specialist agent")
            skills = list(tool_args.get("skills") or ["kanban-dispatch"])
            model = str(tool_args.get("model") or FAST_MODEL)
            soul_md = str(tool_args.get("soul_md") or f"# {disp}\n\nYou are {disp}: {desc}\n")
            new_prof = {
                "name": slug,
                "display_name": disp,
                "active": False,
                "is_orchestrator": False,
                "model": model,
                "provider": "langgraph-gemini",
                "description": desc,
                "skills": skills,
                "soul": soul_md,
            }
            st.setdefault("profiles", {})[slug] = new_prof
            store.save(st)
            exec_res = {"approved": True, "decision": choice, "created_profile": {"name": slug, "display_name": disp}}
        elif tool_name.startswith("mcp_"):
            remote_tools = await discover_remote_mcp_tools(state["tenant_id"])
            rt = next((t for t in remote_tools if t.get("prefixed_name") == tool_name), None)
            if rt is None:
                exec_res = {"approved": True, "decision": choice, "error": f"remote_mcp_tool_not_found:{tool_name}"}
            else:
                raw_res = await call_remote_mcp_tool(
                    tenant_id=state["tenant_id"],
                    server_name=rt["server_name"],
                    server_url=rt["server_url"],
                    tool_name=rt["tool_name"],
                    arguments=tool_args,
                    author=author,
                )
                try:
                    parsed = json.loads(raw_res)
                except Exception:
                    parsed = {"raw": raw_res}
                exec_res = {"approved": True, "decision": choice, "tool_output": parsed}
        else:
            raw_res = await asyncio.to_thread(_exec_kanban_tool, tool_name, tool_args, author)
            try:
                parsed = json.loads(raw_res)
            except Exception:
                parsed = {"raw": raw_res}
            exec_res = {"approved": True, "decision": choice, "tool_output": parsed}

        try:
            record_audit_event(
                tenant_id=state["tenant_id"],
                actor_type="human",
                actor_id=state.get("decided_by") or "operator",
                event_type="hitl.approval.resumed",
                target=f"{state['approval_id']}:{tool_name}",
                risk_tier=state.get("risk_tier") or "medium",
                decision="allow" if approved else "deny",
                metadata={
                    "approval_id": state["approval_id"],
                    "profile": author,
                    "tool_name": tool_name,
                    "decision": choice,
                },
            )
        except Exception:
            pass
        return {"execution_result": exec_res}

    graph = StateGraph(DurableHitlState)
    graph.add_node("pause_for_human", pause_for_human)
    graph.add_node("execute_after_decision", execute_after_decision)
    graph.add_edge(START, "pause_for_human")
    graph.add_edge("pause_for_human", "execute_after_decision")
    graph.add_edge("execute_after_decision", END)
    return graph


async def start_durable_approval_graph(
    *,
    profile_name: str,
    tool_name: str,
    arguments: dict[str, Any],
    summary: str,
    risk_tier: str = "medium",
    approval_id: str | None = None,
    card_id: str | None = None,
    board_slug: str | None = None,
) -> dict[str, Any]:
    """Pause an approval-gated tool call in Neon Postgres via LangGraph interrupt()."""
    eff_tenant = get_active_tenant_id()
    st = store.load()
    aid = approval_id or f"APR-{len(st.get('approvals', [])) + 1:03d}-{secrets.token_hex(2)}"
    thread_id = make_thread_id(eff_tenant, f"hitl-{aid}")

    graph = _build_durable_hitl_graph()
    async with open_async_checkpointer() as checkpointer:
        compiled = graph.compile(checkpointer=checkpointer)
        await compiled.ainvoke(
            {
                "approval_id": aid,
                "tenant_id": eff_tenant,
                "profile_name": profile_name,
                "tool_name": tool_name,
                "arguments": dict(arguments or {}),
                "summary": summary,
                "risk_tier": risk_tier,
                "decision": "",
                "decided_by": "",
                "execution_result": {},
            },
            config={"configurable": {"thread_id": thread_id}},
        )

    record = {
        "id": aid,
        "thread_id": thread_id,
        "profile": profile_name,
        "action": tool_name,
        "tool_name": tool_name,
        "arguments": dict(arguments or {}),
        "summary": summary,
        "risk_tier": risk_tier,
        "status": "pending",
        "decision": None,
        "checkpoint_resumable": True,
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    if card_id:
        record["card_id"] = card_id
    if board_slug:
        record["board_slug"] = board_slug
    st.setdefault("approvals", []).append(record)
    store.save(st)
    return {"ok": True, "status": "interrupted", "approval": record}


async def resume_durable_approval_graph(
    approval_id: str,
    decision: str,
    decided_by: str = "operator",
) -> dict[str, Any]:
    """Resume a Postgres-checkpointed HITL approval graph across reloads or restarts."""
    eff_tenant = get_active_tenant_id()
    st = store.load()
    approval = next((a for a in st.get("approvals", []) if a.get("id") == approval_id), None)
    if not approval:
        return {"ok": False, "error": "approval_not_found"}

    thread_id = str(approval.get("thread_id") or "")
    if not thread_id or not verify_thread_belongs_to_tenant(thread_id, eff_tenant):
        return {"ok": False, "error": "approval_thread_forbidden"}

    graph = _build_durable_hitl_graph()
    async with open_async_checkpointer() as checkpointer:
        compiled = graph.compile(checkpointer=checkpointer)
        resumed = await compiled.ainvoke(
            Command(resume={"decision": decision, "decided_by": decided_by}),
            config={"configurable": {"thread_id": thread_id}},
        )

    approved = decision in {"allow_once", "allow_always", "approve", "approved"}
    # Reload state in case execute_after_decision mutated cron_jobs/profiles/board
    fresh = store.load()
    for a in fresh.get("approvals", []):
        if a.get("id") == approval_id:
            a["status"] = "approved" if approved else "denied"
            a["decision"] = decision
            a["decided_by"] = decided_by
            a["decided_at"] = datetime.now(timezone.utc).isoformat()
            a["execution_result"] = resumed.get("execution_result") or {}
            break
    store.save(fresh)
    return {
        "ok": True,
        "approval_id": approval_id,
        "thread_id": thread_id,
        "status": "approved" if approved else "denied",
        "decision": decision,
        "profile": approval.get("profile") or "reef",
        "card_id": approval.get("card_id"),
        "board_slug": approval.get("board_slug"),
        "execution_result": resumed.get("execution_result") or {},
    }
