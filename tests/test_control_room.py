"""Tests for the Control Room: status rules, the plain-English feed, demo safety, the API."""

import json
import re
import signal
import subprocess
from pathlib import Path

import pytest
import run as chaos
from control_room import demo, incident, model_card, story
from control_room.demo import DemoError, DemoRunner

HEALTHY = {"cpu": 0.1, "memory": 0.15, "disk": 0.01, "app_up": 1, "risk": 0.1}


def alert(name="FailurePredicted", host="cliens-local", kind="predictive", state="firing", **extra):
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
    assert text == "AI predicts a full disk on CLIENS test copy within 30 minutes (89% sure)"
    exhaust = alert("ResourceExhaustionPredicted", resource="disk", predicted_time="in 12m 0s")
    assert (
        story.describe_alert(exhaust, True)["text"]
        == "CLIENS test copy: disk will be full in 12m 0s"
    )
    assert (
        story.describe_alert(alert(), False)["text"] == "CLIENS test copy: the AI warning has ended"
    )
    done = {"host": "cliens", "action": "clean_old_logs", "outcome": "success"}
    assert story.describe_action(done)["text"].startswith(
        "Auto-fix on CLIENS website: freed disk space"
    )
    dry = story.describe_action({**done, "outcome": "dry_run"})["text"]
    assert "would have freed" in dry and "nothing changed" in dry
    # An alert about PMIMS itself has no host: name the part, never "unknown".
    platform = {"host": "unknown", "alertname": "TargetDown", "outcome": "skipped",
                "summary": "ml-service on ml-service:8000 is down"}  # fmt: skip
    assert story.describe_action(platform)["text"] == (
        "PMIMS: ml-service on ml-service:8000 is down - the team is notified"
    )


# ---------------------------------------------------------------- the feed tells each change once
def hosts(status="healthy", reason="ok"):
    return {"cliens-local": {"status": status, "reason": reason}}


def texts(log):
    return [e["text"] for e in log.events]


def test_feed_story_prevented_by_auto_fix():
    log = story.EventLog()
    log.update(hosts(), [], [], now=0)  # first snapshot: nothing to report
    assert texts(log) == []
    log.update(hosts("at_risk"), [alert(confidence="90%")], [], now=10)
    log.update(hosts("at_risk"), [alert(confidence="90%")], [], now=13)  # no duplicate
    fix = {"ts": 15, "host": "cliens-local", "action": "clean_old_logs", "outcome": "success"}
    log.update(hosts("at_risk"), [alert()], [fix], now=16)
    log.update(hosts(), [], [fix], now=20)  # alert cleared, healthy again...
    log.update(hosts(), [], [fix], now=50)  # ...but not long enough yet
    assert not any("safe again" in t for t in texts(log))
    log.update(hosts(), [], [fix], now=81)
    feed = texts(log)
    assert feed[0] == "CLIENS test copy is safe again - the auto-fix PREVENTED the failure"
    assert sum("AI predicts" in t for t in feed) == 1
    assert any("freed disk space" in t for t in feed)
    assert any("the AI warning has ended" in t for t in feed)


def test_feed_story_failure_and_recovery_is_told_honestly():
    log = story.EventLog()
    log.update(hosts(), [], [], now=0)
    log.update(hosts("failing", "The disk is full"), [], [], now=10)
    log.update(hosts(), [], [], now=20)
    log.update(hosts(), [], [], now=90)
    feed = texts(log)
    assert feed[-1] == "CLIENS test copy has FAILED: the disk is full"
    assert feed[0] == "CLIENS test copy has recovered and is healthy again"  # not "prevented"


def test_feed_ignores_risk_blips_without_an_alert():
    log = story.EventLog()
    log.update(hosts(), [], [], now=0)
    log.update(hosts("at_risk", "Risk is rising"), [], [], now=10)  # risk > 50 %, no alert yet
    log.update(hosts(), [], [], now=20)
    log.update(hosts(), [], [], now=200)
    assert texts(log) == []  # nothing worth telling a viewer


