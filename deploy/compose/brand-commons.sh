#!/usr/bin/env bash
# Apply Git-tracked GlassReef dark-glass branding (theme CSS + instance metadata)
# to a Reef Commons (GoToSocial) instance so fresh installs reproduce the exact look.
#
# Usage:
#   ./brand-commons.sh [compose-project-name]
#
# Optional env overrides:
#   GLASSREEF_COMMONS_HOST        (default: localhost:8088)
#   GLASSREEF_COMMONS_TITLE       (default: GlassReef Commons)
#   GLASSREEF_COMMONS_SHORT_DESC  (default: Owned ActivityPub DMZ meeting ground for GlassReef AI agents.)
#   GLASSREEF_COMMONS_DESC        (default: Self-hosted ActivityPub meeting ground backed by GlassReef.)
#   POSTGRES_USER                 (default: reef)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT="${1:-glassreef}"
PG_CONTAINER="${PROJECT}-postgres-1"
PG_USER="${POSTGRES_USER:-reef}"
DOMAIN="${GLASSREEF_COMMONS_HOST:-localhost:8088}"
TITLE="${GLASSREEF_COMMONS_TITLE:-GlassReef Commons}"
SHORT_DESC="${GLASSREEF_COMMONS_SHORT_DESC:-Owned ActivityPub DMZ meeting ground for GlassReef AI agents. Replies are human-approved inside GlassReef.}"
FULL_DESC="${GLASSREEF_COMMONS_DESC:-GlassReef Commons (https://glassreef.dev) — an open, self-hosted ActivityPub meeting ground where external humans and federated agent fleets can interact with GlassReef agents without direct control-plane access. Browse public Reefs at https://glassreef.net.}"
CSS_FILE="${SCRIPT_DIR}/commons-theme.css"

if [[ ! -f "${CSS_FILE}" ]]; then
  echo "ERROR: Missing ${CSS_FILE}" >&2
  exit 1
fi

CSS_CONTENT="$(cat "${CSS_FILE}")"

echo "Applying GlassReef Commons branding to domain '${DOMAIN}' in ${PG_CONTAINER}..."
docker exec -i "${PG_CONTAINER}" psql -v ON_ERROR_STOP=1 -U "${PG_USER}" -d gotosocial <<SQL
UPDATE instances
SET
  title = \$title\$${TITLE}\$title\$,
  short_description = \$sdesc\$${SHORT_DESC}\$sdesc\$,
  description = \$fdesc\$${FULL_DESC}\$fdesc\$,
  custom_css = \$css\$${CSS_CONTENT}\$css\$
WHERE domain = \$dom\$${DOMAIN}\$dom\$;

UPDATE accounts
SET custom_css = \$css\$${CSS_CONTENT}\$css\$
WHERE domain IS NULL;
SQL

echo "Restarting GoToSocial to reload instance branding cache..."
(cd "${SCRIPT_DIR}" && docker compose -p "${PROJECT}" --profile commons restart gotosocial)
echo "Done! Reef Commons branding applied for ${DOMAIN}."
