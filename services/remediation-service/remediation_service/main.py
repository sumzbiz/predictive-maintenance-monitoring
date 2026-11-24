"""PMIMS remediation service - FastAPI application.

Phase 1 skeleton: receives Alertmanager webhooks, validates them and writes an audit record.
It performs NO actions yet. Phase 4 adds the allowlist, the action mapping, the cooldown and
the executors (Docker locally, AWS SSM in the cloud) - always DRY_RUN=true by default.
"""

from __future__ import annotations

import json
import logging
import os
import time

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from pydantic import BaseModel, Field

# DRY_RUN is True unless explicitly set to "false": the safe default.
DRY_RUN = os.getenv("DRY_RUN", "true").strip().lower() != "false"

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("remediation_service")

WEBHOOKS = Counter("pmims_remediation_webhooks_total", "Alertmanager webhooks received")
ALERTS = Counter("pmims_remediation_alerts_total", "Alerts received", ["alertname", "status"])


# ---- Alertmanager webhook payload (only the fields we use) ----
class Alert(BaseModel):
    status: str
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None  # noqa: N815 - field name defined by Alertmanager


class AlertmanagerWebhook(BaseModel):
    status: str
    alerts: list[Alert] = Field(default_factory=list)


app = FastAPI(title="PMIMS remediation service")


def audit(record: dict) -> None:
    """Every decision is logged as one JSON line (shipped to Loki by Promtail)."""
    logger.info(json.dumps({"ts": round(time.time(), 3), "dry_run": DRY_RUN, **record}))


@app.post("/webhook/alertmanager")
def alertmanager_webhook(payload: AlertmanagerWebhook) -> dict:
    WEBHOOKS.inc()
    for alert in payload.alerts:
        name = alert.labels.get("alertname", "unknown")
        ALERTS.labels(name, alert.status).inc()
        audit(
            {
                "event": "alert_received",
                "alertname": name,
                "status": alert.status,
                "host": alert.labels.get("host", "unknown"),
                "action": "none",  # Phase 4: allowlisted action mapping
            }
        )
    return {"received": len(payload.alerts), "dry_run": DRY_RUN}


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "dry_run": DRY_RUN}


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
