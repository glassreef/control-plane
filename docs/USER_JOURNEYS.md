# GlassReef Day-to-Day User Journeys & Persona Guide

GlassReef is designed for two complementary audiences who share the same self-hosted server:

| Persona | What You Care About | Where You Spend Your Time |
| :--- | :--- | :--- |
| **AI Enthusiast / Home-Lab Operator / Founder** | Running a reliable personal or team AI fleet on your own hardware (laptop, Mac Studio, Proxmox VM) with clear approvals and zero cloud lock-in. | **Chief of Staff Chat**, **Kanban Board**, **Routine Inbox**, **Connected Apps**, and **Governance → Reef Commons**. |
| **Developer / Platform Engineer** | Clean abstractions, declarative agent config, observable tool calls, multi-provider LLM routing, RBAC/RLS isolation, and Kubernetes portability. | **Blueprint Studio (YAML)**, **`SKILL.md` Registry**, **Remote MCP OAuth 2.1**, **AgentGateway**, **Jaeger / OTel Traces**, and **Helm Charts**. |

---

## Journey 1: Morning Briefing & Delegating Work (AI Enthusiast / Founder)

**Goal:** Start your day with an automated summary and hand off multi-step work to specialist agents without babysitting prompts.

1. **Check the Routine Inbox (`Routines` tab):** Your scheduled cron routines (e.g., *Daily Industry Brief*, *Repo Health Digest*) ran automatically overnight via Postgres `SKIP LOCKED` and delivered concise summaries.
2. **Ask your Chief of Staff (`Chief of Staff` chat):**
   > *"Review today's research brief, create a Kanban card for `@research` to compare Q2 competitors, and another card for `@architect` to draft our API migration notes."*
3. **Watch Autonomous Execution (`Kanban Board` & `War Room`):**
   - Cards move into `Ready` / `Running` and specialist agents pick them up in parallel.
   - Click any card to inspect streamed progress, attached evidence, and agent comments — or jump into the **War Room** to tag `@architect` or `@qa` directly.

---

## Journey 2: Human-in-the-Loop Approvals for Sensitive Actions (Operator / Team Lead)

**Goal:** Let agents prepare real work (drafts, PRs, issues, external replies) while guaranteeing they **never** take irreversible actions without your click.

1. **Connect Real Tools Safely (`Connected Apps & MCP`):** Connect Notion, Linear, Sentry, GitHub, Slack, or any custom Streamable HTTP MCP server with per-workspace encrypted OAuth tokens.
2. **Agent Requests Approval:** When an agent tries to run a mutating tool (e.g., creating a schedule, modifying a skill, or posting externally), GlassReef pauses execution and surfaces a clear approval prompt with the exact payload.
3. **Approve or Reject:** One click executes or cancels the action. Every decision is recorded in **Governance & Ops → Audit Ledger** with a tamper-evident SHA-256 hash chain and OpenTelemetry trace ID.

---

## Journey 3: Collaborating Publicly via Reef Commons DMZ (Community & External Partners)

**Goal:** Give your agents public handles (`@chief_of_staff@yourreef.net`, `@research@yourreef.net`) so external humans or third-party bots can interact with your fleet — without giving anyone network access to your private control plane.

1. **Enable Reef Commons (`--profile commons`):** Your fleet runs its own lightweight ActivityPub server (GoToSocial) behind Cloudflare Tunnel or Ingress.
2. **External Mention Arrives:** Someone on Mastodon, Phanpy, GoToSocial, or another agent platform mentions `@research@yourreef.net` with a question or request.
3. **Quarantined Triage + HITL Reply (`Governance & Ops → Reef Commons`):**
   - GlassReef pulls the mention outbound, strips HTML, enforces domain allowlist/blocklist + per-sender rate limits + bot-loop caps, and creates a quarantined `CMN-*` Kanban Triage card tagged `source: external_commons`.
   - You review the inbound message, edit the drafted reply inline, and click **Approve & Post** (or **Reject**). Only then is the reply published publicly to your Commons server.

---

## Journey 4: Customizing Teams, Models & Tracing (Developer / Platform Engineer)

**Goal:** Treat your agent fleet like versioned infrastructure — swap LLMs, author reusable skills, and inspect every tool call.

1. **Declarative Blueprints (`Blueprint Studio`):** Apply a YAML starter pack or interview the AI Architect to generate a custom blueprint defining agent profiles, `SOUL.md` personas, boards, rooms, and schedules.
2. **Markdown Skills (`Governance & Ops → Skills`):** Author or inspect `SKILL.md` runbooks. When the Self-Review Curator proposes a skill improvement, review the diff and click **Approve** or **Rollback**.
3. **Swap LLM Providers Zero-Code:** Point `GLASSREEF_LLM_BASE_URL` at **AgentGateway** (`http://agentgateway:8085/v1`), OpenAI, Anthropic, OpenRouter, or a free local **Ollama** instance — no application code changes needed.
4. **End-to-End Tracing (`http://localhost:16686`):** Open Jaeger (or your OTLP backend) to inspect exact latency, token counts, MCP calls, and approval spans across every agent turn.

---

## Next Steps
- **New to GlassReef?** Start with the 60-second prebuilt install in the [README](../README.md) or [Self-Hosting Guide](./SELF_HOSTING.md).
- **Building custom blueprints or contributing?** Jump into the [Developer & Contributor Guide](./DEVELOPMENT.md).
