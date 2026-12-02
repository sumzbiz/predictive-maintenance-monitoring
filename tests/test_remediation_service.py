"""Tests for the remediation service: policy, safety guards, dry-run, executor, webhook."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from remediation_service import executors, main, policy


def alert(alertname="FailurePredicted", host="target-1", failure_type="disk_fill", **extra):
    labels = {"alertname": alertname, "host": host, "failure_type": failure_type, **extra}
    return {"status": "firing", "labels": labels, "annotations": {"summary": "s"}}


def webhook(*alerts):
    return {"status": "firing", "alerts": list(alerts)}


@pytest.fixture(autouse=True)
def fresh_guard(monkeypatch):
    monkeypatch.setattr(main, "GUARD", policy.Guard(cooldown_s=600, max_per_hour=6))
    main.RECENT.clear()


# ---- policy -----------------------------------------------------------------
@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        ({"failure_type": "disk_fill"}, "clean_old_logs"),
        ({"failure_type": "memory_leak"}, "restart_container"),
        ({"failure_type": "cpu_spike"}, "scale_out_app"),
        ({"failure_type": "service_crash"}, "restart_container"),
        ({"failure_type": "something_new"}, "notify_only"),
        ({"alertname": "AnomalyDetected", "failure_type": "disk_fill"}, "notify_only"),
        ({"alertname": "PredictionsStale", "kind": "meta"}, "notify_only"),
    ],
)
def test_policy_maps_failure_types_to_allowlisted_actions(labels, expected):
    assert policy.choose_action(labels) == expected
    assert expected in policy.ALLOWLIST


def test_guard_cooldown_and_rate_limit():
    now = [1000.0]
    guard = policy.Guard(cooldown_s=600, max_per_hour=2, clock=lambda: now[0])
    assert guard.check("h", "restart_container") is None
    guard.record("h", "restart_container")
    assert "cooldown" in guard.check("h", "restart_container")
    guard.record("h", "clean_old_logs")
    assert "rate limit" in guard.check("h2", "scale_out_app")
    now[0] += 3601  # an hour later everything is allowed again
    assert guard.check("h", "restart_container") is None


def test_decide_refuses_unknown_hosts_and_resolved_alerts():
    guard = policy.Guard(600, 6)
    labels = {
        "alertname": "FailurePredicted",
        "host": "evil; rm -rf /",
        "failure_type": "disk_fill",
    }
    assert policy.decide(labels, "firing", {"target-1"}, guard).outcome == "skip"
    labels["host"] = "target-1"
    assert policy.decide(labels, "resolved", {"target-1"}, guard).reason == "alert resolved"
    assert policy.decide(labels, "firing", {"target-1"}, guard).outcome == "execute"


# ---- service ------------------------------------------------------------------
def test_dry_run_is_default():
    assert main.DRY_RUN is True
    health = TestClient(main.app).get("/health").json()
    assert health["dry_run"] is True
    assert health["allowlist"] == sorted(policy.ALLOWLIST)


def test_dry_run_logs_the_planned_operation_once_per_cooldown():
    client = TestClient(main.app)
    first = client.post("/webhook/alertmanager", json=webhook(alert())).json()
    again = client.post("/webhook/alertmanager", json=webhook(alert())).json()
    assert first == {"received": 1, "dry_run": True, "outcomes": ["dry_run"]}
    assert again["outcomes"] == ["skipped"]  # cooldown applies in DRY_RUN too
    latest, earlier = client.get("/actions", params={"host": "target-1"}).json()[:2]
    assert "cooldown" in latest["reason"]
    assert earlier["action"] == "clean_old_logs"
    assert "operation" in earlier and earlier["outcome"] == "dry_run"


def test_audit_file_gets_one_line_per_decision(tmp_path, monkeypatch):
    audit_file = tmp_path / "audit.jsonl"
    monkeypatch.setattr(main, "AUDIT_FILE", str(audit_file))
    TestClient(main.app).post(
        "/webhook/alertmanager",
        json=webhook(alert(), alert(alertname="AnomalyDetected", failure_type="unknown")),
    )
    lines = [json.loads(x) for x in audit_file.read_text().splitlines()]
    assert [r["outcome"] for r in lines] == ["dry_run", "skipped"]


def test_restart_keeps_history_and_cooldown_from_the_audit_file(tmp_path):
    """A restart must not forget recent fixes: the /actions history comes back and the
    cooldown still blocks a repeat (found when a container was recreated mid-test)."""
    audit_file = tmp_path / "audit.jsonl"
    now = main.time.time()
    fix = {"ts": now - 60, "host": "target-1", "action": "clean_old_logs", "outcome": "success"}
    skipped = {
        "ts": now - 30,
        "host": "target-1",
        "action": "restart_container",
        "outcome": "skipped",
    }
    # a power loss can leave NUL bytes and a half-written line behind
    audit_file.write_bytes(
        (json.dumps(fix) + "\n").encode()
        + b"\x00" * 40
        + (json.dumps(skipped) + '\n{"ts": 1').encode()
    )
    records = main.load_audit(str(audit_file))
    assert [r["action"] for r in records] == ["clean_old_logs", "restart_container"]
    main.restore_from_audit(records)
    assert [r["action"] for r in TestClient(main.app).get("/actions").json()] == [
        "restart_container",
        "clean_old_logs",
    ]
    assert "cooldown" in main.GUARD.check("target-1", "clean_old_logs")  # still blocked
    assert main.GUARD.check("target-1", "restart_container") is None  # skipped: not counted
    assert main.load_audit(str(tmp_path / "missing.jsonl")) == []


def test_live_mode_runs_the_executor(monkeypatch):
    calls = []

    class FakeExecutor:
        name = "fake"

        def describe(self, action, host):
            return f"{action}@{host}"

        def run(self, action, host):
            calls.append((action, host))
            return executors.Result(True, "done")

    monkeypatch.setattr(main, "DRY_RUN", False)
    monkeypatch.setattr(main, "EXECUTOR", FakeExecutor())
    resp = TestClient(main.app).post(
        "/webhook/alertmanager", json=webhook(alert(failure_type="memory_leak", host="target-2"))
    )
    assert resp.json()["outcomes"] == ["success"]
    assert calls == [("restart_container", "target-2")]


def test_webhook_rejects_invalid_payload():
    resp = TestClient(main.app).post("/webhook/alertmanager", json={"alerts": "nope"})
    assert resp.status_code == 422


# ---- local Docker executor (Docker Engine API mocked) -------------------------
def docker_api(record):
    state = {"replica": False}

    def handler(request: httpx.Request) -> httpx.Response:
        record.append((request.method, request.url.path, request.content))
        path = request.url.path
        if path.endswith("/restart"):
            return httpx.Response(204)
        if path.endswith("/exec") and request.method == "POST":
            return httpx.Response(201, json={"Id": "abc"})
        if path == "/exec/abc/start":
            return httpx.Response(200, text="freed_kb=1024\n")
        if path == "/exec/abc/json":
            return httpx.Response(200, json={"ExitCode": 0})
        if path == "/containers/create":
            return httpx.Response(409 if state["replica"] else 201, json={"Id": "x"})
        if path.endswith("-scaled/start"):
            code = 304 if state["replica"] else 204
            state["replica"] = True
            return httpx.Response(code)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_local_executor_actions_use_fixed_names_and_commands():
    record = []
    ex = executors.LocalDockerExecutor(transport=docker_api(record))
    assert ex.run("restart_container", "target-1").ok
    assert record[-1][1] == "/containers/pmims-target-1-app/restart"

    result = ex.run("clean_old_logs", "target-2")
    assert result.ok and "freed_kb=1024" in result.detail
    body = json.loads(record[1][2])
    assert record[1][1] == "/containers/pmims-target-2-app/exec"
    assert body["User"] == executors.APP_USER and "! -name app.log" in body["Cmd"][2]

    assert ex.run("scale_out_app", "target-1").ok
    assert ex.run("scale_out_app", "target-1").detail.endswith("(max. 1 replica)")
    assert not ex.run("unknown_action", "target-1").ok


# ---- AWS SSM executor (fake boto3 client) --------------------------------------
class FakeSsm:
    def __init__(self, status="Success"):
        self.sent = []
        self.status = status

    def send_command(self, **kwargs):
        self.sent.append(kwargs)
        return {"Command": {"CommandId": "cmd-1"}}

    def get_command_invocation(self, CommandId, InstanceId):  # noqa: N803 - boto3 names
        return {"Status": self.status, "StandardOutputContent": "freed_kb=42\n"}


def test_aws_executor_sends_only_fixed_commands(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    ssm = FakeSsm()
    ex = executors.AwsSsmExecutor(client=ssm, wait_s=5)
    ex._instances = {"target-1": "i-123"}
    result = ex.run("restart_container", "target-1")
    assert result.ok and result.detail.startswith("Success")
    call = ssm.sent[0]
    assert call["InstanceIds"] == ["i-123"]
    assert call["DocumentName"] == "AWS-RunShellScript"
    assert call["Parameters"]["commands"] == ["docker restart -t 10 pmims-app"]
    assert "AWS-RunShellScript on target-1" in ex.describe("clean_old_logs", "target-1")


def test_aws_executor_reports_failures_and_unknown_hosts(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    ex = executors.AwsSsmExecutor(client=FakeSsm(status="Failed"), wait_s=5)
    ex._instances = {"target-1": "i-123"}
    assert not ex.run("clean_old_logs", "target-1").ok
    unknown = ex.run("clean_old_logs", "target-9")  # no EC2 lookup in tests -> KeyError
    assert not unknown.ok and "KeyError" in unknown.detail


# ---- CLIENS (the real website): own executors, routing, forced dry-run ----------
def test_policy_restarts_the_web_server_when_the_public_site_is_down():
    assert policy.choose_action({"failure_type": "web_down"}) == "restart_web"
    assert "restart_web" in policy.ALLOWLIST


def test_cliens_ssm_executor_uses_only_cliens_commands_and_tag(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    ssm = FakeSsm()
    ex = executors.CliensSsmExecutor(client=ssm, wait_s=5)
    ex._instances = {"cliens": "i-cliens"}
    assert ex.run("restart_container", "cliens").ok
    assert ex.run("restart_web", "cliens").ok
    commands = [call["Parameters"]["commands"][0] for call in ssm.sent]
    assert commands[0].endswith("docker compose --env-file .env -f docker-compose.yml restart api")
    assert commands[1].endswith("restart web")
    # The disk clean-up never removes volumes or containers, only unused images/cache/logs.
    clean = executors.CliensSsmExecutor.COMMANDS["clean_old_logs"][0]
    assert "volume" not in clean and "docker rm" not in clean and "truncate -s 0" in clean
    # The instance can only be CLIENS's own (tagged by its Terraform).
    tags = {f["Name"]: f["Values"] for f in ex.instance_filters("anything")}
    assert tags["tag:Project"] == ["building-quality-score"]


def test_cliens_executors_refuse_actions_they_do_not_offer(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    ssm = FakeSsm()
    ex = executors.CliensSsmExecutor(client=ssm, wait_s=5)
    ex._instances = {"cliens": "i-cliens"}
    refused = ex.run("scale_out_app", "cliens")  # one worker by design
    assert not refused.ok and "not available" in refused.detail
    assert ssm.sent == []  # nothing was sent to AWS
    local = executors.CliensLocalDockerExecutor(transport=docker_api([]))
    assert not local.run("clean_old_logs", "cliens-local").ok  # never prune the owner's engine


def test_cliens_local_executor_restarts_only_the_local_copy():
    record = []
    ex = executors.CliensLocalDockerExecutor(transport=docker_api(record))
    assert ex.run("restart_container", "cliens-local").ok
    assert ex.run("restart_web", "cliens-local").ok
    assert [path for _m, path, _b in record] == [
        "/containers/cliens-prod-local-api-1/restart",
        "/containers/cliens-prod-local-web-1/restart",
    ]


def test_routing_sends_each_host_to_its_own_executor():
    assert executors.parse_host_executors(
        " cliens=cliens-ssm, bad, =x, cliens-local=cliens-local-docker"
    ) == {
        "cliens": "cliens-ssm",
        "cliens-local": "cliens-local-docker",
    }
    routed = executors.make_routed_executor("none", "cliens-local=cliens-local-docker")
    assert routed.name == "none+cliens-local=cliens-local-docker"
    assert routed.describe("restart_container", "cliens-local").endswith("cliens-prod-local-api-1")
    assert routed.describe("restart_container", "target-1").endswith("(no executor configured)")
    # Without HOST_EXECUTORS PMIMS gets exactly the executor it had before.
    assert isinstance(executors.make_routed_executor("none"), executors.UnavailableExecutor)


def test_forced_dry_run_host_is_never_executed_even_in_live_mode(monkeypatch):
    calls = []

    class FakeExecutor:
        name = "fake"

        def describe(self, action, host):
            return f"{action}@{host}"

        def run(self, action, host):
            calls.append((action, host))
            return executors.Result(True, "done")

    monkeypatch.setattr(main, "DRY_RUN", False)
    monkeypatch.setattr(main, "EXECUTOR", FakeExecutor())
    monkeypatch.setattr(main, "KNOWN_HOSTS", {"target-1", "cliens"})
    monkeypatch.setattr(main, "FORCE_DRY_RUN_HOSTS", {"cliens"})
    client = TestClient(main.app)
    resp = client.post(
        "/webhook/alertmanager",
        json=webhook(
            alert(failure_type="service_crash", host="cliens"),
            alert(failure_type="service_crash", host="target-1"),
        ),
    )
    assert resp.json()["outcomes"] == ["dry_run", "success"]
    assert calls == [("restart_container", "target-1")]  # the website was not touched
    cliens = client.get("/actions", params={"host": "cliens"}).json()[0]
    assert cliens["dry_run"] is True and cliens["outcome"] == "dry_run"


def test_an_approved_live_host_is_executed_while_the_rest_stays_dry_run(monkeypatch):
    calls = []

    class FakeExecutor:
        name = "fake"

        def describe(self, action, host):
            return f"{action}@{host}"

        def run(self, action, host):
            calls.append((action, host))
            return executors.Result(True, "done")

    monkeypatch.setattr(main, "DRY_RUN", True)  # PMIMS's own hosts: dry-run
    monkeypatch.setattr(main, "EXECUTOR", FakeExecutor())
    monkeypatch.setattr(main, "KNOWN_HOSTS", {"target-1", "cliens"})
    monkeypatch.setattr(main, "FORCE_DRY_RUN_HOSTS", set())
    monkeypatch.setattr(main, "LIVE_HOSTS", {"cliens"})  # the owner approved the website
    resp = TestClient(main.app).post(
        "/webhook/alertmanager",
        json=webhook(
            alert(failure_type="service_crash", host="cliens"),
            alert(failure_type="service_crash", host="target-1"),
        ),
    )
    assert resp.json()["outcomes"] == ["success", "dry_run"]
    assert calls == [("restart_container", "cliens")]
    # A forced dry-run always wins over the live list.
    monkeypatch.setattr(main, "FORCE_DRY_RUN_HOSTS", {"cliens"})
    assert main.is_dry_run("cliens") is True
