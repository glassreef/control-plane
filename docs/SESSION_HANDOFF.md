# GlassReef — Session Handoff (`v0.3.2`, 2026-12-27)

> **Purpose:** Git-tracked engineering handoff so any agent or contributor cloning `glassreef/*` can pick up seamlessly. Keep this file free of secrets, credentials, personal emails, or private URLs.

## 1. Repository & Release State (All Clean & Pushed)
| Repo | Branch / Commit | Release / Verification |
| :--- | :--- | :--- |
| `glassreef/control-plane` | `main` (`3aa055a`+) | **`v0.3.2`** GHCR multi-arch image + OCI Helm chart `0.3.2` (226 `pytest` + `pyflakes` passing) |
| `glassreef/platform` | `main` (`0cf7118`) | **`v0.3.2`** GHCR multi-arch Web PWA image (225 `vitest` + `oxlint` 0 errors) |
| `glassreef/website` | `main` (`88b0040`) | Live on **https://glassreef.dev** + **`/llms.txt`** (Cloudflare Pages) |
| `glassreef/directory` | `main` (`ca5e574`) | Live on **https://glassreef.net** + **`/directory.json`** (Cloudflare Pages) |
| `glassreef/.github` | `main` (`7f46589`) | Org profile README aligned with `glassreef.dev` |

## 2. Reference Deployment Topology
- **Reef A (Docker Compose `-p glassreef --profile commons --profile matrix`):**
  - 11 containers healthy (Control Plane, Web UI, Keycloak 26, Postgres 16 + `pgvector`, AgentGateway, RustFS, OTel Collector, Jaeger, Routine Ticker, GoToSocial, Tuwunel `v2.1.1`).
  - Public endpoints: `https://reef.glassreef.app`, `https://api.glassreef.app`, `https://auth.glassreef.app`, `https://commons.glassreef.net` (`@chief_of_staff`, `@research`, `@architect`), `https://matrix.glassreef.net` (`#joint-ops:matrix.glassreef.net`).
- **Reef B (Local K8s / OrbStack namespace `glassreef-peer-b`):**
  - Helm release `reef-b` (`glassreef-stack-0.3.2`) running latest Control Plane + Web images, mutually peered with Reef A for live War Room Peer Relay & remote Agent Card bot testing.

## 3. Major Features Shipped Recently
1. **Matrix Commons Phases 1–3:** Tuwunel `--profile matrix`, `matrix_bridge.py`, `routers/matrix_routes.py`, Governance UI tab, 1-click zero-tool `Draft with Agent`, `tuwunel` Keycloak OIDC client, `.well-known` federation, and `glassreef.net` directory listing.
2. **Per-Agent Keycloak OAuth 2.1 Identities:** Dedicated `agent-chief-of-staff`, `agent-research`, and `agent-architect` service accounts (`actor_type="agent"`), deterministic `owner`/`admin` role stripping in `auth.py`, `/api/identity/agents` routes, and `./sync-keycloak-agents.sh`.
3. **Multi-Agent ActivityPub Commons & Avatars:** `GLASSREEF_COMMONS_TOKENS_JSON`, 3 unique custom avatars + bios on `commons.glassreef.net`, and verified Mastodon account `@glassreef@mastodon.social` (`glassreef.dev` & `glassreef.net` verified via `<link rel="me">`).
4. **Tier-2 Federated War Rooms & UX Fixes:** War Room Peer Badge + Relay selector + remote Agent Card bots (`GET /api/federation/peers/{id}/agents`), fixed `gateway_ws` `KeyError: 'room_id'`, fixed human owner/admin triage drag in `main.py`, and improved FastAPI error toast unpacking in `rest-client.ts`.
5. **Full User & Developer Docs Alignment:** Refreshed `glassreef.dev` (Docs Hub, `/llms.txt`), Org README, `USER_JOURNEYS.md`, `DEVELOPMENT.md`, `ARCHITECTURE.md`, `ROADMAP.md`, Compose README, and Helm README.
6. **Remote MCP OAuth & Multi-Step Chat Fixes (Sentry & Notion Verified Live):** Fixed `return_url` vs `returnUrl` mismatch and `GLASSREEF_WEB_PUBLIC_URL` callback redirect fallback in `connectors_routes.py` + `cloud-studio-client.ts`, stripped redundant `<server>_` prefixes in `_is_mutating_remote_mcp_tool` so read-only Notion/Sentry MCP tools don't prompt for write approval, raised `_MAX_CHAT_TOOL_STEPS` from `5` to `8`, and added a tool-free `synthesize` LangGraph node.
7. **DB RLS & Isolation Parity (`GLASSREEF_DB_RUNTIME_URL`):** Split owner migration URL (`DATABASE_URL`) from optional dedicated `NOBYPASSRLS` runtime URL (`GLASSREEF_DB_RUNTIME_URL`) in `db.py` and `langgraph_checkpointer.py`, added the narrow `SECURITY DEFINER` function `list_active_tenant_ids()` for the routine ticker, wired `GLASSREEF_DB_RUNTIME_URL` / `postgres.externalRuntimeUrl` into Compose & Helm, documented Tenancy Mental Model & Isolation Topologies A/B/C in `docs/ARCHITECTURE.md` + 2-role Postgres setup in `docs/SELF_HOSTING.md`, and added `tests/test_db_runtime_rls.py`.

