"""Consistency tests for watching the CLIENS website (the live site + its test copy).

They catch mistakes that would only show up on the live site: a CLIENS host missing one of
the series the ML service reads, a scrape job without its host label, an alert whose suggested
action disagrees with what the remediation policy actually does, or live fixes being switched
on by default.
"""

import json
import re
from pathlib import Path

import yaml
from ml_service.features import PROM_SERIES
from remediation_service import policy

ROOT = Path(__file__).resolve().parents[1]
PROM = ROOT / "monitoring" / "prometheus"
HOST_RULES = {"cliens": "recording-live.yml", "cliens-local": "recording-copy.yml"}


def rules(name: str) -> list[dict]:
    doc = yaml.safe_load((PROM / "rules" / name).read_text())
    return [rule for group in doc["groups"] for rule in group["rules"]]


def recorded(*names: str) -> set[str]:
    return {r["record"] for name in names for r in rules(name) if "record" in r}


def scrape_jobs() -> dict[str, dict]:
    doc = yaml.safe_load((PROM / "prometheus.yml").read_text())
    return {job["job_name"]: job for job in doc["scrape_configs"]}


def compose() -> dict:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text())


def test_each_cliens_host_gets_every_series_the_ml_service_reads():
    api = recorded("recording-api.yml")
    for host, name in HOST_RULES.items():
        assert set(PROM_SERIES.values()) <= recorded(name) | api, host


def test_recording_rules_only_read_cliens_jobs():
    for name in (*HOST_RULES.values(), "recording-api.yml"):
        for rule in rules(name):
            assert 'job="cliens' in rule["expr"] or 'job=~"cliens' in rule["expr"], rule["record"]


def test_every_scrape_job_is_labelled_with_its_cliens_host():
    jobs = {n: j for n, j in scrape_jobs().items() if n.startswith("cliens")}
    assert set(jobs) == {
        "cliens-node", "cliens-containers", "cliens-api", "cliens-probe",
        "cliens-local-node", "cliens-local-containers", "cliens-local-api", "cliens-local-probe",
    }  # fmt: skip
    for name, job in jobs.items():
        host = "cliens-local" if name.startswith("cliens-local") else "cliens"
        for static in job.get("static_configs", []):
            assert static["labels"]["host"] == host, name
    # The live site's outside check gets its URL (and host label) from CLIENS's Terraform
    # output, written by `make up`.
    files = jobs["cliens-probe"]["file_sd_configs"][0]["files"]
    assert files == ["/etc/prometheus/targets/live-probe.json"]
    makefile = (ROOT / "Makefile").read_text()
    assert '"labels": {"host": "cliens"}' in makefile and "live-probe.json" in makefile


def test_only_the_cliens_hosts_and_the_platform_are_scraped():
    platform = {"prometheus", "ml-service", "remediation-service", "alertmanager", "loki"}
    assert {n for n in scrape_jobs() if not n.startswith("cliens")} == platform


def test_alert_suggested_actions_match_the_remediation_policy():
    for alert in rules("cliens-alerts.yml"):
        labels = {"alertname": alert["alert"], **alert["labels"]}
        action = policy.choose_action(labels)
        assert action in policy.ALLOWLIST
        assert alert["annotations"]["suggested_action"].startswith(action), alert["alert"]
        for field in ("summary", "reason", "confidence"):
            assert alert["annotations"][field], (alert["alert"], field)


def test_only_a_down_web_server_triggers_an_automatic_fix():
    automatic = {
        alert["alert"]
        for alert in rules("cliens-alerts.yml")
        if policy.choose_action({"alertname": alert["alert"], **alert["labels"]}) != "notify_only"
    }
    assert automatic == {"CliensSiteDown"}


def test_the_live_site_stays_in_dry_run_by_default():
    services = compose()["services"]
    env = services["remediation-service"]["environment"]
    assert env["DRY_RUN"] == "${DRY_RUN:-true}"
    assert env["FORCE_DRY_RUN_HOSTS"] == "${CLIENS_FORCE_DRY_RUN_HOSTS-cliens}"
    assert env["LIVE_HOSTS"] == "${CLIENS_LIVE_HOSTS-}"  # nobody is live unless .env says so
    assert env["HOST_EXECUTORS"] == "cliens=cliens-ssm,cliens-local=cliens-local-docker"
    assert env["KNOWN_HOSTS"] == "cliens,cliens-local"
    # The tunnel and the prober publish no port on this PC.
    for service in ("cliens-tunnel", "cliens-blackbox"):
        assert "ports" not in services[service]


def test_config_is_mounted_as_directories():
    """Single-file bind mounts break after a Docker Desktop restart ("not a directory"), which
    once left the live site unwatched (docs/CLIENS.md); every config mount is a directory."""
    for name, service in compose()["services"].items():
        for volume in service.get("volumes", []):
            source = volume.split(":")[0] if isinstance(volume, str) else volume.get("source", "")
            if source.startswith("./") and source != "./":
                path = ROOT / source
                assert not path.is_file(), f"{name} mounts the single file {source}"


def test_no_lab_service_is_left():
    services = set(compose()["services"])
    assert not {s for s in services if s.startswith(("target", "sample", "loadgen", "cadvisor"))}
    assert {"cliens-tunnel", "cliens-blackbox", "prometheus", "ml-service"} <= services


def test_cliens_dashboard_only_uses_series_that_exist():
    board = json.loads((ROOT / "monitoring/grafana/dashboards/cliens-website.json").read_text())
    exprs = " ".join(t["expr"] for p in board["panels"] for t in p.get("targets", []))
    recorded_here = recorded(*HOST_RULES.values(), "recording-api.yml")
    for series in set(re.findall(r"\bcliens:[a-z_:0-9]+", exprs)):
        assert series in recorded_here, series
    # Raw CLIENS metrics come from the API's /metrics (Cliens-main/backend/app/core/metrics.py).
    raw = set(re.findall(r"\bcls_[a-z_]+", exprs))
    assert raw <= {
        "cls_model_loaded", "cls_http_requests_total", "cls_http_request_duration_seconds_bucket",
        "cls_upstream_request_duration_seconds_bucket",
    }  # fmt: skip
