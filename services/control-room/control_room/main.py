"""PMIMS Control Room - FastAPI app: one visual page that explains how PMIMS watches CLIENS.

Every POLL_SECONDS it reads what the system already produces (nothing new is measured here):
  * Prometheus   - metrics of the live site and its test copy, AI outputs (risk, forecast,
                   anomaly, drift), alert states
  * ml-service   - model version, most likely failure type per host
  * remediation  - auto-fix decisions and the DRY-RUN / LIVE mode per host
and turns it into a snapshot (`/api/state`) plus a plain-English event feed (story.py).
The page (static/) polls the snapshot. The only write action is the test buttons (demo.py),
which can only target the test copy.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from control_room import incident, model_card, story
from control_room.demo import SCENARIOS, SUDDEN, TARGETS, DemoError, DemoRunner

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
ML_URL = os.getenv("ML_URL", "http://ml-service:8000")
REMEDIATION_URL = os.getenv("REMEDIATION_URL", "http://remediation-service:8000")
GRAFANA_URL = os.getenv("GRAFANA_URL", "http://grafana:3000")
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "3"))
HOSTS = [h for h in os.getenv("HOSTS", "cliens,cliens-local").split(",") if h]
WORKDIR = Path(os.getenv("WORKDIR", "/work"))
HERE = Path(__file__).parent
# Where a person opens each site in the browser ("Open website" on its monitor). The copy is
# served by its own web server on this PC; the live site's address is read from the outside
# checks file that `make targets` writes from CLIENS's Terraform output, so it follows the site.
COPY_SITE_URL = os.getenv("COPY_SITE_URL", "http://localhost/")
LIVE_PROBE_FILE = WORKDIR / "monitoring" / "prometheus" / "targets" / "live-probe.json"


def _web_address(url) -> str | None:
    """Only a plain http(s) address may become a link on the page."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    return url if url.startswith(("http://", "https://")) and " " not in url else None


def site_urls(live_probe_file: Path = LIVE_PROBE_FILE, copy_url: str = COPY_SITE_URL) -> dict:
    """{host: address to open} for the live site and its copy (None when unknown)."""
    live = None
    try:
        groups = json.loads(live_probe_file.read_text(encoding="utf-8"))
        for group in groups:
            if group.get("labels", {}).get("host") == "cliens" and group.get("targets"):
                live = _web_address(group["targets"][0])  # the home page check
                break
    except (OSError, ValueError, AttributeError, TypeError):
        live = None  # not written yet (make targets) or the site was destroyed
    return {"cliens": live, "cliens-local": _web_address(copy_url)}


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("control_room")
logging.getLogger("httpx").setLevel(logging.WARNING)

# Per-host instant queries (all exist already: recording rules + ML service gauges).
QUERIES = {
    "cpu": "pmims:cpu_utilisation:ratio",
    "memory": "pmims:memory_utilisation:ratio",
    "disk": "pmims:disk_utilisation:ratio",
    "app_up": "pmims:app_up",
    "req_rate": "pmims:http_requests:rate1m",
    "error_ratio": "pmims:http_error_ratio:rate1m",
    "latency_p95": "pmims:http_latency_p95:seconds",
    "risk": 'pmims_failure_probability{failure_type="any"}',
    "anomaly": "pmims_anomaly_score",
    "drift": "max by (host) (pmims_ml_drift)",
    "tte_disk_h": 'pmims_time_to_exhaustion_hours{resource="disk"}',
    "tte_memory_h": 'pmims_time_to_exhaustion_hours{resource="memory"}',
}
HISTORY = {  # small charts on the server cards: last 30 minutes
    "risk": 'pmims_failure_probability{failure_type="any"}',
    "disk": "pmims:disk_utilisation:ratio",
    "memory": "pmims:memory_utilisation:ratio",
    "cpu": "pmims:cpu_utilisation:ratio",
}
SHOW_FORECAST_BELOW_H = 24  # "full in ..." is only shown when it is within a day
HISTORY_INCIDENTS = 6  # latest incident + 5 earlier ones


