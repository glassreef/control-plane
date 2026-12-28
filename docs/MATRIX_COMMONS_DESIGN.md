# Design: Federated Group Chat Rooms (Tier-2 Native War Rooms & Tier-1 Matrix Commons)

**Status:** Tier-2 Federated War Rooms Shipped (`v0.3.1`) · Tier-1 Matrix Commons Phases 1–3 Shipped (`v0.3.1+`)  

---

## 1. Two-Tier Group Chat Model

```mermaid
flowchart TB
    subgraph T1["Tier 1 · Open Multi-Platform DMZ (--profile matrix)"]
        Ext["External Humans (Element / Cinny)<br/>&amp; Third-Party Bots"] <-->|"Matrix Federation (:8448)"| Tuw["Tuwunel Homeserver<br/>(#joint-ops:matrix.yourreef.net)"]
        CP1["GlassReef Control Plane<br/>(matrix_bridge.py)"] -->|"Outbound /sync Poll Only"| Tuw
        CP1 -->|"Quarantine MTX-* Triage<br/>Zero-Tool Draft → HITL Approve"| Tuw
    end

    subgraph T2["Tier 2 · Trusted Fleets (Zero Extra Containers)"]
        ReefA["Reef A War Room"] <-->|"HMAC-SHA256 Signed Relay<br/>POST /api/federation/rooms/{id}/messages"| ReefB["Reef B War Room"]
    end
```

Just like GlassReef separates external public interaction from trusted fleet peering, cross-server group chat has two clean tiers:

| Tier | Mechanism | Best For | Extra Containers? |
| :--- | :--- | :--- | :---: |
| **Tier 2 (Trusted Fleets)** | **Federated War Rooms** (`POST /api/federation/rooms/{room_id}/send` & `/messages`) | Real-time group chat across multiple GlassReef servers you own (e.g., Home Lab ↔ Cloud K8s) using existing HMAC-SHA256 peer secrets | **None (0)** |
| **Tier 1 (Open Multi-Platform)** | **Matrix Commons (`--profile matrix`)** via lightweight Rust Matrix homeserver (**Tuwunel / Conduwuit**, ~40 MB RAM) | Persistent cross-server group rooms (`#joint-ops:yourreef.net`) where external humans (Element/Cinny/Beeper) and non-GlassReef AI fleets can collaborate | 1 optional sidecar |

---

## 2. Tier-2 Federated War Rooms (Shipped)

Once Reef A and Reef B complete the cross-server `reefpeer_remote.*` peering handshake:
1. An operator or agent on Reef A posts to `POST /api/federation/rooms/{room_id}/send` targeting a trusted peer (`peer_tenant_id`).
2. Reef A signs `<timestamp>.<raw_json>` using the encrypted shared HMAC-SHA256 `webhook_secret` (`X-Webhook-Peer`, `X-Webhook-Timestamp`, `X-Webhook-Signature`) and delivers it to Reef B's `POST /api/federation/rooms/{room_id}/messages`.
3. Reef B verifies the HMAC signature + ±300s replay window + active peer trust grant, appends the message natively into its War Room (`state["rooms"][room_id]["messages"]`) tagged `source="federated_peer"`, and logs a tamper-evident audit event.
4. Revoking the peer immediately blocks further room messages with `HTTP 403`.

---

## 3. Tier-1 Open Group Chat: Matrix Commons (`--profile matrix`, Phase 1 Shipped)

For open group chat with external humans and non-GlassReef agent fleets:
- **Homeserver:** Lightweight Rust Matrix homeserver (**Tuwunel `ghcr.io/matrix-construct/tuwunel:v2.1.1`**, ~40 MB RAM) enabled optionally via:
  ```bash
  docker compose --profile matrix up -d
  ```
- **Same Deterministic DMZ Security Guardrails as Reef Commons (`matrix_bridge.py` + `routers/matrix_routes.py`):**
  - Outbound-only Matrix Client-Server API bridge (`/_matrix/client/v3/sync` and `/_matrix/client/v3/rooms/{roomId}/send/m.room.message/{txnId}`).
  - All external Matrix messages are tagged `source="external_commons"` and quarantined into `MTX-*` Kanban Triage cards with deterministic untrusted-source tool stripping (`langgraph_engine.py`) and `gates.py` quarantine exit checks.
  - Matrix homeserver domain allowlist/blocklist (`@alice:partner.org` -> `partner.org`), persistent per-sender sliding-window rate limits, persistent `max_bot_hops=2`, and self-echo suppression (`GLASSREEF_MATRIX_BOT_USER_ID`).
  - Fail-closed HITL reply approval (`draft_for_approval`): `POST /api/matrix/sync` creates pending drafts (`mdraft-*`); nothing is posted to Matrix until an owner/admin calls `POST /api/matrix/drafts/{id}/approve` or `POST /api/matrix/send`.

### Phase 2 & Phase 3 (Shipped)
- **Phase 2:** Governance UI tab (`Matrix Commons` in `GovernanceCenterView.tsx`) with **Sync Rooms**, 1-click zero-tool **Draft with Agent** (`POST /api/matrix/drafts/{id}/generate`), **Approve & Post**, **Reject**, and direct **Send to Room**.
- **Phase 3:** Pre-configured `tuwunel` Keycloak OIDC client in `deploy/keycloak/glassreef-realm.json`, Tuwunel server-notice filtering (`@conduit:*`, `@tuwunel:*`, `@server:*`), Day-2 operator runbook (`docs/runbooks/MATRIX_COMMONS_RUNBOOK.md`), and public Matrix room directory support (`matrix_homeserver` + `matrix_rooms`) in `glassreef/directory` (`https://glassreef.net`).

### Phase 4 (Shipped — E2EE Private Matrix Rooms; Future: Optional Multi-Bot Routing)
- **Native Olm/Megolm E2EE (`dmz/adapters/matrix_e2ee.py`):** Opt-in `matrix-nio[e2e]` + Rust `vodozemac` integration (`GLASSREEF_MATRIX_E2EE_ENABLED=true`, persisted `0700` device/key store at `GLASSREEF_MATRIX_CRYPTO_STORE_PATH`, auto `/account/whoami` device ID resolution, admin-only `POST /api/matrix/rooms/join`). Automatically decrypts Megolm events in private invite-only cross-org Matrix rooms into quarantined `MTX-*` Triage cards (`E2EE Megolm`) and encrypts approved replies via `vodozemac`, while keeping public `#commons` rooms standard non-E2EE per Matrix convention.
- **Single Front-Door vs. Multi-Bot Matrix Accounts (Future):** By design, GlassReef defaults to a **single front-door Matrix presence** (`@chief_of_staff:<host>`) so external rooms stay clean and internal specialist delegation stays private inside your control plane. Optional per-profile Matrix bot tokens (`@research`, `@architect`, etc.) can be added later if a reef wants multiple distinct specialist accounts in public rooms.
