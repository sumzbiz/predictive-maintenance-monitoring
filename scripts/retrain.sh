#!/usr/bin/env bash
# Weekly retraining (make retrain; the Windows task from `make retrain-task` runs it on Sundays).
#
#   1. export the last RETRAIN_DAYS days of the CLIENS hosts from Prometheus
#      (data/cliens/raw/metrics_cliens-week_<start>.csv): the live site's normal running and
#      the copy's running, including any labelled failure tests (data/labels/cliens_events.jsonl)
#   2. retrain on everything (the former lab's history data + all CLIENS data), evaluate it
#      with timeline cross-validation, log it to MLflow
#   3. promote it ONLY if it beats the production model (scripts/cliens_train.py --promote);
#      the ML service then loads the new version from MLflow within 5 minutes
#
# Every run appends to data/logs/retrain.log. Needs the stack running (make up).
set -euo pipefail
cd "$(dirname "$0")/.."

DAYS="${RETRAIN_DAYS:-7}"
MLFLOW="${MLFLOW_URI:-http://localhost:5000}"
PY=".venv/bin/python"
LOG="data/logs/retrain.log"
mkdir -p "$(dirname "$LOG")"

{
  echo "===== retrain $(date -u +%Y-%m-%dT%H:%M:%SZ) (last ${DAYS} days; ${RETRAIN_REASON:-by hand}) ====="
  if ! curl -fsS --max-time 5 -o /dev/null http://localhost:9090/-/ready; then
    echo "Prometheus is not running - nothing exported, no training. Start the system: make up"
    exit 1
  fi
  "$PY" chaos/export_dataset.py --since-days "$DAYS" --env cliens-week
  # Low CPU priority: training must not slow down the copy whose metrics the AI is watching.
  nice -n 10 "$PY" scripts/cliens_train.py --promote --mlflow-uri "$MLFLOW"
  # scripts/retrain_when_due.py counts the week (and the drift gap) from here
  date +%s > data/logs/last_retrain
  echo "===== done $(date -u +%Y-%m-%dT%H:%M:%SZ) ====="
} 2>&1 | tee -a "$LOG"