def test_feed_hides_bookkeeping_and_old_history():
    log = story.EventLog()
    now = 100_000
    fix = {"host": "cliens-local", "action": "clean_old_logs", "outcome": "success"}
    records = [
        {**fix, "ts": now - 7 * 3600},  # older than the feed's history window
        {**fix, "ts": now - 60},
        {**fix, "ts": now - 30, "outcome": "skipped", "status": "resolved", "reason": "resolved"},
    ]
    log.update(hosts(), [], records, now)
    assert texts(log) == [
        "Auto-fix on CLIENS test copy: freed disk space (unused images, oversized logs) - done"
    ]


def test_pipeline_stage():
    h = {"cliens-local": {"status": "healthy", "risk": 0.1}}
    assert story.pipeline_stage(h, [], [], now=100) == 2
    assert (
        story.pipeline_stage({"cliens-local": {"status": "at_risk", "risk": 0.7}}, [], [], 100) == 3
    )
    assert story.pipeline_stage(h, [alert()], [], now=100) == 4
    assert story.pipeline_stage(h, [alert()], [{"ts": 90}], now=100) == 5
    assert story.pipeline_stage(h, [], [{"ts": 0}], now=1000) == 2  # old fixes do not count


# ---------------------------------------------------------------- latest incident
def write_events(path, *events):
    path.write_text("".join(json.dumps(e) + "\n" for e in events) + "{broken line\n")


def test_incident_reads_label_files_and_picks_the_newest(tmp_path):
    base = {"scenario": "disk_fill", "host": "cliens-local"}
    write_events(
        tmp_path / "e2e_events.jsonl",
        {**base, "event": "start", "episode_id": "a", "ts": 100, "ramp_seconds": 900},
        {**base, "event": "stop", "episode_id": "a", "ts": 1000, "failure_reached": False},
    )
    write_events(
        tmp_path / "demo_events.jsonl",
        {**base, "event": "start", "episode_id": "b", "ts": 5000, "ramp_seconds": 600},
    )
    episodes = incident.read_episodes(tmp_path)
    newest = incident.latest(episodes)
    assert newest["episode_id"] == "b" and newest["source"] == "the test console"
    old = next(e for e in episodes if e["episode_id"] == "a")
    assert old["source"] == "an end-to-end test" and old["failure_reached"] is False


EP = {"episode_id": "e", "scenario": "disk_fill", "host": "cliens-local", "start": 1000.0}


def test_incident_prevented_only_with_a_real_fix():
    ep = {**EP, "stop": 2350.0, "recovered": 2351.0}
    fix = {"ts": 1234, "host": "cliens-local", "outcome": "success", "status": "firing"}
    s = incident.summarise(ep, warned_at=1202.0, actions=[fix], now=3000)
    assert s["outcome"] == "prevented" and s["headline"] == "Failure prevented"
    assert "3.4 minutes after the problem began" in s["detail"]
    assert "32 seconds later" in s["detail"] and "the disk never got full" in s["detail"]
    assert [m["key"] for m in s["milestones"]] == ["start", "warning", "fix", "end"]
    # the same run in safe test mode: no claim of prevention
    dry = incident.summarise(ep, 1202.0, [{**fix, "outcome": "dry_run"}], now=3000)
    assert dry["outcome"] == "no_failure" and "test mode" in dry["milestones"][2]["label"]


def test_incident_failure_outcomes_and_running():
    failed = {**EP, "failure": 1900.0, "recovered": 2000.0}
    s = incident.summarise(failed, warned_at=1180.0, actions=[], now=3000)
    assert s["outcome"] == "failed_warned" and "12.0 minutes before the failure" in s["detail"]
    assert s["lead_s"] == 720 and s["classic"] == "The old-style alarm never rang."
    rang = incident.summarise(failed, 1180.0, [], now=3000, classic_at=1960.0)
    assert rang["classic"] == "The old-style alarm rang only 60 seconds after the failure."
    assert "classic" in [m["key"] for m in rang["milestones"]]
    late = incident.summarise(failed, warned_at=2100.0, actions=[], now=3000)  # after: not early
    assert late["outcome"] == "failed" and all(m["key"] != "warning" for m in late["milestones"])
    assert incident.summarise(EP, None, [], now=1300)["outcome"] == "running"
    warned_running = incident.summarise(EP, 1200.0, [], now=1300)["detail"]
    assert warned_running.endswith("still building up.") and "should warn" not in warned_running
    assert incident.summarise(EP, None, [], now=1000 + 3 * 3600)["outcome"] == "unknown"


