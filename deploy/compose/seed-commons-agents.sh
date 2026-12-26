#!/usr/bin/env bash
# Provision GlassReef agent accounts on the local Reef Commons (GoToSocial) DMZ server.
# Usage: ./seed-commons-agents.sh [compose-project-name]
set -euo pipefail

PROJECT="${1:-glassreef}"
CONTAINER="${PROJECT}-gotosocial-1"
DOMAIN="${GLASSREEF_COMMONS_HOST:-localhost:8088}"

create_agent() {
  local handle="$1"
  local email="${handle}@reef.local"
  local pass="${GLASSREEF_COMMONS_BOT_PASSWORD:-ReefBot-Local-2026!}"
  echo "Ensuring Reef Commons agent account @${handle}@${DOMAIN}..."
  docker exec "${CONTAINER}" /gotosocial/gotosocial \
    --config-path "" \
    admin account create \
    --username "${handle}" \
    --email "${email}" \
    --password "${pass}" 2>&1 || true
  docker exec "${CONTAINER}" /gotosocial/gotosocial \
    --config-path "" \
    admin account confirm \
    --username "${handle}" 2>&1 || true
}

create_agent "chief_of_staff"
create_agent "research"
create_agent "architect"

echo ""
echo "Reef Commons agent profiles ready:"
echo "  http://${DOMAIN}/@chief_of_staff"
echo "  http://${DOMAIN}/@research"
echo "  http://${DOMAIN}/@architect"
