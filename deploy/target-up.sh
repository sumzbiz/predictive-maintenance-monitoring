#!/bin/bash
# =============================================================================
# Start the PMIMS containers on a TARGET host (run as root by SSM, from scripts/deploy.sh).
#   usage: target-up.sh <ecr-registry> <image-tag> <monitoring-private-ip> <bundle-dir>
# Idempotent: every container is replaced, so re-running deploys a new version.
# =============================================================================
set -euo pipefail
REGISTRY="$1"
TAG="$2"
MONITORING_IP="$3"
BUNDLE="$4"
HOST="$(cat /opt/pmims/host)"
REGION="$(cat /opt/pmims/region)"

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$REGISTRY" >/dev/null

run() { # run <name> <docker run args...>: replace the container with a fresh one
  local name="$1"
  shift
  docker rm -f "$name" >/dev/null 2>&1 || true
  docker run -d --name "$name" --restart unless-stopped \
    --log-opt max-size=10m --log-opt max-file=3 "$@" >/dev/null
  echo "started $name"
}

# The application. /data is the host's 1 GB data filesystem (logs; disk-fill experiment).
run pmims-app -p 8000:8000 -v /data:/data -e PMIMS_HOST="$HOST" \
  --label pmims.project=pmims --label pmims.host="$HOST" --label pmims.role=app \
  "$REGISTRY/pmims/sample-app:$TAG"

# Host metrics (CPU, memory, /data, OOM kills) - sees the host through /host.
run pmims-node-exporter --net host --pid host -v /:/host:ro,rslave \
  prom/node-exporter:v1.9.1 --path.rootfs=/host \
  "--collector.filesystem.mount-points-exclude=^/(dev|proc|sys|run|var/lib/docker/.+)($|/)"

# Per-container metrics.
run pmims-cadvisor --privileged --pid host --device /dev/kmsg -p 8080:8080 \
  -v /:/rootfs:ro -v /var/run:/var/run:ro -v /sys:/sys:ro \
  -v /var/lib/docker/:/var/lib/docker:ro -v /dev/disk/:/dev/disk:ro \
  --label pmims.project=pmims --label pmims.role=cadvisor \
  ghcr.io/google/cadvisor:v0.60.6 --docker_only=true --housekeeping_interval=15s \
  --store_container_labels=false \
  --disable_metrics=percpu,sched,tcp,udp,disk,diskIO,hugetlb,referenced_memory,cpu_topology,resctrl,advtcp,process,perf_event,memory_numa

# Logs -> Loki on the monitoring server (port 3100 is open to the targets' security group).
run pmims-promtail -v "$BUNDLE/monitoring/promtail/promtail.aws.yml:/etc/promtail/promtail.yml:ro" \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  -e LOKI_URL="http://$MONITORING_IP:3100/loki/api/v1/push" -e PMIMS_HOST="$HOST" \
  grafana/promtail:3.5.3 -config.file=/etc/promtail/promtail.yml -config.expand-env=true

docker ps --format '{{.Names}} {{.Status}}'
