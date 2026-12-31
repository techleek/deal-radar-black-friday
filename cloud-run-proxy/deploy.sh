#!/usr/bin/env bash
# Zero-arg Cloud Shell deploy script for deal-radar-proxy on Cloud Run.
# Replaces cloudflare-worker/ + GITHUB_PAT by calling conductor-gh-broker's
# /v1/actions/dispatch endpoint with a GCP IAM identity token.
set -euo pipefail

PROJECT="${GCP_PROJECT:-gen-lang-client-0753495309}"
REGION="${GCP_REGION:-us-west1}"
SERVICE_NAME="${PROXY_SERVICE_NAME:-deal-radar-proxy}"
SA_NAME="${PROXY_SA_NAME:-deal-radar-proxy-sa}"
BROKER_URL="${BROKER_URL:-https://conductor-gh-broker-pylvmp4w7a-uw.a.run.app}"
GITHUB_REPO="${GITHUB_REPO:-techleek/deal-radar-black-friday}"
GITHUB_WORKFLOW="${GITHUB_WORKFLOW:-deploy-pages.yml}"
GITHUB_BRANCH="${GITHUB_BRANCH:-main}"
CONDUCTOR_DIR="${CONDUCTOR_DIR:-$HOME/conductor}"
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --service) SERVICE_NAME="$2"; shift 2 ;;
    --broker-url) BROKER_URL="$2"; shift 2 ;;
    --repo) GITHUB_REPO="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      echo "Usage: bash cloud-run-proxy/deploy.sh [--project ID] [--region REG] [--broker-url URL] [--dry-run]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SA_EMAIL="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
DISPATCH_SPEC="deal-radar:${SA_EMAIL}:${GITHUB_REPO}:${GITHUB_WORKFLOW}:${GITHUB_BRANCH}"

run_cmd() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

echo "==> Ensuring service account ${SA_EMAIL}"
if [[ "$DRY_RUN" -eq 1 ]] || ! gcloud iam service-accounts describe "$SA_EMAIL" \
  --project="$PROJECT" --quiet >/dev/null 2>&1; then
  run_cmd gcloud iam service-accounts create "$SA_NAME" \
    --project="$PROJECT" \
    --display-name="Deal Radar Cloud Run Proxy" \
    --quiet
  if [[ "$DRY_RUN" -eq 0 ]]; then
    sleep 5
  fi
fi

echo "==> Deploying ${SERVICE_NAME} to Cloud Run (${REGION})"
run_cmd env CLOUDSDK_CORE_INTERACTIVE_UX_STYLE=OFF gcloud run deploy "$SERVICE_NAME" \
  --project="$PROJECT" \
  --region="$REGION" \
  --source="$SCRIPT_DIR" \
  --service-account="$SA_EMAIL" \
  --allow-unauthenticated \
  --min-instances=0 \
  --max-instances=2 \
  --cpu=1 \
  --memory=256Mi \
  --set-env-vars="^|^BROKER_URL=${BROKER_URL}|GITHUB_REPO=${GITHUB_REPO}|GITHUB_WORKFLOW=${GITHUB_WORKFLOW}|GITHUB_BRANCH=${GITHUB_BRANCH}" \
  --quiet

if [[ -x "${CONDUCTOR_DIR}/deploy/rollout-broker-iam.sh" ]]; then
  echo "==> Registering ${SA_EMAIL} as actions_dispatch caller on conductor-gh-broker"
  rollout_args=(bash "${CONDUCTOR_DIR}/deploy/rollout-broker-iam.sh" --project "$PROJECT" --region "$REGION" --dispatch-caller "$DISPATCH_SPEC")
  [[ "$DRY_RUN" -eq 1 ]] && rollout_args+=(--dry-run)
  "${rollout_args[@]}"
else
  echo "NOTE: ${CONDUCTOR_DIR}/deploy/rollout-broker-iam.sh not found; register caller manually with:"
  echo "  bash ~/conductor/deploy/rollout-broker-iam.sh --dispatch-caller '${DISPATCH_SPEC}'"
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
  PROXY_URL="$(gcloud run services describe "$SERVICE_NAME" --project="$PROJECT" --region="$REGION" --format='value(status.url)' --quiet)"
  echo ""
  echo "Done! deal-radar-proxy is live at: ${PROXY_URL}"
  if command -v gh >/dev/null 2>&1; then
    echo "==> Updating PUBLIC_WORKER_URL on ${GITHUB_REPO}"
    gh variable set PUBLIC_WORKER_URL -R "$GITHUB_REPO" --body "$PROXY_URL"
  else
    echo "Set repository variable PUBLIC_WORKER_URL=${PROXY_URL} on ${GITHUB_REPO}."
  fi
fi
