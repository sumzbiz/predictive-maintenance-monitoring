#!/usr/bin/env python3
"""PMIMS chaos agent - runs ON a target host and injects one fault, gradually.

It is copied onto the target and started by the orchestrator (chaos/run.py):
locally with `docker exec` into the simulated host, on AWS with SSM Run Command.
Standard library only and Python 3.9 compatible, so it runs on any host with python3.

Every fault RAMPS UP over --ramp-seconds instead of switching on at once. Real failures
build up slowly (a leak, a filling disk, a growing load), and that build-up is exactly
what the ML models learn to recognise before the hard failure point.

Sub-commands (all limited by --max-seconds as a safety net if the orchestrator dies):
  cpu    CPU load rising from --start-util to --end-util of the host's CPU capacity (stress-ng)
  leak   a process that keeps allocating memory until --target-ratio of the memory limit
  fill   files written to --dir until the filesystem is --target-ratio full
  fault  writes the sample app's fault file: error rate and latency rising (service degrades)
  stop   stops a running sub-command (by --name) and lets it clean up after itself

Usage:
  python3 agent.py cpu  --name cpu_spike --ramp-seconds 900
  python3 agent.py stop --name cpu_spike
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

STATE_DIR = Path(os.environ.get("PMIMS_CHAOS_DIR", "/tmp/pmims-chaos"))  # noqa: S108
MB = 1024 * 1024


# ---------------------------------------------------------------------------
# Small, pure helpers (unit-tested)
# ---------------------------------------------------------------------------
def ramp(start: float, end: float, elapsed: float, duration: float) -> float:
    """Linear ramp from `start` to `end` over `duration` seconds, then stay at `end`."""
    if duration <= 0:
        return end
    fraction = min(max(elapsed / duration, 0.0), 1.0)
    return start + (end - start) * fraction


def cpu_capacity(cpu_max: Path = Path("/sys/fs/cgroup/cpu.max"), cpus: int | None = None) -> float:
    """CPUs available to us: the cgroup v2 quota if one is set (a container), else all CPUs."""
    count = cpus or os.cpu_count() or 1
    try:
        quota, period = cpu_max.read_text().split()[:2]
        if quota != "max":
            return min(int(quota) / int(period), float(count))
    except (OSError, ValueError):
        pass
    return float(count)


def cpu_plan(target_util: float, capacity: float) -> tuple[int, int]:
    """(workers, load %) so that the workers together use target_util x capacity CPUs."""
    workers = max(1, math.ceil(capacity))
    load = round(max(target_util, 0.0) * capacity / workers * 100)
    return workers, min(100, max(1, load))


def memory_limit_bytes(
    memory_max: Path = Path("/sys/fs/cgroup/memory.max"), meminfo: Path = Path("/proc/meminfo")
) -> int:
    """Memory limit of our cgroup (container), or the host's total memory if unlimited."""
    try:
        value = memory_max.read_text().strip()
        if value != "max":
            return int(value)
    except (OSError, ValueError):
        pass
    for line in meminfo.read_text().splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("cannot determine the memory limit")


def memory_used_bytes(
    memory_current: Path = Path("/sys/fs/cgroup/memory.current"),
    meminfo: Path = Path("/proc/meminfo"),
) -> int:
    """Memory currently used by our cgroup, or by the whole host."""
    try:
        return int(memory_current.read_text().strip())
    except (OSError, ValueError):
        pass
    info = {}
    for line in meminfo.read_text().splitlines():
        key, _, rest = line.partition(":")
        info[key] = int(rest.split()[0]) * 1024
    return info["MemTotal"] - info["MemAvailable"]


def fill_bytes_needed(total: int, used: int, target_ratio: float) -> int:
    """Bytes to write so that the filesystem reaches target_ratio usage."""
    return max(0, int(total * target_ratio) - used)