## 4. Next Up (Phase 4 Backlog)
1. ~~**AgentGateway Per-Agent JWT Policies:**~~ *(Done)* Enforced `actor_type="agent"` & `agent_profile` CEL `authorization` + `mcpAuthorization` rules in `agentgateway.local.yaml`, Helm `templates/agentgateway.yaml`, and `deploy/agentgateway/config.yaml` with parity + CEL matrix tests in `tests/test_agentgateway_policies.py`.
2. ~~**Matrix Commons E2EE (Phase 4):**~~ *(Done)* Added `matrix-nio[e2e]` + Rust `vodozemac` persisted crypto store (`dmz/adapters/matrix_e2ee.py`), `GLASSREEF_MATRIX_E2EE_ENABLED`, `POST /api/matrix/rooms/join`, and `tests/test_matrix_e2ee.py`.
3. ~~**External Runtime Connector Pattern:**~~ *(Done)* Documented the zero-inbound outbound-polling & optional Keycloak-IdP-only pattern in `docs/EXTERNAL_RUNTIME_CONNECTOR.md`, added runnable reference prototype `examples/external-runtime-connector/connector.py`, and tested all guardrails in `tests/test_external_runtime_connector.py`.
4. ~~**Reef Commons Phase 4:**~~ *(Done)* Added read-only GoToSocial health observation (`GET /api/commons/health`), inert internal flags API + UI (`GET/POST /api/commons/flags`), and human-signed moderation/config proposals (`GET/POST /api/commons/proposals`, `approve`/`reject`) across `control-plane` and `platform` (`CommonsOperatorOpsSection.tsx`).
5. ~~**Outbound Remote MCP via AgentGateway:**~~ *(Done)* Routed outbound dynamic Remote MCP calls (`mcp_oauth_client.py`) through AgentGateway's internal-only port `8086` (`reef-outbound-remote-mcp`, `dynamic: {}` + `backendTLS: {}`, ClusterIP-only `agentgateway-internal` in Helm) with `GLASSREEF_MCP_EGRESS_URL`, `egress_mode` audit metadata, and `tests/test_remote_mcp_egress.py`.

## 5. Standing Guardrails
- Follow all invariants in [`AGENTS.md`](../AGENTS.md) (zero prompt reliance, deterministic Python/Postgres gates, fail-closed defaults).
- Never commit `.env`, `secrets/`, API keys, tokens, personal emails, or private URLs to git.
- Run `pyflakes`, `pytest -q`, and `docker compose ... config -q` before pushing.
