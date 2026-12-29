#!/usr/bin/env bash
# Deploy the MCP server with OAuth sign-in to Google Cloud Run, for use as a
# custom connector in Claude (web, desktop and mobile). Safe to run again to
# update: the signing secret is created once and kept.
#
# Run it from the repository root, e.g. in https://shell.cloud.google.com:
#
#   bash deploy/cloudrun.sh PROJECT_ID [USERNAME]
#
# USERNAME, if given, is the only clubmanager365 account allowed to sign in.
# Optional environment: REGION (europe-west2), SERVICE (cm365-mcp),
# TIMEZONE (Europe/London; decides what "today" and "tomorrow" mean).
set -euo pipefail

PROJECT="${1:?Usage: bash deploy/cloudrun.sh PROJECT_ID [USERNAME]}"
ALLOWED_USER="${2:-}"
REGION="${REGION:-europe-west2}"
SERVICE="${SERVICE:-cm365-mcp}"
TIMEZONE="${TIMEZONE:-Europe/London}"
SECRET="${SERVICE}-oauth-secret"

echo "== Enabling the Google Cloud services this needs"
gcloud services enable --project "$PROJECT" \
  run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com secretmanager.googleapis.com

NUMBER="$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')"
RUNTIME="serviceAccount:${NUMBER}-compute@developer.gserviceaccount.com"
URL="https://${SERVICE}-${NUMBER}.${REGION}.run.app"

if ! gcloud secrets describe "$SECRET" --project "$PROJECT" >/dev/null 2>&1; then
  echo "== Creating the signing secret"
  openssl rand -hex 32 | tr -d '\n' |
    gcloud secrets create "$SECRET" --project "$PROJECT" --data-file=-
fi

echo "== Letting the service build and read its secret"
gcloud secrets add-iam-policy-binding "$SECRET" --project "$PROJECT" \
  --member "$RUNTIME" --role roles/secretmanager.secretAccessor >/dev/null
gcloud projects add-iam-policy-binding "$PROJECT" --condition=None \
  --member "$RUNTIME" --role roles/run.builder >/dev/null

echo "== Building and deploying (a few minutes the first time)"
# '^|^' makes '|' the separator, so values may contain commas.
gcloud run deploy "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --source . --allow-unauthenticated --max-instances 2 --quiet \
  --set-secrets "CM365_OAUTH_SECRET=${SECRET}:latest" \
  --set-env-vars "^|^CM365_PUBLIC_URL=${URL}|TZ=${TIMEZONE}|CM365_OAUTH_ALLOWED_USERS=${ALLOWED_USER}"

echo
echo "Done. Add this as a custom connector in Claude:"
echo "  ${URL}/mcp"