# ---------------------------------------------------------------------------
# Process bookkeeping: a state file per running fault, and clean shutdown on SIGTERM
# ---------------------------------------------------------------------------
class Fault:
    """Context for one running fault: writes its state file and cleans up on exit."""

    def __init__(self, name: str, cleanup_paths: list[str] | None = None) -> None:
        self.name = name
        self.cleanup_paths = [Path(p) for p in (cleanup_paths or [])]
        self.state_file = STATE_DIR / f"{name}.json"
        self.stopping = False

    def __enter__(self) -> Fault:
        # Own process group, so `stop` can terminate us together with our children.
        # (fails harmlessly if we already lead a session, e.g. as PID 1 in a helper container)
        with contextlib.suppress(OSError):
            os.setsid()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        # The cleanup paths are stored too: if this process dies without cleaning up (killed,
        # or its container restarted), `stop` can still remove what it left behind.
        state = {
            "pid": os.getpid(),
            "started": time.time(),
            "cleanup": [str(p) for p in self.cleanup_paths],
        }
        self.state_file.write_text(json.dumps(state))
        signal.signal(signal.SIGTERM, self._on_signal)
        signal.signal(signal.SIGINT, self._on_signal)
        log(f"{self.name}: started (pid {os.getpid()})")
        return self

    def _on_signal(self, _signum, _frame) -> None:
        self.stopping = True

    def sleep(self, seconds: float) -> None:
        """Sleep in small steps so a stop request is handled quickly."""
        end = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < end:
            time.sleep(min(0.5, max(0.0, end - time.monotonic())))

    def __exit__(self, *_exc) -> None:
        remove_paths(self.cleanup_paths)
        self.state_file.unlink(missing_ok=True)
        log(f"{self.name}: stopped and cleaned up")


def remove_paths(paths: list[Path]) -> None:
    """Delete the files/folders a fault created (only paths the fault itself registered)."""
    for path in paths:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink()


def is_agent_process(pid: int, proc: Path = Path("/proc")) -> bool:
    """True if `pid` is alive AND is this agent. After a container restart a stale PID can
    belong to a different process, which must never be killed."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # exists, owned by someone else: check its command line below
    try:
        cmdline = (proc / str(pid) / "cmdline").read_bytes()
    except OSError:
        return not proc.exists()  # no /proc (not Linux): trust the PID
    return b"agent" in cmdline


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), message, flush=True)


# ---------------------------------------------------------------------------
# Fault implementations
# ---------------------------------------------------------------------------
def _burn(load_percent: int, seconds: float) -> None:  # pragma: no cover - runs in a child
    """Fallback CPU burner (only if stress-ng is missing): busy for load% of every 100 ms."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        busy_until = time.monotonic() + 0.1 * load_percent / 100
        while time.monotonic() < busy_until:
            pass
        time.sleep(0.1 * (100 - load_percent) / 100)


def run_cpu(args: argparse.Namespace) -> None:
    capacity = cpu_capacity()
    stress_ng = shutil.which("stress-ng")
    log(f"cpu: capacity {capacity:.2f} CPUs, using {'stress-ng' if stress_ng else 'python'}")
    with Fault(args.name) as fault:
        start = time.monotonic()
        while not fault.stopping and time.monotonic() - start < args.max_seconds:
            elapsed = time.monotonic() - start
            util = ramp(args.start_util, args.end_util, elapsed, args.ramp_seconds)
            workers, load = cpu_plan(util, capacity)
            step = args.step_seconds
            if stress_ng and _stress_ng_step(stress_ng, workers, load, step, fault):
                continue
            if stress_ng:  # stress-ng failed: do not retry it in a tight loop
                log("cpu: stress-ng failed, falling back to the python burner")
                stress_ng = None
            _python_burn_step(workers, load, step, fault)


def _stress_ng_step(binary: str, workers: int, load: int, step: int, fault: Fault) -> bool:
    """One step of stress-ng; True if it ran normally."""
    cmd = [binary, "--cpu", str(workers), "--cpu-load", str(load), "--timeout", f"{step}s"]
    # stress-ng needs a writable working directory; the app's /app is read-only for us.
    cmd += ["--temp-path", str(STATE_DIR), "--quiet"]
    proc = subprocess.Popen(cmd)
    while proc.poll() is None:
        if fault.stopping:
            proc.terminate()
        time.sleep(0.5)
    return proc.returncode == 0 or fault.stopping


def _python_burn_step(workers: int, load: int, step: int, fault: Fault) -> None:
    procs = [multiprocessing.Process(target=_burn, args=(load, step)) for _ in range(workers)]
    for p in procs:
        p.start()
    for p in procs:
        while p.is_alive():
            if fault.stopping:
                p.terminate()
            p.join(0.5)


def run_leak(args: argparse.Namespace) -> None:
    limit = memory_limit_bytes()
    to_leak = max(MB, int(limit * args.target_ratio) - memory_used_bytes())
    rate = to_leak / max(args.ramp_seconds, 1)  # bytes per second
    log(f"leak: limit {limit // MB} MB, leaking {to_leak // MB} MB at {rate / MB:.2f} MB/s")
    leaked: list[bytes] = []  # kept referenced on purpose: this IS the leak
    total = 0
    with Fault(args.name) as fault:
        start = time.monotonic()
        while not fault.stopping and time.monotonic() - start < args.max_seconds:
            # Keep leaking at the same rate after the ramp: the process grows until the
            # kernel's OOM killer stops it, like a real leak.
            want = int(rate * (time.monotonic() - start))
            if want > total:
                leaked.append(b"\x01" * (want - total))  # written bytes -> really resident
                total = want
            fault.sleep(1)


