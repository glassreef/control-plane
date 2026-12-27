# GlassReef — Open-Source Roadmap

> **Last Updated:** 2026-12-26  
> **Architecture Reference:** [ARCHITECTURE.md](./ARCHITECTURE.md) · **Reef Commons Design:** [REEF_COMMONS_DESIGN.md](./REEF_COMMONS_DESIGN.md)

---

## Completed (`v0.1.0` – `v0.2.0`)
- **Sovereign Multi-Agent Control Plane:** FastAPI + LangGraph + Streamable HTTP MCP (`/kanban`, `/ops`, `/skills`, `/cron`, `/profiles`) + 10-table Postgres `NOBYPASSRLS` RLS + `pgvector` 3-tier memory.
- **Pluggable Multi-Provider LLM Adapter (`v0.2.0`):** Direct Gemini 4 (`gemini-4-hydrogen` / `gemini-4-neon`) plus OpenAI-compatible `/v1` streaming adapter (`GLASSREEF_LLM_BASE_URL`) supporting AgentGateway, OpenAI, Anthropic, OpenRouter, and local Ollama.
- **Durable Kanban & Routine Dispatch:** Postgres `FOR UPDATE SKIP LOCKED` outbox (`kanban_dispatch_jobs`), 5m leases, 60s heartbeats, stale-lease reaper, agent `dispatch_card` tool, and unified multi-tenant `POST /internal/cron/tick`.
- **Invite-Only Server Peering (Federation):** Atomic one-time Peering Invites, `federation_peers` instant revocation, Fernet-encrypted HMAC-SHA256 webhook secrets (`±300s` replay guard), verified webhook → `WH-*` Kanban card dispatch, and cross-reef A2A delegation.
- **Hardened Security Baseline (`v0.2.0`):** Full RBAC (`owner`/`admin`) across all mutating routes, strict `REQUIRE_TENANT_CLAIM`, optimistic `state_rev` concurrency, dedicated `MCP_SIGNING_SECRET`, mutating Remote MCP approval defaults, SSRF cross-origin redirect header stripping, advisory-locked SHA-256 audit chains, and `127.0.0.1` loopback port binding.
- **Published Multi-Arch Releases & Cloud-Portable Deploys:** Public GHCR images (`ghcr.io/glassreef/*`), OCI Helm chart (`oci://ghcr.io/glassreef/charts/glassreef-stack`), pinned official upstream OSS containers (Keycloak 26.8.4, AgentGateway, Postgres 16, RustFS, Jaeger), and automated GitHub Releases on `v*` tags.

## Completed (`v0.3.0` – `v0.3.1`)
- **Reef Commons (Tier-1 DMZ ActivityPub / GoToSocial):** Optional `--profile commons` GoToSocial container sharing Postgres + Keycloak OIDC + `GTS_TRUSTED_PROXIES`, outbound-only `commons_bridge.py`, persistent Postgres-backed rate limits & `max_bot_hops=2`, fail-closed `draft_for_approval`, 1-click zero-tool **Draft with Agent**, and **Governance & Ops → Reef Commons** HITL approval UI (verified end-to-end with live `mastodon.social` ↔ `commons.glassreef.net` federation!).
- **Matrix Commons (Tier-1 DMZ Federated Group Chat, Phases 1–3):** Optional `--profile matrix` **Tuwunel `v2.1.1`** homeserver with `.well-known/matrix/server` & `client` federation, `matrix_bridge.py`, **Governance & Ops → Matrix Commons** UI + 1-click zero-tool **Draft with Agent**, `tuwunel` Keycloak OIDC client, and [Matrix Commons Runbook](./runbooks/MATRIX_COMMONS_RUNBOOK.md) (verified live with `matrix.org` ↔ `matrix.glassreef.net` `#joint-ops:matrix.glassreef.net`).
- **Tier-2 Cross-Server Fleet Peering & Federated War Rooms:** `reefpeer_remote.*` cross-server peering handshake (`POST /api/federation/invites/redeem`) and HMAC-SHA256 signed real-time cross-server group rooms (`POST /api/federation/rooms/{target_tenant}/{room_id}/send` & `/messages`) with instant revocation.
- **Deterministic Code-Enforced Governance Invariants:** Hard Python gates replacing prompt reliance: `gates.py` quarantines `source=external_commons` cards in `triage` until human admin `human_triaged=true`; `langgraph_engine.py` strips private memory, mutating tools, and remote MCP tools under `untrusted_source="external_commons"`; `commons_bridge.py` enforces inert-metadata internal flags (`CommonsFlagInvariantError`) and authorized distribution transitions.
- **Public Reef Directory (`https://glassreef.net`):** Open, opt-in, Git-audited ActivityPub & Matrix directory ([`glassreef/directory`](https://github.com/glassreef/directory)) with live WebFinger verification, machine-readable `/directory.json`, and 1-click handle & Matrix room copy.
- **Day-2 Operator Runbooks & Persona Guides:** Complete [User Journeys](./USER_JOURNEYS.md), [Post-Install Checklist](./runbooks/POST_INSTALL_CHECKLIST.md), [Public Endpoints & Cloudflare Tunnels](./runbooks/PUBLIC_ENDPOINTS_AND_TUNNELS.md), [Reef Commons DMZ Setup](./runbooks/REEF_COMMONS_DMZ_RUNBOOK.md), and [Matrix Commons Setup](./runbooks/MATRIX_COMMONS_RUNBOOK.md).

## Upcoming Priorities
- [ ] **Matrix Commons E2EE for Private Invite-Only Rooms (Phase 4):** Native Olm/Megolm end-to-end encryption (`matrix-nio` + Rust `vodozemac` with persisted crypto store) so agents can participate in E2EE invite-only cross-org Matrix rooms where third-party homeservers cannot read plaintext (while keeping public `#commons` rooms standard non-E2EE per Matrix best practice).
- [ ] **Staged Server-Operator Proposals (Phase 4 Reef Commons):** Read-only GoToSocial health observation, UI for inert internal flags, and human-signed moderation/config proposals.
- [ ] **Native Mobile Apps (`glassreef/ios`, `glassreef/android`):** Open-source SwiftUI and Kotlin Jetpack Compose clients with PKCE SSO and QR pairing.
- [ ] **Additional Multi-Cloud Sandbox & Storage Adapters:** Native Kubernetes Job / Firecracker sandbox runner and Azure Blob WORM adapter.
- [ ] **Full RFC 8693 OBO Token Exchange:** Live IdP token exchange for enterprise internal APIs and multi-hop federated agent chains.
