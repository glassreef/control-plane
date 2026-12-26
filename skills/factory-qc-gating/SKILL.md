---
name: factory-qc-gating
description: Use for factory QC, dependency gates and source promotion.
version: 3.0.0
author: GlassReef
license: MIT
metadata:
  glassreef:
    category: devops
---

# Factory QC and Promotion

Review the exact frozen candidate revision, card criteria, intentional diff and allowed scope. Run relevant checks independently and read actual artifacts. A worker summary, marker check, healthy container or completed card cannot certify acceptance. Check forbidden paths and failure cases as well as success. Classify unit, mocked, real-service, native, installed, deployed and operator evidence separately; unavailable prerequisites or skipped acceptance tests mean INCONCLUSIVE, never PASS.

Use the local Mac factory <ops-repo> and explicit software-factory board. GlassReef performs final factory QC/source promotion directly for the workspace operator. Do not inspect or route to another host's similarly named board.

## Review/repair loop

Freeze implementation at a committed revision; independent medium/high-risk review runs in a fresh registered factory-qa or factory-architect lane matched to the lens. Reviewers may inspect recorded worker intent and transcripts via Entire checkpoints (entire checkpoint explain --commit <sha> or entire session info) to independently verify the candidate diff against stated goals. Do not nest card-level review in the implementation worker through delegate_task. A text-only helper returns findings and cannot own lifecycle transitions. Report severity, location, impact and a falsifiable regression for each finding. The implementation owner repairs a bounded candidate, adds regressions, then obtains review of the resulting SHA. Keep retries bounded by the task budget; unresolved blockers stay visible.

A scheduling dependency must be a supported board edge, not prose. Parent completion can make children ready; it does NOT establish verified approval. A failed QC report must not release promotion consumers. Read verdict AND frozen SHA from evidence, not merely done status. Encode repair/QC prerequisites through the authorized supported lifecycle; verify exact stored bodies, edges and consumer state before any release. If graph/run state is inconsistent, preserve all partial work, surface it to the owner, and do not edit SQLite rows or remove runtime guards.

## Scope and authorization

Separate scoped QC from release readiness. A native/real-HTTP scoped PASS may complete its bounded card with explicit limitations while installed-service, other-platform or deployment gates remain held. Do not widen a repair into unrelated CI cleanup. For AxLoop prototype endpoint clients, native builds and manual target behavior matter; client CI is advisory. Cloud CI and authenticated migrated-database probes are distinct signals. Deferred Linux/Windows acceptance is never approval by implication.

Completion, commit, merge, push and deployment are separate authorities. Preserve the operator's established commit-and-push cadence for authorized source shipping; do not turn it into deployment permission. Before source promotion, check candidate ancestry against current local/remote main, clean scope, independent verdict and relevant gates. Use an isolated clean worktree instead of stashing/switching/resetting an occupied checkout. Fast-forward only the authorized named candidate, push the intended branch, then read back the exact remote SHA. Do not delete worktrees/branches as incidental cleanup; preserve unknown or unmerged work and obtain cleanup scope separately.

Use the sanctioned launcher for both steps. `bin/factory verify --artifacts-dir <dir> --repo <worktree> --candidate <fullsha> --base <fullsha>` recomputes revision-bound evidence read-only and will not certify diagnostic, legacy or incomplete runs. `bin/factory promote --artifacts-dir <dir> --repo <worktree> --candidate <fullsha> --base <fullsha> --target refs/heads/<name> [--dry-run]` is an actual local fast-forward only: it re-verifies evidence, refuses a checked-out target branch or dirty tree, and never pushes, deploys, tags or rewrites history. Raw Git outside that interface and same-UID evidence rewriting remain operator-owned limits; neither command installs or activates a release.

After manual review lands newer main commits, reread current heads/status and treat those commits as baseline; never re-promote an old frozen candidate. What's next means current continuity, not unchecked old spec phases. Source merge does not apply migrations, install a client, deploy Fly services, or re-arm watchdogs.

## Path-guard review probes

Probe filesystem guards at the frozen candidate and original baseline, not only the last repair. Include repository-root `.`, system and home roots, credential-named repository ancestors, `.env*`, nested sensitive descendants, symlink escapes, traversal, and absolute spellings. Exercise the sanctioned pre-Docker entry point as well as its helper. A newly discovered regression remains blocking even when a narrower repair card omitted it; tests that bless the unsafe case do not establish safety.

For read-only review, install a deny-by-default subprocess boundary BEFORE importing or exercising runner code. Stubbing only `runner.run_compose` is insufficient: teardown can reach `policy.run_compose` independently. Use fake fixtures and fail if any Docker process would execute, including finally/cleanup paths. Do not run an allowed lifecycle probe without explicit live-run authorization. Report accidental side effects immediately; they are never acceptance evidence.

## Gate discipline

Resolve the actual test selector/configuration before quoting counts. Run focused active-language gates plus the authorized relevant repo check; never unrelated legacy-language sweeps. Preserve raw failed output before reruns. Reproduce a claimed pre-existing failure on an isolated baseline under the same harness; filenames or unchanged test counts alone do not establish attribution. Re-run only gates affected by later changes; final promotion verification applies to the final SHA.

Trace every acceptance claim: criterion -> executable scenario -> shipped entry point -> observed artifact. Keep source fixture hashes and consumer parity, real transport negatives, ordinary application-role checks, and environment limitations explicit. Do not weaken fixtures, expected values or coverage to obtain a pass.

Read references/boundary-verification.md for preserved migration, HTTP, protocol, and native acceptance lessons; references/dependency-repair.md for safe lifecycle diagnosis.

Record: card ID; candidate/base SHA; scoped paths; exact commands and real counts including skips; runtime/data-safety evidence; artifacts; verdict PASS/PASS_WITH_NOTES/FAIL/INCONCLUSIVE; promotion allowed/held and authority. Never expose secret values.

Follow-up work you discover while reviewing (a defect outside the card's scope, a missed wiring line) is never a lone build card: create it as a build card plus its own recheck card, link the recheck as a parent of every card that depends on the fix, and read the links back. A fix without a review card goes unreviewed and collides with the next chain card on the same base (MIO-I1-EMB-F).

## External-repo QA gate

For repos built outside the factory (e.g. interactively by the operator with a fast agent), stage a read-only `factory-qa` gate using `<ops-repo>/docs/overnight-factory-loop.md` and `<ops-repo>/checklists/external-repo-qa.md` (kept in `software-factory-ops`, not shown to the builder). `factory-qa` reviews `<full sha>` inside a detached worktree it creates and removes, never reads `.env`/`.secrets`/keys or touches the owner's stacks, prefers `bin/factory run --deployment` (or uses `qa-<card id>` with `<ops-repo>/bin/qa-stack-down qa-<card id>` when explicitly authorized), and enforces narrow re-QA on follow-up rounds (numbered fixes only; anything else non-blocking unless it risks security or data loss).

## GlassReef Runtime Binding
- On **GlassReef Control Plane**, tenant and board routing are enforced automatically via Postgres RLS and `agentgateway.dev`.
- Use the connected MCP/Control Plane tools: `list_cards`, `create_card`, `move_card`, `comment_card`, `submit_evidence`, `submit_qa_verdict`, `request_human_approval`, `load_skill`, `propose_skill_update`, `memory_search`, and `memory_save`.
- Deterministic transition guards (`gates.py`) enforce evidence and independent QA verdicts in code before cards can move to `review` or `done`.
