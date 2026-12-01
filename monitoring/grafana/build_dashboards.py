"""Generate the PMIMS Grafana dashboards as JSON ("dashboards as code").

Writing Grafana JSON by hand is long and error-prone, so the dashboards are described here
with a few small helper functions and written to monitoring/grafana/dashboards/*.json, which
Grafana loads through provisioning.  Re-run after editing:

    python3 monitoring/grafana/build_dashboards.py
"""

from __future__ import annotations

import json
from pathlib import Path

OUT_DIR = Path(__file__).parent / "dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}
HOST_FILTER = 'host=~"$host"'


def target(expr: str, legend: str = "{{host}}", ref: str = "A") -> dict:
    return {"datasource": PROM, "expr": expr, "legendFormat": legend, "refId": ref}


def timeseries(title: str, targets: list[dict], unit: str, grid: dict, **opts) -> dict:
    """A time-series panel. `grid` = position {x, y, w, h} on Grafana's 24-column grid."""
    defaults: dict = {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 10}}
    if "max" in opts:
        defaults["max"] = opts["max"]
        defaults["min"] = 0
    if "thresholds" in opts:
        defaults["thresholds"] = {"mode": "absolute", "steps": opts["thresholds"]}
        defaults["custom"]["thresholdsStyle"] = {"mode": "line+area"}
    return {
        "type": "timeseries",
        "title": title,
        "datasource": PROM,
        "gridPos": grid,
        "targets": targets,
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {"legend": {"displayMode": "list", "placement": "bottom"}},
        "description": opts.get("description", ""),
    }


def stat(title: str, expr: str, grid: dict, unit: str = "none", mappings=None, steps=None):
    return {
        "type": "stat",
        "title": title,
        "datasource": PROM,
        "gridPos": grid,
        "targets": [target(expr)],
        "fieldConfig": {
            "defaults": {
                "unit": unit,
                "mappings": mappings or [],
                "thresholds": {
                    "mode": "absolute",
                    "steps": steps or [{"color": "green", "value": None}],
                },
            },
            "overrides": [],
        },
        "options": {"colorMode": "background", "graphMode": "none", "textMode": "value_and_name"},
    }


def red_amber_green(amber: float, red: float) -> list[dict]:
    return [
        {"color": "green", "value": None},
        {"color": "orange", "value": amber},
        {"color": "red", "value": red},
    ]


def host_variable() -> dict:
    return {
        "name": "host",
        "label": "Host",
        "type": "query",
        "datasource": PROM,
        "query": {"query": "label_values(pmims:app_up, host)", "refId": "host"},
        "definition": "label_values(pmims:app_up, host)",
        "refresh": 2,
        "multi": True,
        "includeAll": True,
        "current": {"selected": True, "text": "All", "value": "$__all"},
    }


def dashboard(uid: str, title: str, panels: list[dict], tags: list[str]) -> dict:
    for i, panel in enumerate(panels, start=1):
        panel["id"] = i
    return {
        "uid": uid,
        "title": title,
        "tags": tags,
        "timezone": "browser",
        "schemaVersion": 39,
        "version": 1,
        "editable": False,
        "refresh": "15s",
        "time": {"from": "now-1h", "to": "now"},
        "templating": {"list": [host_variable()]},
        # Chaos episodes (posted by chaos/run.py) appear as shaded regions on every panel.
        "annotations": {
            "list": [
                {
                    "name": "Chaos experiments",
                    "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                    "enable": True,
                    "iconColor": "orange",
                    "target": {"type": "tags", "tags": ["chaos"], "matchAny": True, "limit": 100},
                }
            ]
        },
        "panels": panels,
    }


