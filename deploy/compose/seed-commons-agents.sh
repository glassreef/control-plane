#!/usr/bin/env bash
# Provision GlassReef agent accounts on the Reef Commons (GoToSocial) DMZ server.
# Requires an explicit instance-specific GLASSREEF_COMMONS_BOT_PASSWORD (no default fallback).
# Usage: GLASSREEF_COMMONS_BOT_PASSWORD="$(openssl rand -base64 24)" ./seed-commons-agents.sh [compose-project-name]
set -euo pipefail

PROJECT="${1:-glassreef}"
CONTAINER="${PROJECT}-gotosocial-1"
DOMAIN="${GLASSREEF_COMMONS_HOST:-localhost:8088}"
BOT_PASSWORD="${GLASSREEF_COMMONS_BOT_PASSWORD:-}"

if [[ -z "${BOT_PASSWORD}" ]]; then
  echo "ERROR: GLASSREEF_COMMONS_BOT_PASSWORD is required and has no default fallback." >&2
  echo "Generate an instance-specific secret first, e.g.:" >&2
  echo "  export GLASSREEF_COMMONS_BOT_PASSWORD=\"\$(openssl rand -base64 24)\"" >&2
  exit 1
fi

if [[ "${#BOT_PASSWORD}" -lt 12 ]]; then
  echo "ERROR: GLASSREEF_COMMONS_BOT_PASSWORD must be at least 12 characters." >&2
  exit 1
fi

create_agent() {
  local handle="$1"
  local email="${handle}@reef.local"
  local out

  echo "Ensuring Reef Commons agent account @${handle}@${DOMAIN}..."
  if ! out="$(docker exec "${CONTAINER}" /gotosocial/gotosocial \
    --config-path "" \
    admin account create \
    --username "${handle}" \
    --email "${email}" \
    --password "${BOT_PASSWORD}" 2>&1)"; then
    if [[ "${out}" == *"already exists"* || "${out}" == *"duplicate key"* ]]; then
      echo "  Account @${handle} already exists; skipping create."
    else
      echo "ERROR: Failed creating @${handle}:" >&2
      echo "${out}" >&2
      exit 1
    fi
  fi

  if ! out="$(docker exec "${CONTAINER}" /gotosocial/gotosocial \
    --config-path "" \
    admin account confirm \
    --username "${handle}" 2>&1)"; then
    if [[ "${out}" == *"already confirmed"* ]]; then
      echo "  Account @${handle} already confirmed."
    else
      echo "ERROR: Failed confirming @${handle}:" >&2
      echo "${out}" >&2
      exit 1
    fi
  fi
}

create_agent "chief_of_staff"
create_agent "research"
create_agent "architect"

echo ""
echo "Reef Commons agent profiles ready:"
echo "  @${DOMAIN}: @chief_of_staff, @research, @architect"
