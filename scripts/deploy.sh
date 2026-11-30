#!/usr/bin/env bash
# =============================================================================
# PMIMS deploy to AWS (`make deploy`). Infrastructure must exist (`make plan` + `make apply`).
#   1. read the Terraform outputs (bucket, instance ids, private IPs)
#   2. build the 3 service images, tag them with the git SHA, push to ECR (immutable tags)
#   3. secrets -> SSM Parameter Store (SecureString): Slack webhook from .env, a generated
#      Grafana admin password (created once, never printed)
#   4. upload the release bundle (compose file, configs, chaos agent, model) to S3
#   5. SSM Run Command: start the monitoring stack, then the targets
# No SSH, no inbound ports: every step goes through AWS APIs.
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."
export AWS_REGION="${AWS_REGION:-ap-south-1}"
# Laptop: the pmims CLI profile. GitHub Actions: OIDC credentials from the environment.
if [ -z "${GITHUB_ACTIONS:-}" ]; then export AWS_PROFILE="${AWS_PROFILE:-pmims}"; fi
TF="terraform -chdir=infra/envs/dev"

tf_out() { $TF output -json | python3 -c "import json,sys; v=json.load(sys.stdin)['$1']['value']; print(','.join(v.values()) if isinstance(v, dict) else v)"; }
BUCKET="$(tf_out artifacts_bucket)"
MONITORING_ID="$(tf_out monitoring_instance_id)"
MONITORING_IP="$(tf_out monitoring_private_ip)"
TARGET_IDS="$(tf_out target_instance_ids)"
TARGET_IPS="$(tf_out target_private_ips)"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
REGISTRY="$ACCOUNT.dkr.ecr.$AWS_REGION.amazonaws.com"
TAG="$(git rev-parse --short=12 HEAD)"
if [ -n "$(git status --porcelain)" ]; then TAG="$TAG-dirty-$(date +%s)"; fi # immutable tags
DRY_RUN="$(grep -E '^DRY_RUN=' .env 2>/dev/null | cut -d= -f2 || true)"
DRY_RUN="${DRY_RUN:-true}"
echo "Deploying $TAG  (bucket $BUCKET, remediation DRY_RUN=$DRY_RUN)"

# ---- 2. images ---------------------------------------------------------------
aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null
for svc in sample-app ml-service remediation-service; do
  image="$REGISTRY/pmims/$svc:$TAG"
  if aws ecr describe-images --repository-name "pmims/$svc" --image-ids "imageTag=$TAG" >/dev/null 2>&1; then
    echo "image $svc:$TAG already in ECR"
    continue
  fi
  # SECURITY_REFRESH: rebuild the Debian security-upgrade layer at least once a day (Dockerfiles)
  docker build --quiet --build-arg "SECURITY_REFRESH=$(date -u +%F)" -t "$image" "services/$svc" >/dev/null
  docker push --quiet "$image" >/dev/null
  echo "pushed $svc:$TAG"
done

# ---- 3. secrets (values never echoed) --------------------------------------------
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
chmod 600 "$tmp"
grep -E '^SLACK_WEBHOOK_URL=' .env 2>/dev/null | cut -d= -f2- | tr -d '\n' > "$tmp" || true
if [ -s "$tmp" ]; then
  aws ssm put-parameter --name /pmims/slack_webhook_url --type SecureString \
    --value "file://$tmp" --overwrite >/dev/null
  echo "Slack webhook stored in SSM (/pmims/slack_webhook_url)"
fi
if ! aws ssm get-parameter --name /pmims/grafana_admin_password >/dev/null 2>&1; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(18), end="")' > "$tmp"
  aws ssm put-parameter --name /pmims/grafana_admin_password --type SecureString \
    --value "file://$tmp" --tags Key=Project,Value=pmims Key=Owner,Value=suman Key=Env,Value=dev >/dev/null
  echo "Generated a Grafana admin password (SSM /pmims/grafana_admin_password)"
fi

# ---- 4. release bundle -> S3 ----------------------------------------------------------
# No model in the bundle ON PURPOSE: a model trained on the local simulation does not transfer
# to EC2 hosts (different baselines). AWS models are trained on the server from AWS episodes
# (deploy/aws-datagen.sh) and loaded by the ml-service from the server's MLflow registry.
tar czf "$tmp" --exclude='monitoring/alertmanager/generated*' \
  docker-compose.yml monitoring deploy chaos services/loadgen/loadgen.py scripts/e2e.py \
  scripts/render_alertmanager.py scripts/check_targets.py
aws s3 cp --quiet "$tmp" "s3://$BUCKET/deploy/$TAG/bundle.tgz"
aws s3 cp --quiet chaos/agent.py "s3://$BUCKET/deploy/current/chaos/agent.py"
echo "bundle uploaded: s3://$BUCKET/deploy/$TAG/bundle.tgz"

# ---- 5. start everything via SSM -----------------------------------------------------
ssm_run() { # ssm_run <instance-ids,comma> <timeout-s> <shell command>: run, wait, print output
  local ids="$1" timeout="$2" command="$3" cid id status
  cid="$(aws ssm send-command --document-name AWS-RunShellScript \
    --instance-ids $(echo "$ids" | tr ',' ' ') --comment "pmims deploy $TAG" \
    --parameters "$(python3 -c 'import json,sys; print(json.dumps({"commands": [sys.argv[1]], "executionTimeout": [sys.argv[2]]}))' "$command" "$timeout")" \
    --query Command.CommandId --output text)"
  for id in $(echo "$ids" | tr ',' ' '); do
    for _ in $(seq 1 $((timeout / 5))); do
      sleep 5
      status="$(aws ssm get-command-invocation --command-id "$cid" --instance-id "$id" \
        --query Status --output text 2>/dev/null || echo Pending)"
      case "$status" in Success | Failed | Cancelled | TimedOut) break ;; esac
    done
    echo "---- $id: $status"
    aws ssm get-command-invocation --command-id "$cid" --instance-id "$id" \
      --query '[StandardOutputContent,StandardErrorContent]' --output text | tail -25
    [ "$status" = "Success" ] || return 1
  done
}

FETCH="set -e; D=/opt/pmims/releases/$TAG; mkdir -p \$D; aws s3 cp --quiet s3://$BUCKET/deploy/$TAG/bundle.tgz /tmp/pmims-bundle.tgz; tar xzf /tmp/pmims-bundle.tgz -C \$D"
echo "== monitoring server"
ssm_run "$MONITORING_ID" 1200 "$FETCH; bash \$D/deploy/monitoring-up.sh $REGISTRY $TAG $TARGET_IPS \$D $DRY_RUN"
echo "== targets"
ssm_run "$TARGET_IDS" 600 "$FETCH; bash \$D/deploy/target-up.sh $REGISTRY $TAG $MONITORING_IP \$D"

echo
echo "Deployed $TAG. Grafana: $($TF output -raw grafana_url)  (user admin; password:"
echo "  aws ssm get-parameter --name /pmims/grafana_admin_password --with-decryption --query Parameter.Value --output text)"
echo "Next: make smoke.   Remember: make destroy when you are done (billing runs while it is up)."
