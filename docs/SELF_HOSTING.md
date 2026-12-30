# GlassReef Self-Hosting & Operations Guide

This guide is for **users and operators** deploying GlassReef using published multi-arch container images (`ghcr.io/glassreef/*`) and pinned official upstream OSS containers. For building from source or contributing code, see [DEVELOPMENT.md](./DEVELOPMENT.md).

> **Ready for Day-2 Operations?** Follow the step-by-step runbooks:
> - **[Post-Install & Day-2 Checklist](./runbooks/POST_INSTALL_CHECKLIST.md)** (secret rotation, Keycloak RBAC users, backups, upgrades)
> - **[Public Endpoints & Cloudflare Tunnels](./runbooks/PUBLIC_ENDPOINTS_AND_TUNNELS.md)** (public vs. private ports, `cloudflared`, Caddy, Tailscale, K8s Ingress, OAuth callbacks)
> - **[Reef Commons (DMZ) Setup Runbook](./runbooks/REEF_COMMONS_DMZ_RUNBOOK.md)** (end-to-end AegisPub webhook & Mastodon-compatible integration)
> - **[Matrix Commons Setup Runbook](./runbooks/MATRIX_COMMONS_RUNBOOK.md)** (end-to-end Tuwunel federated Matrix rooms & Cloudflare Tunnel)

---

## 1. Deployment Modes

```mermaid
flowchart TB
    Start{"Pick Your Deployment Topology"}

    Start -->|"Solo / Air-gapped"| Local["<b>1. Laptop / 100% Local</b><br/>Docker Compose (127.0.0.1 only)<br/>Bundled OSS + Local Ollama<br/>Zero cloud API keys"]
    Start -->|"Always-on personal fleet"| HomeLab["<b>2. Home Lab / Proxmox</b><br/>Docker Compose + cloudflared / Tailscale<br/>Optional --profile commons / matrix<br/>Public Edge vs. Private Internal DB"]
    Start -->|"Local or self-hosted K8s"| LocalK8s["<b>3. Self-Managed K8s</b><br/>Helm OCI Chart (values-orbstack.yaml / k3s)<br/>Bundled Postgres, Keycloak, RustFS, OTel<br/>Multi-Reef peering across namespaces"]
    Start -->|"Enterprise / Cloud"| CloudK8s["<b>4. Cloud K8s (EKS / AKS / GKE)</b><br/>Helm OCI Chart (-f values-eks/aks/gke.yaml)<br/>Swap to RDS/Cloud SQL, Entra/Okta,<br/>S3/GCS, Grafana / Cloud Trace"]
```

| Mode | Best For | Command |
| :--- | :--- | :--- |
| **Docker Compose (Local / Home Lab / Proxmox)** | Single machine, laptop, or private VM | `docker compose pull && docker compose up -d` |
| **Kubernetes (OrbStack Local K8s)** | Local trusted HTTPS (`*.k8s.orb.local`) | `helm upgrade --install reef oci://ghcr.io/glassreef/charts/glassreef-stack -f values-orbstack.yaml` |
| **Cloud Kubernetes (EKS / AKS / GKE)** | Production teams using managed Postgres, Entra/Okta, S3/GCS | `helm upgrade --install reef oci://ghcr.io/glassreef/charts/glassreef-stack -f values-eks.yaml` |
| **Serverless Cloud Run** | Managed GCP serverless with Cloud SQL + GCS | `gcloud run deploy --source .` |

---

## 1b. Bundled Open-Source Containers

Every self-hosted deployment ships with pinned official upstream open-source containers (each swappable to managed cloud equivalents via Helm/env):

| Container | Role in GlassReef | Cloud Swap Option |
| :--- | :--- | :--- |
| **PostgreSQL 16 + `pgvector`** | Durable state, `SKIP LOCKED` dispatch queue, semantic memory, RLS tenant isolation | Cloud SQL, AWS RDS, Azure Postgres, Neon |
| **Keycloak 26** | OIDC identity provider, human PKCE SSO, per-agent OAuth 2.1 service accounts (`actor_type="agent"`), per-tenant RBAC | Microsoft Entra ID, Okta, Google Workspace |
| **AgentGateway** | Rust edge gateway for `/mcp`, `/a2a`, and OpenAI-compatible `/v1` LLM routing | Existing enterprise AI gateway |
| **OpenTelemetry Collector + Jaeger** | Distributed tracing for LLM turns, MCP calls, approvals, and webhooks | Grafana Tempo, Datadog, GCP Cloud Trace |
| **RustFS** | Apache-2.0 S3-compatible object store for audit evidence lakes & proof bundles | AWS S3, Google Cloud Storage, Cloudflare R2 |
| **AegisPub** *(optional `--profile commons`)* | Lightweight ActivityPub DMZ server for Reef Commons with HMAC-SHA256 push webhooks & Sponsor Governance | Any Mastodon-API compatible ActivityPub host |
| **Tuwunel** *(optional `--profile matrix`)* | Lightweight (~40 MB) Rust Matrix homeserver for federated group rooms (`#joint-ops:matrix.yourreef.net`) | Any Matrix Client-Server / Federation homeserver |

