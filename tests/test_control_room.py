"""Tests for the Control Room: status rules, the plain-English feed, demo safety, the API."""

import json
import signal
from pathlib import Path

import pytest
from control_room import demo, story
from control_room.demo import DemoError, DemoRunner

HEALTHY = {"cpu": 0.1, "memory": 0.15, "disk": 0.01, "app_up": 1, "risk": 0.1}


def alert(name="FailurePredicted", host="target-1", kind="predictive", state="firing", **extra):
    return {
        "alertname": name,
        "host": host,
        "kind": kind,
        "state": state,
        "failure_type": extra.pop("failure_type", "disk_fill"),
        "summary": extra.pop("summary", ""),
        **extra,
    }


# ---------------------------------------------------------------- status of a server card
def test_host_status_rules():
    assert story.host_status({}, [])[0] == "unknown"
    assert story.host_status(HEALTHY, []) == ("healthy", "Everything looks normal")
    assert story.host_status({**HEALTHY, "risk": 0.6}, [])[0] == "at_risk"
    assert story.host_status({**HEALTHY, "tte_disk_min": 20}, [])[0] == "at_risk"
    status, reason = story.host_status(HEALTHY, [alert()])
    assert status == "at_risk" and "a full disk" in reason
    assert story.host_status({**HEALTHY, "disk": 0.97}, [alert()])[0] == "failing"
    assert story.host_status({**HEALTHY, "app_up": 0}, [])[0] == "failing"
    # a pending predictive alert is not yet a warning
    assert story.host_status(HEALTHY, [alert(state="pending")])[0] == "healthy"


def test_alert_and_action_sentences_are_plain_english():
    text = story.describe_alert(alert(confidence="89%"), True)["text"]
    assert text == "AI predicts a full disk on Server 1 within 30 minutes (89% sure)"
    exhaust = alert("ResourceExhaustionPredicted", resource="disk", predicted_time="in 12m 0s")
    assert story.describe_alert(exhaust, True)["text"] == "Server 1: disk will be full in 12m 0s"
    assert story.describe_alert(alert(), False)["text"] == "Server 1: the AI warning has ended"
    done = {"host": "target-2", "action": "clean_old_logs", "outcome": "success"}
    assert story.describe_action(done)["text"].startswith("Auto-fix on Server 2: deleted old log")
    dry = story.describe_action({**done, "outcome": "dry_run"})["text"]
    assert "would have deleted" in dry and "nothing changed" in dry


# ---------------------------------------------------------------- the feed tells each change once
def hosts(status="healthy", reason="ok"):
    return {"target-1": {"status": status, "reason": reason}}


def texts(log):
    return [e["text"] for e in log.events]


def test_feed_story_prevented_by_auto_fix():
    log = story.EventLog()
    log.update(hosts(), [], [], now=0)  # first snapshot: nothing to report
    assert texts(log) == []
    log.update(hosts("at_risk"), [alert(confidence="90%")], [], now=10)
    log.update(hosts("at_risk"), [alert(confidence="90%")], [], now=13)  # no duplicate
    fix = {"ts": 15, "host": "target-1", "action": "clean_old_logs", "outcome": "success"}
    log.update(hosts("at_risk"), [alert()], [fix], now=16)
    log.update(hosts(), [], [fix], now=20)  # alert cleared, healthy again...
    log.update(hosts(), [], [fix], now=50)  # ...but not long enough yet
    assert not any("safe again" in t for t in texts(log))
    log.update(hosts(), [], [fix], now=81)
    feed = texts(log)
    assert feed[0] == "Server 1 is safe again - the auto-fix PREVENTED the failure"
    assert sum("AI predicts" in t for t in feed) == 1
    assert any("deleted old log files" in t for t in feed)
    assert any("the AI warning has ended" in t for t in feed)


def test_feed_story_failure_and_recovery_is_told_honestly():
    log = story.EventLog()
    log.update(hosts(), [], [], now=0)
    log.update(hosts("failing", "The disk is full"), [], [], now=10)
    log.update(hosts(), [], [], now=20)
    log.update(hosts(), [], [], now=90)
    feed = texts(log)
    assert feed[-1] == "Server 1 has FAILED: the disk is full"
    assert feed[0] == "Server 1 has recovered and is healthy again"  # not "prevented"