def overview() -> dict:
    up_mapping = [
        {"type": "value", "options": {"0": {"text": "DOWN", "color": "red"}}},
        {"type": "value", "options": {"1": {"text": "UP", "color": "green"}}},
    ]
    up_steps = [{"color": "red", "value": None}, {"color": "green", "value": 1}]
    pct = red_amber_green(0.8, 0.95)
    panels = [
        stat(
            "App status",
            f"pmims:app_up{{{HOST_FILTER}}}",
            {"x": 0, "y": 0, "w": 8, "h": 4},
            mappings=up_mapping,
            steps=up_steps,
        ),
        stat("Scrape targets up", "sum(up)", {"x": 8, "y": 0, "w": 4, "h": 4}),
        stat(
            "Scrape targets down",
            "count(up == 0) or vector(0)",
            {"x": 12, "y": 0, "w": 4, "h": 4},
            steps=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
        ),
        stat(
            "Firing alerts",
            'count(ALERTS{alertstate="firing"}) or vector(0)',
            {"x": 16, "y": 0, "w": 8, "h": 4},
            steps=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
        ),
        timeseries(
            "CPU utilisation",
            [target(f"pmims:cpu_utilisation:ratio{{{HOST_FILTER}}}")],
            "percentunit",
            {"x": 0, "y": 4, "w": 8, "h": 8},
            max=1,
            thresholds=pct,
            description="CPU used / CPU available to the host (normalised 0-1)",
        ),
        timeseries(
            "Memory utilisation",
            [target(f"pmims:memory_utilisation:ratio{{{HOST_FILTER}}}")],
            "percentunit",
            {"x": 8, "y": 4, "w": 8, "h": 8},
            max=1,
            thresholds=pct,
            description="Working-set memory / memory limit of the host",
        ),
        timeseries(
            "Disk utilisation",
            [target(f"pmims:disk_utilisation:ratio{{{HOST_FILTER}}}")],
            "percentunit",
            {"x": 16, "y": 4, "w": 8, "h": 8},
            max=1,
            thresholds=pct,
            description="Used / total size of the host data disk",
        ),
        timeseries(
            "Request rate",
            [target(f"pmims:http_requests:rate1m{{{HOST_FILTER}}}")],
            "reqps",
            {"x": 0, "y": 12, "w": 8, "h": 8},
        ),
        timeseries(
            "Error ratio (5xx)",
            [target(f"pmims:http_error_ratio:rate1m{{{HOST_FILTER}}}")],
            "percentunit",
            {"x": 8, "y": 12, "w": 8, "h": 8},
            thresholds=red_amber_green(0.05, 0.2),
        ),
        timeseries(
            "Latency p95",
            [target(f"pmims:http_latency_p95:seconds{{{HOST_FILTER}}}")],
            "s",
            {"x": 16, "y": 12, "w": 8, "h": 8},
        ),
        {
            "type": "logs",
            "title": "Application logs",
            "datasource": LOKI,
            "gridPos": {"x": 0, "y": 20, "w": 24, "h": 9},
            "targets": [
                {"datasource": LOKI, "expr": f'{{role="app", {HOST_FILTER}}}', "refId": "A"}
            ],
            "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending"},
        },
    ]
    return dashboard(
        "pmims-overview", "PMIMS - Infrastructure Overview", panels, ["pmims", "infrastructure"]
    )


