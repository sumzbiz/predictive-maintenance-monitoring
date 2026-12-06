"""The test buttons: start one failure test on the CLIENS production copy on this PC.

Safety rules (enforced here, tested):
  * only when DEMO_ENABLED=true (docker-compose.yml)
  * only the 4 known scenarios and the ONE known target, the copy (cliens-local) - the live
    site cannot be chosen; nothing typed by the user reaches a command line, the arguments
    come from these fixed tables (chaos/run.py refuses any other target as well)
  * one test at a time, also across tools: before starting, chaos/run.py --check is asked
    whether a test started elsewhere (make e2e, make chaos, data generation) is still running
  * Stop sends SIGTERM, and chaos/run.py then removes the fault
  * test episodes are written to data/labels/demo_events.jsonl, which training excludes
    (like the end-to-end tests), so clicking buttons never pollutes the dataset

It runs the same tool as `make chaos` (chaos/run.py), so a test is a real experiment on the
copy: a leak or a load builds up gradually inside its API container, a crash or an outage of
the web server happens suddenly after a short normal period.
"""

from __future__ import annotations

import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

SCENARIOS = {
    "memory_leak": "Memory leak",
    "cpu_spike": "CPU overload",
    "slow_database": "Slow database",
    "service_crash": "API crash",
    "web_down": "Website down",
}
TARGETS = ("cliens-local",)
# Sudden faults have no build-up to predict: after this short normal period the part stops.
SUDDEN = {"service_crash", "web_down"}
SUDDEN_RAMP_MINUTES = 1.0
BUSY_EXIT = 3  # chaos/run.py's exit code for "another test is still running" (tested equal)


class DemoError(Exception):
    """A demo request that is not allowed right now (message is shown to the user)."""


class DemoRunner:
    def __init__(
        self,
        workdir: Path,
        enabled: bool,
        ramp_minutes: float = 10,
        prometheus: str = "http://prometheus:9090",
        grafana: str = "http://grafana:3000",
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.workdir, self.enabled, self.ramp_minutes = workdir, enabled, ramp_minutes
        self.prometheus, self.grafana = prometheus, grafana
        self.popen, self.run, self.clock = popen, run, clock
        self.proc: subprocess.Popen | None = None
        self.current: dict | None = None

    def ramp_for(self, scenario: str) -> float:
        return SUDDEN_RAMP_MINUTES if scenario in SUDDEN else self.ramp_minutes

    def command(self, scenario: str, target: str) -> list[str]:
        return [
            "python3", "-u", "chaos/run.py",
            "--env", "cliens-local",
            "--scenario", scenario,
            "--target", target,
            "--ramp-minutes", f"{self.ramp_for(scenario):g}",
            "--prometheus", self.prometheus,
            "--grafana", self.grafana,
            "--labels", "data/labels/demo_events.jsonl",
        ]  # fmt: skip

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def other_test(self, scenario: str, target: str) -> str | None:
        """A test started elsewhere that is still running on the copy, or None. chaos/run.py
        decides (`--check`), so the rule lives in one place."""
        try:
            done = self.run(
                [*self.command(scenario, target), "--check"],
                cwd=self.workdir,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None  # chaos/run.py checks again itself before it starts the fault
        if done.returncode != BUSY_EXIT:
            return None
        return (done.stdout.strip().splitlines() or ["a test started elsewhere"])[0]

    def start(self, scenario: str, target: str) -> dict:
        if not self.enabled:
            raise DemoError("Tests are switched off here.")
        if scenario not in SCENARIOS or target not in TARGETS:
            raise DemoError(
                "Unknown scenario, or not the test copy (the live site is never tested)."
            )
        if self.running():
            raise DemoError("A test is already running - wait for it or press Stop.")
        other = self.other_test(scenario, target)
        if other:
            raise DemoError(
                f"Another test is still running on the test copy ({other}). Wait until it ends."
            )
        log_dir = self.workdir / "data" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        # The child gets its own copy of the file descriptor, so ours can be closed right away.
        with (log_dir / "control-room-demo.log").open("a", encoding="utf-8") as log:
            self.proc = self.popen(
                self.command(scenario, target),
                cwd=self.workdir,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        self.current = {
            "scenario": scenario,
            "title": SCENARIOS[scenario],
            "target": target,
            "started": self.clock(),
            "ramp_minutes": self.ramp_for(scenario),
            "sudden": scenario in SUDDEN,
            "stopped_by_user": False,
        }
        return self.status()

    def stop(self) -> bool:
        """Ask chaos/run.py to stop; it removes the fault and records the stop."""
        if not self.running():
            return False
        self.proc.send_signal(signal.SIGTERM)
        self.current["stopped_by_user"] = True
        return True

    def status(self) -> dict:
        if self.current is None:
            return {"running": False, "enabled": self.enabled}
        elapsed = self.clock() - self.current["started"]
        return {
            **self.current,
            "running": self.running(),
            "enabled": self.enabled,
            "elapsed_s": round(elapsed),
            "progress": min(1.0, elapsed / (self.current["ramp_minutes"] * 60)),
            "exit_code": None if self.proc is None else self.proc.poll(),
        }
