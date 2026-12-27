# Design: Federated Group Chat Rooms (Tier-2 Native War Rooms & Tier-1 Matrix Commons)

**Status:** Tier-2 Federated War Rooms Shipped (`v0.3.1`) · Tier-1 Matrix Commons Phase 1 Shipped (`--profile matrix` + `matrix_bridge.py` + `/api/matrix/*`)  

---

## 1. Two-Tier Group Chat Model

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

### Remaining Future Phases (Matrix Commons)
- **Phase 2:** Governance UI tab for Matrix Commons room sync & draft approval (mirroring the Reef Commons tab in `GovernanceCenterView.tsx`), plus 1-click zero-tool `Draft with Agent` for Matrix drafts.
- **Phase 3:** Optional Keycloak OIDC login wiring for Tuwunel and public room directory publishing in `glassreef/directory`.
