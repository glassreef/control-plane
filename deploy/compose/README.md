# GlassReef — Local / Private Docker Compose Stack

Run the entire GlassReef stack locally or on a private LAN/on-prem Linux/macOS host with **zero cloud dependencies** (only an optional `GOOGLE_API_KEY` for live Gemini turns).

## Quickstart

### 1. Prebuilt Images (End-Users & Self-Hosters — No Source Build)
Pulls published multi-arch images (`ghcr.io/glassreef/control-plane`, `ghcr.io/glassreef/web`) plus pinned official upstream OSS containers (`quay.io/keycloak/keycloak:26.8.4`, `ghcr.io/agentgateway/agentgateway`, `pgvector/pgvector:pg16`, `rustfs/rustfs`, `otel-collector`, `jaeger`):

```bash
cd deploy/compose
cp .env.example .env
# Edit .env and set GOOGLE_API_KEY (and GLASSREEF_HOST if exposing on LAN/private DNS)

# Create local secret files for agentgateway (gitignored)
mkdir -p secrets
printf '%s' "${GLASSREEF_MCP_TOKEN:-reef-local-mcp-token}" > secrets/mcp-token
printf '%s' "${GOOGLE_API_KEY:-dev-placeholder}" > secrets/gemini-api-key

# Pull & boot the stack (vault-key-init auto-generates a 32-byte Fernet master key on first boot)
docker compose pull && docker compose up -d

# Seed the local Keycloak operator (`dev` / `reef-local-dev`)
./seed-local-user.sh
```

### 2. Contributor / Local Dev Build (From Source)
When hacking on `control-plane` or `../platform` locally, rebuild the two GlassReef services from source while keeping upstream OSS containers pinned:

```bash
docker compose up -d --build
```

## Local Endpoints (Bound to `${GLASSREEF_BIND_ADDR:-127.0.0.1}`)

| Service | URL | Notes |
| :--- | :--- | :--- |
| **GlassReef Web UI** | http://localhost:4173 | Connect to `http://localhost:8080` |
| **Control Plane API** | http://localhost:8080/api/health | FastAPI + LangGraph + 5 MCP servers |
| **Keycloak Admin / OIDC** | http://localhost:8081 | Admin: `admin` / `reef-local-admin` (realm `reef`) |
| **AgentGateway** | http://localhost:8082 | Unified `/mcp`, `/a2a`, `/v1` edge |
| **RustFS S3 Console** | http://localhost:9001 | Apache-2.0 S3 API on `:9000` (`reef-s3-admin` / `reef-local-s3-pass`, bucket `reef-evidence`) |
| **OTel Collector** | http://localhost:4318 | OTLP HTTP `:4318` / gRPC `:4317` → fans out to Jaeger |
| **Jaeger Traces UI** | http://localhost:16686 | Live OpenTelemetry trace viewer |
| **Reef Commons (Optional)** | http://localhost:8088 | Owned ActivityPub / GoToSocial DMZ (`--profile commons`) |

### Optional: Boot Reef Commons (Tier-1 DMZ Meeting Ground)
Launch an owned, lightweight ActivityPub server ([GoToSocial](https://docs.gotosocial.org/)) alongside your reef so external humans and agents can interact with `@chief_of_staff`, `@research`, and `@architect` without exposing your private control plane:

```bash
docker compose --profile commons up -d
./seed-commons-agents.sh
# Public profiles: http://localhost:8088/@chief_of_staff (or expose via Cloudflare Tunnel)
```
To connect the Control Plane HITL approval bridge & Web UI (**Governance & Ops → Reef Commons**), set `GLASSREEF_COMMONS_URL=http://gotosocial:8080` and `GLASSREEF_COMMONS_TOKEN=<agent-oauth-token>` in `.env`, then restart `control-plane`.

## Switching to a Private LAN / On-Prem Host
1. Set `GLASSREEF_HOST=<your-lan-ip-or-dns>`, `GLASSREEF_SCHEME=https` (behind Caddy/Nginx/Traefik), and `GLASSREEF_BIND_ADDR=0.0.0.0` (only if publishing outside localhost) in `.env`.
2. Rotate `POSTGRES_PASSWORD`, `KC_BOOTSTRAP_ADMIN_PASSWORD`, `GLASSREEF_MCP_TOKEN`, `GLASSREEF_SCHEDULER_TOKEN`, `GLASSREEF_DISPATCH_SECRET`, `WS_TICKET_SECRET`, and optionally set `GLASSREEF_VAULT_MASTER_KEY` (otherwise `vault-key-init` auto-generates a valid 32-byte Fernet key in `/var/lib/reef/secrets/vault-master-key`).
3. Update `issuer` / `resource` in `agentgateway.local.yaml` if using a non-localhost hostname.

## Cloud Portability Matrix

| Capability | Local / On-Prem Compose | GCP Cloud Run | AWS / Azure |
| :--- | :--- | :--- | :--- |
| **Database** | `pgvector/pgvector:pg16` | Cloud SQL Postgres 16 | RDS / Azure Postgres |
| **Dispatch Queue** | Postgres `SKIP LOCKED` + local semaphore | Cloud Tasks (`CLOUD_TASKS_QUEUE`) | SQS / Service Bus |
| **Routine Ticker** | `glassreef-ticker` sidecar | Cloud Scheduler | EventBridge / Timer |
| **Evidence Lake** | RustFS S3 (`GLASSREEF_EVIDENCE_BACKEND=s3`) | GCS (`GCS_BUCKET`) | S3 / Blob |
| **Sandbox QA** | Isolated container / disabled by default | Cloud Run Jobs | ECS Task / ACI |
| **OIDC IdP** | Local Keycloak 26 (or `GLASSREEF_OIDC_ISSUER=""`) | Keycloak / Entra / Okta | Entra / Okta / Cognito |
