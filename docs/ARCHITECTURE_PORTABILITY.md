# Pluggable Multi-Cloud, Identity & DMZ Portability Guide

> **Last Updated:** 2026-12-27  
> **Companion Docs:** [ARCHITECTURE.md](./ARCHITECTURE.md) · [SELF_HOSTING.md](./SELF_HOSTING.md) · [DEVELOPMENT.md](./DEVELOPMENT.md)

Teams rarely replace their existing **Identity Provider** (Microsoft Entra ID, Okta, Auth0, Keycloak), **Cloud Database** (RDS, Cloud SQL, Neon, Azure Postgres), **AI Gateway**, **Object Storage**, or **Social/Group-Chat Server**. **GlassReef** is engineered around **five narrow, standards-based integration planes** so our Docker Compose / Helm stack acts as a **batteries-included reference deployment**, while every layer can be swapped via environment variables or a lightweight Python adapter without modifying core application code.

---

## 1. The Five Swappable Planes & Contracts

```mermaid
flowchart LR
    subgraph Defaults["Bundled OSS Reference Stack"]
        D1["Keycloak 26"]
        D2["AgentGateway (Rust)"]
        D3["Postgres 16 (pgvector) + RustFS"]
        D4["SKIP LOCKED + Local/GCP + Jaeger"]
        D5["AegisPub + Tuwunel"]
    end

    subgraph Contracts["Narrow Contracts & Standards"]
        C1["OIDC Discovery + RS256 JWKS<br/>RFC 8693 (sub + act)"]
        C2["OpenAI /v1 · MCP · A2A<br/>W3C traceparent"]
        C3["ANSI Postgres NOBYPASSRLS<br/>BlobStore (adapters/blob_store.py)"]
        C4["DispatchBackend · SandboxRunner<br/>/internal/cron/tick · OTLP/HTTP"]
        C5["Tier1ChannelAdapter (dmz/base.py)<br/>/api/dmz/{channel}/*"]
    end

    subgraph Swaps["Cloud &amp; Enterprise Swap-Ins"]
        S1["Entra ID · Okta · Auth0<br/>Google Workspace · Authentik"]
        S2["Kong AI · LiteLLM · Azure APIM<br/>AWS AgentCore · Envoy AI · Ollama"]
        S3["RDS / Aurora · Cloud SQL · Neon<br/>AWS S3 · GCS · R2 · Azure Blob"]
        S4["Cloud Tasks · AWS SQS · Service Bus<br/>K8s Jobs · Fargate · Tempo · Datadog"]
        S5["Mastodon · Pleroma · Synapse<br/>Bluesky · Zulip · Mattermost"]
    end

    D1 --- C1 --- S1
    D2 --- C2 --- S2
    D3 --- C3 --- S3
    D4 --- C4 --- S4
    D5 --- C5 --- S5
```

| Plane | Reference Default | Swap-Ins | Contract / Extension Point |
| :--- | :--- | :--- | :--- |
| **1. Identity & Workload Federation** | Keycloak 26 | **Microsoft Entra ID**, **Okta**, **Auth0**, **Authentik**, **Google Workspace**, multi-IdP hybrid | Cached **OIDC Discovery (`/.well-known/openid-configuration`)**, `GLASSREEF_OIDC_FEDERATED_ISSUERS`, endpoint overrides (`auth.py`), **RFC 8693 (`sub` + `act`)** |
| **2. AI / MCP Gateway** | `agentgateway.dev` (Rust) | **LiteLLM**, **Kong AI**, **Azure APIM**, **AWS AgentCore Gateway**, **Envoy AI**, **Ollama** | OpenAI `/v1/chat/completions`, Streamable HTTP **MCP**, **A2A**, W3C `traceparent` |
| **3. Cloud Database & Evidence Lake** | PostgreSQL 16 (`pgvector`) + RustFS S3 | **AWS RDS/Aurora**, **Cloud SQL**, **Neon**, **Azure Postgres** + **AWS S3 / R2 / GCS / Azure Blob** | ANSI Postgres 16 + `pgvector` + `NOBYPASSRLS` RLS + pluggable **`BlobStore`** (`adapters/blob_store.py`) |
| **4. Dispatch, Sandboxes & OTel** | Postgres `SKIP LOCKED` + Local/Cloud Run + Jaeger | **Cloud Tasks**, **AWS SQS**, **Azure Service Bus**, **K8s Jobs**, **Fargate**, **Tempo**, **Datadog** | Pluggable **`DispatchBackend`** (`adapters/dispatch.py`), **`SandboxRunner`** (`adapters/sandbox.py`), **OTLP/HTTP** (`otel.py`) |
| **5. Tier-1 DMZ Channels** | AegisPub (ActivityPub webhooks) + Tuwunel (Matrix) | **Mastodon / Pleroma / Akkoma** (drop-in), **Synapse / Conduit / Dendrite** (drop-in), or custom **Bluesky / Zulip / Mattermost / Discourse** | **`Tier1ChannelAdapter`** (`dmz/base.py`), `dmz/engine.py`, `GLASSREEF_DMZ_EXTRA_ADAPTERS`, `/api/dmz/{channel_id}/*` |