def test_incident_sudden_failure_repaired_automatically():
    ep = {**EP, "scenario": "web_down", "failure": 1100.0, "stop": 1190.0, "recovered": 1200.0}
    fix = {"ts": 1160, "host": "cliens-local", "outcome": "success", "status": "firing"}
    s = incident.summarise(ep, warned_at=None, actions=[fix], now=3000)
    assert s["outcome"] == "failed_fixed"
    assert s["headline"] == "Sudden failure, repaired automatically"
    assert "60 seconds after the failure" in s["detail"] and "Down for" in s["detail"]
    dry = incident.summarise(ep, None, [{**fix, "outcome": "dry_run"}], now=3000)
    assert dry["outcome"] == "failed"  # test mode: no claim of a repair


def test_recent_fix_for_the_server_card():
    from control_room import main

    acts = [
        {"ts": 900, "host": "cliens-local", "action": "clean_old_logs", "outcome": "success"},
        {"ts": 950, "host": "cliens-local", "action": "x", "outcome": "skipped"},
        {
            "ts": 960,
            "host": "cliens-local",
            "action": "x",
            "outcome": "success",
            "status": "resolved",
        },
    ]
    fix = main.recent_fix(acts, "cliens-local", now=1000)
    assert fix["live"] and fix["text"].startswith("freed disk space")
    assert main.recent_fix(acts, "cliens-local", now=900 + 901) is None  # older than 15 min
    assert main.recent_fix(acts, "cliens", now=1000) is None


# ---------------------------------------------------------------- inside the AI
def test_model_card_reads_the_report_of_the_running_model(tmp_path):
    folder = tmp_path / "20261130-182045"
    folder.mkdir()
    metrics = {"ml_episodes": 8.0, "ml_detection_rate": 1.0, "normal_hours": 2.46, "f1": 0.96,
               "ml_lead_time_median_min": 13.35, "type_accuracy": 0.965}  # fmt: skip
    (folder / "metrics.json").write_text(json.dumps(metrics))
    (folder / "feature_importances.csv").write_text(
        "feature,importance\ndisk_slope_5m,0.05\nmemory,0.10\nmemory_drop_15m,0.02\n"
    )
    card = model_card.build("20261130-182045", tmp_path)
    assert card["trained"] == "30 Nov 2026, 18:20 UTC"
    assert [f["value"] for f in card["facts"]][:3] == ["8 failures", "8 / 8", "13.3 min"]
    assert card["features"][0] == {"name": "memory", "plain": "Memory use right now", "weight": 1.0}
    assert card["features"][1]["plain"] == "How fast the disk use is changing, last 5 minutes"
    assert model_card.plain_feature("memory_drop_15m").startswith("How far the memory use")
    # a CLIENS model keeps its report in "<version>-cliens" (scripts/cliens_train.py)
    folder.rename(tmp_path / "20261202-020451-cliens")
    cliens = model_card.build("20261202-020451", tmp_path)
    assert cliens["trained"] == "02 Dec 2026, 02:04 UTC"
    assert cliens["source"].startswith("data/eval/20261202-020451-cliens/")
    # only real report folders: no paths, no missing reports
    assert model_card.build("../secrets", tmp_path) is None
    assert model_card.build("20990101-000000", tmp_path) is None
    assert model_card.build(None, tmp_path) is None


# ---------------------------------------------------------------- demo safety
class FakeProc:
    def __init__(self):
        self.returncode, self.signals = None, []

    def poll(self):
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)


def runner(tmp_path, enabled=True, elsewhere=""):
    """A DemoRunner with fake processes. `elsewhere`: what chaos/run.py --check reports
    (a test started by another tool that is still running), empty = the copy is free."""
    calls, checks = [], []

    def popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return FakeProc()

    def run(cmd, **kwargs):
        checks.append(cmd)
        code = demo.BUSY_EXIT if elsewhere else 0
        return subprocess.CompletedProcess(cmd, code, stdout=f"{elsewhere}\n", stderr="")

    r = DemoRunner(tmp_path, enabled, ramp_minutes=10, popen=popen, run=run, clock=lambda: 1000.0)
    r.checks = checks
    return r, calls


