"""PMIMS ML service - FastAPI application that turns metrics into predictions.

Every CYCLE_SECONDS (30 s, = the Prometheus rule evaluation interval):
  1. pull the last 35 minutes of the normalised pmims:* series for every host (Prometheus API)
  2. build the same features as in training (ml_service.features)
  3. run the three models on the newest row of each host whose data is fresh (a host whose
     data has stopped, e.g. the live site while its tunnel is down, gets no predictions and
     its old values are withdrawn from /metrics):
       anomaly score         IsolationForest per host               -> pmims_anomaly_score
       failure probability   RandomForest, per failure type         -> pmims_failure_probability
       time to exhaustion    Holt trend forecast, disk & memory -> pmims_time_to_exhaustion_hours
  4. drift guard: compare each host's live data with the model's training data
     (ml_service.drift)                                                  -> pmims_ml_drift
  5. publish them as gauges on /metrics, which Prometheus scrapes and alerts on.

The model bundle is loaded from the MLflow model registry (alias `production`); a newly promoted
version is picked up automatically. If MLflow is unreachable, a local file (MODEL_PATH) is used.
The forecast needs no trained model, so it keeps working even before the first training.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pandas as pd
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

from ml_service import drift, forecast
from ml_service.features import HISTORY_S, PROM_SERIES, STEP_S, build_features
from ml_service.labels import FAILURE_TYPES
from ml_service.models import ModelBundle

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
CYCLE_SECONDS = int(os.getenv("CYCLE_SECONDS", "30"))
MLFLOW_TRACKING_URI = os.getenv("MLFLOW_TRACKING_URI", "")
MODEL_NAME = os.getenv("MODEL_NAME", "pmims-failure-predictor")
MODEL_ALIAS = os.getenv("MODEL_ALIAS", "production")
MODEL_PATH = Path(os.getenv("MODEL_PATH", "/models/production.joblib"))
MODEL_REFRESH_SECONDS = int(os.getenv("MODEL_REFRESH_SECONDS", "300"))
# A host whose newest observed row is older than this is not being observed right now.
MAX_ROW_AGE_S = int(os.getenv("MAX_ROW_AGE_S", "120"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("ml_service")
logging.getLogger("httpx").setLevel(logging.WARNING)  # one INFO line per query is noise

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
    "Forecast hours until a resource reaches its critical level (95 %); 168 = not within a week",
    ["host", "resource"],
)

# ---- Service health metrics ----
PROMETHEUS_REACHABLE = Gauge(
    "pmims_ml_prometheus_reachable", "1 if the last Prometheus check succeeded"
)
LAST_CYCLE = Gauge("pmims_ml_last_cycle_timestamp_seconds", "Unix time of the last completed cycle")
CYCLE_DURATION = Gauge("pmims_ml_cycle_duration_seconds", "Duration of the last prediction cycle")
CYCLE_ERRORS = Counter("pmims_ml_cycle_errors_total", "Prediction cycles that failed")
MODEL_INFO = Gauge("pmims_ml_model_info", "Loaded model version (value 1)", ["version", "source"])
HORIZON = Gauge("pmims_ml_prediction_horizon_seconds", "Horizon of pmims_failure_probability")
DRIFT = Gauge(
    "pmims_ml_drift",
    "How far the live 35-min median is from the model's training data, in training spreads"
    " (> 4 for 30 min = the model was not trained for this host's normal behaviour)",
    ["host", "signal"],
)
DRIFT_PSI = Gauge(
    "pmims_ml_drift_psi",
    "Population stability index of the live 35-min window vs the training data, per signal"
    " (< 0.1 stable, > 0.25 shifted; models trained before drift guard v2 have none)",
    ["host", "signal"],
)
DRIFT_KS = Gauge(
    "pmims_ml_drift_ks",
    "Kolmogorov-Smirnov statistic of the live 35-min window vs the training data (0..1)",
    ["host", "signal"],
)
HOST_TRAINED = Gauge(
    "pmims_ml_host_trained",
    "1 if the loaded models were trained on this host's own data, 0 for a host they never saw"
    " (its failure classifier and anomaly score are not trusted until it is retrained)",
    ["host"],
)


class ModelStore:
    """Holds the current bundle and reloads it when a new production version appears."""

    def __init__(self) -> None:
        self.bundle: ModelBundle | None = None
        self.source = ""
        self.registry_version = ""
        self.last_check = 0.0

    def _from_mlflow(self) -> tuple[ModelBundle, str] | None:
        if not MLFLOW_TRACKING_URI:
            return None
        import mlflow
        from mlflow.tracking import MlflowClient

        mlflow.set_tracking_uri(MLFLOW_TRACKING_URI)
        version = MlflowClient().get_model_version_by_alias(MODEL_NAME, MODEL_ALIAS)
        if version.version == self.registry_version and self.bundle is not None:
            return self.bundle, self.registry_version
        local = mlflow.artifacts.download_artifacts(f"models:/{MODEL_NAME}@{MODEL_ALIAS}")
        bundle = ModelBundle.load(Path(local) / "bundle.joblib")
        return bundle, version.version

    def refresh(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        if self.bundle is not None and now - self.last_check < MODEL_REFRESH_SECONDS:
            return
        self.last_check = now
        try:
            found = self._from_mlflow()
            if found:
                bundle, version = found
                if version != self.registry_version:
                    self._use(bundle, f"mlflow:{MODEL_NAME}/{version}")
                    self.registry_version = version
                return
        except Exception as exc:  # noqa: BLE001 - registry down or empty: try the local file
            logger.warning("MLflow model not available (%s)", exc)
        if self.bundle is None and MODEL_PATH.exists():
            self._use(ModelBundle.load(MODEL_PATH), f"file:{MODEL_PATH.name}")

    def _use(self, bundle: ModelBundle, source: str) -> None:
        self.bundle, self.source = bundle, source
        MODEL_INFO.clear()
        MODEL_INFO.labels(version=bundle.version, source=source).set(1)
        HORIZON.set(bundle.horizon_s)
        logger.info("loaded model %s from %s", bundle.version, source)


MODELS = ModelStore()
LAST_PREDICTIONS: dict[str, dict] = {}


async def check_prometheus(client: httpx.AsyncClient) -> bool:
    """Return True if Prometheus answers its readiness endpoint."""
    try:
        resp = await client.get(f"{PROMETHEUS_URL}/-/ready", timeout=5)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


async def fetch_history(
    client: httpx.AsyncClient, now: float, seconds: int = HISTORY_S, step: int = STEP_S
) -> pd.DataFrame:
    """Last `seconds` of every pmims:* series, as rows (timestamp, host, columns...)."""
    rows: dict[tuple[int, str], dict[str, float]] = {}
    start = now - seconds
    for column, expr in PROM_SERIES.items():
        params = {"query": expr, "start": start, "end": now, "step": step}
        resp = await client.get(f"{PROMETHEUS_URL}/api/v1/query_range", params=params, timeout=20)
        resp.raise_for_status()
        for series in resp.json()["data"]["result"]:
            host = series["metric"].get("host")
            if not host:
                continue
            for ts, value in series["values"]:
                rows.setdefault((int(float(ts)), host), {})[column] = float(value)
    records = [{"timestamp": ts, "host": host, **v} for (ts, host), v in rows.items()]
    frame = pd.DataFrame(records)
    for column in PROM_SERIES:
        if column not in frame:
            frame[column] = float("nan")
    return frame


def predict_hosts(
    history: pd.DataFrame,
    bundle: ModelBundle | None,
    now: float | None = None,
    long_history: pd.DataFrame | None = None,
) -> dict[str, dict]:
    """Predictions for the newest row of every host (pure function, unit-tested).

    With `now`, only hosts whose newest observed row is at most MAX_ROW_AGE_S old. On
    2026-12-02 the live site's data stopped for 48 minutes (its tunnel was down), yet risks of
    up to 55 % kept being published for it: two false warnings. A host whose data has stopped
    now gets no predictions until its data is back (replayed: none from 10:10 to 10:57).
    """
    results: dict[str, dict] = {}
    if history.empty:
        return results
    feats = build_features(history)
    latest = feats.sort_values("timestamp").groupby("host").tail(1).set_index("host", drop=False)
    if now is not None:
        latest = latest[latest["timestamp"] >= now - MAX_ROW_AGE_S]
        history = history[history["host"].isin(latest.index)]
    for host, raw in history.sort_values("timestamp").groupby("host"):
        results[host] = {
            "timestamp": float(raw["timestamp"].max()),
            "time_to_exhaustion_hours": {
                resource: forecast.time_to_exhaustion_hours(raw[resource].to_numpy(dtype=float))
                for resource in ("disk", "memory")
            },
        }
    if bundle is None or latest.empty:
        return results
    probabilities = bundle.failure_probabilities(latest)
    anomaly = bundle.anomaly_scores(latest)
    for i, host in enumerate(latest.index):
        probs = {k: float(v) for k, v in probabilities.loc[host].items()}
        results[host]["failure_probability"] = probs
        results[host]["anomaly_score"] = float(anomaly[i])
        # A host with its own anomaly model was in the training data; others fall back to
        # the global model and the classifier has never seen their normal behaviour.
        results[host]["trained_on_host"] = host in bundle.anomaly_models
        likely = max(FAILURE_TYPES, key=lambda t: probs.get(t, 0.0))
        results[host]["most_likely_failure"] = likely
    long_by_host = dict(tuple(long_history.groupby("host"))) if long_history is not None else {}
    for host, raw in history.groupby("host"):
        found = drift.host_drift(raw, bundle.reference, long_by_host.get(host))
        if found:
            results[host]["drift"] = found
    return results


# Every label set published per host, so a host that is no longer observed can be withdrawn.
_PUBLISHED: dict[str, set[tuple[Gauge, tuple[str, ...]]]] = {}


def _set(gauge: Gauge, labels: tuple[str, ...], value: float) -> None:
    gauge.labels(*labels).set(value)
    _PUBLISHED.setdefault(labels[0], set()).add((gauge, labels))


def withdraw(host: str) -> None:
    """Remove all of a host's series from /metrics: its old values must not linger (Prometheus
    marks the series stale, so an alert on them resolves instead of firing on old data)."""
    for gauge, labels in _PUBLISHED.pop(host, set()):
        with contextlib.suppress(KeyError):
            gauge.remove(*labels)


def publish(results: dict[str, dict]) -> None:
    for host in set(_PUBLISHED) - set(results):
        withdraw(host)
        logger.warning("no fresh data for %s: its predictions are withdrawn", host)
    for host, r in results.items():
        for resource, hours in r["time_to_exhaustion_hours"].items():
            _set(TIME_TO_EXHAUSTION, (host, resource), round(hours, 3))
        if "failure_probability" in r:
            for failure_type, p in r["failure_probability"].items():
                _set(FAILURE_PROBABILITY, (host, failure_type), round(p, 4))
            _set(ANOMALY_SCORE, (host,), round(r["anomaly_score"], 4))
            _set(HOST_TRAINED, (host,), 1 if r.get("trained_on_host") else 0)
        for signal, score in r.get("drift", {}).get("by_signal", {}).items():
            _set(DRIFT, (host, signal), score)
        for signal, value in r.get("drift", {}).get("psi", {}).items():
            _set(DRIFT_PSI, (host, signal), value)
        for signal, value in r.get("drift", {}).get("ks", {}).items():
            _set(DRIFT_KS, (host, signal), value)


# The 6-hour window for the drift guard's shape measures (PSI, KS), refreshed every 15 min.
LONG_HISTORY: dict[str, object] = {"frame": None, "fetched": 0.0}
LONG_REFRESH_S = 900
LONG_STEP_S = 60


async def long_history(client: httpx.AsyncClient, now: float) -> pd.DataFrame | None:
    if now - LONG_HISTORY["fetched"] >= LONG_REFRESH_S:
        try:
            LONG_HISTORY["frame"] = await fetch_history(
                client, now, drift.SHAPE_WINDOW_S, LONG_STEP_S
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("6-hour drift window not fetched: %s", exc)
        LONG_HISTORY["fetched"] = now
    return LONG_HISTORY["frame"]


async def cycle(client: httpx.AsyncClient) -> None:
    started = time.time()
    await asyncio.to_thread(MODELS.refresh)
    history = await fetch_history(client, started)
    long = await long_history(client, started)
    results = await asyncio.to_thread(predict_hosts, history, MODELS.bundle, started, long)
    publish(results)
    LAST_PREDICTIONS.clear()
    LAST_PREDICTIONS.update(results)
    CYCLE_DURATION.set(time.time() - started)
    LAST_CYCLE.set(time.time())


async def background_loop() -> None:
    """Runs forever every CYCLE_SECONDS. Never lets one failure kill the loop."""
    async with httpx.AsyncClient() as client:
        while True:
            ok = await check_prometheus(client)
            PROMETHEUS_REACHABLE.set(1 if ok else 0)
            if ok:
                try:
                    await cycle(client)
                except Exception:  # noqa: BLE001 - log, count, try again next cycle
                    CYCLE_ERRORS.inc()
                    logger.exception("prediction cycle failed")
            else:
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
    bundle = MODELS.bundle
    return {
        "status": "ok",
        "models_loaded": bundle is not None,
        "model_version": bundle.version if bundle else None,
        "model_source": MODELS.source or None,
    }


@app.get("/predictions")
def predictions() -> dict:
    """Latest predictions per host (used by notifications/remediation for context)."""
    return LAST_PREDICTIONS


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
