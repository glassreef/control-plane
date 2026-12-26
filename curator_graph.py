"""Python LangGraph Self-Review Curator `StateGraph`.

Replicates GlassReef's periodic session self-review and auto-skill creation/updating:
1. `collect_delta` ($0 pre-LLM filter): gathers recent 1:1 chat messages, War Room
   events, and Kanban comments since the last curator run. Exits at $0 if empty.
2. `distill_proposal`: uses Gemini (`gemini-4-neon`) with structured JSON output
   to propose a new `SKILL.md` runbook or patch an existing skill based on observed
   patterns/friction.
3. `lint_and_guard`: validates YAML frontmatter, slug hygiene, and blocks any
   accidental secret/token leaks (`AIza`, `sk-`, `ghp_`, `Bearer `).
4. `stage_or_publish`: writes a versioned revision (`draft` by default, or `active`
   if `auto_publish=True`), records curator telemetry, and posts a diff summary.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any, TypedDict

from google import genai
from google.genai import types as genai_types
from langgraph.graph import END, START, StateGraph

from db import add_memory_entry
from state_store import get_active_tenant_id, store

CURATOR_MODEL = os.getenv("GLASSREEF_FAST_MODEL", "gemini-4-neon")

SECRET_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9\-_\.]{16,}", re.IGNORECASE),
]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", name.strip().lower()).strip("-")
    return slug[:48] or "learned-skill"


def _get_genai_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    return genai.Client(api_key=api_key)


class CuratorState(TypedDict):
    force: bool
    focus: str
    transcript_digest: str
    message_count: int
    existing_skills: list[str]
    proposal: dict[str, Any] | None
    lint_errors: list[str]
    outcome: dict[str, Any]


async def run_curator_graph(force: bool = False, focus: str = "") -> dict[str, Any]:
    client = _get_genai_client()

    async def collect_delta(cstate: CuratorState) -> dict[str, Any]:
        st = store.load()
        lines: list[str] = []
        total_msgs = 0

        for sess in st.get("sessions", {}).values():
            msgs = sess.get("messages", [])
            total_msgs += len(msgs)
            for m in msgs[-8:]:
                lines.append(f"[Chat:{sess.get('profile','reef')}] {m.get('role')}: {str(m.get('content',''))[:280]}")

        for rid, evts in st.get("room_events", {}).items():
            total_msgs += len(evts)
            for e in evts[-8:]:
                actor = (e.get("actor") or {}).get("display_name", "Member")
                txt = (e.get("payload") or {}).get("text", "")
                lines.append(f"[Room:{rid}] {actor}: {str(txt)[:280]}")

        for b in st.get("boards", {}).values():
            for t in b.get("tasks", []):
                for c in t.get("comments", [])[-3:]:
                    total_msgs += 1
                    lines.append(f"[Kanban:{t['id']}] {c.get('author')}: {str(c.get('body',''))[:200]}")

        last_count = st.get("curator", {}).get("last_curated_message_count", 0)
        if not cstate["force"] and total_msgs <= last_count:
            return {
                "transcript_digest": "",
                "message_count": total_msgs,
                "existing_skills": [s["name"] for s in st.get("skills", [])],
                "outcome": {"status": "skipped_no_delta", "summary": "No new session activity since last review ($0 LLM cost)."},
            }

        return {
            "transcript_digest": "\n".join(lines[-30:]),
            "message_count": total_msgs,
            "existing_skills": [s["name"] for s in st.get("skills", [])],
        }

    def has_delta(cstate: CuratorState) -> str:
        if not cstate.get("transcript_digest"):
            return END
        return "distill"

    async def distill_proposal(cstate: CuratorState) -> dict[str, Any]:
        focus_line = f"\nUser /refine focus: {cstate['focus']}\n" if cstate.get("focus") else ""
        prompt = (
            "You are the GlassReef Self-Review Curator.\n"
            "Analyze the recent chat sessions, War Room discussions, and Kanban comments below.\n"
            "Identify ONE concrete, reusable operational pattern, guardrail, or release-readiness checklist "
            "that should be captured as a new or updated SKILL.md runbook, PLUS one concise principle-level memory lesson.\n"
            f"{focus_line}\n"
            f"Existing skills: {', '.join(cstate['existing_skills'])}\n\n"
            f"Recent transcripts:\n{cstate['transcript_digest']}\n\n"
            "Return STRICT JSON with keys:\n"
            "- action: 'create' or 'update'\n"
            "- name: lowercase-kebab-case skill slug\n"
            "- category: short category (e.g. 'ops', 'qa', 'release', 'governance')\n"
            "- description: 1-sentence description\n"
            "- rationale: 1-sentence explanation of what pattern in the transcripts motivated this skill\n"
            "- memory_lesson: 1-sentence durable lesson to store in 3-tier Postgres memory (tier='lessons')\n"
            "- target_profiles: list of profile slugs (from: reef, factory-architect, factory-runner, factory-qa, rd-scout)\n"
            "- content: full SKILL.md markdown starting with YAML frontmatter (---\\nname: ...\\ndescription: ...\\n---) and 3-5 crisp numbered steps."
        )
        resp = await asyncio.to_thread(
            client.models.generate_content,
            model=CURATOR_MODEL,
            contents=prompt,
            config=genai_types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.2,
            ),
        )
        raw = (resp.text or "{}").strip()
        try:
            proposal = json.loads(raw)
        except json.JSONDecodeError:
            proposal = None
        return {"proposal": proposal}

    async def lint_and_guard(cstate: CuratorState) -> dict[str, Any]:
        prop = cstate.get("proposal")
        errors: list[str] = []
        if not isinstance(prop, dict):
            return {"lint_errors": ["Curator did not return a valid JSON proposal."]}

        content = str(prop.get("content", ""))
        name = _slugify(str(prop.get("name", "")))
        prop["name"] = name

        if not content.startswith("---"):
            errors.append("SKILL.md must start with YAML frontmatter (---).")
        if len(content) < 60:
            errors.append("SKILL.md content is too short.")
        for pat in SECRET_PATTERNS:
            if pat.search(content):
                errors.append(f"Blocked potential secret/credential pattern: {pat.pattern}")

        return {"proposal": prop, "lint_errors": errors}

    async def stage_or_publish(cstate: CuratorState) -> dict[str, Any]:
        st = store.load()
        now = _now_ms()
        curator = st.setdefault("curator", {"paused": False, "auto_publish": False, "runs": []})

        if cstate.get("lint_errors"):
            outcome = {"status": "rejected_lint", "errors": cstate["lint_errors"]}
            curator["last_run_at"] = now
            curator["last_status"] = "rejected_lint"
            curator["last_summary"] = "; ".join(cstate["lint_errors"])
            store.save(st)
            return {"outcome": outcome}

        prop = cstate["proposal"] or {}
        slug = prop["name"]
        auto_publish = bool(curator.get("auto_publish", False))
        new_status = "active" if auto_publish else "draft"

        existing = next((s for s in st.get("skills", []) if s["name"] == slug), None)
        if existing:
            next_ver = int(existing.get("version", 1)) + 1
            existing["description"] = prop.get("description", existing["description"])
            existing["content"] = prop["content"]
            existing["category"] = prop.get("category", existing.get("category", "ops"))
            existing["version"] = next_ver
            existing["status"] = new_status
            existing["source"] = "curator"
            existing["rationale"] = prop.get("rationale", "")
            existing["updated_at"] = now
            existing.setdefault("revisions", []).append(
                {
                    "version": next_ver,
                    "content": prop["content"],
                    "description": existing["description"],
                    "source": "curator",
                    "rationale": prop.get("rationale", ""),
                    "ts": now,
                }
            )
            action_taken = f"updated:{slug}:v{next_ver}"
        else:
            next_ver = 1
            skill_obj = {
                "name": slug,
                "category": prop.get("category", "ops"),
                "description": prop.get("description", "Auto-curated factory skill"),
                "content": prop["content"],
                "version": 1,
                "status": new_status,
                "source": "curator",
                "rationale": prop.get("rationale", ""),
                "updated_at": now,
                "revisions": [
                    {
                        "version": 1,
                        "content": prop["content"],
                        "description": prop.get("description", ""),
                        "source": "curator",
                        "rationale": prop.get("rationale", ""),
                        "ts": now,
                    }
                ],
            }
            st.setdefault("skills", []).append(skill_obj)
            action_taken = f"created:{slug}:v1"

        # Assign to target profiles if auto-published
        if auto_publish:
            for pname in prop.get("target_profiles", ["reef"]):
                if pname in st.get("profiles", {}):
                    pskills = st["profiles"][pname].setdefault("skills", [])
                    if slug not in pskills:
                        pskills.append(slug)

        summary = (
            f"Curator {action_taken} ({new_status}): {prop.get('rationale', prop.get('description', ''))}"
        )
        curator["last_run_at"] = now
        curator["last_status"] = "completed"
        curator["last_summary"] = summary
        curator["last_curated_message_count"] = cstate["message_count"]
        curator.setdefault("runs", []).append({"ts": now, "action": action_taken, "status": new_status, "summary": summary})

        rooms_list = st.get("rooms") or []
        target_room = next((r for r in rooms_list if str(r.get("room_id") or "").lower() == "war-room"), None)
        if target_room is None and rooms_list:
            target_room = rooms_list[0]
        if target_room is not None:
            rid = str(target_room.get("room_id") or "war-room")
            events = st.setdefault("room_events", {}).setdefault(rid, [])
            next_seq = max((int(e.get("seq") or 0) for e in events), default=int(target_room.get("latest_seq") or 0)) + 1
            events.append({
                "room_id": rid,
                "seq": next_seq,
                "event_id": f"evt-curator-{rid}-{next_seq}-{now}",
                "kind": "agent_message",
                "actor": {"kind": "agent", "id": "reef", "display_name": "Curator"},
                "created_at": now,
                "payload": {"thread_id": "main", "text": f"[Curator] {summary}"},
            })
            target_room["latest_seq"] = next_seq
            target_room["updated_at"] = now
            target_room["revision"] = int(target_room.get("revision") or 1) + 1
        store.save(st)

        # Persist distilled principle into Postgres 3-tier memory (`lessons` + pgvector)
        mem_lesson = str(prop.get("memory_lesson") or prop.get("rationale") or "").strip()
        memory_saved = None
        if mem_lesson:
            memory_saved = await asyncio.to_thread(
                add_memory_entry,
                "reef",
                "lessons",
                mem_lesson,
                visibility="org",
                tenant_id=get_active_tenant_id(),
            )

        return {
            "outcome": {
                "status": "completed",
                "skill_name": slug,
                "version": next_ver,
                "skill_status": new_status,
                "action": action_taken,
                "rationale": prop.get("rationale", ""),
                "memory_lesson": mem_lesson,
                "memory_id": memory_saved.get("id") if isinstance(memory_saved, dict) else None,
                "summary": summary,
            }
        }

    graph = StateGraph(CuratorState)
    graph.add_node("collect", collect_delta)
    graph.add_node("distill", distill_proposal)
    graph.add_node("lint", lint_and_guard)
    graph.add_node("stage", stage_or_publish)
    graph.add_edge(START, "collect")
    graph.add_conditional_edges("collect", has_delta, {"distill": "distill", END: END})
    graph.add_edge("distill", "lint")
    graph.add_edge("lint", "stage")
    graph.add_edge("stage", END)
    compiled = graph.compile()

    result = await compiled.ainvoke(
        {
            "force": force,
            "focus": focus.strip(),
            "transcript_digest": "",
            "message_count": 0,
            "existing_skills": [],
            "proposal": None,
            "lint_errors": [],
            "outcome": {},
        }
    )
    return result["outcome"]