def run_fill(args: argparse.Namespace) -> None:
    target_dir = Path(args.dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(target_dir)
    to_write = fill_bytes_needed(usage.total, usage.used, args.target_ratio)
    rate = to_write / max(args.ramp_seconds, 1)
    log(f"fill: {target_dir} {usage.total // MB} MB, writing {to_write // MB} MB")
    chunk = b"pmims chaos disk fill - simulated runaway log file\n" * (MB // 52)
    written, index = 0, 0
    with Fault(args.name, cleanup_paths=[str(target_dir)]) as fault:
        start = time.monotonic()
        while not fault.stopping and time.monotonic() - start < args.max_seconds:
            want = min(to_write, int(rate * (time.monotonic() - start)))
            try:
                while written + len(chunk) <= want and not fault.stopping:
                    # Files look like rotated logs, which is what really fills disks.
                    with open(target_dir / f"app-{index // 8:04d}.log", "ab") as fh:
                        fh.write(chunk)
                    written += len(chunk)
                    index += 1
            except OSError as exc:  # disk full: that is the failure we wanted
                log(f"fill: write failed ({exc.strerror}); holding")
                written = to_write
            fault.sleep(1)


def run_fault(args: argparse.Namespace) -> None:
    fault_file = Path(args.file)
    fault_file.parent.mkdir(parents=True, exist_ok=True)
    with Fault(args.name, cleanup_paths=[str(fault_file)]) as fault:
        start = time.monotonic()
        while not fault.stopping and time.monotonic() - start < args.max_seconds:
            elapsed = time.monotonic() - start
            payload = {
                "error_rate": round(ramp(0.0, args.error_rate, elapsed, args.ramp_seconds), 4),
                "extra_latency_ms": round(ramp(0.0, args.latency_ms, elapsed, args.ramp_seconds)),
            }
            tmp = fault_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload))
            tmp.replace(fault_file)  # atomic: the app never reads a half-written file
            fault.sleep(5)


def run_stop(args: argparse.Namespace) -> int:
    state_file = STATE_DIR / f"{args.name}.json"
    try:
        state = json.loads(state_file.read_text())
        pid = int(state["pid"])
    except (OSError, ValueError, KeyError):
        log(f"stop: {args.name} is not running")
        return 0
    leftovers = [Path(p) for p in state.get("cleanup", [])]
    if not is_agent_process(pid):
        # Died without cleaning up (e.g. its container was restarted): clean up for it.
        remove_paths(leftovers)
        state_file.unlink(missing_ok=True)
        log(f"stop: {args.name} was not running; removed its leftovers")
        return 0
    os.kill(pid, signal.SIGTERM)  # the fault cleans up its own files on SIGTERM
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        if not is_agent_process(pid):
            log(f"stop: {args.name} stopped")
            return 0
        time.sleep(0.5)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)  # did not stop in time: kill its whole process group
    remove_paths(leftovers)  # it had no chance to clean up after SIGKILL
    state_file.unlink(missing_ok=True)
    log(f"stop: {args.name} killed")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--name", required=True, help="fault name (used by `stop`)")
        p.add_argument("--ramp-seconds", type=float, default=900)
        p.add_argument("--max-seconds", type=float, default=7200, help="safety limit")

    cpu = sub.add_parser("cpu", help="rising CPU load")
    add_common(cpu)
    cpu.add_argument("--start-util", type=float, default=0.3)
    cpu.add_argument("--end-util", type=float, default=1.0)
    cpu.add_argument("--step-seconds", type=int, default=20)

    leak = sub.add_parser("leak", help="memory leak")
    add_common(leak)
    leak.add_argument("--target-ratio", type=float, default=1.05)

    fill = sub.add_parser("fill", help="disk fill")
    add_common(fill)
    fill.add_argument("--dir", required=True)
    fill.add_argument("--target-ratio", type=float, default=0.99)

    fault = sub.add_parser("fault", help="degrade the sample app via its fault file")
    add_common(fault)
    fault.add_argument("--file", required=True)
    fault.add_argument("--error-rate", type=float, default=0.3)
    fault.add_argument("--latency-ms", type=float, default=400)

    stop = sub.add_parser("stop", help="stop a running fault")
    stop.add_argument("--name", required=True)
    stop.add_argument("--timeout", type=float, default=20)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {"cpu": run_cpu, "leak": run_leak, "fill": run_fill, "fault": run_fault}
    if args.command == "stop":
        return run_stop(args)
    handlers[args.command](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
