"""Tests for the chaos toolkit: agent helpers, episode orchestration, schedule and export."""

import json
import threading
from pathlib import Path

import agent
import export_dataset
import generate_dataset
import pytest
import run as chaos

# ---------------------------------------------------------------------------
# agent.py helpers
# ---------------------------------------------------------------------------


def test_ramp_is_linear_and_clamped():
    assert agent.ramp(0.3, 1.0, 0, 100) == pytest.approx(0.3)
    assert agent.ramp(0.3, 1.0, 50, 100) == pytest.approx(0.65)
    assert agent.ramp(0.3, 1.0, 500, 100) == pytest.approx(1.0)
    assert agent.ramp(0.3, 1.0, 5, 0) == 1.0


def test_cpu_capacity_reads_cgroup_quota(tmp_path: Path):
    cpu_max = tmp_path / "cpu.max"
    cpu_max.write_text("50000 100000\n")
    assert agent.cpu_capacity(cpu_max, cpus=16) == pytest.approx(0.5)
    cpu_max.write_text("max 100000\n")
    assert agent.cpu_capacity(cpu_max, cpus=2) == 2.0
    assert agent.cpu_capacity(tmp_path / "missing", cpus=4) == 4.0


@pytest.mark.parametrize(
    ("util", "capacity", "expected"),
    [
        (1.0, 0.5, (1, 50)),  # half-CPU container fully used = one worker at 50 %
        (0.3, 0.5, (1, 15)),
        (1.0, 2.0, (2, 100)),  # t3.micro: two vCPUs
        (0.0, 2.0, (2, 1)),  # never ask stress-ng for 0 %
    ],
)
def test_cpu_plan(util, capacity, expected):
    assert agent.cpu_plan(util, capacity) == expected


def test_memory_limit_and_usage_from_cgroup_or_meminfo(tmp_path: Path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:  1000 kB\nMemFree: 100 kB\nMemAvailable:  400 kB\n")
    limit = tmp_path / "memory.max"
    limit.write_text("268435456\n")
    assert agent.memory_limit_bytes(limit, meminfo) == 268435456
    limit.write_text("max\n")
    assert agent.memory_limit_bytes(limit, meminfo) == 1000 * 1024
    current = tmp_path / "memory.current"
    current.write_text("1234\n")
    assert agent.memory_used_bytes(current, meminfo) == 1234
    assert agent.memory_used_bytes(tmp_path / "none", meminfo) == 600 * 1024


def test_fill_bytes_needed():
    assert agent.fill_bytes_needed(1000, 100, 0.99) == 890
    assert agent.fill_bytes_needed(1000, 995, 0.99) == 0


def test_fault_command_writes_ramped_fault_file_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "STATE_DIR", tmp_path / "state")
    fault_file = tmp_path / "chaos" / "fault.json"
    seen = {}

    def fake_sleep(self, _seconds):
        seen.update(json.loads(fault_file.read_text()))
        assert (tmp_path / "state" / "svc.json").exists()
        self.stopping = True  # stop after the first write

    monkeypatch.setattr(agent.Fault, "sleep", fake_sleep)
    monkeypatch.setattr(agent.os, "setsid", lambda: None)
    monkeypatch.setattr(agent.signal, "signal", lambda *_: None)
    rc = agent.main(["fault", "--name", "svc", "--file", str(fault_file), "--ramp-seconds", "0"])
    assert rc == 0
    assert seen == {"error_rate": 0.3, "extra_latency_ms": 400}
    assert not fault_file.exists()  # cleaned up on exit
    assert not (tmp_path / "state" / "svc.json").exists()


def test_stop_without_running_fault_is_a_no_op(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "STATE_DIR", tmp_path)
    assert agent.main(["stop", "--name", "nothing"]) == 0


