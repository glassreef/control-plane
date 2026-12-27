# Public Endpoints, Reverse Proxies & Cloudflare Tunnel Runbook

By default, GlassReef Docker Compose binds every port strictly to `127.0.0.1`. This runbook explains **exactly which endpoints should be public vs. strictly private**, and gives copy-paste configurations for **Cloudflare Tunnel** (Proxmox / home lab), **Tailscale / Reverse Proxy**, and **Kubernetes Ingress**.

---

## 1. Public vs. Private Endpoint Exposure Matrix

```mermaid
flowchart LR
    Internet["Public Internet<br/>(Browsers · OAuth · Federation)"] -->|"HTTPS 443"| Edge["Cloudflare Tunnel / Caddy / K8s Ingress"]

    subgraph Public["Exposed via Reverse Proxy / Tunnel (127.0.0.1 bound)"]
        Web["Web PWA (:4173)<br/>reef.yourdomain.com"]
        API["Control Plane API (:8080)<br/>api.yourdomain.com"]
        Auth["Keycloak OIDC (:8081)<br/>auth.yourdomain.com"]
        DMZ["Optional DMZ Sidecars<br/>GoToSocial (:8088) · Tuwunel (:8448)"]
    end

    subgraph Private["STRICTLY PRIVATE · Internal Network Only (NEVER Expose)"]
        PG["PostgreSQL 16 (:5432)"]
        S3["RustFS S3 (:9000 / :9001)"]
        OTel["OTel Collector (:4317 / :4318)"]
        Jaeger["Jaeger UI (:16686)<br/>(SSH / Tailscale / Zero Trust only)"]
    end

    Edge --> Web
    Edge --> API
    Edge --> Auth
    Edge -.->|"Optional profiles"| DMZ
    API --> PG
    API --> S3
    API --> OTel
    OTel --> Jaeger
```

Never expose your entire container stack to the internet. Only 3 endpoints are needed for remote access (plus 1 optional DMZ endpoint for Reef Commons):

| Service | Local Port | Expose Publicly? | Example Public Hostname | Notes |
| :--- | :---: | :---: | :--- | :--- |
| **GlassReef Web UI** | `4173` | **Yes** | `https://reef.yourdomain.com` | Serves the React PWA & authenticating relay |
| **Control Plane API** | `8080` | **Yes** | `https://api.yourdomain.com` | FastAPI + WebSockets + OAuth callbacks + signed webhooks |
| **Keycloak OIDC** | `8081` | **Yes** *(if using bundled Keycloak)* | `https://auth.yourdomain.com` | Browser PKCE SSO login & token issuer. Not needed if using Entra/Okta. |
| **Reef Commons (GoToSocial)** | `8088` | **Optional (DMZ)** | `https://commons.yourdomain.com` | Only if enabling `--profile commons` for public ActivityPub handles |
| **Matrix Commons (Tuwunel)** | `8448` | **Optional (DMZ)** | `https://matrix.yourdomain.com` | Only if enabling `--profile matrix` for federated Matrix group rooms |
| **AgentGateway** | `8082` | *Optional* | `https://gw.yourdomain.com` | Only if external MCP/A2A clients connect directly to your gateway |
| **PostgreSQL 16** | `5432` | **NEVER** | *(internal only)* | Keep strictly on Docker/K8s internal network |
| **RustFS (S3)** | `9000` / `9001` | **NEVER** | *(internal only)* | Accessed internally by Control Plane; use SSH tunnel if inspecting UI |
| **OTel Collector** | `4317` / `4318` | **NEVER** | *(internal only)* | Internal telemetry ingestion only |
| **Jaeger UI** | `16686` | **NEVER** | *(VPN / Zero Trust only)* | View via SSH port-forward (`ssh -L 16686:127.0.0.1:16686`), Tailscale, or Cloudflare Access |

---

## 2. Option A: Cloudflare Tunnel (Recommended for Home Lab / Proxmox / NAT)

Cloudflare Tunnel gives you trusted HTTPS on your own domain with **zero open firewall ports** on your router.

### Step 1: Create the Tunnel & DNS Records
On your Proxmox VM or Docker host:
```bash
cloudflared tunnel login
cloudflared tunnel create glassreef

# Route subdomains to your tunnel
cloudflared tunnel route dns glassreef reef.yourdomain.com
cloudflared tunnel route dns glassreef api.yourdomain.com
cloudflared tunnel route dns glassreef auth.yourdomain.com
# Optional: Reef Commons (Tier-1 DMZ ActivityPub) & Matrix Commons (Tuwunel)
cloudflared tunnel route dns glassreef commons.yourdomain.com
cloudflared tunnel route dns glassreef matrix.yourdomain.com
```

