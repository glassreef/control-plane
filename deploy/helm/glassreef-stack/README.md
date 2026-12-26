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

Deploy `glassreef-stack`:

```bash
cd deploy/helm/glassreef-stack
helm upgrade --install glassreef . \
  -n glassreef-stack --create-namespace \
  -f values-orbstack.yaml \
  --set-string secrets.googleApiKey="$GOOGLE_API_KEY"
```

### OrbStack K8s Trusted HTTPS Endpoints (no port numbers)
- **GlassReef Web:** `https://reef.k8s.orb.local` (Server Address: `https://api.k8s.orb.local`)
- **Control Plane API:** `https://api.k8s.orb.local/api/health`
- **Keycloak SSO:** `https://auth.k8s.orb.local` (`admin` / `reef-k8s-admin`)
- **AgentGateway Edge:** `https://gateway.k8s.orb.local/api/status`
- **Jaeger OTel Traces:** `https://jaeger.k8s.orb.local`
- **RustFS S3 Console:** `http://rustfs.glassreef-stack.k8s.orb.local:9001` (`reef-s3-admin` / `reef-k8s-s3-pass`)

Seed a local dev user in OrbStack K8s Keycloak:
```bash
KC_URL=https://auth.k8s.orb.local \
KC_BOOTSTRAP_ADMIN_PASSWORD=reef-k8s-admin \
../../compose/seed-local-user.sh dev reef-k8s-dev
```

## Deploy on Enterprise Cloud K8s (Managed Postgres / IdP / S3 / OTel)
In production cloud profiles, in-cluster stateful pods (`postgres`, `keycloak`, `rustfs`, `observability`) default to `enabled: false` so only the stateless GlassReef plane (`control-plane`, `agentgateway`, `glassreef-web`, `CronJob`) runs in Kubernetes while plugging into RDS/Azure PG/Cloud SQL, Entra/Okta, S3/GCS, and Datadog/Cloud Trace:

- **AWS EKS:** `helm upgrade --install glassreef . -n glassreef-stack --create-namespace -f values-eks.yaml`
- **Azure AKS:** `helm upgrade --install glassreef . -n glassreef-stack --create-namespace -f values-aks.yaml`
- **GCP GKE:** `helm upgrade --install glassreef . -n glassreef-stack --create-namespace -f values-gke.yaml`