def normalise_alerts(raw: list[dict]) -> list[dict]:
    out = []
    for a in raw:
        labels, ann = a.get("labels", {}), a.get("annotations", {})
        if labels.get("alertname") in story.ALWAYS_FIRING:
            continue
        out.append(
            {
                "alertname": labels.get("alertname", ""),
                "host": labels.get("host"),
                "failure_type": labels.get("failure_type"),
                "resource": labels.get("resource"),
                "kind": labels.get("kind", ""),
                "severity": labels.get("severity", ""),
                "state": a.get("state", ""),
                "summary": ann.get("summary", ""),
                "confidence": ann.get("confidence", ""),
                "predicted_time": ann.get("predicted_time", ""),
                "suggested_action": ann.get("suggested_action", ""),
                "active_at": a.get("activeAt"),
            }
        )
    return out


def host_metrics(values: dict[str, dict[str, float]], host: str, prediction: dict) -> dict:
    """Everything the server card needs for one host."""
    m = {key: by_host.get(host) for key, by_host in values.items()}
    for resource in ("disk", "memory"):
        hours = m.pop(f"tte_{resource}_h")
        m[f"tte_{resource}_min"] = (
            round(hours * 60, 1) if hours is not None and hours < SHOW_FORECAST_BELOW_H else None
        )
    probs = prediction.get("failure_probability", {})
    likely = prediction.get("most_likely_failure")
    m["likely"] = likely
    m["likely_text"] = story.failure_name(likely) if likely else None
    m["likely_probability"] = probs.get(likely) if likely else None
    m["drift_signal"] = (prediction.get("drift") or {}).get("signal")
    # False for a host the models never saw (e.g. a newly added website): its risk is held back
    m["trained"] = prediction.get("trained_on_host")
    return m