def test_demo_only_fixed_scenarios_on_the_copy_one_at_a_time(tmp_path):
    r, calls = runner(tmp_path)
    with pytest.raises(DemoError):
        r.start("rm -rf /", "cliens-local")
    with pytest.raises(DemoError, match="live site is never tested"):
        r.start("memory_leak", "cliens")  # the live website can never be a test target
    status = r.start("memory_leak", "cliens-local")
    assert status["running"] and status["title"] == "Memory leak"
    assert status["sudden"] is False and status["ramp_minutes"] == 10
    cmd = calls[0][0]
    assert cmd[:3] == ["python3", "-u", "chaos/run.py"]
    assert cmd[cmd.index("--env") + 1] == "cliens-local"
    assert cmd[cmd.index("--labels") + 1] == "data/labels/demo_events.jsonl"  # kept out of training
    assert calls[0][1]["cwd"] == tmp_path
    with pytest.raises(DemoError, match="already running"):
        r.start("cpu_spike", "cliens-local")
    assert r.stop() and r.proc.signals == [signal.SIGTERM]
    r.proc.returncode = 0
    assert not r.status()["running"] and r.status()["stopped_by_user"]


def test_demo_waits_for_a_test_started_elsewhere(tmp_path):
    """make e2e / make chaos / data-gen do not go through this runner: chaos/run.py --check
    tells whether one of them is still running on the copy, and then nothing starts."""
    r, calls = runner(tmp_path, elsewhere="memory_leak test from make e2e, started 19:33 UTC")
    with pytest.raises(DemoError, match="memory_leak test from make e2e, started 19:33 UTC"):
        r.start("web_down", "cliens-local")
    assert calls == [] and not r.running()
    check = r.checks[0]
    assert check[:3] == ["python3", "-u", "chaos/run.py"] and check[-1] == "--check"
    assert check[check.index("--target") + 1] == "cliens-local"
    assert demo.BUSY_EXIT == chaos.BUSY_EXIT  # the exit code both sides agree on
    free, calls = runner(tmp_path)
    assert free.start("web_down", "cliens-local")["running"] and len(calls) == 1


def test_sudden_tests_fail_after_one_minute(tmp_path):
    r, calls = runner(tmp_path)
    status = r.start("web_down", "cliens-local")
    assert status["sudden"] is True and status["ramp_minutes"] == demo.SUDDEN_RAMP_MINUTES == 1.0
    cmd = calls[0][0]
    assert float(cmd[cmd.index("--ramp-minutes") + 1]) == 1.0


def test_demo_can_be_switched_off(tmp_path):
    r, calls = runner(tmp_path, enabled=False)
    with pytest.raises(DemoError, match="switched off"):
        r.start("memory_leak", "cliens-local")
    assert calls == [] and r.stop() is False
    assert set(demo.SCENARIOS) == {
        "memory_leak",
        "cpu_spike",
        "slow_database",
        "service_crash",
        "web_down",
    }
    assert demo.TARGETS == ("cliens-local",)


# ---------------------------------------------------------------- API + page
def test_api_serves_page_results_and_rejects_bad_demo(monkeypatch):
    from control_room import main
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "background_loop", _no_loop)
    with TestClient(main.app) as client:
        page = client.get("/")
        assert page.status_code == 200 and "PMIMS Mission Control" in page.text
        assert client.get("/static/app.js").status_code == 200
        # never a stale page/stylesheet from the browser cache after an update
        assert page.headers["cache-control"] == "no-cache"
        assert client.get("/static/style.css").headers["cache-control"] == "no-cache"
        assert "cache-control" not in client.get("/api/health").headers
        results = client.get("/api/results").json()
        assert results["headline"]["predicted"] == "6 / 6" and results["headline"]["sentence"]
        assert client.get("/api/state").json() == {"ready": False}
        bad = client.post("/api/demo", json={"scenario": "memory_leak", "target": "cliens-local"})
        assert bad.status_code == 409  # DEMO_ENABLED is not set in tests


