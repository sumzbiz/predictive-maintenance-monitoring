#!/usr/bin/env python3
"""End-to-end test on the CLIENS copy: fault -> prediction -> alert -> remediation -> recovery.

  python3 scripts/e2e.py --scenario memory_leak            (make e2e SCENARIO=memory_leak)

It runs ONE failure test on the copy (chaos/run.py, host cliens-local) and meanwhile watches:
  * the ML service's risk for the host                    (Prometheus)
  * predictive and reactive alerts for the host           (Prometheus ALERTS)
  * remediation decisions for the host                    (remediation service /actions)
Then prints a timeline and checks the pass criteria:
  1. a PREDICTIVE alert fired before the failure (or the failure was prevented); for the
     sudden faults (service_crash, web_down: nothing builds up) a REACTIVE alert instead,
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
        # The real outage, seen the same way as the failure (to within the 10 s poll): an
        # automatic fix usually ends it long before the test's hold time is over.
        self.failure_query = chaos.SCENARIOS[args.scenario].failure_query(args.target)
        self.down_at: float | None = None
        self.up_at: float | None = None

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
        failing = bool(prom_query(self.args.prometheus, self.failure_query))
        if failing and self.down_at is None:
            self.down_at = time.time()
        elif not failing and self.down_at is not None and self.up_at is None:
            self.up_at = time.time()
        if self.remediation is None:
            url = f"{self.args.remediation}/actions?host={host}&limit=50"
            for record in reversed(get_json(url)):
                # a fix (dry-run or executed), or a notify-only decision: for a failure with
                # no safe automatic fix (slow_database, a traffic surge) notifying IS the action
                decided = record.get("outcome") in ("dry_run", "success", "failed")
                notified = record.get("action") == "notify_only" and record.get("alertname")
                if record["ts"] >= self.started and (decided or notified):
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
    parser.add_argument("--scenario", default="memory_leak", choices=chaos.SCENARIO_NAMES)
    parser.add_argument("--target", default=chaos.COPY_HOST, choices=[chaos.COPY_HOST])
    parser.add_argument("--ramp-minutes", type=float, default=15)
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--ml", default="http://localhost:8010")
    parser.add_argument("--remediation", default="http://localhost:8020")
    parser.add_argument("--grafana", default="http://localhost:3000")
    # The CLIENS production copy on this PC - never the live site.
    parser.add_argument("--env", default="cliens-local", choices=["cliens-local"])
    parser.add_argument(
        "--forecast-only",
        action="store_true",
        help="run without a classifier model (e.g. a new environment before its own training)",
    )
    args = parser.parse_args(argv)

    busy = chaos.running_test(args.target, REPO / "data" / "labels")
    if busy:
        print(f"FAIL: another test is still running on {args.target} ({busy}) - one at a time.")
        return chaos.BUSY_EXIT
    ml = get_json(f"{args.ml}/health")
    rem = get_json(f"{args.remediation}/health")
    if not ml.get("models_loaded") and not args.forecast_only:
        print("FAIL: the ML service has no model loaded - run `make train` first.")
        return 1
    if args.forecast_only:
        print("forecast-only: predictive alerts can only come from the time-to-exhaustion forecast")
    live = args.target in rem.get("live_hosts", []) and args.target not in rem.get(
        "force_dry_run_hosts", []
    )
    mode = "LIVE" if live or not rem["dry_run"] else "DRY-RUN"
    print(f"ML model {ml['model_version']} ({ml['model_source']}); remediation for "
          f"{args.target}: {mode} via {rem['executor']}")  # fmt: skip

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

    # A lead time needs a failure: when the fix prevented it, report when the warning came.
    lead_min = (ep.failure - first_pred) / 60 if ep.failure and first_pred else None
    if lead_min is not None and lead_min <= 0:
        lead_min = None  # the warning came after the failure: no lead time
    warned_after_min = (first_pred - ep.start) / 60 if first_pred else None
    if scenario.sudden:  # nothing to predict: the reactive path must catch it
        checks = {"reactive alert after the failure": bool(first_reac and ep.failure)}
    else:
        checks = {"predictive alert before failure": bool(first_pred and first_pred < deadline)}
    checks |= {
        "remediation action logged": rem_rec is not None,
        "host recovered": ep.recovered is not None,
    }
    print(f"\nmax failure risk: {watcher.max_risk:.0%}")
    if lead_min is not None:
        print(f"lead time (predictive alert -> failure): {lead_min:.1f} min")
    elif warned_after_min is not None and not ep.failure:
        print(f"predictive alert {warned_after_min:.1f} min after the start; no failure followed")
    if first_reac and ep.failure:
        print(f"reactive alert came {(first_reac - ep.failure) / 60:+.1f} min after the failure")
    if rem_rec and ep.failure and rem_rec["ts"] >= ep.failure:
        print(f"automatic fix {(rem_rec['ts'] - ep.failure) / 60:.1f} min after the failure")
    outage_s = watcher.up_at - watcher.down_at if watcher.down_at and watcher.up_at else None
    if outage_s is not None:
        print(f"outage (failure condition true, to within 10 s): {outage_s / 60:.1f} min")
    for name, ok in checks.items():
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")

    report = {
        "scenario": args.scenario,
        "host": args.target,
        "remediation_mode": mode,
        "model_version": ml["model_version"],
        "episode": {k: v for k, v in vars(ep).items() if k != "notes"},
        "predictive_alerts": predictive,
        "reactive_alerts": reactive,
        "remediation": rem_rec,
        "lead_time_min": lead_min,  # None when no failure happened (e.g. the fix prevented it)
        "warned_after_min": warned_after_min,
        "outage_s": outage_s,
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
