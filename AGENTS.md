# GlassReef Control Plane (`glassreef/control-plane`) — Agent Guide

Python FastAPI + LangGraph multi-agent control plane, 5 Streamable HTTP MCP servers, PostgreSQL 16 + `pgvector` RLS state store, Reef Commons (Tier-1 DMZ ActivityPub / AegisPub + Matrix / Tuwunel + pure-Go `matrix-e2ee`) outbound bridge, Direct Fleet Peering (Tier-2), Docker Compose stack, and cloud-portable Helm chart (`oci://ghcr.io/glassreef/charts/glassreef-stack`).

> **Latest Session Handoff:** Read [`docs/SESSION_HANDOFF.md`](./docs/SESSION_HANDOFF.md) first for current repo commits, live deployment topology, recently shipped work, and the Phase 4 backlog.

---

## Core Modules
- **`main.py` + `routers/*.py`:** FastAPI application and modular domain routers (`connectors_routes`, `blueprints_routes`, `ops_routes`, `federation_routes`, `commons_routes`, `deps`).
- **`gates.py`:** Deterministic Kanban transition guards (`triage` quarantine exit, `ready`/`running` scope, `review` evidence + frozen paths, `done` independent QA `PASS` verdict). Applies to every path that sets a card's column: moves, card creation (`evaluate_creation`), and the dispatcher's own status steps in `main.py`.
- **`langgraph_engine.py` + `llm_adapter.py`:** LangGraph agent execution, per-profile tool allowlists/denylists, HITL approval interrupts, and pluggable Gemini 4 / OpenAI-compatible (`/v1` AgentGateway, OpenAI, Ollama) streaming adapter.
- **`commons_bridge.py`:** Tier-1 DMZ Reef Commons bridge — HTML stripping, `source="external_commons"` quarantine, persistent per-tenant rate limits & `max_bot_hops=2`, fail-closed `draft_for_approval`, zero-tool `generate_commons_agent_draft()`, and deterministic inert-metadata flag invariants (`attach_internal_flag`, `assert_distribution_transition_authorized`).
- **`db.py` + `state_store.py` + `audit.py` + `vault.py`:** Postgres `NOBYPASSRLS` tenant isolation, optimistic `state_rev` concurrency, advisory-locked SHA-256 audit hash chains, and Fernet token vault.
- **`deploy/compose/` & `deploy/helm/glassreef-stack/`:** Self-hosted Docker Compose (including optional `--profile commons` AegisPub and `--profile matrix` Tuwunel + `matrix-e2ee`) and cloud-portable Kubernetes Helm chart.

---

## Verification Commands (Run Before Pushing)
```bash
uv run --with pyflakes pyflakes *.py routers/*.py
PYTHONPATH=. uv run --with pytest pytest -q
docker compose -f deploy/compose/docker-compose.yml --profile commons config -q
```

---

## Non-Negotiable Governance & Security Invariants (Zero Prompt Reliance)
- **Never rely on LLM prompts to enforce safety boundaries:** Every security, moderation, or promotion rule must be enforced deterministically in Python/Postgres.
- **Inert Internal Flag Invariant:** An internal flag is inert metadata — no downstream component may use it, directly or indirectly, to alter public visibility, ranking, paid delivery, spend, or status; any such effect requires its own explicit, authorized transition (`human_moderation_decision` or bounded `authorized_safety_pause` with hard expiry).
- **DMZ Quarantine & Untrusted Tool Stripping:**
  - `source="external_commons"` Kanban cards cannot exit `triage` without human admin `human_triaged=true` (`gates.py`).
  - Turns with `untrusted_source="external_commons"` must strip private memory (`memory_search`, `memory_save`), mutating tools, and remote MCP tools in Python (`langgraph_engine.py`).
  - Zero-tool agent draft generation (`POST /api/commons/drafts/{id}/generate`) requires admin/owner RBAC and binds zero tools / zero private memory.
- **Fail-Closed Defaults:** `GLASSREEF_COMMONS_REPLY_MODE` fails closed to `draft_for_approval`; local sandbox execution fails closed (`501`) unless explicitly opted in; mutating routes require `require_tenant_admin` (`owner`/`admin`); `seed-commons-agents.sh` must never contain hardcoded default passwords or blind `|| true`.
- **Zero Secrets or Legacy Traces:** Never commit `.env`, `secrets/`, API keys, tokens, personal URLs, or legacy upstream names.
- **CI Hygiene:** Pin GitHub Actions to full 40-char commit SHAs with least-privilege `permissions`.
