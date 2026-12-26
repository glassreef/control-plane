---
name: integration-test-verification
description: Use when verifying shipped service integration paths.
version: 3.0.0
author: GlassReef
license: MIT
metadata:
  glassreef:
    category: software-development
---

# Integration Test Verification

Identify the entry point users/agents actually call, transport, services and durable state required. Exercise that shipped entry point, including invalid inputs, authorization boundaries, stale state, retry/recovery and adjacent unchanged canaries as required by the contract. Helper or mocked tests cannot certify an untested adapter.

Inspect configured interpreter, runner config, markers, fixtures, service requirements and canonical commands. Resolve collection before quoting counts. Capture collected/passed/failed/skipped/deselected/warnings and the actual exit status. Missing async plugins or skipped acceptance tests make the relevant gate incomplete. Empty launcher output is not a pass; a pipeline's final consumer exit does not report the producer's failure.

Use disposable fixtures and the sanctioned factory runner for Compose workloads. Follow software-factory-ops for the local <ops-repo>/bin/factory python invocation and current policy. Read actual JSON/logs/manifests. Do not use raw Compose lifecycle commands or redirect tests to production/another user's resources for a green result. A healthy service is not a passing test. Source baked into an image is unchanged until rebuilt; record which revision the image exercised.

Keep routine provider tests deterministic with injected doubles; genuine empty success and provider failure are separate cases. Test real transport only under authorized service/account scope. If credentials/services are unavailable, finish independent checks and report that acceptance dimension INCONCLUSIVE. Never print configuration/settings objects, credential values, or an unredacted environment dump. Record explicit safe scalars and authorized environment hashes only.

Reproduce baseline RED in an isolated checkout rather than stashing/reverting current edits. Use unique subjects/idempotency keys to avoid persistent-data contamination; do not weaken assertions to tolerate dirty state. Preserve every failing run before reruns overwrite artifacts and attribute baseline/candidate failures under the same harness.

For migrations use a disposable populated predecessor database through the real upgrade path, not create_all. Verify survivor/history rows, negative constraint probes, idempotence, rollback/future-version refusal and concurrency where relevant. Never first-trial a migration on a live database. Read references/data-and-boundary-lessons.md and disposable-compose-test-loop.md for preserved SQL, SQLite, HTTP and fixture lessons.

Before reporting record revision, exact command/configuration/environment inputs, counts/exit, artifacts, runtime/data evidence and remaining gaps. Local Compose for ai-companions proves migration/schema/service-bound logic only, not the Fly-deployed application. Native, installed, deployed and operator acceptance remain separate gates. Deployment verification applies only when separately authorized.

## GlassReef Runtime Binding
- On **GlassReef Control Plane**, tenant and board routing are enforced automatically via Postgres RLS and `agentgateway.dev`.
- Use the connected MCP/Control Plane tools: `list_cards`, `create_card`, `move_card`, `comment_card`, `submit_evidence`, `submit_qa_verdict`, `request_human_approval`, `load_skill`, `propose_skill_update`, `memory_search`, and `memory_save`.
- Deterministic transition guards (`gates.py`) enforce evidence and independent QA verdicts in code before cards can move to `review` or `done`.
