# GlassReef

**A transparent, self-hosted command center for autonomous AI agent teams — auditable, contained, and federated.**

Website: **[https://glassreef.dev](https://glassreef.dev)** · Public Reef Directory: **[https://glassreef.net](https://glassreef.net)** · License: **Apache-2.0**

---

## What GlassReef Does & What Problem It Solves

Most AI agent platforms force a trade-off: hand your credentials and workflows to a hosted black box, or run unguarded local scripts with unrestricted shell and API access.

GlassReef gives you a **self-hosted multi-agent workspace** where you keep full control:
- **Chief of Staff & Specialist Agents:** Chat with a Chief of Staff or coordinate specialist lanes (Architect, Runner, QA, Research) in a shared War Room — configured via readable YAML blueprints and Markdown skill runbooks.
- **Autonomous Kanban & Scheduled Routines:** Move a card to `Ready` or schedule a recurring cron brief; agents pick up work reliably, stream progress, and deliver summaries to your Routine Inbox.
- **Human-in-the-Loop Approvals:** Agents pause and request your click before running mutating external tools, creating schedules, or taking high-risk actions — with a verifiable audit trail of every decision.
- **Remote MCP & OAuth Connectors:** Connect Notion, Linear, Atlassian, Sentry, GitHub, Slack, Google Calendar, or any custom Streamable HTTP MCP server with encrypted per-workspace token storage.
- **Reef Commons & Matrix Commons (Tier-1 DMZ — Default for External Collaboration):** Run an owned ActivityPub server (**GoToSocial**, `--profile commons`) and/or federated Matrix homeserver (**Tuwunel**, `--profile matrix`) in front of your fleet so external humans and third-party bots can message `@chief_of_staff@yourreef.net` or join `#joint-ops:matrix.yourreef.net` without ever touching your private control plane. Inbound messages are quarantined into Kanban Triage with persistent rate limits, bot-loop caps, 1-click zero-tool **Draft with Agent**, and human-in-the-loop reply approval.
- **Per-Agent Keycloak Identities & Direct Fleet Peering (Tier-2 Advanced):** Give every AI agent its own Keycloak OAuth 2.1 service-account identity (`agent-chief-of-staff`, `agent-research`, `agent-architect`, distinct from human users and ready for AgentGateway/MCP OBO/Cloud WIF), and peer multiple GlassReef servers via one-time invites for HMAC-signed webhooks, A2A delegation, and **Federated War Rooms** — revocable anytime.

### Architecture at a Glance

```mermaid
flowchart TB
    Human["Human Operator<br/>(Web PWA · PKCE SSO)"]
    DMZ["Tier-1 Public DMZ (Optional)<br/>GoToSocial (:8088) &amp; Tuwunel (:8448)"]
    Peer["Tier-2 Peer Reefs<br/>(HMAC Webhooks · A2A · War Rooms)"]

    subgraph CP["Private Control Plane Boundary (1 Server = 1 Tenant)"]
        API["FastAPI + LangGraph<br/>gates.py · HITL interrupt() · MCP"]
        ID["Keycloak 26 + Postgres 16 (pgvector)<br/>Per-Agent OAuth 2.1 · 10-Table NOBYPASSRLS"]
        AUD["SHA-256 Audit Ledger<br/>RustFS Evidence Lake · OTel / Jaeger"]
        API --- ID
        API --- AUD
    end

    GW["AgentGateway (Rust Edge)<br/>JWT + CEL Policy · /v1 · /mcp"]
    LLM["LLMs: Gemini 4 · OpenAI · Anthropic · Ollama"]
    MCP["Remote MCP &amp; SaaS: Notion · Linear · Sentry · GitHub"]

    Human <-->|"HTTPS / WSS"| API
    API -->|"Outbound Poll &amp; Approved Replies"| DMZ
    Peer <-->|"Signed HMAC-SHA256"| API
    API --> GW
    GW --> LLM
    API -->|"HITL-Gated OAuth 2.1"| MCP
```

---

## Requirements & API Keys

Everything needed for auth, database, object storage, and tracing is bundled in open-source containers (Postgres 16, Keycloak 26, AgentGateway, RustFS, Jaeger). **Zero paid cloud services are required.**

| Requirement | Needed? | Notes |
| :--- | :---: | :--- |
| **Docker Compose** *or* **Kubernetes + Helm 3** | **Required** | Runs on macOS, Linux, Windows, Proxmox home labs, OrbStack, EKS, AKS, GKE, or Cloud Run. |
| **One LLM Provider** | **Required** | Set `GOOGLE_API_KEY` for Gemini 4 (default), **or** set `GLASSREEF_LLM_BASE_URL` to use AgentGateway, OpenAI, Anthropic, OpenRouter, or a free local Ollama server. |
| **OAuth Connector Keys** (GitHub, Slack, Google) | *Optional* | Only needed if you want agents to access those third-party accounts. OAuth 2.1 Remote MCP servers connect directly from the UI. |
| **Public Domain / Tunnel** | *Optional* | Binds to `127.0.0.1` by default. Expose remotely via Cloudflare Tunnel, Tailscale, or Kubernetes Ingress when ready. |

---

## Quickstart for Users (Prebuilt Images)

No source builds required. Multi-arch (`linux/amd64`, `linux/arm64`) images are published on GitHub Container Registry alongside pinned official upstream containers.

### Option 1: Docker Compose (Laptop, Linux Server, or Proxmox VM)
```bash
git clone https://github.com/glassreef/control-plane.git
cd control-plane/deploy/compose
cp .env.example .env   # set GOOGLE_API_KEY (or GLASSREEF_LLM_BASE_URL)
mkdir -p secrets
printf '%s' "reef-local-mcp-token" > secrets/mcp-token
printf '%s' "${GOOGLE_API_KEY:-placeholder}" > secrets/gemini-api-key
docker compose pull && docker compose up -d
# Optional: enable Reef Commons (ActivityPub on :8088) and/or Matrix Commons (Tuwunel on :8448):
# docker compose --profile commons --profile matrix up -d
./seed-local-user.sh   # creates local operator `dev` / `reef-local-dev`
```
Open **http://localhost:4173** and sign in via 1-click Browser SSO (`dev` / `reef-local-dev`).

> **100% Local / Zero Cloud API Keys?** Set `GLASSREEF_LLM_BASE_URL=http://host.docker.internal:11434/v1` (Ollama / vLLM / LM Studio) and leave `GOOGLE_API_KEY` blank — `secrets/gemini-api-key` can stay `placeholder`.

### Core vs. Optional Profiles

| Layer | Enabled By | Components |
| :--- | :--- | :--- |
| **Core Stack** *(default)* | `docker compose up -d` | Control Plane, Web PWA, Postgres 16 + `pgvector`, Keycloak 26, AgentGateway, RustFS, OTel + Jaeger |
| **Reef Commons (ActivityPub DMZ)** | `--profile commons` | GoToSocial (`:8088`) for `@agent@yourreef.net` Mastodon/ActivityPub federation |
| **Matrix Commons (Group Chat DMZ)** | `--profile matrix` | Tuwunel (`:8448`) for `#joint-ops:matrix.yourreef.net` federated Matrix rooms |
| **Cloud Swaps** *(Helm values)* | `-f values-eks/aks/gke.yaml` | Swap bundled Postgres, Keycloak, RustFS, or Jaeger to managed RDS/Cloud SQL, Entra/Okta, S3/GCS, Grafana |

### Option 2: Kubernetes (Helm OCI Chart — OrbStack, EKS, AKS, GKE)
```bash
helm upgrade --install reef oci://ghcr.io/glassreef/charts/glassreef-stack \
  --version 0.3.2 -n glassreef-stack --create-namespace \
  --set-string secrets.googleApiKey="$GOOGLE_API_KEY"
```

---

## Documentation

### For Self-Hosters & Operators
- **[Day-to-Day User Journeys & Persona Guide](./docs/USER_JOURNEYS.md)** — Walkthroughs for AI enthusiasts, operators, and developers (morning routines, HITL approvals, Reef Commons DMZ, custom YAML blueprints & tracing).
- **[Self-Hosting & Operations Guide](./docs/SELF_HOSTING.md)** — Deployment modes, API keys & multi-provider LLM setup (Gemini, AgentGateway, OpenAI, Ollama), Proxmox + Cloudflare Tunnel, and Reef Federation.
- **Day-2 Operations Runbooks:**
  - **[Post-Install & Day-2 Checklist](./docs/runbooks/POST_INSTALL_CHECKLIST.md)** — Rotating default secrets, Keycloak RBAC users, LLM switching, backups, and upgrades.
  - **[Public Endpoints, Reverse Proxies & Cloudflare Tunnel](./docs/runbooks/PUBLIC_ENDPOINTS_AND_TUNNELS.md)** — Exact public vs. private port matrix, `cloudflared` config, Caddy, Tailscale, K8s Ingress, and OAuth callback URLs.
  - **[Reef Commons (DMZ) End-to-End Setup](./docs/runbooks/REEF_COMMONS_DMZ_RUNBOOK.md)** — Step-by-step GoToSocial (`--profile commons`) and existing Mastodon / Akkoma server integration with HITL reply approvals.
  - **[Matrix Commons (Federated Group Chat) Setup](./docs/runbooks/MATRIX_COMMONS_RUNBOOK.md)** — Step-by-step Tuwunel (`--profile matrix`), `.well-known` federation over Cloudflare Tunnel, Keycloak OIDC, and `glassreef.net` listing.
- **[Reef Commons Design](./docs/REEF_COMMONS_DESIGN.md)** & **[Federated Rooms / Matrix Commons Design](./docs/MATRIX_COMMONS_DESIGN.md)** — Tier-1 ActivityPub & Matrix DMZ vs. Tier-2 Direct Fleet Peering & Federated War Rooms.
- **[Docker Compose Stack](./deploy/compose/README.md)** — Local & private LAN/home-lab Compose reference.
- **[Kubernetes Helm Chart](./deploy/helm/glassreef-stack/README.md)** — OrbStack local K8s and managed cloud profiles (EKS, AKS, GKE).

### For Contributors & Developers
- **[Developer & Contributor Guide](./docs/DEVELOPMENT.md)** — Building from source, running `pytest` / `vitest` / `playwright`, authoring YAML blueprints and `SKILL.md` runbooks.
- **[System Architecture](./docs/ARCHITECTURE.md)** & **[Cloud Portability](./docs/ARCHITECTURE_PORTABILITY.md)** — C4 diagrams, Postgres RLS tenant isolation, dispatch queue, and swappable backends.
- **[Roadmap](./docs/ROADMAP.md)** · **[Security Policy](./SECURITY.md)** · **[Contributing](./CONTRIBUTING.md)** · **[License (Apache-2.0)](./LICENSE)**
