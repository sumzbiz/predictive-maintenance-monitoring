"""Tests for the remediation service: policy, safety guards, dry-run, executors, webhook.

Hosts: `cliens` (the live site, fixed through AWS SSM) and `cliens-local` (the test copy on
this PC, fixed through the Docker API)."""

import json
import sys

import httpx
import pytest
from fastapi.testclient import TestClient
from remediation_service import executors, main, policy


def alert(alertname="FailurePredicted", host="cliens-local", failure_type="memory_leak", **extra):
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
        # One API worker by design: there is nothing safe to do automatically for CPU.
        ({"failure_type": "cpu_spike"}, "notify_only"),
        ({"failure_type": "service_crash"}, "restart_container"),
        ({"failure_type": "web_down"}, "restart_web"),
        ({"failure_type": "something_new"}, "notify_only"),
        ({"alertname": "AnomalyDetected", "failure_type": "disk_fill"}, "notify_only"),
        ({"alertname": "PredictionsStale", "kind": "meta"}, "notify_only"),
    ],
)
def test_policy_maps_failure_types_to_allowlisted_actions(labels, expected):
    assert policy.choose_action(labels) == expected
    assert expected in policy.ALLOWLIST


def test_allowlist_has_only_the_cliens_actions():
    assert set(policy.ALLOWLIST) == {
        "clean_old_logs",
        "restart_container",
        "restart_web",
        "notify_only",
    }


def test_guard_cooldown_and_rate_limit():
    now = [1000.0]
    guard = policy.Guard(cooldown_s=600, max_per_hour=2, clock=lambda: now[0])
    assert guard.check("h", "restart_container") is None
    guard.record("h", "restart_container")
    assert "cooldown" in guard.check("h", "restart_container")
    guard.record("h", "clean_old_logs")
    assert "rate limit" in guard.check("h2", "restart_web")
    now[0] += 3601  # an hour later everything is allowed again
    assert guard.check("h", "restart_container") is None


def test_decide_refuses_unknown_hosts_and_resolved_alerts():
    guard = policy.Guard(600, 6)
    labels = {
        "alertname": "FailurePredicted",
        "host": "evil; rm -rf /",
        "failure_type": "disk_fill",
    }
    hosts = {"cliens", "cliens-local"}
    assert policy.decide(labels, "firing", hosts, guard).outcome == "skip"
    labels["host"] = "cliens-local"
    assert policy.decide(labels, "resolved", hosts, guard).reason == "alert resolved"
    assert policy.decide(labels, "firing", hosts, guard).outcome == "execute"


# ---- service ------------------------------------------------------------------
def test_dry_run_is_default():
    assert main.DRY_RUN is True
    assert {"cliens", "cliens-local"} == main.KNOWN_HOSTS
    assert main.is_dry_run("cliens") and main.is_dry_run("cliens-local")  # nothing approved
    health = TestClient(main.app).get("/health").json()
    assert health["dry_run"] is True
    assert health["allowlist"] == sorted(policy.ALLOWLIST)


