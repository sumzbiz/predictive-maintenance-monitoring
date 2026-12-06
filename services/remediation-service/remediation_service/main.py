"""PMIMS remediation service - FastAPI application.

Alertmanager sends every alert here (webhook). For each alert the service:
  1. decides on an action with the fixed policy (remediation_service.policy): allowlist,
     failure-type mapping, known hosts, cooldown, rate limit;
  2. in DRY_RUN mode (the DEFAULT) only logs what it WOULD do - the exact operation;
     only hosts their owner approved (LIVE_HOSTS) get the action executed, through the
     host's executor (the live CLIENS site: AWS SSM Run Command; its copy on this PC: Docker);
  3. writes an audit record for every decision, including skips: JSON lines to stdout
     (-> Promtail -> Loki -> Grafana), to AUDIT_FILE, and to GET /actions.
  4. a REAL fix on a host in APPROVAL_HOSTS (default: the live site) is not run at once: it
     waits up to APPROVAL_TTL_SECONDS for a person to approve or reject it in Mission Control
     (GET /approvals, POST /approvals/{id}); Slack is told that an approval is waiting.
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
from fastapi import FastAPI, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest
from pydantic import BaseModel, Field

from remediation_service.executors import make_routed_executor
from remediation_service.policy import ALLOWLIST, Guard, Traffic, decide
from remediation_service.slack_approvals import SlackApprovals

# DRY_RUN is True unless explicitly set to "false": the safe default.
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() != "false"
# Each host has its own executor (the live site via SSM, the copy via Docker); a host
# without a route gets EXECUTOR (default none: nothing can be executed there).
EXECUTOR = make_routed_executor(
    os.getenv("EXECUTOR", "none"),
    os.getenv("HOST_EXECUTORS", "cliens=cliens-ssm,cliens-local=cliens-local-docker"),
)
KNOWN_HOSTS = {
    h.strip() for h in os.getenv("KNOWN_HOSTS", "cliens,cliens-local").split(",") if h.strip()
}
# Hosts that stay in DRY_RUN whatever else is set (docker-compose.yml puts the live site here
# unless .env says otherwise), so no setting can switch on automatic changes to the
# production site by accident.
FORCE_DRY_RUN_HOSTS = {
    h.strip() for h in os.getenv("FORCE_DRY_RUN_HOSTS", "").split(",") if h.strip()
}
# Hosts their owner approved for live fixes, executed even while DRY_RUN is on
# (the CLIENS website, 2026-12-02). FORCE_DRY_RUN_HOSTS still wins over this list.
LIVE_HOSTS = {h.strip() for h in os.getenv("LIVE_HOSTS", "").split(",") if h.strip()}
# Real fixes on these hosts wait for a person's approval (the live site by default; owner
# request 2026-12-06). Dry-run decisions need none: nothing happens anyway.
APPROVAL_HOSTS = {h.strip() for h in os.getenv("APPROVAL_HOSTS", "cliens").split(",") if h.strip()}
APPROVAL_TTL_S = float(os.getenv("APPROVAL_TTL_SECONDS", "900"))  # 15 min, then it expires
# Slack incoming webhook: tells people an approval is waiting (never logged or returned).
SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL", "")
CONTROL_ROOM_URL = os.getenv("CONTROL_ROOM_URL", "http://localhost:8090")
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")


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
PENDING_GAUGE = Gauge(
    "pmims_remediation_pending_approvals", "Fixes waiting for a person's approval"
)

RECENT: collections.deque[dict] = collections.deque(maxlen=500)
# the decisions GUARD.record() counted (a fix waiting for approval holds the cooldown too)
GUARDED_OUTCOMES = {"success", "failed", "dry_run", "awaiting_approval"}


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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Slack approval buttons (Socket Mode) when the tokens are set; otherwise nothing starts.
    SLACK.start(slack_decide)
    yield


app = FastAPI(title="PMIMS remediation service", lifespan=lifespan)


# ---- CPU overload: is the load coming from visitors? (policy.runaway_check) ----
def prometheus_value(expr: str) -> float | None:
    """The first value of an instant query, or None (no data, Prometheus unreachable)."""
    try:
        resp = httpx.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": expr}, timeout=5)
        resp.raise_for_status()
        result = resp.json()["data"]["result"]
        return float(result[0]["value"][1]) if result else None
    except (httpx.HTTPError, KeyError, IndexError, ValueError):
        return None


def traffic_for(host: str) -> Traffic:
    """Requests per second now, and the usual level: the median of the last 6 hours, ending
    15 minutes ago so the current episode does not raise its own baseline. `host` is always
    one of KNOWN_HOSTS here (checked by the caller), never free text."""
    series = f'pmims:http_requests:rate1m{{host="{host}"}}'
    api_cpu = f'rate(container_cpu_usage_seconds_total{{host="{host}",name=~".*-api-1"}}[2m])'
    all_cpu = f'rate(container_cpu_usage_seconds_total{{host="{host}",name!=""}}[2m])'
    return Traffic(
        now=prometheus_value(series),
        usual=prometheus_value(f"quantile_over_time(0.5, {series}[6h] offset 15m)"),
        # the API container's share of all containers' CPU (cAdvisor, both hosts)
        api_share=prometheus_value(f"sum({api_cpu}) / sum({all_cpu})"),
    )


TRAFFIC_LOOKUP = traffic_for  # replaced in the tests


# ---- approvals: real fixes on APPROVAL_HOSTS wait for a person ----
@dataclass
class Approval:
    id: str
    host: str
    action: str
    operation: str
    record: dict
    created: float
    expires: float

    def public(self) -> dict:
        return {
            "id": self.id,
            "host": self.host,
            "action": self.action,
            "action_text": ALLOWLIST.get(self.action, self.action),
            "failure_type": self.record.get("failure_type", ""),
            "alertname": self.record.get("alertname", ""),
            "summary": self.record.get("summary", ""),
            "confidence": self.record.get("confidence", ""),
            "reason": self.record.get("reason", ""),
            "operation": self.operation,
            "created": round(self.created, 3),
            "expires": round(self.expires, 3),
        }


PENDING: dict[str, Approval] = {}
# Decisions arrive from two threads (web requests and Slack's Socket Mode): one at a time.
DECISIONS = threading.RLock()
SLACK = SlackApprovals.from_env(CONTROL_ROOM_URL)


class ApprovalDecision(BaseModel):
    decision: Literal["approve", "reject"]
    by: str = Field(default="mission-control", max_length=40, pattern=r"^[A-Za-z0-9 ._@-]+$")


def notify_slack(text: str) -> None:
    """Best effort: a message to the Slack incoming webhook (the URL is never logged)."""
    if not SLACK_WEBHOOK_URL:
        return
    try:
        httpx.post(SLACK_WEBHOOK_URL, json={"text": text}, timeout=5)
    except httpx.HTTPError as exc:
        logger.warning("slack notification failed: %s", type(exc).__name__)


def expire_pending(now: float | None = None) -> None:
    """Fixes nobody approved in time are dropped, and the audit says so."""
    now = time.time() if now is None else now
    with DECISIONS:
        for approval in [a for a in PENDING.values() if a.expires <= now]:
            del PENDING[approval.id]
            ACTIONS.labels(approval.action, approval.host, "expired").inc()
            audit({**approval.record, "outcome": "expired", "approval_id": approval.id,
                   "reason": "nobody approved it in time"})  # fmt: skip
            SLACK.close_message(
                approval.id, f":hourglass: Expired: nobody approved it in time ({approval.host})"
            )
        PENDING_GAUGE.set(len(PENDING))


def request_approval(record: dict, action: str, host: str, operation: str) -> dict:
    now = time.time()
    approval = Approval(
        id=secrets.token_hex(6), host=host, action=action, operation=operation,
        record=record, created=now, expires=now + APPROVAL_TTL_S,
    )  # fmt: skip
    PENDING[approval.id] = approval
    PENDING_GAUGE.set(len(PENDING))
    ACTIONS.labels(action, host, "awaiting_approval").inc()
    minutes = round(APPROVAL_TTL_S / 60)
    # Buttons in Slack when the Slack app is set up; otherwise a plain message (webhook).
    if not (SLACK.enabled and SLACK.post_approval(approval.public())):
        notify_slack(
            f"PMIMS needs your approval: {ALLOWLIST.get(action, action)} on {host}"
            f" ({record.get('summary') or record.get('alertname')}). Approve or reject it in"
            f" Mission Control within {minutes} min: {CONTROL_ROOM_URL}"
        )
    return audit({**record, "outcome": "awaiting_approval", "operation": operation,
                  "approval_id": approval.id, "expires": round(approval.expires, 3)})  # fmt: skip


def cancel_pending(host: str, failure_type: str) -> None:
    """The alert resolved before anyone approved its fix: nothing to do any more."""
    with DECISIONS:
        for approval in [a for a in PENDING.values() if a.host == host
                         and a.record.get("failure_type") == failure_type]:  # fmt: skip
            del PENDING[approval.id]
            ACTIONS.labels(approval.action, host, "cancelled").inc()
            audit({**approval.record, "outcome": "cancelled", "approval_id": approval.id,
                   "reason": "the alert resolved before anyone approved the fix"})  # fmt: skip
            SLACK.close_message(
                approval.id, f":heavy_check_mark: Cancelled: the problem cleared first ({host})"
            )
        PENDING_GAUGE.set(len(PENDING))


def execute(record: dict, action: str, host: str, operation: str, **extra) -> dict:
    started = time.monotonic()
    result = EXECUTOR.run(action, host)
    outcome = "success" if result.ok else "failed"
    ACTIONS.labels(action, host, outcome).inc()
    return audit(
        {
            **record,
            "outcome": outcome,
            "operation": operation,
            "result": result.detail,
            "duration_s": round(time.monotonic() - started, 2),
            **extra,
        }
    )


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
    expire_pending()
    if alert.status != "firing":
        cancel_pending(host, labels.get("failure_type", ""))
    traffic = None
    if (
        labels.get("failure_type") == "cpu_spike"
        and host in KNOWN_HOSTS
        and alert.status == "firing"
    ):
        traffic = TRAFFIC_LOOKUP(host)
    decision = decide(labels, alert.status, KNOWN_HOSTS, GUARD, traffic)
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
    if host in APPROVAL_HOSTS:
        return request_approval(record, decision.action, host, operation)
    return execute(record, decision.action, host, operation)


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


@app.get("/approvals")
def approvals() -> list[dict]:
    """Fixes waiting for a person, oldest first (shown in Mission Control)."""
    expire_pending()
    return [a.public() for a in sorted(PENDING.values(), key=lambda a: a.created)]


@app.post("/approvals/{approval_id}")
def decide_approval(approval_id: str, body: ApprovalDecision) -> dict:
    try:
        record = apply_decision(approval_id, body.decision, body.by)
    except LookupError as exc:
        raise HTTPException(404, "no such approval waiting (already decided, or expired)") from exc
    SLACK.close_message(approval_id, f"{record['outcome']} ({body.decision} by {body.by})")
    return record


def apply_decision(approval_id: str, decision: str, by: str) -> dict:
    """Approve (run the fix) or reject one waiting fix - from Mission Control or from Slack.
    An approval is used once: a second click finds nothing (LookupError)."""
    with DECISIONS:
        expire_pending()
        approval = PENDING.pop(approval_id, None)
        PENDING_GAUGE.set(len(PENDING))
    if approval is None:
        raise LookupError(approval_id)
    if decision == "reject":
        ACTIONS.labels(approval.action, approval.host, "rejected").inc()
        return audit({**approval.record, "outcome": "rejected", "approval_id": approval.id,
                      "decided_by": by, "operation": approval.operation})  # fmt: skip
    return execute(approval.record, approval.action, approval.host, approval.operation,
                   approval_id=approval.id, decided_by=by)  # fmt: skip


def slack_decide(approval_id: str, decision: str, by: str) -> dict:
    return apply_decision(approval_id, decision, by)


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
        "approval_hosts": sorted(APPROVAL_HOSTS),
        "slack_buttons": SLACK.enabled,
        "approval_ttl_s": APPROVAL_TTL_S,
    }


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
