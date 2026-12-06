"""Tests for the chaos toolkit: agent helpers, episode orchestration, schedule and export."""

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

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


def test_stop_without_running_fault_is_a_no_op(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "STATE_DIR", tmp_path)
    assert agent.main(["stop", "--name", "nothing"]) == 0


# ---------------------------------------------------------------------------
# run.py: one episode with a fake executor and a fake Prometheus
# ---------------------------------------------------------------------------
class FakeExecutor:
    env = "cliens-local"
    data_dir = "/tmp"  # noqa: S108 - a fake: nothing is written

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


COPY = chaos.COPY_HOST


def test_only_the_cliens_copy_can_be_tested():
    assert COPY == "cliens-local"
    assert set(chaos.SCENARIO_NAMES) == {
        "memory_leak",
        "cpu_spike",
        "slow_database",
        "service_crash",
        "web_down",
    }
    assert isinstance(chaos.make_executor(), chaos.CliensCopyExecutor)
    with pytest.raises(ValueError, match="only run on the CLIENS copy"):
        chaos.make_executor("aws")
    with pytest.raises(SystemExit):  # the parser refuses any other target
        chaos.build_parser().parse_args(["--scenario", "memory_leak", "--target", "cliens"])


def test_episode_records_start_failure_stop_recovered(tmp_path):
    clock = FakeClock()
    ex = FakeExecutor()
    prom = FakeProm(clock, fail_after=300, recover_after=600)
    labels = chaos.LabelStore(tmp_path / "events.jsonl")
    ep = chaos.run_episode(
        chaos.SCENARIOS["memory_leak"], COPY, ex, prom, labels, 360, 60,
        stop_event=FakeStopEvent(clock), clock=clock,
    )  # fmt: skip
    events = read_events(tmp_path / "events.jsonl")
    assert [e["event"] for e in events] == ["start", "failure", "stop", "recovered", "finished"]
    assert ep.failure - ep.start == pytest.approx(300)
    # The latest moment this test could still be running (for the one-at-a-time check).
    assert events[0]["latest_end"] == pytest.approx(ep.start + chaos.max_runtime_s(360, 60))
    assert chaos.running_test(COPY, tmp_path, now=clock()) is None  # finished: the copy is free
    assert all(e["episode_id"] == ep.episode_id for e in events)
    assert events[0]["host"] == COPY and events[0]["scenario"] == "memory_leak"
    names = [c[0] for c in ex.calls]
    assert names[:2] == ["prepare", "agent_start"] and names[-1] == "agent_stop"
    assert any('pmims:memory_utilisation:ratio{host="cliens-local"} >= 0.95' in q
               for q in prom.queries)  # fmt: skip


@pytest.mark.parametrize(
    ("scenario", "stop", "start"),
    [("service_crash", "stop_app", "start_app"), ("web_down", "stop_web", "start_web")],
)
def test_sudden_faults_stop_a_part_at_ramp_end_and_restart_it(tmp_path, scenario, stop, start):
    clock = FakeClock()
    ex = FakeExecutor()
    prom = FakeProm(clock, fail_after=150, recover_after=400)
    labels = chaos.LabelStore(tmp_path / "events.jsonl")
    chaos.run_episode(
        chaos.SCENARIOS[scenario], COPY, ex, prom, labels, 120, 30,
        stop_event=FakeStopEvent(clock), clock=clock,
    )  # fmt: skip
    names = [c[0] for c in ex.calls]
    assert chaos.SCENARIOS[scenario].sudden
    assert names[0] == "prepare"
    assert "agent_start" not in names and "agent_stop" not in names
    assert names.index(stop) < names.index(start)


def test_a_sudden_failure_repaired_by_the_auto_fix_ends_the_test_early(tmp_path):
    clock = FakeClock()
    ex = FakeExecutor()

    class RepairedProm(FakeProm):
        def is_true(self, expr):
            elapsed = self.clock() - self.start
            if "unless" in expr:  # healthy query
                return elapsed >= 150 + 45
            return 150 <= elapsed < 150 + 45  # the fix brings it back 45 s after the failure

    ep = chaos.run_episode(
        chaos.SCENARIOS["web_down"], COPY, ex, RepairedProm(clock, 0, 0),
        chaos.LabelStore(tmp_path / "e.jsonl"), 120, 180, poll_s=15,
        stop_event=FakeStopEvent(clock), clock=clock,
    )  # fmt: skip
    assert ep.stop - ep.failure <= 60  # not the 180 s hold time
    assert ep.recovered - ep.failure <= 75 and "repaired" in " ".join(ep.notes)


def test_web_down_is_seen_from_outside():
    query = chaos.SCENARIOS["web_down"].failure_query(COPY)
    assert query == 'min by (host) (probe_success{host="cliens-local"}) == 0'


