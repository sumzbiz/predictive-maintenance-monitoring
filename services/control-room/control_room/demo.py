"""The "Try it" buttons: start one chaos experiment on a simulated server (LOCAL stack only).

Safety rules (enforced here, tested):
  * only when DEMO_ENABLED=true (docker-compose.local.yml; never set on AWS)
  * only the 4 known scenarios and the 2 known servers - nothing typed by the user reaches a
    command line, the arguments come from these fixed tables
  * one demo at a time; Stop sends SIGTERM, and chaos/run.py then removes the fault
  * demo episodes are written to data/labels/demo_events.jsonl, which training excludes
    (like smoke / end-to-end tests), so clicking buttons never pollutes the dataset

It runs the same tool as `make chaos` (chaos/run.py), so a demo is a real experiment: the fault
builds up gradually inside the target container, exactly as in the measured episodes.
"""

from __future__ import annotations

import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

SCENARIOS = {
    "disk_fill": "Fill the disk",
    "memory_leak": "Memory leak",
    "cpu_spike": "CPU overload",
    "service_crash": "App crash",
}
TARGETS = ("target-1", "target-2")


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
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.workdir, self.enabled, self.ramp_minutes = workdir, enabled, ramp_minutes
        self.prometheus, self.grafana = prometheus, grafana
        self.popen, self.clock = popen, clock
        self.proc: subprocess.Popen | None = None
        self.current: dict | None = None

    def command(self, scenario: str, target: str) -> list[str]:
        return [
            "python3", "-u", "chaos/run.py",
            "--scenario", scenario,
            "--target", target,
            "--ramp-minutes", f"{self.ramp_minutes:g}",
            "--prometheus", self.prometheus,
            "--grafana", self.grafana,
            "--labels", "data/labels/demo_events.jsonl",
        ]  # fmt: skip

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, scenario: str, target: str) -> dict:
        if not self.enabled:
            raise DemoError("Demos are switched off here (only the local lab allows them).")
        if scenario not in SCENARIOS or target not in TARGETS:
            raise DemoError("Unknown scenario or server.")
        if self.running():
            raise DemoError("A demo is already running - wait for it or press Stop.")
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
            "ramp_minutes": self.ramp_minutes,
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
