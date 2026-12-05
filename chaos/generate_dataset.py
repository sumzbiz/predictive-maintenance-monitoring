#!/usr/bin/env python3
"""Generate a labelled training dataset on the CLIENS copy: normal running + repeated failure tests.

The copy (host cliens-local) runs one schedule; with --targets several hosts would run in
parallel (one thread each, different scenario order), but the copy is the only allowed target.
Each schedule step is:

    normal period (random 8-14 min)  ->  chaos episode (ramp random 12-20 min, hold, recovery)

Randomised ramp lengths matter: if every leak took exactly 15 minutes, a model could learn
"the clock" instead of the shape of the signals. Every scenario runs at least once per target
before any repeats. When the schedule is done, the metrics are exported to data/cliens/raw/
with export_dataset.py.

  python3 chaos/generate_dataset.py --hours 3          # ~3 h, then export
  python3 chaos/generate_dataset.py --dry-run          # only print the schedule
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import export_dataset  # noqa: E402
import run as chaos  # noqa: E402

RECOVERY_ALLOWANCE_MIN = 4  # typical time from "stop" until healthy again


@dataclass
class Step:
    target: str
    scenario: str
    gap_min: float  # normal period before the episode
    ramp_min: float
    hold_min: float

    @property
    def minutes(self) -> float:
        return self.gap_min + self.ramp_min + self.hold_min + RECOVERY_ALLOWANCE_MIN


def build_schedule(
    targets: list[str],
    hours: float,
    seed: int,
    first: list[str] | None = None,
    scenarios: list[str] | None = None,
) -> dict[str, list[Step]]:
    """Per target: scenario steps until the time budget is used up.

    `first`: scenarios to run at the start of the first lap (e.g. the ones still missing from
    the dataset), so they are covered even if the run is interrupted.
    """
    rng = random.Random(seed)  # noqa: S311 - reproducible schedule, not crypto
    names = [n for n in (scenarios or chaos.SCENARIO_NAMES) if n in chaos.SCENARIO_NAMES]
    first = [n for n in (first or []) if n in names]
    schedule: dict[str, list[Step]] = {}
    for i, target in enumerate(targets):
        steps: list[Step] = []
        used = 0.0
        order: list[str] = []
        lap = 0
        while True:
            if not order:  # a new lap: every scenario once, in a shuffled order
                order = names[:]
                rng.shuffle(order)
                if i % 2 == 1:  # second target: different order from the first
                    order.reverse()
                if lap == 0 and first:
                    head = first if i % 2 == 0 else first[::-1]
                    order = head + [n for n in order if n not in head]
                lap += 1
            name = order.pop(0)
            step = Step(
                target=target,
                scenario=name,
                gap_min=round(rng.uniform(8, 14), 1),
                ramp_min=round(rng.uniform(12, 20), 1),
                hold_min=chaos.SCENARIOS[name].default_hold_minutes,
            )
            if steps and used + step.minutes > hours * 60:
                break
            steps.append(step)
            used += step.minutes
        schedule[target] = steps
    return schedule


def run_target(
    steps: list[Step],
    ex,
    prom: chaos.Prometheus,
    labels: chaos.LabelStore,
    stop_event: threading.Event,
    results: list,
    offset_min: float = 0.0,
    grafana: tuple[str, dict[str, str]] = ("", {}),
) -> None:
    stop_event.wait(offset_min * 60)
    for step in steps:
        chaos.log(f"[{step.target}] normal period {step.gap_min} min")
        if stop_event.wait(step.gap_min * 60):
            return
        # A test started elsewhere (e.g. the Control Room) during the normal period: wait for it.
        while busy := chaos.running_test(step.target, labels.path.parent):
            chaos.log(f"[{step.target}] waiting: another test is running ({busy})")
            if stop_event.wait(60):
                return
        ep = chaos.run_episode(
            chaos.SCENARIOS[step.scenario],
            step.target,
            ex,
            prom,
            labels,
            step.ramp_min * 60,
            step.hold_min * 60,
            stop_event=stop_event,
        )
        results.append(ep)
        chaos.annotate_grafana(grafana[0], grafana[1], ep)
        if stop_event.is_set():
            return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a labelled chaos dataset.")
    parser.add_argument("--hours", type=float, default=3.0)
    parser.add_argument("--targets", default=chaos.COPY_HOST)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--env", default="cliens-local", choices=["cliens-local"])
    parser.add_argument(
        "--scenarios", default=",".join(chaos.SCENARIO_NAMES), help="comma list (default: all)"
    )
    parser.add_argument("--export-out", type=Path, help="CSV path for the final export")
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--grafana", default="http://localhost:3000")
    parser.add_argument("--labels", type=Path, default=chaos.DEFAULT_LABELS)
    parser.add_argument("--first", default="", help="scenarios to run first, e.g. cpu_spike")
    parser.add_argument("--log-file", type=Path, help="also append all output to this file")
    parser.add_argument("--dry-run", action="store_true", help="print the schedule and exit")
    args = parser.parse_args(argv)
    if args.log_file:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        sys.stdout = Tee(sys.stdout, args.log_file.open("a", encoding="utf-8"))

    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    first = [s.strip() for s in args.first.split(",") if s.strip()]
    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    schedule = build_schedule(targets, args.hours, args.seed, first, scenarios)
    for target, steps in schedule.items():
        total = sum(s.minutes for s in steps)
        print(f"{target}: {len(steps)} episodes, ~{total:.0f} min")
        for s in steps:
            print(f"   {json.dumps(asdict(s))}")
    if args.dry_run:
        return 0

    ex = chaos.make_executor(args.env)
    prom = chaos.Prometheus(args.prometheus)
    labels = chaos.LabelStore(args.labels)
    stop_event = threading.Event()
    chaos.install_signal_handlers(stop_event)
    started = time.time()
    results: list[chaos.Episode] = []
    grafana = (args.grafana, chaos.load_env(chaos.REPO / ".env"))
    threads = [
        threading.Thread(
            target=run_target,
            # stagger several targets by 3 min so their episodes do not start together
            args=(steps, ex, prom, labels, stop_event, results, 3.0 * i, grafana),
            name=target,
        )
        for i, (target, steps) in enumerate(schedule.items())
    ]
    for t in threads:
        t.start()
    while any(t.is_alive() for t in threads):  # join with a timeout so signals are handled
        for t in threads:
            t.join(timeout=1)

    reached = sum(1 for ep in results if ep.failure)
    chaos.log(f"episodes: {len(results)}, failure reached: {reached}")

    chaos.log("final normal period: 10 min")
    stop_event.wait(600)
    chaos.log(f"run took {(time.time() - started) / 3600:.2f} h; exporting ALL labelled episodes")
    # No --start/--end: the exporter covers every episode in the labels file (earlier runs
    # included); gaps when nothing was running simply produce no rows.
    export_args = ["--prometheus", args.prometheus, "--env", args.env, "--labels", str(args.labels)]
    if args.export_out:
        export_args += ["--out", str(args.export_out)]
    return export_dataset.main(export_args)


class Tee:
    """Write to several streams at once (console + log file)."""

    def __init__(self, *streams) -> None:
        self.streams = streams

    def write(self, text: str) -> int:
        for stream in self.streams:
            stream.write(text)
        return len(text)

    def flush(self) -> None:
        for stream in self.streams:
            stream.flush()


if __name__ == "__main__":
    sys.exit(main())