def test_fault_is_removed_even_if_the_run_fails(tmp_path):
    clock = FakeClock()
    ex = FakeExecutor()

    class BrokenProm(FakeProm):
        def is_true(self, expr):
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        chaos.run_episode(
            chaos.SCENARIOS["cpu_spike"], COPY, ex, BrokenProm(clock, 0, 0),
            chaos.LabelStore(tmp_path / "e.jsonl"), 60, 0,
            stop_event=FakeStopEvent(clock), clock=clock,
        )  # fmt: skip
    assert ("agent_stop", COPY, "cpu_spike") in ex.calls
    # The fault is removed; "finished" is not claimed, so the copy stays busy until latest_end.
    assert read_events(tmp_path / "e.jsonl")[-1]["event"] == "stop"


def write_events(path, *events):
    with path.open("a", encoding="utf-8") as fh:
        for ev in events:
            print(ev if isinstance(ev, str) else json.dumps(ev), file=fh)


def start_event(episode_id, ts, latest_end, host=COPY, scenario="memory_leak"):
    ev = {"event": "start", "episode_id": episode_id, "scenario": scenario, "host": host, "ts": ts}
    return ev if latest_end is None else {**ev, "latest_end": latest_end}


def test_one_test_at_a_time_across_all_label_files(tmp_path):
    now = 1_796_412_785.0  # 2026-12-04 19:33:05 UTC
    write_events(
        tmp_path / "e2e_events.jsonl",
        "not json",
        start_event("e2e-1", now - 60, latest_end=now + 600),
    )
    assert chaos.running_test(COPY, tmp_path, now) == (
        "memory_leak test from make e2e, started 19:32 UTC"
    )
    assert chaos.running_test("cliens", tmp_path, now) is None  # another host
    assert chaos.running_test(COPY, tmp_path, now + 601) is None  # killed: blocks until latest_end
    write_events(tmp_path / "e2e_events.jsonl", {"event": "finished", "episode_id": "e2e-1",
                                                 "host": COPY, "ts": now})  # fmt: skip
    assert chaos.running_test(COPY, tmp_path, now) is None
    # Records from before this check existed (no latest_end) never block.
    write_events(tmp_path / "demo_events.jsonl", start_event("old", now - 5, latest_end=None))
    assert chaos.running_test(COPY, tmp_path, now) is None
    assert chaos.running_test(COPY, tmp_path / "missing", now) is None


def test_cli_refuses_while_another_test_runs(tmp_path, capsys):
    labels = tmp_path / "labels"
    labels.mkdir()
    args = ["--scenario", "web_down", "--labels", str(labels / "cliens_events.jsonl")]
    assert chaos.main([*args, "--check"]) == 0  # free; --check never starts a fault
    write_events(labels / "demo_events.jsonl",
                 start_event("demo-1", time.time() - 30, latest_end=time.time() + 300))  # fmt: skip
    capsys.readouterr()
    assert chaos.main([*args, "--check"]) == chaos.BUSY_EXIT
    assert chaos.main(args) == chaos.BUSY_EXIT  # refused before anything touches the copy
    assert capsys.readouterr().out.startswith("memory_leak test from the Control Room, started")


def test_episode_without_failure_is_labelled_as_such(tmp_path):
    clock = FakeClock()
    prom = FakeProm(clock, fail_after=10**9, recover_after=0)
    ep = chaos.run_episode(
        chaos.SCENARIOS["memory_leak"], COPY, FakeExecutor(), prom,
        chaos.LabelStore(tmp_path / "e.jsonl"), 60, 0,
        stop_event=FakeStopEvent(clock), clock=clock,
    )  # fmt: skip
    assert ep.failure is None
    stop = [e for e in read_events(tmp_path / "e.jsonl") if e["event"] == "stop"][0]
    assert stop["failure_reached"] is False


def test_copy_executor_targets_only_the_copy_and_caps_it_first():
    calls = []

    def runner(cmd, **_kwargs):
        calls.append(cmd)

    ex = chaos.CliensCopyExecutor(runner=runner)
    ex.prepare(COPY)
    assert calls[0] == ["docker", "update", "--cpus", "2", "--memory", "1700m",
                        "--memory-swap", "1700m", "cliens-prod-local-api-1"]  # fmt: skip
    calls.clear()
    ex.agent_start(COPY, ["leak", "--name", "memory_leak"])
    assert calls[0][:2] == ["docker", "cp"]
    assert calls[1][:5] == ["docker", "exec", "-d", "cliens-prod-local-api-1", "python3"]
    calls.clear()
    ex.stop_web(COPY)
    ex.start_web(COPY)
    assert calls == [["docker", "stop", "cliens-prod-local-web-1"],
                     ["docker", "start", "cliens-prod-local-web-1"]]  # fmt: skip
    for method in (ex.app_container, ex.stop_web, ex.prepare):
        with pytest.raises(ValueError, match="only target 'cliens-local'"):
            method("cliens")  # the live site can never be a test target