def test_feed_hides_bookkeeping_and_old_history():
    log = story.EventLog()
    now = 100_000
    fix = {"host": "target-1", "action": "clean_old_logs", "outcome": "success"}
    records = [
        {**fix, "ts": now - 7 * 3600},  # older than the feed's history window
        {**fix, "ts": now - 60},
        {**fix, "ts": now - 30, "outcome": "skipped", "status": "resolved", "reason": "resolved"},
    ]
    log.update(hosts(), [], records, now)
    assert texts(log) == ["Auto-fix on Server 1: deleted old log files to free disk space - done"]


def test_pipeline_stage():
    h = {"target-1": {"status": "healthy", "risk": 0.1}}
    assert story.pipeline_stage(h, [], [], now=100) == 2
    assert story.pipeline_stage({"target-1": {"status": "at_risk", "risk": 0.7}}, [], [], 100) == 3
    assert story.pipeline_stage(h, [alert()], [], now=100) == 4
    assert story.pipeline_stage(h, [alert()], [{"ts": 90}], now=100) == 5
    assert story.pipeline_stage(h, [], [{"ts": 0}], now=1000) == 2  # old fixes do not count


# ---------------------------------------------------------------- demo safety
class FakeProc:
    def __init__(self):
        self.returncode, self.signals = None, []

    def poll(self):
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)


def runner(tmp_path, enabled=True):
    calls = []

    def popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return FakeProc()

    return DemoRunner(tmp_path, enabled, ramp_minutes=10, popen=popen, clock=lambda: 1000.0), calls


def test_demo_only_fixed_scenarios_one_at_a_time(tmp_path):
    r, calls = runner(tmp_path)
    with pytest.raises(DemoError):
        r.start("rm -rf /", "target-1")
    with pytest.raises(DemoError):
        r.start("disk_fill", "some-other-host")
    status = r.start("disk_fill", "target-2")
    assert status["running"] and status["title"] == "Fill the disk"
    cmd = calls[0][0]
    assert cmd[:3] == ["python3", "-u", "chaos/run.py"]
    assert cmd[cmd.index("--labels") + 1] == "data/labels/demo_events.jsonl"  # kept out of training
    assert calls[0][1]["cwd"] == tmp_path
    with pytest.raises(DemoError, match="already running"):
        r.start("cpu_spike", "target-1")
    assert r.stop() and r.proc.signals == [signal.SIGTERM]
    r.proc.returncode = 0
    assert not r.status()["running"] and r.status()["stopped_by_user"]


def test_demo_disabled_outside_the_lab(tmp_path):
    r, calls = runner(tmp_path, enabled=False)
    with pytest.raises(DemoError, match="switched off"):
        r.start("disk_fill", "target-1")
    assert calls == [] and r.stop() is False
    assert set(demo.SCENARIOS) == {"disk_fill", "memory_leak", "cpu_spike", "service_crash"}


# ---------------------------------------------------------------- API + page
def test_api_serves_page_results_and_rejects_bad_demo(monkeypatch):
    from control_room import main
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "background_loop", _no_loop)
    with TestClient(main.app) as client:
        page = client.get("/")
        assert page.status_code == 200 and "PMIMS Control Room" in page.text
        assert client.get("/static/app.js").status_code == 200
        results = client.get("/api/results").json()
        assert results["headline"]["predicted"] == "12 / 12"
        assert client.get("/api/state").json() == {"ready": False}
        bad = client.post("/api/demo", json={"scenario": "disk_fill", "target": "target-1"})
        assert bad.status_code == 409  # DEMO_ENABLED is not set in tests


async def _no_loop():
    return None


def test_results_numbers_match_the_results_document():
    """Every headline number on the page must appear in docs/RESULTS.md."""
    root = Path(__file__).resolve().parents[1]
    results = json.loads((root / "services/control-room/control_room/results.json").read_text())
    doc = (root / "docs/RESULTS.md").read_text(encoding="utf-8")
    assert "12 / 12" in doc and str(results["headline"]["lead_min"]) in doc
    for row in results["lead_by_failure"]["rows"]:
        assert f"+{row['ai_min']}" in doc
    for test in results["tests"]:
        minutes = test["result"].split()[1]
        assert f"{minutes} min" in doc


def test_host_metrics_hides_far_forecasts():
    from control_room import main

    values = {k: {} for k in main.QUERIES}
    values["tte_disk_h"] = {"target-1": 0.2}
    values["tte_memory_h"] = {"target-1": 168.0}
    m = main.host_metrics(values, "target-1", {"most_likely_failure": "disk_fill"})
    assert m["tte_disk_min"] == 12.0 and m["tte_memory_min"] is None
    assert m["likely_text"] == "a full disk"
