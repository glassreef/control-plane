# GlassReef — Kubernetes Helm Chart (`glassreef-stack`)

Single cloud-portable Helm chart targeting **OrbStack Local K8s**, **AWS EKS**, **Azure AKS**, **GCP GKE**, and air-gapped on-prem Kubernetes.

## Deploy on Local OrbStack Kubernetes (Trusted HTTPS)

Install `ingress-nginx` once so OrbStack's automatic trusted TLS (`*.k8s.orb.local`) terminates HTTPS cleanly (required by browser WebCrypto for PKCE SSO and the Credential Vault):

```bash
helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx
helm repo update
helm upgrade --install ingress-nginx ingress-nginx/ingress-nginx \
  -n ingress-nginx --create-namespace \
  --set controller.watchIngressWithoutClass=true --wait
```

Deploy `glassreef-stack` from the published OCI chart + GHCR images (no local build required):

```bash
helm upgrade --install reef oci://ghcr.io/glassreef/charts/glassreef-stack \
  --version 0.3.2 \
  -n glassreef-stack --create-namespace \
  -f deploy/helm/glassreef-stack/values-orbstack.yaml \
  --set-string secrets.googleApiKey="$GOOGLE_API_KEY"
```

Or deploy from a local checkout when developing chart/image changes:

```bash
cd deploy/helm/glassreef-stack
helm upgrade --install reef . \
  -n glassreef-stack --create-namespace \
  -f values-orbstack.yaml \
  --set controlPlane.image=reef/control-plane:local \
  --set reefWeb.image=glassreef/web:local \
  --set-string secrets.googleApiKey="$GOOGLE_API_KEY"
```

### OrbStack K8s Trusted HTTPS Endpoints (no port numbers)
- **GlassReef Web:** `https://reef.k8s.orb.local` (Server Address: `https://reef-api.k8s.orb.local`)
- **Control Plane API:** `https://reef-api.k8s.orb.local/api/health`
- **Keycloak SSO:** `https://reef-auth.k8s.orb.local` (`admin` / `reef-k8s-admin`)
- **AgentGateway Edge:** `https://reef-gateway.k8s.orb.local/api/status`
- **Jaeger OTel Traces:** `https://reef-jaeger.k8s.orb.local`

Seed a local dev user in OrbStack K8s Keycloak:
```bash
KC_URL=https://reef-auth.k8s.orb.local \
KC_BOOTSTRAP_ADMIN_PASSWORD=reef-k8s-admin \
../../compose/seed-local-user.sh dev reef-k8s-dev
```

## Container Images Used
- **GlassReef-published (`ghcr.io/glassreef/*`):** `control-plane`, `web` (multi-arch `linux/amd64`, `linux/arm64`)
- **Optional Tier-1 DMZ sidecars (`ghcr.io/eidolonlabs-ai/*`):** `aegispub:0.2.1` (`aegispub.enabled`, ActivityPub DMZ) and `matrix-e2ee:0.1.0` (`matrixE2ee.enabled`, pure-Go Postgres Matrix Olm/Megolm E2EE sidecar; release updates by tagging `vX.Y.Z` in `eidolonlabs-ai/aegispub` or `eidolonlabs-ai/matrix-e2ee` and bumping `values.yaml` + `deploy/compose/docker-compose.yml`)
- **Pinned official upstream OSS:** `quay.io/keycloak/keycloak:26.8.4` (realm imported via ConfigMap), `ghcr.io/agentgateway/agentgateway` (digest-pinned, config via ConfigMap), `pgvector/pgvector:pg16`, `rustfs/rustfs` (digest-pinned), `otel/opentelemetry-collector-contrib:0.114.0`, `jaegertracing/all-in-one:1.62.0`

## Deploy on Enterprise Cloud K8s (Managed Postgres / IdP / S3 / OTel)
In production cloud profiles, in-cluster stateful pods (`postgres`, `keycloak`, `rustfs`, `observability`) default to `enabled: false` so only the stateless GlassReef plane (`control-plane`, `agentgateway`, `glassreef-web`, `CronJob`) runs in Kubernetes while plugging into RDS/Azure PG/Cloud SQL, Entra/Okta, S3/GCS, and Datadog/Cloud Trace:

- **AWS EKS:** `helm upgrade --install glassreef . -n glassreef-stack --create-namespace -f values-eks.yaml`
- **Azure AKS:** `helm upgrade --install glassreef . -n glassreef-stack --create-namespace -f values-aks.yaml`
- **GCP GKE:** `helm upgrade --install glassreef . -n glassreef-stack --create-namespace -f values-gke.yaml`

## Day-2 Operations
- **[Post-Install & Day-2 Checklist](../../../docs/runbooks/POST_INSTALL_CHECKLIST.md)** — secret rotation, Keycloak RBAC users, backups, and upgrades.
- **[Public Endpoints & Tunnels](../../../docs/runbooks/PUBLIC_ENDPOINTS_AND_TUNNELS.md)** — Ingress, Cloudflare Tunnel, Tailscale, and OAuth callback URLs.