# ---------------------------------------------------------------------------
# run.py: one episode with a fake executor and a fake Prometheus
# ---------------------------------------------------------------------------
class FakeExecutor:
    env = "local"
    data_dir = "/data"

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name, *args))

        return record


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class FakeStopEvent(threading.Event):
    """wait() advances the fake clock instead of sleeping."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock

    def wait(self, timeout=None):
        self.clock.now += timeout or 0
        return self.is_set()


class FakeProm:
    def __init__(self, clock, fail_after, recover_after):
        self.clock, self.fail_after, self.recover_after = clock, fail_after, recover_after
        self.start = clock()
        self.queries = []

    def is_true(self, expr):
        self.queries.append(expr)
        elapsed = self.clock() - self.start
        if expr.startswith("pmims:app_up") and "unless" in expr:  # healthy query
            return elapsed >= self.recover_after
        return elapsed >= self.fail_after


def read_events(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_episode_records_start_failure_stop_recovered(tmp_path):
    clock = FakeClock()
    ex = FakeExecutor()
    prom = FakeProm(clock, fail_after=300, recover_after=600)
    labels = chaos.LabelStore(tmp_path / "events.jsonl")
    ep = chaos.run_episode(
        chaos.SCENARIOS["disk_fill"], "target-1", ex, prom, labels, 360, 60,
        stop_event=FakeStopEvent(clock), clock=clock,
    )  # fmt: skip
    events = read_events(tmp_path / "events.jsonl")
    assert [e["event"] for e in events] == ["start", "failure", "stop", "recovered"]
    assert ep.failure - ep.start == pytest.approx(300)
    assert all(e["episode_id"] == ep.episode_id for e in events)
    assert events[0]["host"] == "target-1" and events[0]["scenario"] == "disk_fill"
    assert ex.calls[0][0] == "helper_start" and ex.calls[-1][0] == "helper_stop"
    assert 'pmims:disk_utilisation:ratio{host="target-1"} >= 0.95' in prom.queries


def test_service_crash_stops_the_app_at_ramp_end_and_restarts_it(tmp_path):
    clock = FakeClock()
    ex = FakeExecutor()
    prom = FakeProm(clock, fail_after=150, recover_after=400)
    labels = chaos.LabelStore(tmp_path / "events.jsonl")
    chaos.run_episode(
        chaos.SCENARIOS["service_crash"], "target-2", ex, prom, labels, 120, 30,
        stop_event=FakeStopEvent(clock), clock=clock,
    )  # fmt: skip
    names = [c[0] for c in ex.calls]
    assert names.index("stop_app") < names.index("start_app")
    assert names[0] == "agent_start"


def test_fault_is_removed_even_if_the_run_fails(tmp_path):
    clock = FakeClock()
    ex = FakeExecutor()

    class BrokenProm(FakeProm):
        def is_true(self, expr):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        chaos.run_episode(
            chaos.SCENARIOS["cpu_spike"], "target-1", ex, BrokenProm(clock, 0, 0),
            chaos.LabelStore(tmp_path / "e.jsonl"), 60, 0,
            stop_event=FakeStopEvent(clock), clock=clock,
        )  # fmt: skip
    assert ("agent_stop", "target-1", "cpu_spike") in ex.calls
    assert read_events(tmp_path / "e.jsonl")[-1]["event"] == "stop"


def test_episode_without_failure_is_labelled_as_such(tmp_path):
    clock = FakeClock()
    prom = FakeProm(clock, fail_after=10**9, recover_after=0)
    ep = chaos.run_episode(
        chaos.SCENARIOS["memory_leak"], "target-1", FakeExecutor(), prom,
        chaos.LabelStore(tmp_path / "e.jsonl"), 60, 0,
        stop_event=FakeStopEvent(clock), clock=clock,
    )  # fmt: skip
    assert ep.failure is None
    stop = [e for e in read_events(tmp_path / "e.jsonl") if e["event"] == "stop"][0]
    assert stop["failure_reached"] is False


def test_local_executor_builds_docker_commands():
    calls = []

    def runner(cmd, **_kwargs):
        calls.append(cmd)

    ex = chaos.LocalDockerExecutor(runner=runner)
    ex.agent_start("target-1", ["cpu", "--name", "cpu_spike"])
    assert calls[0][:2] == ["docker", "cp"]
    assert calls[1][:5] == ["docker", "exec", "-d", "pmims-target-1-app", "python3"]
    calls.clear()
    ex.helper_start("target-2", "disk_fill", ["fill"])
    create = next(c for c in calls if c[1] == "create")
    assert "pmims-local_target2-data:/data" in create
    assert calls[-1] == ["docker", "start", "pmims-chaos-target-2-disk_fill"]


# ---------------------------------------------------------------------------
# generate_dataset.py and export_dataset.py
# ---------------------------------------------------------------------------
def test_schedule_covers_every_scenario_per_target_within_budget():
    schedule = generate_dataset.build_schedule(["target-1", "target-2"], hours=3, seed=1)
    for target, steps in schedule.items():
        assert {s.scenario for s in steps[:4]} == set(chaos.SCENARIO_NAMES)
        assert sum(s.minutes for s in steps) <= 3 * 60
        assert all(12 <= s.ramp_min <= 20 and s.target == target for s in steps)
    first = [s.scenario for s in schedule["target-1"][:4]]
    second = [s.scenario for s in schedule["target-2"][:4]]
    assert first != second


def test_export_collects_aligned_rows_and_writes_csv(tmp_path):
    def fake_fetch(_prom, expr, start, end, step):
        if expr == "pmims:cpu_utilisation:ratio":
            return [
                {"metric": {"host": "target-1"}, "values": [[start, "0.5"], [start + step, "NaN"]]}
            ]
        if expr == "pmims:app_up":
            return [{"metric": {"host": "target-1"}, "values": [[start, "1"]]}]
        return []

    rows = export_dataset.collect("http://prom", 1000, 1030, 15, fetch=fake_fetch)
    assert rows[(990, "target-1")] == {"cpu": 0.5, "app_up": 1.0}  # start aligned to step
    out = tmp_path / "m.csv"
    assert export_dataset.write_csv(rows, out) == 2
    lines = out.read_text().splitlines()
    assert lines[0].startswith("timestamp,time,host,cpu,memory,disk")
    assert lines[2].split(",")[3] == ""  # NaN -> empty cell


def test_export_never_overwrites_a_dataset_with_less_data(tmp_path, monkeypatch):
    out = tmp_path / "metrics_aws_x.csv"
    out.write_text("header\nrow1\nrow2\nrow3\n")  # 3 data rows
    original = out.read_text()

    # Empty result (fresh Prometheus): nothing written, exit code 1.
    monkeypatch.setattr(export_dataset, "collect", lambda *a, **k: {})
    assert export_dataset.main(["--start", "0", "--end", "60", "--out", str(out)]) == 1
    assert out.read_text() == original

    # Smaller re-export goes to a separate file; the original stays.
    two = {(0, "target-1"): {"cpu": 0.1}, (15, "target-1"): {"cpu": 0.2}}
    monkeypatch.setattr(export_dataset, "collect", lambda *a, **k: two)
    assert export_dataset.main(["--start", "0", "--end", "60", "--out", str(out)]) == 0
    assert out.read_text() == original
    assert len(list(tmp_path.glob("metrics_aws_x_reexport*.csv"))) == 1

    # A re-export with at least as much data replaces the file.
    assert export_dataset.keep_larger_dataset(out, 3) == out
    assert export_dataset.keep_larger_dataset(tmp_path / "new.csv", 0) == tmp_path / "new.csv"


def test_parse_time_and_label_range(tmp_path):
    assert export_dataset.parse_time("100") == 100.0
    assert export_dataset.parse_time("1970-01-01T00:01:40Z") == 100.0
    labels = tmp_path / "l.jsonl"
    labels.write_text('{"ts": 5000}\n{"ts": 7000}\n')
    assert export_dataset.label_range(labels, 1000, 500) == (4000, 7500)
    assert export_dataset.label_range(tmp_path / "none.jsonl") is None


def test_stop_cleans_up_after_a_dead_fault(tmp_path, monkeypatch):
    """E.g. remediation restarted the container: the agent died, its fault file stayed."""
    monkeypatch.setattr(agent, "STATE_DIR", tmp_path / "state")
    (tmp_path / "state").mkdir()
    leftover = tmp_path / "chaos" / "fault.json"
    leftover.parent.mkdir()
    leftover.write_text("{}")
    state = {"pid": 2**22 + 12345, "cleanup": [str(leftover)]}  # a PID that does not exist
    (tmp_path / "state" / "svc.json").write_text(json.dumps(state))
    assert agent.main(["stop", "--name", "svc"]) == 0
    assert not leftover.exists()
    assert not (tmp_path / "state" / "svc.json").exists()


def test_is_agent_process_checks_the_command_line(tmp_path):
    import os

    pid = os.getpid()  # alive, so only the command line decides
    proc = tmp_path / "proc"
    (proc / str(pid)).mkdir(parents=True)
    (proc / str(pid) / "cmdline").write_bytes(b"python3\x00/tmp/pmims_agent.py\x00cpu")
    assert agent.is_agent_process(pid, proc)
    (proc / str(pid) / "cmdline").write_bytes(b"uvicorn\x00sample_app.main:app")
    assert not agent.is_agent_process(pid, proc)  # PID reused by another process: never kill
    assert not agent.is_agent_process(2**22 + 12345, proc)


def test_schedule_can_put_missing_scenarios_first():
    first = ["disk_fill", "service_crash"]
    schedule = generate_dataset.build_schedule(["t1", "t2"], hours=3, seed=3, first=first)
    assert [s.scenario for s in schedule["t1"][:2]] == first
    assert [s.scenario for s in schedule["t2"][:2]] == first[::-1]
    assert {s.scenario for s in schedule["t1"][:4]} == set(chaos.SCENARIO_NAMES)


def test_tee_writes_to_every_stream():
    import io

    a, b = io.StringIO(), io.StringIO()
    tee = generate_dataset.Tee(a, b)
    tee.write("hello\n")
    tee.flush()
    assert a.getvalue() == b.getvalue() == "hello\n"


def test_aws_executor_runs_agent_as_systemd_unit_via_ssm(monkeypatch):
    monkeypatch.setattr(chaos.time, "sleep", lambda _s: None)
    calls = []

    class Done:
        def __init__(self, out):
            self.stdout = out

    def runner(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[2] == "send-command":
            return Done('{"Command": {"CommandId": "c-1"}}')
        return Done('{"Status": "Success", "StandardOutputContent": "ok"}')

    ex = chaos.AwsSsmExecutor("bucket-x", {"target-1": "i-1"}, runner=runner, poll_s=1)
    ex.agent_start("target-1", ["cpu", "--name", "cpu_spike", "--ramp-seconds", "600"])
    sent = calls[0]
    assert sent[:3] == ["aws", "ssm", "send-command"] and "i-1" in sent
    command = json.loads(sent[sent.index("--parameters") + 1])["commands"][0]
    assert "s3://bucket-x/deploy/current/chaos/agent.py" in command
    assert "systemd-run --unit=pmims-chaos-cpu_spike" in command
    assert command.endswith("cpu --name cpu_spike --ramp-seconds 600)")
    ex.stop_app("target-1")
    stop = json.loads(calls[-2][calls[-2].index("--parameters") + 1])["commands"][0]
    assert stop == "docker stop -t 10 pmims-app"


# ---------------------------------------------------------------------------
# CLIENS local production copy (never the live site)
# ---------------------------------------------------------------------------
class FakeCliensExecutor(FakeExecutor):
    env = "cliens-local"


def test_cliens_executor_targets_only_the_local_copy_and_caps_it_first():
    calls = []

    def runner(cmd, **_kwargs):
        calls.append(cmd)

    ex = chaos.CliensLocalExecutor(runner=runner)
    ex.prepare("cliens-local")
    assert calls[0] == ["docker", "update", "--cpus", "2", "--memory", "1700m",
                        "--memory-swap", "1700m", "cliens-prod-local-api-1"]  # fmt: skip
    with pytest.raises(ValueError, match="only targets 'cliens-local'"):
        ex.app_container("cliens")  # the live site can never be a chaos target
    with pytest.raises(ValueError, match="disk_fill"):
        ex.helper_start("cliens-local", "disk_fill", ["fill"])


def test_cliens_service_crash_is_a_sudden_stop_and_restart(tmp_path):
    clock = FakeClock()
    ex = FakeCliensExecutor()
    prom = FakeProm(clock, fail_after=150, recover_after=400)
    labels = chaos.LabelStore(tmp_path / "events.jsonl")
    chaos.run_episode(
        chaos.SCENARIOS["service_crash"], "cliens-local", ex, prom, labels, 120, 30,
        stop_event=FakeStopEvent(clock), clock=clock,
    )  # fmt: skip
    names = [c[0] for c in ex.calls]
    assert names[0] == "prepare"
    assert "agent_start" not in names and "agent_stop" not in names
    assert names.index("stop_app") < names.index("start_app")


def test_schedule_can_be_limited_to_some_scenarios():
    # CLIENS: no disk_fill (the local copy's disk is Docker Desktop's own, shared disk).
    allowed = ["memory_leak", "cpu_spike", "service_crash"]
    schedule = generate_dataset.build_schedule(["cliens-local"], hours=3, seed=1, scenarios=allowed)
    steps = schedule["cliens-local"]
    assert {s.scenario for s in steps} == set(allowed)
    assert {s.scenario for s in steps[:3]} == set(allowed)  # each once before any repeats
