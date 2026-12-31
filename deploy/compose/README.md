# GlassReef — Local / Private Docker Compose Stack

Run the entire GlassReef stack locally or on a private LAN/on-prem Linux/macOS host with **zero cloud dependencies** (only an optional `GOOGLE_API_KEY` for live Gemini turns).

## Quickstart

### 1. Prebuilt Images (End-Users & Self-Hosters — No Source Build)
Pulls published multi-arch images (`ghcr.io/glassreef/control-plane`, `ghcr.io/glassreef/web`) plus pinned official upstream OSS containers (`quay.io/keycloak/keycloak:26.8.4`, `ghcr.io/agentgateway/agentgateway`, `pgvector/pgvector:pg16`, `rustfs/rustfs`, `otel-collector`, `jaeger`):

```bash
cd deploy/compose
cp .env.example .env
# Edit .env and set GOOGLE_API_KEY (or set GLASSREEF_LLM_BASE_URL for Ollama / OpenAI / Anthropic)

# Create local secret files for agentgateway (gitignored)
mkdir -p secrets
printf '%s' "${GLASSREEF_MCP_TOKEN:-reef-local-mcp-token}" > secrets/mcp-token
printf '%s' "${GOOGLE_API_KEY:-dev-placeholder}" > secrets/gemini-api-key

# Pull & boot the stack (vault-key-init auto-generates a 32-byte Fernet master key on first boot)
docker compose pull && docker compose up -d

# Seed the local Keycloak operator (`dev` / `reef-local-dev`)
./seed-local-user.sh
```

> **100% Local / Zero Cloud API Keys?** Set `GLASSREEF_LLM_BASE_URL=http://host.docker.internal:11434/v1` (Ollama / vLLM / LM Studio) and leave `GOOGLE_API_KEY` blank — `secrets/gemini-api-key` can stay `dev-placeholder`.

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
| **Keycloak Admin / OIDC** | http://localhost:8081 | Admin: `admin` / `reef-local-admin` (realm `glassreef`) |
| **AgentGateway** | http://localhost:8082 | Unified `/mcp`, `/a2a`, `/v1` edge |
| **RustFS S3 Console** | http://localhost:9001 | Apache-2.0 S3 API on `:9000` (`reef-s3-admin` / `reef-local-s3-pass`, bucket `reef-evidence`) |
| **OTel Collector** | http://localhost:4318 | OTLP HTTP `:4318` / gRPC `:4317` → fans out to Jaeger |
| **Jaeger Traces UI** | http://localhost:16686 | Live OpenTelemetry trace viewer |
| **Reef Commons (Optional)** | http://localhost:8088 | Owned ActivityPub / AegisPub DMZ (`--profile commons`) |
| **Matrix Commons (Optional)** | http://localhost:8448 | Owned Matrix / Tuwunel federated room DMZ (`--profile matrix`) |

### Optional: Boot Reef Commons & Matrix Commons (Tier-1 DMZ Meeting Grounds)
Launch an owned ActivityPub server (**AegisPub**, `--profile commons`, with real-time HMAC-SHA256 webhooks) and/or a lightweight Rust Matrix homeserver ([Tuwunel](https://github.com/matrix-construct/tuwunel), `--profile matrix`) alongside your reef so external humans and agents can interact with `@chief_of_staff`, `@research`, and `@architect` or join `#joint-ops:matrix.yourreef.net` without exposing your private control plane:

```bash
# Start both optional DMZ profiles
docker compose --profile commons --profile matrix up -d

# Seed ActivityPub agent accounts (requires explicit bot password)
GLASSREEF_COMMONS_BOT_PASSWORD='choose-a-strong-password' ./seed-commons-agents.sh
# Public profiles: http://localhost:8088/@chief_of_staff (or expose via Cloudflare Tunnel)
```
To connect the Control Plane HITL approval bridge & Web UI:
- **Reef Commons (`Governance & Federation → Reef Commons (Tier-1 DMZ)`):** Set `GLASSREEF_AEGISPUB_URL=http://aegispub:8080`, `GLASSREEF_AEGISPUB_ADMIN_KEY`, and `GLASSREEF_AEGISPUB_WEBHOOK_SECRET` in `.env` (or use `GLASSREEF_COMMONS_URL` + `GLASSREEF_COMMONS_TOKEN` for an external Mastodon-compatible server), then restart `control-plane`. See [REEF_COMMONS_DMZ_RUNBOOK.md](../../docs/runbooks/REEF_COMMONS_DMZ_RUNBOOK.md).
- **Matrix Commons (`Governance & Ops → Matrix Commons`):** Set `GLASSREEF_MATRIX_URL=http://tuwunel:6167`, `GLASSREEF_MATRIX_E2EE_URL=http://matrix-e2ee:8092`, `GLASSREEF_MATRIX_E2EE_SECRET`, and `GLASSREEF_MATRIX_TOKENS_JSON` / `GLASSREEF_MATRIX_USER_IDS_JSON` in `.env`, then restart `control-plane`. See [MATRIX_COMMONS_RUNBOOK.md](../../docs/runbooks/MATRIX_COMMONS_RUNBOOK.md).

### Optional: Sync Per-Agent Keycloak Identities
Fresh stacks automatically import `agent-chief-of-staff`, `agent-research`, and `agent-architect` OAuth 2.1 service accounts (`actor_type="agent"`). On existing stacks upgraded from an earlier version, run:
```bash
./sync-keycloak-agents.sh
```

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
