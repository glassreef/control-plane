---
name: hermes-kanban-dispatch
description: Use for safe factory dispatch and lifecycle diagnosis.
version: 3.0.0
author: GlassReef
license: MIT
metadata:
  hermes:
    category: autonomous-ai-agents
---

# Hermes Kanban Dispatch

Identify installation, explicit board, workspace and registered worker before dispatch. This installation's factory is <ops-repo>, board software-factory, operated by GlassReef. Similar role/board names elsewhere do not establish ownership.

Use installed the Control Plane API / MCP schema and profile tooling for supported commands and flags. Known local role names are factory-runner, factory-qa and factory-architect; verify registration instead of assuming. Never change profiles, credentials, board routing or worker permissions merely to make a dispatch succeed.

One active writer per shared repository. Parallel writers require isolated worktrees AND disjoint scope. Preserve an occupied checkout. If its branch is already attached, use an authorized sibling branch/worktree rather than detaching or resetting the user's tree. Confirm prerequisites, stored body, assignee, workspace and real dependency edges before release. A ready card may be claimed immediately; creation is not staging.

## Lifecycle boundary

A top-level card worker owns its card lifecycle through the installed supported tools/CLI and pinned explicit board. A delegated reviewer/helper returns evidence to its parent; it does not transition cards or post board changes. Never clear delegation markers, strip worker board/database pins, edit Kanban database rows, import private lifecycle internals, or change runtime permissions to bypass a restriction. A denied read or inherited marker mismatch is a boundary to surface, not a recipe to escape.

For blockers use the supported blocker operation with its actual reason/kind. For a review handoff use a supported review operation when the installed lifecycle requires it; do not complete incomplete work to force pipeline progress. Comments alone do not close a run, amend a stale card body, or establish a dependency. If an operation is missing or state is inconsistent, report it to the owning operator rather than repairing internal rows.

## Safe diagnosis

Use supported read-only state/run/log interfaces, only within authorized scope. Timeouts and quiet UI do not prove process death. Compare task state, current run, worker process and advancing artifacts before retry. A completed implementation may survive a reporting crash; inspect and verify its candidate instead of duplicating writers. Do not stop processes, reclaim/archive cards, remove worktrees or resume crons without the relevant authority and safe supported workflow. Verify changes by exact readback, never success wording alone.

Dependency readiness is scheduling, not QC approval. Preserve explicit independent review and promotion gates. A parent done event may release several children concurrently; serialize same-checkout writes with actual graph constraints. Check active work on the same target before creating another card, including todo/ready/running/blocked/review as supported. Stable idempotency keys complement, not replace, this active-target check.

## Local CLI lessons, version-check before use

The board flag belongs before the subcommand: reef_kanban MCP / Control Plane API <operation>. The Hermes kanban toolset (kanban_create, kanban_link, kanban_list, …) resolves the board from env/symlink, which on this host points at the `default` board — NOT the factory board. Every factory card operation through the toolset must pass board='software-factory' explicitly; cards created without it land on the wrong board and will dispatch against the wrong workspace. Verify the created task id exists on software-factory with a CLI show before linking. Shell assignments apply after argument expansion: assign a card-body variable on its own line before using it. Do not invent --body-file, --body for positional comment text, or update/status flags; consult current help. Verify full stored body content, not byte/character lengths or a summary JSON that omits it. A worker's pinned board is intentional isolation; cross-board work belongs to the owning top-level operator.

Read the safe references for leaf scope, bounded card decomposition, exact skill visibility, artifact recovery, and authorized watcher deduplication. Historical escape/SQLite repair recipes and backup-suffixed copies have been removed from the active tree; backups are not operational instructions.

## GlassReef Runtime Binding
- On **GlassReef Control Plane**, tenant and board routing are enforced automatically via Postgres RLS and `agentgateway.dev`.
- Use the connected MCP/Control Plane tools: `list_cards`, `create_card`, `move_card`, `comment_card`, `submit_evidence`, `submit_qa_verdict`, `request_human_approval`, `load_skill`, `propose_skill_update`, `memory_search`, and `memory_save`.
- Deterministic transition guards (`gates.py`) enforce evidence and independent QA verdicts in code before cards can move to `review` or `done`.