### Step 2: Write `/etc/cloudflared/config.yml`
```yaml
tunnel: <YOUR-TUNNEL-UUID>
credentials-file: /etc/cloudflared/<YOUR-TUNNEL-UUID>.json

ingress:
  - hostname: reef.yourdomain.com
    service: http://127.0.0.1:4173
  - hostname: api.yourdomain.com
    service: http://127.0.0.1:8080
  - hostname: auth.yourdomain.com
    service: http://127.0.0.1:8081
  # Optional: Reef Commons (GoToSocial) & Matrix Commons (Tuwunel)
  - hostname: commons.yourdomain.com
    service: http://127.0.0.1:8088
  - hostname: matrix.yourdomain.com
    service: http://127.0.0.1:8448
  - service: http_status:404
```
Start the tunnel service:
```bash
sudo cloudflared service install
sudo systemctl enable --now cloudflared
```

### Step 3: Update `deploy/compose/.env`
```env
GLASSREEF_SCHEME=https
GLASSREEF_HOST=yourdomain.com

# Public URLs used for CORS, OIDC callbacks, and A2A Agent Cards
GLASSREEF_WEB_PUBLIC_URL=https://reef.yourdomain.com
GLASSREEF_PUBLIC_BASE_URL=https://api.yourdomain.com
GLASSREEF_OIDC_ISSUER=https://auth.yourdomain.com/realms/glassreef
GLASSREEF_ALLOWED_REDIRECT_URIS=https://reef.yourdomain.com/auth/callback,https://api.yourdomain.com/auth/oidc/callback

# Tell Keycloak it is behind an HTTPS proxy
KC_HOSTNAME=https://auth.yourdomain.com
KC_PROXY_HEADERS=xforwarded
```
Recreate the stack so all services pick up the HTTPS URLs:
```bash
docker compose up -d --force-recreate
```

### Step 4: Update Keycloak Redirect URIs
Open `https://auth.yourdomain.com` → realm **`glassreef`** → **Clients → `glassreef-web`**:
- **Valid redirect URIs:**
  - `https://reef.yourdomain.com/*`
  - `https://api.yourdomain.com/auth/oidc/callback`
- **Web origins:**
  - `https://reef.yourdomain.com`
- Click **Save**.

---

## 3. Option B: Reverse Proxy on a VPS (Caddy with Auto-HTTPS)

If you host GlassReef on a public VPS (Hetzner, DigitalOcean, EC2), Caddy handles automatic Let's Encrypt TLS in 12 lines:

```caddyfile
reef.yourdomain.com {
    reverse_proxy 127.0.0.1:4173
}

api.yourdomain.com {
    reverse_proxy 127.0.0.1:8080
}

auth.yourdomain.com {
    reverse_proxy 127.0.0.1:8081
}

# Optional: Reef Commons & Matrix Commons DMZ
commons.yourdomain.com {
    reverse_proxy 127.0.0.1:8088
}

matrix.yourdomain.com {
    reverse_proxy 127.0.0.1:8448
}
```
Then apply the exact same `.env` and Keycloak Redirect URI steps from **Section 2 (Steps 3–4)**.

---

## 4. Option C: Private-Only Access (Tailscale)

If you never want public DNS exposure (except optionally Reef Commons), run Tailscale on your host and use `tailscale serve` (which provides automatic `*.ts.net` HTTPS certificates):
```bash
tailscale serve --bg --https=443 http://127.0.0.1:4173
tailscale serve --bg --https=8443 http://127.0.0.1:8080
tailscale serve --bg --https=8444 http://127.0.0.1:8081
```
> **Note on OAuth Connectors with Private-Only Servers:** Third-party OAuth providers (GitHub, Slack, Google, Remote MCP OAuth 2.1) redirect the user's browser back to your Control Plane callback URL. Because the redirect happens in *your browser*, Tailscale `*.ts.net` URLs work for browser OAuth flows — however, **inbound webhooks** from external services (GitHub webhooks, federated peers) require a public HTTPS endpoint (Cloudflare Tunnel or Ingress).

---

## 5. Option D: Kubernetes Ingress (EKS / AKS / GKE / OrbStack)

The Helm chart (`oci://ghcr.io/glassreef/charts/glassreef-stack`) ships with pre-wired Ingress templates. Set your public hosts and TLS issuer in your values file:

```yaml
ingress:
  enabled: true
  className: nginx # or alb / gce / traefik
  annotations:
    cert-manager.io/cluster-issuer: letsencrypt-prod
  hosts:
    web: reef.yourdomain.com
    api: api.yourdomain.com
    auth: auth.yourdomain.com
  tls:
    enabled: true
    secretName: glassreef-tls
```

---

## 6. Third-Party OAuth Callback URLs Reference

When registering OAuth apps for external connectors, use these exact callback URLs (substituting your public Control Plane URL):

| Connector | Redirect / Callback URL |
| :--- | :--- |
| **GitHub OAuth App** | `https://api.yourdomain.com/api/connectors/oauth/github/callback` |
| **Slack OAuth App** | `https://api.yourdomain.com/api/connectors/oauth/slack/callback` |
| **Google Calendar / Workspace** | `https://api.yourdomain.com/api/connectors/oauth/google/callback` |
| **Remote MCP OAuth 2.1** | `https://api.yourdomain.com/api/mcp/remote/oauth/callback` |
| **Keycloak Browser SSO** | `https://reef.yourdomain.com/auth/callback` |
