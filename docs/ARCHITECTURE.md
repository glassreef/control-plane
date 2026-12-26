# GlassReef — Cloud-Portable System Architecture

> **Last Updated:** 2026-12-26  
> **Companion Docs:** [ROADMAP.md](./ROADMAP.md) · [Multi-Cloud & Multi-IdP Portability](./ARCHITECTURE_PORTABILITY.md)

---

## 1. System Context

GlassReef provides sovereign, observable workspaces ("reefs") for autonomous AI agent fleets. Each server instance enforces strict tenant isolation (`1 Server = 1 Boundary`) while supporting explicit Mastodon-style federation (`peering_invites` + `federation_peers` + HMAC-SHA256 webhooks) so independent reefs can collaborate safely.

```mermaid
flowchart TB
    Human["<b>Human Owner / Operator</b><br/>Owns a sovereign GlassReef server;<br/>approves write/destructive tool calls"]
    Partner["<b>Federated Peer Reef</b><br/>Another GlassReef installation<br/>communicating via A2A &amp; HMAC Webhooks"]

    GR["<b>GlassReef Control Plane</b><br/>FastAPI + LangGraph + Streamable HTTP MCP<br/>Durable Kanban · Cron · Vault · Audit · OTel"]

    LLMs["<b>LLM Providers</b><br/>Gemini / OpenAI / Anthropic via AgentGateway"]
    SaaS["<b>External SaaS &amp; Remote MCPs</b><br/>GitHub, Linear, Notion, Slack,<br/>RFC 8414/9728 Streamable HTTP MCPs"]

    Human -->|"HTTPS / WSS (PKCE SSO)<br/>Chat, Kanban, Blueprints, Approvals"| GR
    Partner <-->|"Federated A2A &amp; HMAC-SHA256 Webhooks"| GR
    GR -->|"Metered LLM Calls"| LLMs
    GR -->|"OAuth 2.0 / 2.1 Tool Calls"| SaaS
```

---

## 2. Control Plane Component Architecture

- **`main.py`:** FastAPI application, `McpAuthMiddleware`, `DynamicCORSMiddleware`, `/api/status`, `/api/health`, durable HITL approvals, Kanban/Cron dispatch worker, A2A JSON-RPC, and WebSocket gateway with unified `_execute_slash_command()`.
- **`mcp_servers.py`:** Streamable HTTP MCP servers (`/kanban/mcp`, `/ops/mcp`, `/skills/mcp`, `/cron/mcp`, `/profiles/mcp`).
- **`routers/`:**
  - `deps.py` — Shared tenant/admin RBAC & public base URL helpers.
  - `connectors_routes.py` — OAuth 2.0/2.1 connectors and SSRF-hardened Remote MCP discovery/registration.
  - `blueprints_routes.py` — Declarative `blueprints/*.yaml` packs, AI Blueprint Architect Interview, atomic bootstrap, and audit proof bundles.
  - `federation_routes.py` — Peering invites, peer revocation, cross-reef A2A delegation, and signed HMAC-SHA256 webhooks → Kanban dispatch.
  - `ops_routes.py` — OpenTelemetry status (`/api/otel/status`) and relational DB stats (`/api/admin/db/stats`).
- **`langgraph_engine.py` & `langgraph_checkpointer.py`:** Fast streaming 1:1 chat, War Room supervisor, per-profile `allowed_tools`/`denied_tools`/`approval_required_tools`, and Postgres-checkpointed `interrupt()` / `Command(resume=...)`.
- **`dispatch_queue.py`:** Durable `FOR UPDATE SKIP LOCKED` outbox with 5m leases, 60s heartbeats, stale-lease reaper, and swappable local worker / Cloud Tasks dispatchers.
- **`audit.py` & `otel.py`:** Advisory-locked SHA-256 hash-chained `audit_events`, pluggable JSONL Evidence Lake (`s3`, `gcs`, `local`), W3C `traceparent` stitching, and OTLP/HTTP export.

---

## 3. Database & Tenant Isolation Architecture (10-table `NOBYPASSRLS`)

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

1. **Control Plane (`langgraph_engine.py` + `GET/PUT /api/profiles/{profile}/policy`):** Each agent profile declares `allowed_tools`, `denied_tools` (deny always overrides wildcard `*`), and `approval_required_tools`. Disallowed tools are filtered out before the LLM prompt and double-enforced in `tool_node` with `policy.tool.deny` audit events, while `approval_required_tools` deterministically pause for human approval before remote MCP or local Kanban tool calls.
2. **Data Plane (`deploy/agentgateway/`):** `agentgateway.dev` enforces `mcpAuthentication` (strict RS256 OIDC JWT) plus CEL `mcpAuthorization` rules on `/mcp`.
3. **WebSocket RLS Isolation (`/api/ws`):** WebSocket connections require either an OIDC Bearer token or a single-use HMAC-signed `POST /api/webapp/socket-ticket` subprotocol credential (`?token=` URL query tokens are rejected with close code `4401`).