def predictions() -> dict:
    """The demo dashboard: risk rises -> predictive alert -> remediation decision."""
    risk_steps = red_amber_green(0.3, 0.5)  # 0.5 = the FailurePredicted alert threshold
    mode_mapping = [
        {"type": "value", "options": {"1": {"text": "DRY-RUN", "color": "blue"}}},
        {"type": "value", "options": {"0": {"text": "LIVE", "color": "orange"}}},
    ]
    panels = [
        stat(
            "Failure risk - next 30 min",
            f'pmims_failure_probability{{failure_type="any", {HOST_FILTER}}}',
            {"x": 0, "y": 0, "w": 10, "h": 5},
            unit="percentunit",
            steps=risk_steps,
        ),
        stat(
            "Predictive alerts firing",
            'count(ALERTS{alertstate="firing", kind="predictive"}) or vector(0)',
            {"x": 10, "y": 0, "w": 5, "h": 5},
            steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}],
        ),
        stat(
            "Reactive alerts firing",
            'count(ALERTS{alertstate="firing", kind="reactive"}) or vector(0)',
            {"x": 15, "y": 0, "w": 5, "h": 5},
            steps=[{"color": "green", "value": None}, {"color": "red", "value": 1}],
        ),
        stat(
            "Remediation mode",
            "pmims_remediation_dry_run",
            {"x": 20, "y": 0, "w": 4, "h": 5},
            mappings=mode_mapping,
            steps=[{"color": "blue", "value": None}],
        ),
        timeseries(
            "Failure risk (P of any failure within 30 min)",
            [target(f'pmims_failure_probability{{failure_type="any", {HOST_FILTER}}}')],
            "percentunit",
            {"x": 0, "y": 5, "w": 12, "h": 9},
            max=1,
            thresholds=risk_steps,
            description="RandomForest output. The FailurePredicted alert fires when this stays "
            ">= 50 % for 2 minutes.",
        ),
        timeseries(
            "Failure probability by type",
            [
                target(
                    f'pmims_failure_probability{{failure_type!="any", {HOST_FILTER}}}',
                    "{{host}} {{failure_type}}",
                )
            ],
            "percentunit",
            {"x": 12, "y": 5, "w": 12, "h": 9},
            max=1,
        ),
        timeseries(
            "Time to exhaustion (hours, capped at 24)",
            [
                target(
                    f"clamp_max(pmims_time_to_exhaustion_hours{{{HOST_FILTER}}}, 24)",
                    "{{host}} {{resource}}",
                )
            ],
            "h",
            {"x": 0, "y": 14, "w": 12, "h": 8},
            thresholds=[{"color": "red", "value": None}, {"color": "green", "value": 1}],
            description="Holt trend forecast: hours until disk/memory reach 95 %. Below 1 h "
            "(red) for 2 minutes = ResourceExhaustionPredicted.",
        ),
        timeseries(
            "Anomaly score",
            [target(f"pmims_anomaly_score{{{HOST_FILTER}}}")],
            "none",
            {"x": 12, "y": 14, "w": 12, "h": 8},
            max=1,
            thresholds=red_amber_green(0.5, 0.8),
            description="IsolationForest per host: 0.5 = boundary of normal behaviour.",
        ),
        timeseries(
            "Firing alerts",
            [
                target(
                    'count by (alertname, host) (ALERTS{alertstate="firing"})',
                    "{{alertname}} {{host}}",
                )
            ],
            "none",
            {"x": 0, "y": 22, "w": 12, "h": 7},
        ),
        timeseries(
            "Remediation decisions",
            [
                target(
                    "sum by (action, outcome) (increase(pmims_remediation_actions_total[5m]))",
                    "{{action}} {{outcome}}",
                )
            ],
            "none",
            {"x": 12, "y": 22, "w": 12, "h": 7},
        ),
        timeseries(
            "Model drift (live data vs training data)",
            [target(f"max by (host) (pmims_ml_drift{{{HOST_FILTER}}})", "{{host}}")],
            "none",
            {"x": 0, "y": 29, "w": 24, "h": 7},
            thresholds=[{"color": "green", "value": None}, {"color": "red", "value": 4}],
            description="Typical deviations between the host's live 35-min median and the "
            "model's training data (worst signal). Above 4 for 30 min = ModelDriftDetected: the "
            "model never saw this host's normal behaviour; FailurePredicted is suppressed.",
        ),
        {
            "type": "logs",
            "title": "Remediation audit log",
            "datasource": LOKI,
            "gridPos": {"x": 0, "y": 36, "w": 24, "h": 9},
            "targets": [
                {
                    "datasource": LOKI,
                    "expr": '{container="pmims-remediation-service"} |= "remediation" | json',
                    "refId": "A",
                }
            ],
            "options": {"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending"},
        },
    ]
    return dashboard(
        "pmims-predictions",
        "PMIMS - Predictions & Remediation",
        panels,
        ["pmims", "ml", "remediation"],
    )


