# GlassReef Developer & Contributor Guide

This guide is for **contributors** building GlassReef from source, running automated tests, or authoring custom blueprints and skills. For prebuilt self-hosting instructions, see [SELF_HOSTING.md](./SELF_HOSTING.md).

---

## 1. Local Workspace Setup

Clone both repositories side by side:
```bash
git clone https://github.com/glassreef/control-plane.git
git clone https://github.com/glassreef/platform.git
```

### Build & Run Full Stack from Source (Docker Compose)
```bash
cd control-plane/deploy/compose
cp .env.example .env   # set GOOGLE_API_KEY
mkdir -p secrets
printf '%s' "reef-local-mcp-token" > secrets/mcp-token
printf '%s' "${GOOGLE_API_KEY:-placeholder}" > secrets/gemini-api-key
docker compose up -d --build
./seed-local-user.sh
```
This builds `control-plane` and `glassreef-web` (`../platform`) from your local working trees while pulling pinned official upstream images for Postgres, Keycloak, AgentGateway, RustFS, OTel Collector, and Jaeger.

---

## 2. Running Tests & Linters

### Control Plane (`glassreef/control-plane`)
```bash
uv run --with pyflakes pyflakes *.py routers/*.py
PYTHONPATH=. uv run --with pytest pytest -q
docker compose -f deploy/compose/docker-compose.yml config -q
helm template reef deploy/helm/glassreef-stack -f deploy/helm/glassreef-stack/values-orbstack.yaml >/dev/null
```

### Web Platform & SDK (`glassreef/platform`)
```bash
npm ci
npm run check:lint     # TypeScript + oxlint
npm run test           # Vitest unit tests
npm run build          # Production client + relay server
npm run test:e2e       # Playwright desktop & mobile smoke E2E
```

---

## 3. Authoring Blueprints & Skills

- **Starter Blueprints:** Add or edit declarative `glassreef.dev/v1` YAML files in `blueprints/*.yaml`. Use portable model aliases (`model: fast`, `model: pro`) so users can swap models via environment variables.
- **Agent Runbooks (Skills):** Add `skills/<skill-name>/SKILL.md` with YAML frontmatter (`name`, `description`, `version`). Skills are automatically loaded into the tenant Skills Registry on startup.

---

## 4. Releases

Pushing a semver tag (`git tag -a v0.x.y -m "Release v0.x.y" && git push origin v0.x.y`) triggers `.github/workflows/publish-images.yml`, which automatically builds and publishes multi-arch (`linux/amd64`, `linux/arm64`) GHCR images, pushes the OCI Helm chart (on `control-plane`), and creates a GitHub Release with generated release notes.
