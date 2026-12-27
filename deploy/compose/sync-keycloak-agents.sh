#!/usr/bin/env bash
# Provision per-agent Keycloak OAuth 2.1 Service Account clients on an existing Reef stack.
# Prompts interactively for your Keycloak master admin credentials (never hardcoded or logged),
# creates the `agent` role + agent-chief-of-staff / agent-research / agent-architect clients
# with fresh random secrets, writes GLASSREEF_AGENT_CLIENT_SECRETS_JSON into .env, and restarts control-plane.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${SCRIPT_DIR}/.env"
KC_CONTAINER="${KC_CONTAINER:-glassreef-keycloak-1}"
KC_REALM="${KC_REALM:-glassreef}"
TENANT_ID="${TENANT_ID:-reef-default}"

read -rp "Keycloak master admin username [mark-admin]: " KC_ADMIN_USER
KC_ADMIN_USER="${KC_ADMIN_USER:-mark-admin}"
read -rsp "Keycloak master admin password: " KC_ADMIN_PASS
echo ""

kcadm() {
  docker exec -i "${KC_CONTAINER}" /opt/keycloak/bin/kcadm.sh "$@"
}

echo "Authenticating to ${KC_CONTAINER} (master realm)..."
docker exec -i -e KC_ADMIN_PASS="${KC_ADMIN_PASS}" "${KC_CONTAINER}" \
  /opt/keycloak/bin/kcadm.sh config credentials \
  --server http://localhost:8080 \
  --realm master \
  --user "${KC_ADMIN_USER}" \
  --password "${KC_ADMIN_PASS}" >/dev/null

# Ensure `agent` realm role exists
kcadm create roles -r "${KC_REALM}" -s name=agent \
  -s 'description=Autonomous AI agent service-account identity (distinct from human users)' \
  >/dev/null 2>&1 || true

declare -a PROFILES=("chief_of_staff:Chief of Staff" "research:R&D Scout" "architect:System Architect")
SECRETS_JSON="{"
FIRST=1

for ENTRY in "${PROFILES[@]}"; do
  PROF="${ENTRY%%:*}"
  LABEL="${ENTRY##*:}"
  CID="agent-${PROF//_/-}"
  SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

  EXISTING_ID="$(kcadm get clients -r "${KC_REALM}" -q "clientId=${CID}" --fields id --format csv --noquotes | tail -n1 | tr -d '\r')"
  if [[ -z "${EXISTING_ID}" ]]; then
    echo "Creating Keycloak service-account client ${CID}..."
    kcadm create clients -r "${KC_REALM}" -f - >/dev/null <<JSON
{
  "clientId": "${CID}",
  "name": "Agent: ${LABEL} (GlassReef)",
  "enabled": true,
  "publicClient": false,
  "secret": "${SECRET}",
  "standardFlowEnabled": false,
  "implicitFlowEnabled": false,
  "directAccessGrantsEnabled": false,
  "serviceAccountsEnabled": true,
  "protocolMappers": [
    {
      "name": "glassreef-web-audience",
      "protocol": "openid-connect",
      "protocolMapper": "oidc-audience-mapper",
      "consentRequired": false,
      "config": {"included.client.audience": "glassreef-web", "id.token.claim": "false", "access.token.claim": "true"}
    },
    {
      "name": "actor-type-agent",
      "protocol": "openid-connect",
      "protocolMapper": "oidc-hardcoded-claim-mapper",
      "consentRequired": false,
      "config": {"claim.name": "actor_type", "claim.value": "agent", "jsonType.label": "String", "access.token.claim": "true", "id.token.claim": "true", "userinfo.token.claim": "true"}
    },
    {
      "name": "agent-profile-slug",
      "protocol": "openid-connect",
      "protocolMapper": "oidc-hardcoded-claim-mapper",
      "consentRequired": false,
      "config": {"claim.name": "agent_profile", "claim.value": "${PROF}", "jsonType.label": "String", "access.token.claim": "true", "id.token.claim": "true", "userinfo.token.claim": "true"}
    },
    {
      "name": "tenant-id-default",
      "protocol": "openid-connect",
      "protocolMapper": "oidc-hardcoded-claim-mapper",
      "consentRequired": false,
      "config": {"claim.name": "tenant_id", "claim.value": "${TENANT_ID}", "jsonType.label": "String", "access.token.claim": "true", "id.token.claim": "true", "userinfo.token.claim": "true"}
    }
  ],
  "defaultClientScopes": ["roles", "basic"]
}
JSON
  else
    echo "Rotating secret on existing Keycloak client ${CID}..."
    kcadm update "clients/${EXISTING_ID}" -r "${KC_REALM}" -s "secret=${SECRET}" >/dev/null
  fi

  # Assign `agent` realm role to the client's service account user
  kcadm add-roles -r "${KC_REALM}" --uusername "service-account-${CID}" --rolename agent >/dev/null 2>&1 || true

  if [[ "${FIRST}" -eq 0 ]]; then SECRETS_JSON+=","; fi
  SECRETS_JSON+="\"${PROF}\":\"${SECRET}\""
  FIRST=0
done
SECRETS_JSON+="}"

# Persist into .env (without printing secrets)
touch "${ENV_FILE}"
grep -v '^GLASSREEF_AGENT_CLIENT_SECRETS_JSON=' "${ENV_FILE}" > "${ENV_FILE}.tmp" || true
mv "${ENV_FILE}.tmp" "${ENV_FILE}"
printf "\nGLASSREEF_AGENT_CLIENT_SECRETS_JSON='%s'\n" "${SECRETS_JSON}" >> "${ENV_FILE}"
chmod 600 "${ENV_FILE}"

echo "Restarting Reef control-plane with per-agent Keycloak identities..."
cd "${SCRIPT_DIR}"
docker compose -p glassreef --profile commons --profile matrix up -d control-plane
echo "Done! All 3 agent Keycloak service accounts are active (agent-chief-of-staff, agent-research, agent-architect)."