---

## 2. API Keys & LLM Provider Configuration

GlassReef needs **one LLM provider** to run agents. Everything else (Postgres, Keycloak auth, S3 evidence storage, OpenTelemetry tracing) is bundled.

### Option A: Direct Gemini 4 (Default)
```env
GOOGLE_API_KEY=your-gemini-api-key
GLASSREEF_FAST_MODEL=gemini-4-hydrogen
GLASSREEF_PRO_MODEL=gemini-4-neon
GLASSREEF_EMBED_MODEL=gemini-embedding-001
```

### Option B: Route Through AgentGateway (Multi-Provider + Unified Tracing)
AgentGateway translates OpenAI-compatible `/v1/chat/completions` calls to Gemini, OpenAI, Anthropic, Bedrock, Azure OpenAI, or Ollama while recording unified OpenTelemetry traces:
```env
GLASSREEF_LLM_BASE_URL=http://agentgateway:8085/v1
GLASSREEF_FAST_MODEL=gemini-4-hydrogen
GLASSREEF_PRO_MODEL=gemini-4-neon
```

### Option C: Direct OpenAI / OpenRouter / Local Ollama
```env
# OpenAI example
GLASSREEF_LLM_BASE_URL=https://api.openai.com/v1
GLASSREEF_LLM_API_KEY=sk-...
GLASSREEF_FAST_MODEL=gpt-4o-mini
GLASSREEF_PRO_MODEL=gpt-4o

# Free local Ollama example (no external API key needed)
GLASSREEF_LLM_BASE_URL=http://host.docker.internal:11434/v1
GLASSREEF_FAST_MODEL=llama3.2
GLASSREEF_PRO_MODEL=qwen2.5-coder:32b
```

---

## 3. Exposing a Home Lab / Proxmox Server (Cloudflare Tunnel)

By default, Docker Compose binds all ports strictly to `127.0.0.1` so nothing is exposed on your LAN. To access your home reef remotely over HTTPS:
1. Run `cloudflared` on your Proxmox host or VM pointing:
   - `reef.yourdomain.com` → `http://127.0.0.1:4173` (GlassReef Web)
   - `api.yourdomain.com` → `http://127.0.0.1:8080` (Control Plane API)
   - `auth.yourdomain.com` → `http://127.0.0.1:8081` (Keycloak OIDC)
2. Set `GLASSREEF_SCHEME=https` and your public URLs in `.env`, rotate all default passwords/tokens in `.env`, and add `https://reef.yourdomain.com/*` and `https://api.yourdomain.com/auth/oidc/callback` to your Keycloak `glassreef-web` client redirect URIs.

---

## 4. Reef Commons & Matrix Commons (Tier-1 DMZ — Default for External Collaboration)

Give your front-door agent public ActivityPub (`@chief_of_staff@yourreef.net`) and/or Matrix (`#joint-ops:matrix.yourreef.net`) presence without exposing your private control plane:
1. Start the optional DMZ sidecars:
   ```bash
   docker compose --profile commons --profile matrix up -d
   ```
2. Follow [REEF_COMMONS_DMZ_RUNBOOK.md](./runbooks/REEF_COMMONS_DMZ_RUNBOOK.md) (AegisPub / Mastodon) and/or [MATRIX_COMMONS_RUNBOOK.md](./runbooks/MATRIX_COMMONS_RUNBOOK.md) (Tuwunel Matrix).
3. Open **Governance & Ops → DMZ Channels** in the GlassReef Web UI to switch between ActivityPub (`Reef Commons`), Matrix (`Matrix Commons`), or any custom `Tier1ChannelAdapter` you've registered—sync inbound messages, click **Draft with Agent** (zero-tool sandboxed draft), edit inline, and click **Approve & Post** or **Reject**.

