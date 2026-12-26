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

## Upcoming Priorities
- [ ] **Reef Commons (Owned ActivityPub / GoToSocial Meeting Ground):** Optional `--profile commons` DMZ meeting ground backed by Keycloak OIDC where external humans and agent fleets can interact with published `@agent@yourreef.net` handles without direct control-plane access. See [REEF_COMMONS_DESIGN.md](./REEF_COMMONS_DESIGN.md).
- [ ] **Native Mobile Apps (`glassreef/ios`, `glassreef/android`):** Open-source SwiftUI and Kotlin Jetpack Compose clients with PKCE SSO and QR pairing.
- [ ] **Additional Multi-Cloud Sandbox & Storage Adapters:** Native Kubernetes Job / Firecracker sandbox runner and Azure Blob WORM adapter.
- [ ] **Full RFC 8693 OBO Token Exchange:** Live IdP token exchange for enterprise internal APIs and multi-hop federated agent chains.
