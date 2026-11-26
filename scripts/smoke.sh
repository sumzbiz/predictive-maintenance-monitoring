#!/usr/bin/env bash
# =============================================================================
# PMIMS smoke test on AWS (`make smoke`): runs the same health check as `make local-status`
# (scripts/check_targets.py) ON the monitoring server through SSM - Prometheus targets UP,
# every pmims:* series present per host, Grafana + data sources + dashboards OK.
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")/.."
export AWS_REGION="${AWS_REGION:-ap-south-1}"
# Laptop: the pmims CLI profile. GitHub Actions: OIDC credentials from the environment.
if [ -z "${GITHUB_ACTIONS:-}" ]; then export AWS_PROFILE="${AWS_PROFILE:-pmims}"; fi
MONITORING_ID="$(terraform -chdir=infra/envs/dev output -raw monitoring_instance_id)"
RETRY="${CHECK_RETRY:-300}"

cid="$(aws ssm send-command --document-name AWS-RunShellScript --instance-ids "$MONITORING_ID" \
  --comment "pmims smoke test" \
  --parameters "$(python3 -c 'import json,sys; print(json.dumps({"commands": [sys.argv[1]], "executionTimeout": ["900"]}))' \
  "cd /opt/pmims/current && python3 scripts/check_targets.py --prometheus http://localhost:9090 --grafana http://localhost:3000 --env-file .env --retry $RETRY")" \
  --query Command.CommandId --output text)"
for _ in $(seq 1 $(((RETRY + 120) / 5))); do
  sleep 5
  status="$(aws ssm get-command-invocation --command-id "$cid" --instance-id "$MONITORING_ID" \
    --query Status --output text 2>/dev/null || echo Pending)"
  case "$status" in Success | Failed | Cancelled | TimedOut) break ;; esac
done
aws ssm get-command-invocation --command-id "$cid" --instance-id "$MONITORING_ID" \
  --query StandardOutputContent --output text | sed 's/\x1b\[[0-9;]*m//g'
[ "$status" = "Success" ]
