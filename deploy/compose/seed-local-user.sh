#!/usr/bin/env bash
# Seed a local development user in the Docker Compose Keycloak (`reef` realm).
# Usage: ./seed-local-user.sh [username] [password] [tenant_id]
set -euo pipefail

KC_URL="${KC_URL:-http://localhost:8081}"
KC_ADMIN_USER="${KC_BOOTSTRAP_ADMIN_USERNAME:-admin}"
KC_ADMIN_PASS="${KC_BOOTSTRAP_ADMIN_PASSWORD:-reef-local-admin}"
DEV_USER="${1:-dev}"
DEV_PASS="${2:-reef-local-dev}"
TENANT_ID="${3:-reef-default}"
DEV_EMAIL="${DEV_USER}@reef.local"

ADMIN_TOK=$(curl -fsS -X POST "${KC_URL}/realms/master/protocol/openid-connect/token" \
  -d "client_id=admin-cli" \
  -d "username=${KC_ADMIN_USER}" \
  -d "password=${KC_ADMIN_PASS}" \
  -d "grant_type=password" | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

# Create user if missing
EXISTING=$(curl -fsS -H "Authorization: Bearer ${ADMIN_TOK}" \
  "${KC_URL}/admin/realms/glassreef/users?username=${DEV_USER}&exact=true")

USER_ID=$(printf '%s' "$EXISTING" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d[0]['id'] if d else '')")

if [ -z "$USER_ID" ]; then
  curl -fsS -X POST "${KC_URL}/admin/realms/glassreef/users" \
    -H "Authorization: Bearer ${ADMIN_TOK}" \
    -H "Content-Type: application/json" \
    -d "{
      \"username\": \"${DEV_USER}\",
      \"email\": \"${DEV_EMAIL}\",
      \"firstName\": \"Local\",
      \"lastName\": \"Operator\",
      \"enabled\": true,
      \"emailVerified\": true,
      \"attributes\": {\"tenant_id\": [\"${TENANT_ID}\"]},
      \"credentials\": [{\"type\": \"password\", \"value\": \"${DEV_PASS}\", \"temporary\": false}]
    }"
  echo "Created local Keycloak user '${DEV_USER}' (tenant_id=${TENANT_ID})."
  USER_ID=$(curl -fsS -H "Authorization: Bearer ${ADMIN_TOK}" \
    "${KC_URL}/admin/realms/glassreef/users?username=${DEV_USER}&exact=true" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d[0]['id'] if d else '')")
else
  echo "Local Keycloak user '${DEV_USER}' already exists (id=${USER_ID})."
fi

# Ensure owner realm role exists and is assigned to the dev user (H4 RBAC)
curl -fsS -X POST "${KC_URL}/admin/realms/glassreef/roles" \
  -H "Authorization: Bearer ${ADMIN_TOK}" \
  -H "Content-Type: application/json" \
  -d '{"name":"owner","description":"Tenant owner"}' >/dev/null 2>&1 || true
OWNER_ROLE=$(curl -fsS -H "Authorization: Bearer ${ADMIN_TOK}" "${KC_URL}/admin/realms/glassreef/roles/owner" 2>/dev/null || true)
if [ -n "$USER_ID" ] && [ -n "$OWNER_ROLE" ]; then
  curl -fsS -X POST "${KC_URL}/admin/realms/glassreef/users/${USER_ID}/role-mappings/realm" \
    -H "Authorization: Bearer ${ADMIN_TOK}" \
    -H "Content-Type: application/json" \
    -d "[${OWNER_ROLE}]" >/dev/null 2>&1 || true
  echo "Ensured 'owner' role on '${DEV_USER}'."
fi