def cliens() -> dict:
    """The real CLIENS website (docs/CLIENS.md): availability, routes, upstreams, AI state.

    Only data while the CLIENS overlay runs (make cliens-up); empty otherwise.
    """
    h = 'host=~"$host"'
    learning = [
        {"type": "value", "options": {"0": {"text": "Learning", "color": "orange"}}},
        {"type": "value", "options": {"1": {"text": "Trained", "color": "green"}}},
    ]
    up_down = [
        {"type": "value", "options": {"0": {"text": "DOWN", "color": "red"}}},
        {"type": "value", "options": {"1": {"text": "UP", "color": "green"}}},
    ]
    green_at_1 = [{"color": "red", "value": None}, {"color": "green", "value": 1}]
    p95_route = "histogram_quantile(0.95, sum by (route, le) " + (
        f"(rate(cls_http_request_duration_seconds_bucket{{{h}}}[5m])))"
    )
    requests = f"sum by (route) (rate(cls_http_requests_total{{{h}}}[5m]))"
    panels = [
        stat("Site (outside check)", f"min by (host) (probe_success{{{h}}})",
             {"x": 0, "y": 0, "w": 4, "h": 4}, mappings=up_down, steps=green_at_1),
        stat("API", f"pmims:app_up{{{h}}}", {"x": 4, "y": 0, "w": 4, "h": 4},
             mappings=up_down, steps=green_at_1),
        stat("AI model on this site", f"pmims_ml_host_trained{{{h}}}",
             {"x": 8, "y": 0, "w": 4, "h": 4}, mappings=learning,
             steps=[{"color": "orange", "value": None}, {"color": "green", "value": 1}]),
        stat("Requests / s", f"pmims:http_requests:rate1m{{{h}}}",
             {"x": 12, "y": 0, "w": 4, "h": 4}, unit="reqps"),
        stat("p95 latency", f"pmims:http_latency_p95:seconds{{{h}}}",
             {"x": 16, "y": 0, "w": 4, "h": 4}, unit="s", steps=red_amber_green(1, 5)),
        stat("Scoring model loaded", f"cls_model_loaded{{{h}}}",
             {"x": 20, "y": 0, "w": 4, "h": 4}, mappings=up_down, steps=green_at_1),
        timeseries("Requests by route (5 min rate)",
                   [target(requests, "{{route}}")],
                   "reqps", {"x": 0, "y": 4, "w": 12, "h": 8},
                   description="Route templates only: no IDs or coordinates are ever labels."),
        timeseries("p95 latency by route",
                   [target(p95_route, "{{route}}")],
                   "s", {"x": 12, "y": 4, "w": 12, "h": 8}),
        timeseries("Upstream calls failing (10 min)",
                   [target(f"cliens:upstream_failure_ratio:rate10m{{{h}}}", "{{upstream}}")],
                   "percentunit", {"x": 0, "y": 12, "w": 12, "h": 8}, max=1,
                   thresholds=red_amber_green(0.2, 0.5),
                   description="Sarvam (voice), Gemini, Earth Engine, map tiles, geocoding."),
        timeseries("Upstream p95 latency",
                   [target("histogram_quantile(0.95, sum by (upstream, le) "
                           f"(rate(cls_upstream_request_duration_seconds_bucket{{{h}}}[10m])))",
                           "{{upstream}}")],
                   "s", {"x": 12, "y": 12, "w": 12, "h": 8}),
        timeseries("Memory per container",
                   [target(f"cliens:container_memory:bytes{{{h}}}", "{{host}} {{service}}")],
                   "bytes", {"x": 0, "y": 20, "w": 12, "h": 8}),
        timeseries("Host CPU / memory / disk (normalised)",
                   [target(f"pmims:cpu_utilisation:ratio{{{h}}}", "{{host}} cpu", "A"),
                    target(f"pmims:memory_utilisation:ratio{{{h}}}", "{{host}} memory", "B"),
                    target(f"pmims:disk_utilisation:ratio{{{h}}}", "{{host}} disk", "C")],
                   "percentunit", {"x": 12, "y": 20, "w": 12, "h": 8}, max=1,
                   thresholds=red_amber_green(0.8, 0.95)),
        timeseries("Failure probability, next 30 min (held back while learning)",
                   [target(f'pmims_failure_probability{{{h}, failure_type="any"}}')],
                   "percentunit", {"x": 0, "y": 28, "w": 12, "h": 8}, max=1,
                   thresholds=red_amber_green(0.3, 0.5)),
        timeseries("Outside check: response time",
                   [target(f"probe_duration_seconds{{{h}}}", "{{instance}}")],
                   "s", {"x": 12, "y": 28, "w": 12, "h": 8}),
    ]  # fmt: skip
    board = dashboard("cliens-website", "CLIENS website (real site)", panels, ["pmims", "cliens"])
    variable = board["templating"]["list"][0]
    query = 'label_values(pmims:app_up{host=~"cliens.*"}, host)'
    variable["query"]["query"] = variable["definition"] = query
    return board


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for board in (overview(), predictions(), cliens()):
        path = OUT_DIR / f"{board['uid']}.json"
        path.write_text(json.dumps(board, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
