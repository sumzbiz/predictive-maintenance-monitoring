#!/usr/bin/env python3
"""PMIMS chaos orchestrator - run ONE failure test on the CLIENS production copy and label it.

ONLY the copy on this PC (host `cliens-local`, Cliens-main `npm run prod:up`) can be targeted:
the executor refuses every other host, so the live site is never touched by a test.

An episode:
  1. `start`     the fault starts (a gradual ramp, or normal running before a sudden fault) (label)
  2. `failure`   Prometheus shows the HARD failure condition for the first time         (label)
                 (memory >= 95 % or an OOM kill, CPU >= 90 %, API down, site not answering)
  3. the failure is held for --hold-minutes (so the alarms and automatic fixes can act)
  4. `stop`      the fault is removed                                                   (label)
  5. `recovered` the host is healthy again                                              (label)
  6. `finished`  this test is over: the copy is free for the next one

Label events are appended to data/labels/cliens_events.jsonl. The ML pipeline uses them as
ground truth: "failure" gives the exact failure time, so we can measure how many minutes
BEFORE it a model raised its prediction (the lead time).

One test at a time: a test does not start while another one (from any label file: the
Control Room, `make e2e`, data generation) is still running on the copy (`running_test`).

Examples:
  python3 chaos/run.py --scenario memory_leak
  python3 chaos/run.py --scenario web_down --ramp-minutes 1 --hold-minutes 3

Standard library only. Grafana credentials (for the episode annotation) are read from .env.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

UTC = dt.UTC

REPO = Path(__file__).resolve().parent.parent
AGENT = REPO / "chaos" / "agent.py"
SLOW_DB = REPO / "chaos" / "slow_db.sh"
SLOW_DB_MAX_WORKERS = 16  # concurrent burners at the end of the ramp (calibrated on the copy)
DEFAULT_LABELS = REPO / "data" / "labels" / "cliens_events.jsonl"
SCENARIO_NAMES = ("memory_leak", "cpu_spike", "slow_database", "service_crash", "web_down")
COPY_HOST = "cliens-local"  # the only host a test may target
RECOVERY_WAIT_S = 600.0  # after the fault is removed, wait up to 10 min for the host to recover
BUSY_EXIT = 3  # exit code: another test is still running on the copy (one test at a time)
# Who started a test, by the label file it writes (for the "another test is running" message).
LABEL_SOURCES = {
    "demo_events.jsonl": "the Control Room",
    "e2e_events.jsonl": "make e2e",
    "cliens_events.jsonl": "make chaos / data-gen",
}


def log(message: str) -> None:
    print(dt.datetime.now().strftime("%H:%M:%S"), message, flush=True)


# ---------------------------------------------------------------------------
# Executor: HOW commands reach the copy. Scenarios only use these primitives.
# ---------------------------------------------------------------------------
class CliensCopyExecutor:
    """The CLIENS production copy on this PC (compose project `cliens-prod-local`).

    Every container name is a constant below; the target must be `cliens-local`, so nothing
    a caller passes can reach another container, and the live site (on AWS) is unreachable
    from here by construction. Before a fault starts the copy's API is capped like the t3.small
    the real site runs on (`make up` applies the same cap when it starts the copy), so a memory
    leak can never take this PC's memory and the ratios mean what they mean on the real host.
    Not offered: a disk fill (the copy's disk is Docker Desktop's own, shared with every other
    project) and a gradual service degradation (CLIENS has no fault switch: crashes are sudden).
    """

    env = "cliens-local"
    data_dir = "/tmp"  # noqa: S108 - inside the copy's API container
    agent_path = "/tmp/pmims_agent.py"  # noqa: S108 - inside the copy's API container
    API = "cliens-prod-local-api-1"
    WEB = "cliens-prod-local-web-1"
    DB = "cliens-prod-local-db-1"
    slow_db_path = "/tmp/pmims_slow_db.sh"  # noqa: S108 - inside the copy's db container
    # During a slow-database test the database gets half a CPU, so the burners compete with the
    # API's own queries (as on a small instance) without loading the whole host like a CPU
    # overload. Calibrated: 1 CPU + 8 burners only reached p95 0.24 s. Afterwards the cap is
    # set to every CPU Docker has: `docker update --cpus 0` is a no-op (0 = "leave as is").
    DB_TEST_CPUS = "0.5"
    # t3.small: 2 vCPUs; 1700 MB for the API leaves ~300 MB of the 2 GiB for db, web, exporters.
    LIMITS = ("--cpus", "2", "--memory", "1700m", "--memory-swap", "1700m")

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.runner = runner

    def docker(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return self.runner(["docker", *args], check=check, capture_output=True, text=True)

    def app_container(self, target: str) -> str:
        if target != COPY_HOST:
            raise ValueError(f"failure tests only target {COPY_HOST!r}, not {target!r}")
        return self.API

    def prepare(self, target: str) -> None:
        self.docker("update", *self.LIMITS, self.app_container(target))

    def agent_start(self, target: str, args: list[str]) -> None:
        """Start the agent detached inside the copy's API (the fault keeps running)."""
        container = self.app_container(target)
        self.docker("cp", str(AGENT), f"{container}:{self.agent_path}")  # /tmp resets on restart
        self.docker("exec", "-d", container, "python3", self.agent_path, *args)

    def agent_stop(self, target: str, name: str) -> None:
        container = self.app_container(target)
        self.docker(
            "exec", container, "python3", self.agent_path, "stop", "--name", name, check=False
        )

    def slow_db_start(self, target: str, ramp_s: float, deadline_s: float) -> None:
        """Start chaos/slow_db.sh detached in the copy's database (CPU-heavy queries)."""
        self.app_container(target)  # validates the target
        self.docker("update", "--cpus", self.DB_TEST_CPUS, self.DB)
        self.docker("cp", str(SLOW_DB), f"{self.DB}:{self.slow_db_path}")
        self.docker(
            "exec", "-d", self.DB, "bash", self.slow_db_path, "start",
            str(int(ramp_s)), str(SLOW_DB_MAX_WORKERS), str(int(deadline_s)),
        )  # fmt: skip

    def slow_db_stop(self, target: str) -> None:
        self.app_container(target)
        self.docker("exec", self.DB, "bash", self.slow_db_path, "stop", check=False)
        self.docker("update", "--cpus", self.docker_cpus(), self.DB, check=False)

    def docker_cpus(self) -> str:
        """Every CPU of the Docker host (= no cap); 2 if it cannot be read."""
        out = self.docker("info", "--format", "{{.NCPU}}", check=False)
        text = (getattr(out, "stdout", "") or "").strip()
        return text if text.isdigit() and int(text) > 0 else "2"

    def stop_app(self, target: str) -> None:
        self.docker("stop", self.app_container(target))

    def start_app(self, target: str) -> None:
        self.docker("start", self.app_container(target), check=False)

    def stop_web(self, target: str) -> None:
        self.app_container(target)  # validates the target
        self.docker("stop", self.WEB)

    def start_web(self, target: str) -> None:
        self.app_container(target)
        self.docker("start", self.WEB, check=False)


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Scenario:
    name: str
    failure_expr: str  # PromQL, formatted with host=...; any result = failure
    default_hold_minutes: float
    description: str
    # Sudden: normal running for the whole "ramp", then the part simply stops. No build-up, so
    # nothing to predict: these tests measure detection + automatic fix, and are kept out of
    # the classifier's training (scripts/cliens_train.py).
    sudden: bool = False

    def failure_query(self, host: str) -> str:
        return self.failure_expr.format(host=host)

    def start(self, ex, target: str, ramp_s: float) -> None:
        ex.prepare(target)  # cap the copy's API like the real t3.small first
        ramp = ["--ramp-seconds", str(int(ramp_s))]
        if self.name == "memory_leak":
            ex.agent_start(target, ["leak", "--name", self.name, *ramp])
        elif self.name == "cpu_spike":
            ex.agent_start(target, ["cpu", "--name", self.name, *ramp])
        elif self.name == "slow_database":
            ex.slow_db_start(target, ramp_s, max_runtime_s(ramp_s, self.default_hold_minutes * 60))

    def on_ramp_end(self, ex, target: str) -> None:
        """The sudden faults happen at the end of the ramp."""
        if self.name == "service_crash":
            ex.stop_app(target)
        elif self.name == "web_down":
            ex.stop_web(target)

    def stop(self, ex, target: str) -> None:
        if self.name == "service_crash":
            ex.start_app(target)
        elif self.name == "web_down":
            ex.start_web(target)
        elif self.name == "slow_database":
            ex.slow_db_stop(target)
        else:
            ex.agent_stop(target, self.name)


