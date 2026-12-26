"""Declarative GlassReef Blueprint Studio — Starter Packs, YAML Compiler, Tenant Bootstrap & AI Architect Interview.

Unifies the GlassReef local plugin workflow (`discover-reef-vertical` / `reef-blueprint.yaml`)
directly inside the multi-tenant Cloud Control Plane so any tenant can:
  1. Bootstrap from a curated vertical starter pack (Software Factory, Business & GTM COS, Product & Design Studio).
  2. Run an interactive AI Blueprint Architect interview to design a custom vertical `reef-blueprint.yaml`.
  3. Apply any validated `glassreef.dev/v1` blueprint atomically to their isolated Neon Postgres workspace
     (updating agent profiles/SOULs, Kanban boards & transition gates, skills, cron routines, and rooms).
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
from typing import Any

import yaml

try:
    from google import genai
    from google.genai import types as genai_types
except Exception:  # pragma: no cover
    genai = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]

from langgraph_engine import FAST_MODEL


def _now_ms() -> int:
    return int(time.time() * 1000)


from pathlib import Path
from langgraph_engine import PRO_MODEL

BLUEPRINTS_DIR = Path(
    os.getenv("GLASSREEF_BLUEPRINTS_DIR") or (Path(__file__).resolve().parent / "blueprints")
)


def _resolve_blueprint_model(raw_model: Any) -> str:
    val = str(raw_model or "").strip()
    if not val or val.lower() == "fast":
        return FAST_MODEL
    if val.lower() == "pro":
        return PRO_MODEL
    return val


def load_starter_blueprints(directory: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load declarative `glassreef.dev/v1` starter packs from `blueprints/*.yaml`."""
    target_dir = directory or BLUEPRINTS_DIR
    loaded: dict[str, dict[str, Any]] = {}
    if not target_dir.is_dir():
        return loaded
    for path in sorted(target_dir.glob("*.y*ml")):
        if path.suffix.lower() not in (".yaml", ".yml"):
            continue
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            continue
        bid = str(raw.get("id") or path.stem).strip()
        if not bid:
            continue
        raw["id"] = bid
        for prof in raw.get("profiles") or []:
            if isinstance(prof, dict):
                prof["model"] = _resolve_blueprint_model(prof.get("model"))
        loaded[bid] = raw
    return loaded


STARTER_BLUEPRINTS: dict[str, dict[str, Any]] = load_starter_blueprints()


def blueprint_to_yaml(bp: dict[str, Any]) -> str:
    return yaml.safe_dump(bp, sort_keys=False, allow_unicode=True, width=100)


def parse_blueprint_text(raw: str) -> dict[str, Any]:
    parsed = yaml.safe_load(raw)
    if not isinstance(parsed, dict):
        raise ValueError("Blueprint must parse to a YAML/JSON object.")
    return parsed