class Collector:
    """Polls the sources and keeps the latest snapshot + the event feed in memory."""

    def __init__(self, demo: DemoRunner) -> None:
        self.demo = demo
        self.log = story.EventLog()
        self.snapshot: dict = {"ready": False}
        self.history: dict = {}
        self.sources: dict[str, bool] = {}
        self._demo_announced_end = True
        self._last_history = 0.0
        self.incidents: list[dict] = []
        self._incident_cache: dict[str, dict] = {}
        self._last_incident = 0.0

    async def _get(self, client: httpx.AsyncClient, source: str, url: str, **params):
        try:
            resp = await client.get(url, params=params or None, timeout=8)
            resp.raise_for_status()
            self.sources[source] = True
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            if self.sources.get(source, True):
                logger.warning("%s not reachable: %s", source, exc)
            self.sources[source] = False
            return None

    async def _instant(self, client, expr: str) -> dict[str, float]:
        body = await self._get(client, "prometheus", f"{PROMETHEUS_URL}/api/v1/query", query=expr)
        result = (body or {}).get("data", {}).get("result", [])
        return {
            r["metric"].get("host"): float(r["value"][1]) for r in result if "host" in r["metric"]
        }

    async def _range(self, client, expr: str, now: float) -> dict[str, list]:
        body = await self._get(
            client,
            "prometheus",
            f"{PROMETHEUS_URL}/api/v1/query_range",
            query=expr,
            start=now - 1800,
            end=now,
            step=30,
        )
        result = (body or {}).get("data", {}).get("result", [])
        return {
            r["metric"]["host"]: [[float(t), round(float(v), 4)] for t, v in r["values"]]
            for r in result
            if "host" in r["metric"]
        }

    async def poll(self, client: httpx.AsyncClient) -> None:
        now = time.time()
        keys = list(QUERIES)
        results = await asyncio.gather(*(self._instant(client, QUERIES[k]) for k in keys))
        values = dict(zip(keys, results, strict=True))
        alerts_body, predictions, ml_health, rem_health, actions, waiting = await asyncio.gather(
            self._get(client, "prometheus", f"{PROMETHEUS_URL}/api/v1/alerts"),
            self._get(client, "ml", f"{ML_URL}/predictions"),
            self._get(client, "ml", f"{ML_URL}/health"),
            self._get(client, "remediation", f"{REMEDIATION_URL}/health"),
            self._get(client, "remediation", f"{REMEDIATION_URL}/actions", limit=200),
            self._get(client, "remediation", f"{REMEDIATION_URL}/approvals"),
        )
        alerts = normalise_alerts((alerts_body or {}).get("data", {}).get("alerts", []))
        predictions = predictions or {}
        untrained = {h for h, p in predictions.items() if p.get("trained_on_host") is False}
        alerts = story.held_back(alerts, untrained)
        actions = actions if isinstance(actions, list) else []
        actions = [r for r in actions if r.get("alertname") not in story.BOOKKEEPING_ALERTS]

        hosts = {}
        urls = site_urls()
        for host in HOSTS:
            m = host_metrics(values, host, predictions.get(host, {}))
            mine = [a for a in alerts if a["host"] == host]
            m["status"], m["reason"] = story.host_status(m, mine)
            m["name"] = story.host_name(host)
            m["id"] = host
            m["url"] = urls.get(host)
            m["last_fix"] = recent_fix(actions, host, now)
            hosts[host] = m

        self._track_demo(now)
        self.log.update(hosts, alerts, actions, now)

        if now - self._last_history >= 15:
            names = list(HISTORY)
            series = await asyncio.gather(*(self._range(client, HISTORY[n], now) for n in names))
            self.history = dict(zip(names, series, strict=True))
            self._last_history = now

        if now - self._last_incident >= 10:
            self.incidents = await self._incidents(client, actions, now)
            self._last_incident = now

        statuses = [h["status"] for h in hosts.values()]
        self.snapshot = {
            "ready": True,
            "time": now,
            "system": system_summary(hosts),
            "hosts": [hosts[h] for h in HOSTS],
            "alerts": [a for a in alerts if a["state"] in ("firing", "pending")],
            "model": {
                "loaded": bool((ml_health or {}).get("models_loaded")),
                "version": (ml_health or {}).get("model_version"),
                "source": (ml_health or {}).get("model_source"),
            },
            "remediation": {
                "reachable": rem_health is not None,
                "dry_run": (rem_health or {}).get("dry_run", True),
                # Hosts approved for live fixes while the rest stays in test mode (CLIENS site).
                "live_hosts": [
                    story.host_name(h) for h in (rem_health or {}).get("live_hosts", [])
                ],
                "actions_total": len(actions),
                # real fixes on these hosts wait for a person (the live site)
                "approval_hosts": [
                    story.host_name(h) for h in (rem_health or {}).get("approval_hosts", [])
                ],
            },
            "approvals": approval_cards(waiting),
            "stage": story.pipeline_stage(hosts, alerts, actions, now),
            "demo": self.demo.status(),
            "events": self.log.latest(),
            "incident": self.incidents[0] if self.incidents else None,
            "history": self.incidents[1:],
            "sources": dict(self.sources),
            "counts": {s: statuses.count(s) for s in ("healthy", "at_risk", "failing")},
        }

    async def _first_alert(self, client, ep: dict, kind: str, now: float) -> float | None:
        """First time an alert of `kind` (predictive / reactive) fired for the episode's host,
        from the Prometheus alert history (to within 5 s)."""
        end = min(now, (ep.get("recovered") or ep.get("stop") or now) + 300)
        body = await self._get(
            client,
            "prometheus",
            f"{PROMETHEUS_URL}/api/v1/query_range",
            query=f'ALERTS{{alertstate="firing", kind="{kind}", host="{ep["host"]}"}}',
            start=ep["start"],
            end=max(end, ep["start"] + 15),
            step=5,
        )
        times = [
            float(t) for r in (body or {}).get("data", {}).get("result", []) for t, _ in r["values"]
        ]
        return min(times, default=None)

    async def _incidents(self, client, actions: list[dict], now: float) -> list[dict]:
        """The newest chaos episodes (label files), newest first, each with its first AI warning,
        first old-style alarm (alert history) and first fix (remediation audit). Finished
        incidents do not change any more, so they are computed once and cached."""
        try:
            episodes = incident.read_episodes(WORKDIR / "data" / "labels")
        except OSError as exc:
            logger.warning("label files not readable: %s", exc)
            return []
        # Only the hosts on this page (older records of the removed lab stay in the files).
        episodes = [e for e in episodes if e["host"] in HOSTS]
        out = []
        for ep in sorted(episodes, key=lambda e: e["start"], reverse=True)[:HISTORY_INCIDENTS]:
            cached = self._incident_cache.get(ep["episode_id"])
            if cached is not None:
                out.append(cached)
                continue
            warned = await self._first_alert(client, ep, "predictive", now)
            classic = await self._first_alert(client, ep, "reactive", now)
            summary = incident.summarise(ep, warned, actions, now, classic_at=classic)
            finished = summary["outcome"] not in ("running", "unknown")
            if finished and now - summary["end"] > 300:  # alerts have settled by then
                self._incident_cache[ep["episode_id"]] = summary
            out.append(summary)
        return out

    def _track_demo(self, now: float) -> None:
        status = self.demo.status()
        if status.get("running") or self._demo_announced_end or not status.get("scenario"):
            return
        kind = "stop" if status.get("stopped_by_user") else "end"
        self.log.add(
            story.demo_entry(kind, status["scenario"], status["target"]), status["target"], now
        )
        self._demo_announced_end = True

    def demo_started(self, scenario: str, target: str) -> None:
        entry = story.demo_entry(
            "start", scenario, target, self.demo.ramp_for(scenario), sudden=scenario in SUDDEN
        )
        self.log.add(entry, target)
        self._demo_announced_end = False


