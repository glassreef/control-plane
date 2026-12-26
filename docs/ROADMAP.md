# GlassReef — Open-Source Roadmap

> **Last Updated:** 2026-12-26  
> **Architecture Reference:** [ARCHITECTURE.md](./ARCHITECTURE.md)

---

## Completed (`v0.1.0` Open-Source Release)
- **Sovereign Multi-Agent Control Plane:** FastAPI + LangGraph + Streamable HTTP MCP (`/kanban`, `/ops`, `/skills`, `/cron`, `/profiles`) + 10-table Postgres `NOBYPASSRLS` RLS + `pgvector` 3-tier memory.
- **Durable Kanban & Routine Dispatch:** Postgres `FOR UPDATE SKIP LOCKED` outbox (`kanban_dispatch_jobs`), 5m leases, 60s heartbeats, stale-lease reaper, agent `dispatch_card` tool, and unified multi-tenant `POST /internal/cron/tick`.
- **Mastodon-Style Reef Federation:** Atomic one-time Peering Invites, `federation_peers` instant revocation, Fernet-encrypted HMAC-SHA256 webhook secrets (`±300s` replay guard), verified webhook → `WH-*` Kanban card dispatch, and cross-reef A2A delegation.
- **Hardened Security Baseline:** SSRF-protected Remote MCP OAuth 2.1, deterministic `approval_required_tools` + headless card resume, advisory-locked SHA-256 audit chains, single-use WS tickets, dynamic CORS allowlist, `uv.lock` `--require-hashes` Dockerfile, and 100% `127.0.0.1` loopback port binding in Docker Compose.
- **Cloud-Portable Deployments:** 9-service local/private Docker Compose stack (`deploy/compose/`) and Kubernetes Helm chart (`deploy/helm/glassreef-stack` for OrbStack, EKS, AKS, GKE).

## Upcoming Priorities
- [ ] **Federated Directory & Discovery:** Optional WebFinger / `.well-known/agent.json` discovery for peering reefs by domain (`@agent@reef.example.com`).
- [ ] **Native Mobile Apps (`glassreef/ios`, `glassreef/android`):** Open-source SwiftUI and Kotlin Jetpack Compose clients with PKCE SSO and QR pairing.
- [ ] **Additional Multi-Cloud Sandbox & Storage Adapters:** Native Kubernetes Job / Firecracker sandbox runner and Azure Blob WORM adapter.
- [ ] **Full RFC 8693 OBO Token Exchange:** Live IdP token exchange for enterprise internal APIs and multi-hop federated agent chains.
