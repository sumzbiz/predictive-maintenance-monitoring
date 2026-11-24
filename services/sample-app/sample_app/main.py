"""PMIMS sample web application.

This small FastAPI service plays the role of the real application running on each monitored
target. It is deliberately simple; what matters is that it behaves like a real service:

* it serves HTTP requests with realistic latency and a small background error rate,
* it exposes Prometheus metrics (request count, errors, latency histogram) on /metrics,
* it writes a log file to DATA_DIR/logs, which the "clean old logs" remediation action targets.

Run locally:  uvicorn sample_app.main:app --port 8000
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import time
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

# ---------------------------------------------------------------------------
# Configuration (all from environment variables so the same image runs everywhere)
# ---------------------------------------------------------------------------
HOST_NAME = os.getenv("PMIMS_HOST", "unknown")  # logical host name, e.g. "target-1"
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))  # where log files are written
BASE_ERROR_RATE = float(os.getenv("BASE_ERROR_RATE", "0.01"))  # 1 % background errors
WORK_ITERATIONS = int(os.getenv("WORK_ITERATIONS", "2000"))  # CPU work per request

# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------
REQUESTS = Counter(
    "http_requests_total",
    "Total HTTP requests handled",
    ["method", "path", "status"],
)
LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "path"],
    # Buckets chosen around the app's normal latency (10-60 ms) so p95 is accurate.
    buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
IN_PROGRESS = Gauge("http_requests_in_progress", "Requests currently being processed")
APP_INFO = Gauge("sample_app_info", "Static info about this app instance", ["host"])
APP_INFO.labels(host=HOST_NAME).set(1)


# ---------------------------------------------------------------------------
# Logging: JSON lines to stdout (collected by Promtail -> Loki) and to a rotating file.
# ---------------------------------------------------------------------------
class JsonFormatter(logging.Formatter):
    """Format log records as one JSON object per line (easy to query in Loki)."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": round(record.created, 3),
            "level": record.levelname,
            "host": HOST_NAME,
            "msg": record.getMessage(),
        }
        payload.update(getattr(record, "extra_fields", {}))
        return json.dumps(payload)


def build_logger() -> logging.Logger:
    log = logging.getLogger("sample_app")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    stream = logging.StreamHandler()
    stream.setFormatter(JsonFormatter())
    log.addHandler(stream)
    # The file handler is optional: if DATA_DIR is not writable (e.g. in unit tests)
    # we simply keep logging to stdout.
    try:
        (DATA_DIR / "logs").mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            DATA_DIR / "logs" / "app.log", maxBytes=5_000_000, backupCount=5
        )
        file_handler.setFormatter(JsonFormatter())
        log.addHandler(file_handler)
    except OSError:
        log.warning("log directory not writable; logging to stdout only")
    return log


logger = build_logger()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info("sample-app starting", extra={"extra_fields": {"event": "startup"}})
    yield
    logger.info("sample-app stopping", extra={"extra_fields": {"event": "shutdown"}})


app = FastAPI(title="PMIMS sample app", lifespan=lifespan)


@app.middleware("http")
async def record_metrics(request: Request, call_next):
    """Measure every request. We label by the route *template* (e.g. /api/items),
    not the raw URL, to keep the number of Prometheus series small."""
    start = time.perf_counter()
    IN_PROGRESS.inc()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        IN_PROGRESS.dec()
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        if path != "/metrics":  # don't measure the scrapes themselves
            elapsed = time.perf_counter() - start
            REQUESTS.labels(request.method, path, str(status)).inc()
            LATENCY.labels(request.method, path).observe(elapsed)


def simulated_work() -> str:
    """A little CPU work (hashing) plus I/O-like waiting, like a real request handler."""
    digest = b"pmims"
    for _ in range(WORK_ITERATIONS):
        digest = hashlib.sha256(digest).digest()
    time.sleep(random.uniform(0.005, 0.03))  # noqa: S311 - simulation, not crypto
    return digest.hex()[:12]


@app.get("/")
def root() -> dict:
    return {"service": "sample-app", "host": HOST_NAME}


@app.get("/api/items")
def items() -> Response:
    token = simulated_work()
    if random.random() < BASE_ERROR_RATE:  # noqa: S311 - simulation, not crypto
        logger.error("item lookup failed", extra={"extra_fields": {"path": "/api/items"}})
        return JSONResponse({"error": "internal error"}, status_code=500)
    return JSONResponse({"items": [token], "host": HOST_NAME})


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "host": HOST_NAME}


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
