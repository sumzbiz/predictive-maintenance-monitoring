#!/usr/bin/env python3
"""End-to-end test: chaos -> prediction -> predictive alert -> remediation -> recovery.

  python3 scripts/e2e.py --scenario disk_fill --target target-1      (make e2e-local)

It runs ONE chaos episode (chaos/run.py) and meanwhile watches:
  * the ML service's risk for the host                    (Prometheus)
  * predictive and reactive alerts for the host           (Prometheus ALERTS)
  * remediation decisions for the host                    (remediation service /actions)
Then prints a timeline and checks the pass criteria:
  1. a PREDICTIVE alert fired before the failure (or the failure was prevented),
  2. the remediation service logged an allowlisted action for it (dry-run or executed),
  3. the host recovered.
A JSON report is written to data/e2e/. Labels go to data/labels/e2e_events.jsonl, NOT into
the training labels.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "chaos"))

import run as chaos  # noqa: E402


def get_json(url: str):
    with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 - local URLs
        return json.loads(resp.read())


def prom_query(prom: str, expr: str) -> list[dict]:
    return get_json(f"{prom}/api/v1/query?" + urllib.parse.urlencode({"query": expr}))["data"][
        "result"
    ]


def clock(ts: float | None) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "-"


class Watcher(threading.Thread):
    """Polls alerts, risk and remediation decisions every 10 s while the episode runs."""

    def __init__(self, args, started: float) -> None:
        super().__init__(daemon=True)
        self.args, self.started = args, started
        self.stop = threading.Event()
        self.first_alert: dict[str, float] = {}  # alertname -> first time seen firing
        self.alert_kind: dict[str, str] = {}
        # Alerts already firing when the test starts are NOT caused by this experiment (found
        # the hard way: a stale false alarm was counted as a 13.6 min "prediction" on AWS).
        # They only count if they resolve and then fire again during the test.
        self.preexisting: set[str] | None = None
        self.max_risk = 0.0
        self.remediation: dict | None = None

    def poll(self) -> None:
        host = self.args.target
        firing = prom_query(self.args.prometheus, f'ALERTS{{alertstate="firing", host="{host}"}}')
        names = {alert["metric"]["alertname"] for alert in firing}
        if self.preexisting is None:
            self.preexisting = set(names)
            if names:
                print(f"  ignoring alerts already firing at the start: {sorted(names)}")
        self.preexisting &= names  # an alert that resolved may count when it fires again
        for alert in firing:
            name = alert["metric"]["alertname"]
            if name in self.preexisting:
                continue
            self.first_alert.setdefault(name, time.time())
            self.alert_kind[name] = alert["metric"].get("kind", "")
        risk = prom_query(
            self.args.prometheus, f'pmims_failure_probability{{host="{host}", failure_type="any"}}'
        )
        if risk:
            self.max_risk = max(self.max_risk, float(risk[0]["value"][1]))
        if self.remediation is None:
            url = f"{self.args.remediation}/actions?host={host}&limit=50"
            for record in reversed(get_json(url)):
                if record["ts"] >= self.started and record.get("outcome") in (
                    "dry_run",
                    "success",
                    "failed",
                ):
                    self.remediation = record
                    break

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.poll()
            except OSError as exc:
                print(f"  (watch error: {exc})")
            self.stop.wait(10)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PMIMS end-to-end test")
    parser.add_argument("--scenario", default="disk_fill", choices=chaos.SCENARIO_NAMES)
    parser.add_argument("--target", default="target-1")
    parser.add_argument("--ramp-minutes", type=float, default=15)
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--ml", default="http://localhost:8010")
    parser.add_argument("--remediation", default="http://localhost:8020")
    parser.add_argument("--grafana", default="http://localhost:3000")
    # cliens-local: the CLIENS local production copy (docs/CLIENS.md), never the live site.
    parser.add_argument("--env", default="local", choices=["local", "aws", "cliens-local"])
    parser.add_argument(
        "--forecast-only",
        action="store_true",
        help="run without a classifier model (e.g. a new environment before its own training)",
    )
    args = parser.parse_args(argv)

    ml = get_json(f"{args.ml}/health")
    rem = get_json(f"{args.remediation}/health")
    if not ml.get("models_loaded") and not args.forecast_only:
        print("FAIL: the ML service has no model loaded - run `make train` first.")
        return 1
    if args.forecast_only:
        print("forecast-only: predictive alerts can only come from the time-to-exhaustion forecast")
    print(f"ML model {ml['model_version']} ({ml['model_source']}); remediation "
          f"{'DRY-RUN' if rem['dry_run'] else 'LIVE'} via {rem['executor']}")  # fmt: skip

    scenario = chaos.SCENARIOS[args.scenario]
    labels = chaos.LabelStore(REPO / "data" / "labels" / "e2e_events.jsonl")
    started = time.time()
    watcher = Watcher(args, started)
    watcher.start()
    stop_event = threading.Event()
    chaos.install_signal_handlers(stop_event)
    ep = chaos.run_episode(
        scenario,
        args.target,
        chaos.make_executor(args.env),
        chaos.Prometheus(args.prometheus),
        labels,
        args.ramp_minutes * 60,
        scenario.default_hold_minutes * 60,
        stop_event=stop_event,
    )
    watcher.stop.set()
    watcher.join()
    watcher.poll()  # one last look
    chaos.annotate_grafana(args.grafana, chaos.load_env(REPO / ".env"), ep)

    predictive = {
        n: t for n, t in watcher.first_alert.items() if watcher.alert_kind[n] == "predictive"
    }
    reactive = {n: t for n, t in watcher.first_alert.items() if watcher.alert_kind[n] == "reactive"}
    first_pred = min(predictive.values()) if predictive else None
    first_reac = min(reactive.values()) if reactive else None
    deadline = ep.failure or (ep.stop or time.time())
    rem_rec = watcher.remediation

    events = [
        (ep.start, f"chaos {args.scenario} started on {args.target}"),
        (first_pred, f"PREDICTIVE alert: {', '.join(sorted(predictive)) or '-'}"),
        (rem_rec["ts"] if rem_rec else None,
         f"remediation {rem_rec['outcome']}: {rem_rec['action']}" if rem_rec else "remediation -"),
        (ep.failure, "FAILURE (hard threshold reached)" if ep.failure else "failure PREVENTED"),
        (first_reac, f"reactive alert: {', '.join(sorted(reactive)) or '-'}"),
        (ep.recovered, "recovered"),
    ]  # fmt: skip
    print("\nTimeline")
    for ts, text in sorted(events, key=lambda e: e[0] or float("inf")):
        print(f"  {clock(ts):>8}  {text}")

    lead_min = (deadline - first_pred) / 60 if first_pred and first_pred < deadline else None
    checks = {
        "predictive alert before failure": bool(first_pred and first_pred < deadline),
        "remediation action logged": rem_rec is not None,
        "host recovered": ep.recovered is not None,
    }
    print(f"\nmax failure risk: {watcher.max_risk:.0%}")
    if lead_min is not None:
        print(f"lead time (predictive alert -> failure): {lead_min:.1f} min")
    if first_reac and ep.failure:
        print(f"reactive alert came {(first_reac - ep.failure) / 60:+.1f} min after the failure")
    for name, ok in checks.items():
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")

    report = {
        "scenario": args.scenario,
        "host": args.target,
        "dry_run": rem["dry_run"],
        "model_version": ml["model_version"],
        "episode": {k: v for k, v in vars(ep).items() if k != "notes"},
        "predictive_alerts": predictive,
        "reactive_alerts": reactive,
        "remediation": rem_rec,
        "lead_time_min": lead_min,
        "max_risk": watcher.max_risk,
        "checks": checks,
    }
    out = REPO / "data" / "e2e" / f"e2e_{args.scenario}_{args.target}_{int(started)}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2))
    print(f"report: {out}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