def test_3d_view_files_are_served_from_the_project(monkeypatch):
    """The 3D view must work with no internet: the page maps "three" to the copy in
    static/vendor, and every file the scene loads is served by the Control Room itself."""
    import re

    from control_room import main
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "background_loop", _no_loop)
    with TestClient(main.app) as client:
        page = client.get("/").text
        assert '"three": "/static/vendor/three/three.module.js"' in page
        assert '"three/addons/": "/static/vendor/three/addons/"' in page
        assert 'type="module" src="/static/scene3d.js' in page
        assert 'type="module" src="/static/skymap.js' in page
        scene = client.get("/static/scene3d.js").text + client.get("/static/skymap.js").text
        for path in [
            "/static/vendor/three/three.module.js",
            "/static/vendor/three/three.core.js",  # imported by three.module.js
            "/static/vendor/three/addons/controls/OrbitControls.js",
            "/static/vendor/three/addons/postprocessing/UnrealBloomPass.js",
            "/static/vendor/three/addons/postprocessing/Pass.js",  # imported by the passes
            "/static/vendor/three/addons/shaders/LuminosityHighPassShader.js",
            "/static/vendor/three/addons/objects/Reflector.js",
            "/static/skymap.js",
        ]:
            assert client.get(path).status_code == 200, path
        # no file is fetched from another website (the SVG namespace is a name, not a download)
        assert not re.search(r"https?://", scene.replace("http://www.w3.org/2000/svg", ""))


async def _no_loop():
    return None


def test_open_website_addresses(tmp_path):
    """'Open website': the live site's address comes from the outside-checks file (written from
    CLIENS's Terraform output), the copy's from the setting; only http(s) becomes a link."""
    from control_room import main

    probe = tmp_path / "live-probe.json"
    probe.write_text(
        '[{"targets": ["http://13.127.142.179/", "http://13.127.142.179/api/health/ready"],'
        ' "labels": {"host": "cliens"}}]'
    )
    assert main.site_urls(probe, "http://localhost/") == {
        "cliens": "http://13.127.142.179/",
        "cliens-local": "http://localhost/",
    }
    probe.write_text("[]")  # the site was destroyed (make destroy)
    assert main.site_urls(probe, "http://localhost/")["cliens"] is None
    assert main.site_urls(tmp_path / "missing.json", "javascript:alert(1)") == {
        "cliens": None,
        "cliens-local": None,
    }


def test_results_numbers_match_the_results_document():
    """Every number on the Results tab must appear in docs/RESULTS.md section 7 (CLIENS)."""
    root = Path(__file__).resolve().parents[1]
    results = json.loads((root / "services/control-room/control_room/results.json").read_text())
    doc = (root / "docs/RESULTS.md").read_text(encoding="utf-8")
    cliens = doc[doc.index("## 7. ") :]
    texts = [results["headline"]["predicted"], results["headline"]["sentence"]]
    texts += [c["value"] for c in results["cards"]] + [t["result"] for t in results["tests"]]
    numbers = {n for text in texts for n in re.findall(r"\d+(?:\.\d+)?", text)}
    numbers |= {str(r["ai_min"]) for r in results["lead_by_failure"]["rows"] if r["ai_min"]}
    missing = sorted(n for n in numbers if n not in cliens)
    assert not missing, f"numbers on the page but not in RESULTS.md section 7: {missing}"


def test_host_metrics_hides_far_forecasts():
    from control_room import main

    values = {k: {} for k in main.QUERIES}
    values["tte_disk_h"] = {"cliens-local": 0.2}
    values["tte_memory_h"] = {"cliens-local": 168.0}
    m = main.host_metrics(values, "cliens-local", {"most_likely_failure": "disk_fill"})
    assert m["tte_disk_min"] == 12.0 and m["tte_memory_min"] is None
    assert m["likely_text"] == "a full disk"


# ---------------------------------------------------------------- CLIENS (a real website)
def test_untrained_host_shows_no_ai_risk_but_keeps_checks_and_forecasts():
    learning = {**HEALTHY, "risk": 0.69, "trained": False}
    status, reason = story.host_status(learning, [])
    assert status == "healthy" and "still learning" in reason
    # Classic alarms and the trend forecast still count for it.
    assert story.host_status({**learning, "app_up": 0}, [])[0] == "failing"
    assert story.host_status({**learning, "tte_disk_min": 20}, [])[0] == "at_risk"
    assert story.host_status({**HEALTHY, "risk": 0.69, "trained": True}, [])[0] == "at_risk"


