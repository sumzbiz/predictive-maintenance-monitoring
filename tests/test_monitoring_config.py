"""Consistency tests for the monitoring configuration.

These catch the classic mistakes that only show up at runtime: a dashboard querying a series
that no rule records, a dashboard file that is stale vs. its generator, a scrape job without
a host label, etc. (promtool/amtool syntax checks run separately via `make validate-config`.)
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MON = ROOT / "monitoring"


def recorded_series() -> set[str]:
    names = set()
    for path in (MON / "prometheus" / "rules").rglob("*.yml"):
        for group in yaml.safe_load(path.read_text())["groups"]:
            names |= {r["record"] for r in group["rules"] if "record" in r}
    return names


def dashboards() -> list[dict]:
    return [json.loads(p.read_text()) for p in (MON / "grafana" / "dashboards").glob("*.json")]


def test_every_pmims_series_used_by_dashboards_is_recorded():
    recorded = recorded_series()
    for board in dashboards():
        for panel in board["panels"]:
            for tgt in panel.get("targets", []):
                for name in re.findall(r"pmims:[a-z0-9_:]+", tgt["expr"]):
                    assert name in recorded, f"{board['uid']}/{panel['title']} uses {name}"


def test_dashboards_are_up_to_date_with_generator(tmp_path):
    before = {p.name: p.read_text() for p in (MON / "grafana" / "dashboards").glob("*.json")}
    subprocess.run(  # noqa: S603 - runs our own generator script
        [sys.executable, str(MON / "grafana" / "build_dashboards.py")],
        check=True,
        capture_output=True,
    )
    after = {p.name: p.read_text() for p in (MON / "grafana" / "dashboards").glob("*.json")}
    assert before == after, "dashboards JSON is stale: run monitoring/grafana/build_dashboards.py"


def test_target_scrape_jobs_have_host_label():
    cfg = yaml.safe_load((MON / "prometheus" / "prometheus.local.yml").read_text())
    for job in cfg["scrape_configs"]:
        if job["job_name"] in {"sample-app", "node"}:
            for sc in job["static_configs"]:
                assert "host" in sc.get("labels", {}), job["job_name"]


def test_alert_rules_have_required_annotations():
    for path in (MON / "prometheus" / "rules").rglob("*.yml"):
        for group in yaml.safe_load(path.read_text())["groups"]:
            for rule in group["rules"]:
                if "alert" in rule:
                    assert "for" in rule, rule["alert"]  # never fire on a single evaluation
                    for key in ("summary", "reason", "suggested_action"):
                        assert key in rule["annotations"], (rule["alert"], key)
