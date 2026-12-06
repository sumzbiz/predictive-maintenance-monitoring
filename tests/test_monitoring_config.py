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

import pytest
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
    assert [r["name"] for r in parsed["receivers"]] == ["heartbeat", "remediation", "notify"]
    assert parsed["route"]["routes"][1]["receiver"] == "remediation"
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
    notify = yaml.safe_load(config)["receivers"][2]
    assert notify["telegram_configs"][0]["chat_id"] == 42


def test_dead_mans_switch_goes_only_to_the_heartbeat_and_its_url_stays_secret():
    sys.path.insert(0, str(ROOT / "scripts"))
    import render_alertmanager

    # without HEARTBEAT_URL the Watchdog is still routed away from everything else
    parsed = yaml.safe_load(render_alertmanager.render({}, "http://r/webhook")[0])
    first = parsed["route"]["routes"][0]
    assert first["receiver"] == "heartbeat" and first["matchers"] == ['alertname="Watchdog"']
    assert first["continue"] is False  # never reaches the remediation service or Slack
    assert parsed["receivers"][0] == {"name": "heartbeat"}  # a null receiver

    env = {"HEARTBEAT_URL": "https://hc-ping.example/SECRET-UUID"}
    config, secrets = render_alertmanager.render(env, "http://r/webhook")
    assert "SECRET" not in config
    assert secrets == {"heartbeat_url": env["HEARTBEAT_URL"]}
    parsed = yaml.safe_load(config)
    hook = parsed["receivers"][0]["webhook_configs"][0]
    assert hook["url_file"].endswith("/secrets/heartbeat_url")
    assert parsed["route"]["routes"][0]["repeat_interval"] == "1m"  # a ping every minute
    with pytest.raises(SystemExit):
        render_alertmanager.render({"HEARTBEAT_URL": "http://plain.example"}, "http://r/webhook")

    rule = yaml.safe_load((ROOT / "monitoring/prometheus/rules/watchdog.yml").read_text())
    assert rule["groups"][0]["rules"][0]["expr"] == "vector(1)"


def test_alertmanager_slack_uses_the_pmims_app_when_its_token_is_set():
    sys.path.insert(0, str(ROOT / "scripts"))
    import render_alertmanager

    env = {
        "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/OLD/OLD/SECRET1",
        "SLACK_BOT_TOKEN": "xoxb-SECRET2",
        "SLACK_CHANNEL_ID": "C0ABC12345",
    }
    config, secrets = render_alertmanager.render(env, "http://r/webhook")
    assert "SECRET" not in config
    assert secrets == {"slack_bot_token": "xoxb-SECRET2"}  # the bot wins over the old webhook
    notify = next(r for r in yaml.safe_load(config)["receivers"] if r["name"] == "notify")
    slack = notify["slack_configs"][0]
    assert slack["api_url"] == "https://slack.com/api/chat.postMessage"
    assert slack["channel"] == "C0ABC12345"
    assert slack["http_config"]["authorization"]["credentials_file"].endswith("/slack_bot_token")
    with pytest.raises(SystemExit):  # a name like #alerts would silently go nowhere
        render_alertmanager.render({**env, "SLACK_CHANNEL_ID": "#alerts"}, "http://r/webhook")