SCENARIOS = {
    "memory_leak": Scenario(
        "memory_leak",
        'pmims:memory_utilisation:ratio{{host="{host}"}} >= 0.95'
        ' or pmims:oom_events:increase1m{{host="{host}"}} > 0',
        0,  # the kernel's OOM killer ends this failure by itself
        "a process in the API allocating memory until it is OOM-killed",
    ),
    "cpu_spike": Scenario(
        "cpu_spike",
        'pmims:cpu_utilisation:ratio{{host="{host}"}} >= 0.9',
        6,  # > 5 min, so the reactive CpuSaturated alert (for: 5m) could fire for comparison
        "CPU load in the API rising to 100 % of the host's 2 vCPUs",
    ),
    "slow_database": Scenario(
        "slow_database",
        'pmims:http_latency_p95:seconds{{host="{host}"}} >= 1'
        ' or pmims:http_error_ratio:rate1m{{host="{host}"}} >= 0.05',
        5,
        "heavy queries piling up in the database until the API answers in over a second",
    ),
    "service_crash": Scenario(
        "service_crash",
        'pmims:app_up{{host="{host}"}} == 0',
        3,
        "the API process stops (sudden, like a crash)",
        sudden=True,
    ),
    "web_down": Scenario(
        "web_down",
        'min by (host) (probe_success{{host="{host}"}}) == 0',
        3,  # CliensSiteDown needs 1 min; the automatic restart_web then has time to act
        "the public web server (Caddy) stops while the API keeps running",
        sudden=True,
    ),
}


