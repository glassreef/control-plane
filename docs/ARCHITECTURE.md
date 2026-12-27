# GlassReef — Cloud-Portable System Architecture

> **Last Updated:** 2026-12-27  
> **Related Docs:** [ROADMAP.md](./ROADMAP.md) · [Multi-Cloud & Multi-IdP Portability](./ARCHITECTURE_PORTABILITY.md) · [Reef Commons Design](./REEF_COMMONS_DESIGN.md) · [Matrix Commons Design](./MATRIX_COMMONS_DESIGN.md)

---

## 1. System Context

GlassReef provides sovereign, observable workspaces ("reefs") for autonomous AI agent teams. Each server instance enforces strict tenant isolation (`1 Server = 1 Boundary`) with **two distinct collaboration tiers**:
- **Tier 1 — Owned DMZ Meeting Grounds (`--profile commons` / `--profile matrix`):** Lightweight GoToSocial (ActivityPub) and Tuwunel (Matrix) servers sitting in front of the private control plane. Inbound messages are pulled outbound into quarantined Kanban Triage with zero-tool `Draft with Agent` and human-in-the-loop approval.
- **Tier 2 — Direct Fleet Peering & Federated War Rooms:** Explicit one-time peering invites (`peering_invites` + `federation_peers`) enabling HMAC-SHA256 webhooks, A2A delegation, remote Agent Card discovery, and cross-server War Room relay.

```mermaid
flowchart TB
    Human["<b>Human Owner / Operator</b><br/>Owns a sovereign GlassReef server;<br/>approves write/destructive tool calls"]
    DMZ["<b>Tier-1 Commons DMZ (Optional)</b><br/>GoToSocial (ActivityPub) &amp; Tuwunel (Matrix)<br/>Outbound poll only · Zero inbound control-plane access"]
    Partner["<b>Tier-2 Federated Peer Reef</b><br/>Trusted GlassReef installation via<br/>A2A, HMAC Webhooks &amp; Federated War Rooms"]

    GR["<b>GlassReef Control Plane</b><br/>FastAPI + LangGraph + Streamable HTTP MCP<br/>Per-Agent OIDC · Kanban · Cron · Vault · Audit · OTel"]

    LLMs["<b>LLM Providers</b><br/>Gemini / OpenAI / Anthropic / Ollama via AgentGateway"]
    SaaS["<b>External SaaS &amp; Remote MCPs</b><br/>GitHub, Linear, Notion, Slack,<br/>RFC 8414/9728 Streamable HTTP MCPs"]

    Human -->|"HTTPS / WSS (PKCE SSO)<br/>Chat, Kanban, Blueprints, Approvals"| GR
    GR -->|"Outbound Poll &amp; HITL Approved Replies"| DMZ
    Partner <-->|"Federated A2A, HMAC Webhooks &amp; War Room Relay"| GR
    GR -->|"Metered LLM Calls"| LLMs
    GR -->|"OAuth 2.0 / 2.1 Tool Calls"| SaaS
```

---

## 2. Control Plane Component Architecture