def validate_blueprint_spec(spec: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Validate and normalize an `glassreef.dev/v1` blueprint dictionary."""
    errors: list[str] = []
    bp = copy.deepcopy(spec)
    bp.setdefault("apiVersion", "glassreef.dev/v1")
    bp.setdefault("kind", "GlassReefBlueprint")

    name = str(bp.get("name") or "").strip()
    if not name:
        errors.append("Blueprint `name` is required.")
    bp_id = str(bp.get("id") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "custom-blueprint")
    bp["id"] = bp_id
    bp["name"] = name or bp_id
    bp["tagline"] = str(bp.get("tagline") or f"Custom GlassReef vertical workspace: {bp['name']}")

    mode = str(bp.get("default_workspace_mode") or "cos").lower()
    if mode not in ("cos", "factory"):
        mode = "cos"
    bp["default_workspace_mode"] = mode

    gate_policy = bp.get("gate_policy")
    if not isinstance(gate_policy, dict):
        gate_policy = {
            "mode": "strict_software_factory" if mode == "factory" else "standard_cos",
            "require_body_for_start": mode == "factory",
            "require_evidence_for_review": mode == "factory",
            "require_review_before_done": mode == "factory",
            "require_qa_pass_for_done": mode == "factory",
        }
    bp["gate_policy"] = gate_policy

    profiles = bp.get("profiles")
    if not isinstance(profiles, list) or len(profiles) == 0:
        errors.append("Blueprint must define at least one agent in `profiles`.")
        profiles = []
    else:
        norm_profiles = []
        has_reef = False
        for p in profiles:
            if not isinstance(p, dict) or not str(p.get("name") or "").strip():
                continue
            pname = re.sub(r"[^a-z0-9_-]+", "-", str(p["name"]).strip().lower()).strip("-")
            if pname == "reef":
                has_reef = True
            norm_profiles.append({
                "name": pname,
                "display_name": str(p.get("display_name") or pname.replace("-", " ").title()),
                "model": _resolve_blueprint_model(p.get("model")),
                "description": str(p.get("description") or f"{pname} specialist agent"),
                "soul": str(p.get("soul") or f"# {p.get('display_name') or pname}\n{p.get('description') or ''}"),
            })
        if not has_reef and norm_profiles:
            # Ensure primary orchestrator alias `reef` exists for default chat wiring
            norm_profiles.insert(0, {
                "name": "reef",
                "display_name": f"{bp['name']} Chief of Staff",
                "model": FAST_MODEL,
                "description": f"Primary Chief of Staff orchestrator for {bp['name']}.",
                "soul": f"# {bp['name']} Chief of Staff\nCoordinate specialists and keep work moving cleanly.",
            })
        profiles = norm_profiles
    bp["profiles"] = profiles

    boards = bp.get("boards")
    if not isinstance(boards, list) or len(boards) == 0:
        boards = [{
            "slug": f"{bp_id}-board",
            "name": f"{bp['name']} Board",
            "description": "Primary operational Kanban board.",
            "columns": ["triage", "todo", "ready", "running", "review", "blocked", "done"],
            "starter_tasks": [],
        }]
    bp["boards"] = boards
    bp["skills"] = bp.get("skills") if isinstance(bp.get("skills"), list) else []
    bp["cron_jobs"] = bp.get("cron_jobs") if isinstance(bp.get("cron_jobs"), list) else []
    bp["rooms"] = bp.get("rooms") if isinstance(bp.get("rooms"), list) else [
        {
            "room_id": "war-room",
            "name": f"{bp['name']} War Room",
            "participants": [p["name"] for p in profiles[:4]],
        },
        {
            "room_id": "daily-retro",
            "name": f"{bp['name']} Retro",
            "participants": [p["name"] for p in profiles[:3]],
        },
    ]

    return bp, errors


def apply_blueprint_to_state(state: dict[str, Any], blueprint: dict[str, Any]) -> dict[str, Any]:
    """Atomically provision a tenant's workspace state from a validated `glassreef.dev/v1` blueprint."""
    bp, errors = validate_blueprint_spec(blueprint)
    if errors:
        raise ValueError("; ".join(errors))

    now = _now_ms()
    state["active_blueprint"] = bp
    state["gate_policy"] = copy.deepcopy(bp["gate_policy"])

    # 1. Replace active profiles roster & SOUL.md definitions
    new_profiles: dict[str, dict[str, Any]] = {}
    for p in bp["profiles"]:
        pname = p["name"]
        new_profiles[pname] = {
            "name": pname,
            "display_name": p["display_name"],
            "model": p.get("model") or FAST_MODEL,
            "description": p.get("description") or "",
            "active": pname == "reef",
            "soul": p.get("soul") or "",
        }
    state["profiles"] = new_profiles

    # 2. Provision boards (replace board set for clean vertical switch)
    new_boards: dict[str, dict[str, Any]] = {}
    for b in bp["boards"]:
        slug = str(b.get("slug") or "main-board")
        tasks = []
        for idx, t in enumerate(b.get("starter_tasks") or [], start=1):
            tasks.append({
                "id": str(t.get("id") or f"{slug[:3].upper()}-{100 + idx}"),
                "title": str(t.get("title") or "Untitled task"),
                "body": str(t.get("body") or ""),
                "status": str(t.get("status") or "todo"),
                "assignee": str(t.get("assignee") or "reef"),
                "priority": str(t.get("priority") or "medium"),
                "comments": [],
                "created_at": now,
                "updated_at": now,
            })
        new_boards[slug] = {
            "slug": slug,
            "name": str(b.get("name") or slug),
            "description": str(b.get("description") or ""),
            "columns": list(b.get("columns") or ["triage", "todo", "ready", "running", "review", "blocked", "done"]),
            "tasks": tasks,
        }
    state["boards"] = new_boards

    # 3. Merge blueprint starter skills (preserving any user-authored/learned skills; `skills` is a list)
    existing_skills = state.get("skills")
    skills_list: list[dict[str, Any]] = list(existing_skills) if isinstance(existing_skills, list) else []
    by_name = {str(s.get("name", "")).lower(): idx for idx, s in enumerate(skills_list) if isinstance(s, dict)}
    for s in bp.get("skills") or []:
        sname = str(s.get("name") or "").strip()
        if not sname:
            continue
        prev = skills_list[by_name[sname.lower()]] if sname.lower() in by_name else {}
        entry = {
            "name": sname,
            "category": str(s.get("category") or bp["id"]),
            "description": str(s.get("description") or ""),
            "content": str(s.get("content") or f"# {sname}\n{s.get('description') or ''}\n"),
            "status": "active",
            "version": int(prev.get("version", 0)) + 1,
            "updated_at": now,
            "source": f"blueprint:{bp['id']}",
            "revisions": list(prev.get("revisions") or []),
        }
        if sname.lower() in by_name:
            skills_list[by_name[sname.lower()]] = entry
        else:
            by_name[sname.lower()] = len(skills_list)
            skills_list.append(entry)
    state["skills"] = skills_list

    # 4. Provision cron jobs (`cron_jobs` is a list)
    new_crons: list[dict[str, Any]] = []
    for idx, c in enumerate(bp.get("cron_jobs") or [], start=1):
        cid = str(c.get("id") or f"cron-{idx}")
        new_crons.append({
            "id": cid,
            "name": str(c.get("name") or cid),
            "schedule": str(c.get("schedule") or "0 9 * * *"),
            "profile": str(c.get("profile") or "reef"),
            "prompt": str(c.get("prompt") or "Run scheduled workspace check."),
            "paused": bool(c.get("paused", False)),
            "last_run_at": None,
            "last_status": "idle",
        })
    state["cron_jobs"] = new_crons

    # 5. Provision rooms (`rooms` is a list, `room_events` is a dict keyed by room_id)
    new_rooms: list[dict[str, Any]] = []
    new_room_events: dict[str, list[dict[str, Any]]] = {}
    for r in bp.get("rooms") or []:
        rid = str(r.get("room_id") or "war-room")
        participants = [p for p in (r.get("participants") or ["reef"]) if p in new_profiles] or ["reef"]
        members = [
            {
                "member_id": p,
                "profile": p,
                "handle": p,
                "display_name": new_profiles[p]["display_name"],
            }
            for p in participants
        ]
        new_rooms.append({
            "room_id": rid,
            "name": str(r.get("name") or rid),
            "profile": "reef",
            "members": members,
            "latest_seq": 1,
            "updated_at": now,
            "revision": 1,
        })
        new_room_events[rid] = [
            {
                "room_id": rid,
                "seq": 1,
                "event_id": f"evt-boot-{rid}-{now}",
                "kind": "agent_message",
                "actor": {"kind": "agent", "id": "reef", "display_name": new_profiles["reef"]["display_name"]},
                "created_at": now,
                "payload": {
                    "thread_id": "main",
                    "text": f"Workspace bootstrapped with **{bp['name']}** (`{bp['id']}`). Ready for coordination.",
                },
            }
        ]
    state["rooms"] = new_rooms
    state["room_events"] = new_room_events

    return {
        "active_blueprint": bp,
        "active_yaml": blueprint_to_yaml(bp),
        "summary": {
            "profiles": len(new_profiles),
            "boards": len(new_boards),
            "skills": len(skills_list),
            "cron_jobs": len(new_crons),
            "rooms": len(new_rooms),
        },
    }


ARCHITECT_SYSTEM_PROMPT = """You are the **GlassReef Blueprint Architect**.
Your job is to interview the user briefly (2 to 3 focused questions max, or generate immediately if they already gave enough detail) to design a custom vertical AI workspace as a valid `glassreef.dev/v1` blueprint.

Cover these essentials concisely:
1. Primary domain & workflow (e.g., Legal Ops, RevOps, Biotech Research, Customer Support, Indie Game Studio, etc.)
2. Specialist agent roles & human-approval guardrails (what requires explicit human sign-off?)
3. Preferred default UI mode (`cos` for chat-first Chief of Staff, or `factory` for board-first Command Center) and whether board transitions need strict evidence/QA gates.

When you have enough detail (or when the user asks you to draft/generate the blueprint), reply with a brief summary AND include a single fenced ```json ... ``` code block containing a complete, valid `glassreef.dev/v1` blueprint object with this exact shape:
```json
{
  "apiVersion": "glassreef.dev/v1",
  "kind": "GlassReefBlueprint",
  "id": "kebab-case-id",
  "name": "Workspace Display Name",
  "tagline": "One-sentence summary",
  "default_workspace_mode": "cos",
  "gate_policy": {
    "mode": "standard_cos",
    "require_body_for_start": false,
    "require_evidence_for_review": false,
    "require_review_before_done": true,
    "require_qa_pass_for_done": false
  },
  "profiles": [
    {
      "name": "reef",
      "display_name": "Chief of Staff",
      "description": "Primary orchestrator",
      "soul": "# Chief of Staff\\nClear role & guardrails..."
    }
  ],
  "boards": [
    {
      "slug": "main-board",
      "name": "Primary Board",
      "description": "What flows through this board",
      "columns": ["triage", "todo", "ready", "running", "review", "blocked", "done"],
      "starter_tasks": [
        {
          "id": "TSK-101",
          "title": "Sample starter card",
          "body": "Concrete scope & acceptance criteria",
          "status": "todo",
          "assignee": "reef",
          "priority": "high"
        }
      ]
    }
  ],
  "skills": [
    {
      "name": "starter-skill-slug",
      "category": "domain",
      "description": "When to use this skill",
      "content": "# Skill Runbook\\n1. Step one..."
    }
  ],
  "cron_jobs": [
    {
      "id": "cron-daily-brief",
      "name": "Daily Briefing",
      "schedule": "0 9 * * 1-5",
      "profile": "reef",
      "prompt": "Summarize open work and blockers.",
      "paused": false
    }
  ],
  "rooms": [
    {
      "room_id": "war-room",
      "name": "Team War Room",
      "participants": ["reef"]
    },
    {
      "room_id": "daily-retro",
      "name": "Retro Room",
      "participants": ["reef"]
    }
  ]
}
```
Always include `"reef"` as the first profile (the Chief of Staff / Orchestrator) plus 2-4 domain specialist profiles.
"""


def _extract_json_blueprint(text: str) -> dict[str, Any] | None:
    match = re.search(r"```json\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(1))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


async def run_blueprint_architect_interview(messages: list[dict[str, str]]) -> dict[str, Any]:
    """Run one turn of the interactive Blueprint Architect interview using Gemini."""
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not genai or not api_key:
        # Offline/no-key deterministic fallback so tests and local runs still work
        last_user = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
        if len(messages) < 2 and len(last_user.strip()) < 40:
            return {
                "reply": (
                    "I'm your **GlassReef Blueprint Architect**. Tell me:\n"
                    "1. What domain or team is this workspace for?\n"
                    "2. Which 2–4 specialist agents do you want alongside your Chief of Staff?\n"
                    "3. Should it default to **Chief of Staff (chat-first)** or **Factory (board-first)** with strict QA gates?"
                ),
                "ready": False,
                "blueprint": None,
                "yaml": None,
            }
        fallback_bp = copy.deepcopy(STARTER_BLUEPRINTS["business-gtm-cos"])
        fallback_bp["id"] = "custom-vertical"
        fallback_bp["name"] = "Custom Vertical Workspace"
        fallback_bp["tagline"] = f"Tailored from: {last_user[:100]}"
        bp, _ = validate_blueprint_spec(fallback_bp)
        return {
            "reply": "I've drafted a custom `reef-blueprint.yaml` based on your requirements. Review the preview below and click **Apply Blueprint to Workspace** whenever you're ready!",
            "ready": True,
            "blueprint": bp,
            "yaml": blueprint_to_yaml(bp),
        }

    client = genai.Client(api_key=api_key)
    contents = []
    for m in messages[-12:]:
        role = "model" if m.get("role") == "assistant" else "user"
        contents.append(genai_types.Content(role=role, parts=[genai_types.Part.from_text(text=str(m.get("content", "")))]))

    if not contents:
        return {
            "reply": (
                "Welcome to **GlassReef Blueprint Studio**! Describe the team, business function, or vertical workflow "
                "you want to run here (for example: *Legal Ops*, *RevOps*, *Clinical Research*, or *Indie Game Studio*), "
                "and I'll interview you to design a tailored `reef-blueprint.yaml` with agents, board gates, skills, and routines."
            ),
            "ready": False,
            "blueprint": None,
            "yaml": None,
        }

    resp = await client.aio.models.generate_content(
        model=FAST_MODEL,
        contents=contents,
        config=genai_types.GenerateContentConfig(
            system_instruction=ARCHITECT_SYSTEM_PROMPT,
            temperature=0.4,
        ),
    )
    reply_text = (resp.text or "").strip()
    extracted = _extract_json_blueprint(reply_text)
    if extracted:
        bp, errors = validate_blueprint_spec(extracted)
        if not errors:
            # Strip raw JSON fence from display reply since UI shows a dedicated Blueprint Preview + YAML viewer
            clean_reply = re.sub(r"```json\s*\{.*?\}\s*```", "", reply_text, flags=re.DOTALL).strip()
            if not clean_reply:
                clean_reply = f"I've synthesized your custom **{bp['name']}** blueprint (`glassreef.dev/v1`). Review the preview below and click **Apply Blueprint to Workspace** to provision it."
            return {
                "reply": clean_reply,
                "ready": True,
                "blueprint": bp,
                "yaml": blueprint_to_yaml(bp),
            }

    return {
        "reply": reply_text or "Could you share a bit more about your team's roles and workflow?",
        "ready": False,
        "blueprint": None,
        "yaml": None,
    }