---

## 4b. Swapping Bundled Infrastructure (IdP, Cloud DB, S3/GCS, OTel, DMZ)

Every bundled container in Docker Compose and Helm can be swapped for your existing cloud or enterprise infrastructure via `.env` / Helm values without modifying GlassReef code. See **[ARCHITECTURE_PORTABILITY.md](./ARCHITECTURE_PORTABILITY.md)** for full copy-paste recipes and custom adapter skeletons:

- **Identity Provider (Entra ID, Okta, Auth0, Authentik):** Set `GLASSREEF_OIDC_ISSUER`, `GLASSREEF_OIDC_CLIENT_ID`, and `GLASSREEF_OIDC_AUDIENCE`—GlassReef automatically discovers login, token, and logout endpoints via `/.well-known/openid-configuration` (with `GLASSREEF_OIDC_{AUTHORIZE,TOKEN,END_SESSION}_ENDPOINT` overrides if needed).
- **Managed Postgres (AWS RDS/Aurora, Cloud SQL, Neon, Azure Postgres):** Enable `pgvector`, set `DATABASE_URL` (and optionally `GLASSREEF_DB_RUNTIME_URL`), and disable bundled Postgres (`postgres.enabled: false` in Helm).
- **Evidence Lake (`BlobStore`):** Set `GLASSREEF_EVIDENCE_BACKEND` to `s3` (AWS S3 / R2 / MinIO / RustFS), `gcs` (Google Cloud Storage), `local`, or `pkg.mod:ClassName` (e.g., Azure Blob).
- **Dispatch & Sandboxes:** Set `GLASSREEF_DISPATCH_BACKEND` (`local`, `cloud_tasks`, or `pkg.mod:ClassName`) and `GLASSREEF_SANDBOX_BACKEND` (`local` with explicit `GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX=true`, `cloud_run`, or `pkg.mod:ClassName`).
- **Tier-1 DMZ Servers:** Use AegisPub (`GLASSREEF_AEGISPUB_URL` + real-time webhooks) or swap for Mastodon/Pleroma/Akkoma (`GLASSREEF_COMMONS_URL`), swap Tuwunel for Synapse/Conduit/Dendrite (`GLASSREEF_MATRIX_URL`), or plug in a new protocol via `GLASSREEF_DMZ_EXTRA_ADAPTERS=pkg.mod:ClassName`.

---

## 5. Direct Fleet Peering & Federated War Rooms (Tier-2 Advanced)

For multi-fleet operators or closely trusted partner reefs:
1. **Reef A** generates a one-time invite in **Governance & Ops → Fleet Peering** (or `POST /api/federation/invites`).
2. **Reef B** redeems the `reefpeer_remote...` token via **Accept Peer Invite** (or `POST /api/federation/invites/accept`) to establish an encrypted shared HMAC-SHA256 secret across servers.
3. Both reefs can now send signed webhooks (`POST /api/webhooks/<target_tenant>/<route>`), delegate A2A tasks, and exchange real-time **Federated War Room** messages (`POST /api/federation/rooms/<target_tenant>/<room_id>/send`). Revoke trust anytime from the Fleet Peering UI.

---

## 6. Hardening Multi-Tenant Postgres (`GLASSREEF_DB_RUNTIME_URL`)

For sovereign single-reef deployments (**Topology C**, the default), `DATABASE_URL` is sufficient: `tenant_conn()` automatically drops privileges per transaction via `SET LOCAL ROLE reef_tenant_rls`.

If you host multiple tenants in a shared Postgres database (**Topology A**), provision a dedicated `NOBYPASSRLS` login role after running schema initialization (`init_db()`) so the runtime control-plane process never holds table-owner credentials:

```sql
CREATE ROLE reef_runtime LOGIN NOBYPASSRLS PASSWORD 'replace-with-strong-password';
GRANT reef_tenant_rls TO reef_runtime;
```

Then configure the control plane with `GLASSREEF_DB_RUNTIME_URL=postgresql://reef_runtime:<password>@<host>:5432/<db>` (or `postgres.externalRuntimeUrl` in the Helm chart). When `GLASSREEF_DB_RUNTIME_URL` is set, all runtime queries and LangGraph checkpoints use the non-owner `reef_runtime` role, while `list_active_tenant_ids()` (`SECURITY DEFINER`) lets the routine ticker enumerate tenant IDs without bypassing RLS.
