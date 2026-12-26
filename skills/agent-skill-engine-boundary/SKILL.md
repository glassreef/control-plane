---
name: agent-skill-engine-boundary
description: Use when separating factory engine guarantees from skills.
version: 3.0.0
author: GlassReef
license: MIT
metadata:
  glassreef:
    category: software-development
---

# Agent Skill / Engine Boundary

Deterministic safety, isolation, cleanup, allocation, idempotency, gates and evidence invariants belong in tested engine code. Skills explain supported invocation and judgment; prose does not replace enforcement. A policy rejection is not something an agent may reason around.

Use the documented public CLI/API. If an operation is missing, propose a bounded tested engine change rather than importing private internals, editing runtime databases or bypassing checks. Check whether the existing CLI already exposes the port before building a wrapper. Keep constants authoritative in code and link to them from prose; do not duplicate lists or historical test counts as current guarantees.

## Four layers

- Deterministic core, probabilistic caller: code enforces what must always hold; prose supports scope/triage judgments.
- Paved road: make the safe supported invocation the easy one, not an optional policy escape.
- Facade over public ports: a skill is a driving adapter, never a private-internals workaround.
- Single source of truth: link current executable behavior, separate observed facts from desired controls, and remove superseded advice rather than appending contradictory updates.

For this factory the engine is <ops-repo>, portable skills come from the pinned public engine, and installed default-profile skills may retain explicit local supplements. The old repo skills/ tree is historical. A declaration in factory.contract.yml does not establish consumption or dispatch enforcement: trace its actual reader and launch path before claiming a gate. The Compose runner does not dispatch Kanban workers.

## Supporting scripts and references

Do not vendor a second safety engine into a skill. Scripts may forward arguments, resolve paths and format output. If no engine exists and a skill genuinely owns a validator, ship self-tests proving known-bad inputs fail, run them after rule changes, and state the exact command and exit semantics. Resolve bundled paths from __file__, not caller cwd; test from an unrelated authorized scratch location. Never repair source evidence merely to satisfy its checker.

References hold current durable lessons, not executable legacy escapes. Back up divergent local skill trees before reconciliation, inspect all support files as well as SKILL.md, and preserve relevant knowledge while removing conflicts. Move historical records outside active skill trees; do not leave unsafe fallback copies beside current guidance. Verify full file sets, frontmatter, links and the actual public entry point. Do not claim disk updates have changed a running worker's loaded instructions; reload through supported session mechanisms or use a fresh session without changing profiles/tasks.

## GlassReef Runtime Binding
- On **GlassReef Control Plane**, tenant and board routing are enforced automatically via Postgres RLS and `agentgateway.dev`.
- Use the connected MCP/Control Plane tools: `list_cards`, `create_card`, `move_card`, `comment_card`, `submit_evidence`, `submit_qa_verdict`, `request_human_approval`, `load_skill`, `propose_skill_update`, `memory_search`, and `memory_save`.
- Deterministic transition guards (`gates.py`) enforce evidence and independent QA verdicts in code before cards can move to `review` or `done`.