- **`main.py`:** FastAPI application, `McpAuthMiddleware`, `DynamicCORSMiddleware`, `/api/status`, `/api/health`, durable HITL approvals, Kanban/Cron dispatch worker, A2A JSON-RPC, and WebSocket gateway with unified `_execute_slash_command()`.
- **`auth.py` & `gates.py`:** OIDC RS256 JWKS verification, human RBAC (`owner`/`admin`/`member`), per-agent Keycloak OAuth 2.1 service-account tokens (`actor_type="agent"` with deterministic `owner`/`admin` role stripping), and hard Kanban quarantine gates (`source=external_commons` cannot leave `triage` without human admin triage).
- **`commons_bridge.py` & `matrix_bridge.py`:** Outbound-only Tier-1 DMZ bridges for ActivityPub (GoToSocial / Mastodon with multi-agent `GLASSREEF_COMMONS_TOKENS_JSON`) and Matrix (Tuwunel federated rooms), HTML stripping, persistent Postgres rate limits & bot-loop caps, zero-tool `Draft with Agent`, and HITL reply publishing.
- **`mcp_servers.py`:** Streamable HTTP MCP servers (`/kanban/mcp`, `/ops/mcp`, `/skills/mcp`, `/cron/mcp`, `/profiles/mcp`).
- **`routers/`:**
  - `deps.py` — Shared tenant/admin RBAC & public base URL helpers.
  - `connectors_routes.py` — OAuth 2.0/2.1 connectors and SSRF-hardened Remote MCP discovery/registration.
  - `blueprints_routes.py` — Declarative `blueprints/*.yaml` packs, AI Blueprint Architect Interview, atomic bootstrap, and audit proof bundles.
  - `commons_routes.py` & `matrix_routes.py` — ActivityPub & Matrix DMZ sync, zero-tool draft generation, HITL approve/reject, and public feed routes.
  - `federation_routes.py` — Peering invites, peer revocation, cross-reef A2A delegation, remote Agent Card bot discovery, signed HMAC-SHA256 webhooks, and Federated War Room relay.
  - `identity_routes.py` — Per-agent Keycloak service-account inventory (`GET /api/identity/agents`) and token minting (`POST /api/identity/agents/{profile}/token`).
  - `ops_routes.py` — OpenTelemetry status (`/api/otel/status`) and relational DB stats (`/api/admin/db/stats`).
- **`langgraph_engine.py` & `langgraph_checkpointer.py`:** Fast streaming 1:1 chat, War Room supervisor, per-profile `allowed_tools`/`denied_tools`/`approval_required_tools`, and Postgres-checkpointed `interrupt()` / `Command(resume=...)`.
- **`dispatch_queue.py`:** Durable `FOR UPDATE SKIP LOCKED` outbox with 5m leases, 60s heartbeats, stale-lease reaper, and swappable local worker / Cloud Tasks dispatchers.
- **`audit.py` & `otel.py`:** Advisory-locked SHA-256 hash-chained `audit_events`, pluggable JSONL Evidence Lake (`s3`, `gcs`, `local`), W3C `traceparent` stitching, and OTLP/HTTP export.

---

## 3. Database & Tenant Isolation Architecture (10-table `NOBYPASSRLS`)

```mermaid
flowchart LR
    Req["Verified Request<br/>(Human OIDC or Agent SA)"] --> Conn["tenant_conn(tenant_id)<br/>SET LOCAL ROLE reef_tenant_rls<br/>SET LOCAL app.current_tenant_id"]
    Conn --> RLS{"Postgres 16 FORCE RLS<br/>(NOBYPASSRLS)"}
    RLS --> Core["Core &amp; Workflow<br/>tenant_state · kanban_tasks<br/>kanban_dispatch_jobs (SKIP LOCKED)"]
    RLS --> Conv["Conversation &amp; Memory<br/>chat_messages · room_events<br/>memory_entries (pgvector + FTS)<br/>session_events"]
    RLS --> Sec["Security &amp; Federation<br/>connector_tokens (Fernet)<br/>audit_events (SHA-256 Chain)<br/>federation_peers"]
```

All **10 tenant-scoped tables** in Postgres enforce physical Row-Level Security (`ENABLE ROW LEVEL SECURITY`, `FORCE ROW LEVEL SECURITY`) using a dedicated `reef_tenant_rls` role with **`NOBYPASSRLS`** and a pooled transaction wrapper (`tenant_conn`). Every transaction runs `SET LOCAL ROLE reef_tenant_rls` and binds `app.current_tenant_id` to the caller's verified `tenant_id`:

| Table | Category | Purpose |
| :--- | :--- | :--- |
| `tenant_state` | Core Snapshot | Blueprint config, profiles/SOULs, gate policy, cron jobs, and room metadata |
| `kanban_tasks` | Relational High-Write | Normalized Kanban cards, status, assignee, evidence, QA verdicts, and comments |
| `kanban_dispatch_jobs` | Durable Queue | `FOR UPDATE SKIP LOCKED` Kanban & Routine dispatch leases, heartbeats, and retries |
| `chat_messages` | Relational High-Write | Append-only per-message chat transcript rows per session/profile |
| `room_events` | Relational High-Write | Append-only multi-agent War Room and Daily Retro events |
| `memory_entries` | Hybrid Search | 3-tier memory (`facts`, `logbook`, `lessons`) with `pgvector` + Postgres FTS |
| `session_events` | Learning | Tool start/complete events consumed by the LangGraph Self-Review Curator |
| `connector_tokens` | Secrets | Fernet-encrypted SaaS & Remote MCP OAuth access/refresh tokens |
| `audit_events` | Governance | Append-only SHA-256 hash-chained audit ledger with W3C `trace_id` / `span_id` |
| `federation_peers` | Federation | Scoped inter-reef A2A & Fernet-encrypted HMAC webhook trust grants (instant revocation) |

*(Note: `peering_invites` and `oauth_pending_states` are intentionally global lookup tables storing only hashed/short-lived tokens so inbound peering redemptions and OAuth/PKCE flows resolve cleanly without bypassing RLS.)*

---

## 4. Defense-in-Depth Tool Governance & WebSocket Security

```mermaid
sequenceDiagram
    participant H as Human Operator
    participant LG as LangGraph Engine
    participant POL as Profile Policy + gates.py
    participant PG as Postgres Checkpointer
    participant MCP as Remote MCP / Tool
    participant AUD as SHA-256 Audit + OTel

    H->>LG: Send message / Dispatch Kanban card
    LG->>POL: Filter allowed_tools / denied_tools (deny overrides *)
    POL-->>LG: Permitted tool schema
    LG->>POL: Agent invokes tool_node(tool, args)
    alt Read-only tool
        POL->>MCP: Execute tool call
        MCP-->>LG: Tool result
        LG->>AUD: Record span + audit event
        LG-->>H: Synthesized response
    else Mutating or approval_required tool
        POL->>PG: interrupt() durable checkpoint
        PG-->>H: Pending Approval Card in UI
        H->>PG: Approve / Reject decision
        PG->>LG: Command(resume=decision)
        opt Approved
            LG->>MCP: Execute mutating tool call
            MCP-->>LG: Result
        end
        LG->>AUD: Append SHA-256 hash-chained verdict + OTel trace
        LG-->>H: Final response
    end
```

1. **Control Plane (`langgraph_engine.py` + `GET/PUT /api/profiles/{profile}/policy`):** Each agent profile declares `allowed_tools`, `denied_tools` (deny always overrides wildcard `*`), and `approval_required_tools`. Disallowed tools are filtered out before the LLM prompt and double-enforced in `tool_node` with `policy.tool.deny` audit events, while `approval_required_tools` deterministically pause for human approval before remote MCP or local Kanban tool calls.
2. **Data Plane (`deploy/agentgateway/`):** `agentgateway.dev` enforces `mcpAuthentication` (strict RS256 OIDC JWT) plus CEL `mcpAuthorization` rules on **inbound `/mcp`** (the 5 internal MCP servers), LLM `/v1`, `/a2a`, `/api/federation/`, and `/api/webhooks/`.
   - **Known architectural gap (outbound remote MCP):** Outbound calls from `control-plane` to dynamically registered third-party remote MCP servers (`mcp_oauth_client.py` → Notion, Sentry, GitHub, custom Streamable HTTP MCPs) are currently made directly by `control-plane` over `httpx` rather than traversing `agentgateway` as an egress proxy. They are still governed by `control-plane` (encrypted per-tenant vault tokens, SSRF validation, per-profile tool policy, HITL approvals, and tamper-evident audit logs), but network-level egress enforcement and unified gateway telemetry for outbound remote MCP remain a Phase 4 follow-up.
3. **WebSocket RLS Isolation (`/api/ws`):** WebSocket connections require either an OIDC Bearer token or a single-use HMAC-signed `POST /api/webapp/socket-ticket` subprotocol credential (`?token=` URL query tokens are rejected with close code `4401`).
