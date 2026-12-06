#!/bin/bash
# Slow database: a rising number of CPU-heavy queries inside the CLIENS copy's PostgreSQL.
#
# Copied into the copy's db container and started there by chaos/run.py (scenario slow_database).
# While it runs, the container is capped at half a CPU (run.py), so the API's own queries (the
# readiness check runs three) have to share that CPU with the burners and get slower and
# slower, like a database overloaded by a heavy report or a missing index.
#
#   slow_db.sh start RAMP_SECONDS MAX_WORKERS DEADLINE_SECONDS
#   slow_db.sh stop
#
# Safe by construction:
#   * each burner is a PL/pgSQL counting loop: CPU only, no memory, no disk, no table touched
#   * every query has a 60 s statement timeout, and all of them carry the application name
#     pmims-chaos-slow-db, so `stop` cancels exactly these and nothing else
#   * the whole fault ends by itself at DEADLINE_SECONDS even if `stop` never comes
# The database user and name come from the container's own environment (never printed).
set -u
APP=pmims-chaos-slow-db
FLAG=/tmp/pmims_slow_db.running
export PGAPPNAME=$APP
export PGOPTIONS="-c statement_timeout=60000"
SQL='DO $$DECLARE x bigint := 0; BEGIN FOR i IN 1..2000000000 LOOP x := x + 1; END LOOP; END$$;'

sql() { psql -X -q -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1" >/dev/null 2>&1; }

burner() {
  while [ -f "$FLAG" ]; do sql "$SQL"; done
}

cancel_all() {
  PGAPPNAME=pmims-chaos-stop sql \
    "SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE application_name = '$APP'"
}

case "${1:-}" in
  start)
    ramp=${2:-900}; max=${3:-8}; deadline=${4:-3600}
    touch "$FLAG"
    started=$(date +%s); workers=0
    while [ -f "$FLAG" ]; do
      elapsed=$(( $(date +%s) - started ))
      [ "$elapsed" -ge "$deadline" ] && break
      # linear ramp: 1 burner at the start, MAX at the end of the ramp
      want=$(( 1 + (max - 1) * elapsed / (ramp > 0 ? ramp : 1) ))
      [ "$want" -gt "$max" ] && want=$max
      while [ "$workers" -lt "$want" ]; do burner & workers=$((workers + 1)); done
      sleep 5
    done
    rm -f "$FLAG"; cancel_all; sleep 2; cancel_all
    ;;
  stop)
    rm -f "$FLAG"; cancel_all; sleep 2; cancel_all
    ;;
  *)
    echo "usage: slow_db.sh start RAMP MAX DEADLINE | stop" >&2; exit 2
    ;;
esac