# ---------------------------------------------------------------------------
# generate_dataset.py and export_dataset.py
# ---------------------------------------------------------------------------
def test_schedule_covers_every_scenario_within_budget():
    schedule = generate_dataset.build_schedule([COPY], hours=3, seed=1)
    steps = schedule[COPY]
    assert {s.scenario for s in steps[:5]} == set(chaos.SCENARIO_NAMES)
    assert sum(s.minutes for s in steps) <= 3 * 60
    assert all(12 <= s.ramp_min <= 20 and s.target == COPY for s in steps)


def test_schedule_varies_the_order_between_targets():
    schedule = generate_dataset.build_schedule(["t1", "t2"], hours=3, seed=1)
    first = [s.scenario for s in schedule["t1"][:4]]
    second = [s.scenario for s in schedule["t2"][:4]]
    assert first != second


def test_export_collects_aligned_rows_and_writes_csv(tmp_path):
    seen = []

    def fake_fetch(_prom, expr, start, end, step):
        seen.append(expr)
        if expr.startswith("pmims:cpu_utilisation:ratio{"):
            return [{"metric": {"host": COPY}, "values": [[start, "0.5"], [start + step, "NaN"]]}]
        if expr.startswith("pmims:app_up{"):
            return [{"metric": {"host": COPY}, "values": [[start, "1"]]}]
        return []

    rows = export_dataset.collect("http://prom", 1000, 1030, 15, fetch=fake_fetch, hosts="cliens.*")
    assert rows[(990, COPY)] == {"cpu": 0.5, "app_up": 1.0}  # start aligned to step
    assert 'pmims:app_up{host=~"cliens.*"}' in seen  # only the CLIENS hosts are exported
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
    two = {(0, COPY): {"cpu": 0.1}, (15, COPY): {"cpu": 0.2}}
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
    (proc / str(pid) / "cmdline").write_bytes(b"uvicorn\x00app.main:app")
    assert not agent.is_agent_process(pid, proc)  # PID reused by another process: never kill
    assert not agent.is_agent_process(2**22 + 12345, proc)


def test_schedule_can_put_missing_scenarios_first():
    first = ["web_down", "service_crash"]
    schedule = generate_dataset.build_schedule(["t1", "t2"], hours=3, seed=3, first=first)
    assert [s.scenario for s in schedule["t1"][:2]] == first
    assert [s.scenario for s in schedule["t2"][:2]] == first[::-1]
    assert {s.scenario for s in schedule["t1"][:5]} == set(chaos.SCENARIO_NAMES)


def test_tee_writes_to_every_stream():
    import io

    a, b = io.StringIO(), io.StringIO()
    tee = generate_dataset.Tee(a, b)
    tee.write("hello\n")
    tee.flush()
    assert a.getvalue() == b.getvalue() == "hello\n"


def test_schedule_can_be_limited_to_some_scenarios():
    allowed = ["memory_leak", "cpu_spike", "web_down"]
    schedule = generate_dataset.build_schedule([COPY], hours=3, seed=1, scenarios=allowed)
    steps = schedule[COPY]
    assert {s.scenario for s in steps} == set(allowed)
    assert {s.scenario for s in steps[:3]} == set(allowed)  # each once before any repeats


def test_slow_database_touches_only_the_copys_database_and_always_uncaps_it():
    calls = []

    def runner(cmd, **_kw):
        calls.append(cmd)
        return SimpleNamespace(stdout="16" if cmd[:2] == ["docker", "info"] else "")

    ex = chaos.CliensCopyExecutor(runner=runner)
    chaos.SCENARIOS["slow_database"].start(ex, COPY, 600)
    db = "cliens-prod-local-db-1"
    assert calls[1] == ["docker", "update", "--cpus", "0.5", db]  # after the API's usual cap
    assert calls[2][:2] == ["docker", "cp"] and calls[2][3] == f"{db}:/tmp/pmims_slow_db.sh"
    assert calls[3][:6] == ["docker", "exec", "-d", db, "bash", "/tmp/pmims_slow_db.sh"]  # noqa: S108 - inside the db container
    ramp, workers, deadline = calls[3][7:]
    assert ramp == "600" and workers == str(chaos.SLOW_DB_MAX_WORKERS) and int(deadline) > 600
    calls.clear()
    chaos.SCENARIOS["slow_database"].stop(ex, COPY)
    assert calls == [
        ["docker", "exec", db, "bash", "/tmp/pmims_slow_db.sh", "stop"],  # noqa: S108
        ["docker", "info", "--format", "{{.NCPU}}"],
        ["docker", "update", "--cpus", "16", db],  # every CPU: `--cpus 0` would be a no-op
    ]
    with pytest.raises(ValueError):
        ex.slow_db_start("cliens", 600, 900)  # never the live site


def test_slow_db_script_is_cpu_only_bounded_and_tagged():
    script = (chaos.REPO / "chaos" / "slow_db.sh").read_text()
    assert "statement_timeout=60000" in script and "PGAPPNAME=$APP" in script
    assert "pg_cancel_backend" in script and "deadline" in script
    for forbidden in ("INSERT", "UPDATE ", "DELETE", "DROP", "CREATE", "LOCK"):
        assert forbidden not in script  # no table is ever touched
