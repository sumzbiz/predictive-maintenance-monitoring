"""PMIMS sample web application.

This small FastAPI service plays the role of the real application running on each monitored
target. It is deliberately simple; what matters is that it behaves like a real service:

* it serves HTTP requests with realistic latency and a small background error rate,
* it exposes Prometheus metrics (request count, errors, latency histogram) on /metrics,
* it writes a log file to DATA_DIR/logs, which the "clean old logs" remediation action targets,
* it can be degraded on purpose by the chaos toolkit through a fault-injection FILE
  (DATA_DIR/chaos/fault.json: extra error rate + extra latency). A file instead of an HTTP
  endpoint means nobody can degrade the app over the network; you need access to the host.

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
FAULT_FILE = DATA_DIR / "chaos" / "fault.json"  # written only by the chaos toolkit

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


# ---------------------------------------------------------------------------
# Fault injection (used by the "service_crash" chaos scenario to degrade the app first)
# ---------------------------------------------------------------------------
class FaultInjector:
    """Reads the optional fault file and exposes the extra error rate / latency to apply.

    The file is re-checked at most every `check_interval` seconds and only re-parsed when its
    modification time changes, so the cost per request is negligible. A missing file means
    "no fault"; a broken file keeps the previous values.

    The chaos agent rewrites the file every 5 s. A file older than `stale_after` seconds means
    the agent is gone (e.g. the container was restarted by remediation), so it is ignored:
    like a real degradation, a restart clears it instead of it surviving forever on disk.
    """

    def __init__(
        self, path: Path, check_interval: float = 2.0, stale_after: float = 30.0, wall=time.time
    ) -> None:
        self.path = path
        self.check_interval = check_interval
        self.stale_after = stale_after
        self.wall = wall
        self.error_rate = 0.0
        self.extra_latency_ms = 0.0
        self._last_check = float("-inf")
        self._mtime: float | None = None

    def refresh(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if now - self._last_check < self.check_interval:
            return
        self._last_check = now
        try:
            mtime = self.path.stat().st_mtime
        except OSError:  # no fault file -> healthy
            mtime = None
        if mtime is None or self.wall() - mtime > self.stale_after:
            if self._mtime is not None:
                logger.info("fault injection cleared", extra={"extra_fields": {"event": "fault"}})
            self.error_rate, self.extra_latency_ms, self._mtime = 0.0, 0.0, None
            return
        if mtime == self._mtime:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.error_rate = min(max(float(data.get("error_rate", 0.0)), 0.0), 1.0)
            self.extra_latency_ms = min(max(float(data.get("extra_latency_ms", 0.0)), 0.0), 5000.0)
            self._mtime = mtime
        except (OSError, ValueError, TypeError, AttributeError):
            return  # half-written or invalid file: keep the previous values
        logger.warning(
            "fault injection active",
            extra={
                "extra_fields": {
                    "event": "fault",
                    "error_rate": round(self.error_rate, 3),
                    "extra_latency_ms": round(self.extra_latency_ms, 1),
                }
            },
        )


FAULTS = FaultInjector(FAULT_FILE)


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


def simulated_work(extra_latency_ms: float = 0.0) -> str:
    """A little CPU work (hashing) plus I/O-like waiting, like a real request handler."""
    digest = b"pmims"
    for _ in range(WORK_ITERATIONS):
        digest = hashlib.sha256(digest).digest()
    wait = random.uniform(0.005, 0.03)  # noqa: S311 - simulation, not crypto
    if extra_latency_ms:
        wait += extra_latency_ms / 1000 * random.uniform(0.5, 1.5)  # noqa: S311
    time.sleep(wait)
    return digest.hex()[:12]


@app.get("/")
def root() -> dict:
    return {"service": "sample-app", "host": HOST_NAME}


@app.get("/api/items")
def items() -> Response:
    FAULTS.refresh()
    token = simulated_work(FAULTS.extra_latency_ms)
    error_rate = max(BASE_ERROR_RATE, FAULTS.error_rate)
    if random.random() < error_rate:  # noqa: S311 - simulation, not crypto
        logger.error("item lookup failed", extra={"extra_fields": {"path": "/api/items"}})
        return JSONResponse({"error": "internal error"}, status_code=500)
    return JSONResponse({"items": [token], "host": HOST_NAME})


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "host": HOST_NAME}


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
