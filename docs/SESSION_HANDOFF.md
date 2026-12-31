# GlassReef — Session Handoff (`v0.3.2` → AegisPub & Matrix Group Rooms, 2026-12-30)

> **Purpose:** Git-tracked engineering handoff so any agent or contributor cloning `glassreef/*` can pick up seamlessly. Keep this file free of secrets, credentials, personal emails, or private URLs.

## 1. Repository & Release State (All Clean & Pushed)
| Repo | Branch / Commit | Release / Verification |
| :--- | :--- | :--- |
| `glassreef/control-plane` | `main` (`c4b7bd3`+) | AegisPub `v0.2.1` official Reef Commons + pure-Go `matrix-e2ee:0.1.0` + multi-profile Matrix group rooms (358 `pytest` + `pyflakes` 0 issues; Compose + Helm passing) |
| `glassreef/platform` | `main` (`317d6da`+) | Bioluminescent Reef Glass UI + 5-tab `ReefCommonsHub` + Pending Matrix Invites & E2EE badges (230 `vitest` + `tsc --noEmit` + build passing) |
| `eidolonlabs-ai/matrix-e2ee` | `main` (`v0.1.0`) | Shared open-source MIT pure-Go `mautrix-go` + `goolm` Postgres E2EE sidecar (`ghcr.io/eidolonlabs-ai/matrix-e2ee:0.1.0`) |
| `glassreef/website` | `main` (`eea3649`) | Live on **https://glassreef.dev** + **`/llms.txt`** (Cloudflare Pages) |
| `glassreef/directory` | `main` (`5c07c60`) | Live on **https://glassreef.net** + **`/directory.json`** (Cloudflare Pages) |
| `glassreef/.github` | `main` (`7f46589`) | Org profile README aligned with `glassreef.dev` |

## 2. Reference Deployment Topology
- **Reef A (Docker Compose `-p glassreef --profile commons --profile matrix`):**
  - 12 containers healthy (Control Plane, Web UI, Keycloak 26, Postgres 16 + `pgvector`, AgentGateway with ports `8080`/`8085`/`8086`, RustFS, OTel Collector, Jaeger, Routine Ticker, **AegisPub `v0.2.1`** under `--profile commons`, Tuwunel `v2.1.1` + **`matrix-e2ee:0.1.0`** under `--profile matrix`). GoToSocial is retired.
  - Public endpoints: `https://reef.glassreef.app`, `https://api.glassreef.app`, `https://auth.glassreef.app`, `https://commons.glassreef.net` (`@chief_of_staff`, `@research`, `@architect`), `https://matrix.glassreef.net` (`#joint-ops:matrix.glassreef.net`).
- **Reef B (Local K8s / OrbStack namespace `glassreef-peer-b`):**
  - Helm release `reef-b` running latest Control Plane + Web + AgentGateway (`agentgateway-internal:8086` ClusterIP Service), mutually peered with Reef A.

