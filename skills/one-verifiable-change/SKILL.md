---
name: one-verifiable-change
description: Use when composing a narrow patch to existing code.
version: 3.1.0
author: GlassReef
license: MIT
---

# One Verifiable Change

Choose one outcome with explicit acceptance criteria and a narrow diff. Keep implementation, focused regression tests and necessary documentation together. Separate unrelated repairs unless the operator expands scope. Preserve unrelated working-tree changes; stage explicit paths and commit only with authority.

For an existing codebase, do not send a full-build spec that invites reconciliation. Compose a bounded patch with:

1. Context capsule: only threatened invariants and binding spec pointers.
2. Observed versus expected: actual repro/command/output or exact behavior delta. If causality is unknown, add the missing observation first.
3. Scope fence: allowed paths and explicit do-not-touch list; no drive-by refactors.
4. Regression contract: named relevant suites, active-language focused gates, and prior acceptance checks. No unrelated cross-language sweeps.
5. Acceptance evidence: a new test that fails on baseline and passes after, asserting exact values/error shapes through the shipped path. Never weaken expectations merely to pass.
6. Invariant reminders: only the specific boundaries threatened.
7. Honest escalation: changed files, commands/results/artifacts, remaining gaps and noticed-but-untouched findings.

Changes to precedence, entity identity, state transitions or verdict semantics need a settled spec delta before implementation. Land that delta with the authorized change. Out-of-scope spec disagreements are findings, not a reason to rewrite adjacent behavior.

Chain by real prerequisites, not unverified assumptions. Inspect the final diff and evidence, reproduce the regression against baseline in an isolated checkout, and use independent adversarial review for authorization/lifecycle/storage risk. Missing acceptance evidence is INCONCLUSIVE, never hidden by a broad refactor. A refused test weakening is a useful safeguard, not worker resistance.

## Fixture and promotion contract

Use complete disclosed fixtures inline or an accessible exact-revision bundle with
paths/counts/hashes; verify access before implementation. Evaluator-owned holdouts
stay outside implementer scope. Read assertions to establish observed behavior,
then compare with ratified requirements; neither stale prose nor a historical bug
encoded in a test is automatic authority. Escalate conflicts and obtain scoped
oracle/spec resolution rather than silently weakening expectations.

Bind acceptance artifacts to final candidate and comparison base, actual command,
exit/gate outcomes and evidence class. A retrospective replay is diagnostic evidence,
not proof of original test-first work. Read independent verdict plus exact SHA;
card completion alone is insufficient. For applicable local factory promotion use
<ops-repo>/bin/factory verify and its guarded promote
consumer with explicit artifacts/repo/candidate/base/target (check --help). A refusal
is not permission to bypass with raw Git. No push/tag/deploy authority is implied;
unsupported/bootstrap promotion requires separately reviewed explicit scope.

The extended patch composition guide is references/one-verifiable-change.md; its conceptual examples do not widen the card's scope or tool permissions. Commit, promotion and deployment remain distinct authorities.

## GlassReef Runtime Binding
- On **GlassReef Control Plane**, tenant and board routing are enforced automatically via Postgres RLS and `agentgateway.dev`.
- Use the connected MCP/Control Plane tools: `list_cards`, `create_card`, `move_card`, `comment_card`, `submit_evidence`, `submit_qa_verdict`, `request_human_approval`, `load_skill`, `propose_skill_update`, `memory_search`, and `memory_save`.
- Deterministic transition guards (`gates.py`) enforce evidence and independent QA verdicts in code before cards can move to `review` or `done`.
