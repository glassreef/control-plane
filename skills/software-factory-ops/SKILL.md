---
name: software-factory-ops
description: Use when running or verifying factory acceptance jobs.
version: 3.0.0
author: GlassReef
license: MIT
metadata:
  hermes:
    category: devops
---

# Software Factory Operations

Use the public factory CLI from <ops-repo> through bin/factory run. The portable baseline is the pinned public engine skill; the repository skills/ tree is historical, not the current installation bundle. Preserve local supplements deliberately instead of wholesale mirroring either tree.

## Supported invocation

From <ops-repo>:

    bin/factory run --help
    bin/factory run --card <task-id> --repo <subject-repo> --compose <compose.yml> --test-service test --artifacts-root <runtime-state>/kanban/factory-artifacts

The launcher selects the existing Docker endpoint pinned in deployment.json. Confirm reachability before execution; never restart the engine or change the global Docker context to fix a run. No raw Compose lifecycle commands or cleanup workaround. Supply all inputs explicitly and preserve the operator's working tree. Read <ops-repo>/.runtime/current/engine/docs/quickstart.md and current CLI help before relying on flags; docs, examples, and the interpreter live under `.runtime/current/engine`, not the ops root.

All execution goes through `<ops-repo>/bin/factory`; never run a development checkout or the historical private engine. Launcher precedence: it resolves `.runtime/current` before selecting the engine binary, then overrides `FACTORY_HOST_CONFIG` and `DOCKER_HOST` from this installation; `run` appends the deployment artifact root only when `--artifacts-root` is absent; `python` adds `-I`. Caller arguments for anything else pass through unchanged.

    bin/factory run --deployment --check <script> --card <task-id> --repo <subject-repo> --base <fullsha> --compose docker-compose.yml

Deployment mode is opt-in and allocates loopback-only ports exposed to the check script through `FACTORY_HOST` and `FACTORY_PORT_*`; it does not authorize arbitrary host-port publishing. Source Compose ports must be explicitly bound to loopback; otherwise the run is refused at `exposure_refused`, with no waiver. Deployment evidence can be verified but never promotes a revision; acceptance evidence remains the promotion input. When a project needs local HTTPS, use OrbStack's `*.orb.local` TLS as described in `references/greenfield-compose-chains.md` (dev compose only; never a wider bind).

## Evidence verification and local promotion

    bin/factory verify --artifacts-dir <evidence-dir> --repo <git-worktree> --candidate <fullsha> --base <fullsha>
    bin/factory promote --artifacts-dir <evidence-dir> --repo <git-worktree> --candidate <fullsha> --base <fullsha> --target refs/heads/<name> [--dry-run]

Both resolve the pinned ready release once, supply the private host policy and Docker endpoint, and forward arguments unchanged; neither injects `--artifacts-root`. The verifier is read-only and fails closed on diagnostic, legacy, non-revision-bound or incomplete evidence. Promotion is an actual local fast-forward only: it re-verifies evidence, refuses a checked-out target branch or dirty working tree, and does not push, deploy, tag or rewrite history. A dry run executes no ref update. Raw Git outside this interface and same-UID rewriting of evidence files are not prevented, so the operator owns that boundary. This launcher installs nothing: engine and skills reach the host only through `deploy.py prepare` and `deploy.py activate` under explicit authorization, after independent QC.

## Failure intake and diagnostic replay

    bin/factory learning import --record <incident.json> --evidence-root <dir> --store <store> [--json]
    bin/factory learning propose --store <store> [--fingerprint <fp> | --content-id sha256:<64hex>] [--json]
    bin/factory learning replay --repo <git-worktree> --baseline <fullsha> --candidate <fullsha> --suite-dir <evaluator-suite> --suite-digest sha256:<64hex> --work-root <empty-dir> --out <new-dir> --approve-execution [--timeout-s <seconds>] [--json]

`learning` resolves the same pinned ready release once, supplies the private host policy and Docker endpoint, and forwards arguments unchanged; it never injects `--artifacts-root`. A release without a `factory-learning` executable fails closed in the launcher with no PATH, ambient or development-checkout fallback. `bin/factory learning <import|propose|replay> --help` is the authoritative flag surface; this launcher is not evidence that the command is installed, which requires an authorized `deploy.py prepare` and `deploy.py activate`.

`import` and `propose` are inert: they write only under `--store`, and a proposal stays `pending_review` with `grants: []` — no approval, no dispatch, no Kanban task, and no skill, test, gate, model or policy mutation. `replay` needs explicit `--approve-execution` for a REVIEWED evaluator suite and both reviewed source revisions plus the external `--suite-digest`. Its report is diagnostic and non-promotional: it is not an acceptance certificate, `factory verify` and `factory promote` reject it, and it authorizes no deployment. Replay is not a sandbox — same-UID candidate code with the host filesystem and network reachable — so only reviewed suites at reviewed revisions belong there.

