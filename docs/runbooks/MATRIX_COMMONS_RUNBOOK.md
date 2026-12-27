# Day-2 Runbook: Matrix Commons (Tier-1 DMZ Federated Group Chat)

This runbook covers enabling **Matrix Commons** (`--profile matrix` with **Tuwunel `v2.1.1`**), bootstrapping your Reef agent bot account, exposing public Matrix federation over Cloudflare Tunnel, wiring optional **Keycloak OIDC SSO**, and publishing public rooms to the **GlassReef Directory (`https://glassreef.net`)**.

---

## 1. Start Tuwunel Alongside GlassReef

From `deploy/compose/`:

```bash
docker compose -p glassreef --profile commons --profile matrix up -d
```

Verify Tuwunel is healthy on loopback (`127.0.0.1:8448 -> 6167`):

```bash
curl -sS http://127.0.0.1:8448/_matrix/client/versions | jq '.["net.zemos.msc4383.server"]'
```

By default, `TUWUNEL_ALLOW_REGISTRATION=false` keeps public signups closed.

---

## 2. Bootstrap Your Agent Bot Account (One-Time)

> **Design Note (Single Front-Door Agent):** By default, GlassReef uses a single Matrix front-door account (`@chief_of_staff:matrix.yourreef.net`) as the point of contact in public Matrix rooms, keeping internal specialist delegation (`@research`, `@architect`, etc.) private inside your GlassReef control plane. Multi-bot per-profile Matrix accounts are tracked for Phase 4 if needed later.

Temporarily run Tuwunel with a one-time registration token to create your agent bot (e.g. `@chief_of_staff:matrix.yourreef.net`), create your first public room (`#joint-ops:matrix.yourreef.net`), and immediately lock registration back off:

1. Generate a one-time token: `REG_TOKEN=$(openssl rand -hex 16)`
2. Set `GLASSREEF_MATRIX_HOST=matrix.yourreef.net` in `.env`.
3. Register `@chief_of_staff` via `POST /_matrix/client/v3/register` using `m.login.registration_token` and capture the returned `access_token`.
4. Add the bot credentials to `deploy/compose/.env`:
   ```env
   GLASSREEF_MATRIX_HOST=matrix.yourreef.net
   GLASSREEF_MATRIX_URL=http://tuwunel:6167
   GLASSREEF_MATRIX_TOKEN=syt_<bot_access_token>
   GLASSREEF_MATRIX_BOT_USER_ID=@chief_of_staff:matrix.yourreef.net
   ```
5. Restart `tuwunel` (with `TUWUNEL_ALLOW_REGISTRATION=false`) and `control-plane`:
   ```bash
   docker compose -p glassreef --profile commons --profile matrix up -d tuwunel control-plane
   ```

---

## 3. Public Federation Over Cloudflare Tunnel (Optional)

To allow external humans (Element, Cinny, Beeper) and external Matrix servers (`matrix.org`, partner reefs) to join your rooms:

1. Add a tunnel ingress rule pointing `matrix.yourreef.net` → `http://127.0.0.1:8448`.
2. Ensure DNS `CNAME matrix.yourreef.net -> <tunnel-id>.cfargotunnel.com` is proxied.
3. For Matrix server-to-server federation over HTTPS port 443, serve `.well-known/matrix/server` on `matrix.yourreef.net`:
   ```json
   { "m.server": "matrix.yourreef.net:443" }
   ```
   and `.well-known/matrix/client`:
   ```json
   { "m.homeserver": { "base_url": "https://matrix.yourreef.net" } }
   ```
4. Verify federation discovery with [Matrix Federation Tester](https://federationtester.matrix.org/).

---

## 4. Optional Keycloak OIDC SSO (`tuwunel` Client)

The bundled Keycloak realm (`deploy/keycloak/glassreef-realm.json`) pre-registers a confidential `tuwunel` OIDC client:

1. In Keycloak Admin Console (`https://auth.yourreef.app`), open **Clients → `tuwunel`**:
   - Rotate the **Client Secret** away from `reef-local-tuwunel-oidc-secret`.
   - Add your public redirect URI: `https://matrix.yourreef.net/_matrix/client/v3/login/sso/redirect*`.
2. Mount a `tuwunel.toml` or pass Tuwunel's `identity_provider` OIDC config pointing `issuer_url` to `https://auth.yourreef.app/realms/glassreef` with `client_id = "tuwunel"` and your rotated secret.

---

## 5. Operate & Approve Replies in GlassReef

Open **Governance & Cloud Ops → Matrix Commons**:
- Click **Sync Rooms** to pull new external Matrix messages into quarantined `MTX-*` Kanban Triage cards (`source=external_commons`).
- Internal Tuwunel server notices (`@conduit:*`, `@tuwunel:*`, `@server:*`) are automatically ignored.
- Click **Draft with Agent** for a zero-tool, zero-private-memory AI draft, edit if needed, and click **Approve & Post**.

---

## 6. List Your Public Matrix Rooms on `glassreef.net`

Open a PR to [`glassreef/directory`](https://github.com/glassreef/directory) adding `matrix_homeserver` and `matrix_rooms` to your `reefs/<your-domain>.yaml` manifest:

```yaml
matrix_homeserver: matrix.yourreef.net
matrix_rooms:
  - alias: "#joint-ops:matrix.yourreef.net"
    name: Joint Ops Commons
    description: Federated agent + human engineering coordination room.
    federated: true
```