---

## 2. Operator Swap-Out Recipes (`.env` / Helm)

### Plane 1: Swapping the Identity Provider (Keycloak → Entra ID / Okta / Auth0)

`auth.py` automatically resolves `authorization_endpoint`, `token_endpoint`, and `end_session_endpoint` via **TTL-cached OIDC Discovery** (`{GLASSREEF_OIDC_INTERNAL_ISSUER or GLASSREEF_OIDC_ISSUER}/.well-known/openid-configuration`), rewriting internal Docker/K8s hostnames to the public issuer for browser redirects.

#### Microsoft Entra ID
```env
GLASSREEF_OIDC_ISSUER=https://login.microsoftonline.com/<entra-tenant-id>/v2.0
GLASSREEF_OIDC_CLIENT_ID=<app-registration-client-id>
GLASSREEF_OIDC_AUDIENCE=api://<app-registration-client-id>
```

#### Okta / Auth0 / Authentik
```env
GLASSREEF_OIDC_ISSUER=https://<company>.okta.com/oauth2/default
GLASSREEF_OIDC_CLIENT_ID=<okta-spa-client-id>
GLASSREEF_OIDC_AUDIENCE=api://default
```

#### Multi-IdP Hybrid (`GLASSREEF_OIDC_FEDERATED_ISSUERS`)
Accept JWTs from multiple IdPs simultaneously (fail-closed: unlisted issuers receive `HTTP 401`):
```env
GLASSREEF_OIDC_FEDERATED_ISSUERS='[
  {"issuer":"https://login.microsoftonline.com/<tid>/v2.0","provider_type":"entra","label":"Corporate Entra","audience":"api://glassreef-api"},
  {"issuer":"https://<company>.okta.com/oauth2/default","provider_type":"okta","label":"Contractor Okta","audience":"glassreef-web"}
]'
```

#### Explicit Endpoint Overrides (Air-Gapped / Custom Proxies)
If discovery is blocked or endpoints differ from `.well-known`:
```env
GLASSREEF_OIDC_DISABLE_DISCOVERY=true
GLASSREEF_OIDC_JWKS_URL=https://idp.internal/jwks.json
GLASSREEF_OIDC_AUTHORIZE_ENDPOINT=https://idp.example.com/oauth2/authorize
GLASSREEF_OIDC_TOKEN_ENDPOINT=https://idp.internal/oauth2/token
GLASSREEF_OIDC_END_SESSION_ENDPOINT=https://idp.example.com/oauth2/logout
```

---

### Plane 2: Swapping the AI / MCP Gateway

Point `GLASSREEF_LLM_BASE_URL` at any OpenAI-compatible `/v1` endpoint (no code changes):
```env
# LiteLLM / Kong AI / Azure APIM / Envoy AI Gateway
GLASSREEF_LLM_BASE_URL=https://ai-gateway.company.internal/v1
GLASSREEF_LLM_API_KEY=<gateway-token>
GLASSREEF_FAST_MODEL=gpt-4o-mini
GLASSREEF_PRO_MODEL=claude-3-7-sonnet

# Local Ollama (zero cloud API keys)
GLASSREEF_LLM_BASE_URL=http://host.docker.internal:11434/v1
GLASSREEF_FAST_MODEL=llama3.2
GLASSREEF_PRO_MODEL=qwen2.5-coder:32b
```

---

### Plane 3: Swapping the Cloud Database & Evidence Lake

#### Managed PostgreSQL (AWS RDS / Aurora, GCP Cloud SQL, Neon, Azure Postgres)
1. Provision PostgreSQL 16+ with the **`pgvector`** extension enabled (`CREATE EXTENSION IF NOT EXISTS vector;`).
2. Point `DATABASE_URL` at the managed database (with SSL enabled, e.g., `?sslmode=require`):
   ```env
   DATABASE_URL=postgresql://reef_admin:<password>@<db-host>:5432/reef?sslmode=require
   ```
