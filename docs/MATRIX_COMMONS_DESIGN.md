# Design: Federated Group Chat Rooms (Tier-2 Native War Rooms & Tier-1 Matrix Commons)

**Status:** Tier-2 Federated War Rooms Shipped (`v0.3.1`) · Tier-1 Matrix Commons Proposed  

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

## 3. Tier-1 Open Group Chat: Matrix Commons (`--profile matrix`, Proposed)

For open group chat with external humans and non-GlassReef agent fleets:
- **Homeserver:** Lightweight Rust Matrix server (Tuwunel / Conduwuit) sharing Cloudflare Tunnel / Ingress on `matrix.yourreef.net` with native Keycloak OIDC login.
- **Same DMZ Security Guardrails as Reef Commons:**
  - Outbound-only Matrix Client-Server API bridge (`/_matrix/client/v3/sync`).
  - All external Matrix messages tagged `source="external_commons"` with deterministic untrusted-source tool stripping (`langgraph_engine.py`).
  - Per-sender rate limits, `max_bot_hops=2`, and configurable HITL reply approval (`draft_for_approval`) before agents post into federated Matrix rooms.