def recent_fix(actions: list[dict], host: str, now: float, window_s: float = 900) -> dict | None:
    """The newest fix decision for a host in the last 15 minutes (for the server card)."""
    fixes = [
        a
        for a in actions
        if a.get("host") == host
        and a.get("outcome") in ("success", "dry_run")
        and a.get("status", "firing") == "firing"
        and now - float(a.get("ts", 0)) <= window_s
    ]
    newest = max(fixes, key=lambda a: a["ts"], default=None)
    if newest is None:
        return None
    return {
        "ts": newest["ts"],
        "live": newest["outcome"] == "success",
        "text": story.ACTION_TEXT.get(newest.get("action", ""), newest.get("action", "")),
    }


def approval_cards(waiting) -> list[dict]:
    """The fixes waiting for a person, in plain words (Mission Control's approval card)."""
    cards = []
    for a in waiting if isinstance(waiting, list) else []:
        cards.append(
            {
                "id": a.get("id"),
                "host": a.get("host"),
                "host_name": story.host_name(a.get("host", "")),
                "action": a.get("action"),
                "ask": story.APPROVAL_TEXT.get(
                    a.get("action"), a.get("action_text", "apply a fix")
                ),
                "why": a.get("summary") or story.failure_name(a.get("failure_type")),
                "confidence": a.get("confidence", ""),
                "expires": a.get("expires"),
            }
        )
    return cards


def system_summary(hosts: dict[str, dict]) -> dict:
    by = {
        s: [h["name"] for h in hosts.values() if h["status"] == s] for s in ("failing", "at_risk")
    }
    if by["failing"]:
        return {"status": "failing", "text": f"{' and '.join(by['failing'])} failed"}
    if by["at_risk"]:
        return {"status": "at_risk", "text": f"AI warning for {' and '.join(by['at_risk'])}"}
    if all(h["status"] == "unknown" for h in hosts.values()):
        return {"status": "unknown", "text": "Waiting for data..."}
    return {"status": "healthy", "text": "All systems healthy"}