3. On startup, `db.init_db()` creates the 10 tenant-scoped tables, enables `FORCE ROW LEVEL SECURITY`, and creates the `reef_tenant_rls` (`NOBYPASSRLS`) role.
4. *(Recommended for strict multi-tenant production)* Create a separate non-owner runtime DB user granted `reef_tenant_rls` and set:
   ```env
   GLASSREEF_DB_RUNTIME_URL=postgresql://reef_runtime:<password>@<db-host>:5432/reef?sslmode=require
   ```
   *(In Helm, set `postgres.enabled: false` and supply `DATABASE_URL` via your ExternalSecret / `values-*.yaml`.)*

#### Swapping Evidence & Artifact Storage (`BlobStore`)
| Backend | `.env` Configuration |
| :--- | :--- |
| **AWS S3 / Cloudflare R2 / MinIO / RustFS** | `GLASSREEF_EVIDENCE_BACKEND=s3`, `GLASSREEF_S3_BUCKET=<bucket>`, `GLASSREEF_S3_ENDPOINT=https://s3.us-east-1.amazonaws.com` *(or R2/MinIO URL)*, `GLASSREEF_S3_ACCESS_KEY=...`, `GLASSREEF_S3_SECRET_KEY=...`, `GLASSREEF_S3_REGION=us-east-1` |
| **Google Cloud Storage** | `GLASSREEF_EVIDENCE_BACKEND=gcs`, `GCS_BUCKET=<bucket>` *(uses Workload Identity / ADC; `google-cloud-storage` is lazy-loaded)* |
| **Local Filesystem** | `GLASSREEF_EVIDENCE_BACKEND=local`, `GLASSREEF_EVIDENCE_DIR=/var/lib/reef/evidence` |
| **Custom Adapter (e.g. Azure Blob)** | `GLASSREEF_EVIDENCE_BACKEND=my_adapters.azure_blob:AzureBlobStore` |

---

### Plane 4: Swapping Dispatch, Sandboxes & Observability (OTel)

#### Dispatch Queue (`DispatchBackend`)
- **Self-Hosted / K8s Default:** `GLASSREEF_DISPATCH_BACKEND=local` (bounded `asyncio.Semaphore` worker backed by Postgres `FOR UPDATE SKIP LOCKED`).
- **GCP Cloud Tasks:** `GLASSREEF_DISPATCH_BACKEND=cloud_tasks`, `CLOUD_TASKS_QUEUE=projects/<proj>/locations/<loc>/queues/<queue>`, `GLASSREEF_PUBLIC_BASE_URL=https://api.yourdomain.com`.
- **Custom Queue (AWS SQS / Azure Service Bus):** `GLASSREEF_DISPATCH_BACKEND=my_adapters.sqs:SqsDispatcher`.

#### Verification Sandboxes (`SandboxRunner`)
- **GCP Cloud Run Jobs:** `GLASSREEF_SANDBOX_BACKEND=cloud_run`, `GLASSREEF_GCP_PROJECT=<proj>`, `GLASSREEF_GCP_REGION=us-central1`, `GLASSREEF_SANDBOX_JOB_NAME=reef-sandbox-runner`, `GCS_BUCKET=<bucket>`.
- **Local Dev Only (Fail-Closed):** `GLASSREEF_SANDBOX_BACKEND=local` **and** explicit `GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX=true` (disabled by default with `HTTP 501`).
- **Custom Runner (K8s Jobs / AWS Fargate):** `GLASSREEF_SANDBOX_BACKEND=my_adapters.k8s_sandbox:K8sJobRunner`.

#### Observability (OpenTelemetry)
Point `OTEL_EXPORTER_OTLP_ENDPOINT` at any OTLP/HTTP collector (Grafana Tempo, Datadog Agent, Honeycomb, GCP Cloud Trace):
```env
OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp.your-observability.com
OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <api-key>"
```

---

### Plane 5: Swapping Tier-1 DMZ Social & Group-Chat Servers

#### Drop-In Same-Protocol Swaps (Zero Code Changes)
- **AegisPub → Mastodon, Pleroma, Akkoma, Sharkey:** Point `GLASSREEF_COMMONS_URL` and `GLASSREEF_COMMONS_TOKEN` (or `GLASSREEF_COMMONS_TOKENS_JSON`) at any Mastodon-API-compatible ActivityPub server when not using bundled AegisPub webhooks.
- **Tuwunel → Synapse, Dendrite, Conduit, or hosted Matrix:** Point `GLASSREEF_MATRIX_URL`, `GLASSREEF_MATRIX_TOKEN`, and `GLASSREEF_MATRIX_BOT_USER_ID` at any Matrix Client-Server v3 homeserver.

