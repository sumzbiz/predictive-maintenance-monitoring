"""PMIMS remediation service - FastAPI application.

Alertmanager sends every alert here (webhook). For each alert the service:
  1. decides on an action with the fixed policy (remediation_service.policy): allowlist,
     failure-type mapping, known hosts, cooldown, rate limit;
  2. in DRY_RUN mode (the DEFAULT) only logs what it WOULD do - the exact operation;
     with DRY_RUN=false it executes the action through the executor (Docker locally,
     AWS SSM Run Command in the cloud);
  3. writes an audit record for every decision, including skips: JSON lines to stdout
     (-> Promtail -> Loki -> Grafana), to AUDIT_FILE, and to GET /actions.
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import logging
import os
import time
from pathlib import Path

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest
from pydantic import BaseModel, Field

from remediation_service.executors import make_routed_executor
from remediation_service.policy import ALLOWLIST, Guard, decide

# DRY_RUN is True unless explicitly set to "false": the safe default.
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() != "false"
# Per-host executors (CLIENS overlay: HOST_EXECUTORS=cliens=cliens-ssm); others use EXECUTOR.
EXECUTOR = make_routed_executor(os.getenv("EXECUTOR", "none"), os.getenv("HOST_EXECUTORS", ""))
KNOWN_HOSTS = {h.strip() for h in os.getenv("KNOWN_HOSTS", "target-1,target-2").split(",") if h}
# Hosts that stay in DRY_RUN whatever DRY_RUN says (the CLIENS overlay puts the real website
# here until its owner approves live actions), so a PMIMS demo with DRY_RUN=false can never
# switch on automatic changes to a production site by accident.
FORCE_DRY_RUN_HOSTS = {
    h.strip() for h in os.getenv("FORCE_DRY_RUN_HOSTS", "").split(",") if h.strip()
}
# Hosts their owner approved for live fixes, executed even while DRY_RUN is on for the rest
# (the CLIENS website, 2026-12-02). FORCE_DRY_RUN_HOSTS still wins over this list.
LIVE_HOSTS = {h.strip() for h in os.getenv("LIVE_HOSTS", "").split(",") if h.strip()}


def is_dry_run(host: str) -> bool:
    """Decide per host: forced dry-run > approved live host > the global DRY_RUN."""
    if host in FORCE_DRY_RUN_HOSTS:
        return True
    if host in LIVE_HOSTS:
        return False
    return DRY_RUN


GUARD = Guard(
    cooldown_s=float(os.getenv("COOLDOWN_SECONDS", "600")),
    max_per_hour=int(os.getenv("MAX_ACTIONS_PER_HOUR", "6")),
)
AUDIT_FILE = os.getenv("AUDIT_FILE", "")

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("remediation_service")

WEBHOOKS = Counter("pmims_remediation_webhooks_total", "Alertmanager webhooks received")
ALERTS = Counter("pmims_remediation_alerts_total", "Alerts received", ["alertname", "status"])
ACTIONS = Counter(
    "pmims_remediation_actions_total",
    "Remediation decisions by outcome (dry_run, success, failed, skipped)",
    ["action", "host", "outcome"],
)
DRY_RUN_GAUGE = Gauge("pmims_remediation_dry_run", "1 if the service runs in DRY_RUN mode")
DRY_RUN_GAUGE.set(1 if DRY_RUN else 0)

RECENT: collections.deque[dict] = collections.deque(maxlen=500)
GUARDED_OUTCOMES = {"success", "failed", "dry_run"}  # the decisions GUARD.record() counted


def load_audit(path: str, limit: int = 500) -> list[dict]:
    """The last `limit` decisions from the audit file (oldest first). Tolerant on purpose: a
    machine that lost power can leave NUL bytes or a half-written line at the end."""
    if not path or not Path(path).exists():
        return []
    raw = Path(path).read_bytes().replace(b"\x00", b"").decode("utf-8", errors="replace")
    records = []
    for line in raw.splitlines()[-limit:]:
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return [r for r in records if isinstance(r, dict) and "ts" in r]


def restore_from_audit(records: list[dict]) -> None:
    """After a restart: the /actions history and the cooldown / hourly limit continue."""
    for rec in records:
        RECENT.append(rec)
        if rec.get("outcome") in GUARDED_OUTCOMES and rec.get("host") and rec.get("action"):
            GUARD.restore(rec["host"], rec["action"], float(rec["ts"]))


restore_from_audit(load_audit(AUDIT_FILE))


# ---- Alertmanager webhook payload (only the fields we use) ----
class Alert(BaseModel):
    status: str
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None  # noqa: N815 - field name defined by Alertmanager
    fingerprint: str | None = None


class AlertmanagerWebhook(BaseModel):
    status: str
    alerts: list[Alert] = Field(default_factory=list)


app = FastAPI(title="PMIMS remediation service")


def audit(record: dict) -> dict:
    """One JSON line per decision: stdout (Loki), audit file, and the in-memory list."""
    now = time.time()
    entry = {
        "ts": round(now, 3),
        "time": dt.datetime.fromtimestamp(now, dt.UTC).isoformat(timespec="seconds"),
        "dry_run": is_dry_run(record.get("host", "")),
        "executor": EXECUTOR.name,
        **record,
    }
    line = json.dumps(entry)
    logger.info(line)
    RECENT.append(entry)
    if AUDIT_FILE:
        try:
            path = Path(AUDIT_FILE)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            logger.warning("audit file not writable: %s", exc)
    return entry


def handle(alert: Alert) -> dict:
    labels = alert.labels
    host = labels.get("host", "unknown")
    decision = decide(labels, alert.status, KNOWN_HOSTS, GUARD)
    record = {
        "event": "remediation",
        "alertname": labels.get("alertname", "unknown"),
        "kind": labels.get("kind", ""),
        "status": alert.status,
        "host": host,
        "failure_type": labels.get("failure_type", ""),
        "summary": alert.annotations.get("summary", ""),
        "confidence": alert.annotations.get("confidence", ""),
        "action": decision.action,
        "reason": decision.reason,
        "alert_started": alert.startsAt,
    }
    if decision.outcome == "skip":
        ACTIONS.labels(decision.action, host, "skipped").inc()
        return audit({**record, "outcome": "skipped"})

    GUARD.record(host, decision.action)  # cooldown applies in DRY_RUN too
    operation = EXECUTOR.describe(decision.action, host)
    if is_dry_run(host):
        ACTIONS.labels(decision.action, host, "dry_run").inc()
        return audit({**record, "outcome": "dry_run", "operation": operation})

    started = time.monotonic()
    result = EXECUTOR.run(decision.action, host)
    outcome = "success" if result.ok else "failed"
    ACTIONS.labels(decision.action, host, outcome).inc()
    return audit(
        {
            **record,
            "outcome": outcome,
            "operation": operation,
            "result": result.detail,
            "duration_s": round(time.monotonic() - started, 2),
        }
    )


@app.post("/webhook/alertmanager")
def alertmanager_webhook(payload: AlertmanagerWebhook) -> dict:
    WEBHOOKS.inc()
    outcomes = []
    for alert in payload.alerts:
        ALERTS.labels(alert.labels.get("alertname", "unknown"), alert.status).inc()
        outcomes.append(handle(alert)["outcome"])
    return {"received": len(payload.alerts), "dry_run": DRY_RUN, "outcomes": outcomes}


@app.get("/actions")
def actions(host: str | None = None, limit: int = 50) -> list[dict]:
    """Most recent decisions first (used by the end-to-end test and the demo)."""
    items = [r for r in reversed(RECENT) if host is None or r.get("host") == host]
    return items[: max(1, min(limit, 500))]


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "dry_run": DRY_RUN,
        "executor": EXECUTOR.name,
        "allowlist": sorted(ALLOWLIST),
        "known_hosts": sorted(KNOWN_HOSTS),
        "force_dry_run_hosts": sorted(FORCE_DRY_RUN_HOSTS),
        "live_hosts": sorted(LIVE_HOSTS),
    }


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
