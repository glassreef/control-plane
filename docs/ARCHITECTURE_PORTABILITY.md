# Pluggable Multi-Cloud & Federated Identity Architecture

> **Last Updated:** 2026-12-26  
> **Companion Docs:** [ARCHITECTURE.md](./ARCHITECTURE.md) · [ROADMAP.md](./ROADMAP.md)

Teams rarely replace their existing Identity Provider (**Microsoft Entra ID**, **Okta**, **Keycloak**), **AI Gateway**, or **Cloud Provider** (**AWS**, **Azure**, **GCP**, or on-prem Docker/K8s). **GlassReef** is engineered around **four narrow, standards-based integration planes** so our Docker Compose / Helm / Keycloak / `agentgateway` deployment acts as the **reference batteries-included stack**, while every layer can be swapped without rewriting application code.

---

## 1. The Four Swappable Planes & Contracts

```mermaid
flowchart LR
    subgraph Defaults["Bundled OSS Reference Stack"]
        D1["Keycloak 26"]
        D2["AgentGateway (Rust)"]
        D3["Postgres 16 (pgvector) + RustFS"]
        D4["SKIP LOCKED + Ticker + Jaeger"]
    end

    subgraph Contracts["Narrow Standard Contracts"]
        C1["OIDC RS256 JWKS<br/>RFC 8693 (sub + act)"]
        C2["OpenAI /v1 · MCP · A2A<br/>W3C traceparent"]
        C3["ANSI Postgres NOBYPASSRLS<br/>BlobStore (s3://, gs://)"]
        C4["dispatch_queue.py<br/>/internal/cron/tick · OTLP/HTTP"]
    end

    subgraph Swaps["Cloud &amp; Enterprise Swap-Ins"]
        S1["Entra ID · Okta<br/>Google Workspace · SPIFFE"]
        S2["Kong AI · Azure APIM<br/>AWS AgentCore · Envoy AI"]
        S3["RDS / Aurora · Cloud SQL<br/>S3 Object Lock · GCS · R2"]
        S4["Cloud Tasks · AWS SQS<br/>Grafana Tempo · Datadog"]
    end

    D1 --- C1 --- S1
    D2 --- C2 --- S2
    D3 --- C3 --- S3
    D4 --- C4 --- S4
```

| Plane | Reference Default | Swap-Ins | Contract / Standard Boundary |
| :--- | :--- | :--- | :--- |
| **1. Identity & Workload Federation** | Keycloak 26 | **Microsoft Entra ID** (+ Entra Agent ID), **Okta**, **Google Workspace**, **SPIFFE/SPIRE**, multi-IdP hybrid | `GLASSREEF_OIDC_FEDERATED_ISSUERS` multi-issuer JWKS + cached **OIDC Discovery (`/.well-known/openid-configuration`)** (`auth.py`) + **RFC 8693 (`sub` + `act`)** |
| **2. AI / MCP Gateway** | `agentgateway.dev` (Rust) | **Kong AI**, **Azure APIM**, **AWS AgentCore Gateway**, **Envoy AI Gateway** | OpenAI `/v1`, Streamable HTTP **MCP**, **A2A**, and W3C `traceparent` |
| **3. Database & Evidence Lake** | PostgreSQL 16 (`pgvector:pg16`) + RustFS S3 locally | **AWS RDS/Aurora + S3 Object Lock**, **Azure Postgres + Blob WORM**, **Cloud SQL + GCS**, **MinIO / Cloudflare R2** | ANSI PostgreSQL 16 + `pgvector` + `NOBYPASSRLS` RLS (10 tables) + pluggable **`BlobStore`** (`adapters/blob_store.py`: `s3`, `gcs`, `local`, `memory`, or `module:Class`) |
| **4. Dispatch, Crons, Sandboxes & OTel** | Postgres `SKIP LOCKED` + `glassreef-ticker` + OTel Collector → Jaeger | **Cloud Tasks + Cloud Scheduler + Cloud Run Jobs + Cloud Trace**, **AWS SQS/EventBridge/Fargate**, **Azure Service Bus/ACA**, **K8s Jobs** | Pluggable **`DispatchBackend`** (`adapters/dispatch.py`), **`SandboxRunner`** (`adapters/sandbox.py`), `POST /internal/cron/tick`, and standard **OpenTelemetry OTLP/HTTP** (`otel.py`) |
| **5. Tier-1 DMZ Channels (Social & Group Chat)** | GoToSocial (ActivityPub) + Tuwunel (Matrix) | **Mastodon / Pleroma / Akkoma** (drop-in ActivityPub), **Synapse / Conduit / Dendrite** (drop-in Matrix), or custom **Bluesky / Zulip / Mattermost / Discourse** adapters | `Tier1ChannelAdapter` (`dmz/base.py`), shared `dmz/engine.py`, `GLASSREEF_DMZ_EXTRA_ADAPTERS`, and unified `/api/dmz/{channel_id}/*` + capability-driven `<DmzChannelPanel />` |

---

## 2. Multi-IdP Configuration (`GLASSREEF_OIDC_FEDERATED_ISSUERS`)

In [auth.py](../auth.py), a deployment can accept tokens from **one or multiple trusted OIDC issuers simultaneously** without locking operators into Keycloak:

```json
[
  {
    "issuer": "https://login.microsoftonline.com/<entra-tenant-id>/v2.0",
    "provider_type": "entra",
    "label": "Corporate Entra ID + Agent ID",
    "audience": "api://glassreef-api"
  },
  {
    "issuer": "https://<company>.okta.com/oauth2/default",
    "provider_type": "okta",
    "label": "Contractor Okta Workforce",
    "audience": "glassreef-web"
  }
]
```

* **Automatic JWKS Discovery:** When `jwks_uri` is omitted, `auth.py` resolves Keycloak (`/protocol/openid-connect/certs`), Entra ID (`/discovery/v2.0/keys`), Okta (`/v1/keys`), or standard `/.well-known/jwks.json`.
* **Fail-Closed Validation:** Any JWT whose `iss` is not explicitly listed in `GLASSREEF_OIDC_ISSUER` or `GLASSREEF_OIDC_FEDERATED_ISSUERS` is rejected with `HTTP 401`.
* **Normalized Human Sponsor:** Regardless of IdP, `AuthContext` normalizes `{ subject, email, tenant_id, roles, issuer, provider_type, acting_agent }` from `sub`/`oid`, `email`/`preferred_username`/`upn`, `tenant_id`/`org_id`/`tid`, `roles`/`groups`/`realm_access.roles`, and RFC 8693 `act.sub` / Entra `appid`.

---

## 3. Declarative Packs, Runtime Config & Modular Control Plane

- **Declarative Blueprint Starter Packs (`GLASSREEF_BLUEPRINTS_DIR`):** All starter packs live as `glassreef.dev/v1` YAML files in `blueprints/*.yaml` using portable `model: fast` / `model: pro` tier aliases resolved at startup to `GLASSREEF_FAST_MODEL` / `GLASSREEF_PRO_MODEL`.
- **Declarative Baseline Skills (`GLASSREEF_SKILLS_DIR`):** All baseline skills are loaded directly from `skills/*/SKILL.md` (with `category:` and `description:` frontmatter).
- **Modular FastAPI Control Plane:** Routes and MCP servers are cleanly split across `mcp_servers.py` and `routers/` (`deps.py`, `connectors_routes.py`, `blueprints_routes.py`, `federation_routes.py`, `ops_routes.py`).
