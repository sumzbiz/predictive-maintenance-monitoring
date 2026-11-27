#!/bin/bash
# =============================================================================
# Start / update the PMIMS monitoring stack (run as root by SSM, from scripts/deploy.sh).
#   usage: monitoring-up.sh <ecr-registry> <image-tag> <target-ips,comma,separated> <bundle-dir> <dry-run>
# Secrets never travel in the command: they are read here from SSM Parameter Store
# (SecureString) and written only into root-owned files of this release.
# =============================================================================
set -euo pipefail
REGISTRY="$1"
TAG="$2"
TARGET_IPS="$3"
BUNDLE="$4"
DRY_RUN="${5:-true}"
REGION="$(cat /opt/pmims/region)"
cd "$BUNDLE"

param() { # SecureString from SSM Parameter Store (empty if missing)
  aws ssm get-parameter --region "$REGION" --name "$1" --with-decryption \
    --query Parameter.Value --output text 2>/dev/null || true
}

# Alertmanager config: same renderer as locally; the Slack URL comes from SSM.
SLACK_WEBHOOK_URL="$(param /pmims/slack_webhook_url)" \
  python3 scripts/render_alertmanager.py --env-file /nonexistent \
  --out monitoring/alertmanager/generated

LOADGEN_TARGETS="$(echo "$TARGET_IPS" | tr ',' '\n' | sed 's#.*#http://&:8000#' | paste -sd, -)"
umask 077
cat > .env <<EOF
ECR_REGISTRY=$REGISTRY
IMAGE_TAG=$TAG
AWS_REGION=$REGION
DRY_RUN=$DRY_RUN
LOADGEN_TARGETS=$LOADGEN_TARGETS
GRAFANA_ADMIN_USER=admin
GRAFANA_ADMIN_PASSWORD=$(param /pmims/grafana_admin_password)
EOF
umask 022
# data/ (labels, datasets, reports) and models/ (optional manual fallback for the ml-service,
# normally MLflow) must survive deploys: every release links to the same persistent folders,
# otherwise the weekly retrain would find an empty data/ after each CD deploy.
for d in data models; do
  mkdir -p "/opt/pmims/$d"
  if [ -d "$d" ] && [ ! -L "$d" ]; then # a real folder from an older release layout: keep it
    cp -an "$d/." "/opt/pmims/$d/" && mv "$d" "$d.pre-persistent-$(date +%s)"
  fi
  ln -sfn "/opt/pmims/$d" "$d"
done
if [ -d /opt/pmims/current/data ] && [ ! -L /opt/pmims/current/data ]; then
  cp -an /opt/pmims/current/data/. /opt/pmims/data/ # migrate the previous release's data once
fi
# train.py runs in the ml-service image as uid 10001 and writes reports + model files here.
mkdir -p /opt/pmims/data/eval /opt/pmims/data/models
chown -R 10001:10001 /opt/pmims/data/eval /opt/pmims/data/models

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
docker compose --env-file .env pull --quiet
docker compose --env-file .env up -d --remove-orphans
ln -sfn "$BUNDLE" /opt/pmims/current
docker compose --env-file .env ps --format '{{.Name}} {{.Status}}'
