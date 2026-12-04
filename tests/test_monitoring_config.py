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
    cfg = yaml.safe_load((MON / "prometheus" / "prometheus.yml").read_text())
    for job in cfg["scrape_configs"]:
        if job["job_name"].startswith("cliens"):  # the watched hosts (the rest is the platform)
            for sc in job.get("static_configs", []):
                assert "host" in sc.get("labels", {}), job["job_name"]


def test_alert_rules_have_required_annotations():
    for path in (MON / "prometheus" / "rules").rglob("*.yml"):
        for group in yaml.safe_load(path.read_text())["groups"]:
            for rule in group["rules"]:
                if "alert" in rule:
                    assert "for" in rule, rule["alert"]  # never fire on a single evaluation
                    for key in ("summary", "reason", "suggested_action"):
                        assert key in rule["annotations"], (rule["alert"], key)


def exported_metric_names() -> set[str]:
    """pmims_* metric names declared by the Python services (Gauge/Counter definitions)."""
    names = set()
    for path in (ROOT / "services").rglob("*.py"):
        names |= set(re.findall(r'(?:Gauge|Counter)\(\s*"(pmims_[a-z0-9_]+)"', path.read_text()))
    return names


def test_every_pmims_metric_used_by_rules_and_dashboards_is_exported():
    exported = exported_metric_names()
    exprs = [
        tgt["expr"]
        for board in dashboards()
        for panel in board["panels"]
        for tgt in panel.get("targets", [])
    ]
    for path in (MON / "prometheus" / "rules").rglob("*.yml"):
        for group in yaml.safe_load(path.read_text())["groups"]:
            exprs += [r["expr"] for r in group["rules"]]
    for expr in exprs:
        for name in re.findall(r"\b(pmims_[a-z0-9_]+)", expr):
            base = re.sub(r"_total$", "", name)
            assert name in exported or base in exported, f"{name} is not exported by a service"


def test_alertmanager_render_only_configured_channels_and_no_inline_secrets(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import render_alertmanager

    config, secrets = render_alertmanager.render({}, "http://r/webhook")
    parsed = yaml.safe_load(config)
    assert [r["name"] for r in parsed["receivers"]] == ["remediation", "notify"]
    assert parsed["route"]["routes"][0]["receiver"] == "remediation"
    assert secrets == {}
    # drift suppresses the classifier's alert on that host (not the forecast's)
    drift_rule = next(r for r in parsed["inhibit_rules"] if "ModelDriftDetected" in str(r))
    assert drift_rule["target_matchers"] == ['alertname="FailurePredicted"']
    assert drift_rule["equal"] == ["host"]

    env = {"SLACK_WEBHOOK_URL": "https://hooks.example/SECRET", "TELEGRAM_BOT_TOKEN": "1:SECRET"}
    env["TELEGRAM_CHAT_ID"] = "42"
    config, secrets = render_alertmanager.render(env, "http://r/webhook")
    assert "SECRET" not in config  # secrets are referenced by file, never inlined
    assert set(secrets) == {"slack_webhook_url", "telegram_bot_token"}
    notify = yaml.safe_load(config)["receivers"][1]
    assert notify["telegram_configs"][0]["chat_id"] == 42
