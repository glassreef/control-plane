# GlassReef Self-Hosting & Operations Guide

This guide is for **users and operators** deploying GlassReef using published multi-arch container images (`ghcr.io/glassreef/*`) and pinned official upstream OSS containers. For building from source or contributing code, see [DEVELOPMENT.md](./DEVELOPMENT.md).

---

## 1. Deployment Modes

| Mode | Best For | Command |
| :--- | :--- | :--- |
| **Docker Compose (Local / Home Lab / Proxmox)** | Single machine, laptop, or private VM | `docker compose pull && docker compose up -d` |
| **Kubernetes (OrbStack Local K8s)** | Local trusted HTTPS (`*.k8s.orb.local`) | `helm upgrade --install reef oci://ghcr.io/glassreef/charts/glassreef-stack -f values-orbstack.yaml` |
| **Cloud Kubernetes (EKS / AKS / GKE)** | Production teams using managed Postgres, Entra/Okta, S3/GCS | `helm upgrade --install reef oci://ghcr.io/glassreef/charts/glassreef-stack -f values-eks.yaml` |
| **Serverless Cloud Run** | Managed GCP serverless with Cloud SQL + GCS | `gcloud run deploy --source .` |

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

## 4. Peering Two Reefs (Federation)

1. **Reef A** generates a one-time invite in **Governance & Ops → Federation** (or `POST /api/federation/invites`).
2. **Reef B** pastes the `reefpeer_...` token in **Accept Peer Invite** (or `POST /api/federation/invites/accept`) to establish a shared HMAC-SHA256 webhook secret.
3. Reef B can now send signed webhooks (`X-Webhook-Peer`, `X-Webhook-Timestamp`, `X-Webhook-Signature`) to `POST /api/webhooks/<target_tenant>/<route>` or delegate A2A tasks. Revoke trust anytime from the Federation UI.
