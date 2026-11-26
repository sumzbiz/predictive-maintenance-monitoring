#!/bin/bash
# =============================================================================
# AWS dataset + training run, executed ON the monitoring server (started via SSM as a
# transient systemd unit, so it needs no laptop / SSH session):
#   1. silence notifications for the run (dozens of experiment alerts are not news)
#   2. labelled chaos episodes on the real EC2 targets (chaos/generate_dataset.py --env aws)
#   3. export the pmims:* series -> data/raw/metrics_aws_*.csv
#   4. train + evaluate in the ml-service container, log to THIS server's MLflow, promote if
#      it passes the gate; the running ml-service picks up the new production model itself
#   5. copy dataset, logs and evaluation reports to S3
#   usage: aws-datagen.sh <hours> [first-scenarios]      (env: PMIMS_BUCKET)
# =============================================================================
set -euo pipefail
HOURS="${1:-3.5}"
FIRST="${2:-}"
BUCKET="${PMIMS_BUCKET:?}"
cd /opt/pmims/current
mkdir -p data/logs data/labels data/raw
LOG=data/logs/aws-datagen.log

# 1. Alertmanager silence for the duration of the run (+30 min).
python3 - "$HOURS" <<'EOF' | curl -s -X POST -H 'Content-Type: application/json' -d @- \
  http://localhost:9093/api/v2/silences >> "$LOG"
import datetime as dt, json, sys
now = dt.datetime.now(dt.timezone.utc)
end = now + dt.timedelta(hours=float(sys.argv[1]) + 0.5)
print(json.dumps({
    "matchers": [{"name": "alertname", "value": ".+", "isRegex": True}],
    "startsAt": now.isoformat(), "endsAt": end.isoformat(),
    "createdBy": "pmims aws-datagen", "comment": "automated dataset run: experiment alerts",
}))
EOF
echo " <- silence created" >> "$LOG"

# 2 + 3. Episodes, then the export of every labelled episode.
python3 -u chaos/generate_dataset.py --env aws --hours "$HOURS" --first "$FIRST" \
  --labels data/labels/aws_events.jsonl --log-file "$LOG" \
  --prometheus http://localhost:9090 --grafana http://localhost:3000

# 4. Training on the AWS data only, inside the ml-service image (has all ML dependencies).
docker compose --env-file .env run --rm -v "$PWD/data:/data" ml-service \
  python train.py --raw-dir /data/raw --labels /data/labels/aws_events.jsonl \
  --exclude-labels /data/labels/e2e_events.jsonl --models-dir /data/models \
  > data/logs/aws-train.log 2>&1 || echo "training failed (see aws-train.log)" >> "$LOG"

# 5. Everything to S3.
aws s3 cp --quiet --recursive data "s3://$BUCKET/datasets/aws/" --exclude "models/*"
echo "$(date -Is) aws-datagen finished" >> "$LOG"
aws s3 cp --quiet "$LOG" "s3://$BUCKET/datasets/aws/logs/aws-datagen.log"