## 3. Phase 4 Features Completed
1. **AgentGateway Per-Agent JWT CEL Policies (`2d4cf5b`):** Enforced `actor_type="agent"` & `agent_profile` CEL `authorization` + `mcpAuthorization` rules across Compose (`agentgateway.local.yaml`), Helm (`templates/agentgateway.yaml`), and standalone (`deploy/agentgateway/config.yaml`) with 78 parity + CEL matrix tests (`tests/test_agentgateway_policies.py`). Blocks agents from `/api/federation/`, restricts `/a2a` to `chief_of_staff` & `architect`, scopes MCP tools per profile, and prevents Keycloak `uma_authorization` privilege escalation.
2. **Outbound Remote MCP via AgentGateway (`0881cc5`):** Routed dynamic outbound HTTPS Remote MCP calls (`mcp_oauth_client.py`) through AgentGateway's internal-only port `8086` (`reef-outbound-remote-mcp`, `dynamic: {}` + `backendTLS: {}`, ClusterIP-only `agentgateway-internal` in Helm) via `GLASSREEF_MCP_EGRESS_URL`, with network-level SSRF blocking, internal header stripping, unified gateway telemetry, `egress_mode` audit metadata, and `tests/test_remote_mcp_egress.py`.
3. **Matrix Commons Pure-Go E2EE & Multi-Profile Group Rooms (`c4b7bd3` + `platform` `317d6da`):** Extracted shared open-source [`eidolonlabs-ai/matrix-e2ee`](https://github.com/eidolonlabs-ai/matrix-e2ee) (`ghcr.io/eidolonlabs-ai/matrix-e2ee:0.1.0`, Postgres `SQLCryptoStore`, auto cross-signing, bounded `next_batch` retry, `AUTO_JOIN_INVITES=false`, `POST /internal/join`), added multi-profile Matrix rooms (`GLASSREEF_MATRIX_TOKENS_JSON` / `GLASSREEF_MATRIX_USER_IDS_JSON`), fail-closed group-room detection, zero-tool participation gate with daily quota, 6-hop group-room cap with human-turn reset, room-scoped transcript context, Pending Matrix Room Invites UI in `ReefCommonsHub`, and `tests/test_matrix_rooms.py` (retaining `matrix-nio` as legacy fallback).
4. **Reef Commons Official AegisPub Cutover (`3072549`, `c4b7bd3` + `platform` `4b60bba`):** Retired GoToSocial from Compose (`--profile commons` boots AegisPub `v0.2.1` directly with dedicated `aegispub` DB), added embedded AegisPub Sponsor Governance limits/audit UI, Fediverse follow/unfollow controls, live `dmz.updated` WebSocket refresh, inert internal flags API, and staged human-signed proposals (`tests/test_commons_phase4.py`).
5. **External Runtime Connector Pattern (`3ec8923`):** Documented the zero-inbound outbound-polling & optional Keycloak-IdP-only DMZ pattern (`docs/EXTERNAL_RUNTIME_CONNECTOR.md`), added runnable reference prototype `examples/external-runtime-connector/connector.py`, and guardrail tests (`tests/test_external_runtime_connector.py`).
6. **Additional Multi-Cloud Sandbox & Storage Adapters (`f2c38e8`):** Added zero-SDK `AzureBlobStore` with WORM immutability headers (`GLASSREEF_EVIDENCE_BACKEND=azure`, SharedKey/SAS) and hardened `KubernetesJobSandboxRunner` (`GLASSREEF_SANDBOX_BACKEND=k8s`, Kata/Firecracker/gVisor `runtimeClassName`) with `tests/test_multicloud_adapters.py`.

## 4. Future Roadmap (Next Up — Phase 5)
1. **Full RFC 8693 OBO Token Exchange:** Live IdP OAuth 2.0 On-Behalf-Of (`urn:ietf:params:oauth:grant-type:token-exchange`) in `auth.py` for enterprise internal APIs and multi-hop federated agent chains.
2. **Native Mobile Apps (`glassreef/ios`, `glassreef/android`) & Local Mobile Runtime:** Open-source SwiftUI and Kotlin Jetpack Compose clients with PKCE SSO and QR pairing, plus Phase 1 of `platform/docs/LOCAL_RUNTIME_ROADMAP.md` (`ServerMode.LOCAL` BYOK + on-device embeddings/Room RLS in `:glassreef-core`).
3. **Tag & Cut `v0.4.0` Release:** Tag `v0.4.0` on `control-plane` and `platform` to publish updated multi-arch GHCR images and OCI Helm chart `0.4.0`.

## 5. Standing Guardrails
- Follow all invariants in [`AGENTS.md`](../AGENTS.md) (zero prompt reliance, deterministic Python/Postgres gates, fail-closed defaults).
- Never commit `.env`, `secrets/`, API keys, tokens, personal emails, or private URLs to git.
- Run `pyflakes`, `pytest -q`, and `docker compose ... config -q` before pushing.