def test_alerts_held_back_by_alertmanager_are_not_shown():
    alerts = [
        alert(host="cliens"),  # FailurePredicted: inhibited for an untrained host
        alert(name="AnomalyDetected", host="cliens", failure_type="unknown"),
        alert(name="ResourceExhaustionPredicted", host="cliens"),  # forecast: kept
        alert(host="cliens-local"),  # trained host: kept
    ]
    kept = story.held_back(alerts, {"cliens"})
    assert [(a["alertname"], a["host"]) for a in kept] == [
        ("ResourceExhaustionPredicted", "cliens"),
        ("FailurePredicted", "cliens-local"),
    ]


def test_cliens_hosts_have_plain_names_and_a_learning_sentence():
    assert story.host_name("cliens") == "CLIENS website"
    assert story.host_name("cliens-local") == "CLIENS test copy"
    entry = story.describe_alert(
        alert(name="ModelNotTrainedForHost", host="cliens", kind="meta"), True
    )
    assert "has not learnt CLIENS website yet" in entry["text"]


def test_host_metrics_passes_the_trained_flag_through():
    from control_room import main

    values = {k: {} for k in main.QUERIES}
    assert main.host_metrics(values, "cliens", {"trained_on_host": False})["trained"] is False
    assert main.host_metrics(values, "cliens-local", {})["trained"] is None  # no model loaded


def test_pipeline_ignores_the_held_back_risk_of_an_untrained_host():
    hosts = {
        "cliens-local": {"status": "healthy", "risk": 0.05, "trained": True},
        "cliens": {"status": "healthy", "risk": 0.74, "trained": False},
    }
    assert story.pipeline_stage(hosts, [], [], now=1000.0) == 2
    hosts["cliens-local"]["risk"] = 0.6
    assert story.pipeline_stage(hosts, [], [], now=1000.0) == 3


# ---- fixes waiting for approval (the live site) ---------------------------------------------
def test_approval_cards_and_log_lines_say_what_waits_and_what_happened():
    from control_room import main

    waiting = [
        {
            "id": "0123456789ab",
            "host": "cliens",
            "action": "restart_container",
            "summary": "memory leak predicted",
            "confidence": "82%",
            "expires": 1000.0,
        }
    ]
    (card,) = main.approval_cards(waiting)
    assert card["ask"] == "restart the API" and card["host_name"] == story.host_name("cliens")
    assert main.approval_cards(None) == []

    base = {"host": "cliens", "action": "restart_container"}
    texts = {
        o: story.describe_action({**base, "outcome": o})["text"]
        for o in ("awaiting_approval", "rejected", "expired", "cancelled")
    }
    assert "waits for your approval" in texts["awaiting_approval"]
    assert all("nothing changed" in texts[o] for o in ("rejected", "expired", "cancelled"))
    approved = story.describe_action(
        {**base, "outcome": "success", "decided_by": "Mission Control"}
    )
    assert "approved by Mission Control" in approved["text"]
    surge = story.describe_action({**base, "outcome": "skipped", "action": "notify_only",
                                   "reason": "visitors cause the CPU load (9 req/s)"})  # fmt: skip
    assert "comes from visitors" in surge["text"]


def test_approvals_can_not_be_decided_from_another_website(monkeypatch):
    from control_room import main
    from fastapi.testclient import TestClient

    sent = []

    class Resp:
        status_code = 200

        def json(self):
            return {"host": "cliens", "action": "restart_container", "outcome": "rejected"}

    monkeypatch.setattr(main.httpx, "post", lambda url, json, timeout: sent.append(json) or Resp())
    client = TestClient(main.app)
    url = "/api/approvals/0123456789ab"
    evil = client.post(
        url, json={"decision": "approve"}, headers={"Origin": "https://evil.example"}
    )
    assert evil.status_code == 403 and sent == []
    assert client.post("/api/approvals/not-an-id", json={"decision": "approve"}).status_code == 422
    assert client.post(url, json={"decision": "maybe"}).status_code == 422
    ok = client.post(url, json={"decision": "reject"}, headers={"Origin": "http://testserver"})
    assert ok.status_code == 200 and ok.json()["outcome"] == "rejected"
    assert sent == [{"decision": "reject", "by": "Mission Control"}]


def test_the_watchdog_is_never_shown():
    from control_room import main

    raw = [{"labels": {"alertname": "Watchdog"}, "annotations": {}, "state": "firing"}]
    assert main.normalise_alerts(raw) == []
