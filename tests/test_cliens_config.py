"""Consistency tests for the CLIENS overlay (PMIMS watching the real CLIENS website).

They catch mistakes that would only show up on the live site: a CLIENS host missing one of
the series the ML service reads, an alert whose suggested action disagrees with what the
remediation policy actually does, or the overlay switching on live fixes by default.
"""

from pathlib import Path

import yaml
from ml_service.features import PROM_SERIES
from remediation_service import policy

ROOT = Path(__file__).resolve().parents[1]
CLIENS = ROOT / "monitoring" / "cliens"


def rules(name: str) -> list[dict]:
    doc = yaml.safe_load((CLIENS / "rules" / name).read_text())
    return [rule for group in doc["groups"] for rule in group["rules"]]


def recorded(*names: str) -> set[str]:
    return {r["record"] for name in names for r in rules(name) if "record" in r}


def scrape_jobs(name: str) -> dict[str, dict]:
    doc = yaml.safe_load((CLIENS / "scrape" / name).read_text())
    return {job["job_name"]: job for job in doc["scrape_configs"]}


def test_each_cliens_host_gets_every_series_the_ml_service_reads():
    app = recorded("recording-app.yml")
    for host_file in ("recording-aws.yml", "recording-local.yml"):
        assert set(PROM_SERIES.values()) <= recorded(host_file) | app, host_file


def test_recording_rules_only_read_cliens_jobs():
    # A CLIENS rule must never pick up PMIMS's own targets (job="node", "sample-app", ...).
    for name in ("recording-aws.yml", "recording-local.yml", "recording-app.yml"):
        for rule in rules(name):
            assert 'job="cliens' in rule["expr"] or 'job=~"cliens' in rule["expr"], rule["record"]


def test_every_scrape_job_is_labelled_with_its_cliens_host():
    for name, host in (("aws.yml", "cliens"), ("local.yml", "cliens-local")):
        for job_name, job in scrape_jobs(name).items():
            assert job_name.startswith("cliens"), job_name
            for static in job.get("static_configs", []):
                assert static["labels"]["host"] == host, job_name


def test_alert_suggested_actions_match_the_remediation_policy():
    for alert in rules("alerts.yml"):
        labels = {"alertname": alert["alert"], **alert["labels"]}
        action = policy.choose_action(labels)
        assert action in policy.ALLOWLIST
        assert alert["annotations"]["suggested_action"].startswith(action), alert["alert"]
        for field in ("summary", "reason", "confidence"):
            assert alert["annotations"][field], (alert["alert"], field)


def test_only_a_down_web_server_triggers_an_automatic_fix():
    automatic = {
        alert["alert"]
        for alert in rules("alerts.yml")
        if policy.choose_action({"alertname": alert["alert"], **alert["labels"]}) != "notify_only"
    }
    assert automatic == {"CliensSiteDown"}


def test_the_overlay_keeps_the_live_site_in_dry_run_by_default():
    compose = yaml.safe_load((ROOT / "docker-compose.cliens.yml").read_text())
    env = compose["services"]["remediation-service"]["environment"]
    assert env["FORCE_DRY_RUN_HOSTS"] == "${CLIENS_FORCE_DRY_RUN_HOSTS-cliens}"
    assert env["LIVE_HOSTS"] == "${CLIENS_LIVE_HOSTS-}"  # nobody is live unless .env says so
    assert "cliens=cliens-ssm" in env["HOST_EXECUTORS"]
    # The tunnel and the prober publish no port on this PC.
    for service in ("cliens-tunnel", "cliens-blackbox"):
        assert "ports" not in compose["services"][service]


def test_cliens_dashboard_only_uses_series_that_exist():
    import json
    import re

    board = json.loads((ROOT / "monitoring/grafana/dashboards/cliens-website.json").read_text())
    exprs = " ".join(t["expr"] for p in board["panels"] for t in p.get("targets", []))
    recorded_here = recorded("recording-aws.yml", "recording-local.yml", "recording-app.yml")
    for series in set(re.findall(r"\bcliens:[a-z_:0-9]+", exprs)):
        assert series in recorded_here, series
    # Raw CLIENS metrics come from the API's /metrics (Cliens-main/backend/app/core/metrics.py).
    raw = set(re.findall(r"\bcls_[a-z_]+", exprs))
    assert raw <= {
        "cls_model_loaded", "cls_http_requests_total", "cls_http_request_duration_seconds_bucket",
        "cls_upstream_request_duration_seconds_bucket",
    }  # fmt: skip
