"""PMIMS ML service - FastAPI application.

Phase 1 skeleton: the service starts, declares the prediction metrics that Prometheus will
scrape, and runs a background loop that checks that Prometheus is reachable.
Phase 3 replaces the loop body with the real cycle:
    query Prometheus -> build features -> run the 3 models -> update the gauges.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, Gauge, generate_latest

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
CYCLE_SECONDS = int(os.getenv("CYCLE_SECONDS", "60"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("ml_service")

# ---- Prediction metrics (the contract with Prometheus alert rules and Grafana) ----
ANOMALY_SCORE = Gauge(
    "pmims_anomaly_score", "Isolation Forest anomaly score (0 normal .. 1 very anomalous)", ["host"]
)
FAILURE_PROBABILITY = Gauge(
    "pmims_failure_probability",
    "Probability that a failure happens within the prediction horizon",
    ["host", "failure_type"],
)
TIME_TO_EXHAUSTION = Gauge(
    "pmims_time_to_exhaustion_hours",
    "Forecast hours until a resource reaches its exhaustion threshold",
    ["host", "resource"],
)

# ---- Service health metrics ----
PROMETHEUS_REACHABLE = Gauge(
    "pmims_ml_prometheus_reachable", "1 if the last Prometheus check succeeded"
)
LAST_CYCLE = Gauge("pmims_ml_last_cycle_timestamp_seconds", "Unix time of the last completed cycle")


async def check_prometheus(client: httpx.AsyncClient) -> bool:
    """Return True if Prometheus answers its readiness endpoint."""
    try:
        resp = await client.get(f"{PROMETHEUS_URL}/-/ready", timeout=5)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


async def background_loop() -> None:
    """Runs forever every CYCLE_SECONDS. Never lets one failure kill the loop."""
    async with httpx.AsyncClient() as client:
        while True:
            ok = await check_prometheus(client)
            PROMETHEUS_REACHABLE.set(1 if ok else 0)
            LAST_CYCLE.set(time.time())
            if not ok:
                logger.warning("Prometheus not reachable at %s", PROMETHEUS_URL)
            await asyncio.sleep(CYCLE_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(background_loop())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


app = FastAPI(title="PMIMS ML service", lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "models_loaded": False}


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
