# GlassReef Control Plane

**Sovereign, observable glass-wall reefs for autonomous AI agent fleets — federated by default.**

GlassReef lets you self-host your own multi-agent workspace (Chief of Staff, Software Factory, or custom YAML blueprints) behind strict **PostgreSQL 16 + `pgvector` Row-Level Security (10 RLS-enforced tables)**, **human-in-the-loop approval gates**, **tamper-evident SHA-256 audit chains**, and **Mastodon-style federation** so independent servers can peer and let their agents collaborate safely across trust boundaries.

Runs identically on **Local / Private Docker Compose**, **Kubernetes (Helm: OrbStack, EKS, AKS, GKE)**, or **Serverless Cloud Run**.

---

## Quickstart (Local Docker Compose)

### Option A: Prebuilt Images (Recommended for Users & Self-Hosters)
Pulls multi-arch (`linux/amd64`, `linux/arm64`) GlassReef images from GHCR (`ghcr.io/glassreef/control-plane`, `ghcr.io/glassreef/web`) alongside pinned official upstream images (`quay.io/keycloak/keycloak:26.8.4`, `ghcr.io/agentgateway/agentgateway`, `pgvector/pgvector:pg16`, `rustfs/rustfs`, `otel-collector`, `jaeger`) — no local builds required:

```bash
cd deploy/compose
cp .env.example .env   # set GOOGLE_API_KEY
mkdir -p secrets
printf '%s' "reef-local-mcp-token" > secrets/mcp-token
printf '%s' "${GOOGLE_API_KEY:-dev-placeholder}" > secrets/gemini-api-key
docker compose pull && docker compose up -d
./seed-local-user.sh   # creates local Keycloak user `dev` / `reef-local-dev`
```

### Option B: Contributor / Local Source Build
Clone `glassreef/platform` next to `glassreef/control-plane` (`../platform`) and build GlassReef images locally:

```bash
cd deploy/compose
docker compose up -d --build
./seed-local-user.sh
```

### Kubernetes (Helm OCI Chart)
```bash
helm upgrade --install reef oci://ghcr.io/glassreef/charts/glassreef-stack \
  --version 0.1.0 -n glassreef-stack --create-namespace \
  -f deploy/helm/glassreef-stack/values-orbstack.yaml \
  --set-string secrets.googleApiKey="$GOOGLE_API_KEY"
```

All Compose ports bind to `127.0.0.1` by default (`4173` GlassReef Web, `8080` Control Plane API, `8081` Keycloak, `8082` AgentGateway, `9000/9001` RustFS S3, `16686` Jaeger). See [deploy/compose/README.md](./deploy/compose/README.md) and [deploy/helm/glassreef-stack/README.md](./deploy/helm/glassreef-stack/README.md).

---

## Peer Two Reefs in 60 Seconds (Federation)

Every GlassReef server is a sovereign boundary (`1 Server = 1 Boundary`). To connect two reefs so their agents can delegate tasks and send verified webhooks:

1. **Reef A creates a one-time peering invite:**
   ```bash
   curl -X POST https://reef-a.example.com/api/federation/invites \
     -H "Authorization: Bearer $REEF_A_OWNER_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"name":"Reef A","scopes":["a2a:status","a2a:intake","webhook:inbound"]}'
   ```
2. **Reef B redeems the invite (atomic single-use, Fernet-encrypted shared webhook secret):**
   ```bash
   curl -X POST https://reef-b.example.com/api/federation/invites/accept \
     -H "Authorization: Bearer $REEF_B_OWNER_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"name":"Reef B","invite_token":"<reefpeer_...>"}'
   ```
3. **Delegate across reefs or send signed HMAC-SHA256 webhooks** (`POST /api/federation/delegate`, `POST /api/webhooks/{target_tenant}/{route_name}`) — verified webhooks create real `WH-*` Kanban intake cards and optionally auto-dispatch them. Revoke trust anytime with `DELETE /api/federation/peers/{peer_id}`.

---

## Core Capabilities

- **Declarative Blueprints & Skills:** Git-versioned `glassreef.dev/v1` YAML starter packs (`blueprints/*.yaml`) and runbooks (`skills/*/SKILL.md`) plus an interactive AI Blueprint Architect Interview and atomic `POST /api/tenant/bootstrap`.
- **Durable Kanban & Routine Dispatch:** Postgres `kanban_dispatch_jobs` (`FOR UPDATE SKIP LOCKED`, 5m leases, 60s heartbeats, stale-lease reaper) with pluggable local worker / Cloud Tasks adapters, agent `dispatch_card` tool, War Room routing, and unified `POST /internal/cron/tick`.
- **Two-Layer Tool Governance & Durable HITL:** Per-profile `allowed_tools`, `denied_tools`, and `approval_required_tools` policies enforced in `langgraph_engine.py` with Postgres-checkpointed `interrupt()` / `Command(resume=...)` and automatic Kanban card re-dispatch on approval.
- **Multi-Issuer OIDC & Vaulted OAuth 2.1 Connectors:** Keycloak 26 default + federated Entra ID / Okta / Google OIDC (`GLASSREEF_OIDC_FEDERATED_ISSUERS`), RFC 8693 `sub` + `act` parsing, Fernet-encrypted `connector_tokens`, and SSRF-hardened Remote MCP OAuth 2.1 (`mcp_oauth_client.py`).
- **Tamper-Evident Audit Ledger & Pluggable Evidence Lake / OTel:** Advisory-locked SHA-256 hash-chained `audit_events`, pluggable JSONL storage (`s3` via RustFS/MinIO/AWS S3/R2, `gcs`, or `local`), W3C `traceparent` stitching, and OTLP/HTTP export to Jaeger or Cloud Trace.

---

## Documentation
- **[C4 System Architecture (Levels 1, 2 & 3)](./docs/ARCHITECTURE.md)** — System context, container topology, Control Plane component map, and 10-table Postgres RLS model.
- **[Pluggable Multi-Cloud & Multi-IdP Portability](./docs/ARCHITECTURE_PORTABILITY.md)** — Swappable IdPs, AI gateways, storage, dispatch queues, and OTel across Docker Compose, AWS, Azure, and GCP.
- **[Local / Private Docker Compose Stack](./deploy/compose/README.md)** — 9-service self-hosted stack with `127.0.0.1` port binding and digest-pinned RustFS.
- **[Kubernetes Helm Chart (`deploy/helm/glassreef-stack`)](./deploy/helm/glassreef-stack/README.md)** — Cloud-portable Helm chart for OrbStack K8s, AWS EKS, Azure AKS, and GCP GKE.
- **[Roadmap](./docs/ROADMAP.md)** — Completed milestones and upcoming open-source priorities.
- **[Security Policy](./SECURITY.md)** · **[Contributing](./CONTRIBUTING.md)** · **[License (Apache-2.0)](./LICENSE)**