## Current engine behavior

The npm audit covers production dependencies only (the operator 2026-11-18), so deployed images must not run dev-only packages; reviewers must check this.

The runner validates EACH Compose input before merging and validates the merged document, runs host audit/coverage/data-model gates, snapshots container state, executes a unique factory project, collects logs, attempts teardown in finally, checks container changes, then writes/enforces acceptance evidence. A zero test exit alone is not a pass. Read JSON, logs, manifest, and failure markers. Require passed true, stage complete, gates_run true, no collateral damage, and acceptance-relevant checks actually executed.

Compose paths default to repo-relative; absolute and existing cwd-relative paths are also accepted. Keep security-sensitive paths static. Host ports, Docker sockets, privileged/host modes, external resources, unsafe overrides and sensitive mounts are rejected. Internal service networking avoids host-port collisions. A port allocator is NOT permission to publish ports. host-policy.json adds local protection to the public engine policy; historical protected-project names are not a live deployment inventory.

Cleanup is policy-owned and project-scoped. Do not prune host-wide images, caches, volumes, containers or networks. Teardown is attempted, not guaranteed after process termination or SIGKILL; its failures invalidate a pass. Do not repair unrelated workloads. Protected changes produce SAFETY_INCIDENT; unexpected nonfactory container churn produces COLLATERAL_WARNING. Missing/failed snapshots make safety inconclusive. These require operator review, not automatic retry. The current CLI returns 0 for accepted success and 1 otherwise; uncaught validation/snapshot exceptions may terminate earlier. Do not use the obsolete danger=2/human=3 exit table; inspect stages and durable markers.

## Evidence limitations

Coverage runs on the host before Compose, currently against main. The coverage CLI separately accepts --base. Use the factory interpreter or an explicitly authorized FACTORY_COVERAGE_INTERPRETER with subject dependencies. Service-dependent host coverage remains a limitation: do not broaden exclusions to manufacture green. --no-gates and unavailable audits are diagnostic, not acceptance passes. data-model.yml enables a structural data-model gate; file/function markers are not behavioral acceptance evidence.

--env-file selects the file hashed for evidence; it does NOT inject Compose --env-file. Manifest metadata does not fully capture inherited environment or image digests, nor establish fixture immutability by itself. Do not read or link real credential files merely to fill an evidence field. Hash authorized fixtures before and after separately. A declared factory.contract.yml is not proof its commands or isolation block are consumed: this runner does not load that contract or launch Kanban workers. Verify enforcement at the actual dispatch boundary separately.

Use an existing, ordinary repo-relative source subtree such as `./source` for home-directory checkouts; absolute `/Users` or `/home` binds and whole-repository `.` mounts remain forbidden. The policy inspects descendant path metadata and rejects credential/VCS names, `.env*`, missing sources, and symlinks escaping the repository or reaching sensitive paths. A credential directory cannot become trusted by declaring it the repository. Keep source stable between validation and execution; static checks cannot prevent concurrent filesystem mutation. Prefer image-contained source when a safe subtree cannot be mounted, never bypass the runner.

Keep acceptance fixtures on a candidate branch with a distinct `main` baseline so changed-line coverage actually executes. Verify a passing workload, an intentional container failure, and a policy rejection separately; compare container snapshots and tracked-fixture hashes before and after. A test exit alone cannot establish teardown or safety. Confirm the auditor selected by the pinned interpreter rather than relying on ambient PATH.

## Local scope and judgment

Only this workspace's control plane and board are operated here. GlassReef owns factory execution/QC; fleet macro-intake and cross-domain routing belong to the workspace multiplayer mesh. A same-named remote board is a separate control plane. No remote factory reconciliation, profile edits, cron changes, service installs/restarts or credential access follows from a build request.

Host-discovery sensors require native execution: container process tables and application paths test a different system. Use disposable Compose for downstream service integration. For ai-companions, local Compose evidence is migration/schema/service-bound logic only, not proof of the Fly-deployed application. Native target validation, installed binary digest parity, source promotion and deployment remain separate claims.

Read references/local-operations.md for preserved operational judgment. Intake: factory-spec-intake. Lifecycle: hermes-kanban-dispatch. Independent review/promotion: factory-qc-gating. Engine boundaries: agent-skill-engine-boundary.

## GlassReef Runtime Binding
- On **GlassReef Control Plane**, tenant and board routing are enforced automatically via Postgres RLS and `agentgateway.dev`.
- Use the connected MCP/Control Plane tools: `list_cards`, `create_card`, `move_card`, `comment_card`, `submit_evidence`, `submit_qa_verdict`, `request_human_approval`, `load_skill`, `propose_skill_update`, `memory_search`, and `memory_save`.
- Deterministic transition guards (`gates.py`) enforce evidence and independent QA verdicts in code before cards can move to `review` or `done`.