#### Adding a Different Social or Group-Chat Protocol (Bluesky, Zulip, Mattermost, Discourse)
Implement a `Tier1ChannelAdapter` subclass (see Section 3 below) and load it at startup via:
```env
GLASSREEF_DMZ_EXTRA_ADAPTERS=my_adapters.zulip:ZulipAdapter
```
The channel automatically inherits **all** deterministic DMZ guardrails (domain allow/blocklist, deduplication, persistent rate limits, bot-loop caps, `source=external_commons` Kanban quarantine, zero-tool LLM drafting, HITL approval, SHA-256 audit logging), appears in `GET /api/dmz/channels`, and renders in **Governance & Ops → DMZ Channels** via `<DmzChannelPanel />` with zero frontend changes.

---

## 3. Developer Guide: Writing Custom Adapters

All pluggable adapters follow the same pattern: subclass the narrow ABC, drop the module on `PYTHONPATH` (or inside `control-plane/adapters/` / `control-plane/dmz/adapters/`), and point the corresponding startup env var at `module.path:ClassName`.

### A. Custom Tier-1 DMZ Channel (`dmz/base.py`)
```python
from dmz.base import DmzChannelCapabilities, InboundDmzMessage, OutboundDmzMessage, Tier1ChannelAdapter

class ZulipAdapter(Tier1ChannelAdapter):
    @property
    def channel_id(self) -> str:
        return "zulip"

    def capabilities(self) -> DmzChannelCapabilities:
        return DmzChannelCapabilities(
            channel_id="zulip",
            display_name="Zulip Commons",
            kind="group_chat",
            protocol="zulip_api_v1",
            card_prefix="ZLP",
            draft_prefix="zdraft",
            supports_rooms=True,
            max_reply_chars=1000,
            sync_label="Sync Streams",
        )

    def is_configured(self) -> bool: ...
    def status_metadata(self) -> dict: ...
    def resolve_sync_targets(self, *, profile=None, override_token=None): ...
    def resolve_send_token(self, *, profile=None, override_token=None): ...
    async def poll_inbound(self, *, profile, access_token, cursor=None, limit=20): ...
    async def send_message(self, msg: OutboundDmzMessage, *, access_token: str): ...
```
See `tests/test_dmz_adapters.py` (`FakeZulipAdapter`) for a complete working reference.

### B. Custom `BlobStore` (`adapters/blob_store.py`)
```python
from adapters.blob_store import BlobStore

class AzureBlobStore(BlobStore):
    @property
    def backend_name(self) -> str:
        return "azure_blob"

    def put_bytes(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> str: ...
    def get_bytes(self, key: str) -> bytes | None: ...
```

### C. Custom `DispatchBackend` (`adapters/dispatch.py`) & `SandboxRunner` (`adapters/sandbox.py`)
```python
from adapters.dispatch import DispatchBackend
from adapters.sandbox import SandboxJobSpec, SandboxRunner

class SqsDispatcher(DispatchBackend):
    @property
    def backend_name(self) -> str:
        return "aws_sqs"

    async def enqueue(self, *, job_id, tenant_id, public_base_url, signature, local_executor) -> bool: ...

class K8sJobSandboxRunner(SandboxRunner):
    @property
    def backend_name(self) -> str:
        return "k8s_job"

    async def launch(self, spec: SandboxJobSpec) -> dict: ...
    def get_result(self, *, tenant_id: str, run_id: str, result_blob: str) -> dict: ...
```
See `tests/test_portability_adapters.py` for end-to-end tests of custom `BlobStore`, `DispatchBackend`, and `SandboxRunner` adapters.

---

## 4. Declarative Packs, Runtime Config & Modular Control Plane

- **Declarative Blueprint Starter Packs (`GLASSREEF_BLUEPRINTS_DIR`):** All starter packs live as `glassreef.dev/v1` YAML files in `blueprints/*.yaml` using portable `model: fast` / `model: pro` tier aliases resolved at startup to `GLASSREEF_FAST_MODEL` / `GLASSREEF_PRO_MODEL`.
- **Declarative Baseline Skills (`GLASSREEF_SKILLS_DIR`):** All baseline skills are loaded directly from `skills/*/SKILL.md` (with `category:` and `description:` frontmatter).
- **Modular FastAPI Control Plane:** Routes and adapters are cleanly split across `adapters/`, `dmz/`, `mcp_servers.py`, and `routers/` (`deps.py`, `connectors_routes.py`, `blueprints_routes.py`, `dmz_routes.py`, `federation_routes.py`, `ops_routes.py`).
