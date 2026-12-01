#!/bin/sh
# Keep an SSM port-forwarding session to the CLIENS metrics gateway open.
#
#   Prometheus --> this container :9180 (socat) --> 127.0.0.1:19180 (SSM plugin)
#              --> SSM --> 127.0.0.1:9180 on the CLIENS instance (metrics gateway)
#
# The instance is found by its tags on every (re)connect, so a redeployed instance with a
# new ID is picked up automatically. Credentials are short-lived STS session credentials in
# the environment (written by scripts/cliens_credentials.sh, outside the repo); never printed.
set -u

: "${AWS_REGION:=ap-south-1}"
: "${CLIENS_PROJECT_TAG:=building-quality-score}"
: "${REMOTE_PORT:=9180}"   # the gateway on the instance (bound to 127.0.0.1 there)
: "${PLUGIN_PORT:=19180}"  # where the SSM plugin listens inside this container
: "${LISTEN_PORT:=9180}"   # what Prometheus scrapes on the compose network
: "${RETRY_SECONDS:=10}"
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) cliens-tunnel: $*"; }

# The SSM plugin only listens on localhost; socat makes it reachable from Prometheus.
socat "TCP-LISTEN:${LISTEN_PORT},fork,reuseaddr" "TCP:127.0.0.1:${PLUGIN_PORT}" &

while true; do
  instance=$(aws ec2 describe-instances \
    --filters "Name=tag:Project,Values=${CLIENS_PROJECT_TAG}" "Name=instance-state-name,Values=running" \
    --query 'Reservations[].Instances[].InstanceId' --output text 2>/dev/null)
  count=$(echo "$instance" | wc -w)
  if [ "$count" -eq 1 ]; then
    log "opening SSM port forwarding to $instance:${REMOTE_PORT}"
    aws ssm start-session --target "$instance" \
      --document-name AWS-StartPortForwardingSession \
      --parameters "{\"portNumber\":[\"${REMOTE_PORT}\"],\"localPortNumber\":[\"${PLUGIN_PORT}\"]}" \
      >/dev/null 2>&1
    log "session ended; reconnecting in ${RETRY_SECONDS} s"
  elif [ "$count" -gt 1 ]; then
    log "$count running CLIENS instances found; refusing to guess which one to watch"
  else
    log "no running CLIENS instance found (or the credentials expired: run make cliens-up)"
  fi
  sleep "$RETRY_SECONDS"
done
