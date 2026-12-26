#!/usr/bin/env bash
# Provisions GCP Cloud Scheduler jobs for GlassReef autonomous self-learning & Daily Retro.
set -euo pipefail

PROJECT="${GCP_PROJECT:?Set GCP_PROJECT to your GCP project ID}"
REGION="${GCP_REGION:-us-central1}"
CP_URL="${GLASSREEF_CP_URL:?Set GLASSREEF_CP_URL to your deployed control-plane base URL}"

TOKEN="$(gcloud secrets versions access latest --secret=reef-scheduler-token --project="${PROJECT}")"

upsert_job() {
  local NAME="$1"
  local SCHEDULE="$2"
  local URI="$3"
  local BODY="$4"

  if gcloud scheduler jobs describe "${NAME}" --location="${REGION}" --project="${PROJECT}" >/dev/null 2>&1; then
    gcloud scheduler jobs update http "${NAME}" \
      --location="${REGION}" \
      --project="${PROJECT}" \
      --schedule="${SCHEDULE}" \
      --time-zone="UTC" \
      --uri="${URI}" \
      --http-method="POST" \
      --update-headers="Content-Type=application/json,X-GlassReef-Scheduler-Token=${TOKEN}" \
      --message-body="${BODY}" \
      --quiet
  else
    gcloud scheduler jobs create http "${NAME}" \
      --location="${REGION}" \
      --project="${PROJECT}" \
      --schedule="${SCHEDULE}" \
      --time-zone="UTC" \
      --uri="${URI}" \
      --http-method="POST" \
      --headers="Content-Type=application/json,X-GlassReef-Scheduler-Token=${TOKEN}" \
      --message-body="${BODY}" \
      --quiet
  fi
}

upsert_job "reef-self-review-curator" "0 */6 * * *" \
  "${CP_URL}/internal/cron/self-review-curator/run" \
  '{"tenant_id":"reef-default","force":false,"focus":"scheduled 6h self-review"}'

upsert_job "reef-daily-retro" "0 8 * * *" \
  "${CP_URL}/internal/cron/daily-retro/run" \
  '{"tenant_id":"reef-default"}'

upsert_job "reef-audit-gcs-flush" "0 * * * *" \
  "${CP_URL}/internal/cron/audit-gcs-flush/run" \
  '{"tenant_id":"reef-default"}'

echo "Cloud Scheduler jobs synced in ${PROJECT}/${REGION}."
