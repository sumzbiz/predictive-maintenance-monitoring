#!/usr/bin/env python3
"""PMIMS chaos orchestrator - run ONE chaos episode against one target and label it.

An episode:
  1. `start`     the fault starts ramping up on the target                 (label event)
  2. `failure`   Prometheus shows the HARD failure condition for the first time (label event)
                 (same thresholds as the classic alerts: disk >= 95 %, memory >= 95 % or an
                 OOM kill, CPU >= 90 %, app down)
  3. the failure is held for --hold-minutes (so reactive alerts can fire, for comparison)
  4. `stop`      the fault is removed                                       (label event)
  5. `recovered` the host is healthy again                                  (label event)

Label events are appended to data/labels/chaos_events.jsonl. The ML phase uses them as ground
truth: "failure" gives the exact failure time, so we can measure how many minutes BEFORE it a
model raised its prediction (the lead time).

Examples:
  python3 chaos/run.py --scenario disk_fill --target target-1
  python3 chaos/run.py --scenario cpu_spike --target target-2 --ramp-minutes 3 --hold-minutes 1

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

UTC = dt.timezone.utc  # noqa: UP017 - dt.UTC needs Python 3.11; AWS hosts have 3.9

REPO = Path(__file__).resolve().parent.parent
AGENT = REPO / "chaos" / "agent.py"
DEFAULT_LABELS = REPO / "data" / "labels" / "chaos_events.jsonl"
SCENARIO_NAMES = ("disk_fill", "memory_leak", "cpu_spike", "service_crash")


def log(message: str) -> None:
    print(dt.datetime.now().strftime("%H:%M:%S"), message, flush=True)


# ---------------------------------------------------------------------------
# Executors: HOW commands reach a target. Scenarios only use these primitives, so the same
# scenarios run locally (docker) and on AWS (SSM Run Command, added in Phase 5).
# ---------------------------------------------------------------------------
class LocalDockerExecutor:
    """Targets are containers: pmims-<target>-app (the simulated host)."""

    env = "local"
    data_dir = "/data"
    image = "pmims/sample-app:local"
    agent_path = "/tmp/pmims_agent.py"  # noqa: S108 - path inside the target container

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.runner = runner

    def docker(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return self.runner(["docker", *args], check=check, capture_output=True, text=True)

    @staticmethod
    def app_container(target: str) -> str:
        return f"pmims-{target}-app"

    @staticmethod
    def volume(target: str) -> str:
        return f"pmims-local_{target.replace('-', '')}-data"  # target-1 -> target1-data

    def agent_start(self, target: str, args: list[str]) -> None:
        """Start the agent detached inside the target (the fault keeps running)."""
        container = self.app_container(target)
        self.docker("cp", str(AGENT), f"{container}:{self.agent_path}")  # /tmp resets on restart
        self.docker("exec", "-d", container, "python3", self.agent_path, *args)

    def agent_stop(self, target: str, name: str) -> None:
        container = self.app_container(target)
        self.docker(
            "exec", container, "python3", self.agent_path, "stop", "--name", name, check=False
        )

    def helper_start(self, target: str, name: str, args: list[str]) -> None:
        """Run the agent in a separate container that shares the target's data disk.

        Used for disk fill: files on the tmpfs "disk" are RAM, and RAM is charged to the
        cgroup that writes it. Writing from the app container would also fill its 256 MB
        memory limit and mix two failure types. A helper keeps the scenarios independent,
        and it is realistic: on a real host the runaway writer is often another process.
        """
        helper = f"pmims-chaos-{target}-{name}"
        self.docker("rm", "-f", helper, check=False)
        self.docker(
            "create", "--rm", "--name", helper,
            "--no-healthcheck",  # the app image's health check does not apply to the helper
            "--label", "pmims.project=pmims", "--label", f"pmims.host={target}",
            "--label", "pmims.role=chaos",
            "-v", f"{self.volume(target)}:{self.data_dir}",
            self.image, "python3", self.agent_path, *args,
        )  # fmt: skip
        self.docker("cp", str(AGENT), f"{helper}:{self.agent_path}")
        self.docker("start", helper)

    def helper_stop(self, target: str, name: str) -> None:
        # SIGTERM -> the agent deletes its files, then the container removes itself (--rm).
        self.docker("stop", "-t", "30", f"pmims-chaos-{target}-{name}", check=False)

    def stop_app(self, target: str) -> None:
        self.docker("stop", self.app_container(target))

    def start_app(self, target: str) -> None:
        self.docker("start", self.app_container(target), check=False)


class CliensLocalExecutor(LocalDockerExecutor):
    """The CLIENS local production copy (`npm run prod:up` in Cliens-main) - NEVER the live site.

    The only target is host `cliens-local`, i.e. the copy's API container. Before a fault starts
    the container is capped like the t3.small the real site runs on (`docker update`, undone by
    recreating the container), so a memory leak can never take this PC's memory. Not offered:
    disk_fill (the copy's disk is Docker Desktop's own, shared with every other project) and
    the gradual service degradation (CLIENS has no fault switch: the crash is sudden).
    """

    env = "cliens-local"
    data_dir = "/tmp"  # noqa: S108 - inside the copy's API container
    API = "cliens-prod-local-api-1"
    # t3.small: 2 vCPUs; 1700 MB for the API leaves ~300 MB of the 2 GiB for db, web, exporters.
    LIMITS = ("--cpus", "2", "--memory", "1700m", "--memory-swap", "1700m")

    def app_container(self, target: str) -> str:
        if target != "cliens-local":
            raise ValueError(f"the CLIENS executor only targets 'cliens-local', not {target!r}")
        return self.API

    def prepare(self, target: str) -> None:
        self.docker("update", *self.LIMITS, self.app_container(target))

    def helper_start(self, target: str, name: str, args: list[str]) -> None:
        raise ValueError("disk_fill is not run against CLIENS (shared Docker Desktop disk)")

    def helper_stop(self, target: str, name: str) -> None:
        """Nothing to stop: helper_start never starts anything here."""


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Scenario:
    name: str
    failure_expr: str  # PromQL, formatted with host=...; any result = failure
    default_hold_minutes: float
    description: str

    def failure_query(self, host: str) -> str:
        return self.failure_expr.format(host=host)

    def start(self, ex, target: str, ramp_s: float) -> None:
        ramp = ["--ramp-seconds", str(int(ramp_s))]
        if getattr(ex, "env", None) == "cliens-local":
            ex.prepare(target)  # cap the copy's API like the real t3.small first
            if self.name == "service_crash":
                return  # no fault switch in CLIENS: the API simply dies at the end of the ramp
        if self.name == "disk_fill":
            args = ["fill", "--name", self.name, "--dir", f"{ex.data_dir}/logs/archive", *ramp]
            ex.helper_start(target, self.name, args)
        elif self.name == "memory_leak":
            ex.agent_start(target, ["leak", "--name", self.name, *ramp])
        elif self.name == "cpu_spike":
            ex.agent_start(target, ["cpu", "--name", self.name, *ramp])
        elif self.name == "service_crash":
            fault_file = f"{ex.data_dir}/chaos/fault.json"
            ex.agent_start(target, ["fault", "--name", self.name, "--file", fault_file, *ramp])

    def on_ramp_end(self, ex, target: str) -> None:
        """service_crash: after degrading for the whole ramp, the service dies."""
        if self.name == "service_crash":
            if ex.env != "cliens-local":
                ex.agent_stop(target, self.name)  # removes the fault file first
            ex.stop_app(target)

    def stop(self, ex, target: str) -> None:
        if self.name == "disk_fill":
            ex.helper_stop(target, self.name)
        elif self.name == "service_crash":
            ex.start_app(target)
            if ex.env != "cliens-local":
                ex.agent_stop(target, self.name)
        else:
            ex.agent_stop(target, self.name)


SCENARIOS = {
    "disk_fill": Scenario(
        "disk_fill",
        'pmims:disk_utilisation:ratio{{host="{host}"}} >= 0.95',
        3,
        "files written to the data disk until it is 99 % full",
    ),
    "memory_leak": Scenario(
        "memory_leak",
        'pmims:memory_utilisation:ratio{{host="{host}"}} >= 0.95'
        ' or pmims:oom_events:increase1m{{host="{host}"}} > 0',
        0,  # the kernel's OOM killer ends this failure by itself
        "a process allocating memory until it is OOM-killed",
    ),
    "cpu_spike": Scenario(
        "cpu_spike",
        'pmims:cpu_utilisation:ratio{{host="{host}"}} >= 0.9',
        6,  # > 5 min, so the reactive CpuSaturated alert (for: 5m) fires for comparison
        "CPU load rising to 100 % of the host's CPU (stress-ng)",
    ),
    "service_crash": Scenario(
        "service_crash",
        'pmims:app_up{{host="{host}"}} == 0',
        3,
        "rising error rate and latency, then the service process dies",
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
    labels.write("start", ep, ep.start, ramp_seconds=ramp_s, hold_seconds=hold_s)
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
        else:
            stop_event.wait(hold_s)
    finally:
        scenario.stop(ex, target)
        ep.stop = clock()
        labels.write("stop", ep, ep.stop, failure_reached=ep.failure is not None)
        log(f"[{target}] {scenario.name}: stopped")

    # Recovery: app up and the failure condition gone (max 10 min).
    recovery_deadline = ep.stop + 600
    while not stop_event.is_set() and clock() < recovery_deadline:
        if prom.is_true(healthy_query):
            ep.recovered = clock()
            labels.write("recovered", ep, ep.recovered, recovery_s=ep.recovered - ep.stop)
            log(f"[{target}] {scenario.name}: recovered after {ep.recovered - ep.stop:.0f} s")
            break
        stop_event.wait(poll_s)
    return ep


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
class AwsSsmExecutor:
    """Targets are EC2 instances: commands go through AWS SSM Run Command (no SSH).

    The agent is downloaded from the deploy bundle in S3 and started as a transient systemd
    unit (`systemd-run`), so it runs on the HOST (host-level CPU/memory/disk metrics) and is
    independent of the SSM agent process. The scenarios are unchanged: the same primitives as
    the local executor (helper_* = agent_* here: /data is a real filesystem, not RAM).
    """

    env = "aws"
    data_dir = "/data"
    agent_path = "/opt/pmims/agent.py"

    def __init__(
        self,
        bucket: str,
        instance_ids: dict[str, str],
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        poll_s: float = 2,
    ) -> None:
        self.bucket = bucket
        self.instance_ids = instance_ids
        self.runner = runner
        self.poll_s = poll_s

    def aws(self, *args: str) -> str:
        done = self.runner(
            ["aws", *args, "--output", "json"], check=True, capture_output=True, text=True
        )
        return done.stdout

    def shell(self, target: str, command: str, wait: bool = True) -> str:
        """Run one shell command on the target; return its output (raises if it failed)."""
        instance = self.instance_ids[target]
        params = json.dumps({"commands": [command]})
        sent = json.loads(
            self.aws(
                "ssm",
                "send-command",
                "--document-name",
                "AWS-RunShellScript",
                "--instance-ids",
                instance,
                "--parameters",
                params,
                "--comment",
                f"pmims chaos on {target}",
            )  # fmt: skip
        )
        command_id = sent["Command"]["CommandId"]
        if not wait:
            return ""
        for _ in range(int(120 / self.poll_s)):
            time.sleep(self.poll_s)
            try:
                inv = json.loads(
                    self.aws(
                        "ssm",
                        "get-command-invocation",
                        "--command-id",
                        command_id,
                        "--instance-id",
                        instance,
                    )  # fmt: skip
                )
            except subprocess.CalledProcessError:
                continue  # invocation not registered yet
            if inv["Status"] in ("Success", "Failed", "Cancelled", "TimedOut"):
                if inv["Status"] != "Success":
                    raise RuntimeError(
                        f"{target}: {inv['Status']}: {inv.get('StandardErrorContent')}"
                    )
                return inv.get("StandardOutputContent", "")
        raise RuntimeError(f"{target}: command {command_id} did not finish")

    def agent_start(self, target: str, args: list[str]) -> None:
        import shlex

        name = args[args.index("--name") + 1]
        unit = f"pmims-chaos-{name}"
        self.shell(
            target,
            f"aws s3 cp --quiet s3://{self.bucket}/deploy/current/chaos/agent.py {self.agent_path}"
            f" && (systemctl stop {unit} 2>/dev/null; systemctl reset-failed {unit} 2>/dev/null;"
            f" systemd-run --unit={unit} --collect python3 {self.agent_path} {shlex.join(args)})",
        )

    def agent_stop(self, target: str, name: str) -> None:
        try:
            self.shell(
                target,
                f"python3 {self.agent_path} stop --name {name}; "
                f"systemctl stop pmims-chaos-{name} 2>/dev/null; true",
            )
        except RuntimeError as exc:
            log(f"  agent stop on {target} failed: {exc}")

    def helper_start(self, target: str, name: str, args: list[str]) -> None:
        self.agent_start(target, args)

    def helper_stop(self, target: str, name: str) -> None:
        self.agent_stop(target, name)

    def stop_app(self, target: str) -> None:
        self.shell(target, "docker stop -t 10 pmims-app")

    def start_app(self, target: str) -> None:
        self.shell(target, "docker start pmims-app || true")


def terraform_outputs(env_dir: Path = REPO / "infra" / "envs" / "dev") -> dict:
    done = subprocess.run(
        ["terraform", f"-chdir={env_dir}", "output", "-json"],
        check=True,
        capture_output=True,
        text=True,
    )
    return {k: v["value"] for k, v in json.loads(done.stdout).items()}


def discover_targets(runner=subprocess.run) -> dict[str, str]:
    """PmimsHost tag -> instance id of the running PMIMS targets (EC2 API, no Terraform)."""
    done = runner(
        ["aws", "ec2", "describe-instances", "--output", "json", "--filters",
         "Name=tag:Project,Values=pmims", "Name=tag:Role,Values=target",
         "Name=instance-state-name,Values=running"],
        check=True, capture_output=True, text=True,
    )  # fmt: skip
    found = {}
    for reservation in json.loads(done.stdout)["Reservations"]:
        for inst in reservation["Instances"]:
            tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
            found[tags["PmimsHost"]] = inst["InstanceId"]
    return found


def make_executor(env: str):
    """local: Docker. aws: SSM - from a laptop via the Terraform outputs, or ON the monitoring
    server (no Terraform there) via PMIMS_BUCKET + EC2 tag discovery."""
    if env == "local":
        return LocalDockerExecutor()
    if env == "cliens-local":
        return CliensLocalExecutor()
    import os

    if os.getenv("PMIMS_BUCKET"):
        return AwsSsmExecutor(os.environ["PMIMS_BUCKET"], discover_targets())
    outputs = terraform_outputs()
    return AwsSsmExecutor(outputs["artifacts_bucket"], outputs["target_instance_ids"])


def install_signal_handlers(stop_event: threading.Event) -> None:
    def handler(signum, _frame):
        log(f"signal {signum}: stopping the running fault, please wait...")
        stop_event.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one labelled chaos episode.")
    parser.add_argument("--scenario", required=True, choices=SCENARIO_NAMES)
    parser.add_argument("--target", default="target-1")
    parser.add_argument("--env", default="local", choices=["local", "aws", "cliens-local"])
    parser.add_argument("--ramp-minutes", type=float, default=10)
    parser.add_argument("--hold-minutes", type=float, help="default depends on the scenario")
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--grafana", default="http://localhost:3000")
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--env-file", type=Path, default=REPO / ".env")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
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