# ---------------------------------------------------------------------------
# Prometheus, labels, Grafana
# ---------------------------------------------------------------------------
class Prometheus:
    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")

    def query(self, expr: str) -> list[dict]:
        url = f"{self.url}/api/v1/query?" + urllib.parse.urlencode({"query": expr})
        with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 - operator URL
            return json.loads(resp.read())["data"]["result"]

    def is_true(self, expr: str) -> bool:
        try:
            return bool(self.query(expr))
        except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as exc:
            log(f"  prometheus query failed: {exc}")
            return False


class LabelStore:
    """Append-only JSON-lines file of episode events (thread-safe)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def write(self, event: str, episode: Episode, ts: float, **extra) -> None:
        record = {
            "event": event,
            "episode_id": episode.episode_id,
            "scenario": episode.scenario,
            "host": episode.host,
            "env": episode.env,
            "ts": round(ts, 3),
            "time": dt.datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds"),
            **extra,
        }
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip()
    return env


def annotate_grafana(url: str, env: dict[str, str], ep: Episode) -> None:
    """Best effort: mark the episode on the Grafana dashboards (region annotation)."""
    if not url or not ep.start or not ep.recovered_or_stop:
        return
    body = {
        "time": int(ep.start * 1000),
        "timeEnd": int(ep.recovered_or_stop * 1000),
        "tags": ["pmims", "chaos", ep.scenario, ep.host],
        "text": f"chaos {ep.scenario} on {ep.host}"
        + (f" (failure at {ep.failure_iso})" if ep.failure else " (no failure reached)"),
    }
    token = base64.b64encode(
        f"{env.get('GRAFANA_ADMIN_USER', 'admin')}:{env.get('GRAFANA_ADMIN_PASSWORD', '')}".encode()
    ).decode()
    request = urllib.request.Request(  # noqa: S310 - operator URL
        f"{url.rstrip('/')}/api/annotations",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Basic {token}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10):  # noqa: S310
            pass
    except (urllib.error.URLError, TimeoutError) as exc:
        log(f"  grafana annotation skipped: {exc}")


# ---------------------------------------------------------------------------
# One episode
# ---------------------------------------------------------------------------
@dataclass
class Episode:
    scenario: str
    host: str
    env: str
    ramp_s: float
    hold_s: float
    episode_id: str = ""
    start: float | None = None
    failure: float | None = None
    stop: float | None = None
    recovered: float | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def recovered_or_stop(self) -> float | None:
        return self.recovered or self.stop

    @property
    def failure_iso(self) -> str:
        return dt.datetime.fromtimestamp(self.failure or 0, UTC).strftime("%H:%M:%S UTC")


def max_runtime_s(ramp_s: float, hold_s: float) -> float:
    """The longest run_episode can take: the wait for the failure (until its deadline), the
    hold, the recovery wait, plus a minute for the docker commands."""
    return ramp_s + max(300.0, 0.5 * ramp_s) + hold_s + RECOVERY_WAIT_S + 60.0


def running_test(host: str, labels_dir: Path, now: float | None = None) -> str | None:
    """Describe another failure test that is still running on `host`, or return None.

    One test at a time: two at once mix their effects, alerts and labels (it happened on
    2026-12-04: a Control Room test during an end-to-end test). Every way of starting a test
    writes its events to a label file in `labels_dir`, so one look covers all of them.
    A test runs from its `start` until its `finished` (or `recovered`) event. If its process
    was killed, it counts only until the `latest_end` its start event announced, so a killed
    test cannot block the copy for longer than it could have run.
    """
    now = time.time() if now is None else now
    running: dict[str, dict] = {}
    for path in sorted(labels_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]:
            try:
                ev = json.loads(line)
                if ev["host"] != host:
                    continue
                if ev["event"] == "start" and "latest_end" in ev:
                    running[ev["episode_id"]] = {**ev, "file": path.name}
                elif ev["event"] in ("recovered", "finished"):
                    running.pop(ev["episode_id"], None)
            except (ValueError, KeyError, TypeError):
                continue  # a broken or foreign line
    for ev in sorted(running.values(), key=lambda e: e["ts"], reverse=True):
        if float(ev["latest_end"]) > now:
            since = dt.datetime.fromtimestamp(float(ev["ts"]), UTC).strftime("%H:%M UTC")
            source = LABEL_SOURCES.get(ev["file"], ev["file"])
            return f"{ev['scenario']} test from {source}, started {since}"
    return None


def run_episode(
    scenario: Scenario,
    target: str,
    ex,
    prom: Prometheus,
    labels: LabelStore,
    ramp_s: float,
    hold_s: float,
    *,
    poll_s: float = 15,
    stop_event: threading.Event | None = None,
    clock: Callable[[], float] = time.time,
) -> Episode:
    """Run one episode end to end. The fault is ALWAYS removed, even on errors/Ctrl-C."""
    stop_event = stop_event or threading.Event()
    ep = Episode(scenario.name, target, ex.env, ramp_s, hold_s)
    ep.start = clock()
    ep.episode_id = f"{ex.env}-{target}-{scenario.name}-{int(ep.start)}"
    query = scenario.failure_query(target)
    healthy_query = f'pmims:app_up{{host="{target}"}} == 1 unless ({query})'
    # `latest_end`: until when other processes treat the copy as busy if this one gets killed.
    latest_end = round(ep.start + max_runtime_s(ramp_s, hold_s), 3)
    labels.write(
        "start", ep, ep.start, ramp_seconds=ramp_s, hold_seconds=hold_s, latest_end=latest_end
    )
    log(f"[{target}] {scenario.name}: start (ramp {ramp_s / 60:.1f} min, hold {hold_s / 60:.1f})")

    try:
        scenario.start(ex, target, ramp_s)
        # Wait for the hard failure. Give up if it has not happened well after the ramp.
        deadline = ep.start + ramp_s + max(300.0, 0.5 * ramp_s)
        ramp_done = False
        while not stop_event.is_set() and clock() < deadline:
            if not ramp_done and clock() - ep.start >= ramp_s:
                scenario.on_ramp_end(ex, target)
                ramp_done = True
            if prom.is_true(query):
                ep.failure = clock()
                labels.write("failure", ep, ep.failure, lead_from_start_s=ep.failure - ep.start)
                minutes = (ep.failure - ep.start) / 60
                log(f"[{target}] {scenario.name}: FAILURE after {minutes:.1f} min")
                break
            stop_event.wait(poll_s)
        if ep.failure is None:
            ep.notes.append("failure condition not reached")
            log(f"[{target}] {scenario.name}: failure condition NOT reached")
        elif scenario.sudden:
            # Hold the failure, but if something repairs it first (the automatic fix), end the
            # test there: `recovered` then marks the real end of the outage (to within a poll),
            # not the end of the hold time.
            hold_until = clock() + hold_s
            while not stop_event.is_set() and clock() < hold_until:
                stop_event.wait(min(poll_s, hold_until - clock()))
                if not prom.is_true(query):
                    ep.notes.append("repaired before the hold time ended")
                    log(f"[{target}] {scenario.name}: repaired by something else (auto-fix?)")
                    break
        else:
            stop_event.wait(hold_s)
    finally:
        scenario.stop(ex, target)
        ep.stop = clock()
        labels.write("stop", ep, ep.stop, failure_reached=ep.failure is not None)
        log(f"[{target}] {scenario.name}: stopped")

    # Recovery: app up and the failure condition gone (max 10 min).
    recovery_deadline = ep.stop + RECOVERY_WAIT_S
    while not stop_event.is_set() and clock() < recovery_deadline:
        if prom.is_true(healthy_query):
            ep.recovered = clock()
            labels.write("recovered", ep, ep.recovered, recovery_s=ep.recovered - ep.stop)
            log(f"[{target}] {scenario.name}: recovered after {ep.recovered - ep.stop:.0f} s")
            break
        stop_event.wait(poll_s)
    # Also after Stop/Ctrl-C (no recovery wait then): the copy is free for the next test.
    # Not written after an error: the copy then stays "busy" until `latest_end`.
    labels.write("finished", ep, clock())
    return ep


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def make_executor(env: str = "cliens-local") -> CliensCopyExecutor:
    """The only environment failure tests run in: the CLIENS copy on this PC."""
    if env != "cliens-local":
        raise ValueError(f"unknown environment {env!r}: tests only run on the CLIENS copy")
    return CliensCopyExecutor()


def install_signal_handlers(stop_event: threading.Event) -> None:
    def handler(signum, _frame):
        log(f"signal {signum}: stopping the running fault, please wait...")
        stop_event.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one labelled chaos episode.")
    parser.add_argument("--scenario", required=True, choices=SCENARIO_NAMES)
    parser.add_argument("--target", default=COPY_HOST, choices=[COPY_HOST])
    parser.add_argument("--env", default="cliens-local", choices=["cliens-local"])
    parser.add_argument("--ramp-minutes", type=float, default=10)
    parser.add_argument("--hold-minutes", type=float, help="default depends on the scenario")
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--grafana", default="http://localhost:3000")
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--env-file", type=Path, default=REPO / ".env")
    parser.add_argument(
        "--check",
        action="store_true",
        help=f"only check that no other test is running on the target (exit {BUSY_EXIT} if one is)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    busy = running_test(args.target, args.labels.parent)
    if busy:
        print(busy, flush=True)  # first line of the output: the Control Room shows it
        log(f"not started: another test is still running on {args.target}; one at a time")
        return BUSY_EXIT
    if args.check:
        return 0
    scenario = SCENARIOS[args.scenario]
    hold = scenario.default_hold_minutes if args.hold_minutes is None else args.hold_minutes
    stop_event = threading.Event()
    install_signal_handlers(stop_event)
    ep = run_episode(
        scenario,
        args.target,
        make_executor(args.env),
        Prometheus(args.prometheus),
        LabelStore(args.labels),
        args.ramp_minutes * 60,
        hold * 60,
        stop_event=stop_event,
    )
    annotate_grafana(args.grafana, load_env(args.env_file), ep)
    print(json.dumps({k: v for k, v in vars(ep).items() if v not in (None, [])}, indent=2))
    return 0 if ep.failure else 1


if __name__ == "__main__":
    sys.exit(main())