DEMO = DemoRunner(
    WORKDIR,
    enabled=os.getenv("DEMO_ENABLED", "false").lower() == "true",
    ramp_minutes=float(os.getenv("DEMO_RAMP_MINUTES", "10")),
    prometheus=PROMETHEUS_URL,
    grafana=GRAFANA_URL,
)
COLLECTOR = Collector(DEMO)


async def background_loop() -> None:
    async with httpx.AsyncClient() as client:
        while True:
            try:
                await COLLECTOR.poll(client)
            except Exception:  # noqa: BLE001 - keep the page alive; log and retry
                logger.exception("poll failed")
            await asyncio.sleep(POLL_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(background_loop())
    yield
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


app = FastAPI(title="PMIMS Control Room", lifespan=lifespan)


@app.middleware("http")
async def always_fresh_page(request, call_next):
    """The page and its files must never come from a stale browser cache: after an update a
    viewer would otherwise get the new HTML with the old stylesheet (seen in testing).
    `no-cache` = the browser may keep a copy but must check it with the server first."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


class DemoRequest(BaseModel):
    scenario: str
    target: str


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "ready": COLLECTOR.snapshot.get("ready", False)}


@app.get("/api/state")
def state() -> dict:
    return COLLECTOR.snapshot


@app.get("/api/history")
def history() -> dict:
    return COLLECTOR.history


@app.get("/api/results")
def results() -> dict:
    return json.loads((HERE / "results.json").read_text(encoding="utf-8"))


_MODEL_CARDS: dict[str, dict | None] = {}


@app.get("/api/model")
def model() -> dict:
    """The running model explained (version from the ML service, report from data/eval)."""
    version = (COLLECTOR.snapshot.get("model") or {}).get("version")
    if version not in _MODEL_CARDS:
        _MODEL_CARDS[version] = model_card.build(version, WORKDIR / "data" / "eval")
    return {"card": _MODEL_CARDS[version]}


@app.get("/api/demo/options")
def demo_options() -> dict:
    return {
        "enabled": DEMO.enabled,
        "ramp_minutes": DEMO.ramp_minutes,
        "sudden": sorted(SUDDEN),
        "scenarios": SCENARIOS,
        "targets": {t: story.host_name(t) for t in TARGETS},
    }


@app.post("/api/demo")
def demo_start(req: DemoRequest) -> dict:
    try:
        status = DEMO.start(req.scenario, req.target)
    except DemoError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    COLLECTOR.demo_started(req.scenario, req.target)
    return status


@app.post("/api/demo/stop")
def demo_stop() -> dict:
    return {"stopped": DEMO.stop(), "demo": DEMO.status()}


class ApprovalRequest(BaseModel):
    decision: str = Field(pattern=r"^(approve|reject)$")


def same_origin(request: Request) -> bool:
    """A browser sends Origin with every POST: it must be this page itself, so another
    website open in the same browser can never approve a fix (cross-site request forgery)."""
    origin = request.headers.get("origin")
    if origin is None:
        return True  # not a browser (curl, tests); the port is bound to 127.0.0.1 only
    host = request.headers.get("host", "")
    return origin in (f"http://{host}", f"https://{host}")


@app.post("/api/approvals/{approval_id}")
def approval_decision(
    request: Request,
    body: ApprovalRequest,
    approval_id: str = PathParam(pattern=r"^[0-9a-f]{12}$"),
) -> dict:
    """Approve or reject a waiting fix (it runs in the remediation service, which logs it)."""
    if not same_origin(request):
        raise HTTPException(status_code=403, detail="approvals only from Mission Control itself")
    try:
        resp = httpx.post(
            f"{REMEDIATION_URL}/approvals/{approval_id}",
            json={"decision": body.decision, "by": "Mission Control"},
            timeout=90,  # a fix on the live site waits for SSM (up to a minute)
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="the fix service is not reachable") from exc
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="already decided, or it expired")
    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail="the fix service refused the request")
    record = resp.json()
    return {"outcome": record.get("outcome"), "entry": story.describe_action(record)}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(HERE / "static" / "index.html")


app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
