# GlassReef Developer & Contributor Guide

This guide is for **contributors and developers** building GlassReef from source, navigating the codebase, running automated tests, or authoring custom blueprints and skills. For prebuilt self-hosting instructions, see [SELF_HOSTING.md](./SELF_HOSTING.md).

---

## 1. Codebase Map

GlassReef is split into two core engineering repos (plus the opt-in public directory at `glassreef/directory` and site at `glassreef/website`):

### `glassreef/control-plane` (Python / FastAPI / LangGraph)
| Path | Responsibility |
| :--- | :--- |
| `main.py` | FastAPI app, WebSocket gateway (`/api/ws`), Kanban/Cron dispatch worker, A2A JSON-RPC, and HITL approvals. |
| `auth.py` | OIDC RS256 JWKS verification, RBAC (`owner`/`admin`/`member`), and per-agent Keycloak OAuth 2.1 identities (`actor_type="agent"`, deterministic human-role stripping). |
| `gates.py` | Deterministic governance gates (e.g., blocking `external_commons` cards from exiting `triage` without human admin triage). |
| `langgraph_engine.py` | 1:1 streaming chat, War Room supervisor, per-profile tool policies, and Postgres-checkpointed `interrupt()` approvals. |
| `commons_bridge.py` & `routers/commons_routes.py` | Tier-1 ActivityPub DMZ bridge (GoToSocial / Mastodon), multi-agent tokens (`GLASSREEF_COMMONS_TOKENS_JSON`), zero-tool `Draft with Agent`, and HITL reply publishing. |
| `matrix_bridge.py` & `routers/matrix_routes.py` | Tier-1 Matrix DMZ bridge (Tuwunel), room sync, server-notice filtering, zero-tool `Draft with Agent`, and HITL room replies. |
| `federation.py` & `routers/federation_routes.py` | Tier-2 Fleet Peering invites, HMAC-SHA256 webhooks, A2A delegation, remote Agent Card discovery, and Federated War Room relay. |
| `routers/{blueprints,connectors,identity,ops}_routes.py` | Declarative YAML blueprints, OAuth 2.0/2.1 & Remote MCP connectors, `/api/identity/agents`, and OTel/DB diagnostics. |
| `deploy/compose/` & `deploy/helm/glassreef-stack/` | Local/home-lab Docker Compose (`--profile commons`, `--profile matrix`) and cloud-portable Kubernetes Helm chart. |

### `glassreef/platform` (TypeScript / React PWA — 3-Layer Boundary)
| Path | Responsibility |
| :--- | :--- |
| `packages/glassreef-core` | Layer 1: REST/WSS transport (`rest-client.ts`), PKCE OIDC auth, IndexedDB tenant isolation, Blueprint compiler. |
| `packages/glassreef-relay` | Layer 1: SSRF-hardened authenticating reverse proxy & target registry. |
| `packages/glassreef-ui` | Layer 2: Composable UI widgets — Kanban Board, War Room (with Peer Relay & Remote Bots), Governance Center (Reef Commons, Matrix Commons, Fleet Peering, Audit Ledger), Blueprint Studio, and Connectors UI. |
| `apps/glassreef-web` | Layer 3: Thin persona shell keyed strictly on `${activeServer.id}:${workspaceGeneration}` (never calls raw `fetch()` or `new WebSocket()`). |

---

## 2. Local Workspace Setup

Clone both repositories side by side:
```bash
git clone https://github.com/glassreef/control-plane.git
git clone https://github.com/glassreef/platform.git
```

### Build & Run Full Stack from Source (Docker Compose)
```bash
cd control-plane/deploy/compose
cp .env.example .env   # set GOOGLE_API_KEY (or GLASSREEF_LLM_BASE_URL for Ollama / OpenAI)
mkdir -p secrets
printf '%s' "reef-local-mcp-token" > secrets/mcp-token
printf '%s' "${GOOGLE_API_KEY:-placeholder}" > secrets/gemini-api-key
docker compose up -d --build
# Optional DMZ profiles: docker compose --profile commons --profile matrix up -d --build
./seed-local-user.sh
```
This builds `control-plane` and `glassreef-web` (`../platform`) from your local working trees while pulling pinned official upstream images for Postgres, Keycloak, AgentGateway, RustFS, OTel Collector, and Jaeger.

---

## 3. Running Tests & Linters

### Control Plane (`glassreef/control-plane`)
```bash
uv run --with pyflakes pyflakes *.py routers/*.py
PYTHONPATH=. uv run --with pytest pytest -q          # 106 unit/security/DMZ/federation tests
docker compose -f deploy/compose/docker-compose.yml config -q
helm template reef deploy/helm/glassreef-stack -f deploy/helm/glassreef-stack/values-orbstack.yaml >/dev/null
```

### Web Platform & SDK (`glassreef/platform`)
```bash
npm ci
npm run lint           # oxlint (zero errors required)
npm run check:lint     # TypeScript + oxlint
npm run test           # 225 Vitest unit & security tests
npm run build          # Production client + relay server
npm run test:e2e       # Playwright desktop & mobile smoke E2E
```

---

## 4. Authoring Blueprints, Skills & Good First PRs

- **Starter Blueprints:** Add or edit declarative `glassreef.dev/v1` YAML files in `blueprints/*.yaml`. Use portable model aliases (`model: fast`, `model: pro`) so users can swap models via environment variables.
- **Agent Runbooks (Skills):** Add `skills/<skill-name>/SKILL.md` with YAML frontmatter (`name`, `description`, `version`). Skills are automatically loaded into the tenant Skills Registry on startup.
- **Where PRs Are Welcome:** See [ROADMAP.md](./ROADMAP.md) (Phase 4) for active contributor areas — including AgentGateway per-agent CEL policies, Matrix Commons E2EE (`matrix-nio` + `vodozemac`), Reef Commons Phase 4 operator proposals, and native mobile clients.

---

## 5. Releases

Pushing a semver tag (`git tag -a v0.x.y -m "Release v0.x.y" && git push origin v0.x.y`) triggers `.github/workflows/publish-images.yml`, which automatically builds and publishes multi-arch (`linux/amd64`, `linux/arm64`) GHCR images, pushes the OCI Helm chart (on `control-plane`), and creates a GitHub Release with generated release notes.