def test_dry_run_logs_the_planned_operation_once_per_cooldown():
    client = TestClient(main.app)
    first = client.post("/webhook/alertmanager", json=webhook(alert())).json()
    again = client.post("/webhook/alertmanager", json=webhook(alert())).json()
    assert first == {"received": 1, "dry_run": True, "outcomes": ["dry_run"]}
    assert again["outcomes"] == ["skipped"]  # cooldown applies in DRY_RUN too
    latest, earlier = client.get("/actions", params={"host": "cliens-local"}).json()[:2]
    assert "cooldown" in latest["reason"]
    assert earlier["action"] == "restart_container"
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
    fix = {"ts": now - 60, "host": "cliens", "action": "clean_old_logs", "outcome": "success"}
    skipped = {
        "ts": now - 30,
        "host": "cliens",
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
    assert "cooldown" in main.GUARD.check("cliens", "clean_old_logs")  # still blocked
    assert main.GUARD.check("cliens", "restart_container") is None  # skipped: not counted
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
    monkeypatch.setattr(main, "FORCE_DRY_RUN_HOSTS", set())
    resp = TestClient(main.app).post(
        "/webhook/alertmanager", json=webhook(alert(failure_type="web_down", host="cliens"))
    )
    assert resp.json()["outcomes"] == ["success"]
    assert calls == [("restart_web", "cliens")]


def test_webhook_rejects_invalid_payload():
    resp = TestClient(main.app).post("/webhook/alertmanager", json={"alerts": "nope"})
    assert resp.status_code == 422


# ---- the copy's Docker executor (Docker Engine API mocked) ---------------------
def docker_api(record):
    def handler(request: httpx.Request) -> httpx.Response:
        record.append((request.method, request.url.path, request.content))
        if request.url.path.endswith("/restart"):
            return httpx.Response(204)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


# ---- the live site's SSM executor (fake boto3 client) ---------------------------
class FakeSsm:
    def __init__(self, status="Success"):
        self.sent = []
        self.status = status

    def send_command(self, **kwargs):
        self.sent.append(kwargs)
        return {"Command": {"CommandId": "cmd-1"}}

    def get_command_invocation(self, CommandId, InstanceId):  # noqa: N803 - boto3 names
        return {"Status": self.status, "StandardOutputContent": "freed_kb=42\n"}


def test_ssm_executor_reports_failures_and_unknown_hosts(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)
    ex = executors.CliensSsmExecutor(client=FakeSsm(status="Failed"), wait_s=5)
    ex._instances = {"cliens": "i-cliens"}
    assert not ex.run("restart_web", "cliens").ok
    unknown = ex.run("restart_web", "nowhere")  # no EC2 lookup in tests -> KeyError
    assert not unknown.ok and "KeyError" in unknown.detail


def test_ssm_executor_needs_no_aws_settings_until_a_fix_runs(monkeypatch):
    """The service must start without AWS settings (CI has no region): the clients are only
    created by the first real fix, and an AWS error there is a failed fix, not a crash."""
    created = []

    class NoRegionBoto3:
        @staticmethod
        def client(service, region_name=None):
            created.append(service)
            raise RuntimeError("You must specify a region.")  # like botocore's NoRegionError

    monkeypatch.setitem(sys.modules, "boto3", NoRegionBoto3)
    routed = executors.make_routed_executor("none", "cliens=cliens-ssm")
    assert created == []  # building the executors touched no AWS client
    assert routed.describe("restart_web", "cliens").endswith("restart web")
    result = routed.run("restart_web", "cliens")
    assert not result.ok and "specify a region" in result.detail
    assert created == ["ssm"]


# ---- executors per host, routing, forced dry-run ---------------------------------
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
    assert routed.describe("restart_container", "elsewhere").endswith("(no executor configured)")
    # Without HOST_EXECUTORS there is only the default executor (none: nothing can run).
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
    monkeypatch.setattr(main, "KNOWN_HOSTS", {"cliens-local", "cliens"})
    monkeypatch.setattr(main, "FORCE_DRY_RUN_HOSTS", {"cliens"})
    client = TestClient(main.app)
    resp = client.post(
        "/webhook/alertmanager",
        json=webhook(
            alert(failure_type="service_crash", host="cliens"),
            alert(failure_type="service_crash", host="cliens-local"),
        ),
    )
    assert resp.json()["outcomes"] == ["dry_run", "success"]
    assert calls == [("restart_container", "cliens-local")]  # the website was not touched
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

    monkeypatch.setattr(main, "DRY_RUN", True)  # every host not approved: dry-run
    monkeypatch.setattr(main, "EXECUTOR", FakeExecutor())
    monkeypatch.setattr(main, "KNOWN_HOSTS", {"cliens-local", "cliens"})
    monkeypatch.setattr(main, "FORCE_DRY_RUN_HOSTS", set())
    monkeypatch.setattr(main, "LIVE_HOSTS", {"cliens"})  # the owner approved the website
    resp = TestClient(main.app).post(
        "/webhook/alertmanager",
        json=webhook(
            alert(failure_type="service_crash", host="cliens"),
            alert(failure_type="service_crash", host="cliens-local"),
        ),
    )
    assert resp.json()["outcomes"] == ["success", "dry_run"]
    assert calls == [("restart_container", "cliens")]
    # A forced dry-run always wins over the live list.
    monkeypatch.setattr(main, "FORCE_DRY_RUN_HOSTS", {"cliens"})
    assert main.is_dry_run("cliens") is True
