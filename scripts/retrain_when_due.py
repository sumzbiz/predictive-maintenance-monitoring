"""Retrain when it is due: weekly, or sooner when the drift guard says the data has moved.

Run every 3 hours by the Windows task (make retrain-task). It decides; scripts/retrain.sh does
the work (export -> train -> promote only if better), exactly as `make retrain`.

    due when:  a week has passed since the last retrain                     ("weekly")
         or:   ModelDriftPersistent fires for a host (drift for 6 hours)    ("drift")
               and the last retrain is at least a day old (no retrain loop:
               if the new model is not better, production stays and we wait)

The time of the last retrain is kept in data/logs/last_retrain (Unix seconds), written by
retrain.sh when it finishes. Stdlib only.

    python scripts/retrain_when_due.py            # decide, and retrain if due
    python scripts/retrain_when_due.py --dry-run  # only print the decision
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STAMP = REPO / "data" / "logs" / "last_retrain"
LOG = REPO / "data" / "logs" / "retrain.log"
PROMETHEUS = os.getenv("PROMETHEUS_URL", "http://localhost:9090")
WEEK_S = 7 * 86400
DRIFT_MIN_GAP_S = 86400
DRIFT_QUERY = 'ALERTS{alertname="ModelDriftPersistent",alertstate="firing"}'


def last_retrain(stamp: Path = STAMP, log: Path = LOG) -> float | None:
    """The stamp file, or (retrains from before it existed) the last "===== done" in the log."""
    try:
        return float(stamp.read_text().strip())
    except (OSError, ValueError):
        pass
    try:
        done = [
            ln
            for ln in log.read_text(encoding="utf-8").splitlines()
            if ln.startswith("===== done ")
        ]
    except OSError:
        return None
    if not done:
        return None
    iso = done[-1].split()[2]  # ===== done 2026-11-29T11:42:10Z =====
    return calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))


def drifting_hosts(prometheus: str = PROMETHEUS) -> list[str] | None:
    """Hosts with ModelDriftPersistent firing, or None if Prometheus is not reachable."""
    url = f"{prometheus}/api/v1/query?" + urllib.parse.urlencode({"query": DRIFT_QUERY})
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 (fixed local URL)
            result = json.load(resp)["data"]["result"]
    except (OSError, ValueError, KeyError):
        return None
    return sorted({r["metric"].get("host", "?") for r in result})


def decide(now: float, last: float | None, drifting: list[str] | None) -> tuple[bool, str]:
    """(retrain?, why) - a pure function, unit-tested."""
    if drifting is None:
        return (
            False,
            "Prometheus is not reachable - nothing to train on (start the system: make up)",
        )
    age = None if last is None else now - last
    if age is None or age >= WEEK_S:
        return True, "weekly retrain" if age is not None else "no retrain recorded yet"
    if drifting and age >= DRIFT_MIN_GAP_S:
        return True, f"drift for 6 hours on {', '.join(drifting)}"
    if drifting:
        hours = (DRIFT_MIN_GAP_S - age) / 3600
        return (
            False,
            f"drift on {', '.join(drifting)}, but the last retrain is recent (wait {hours:.0f} h)",
        )
    return False, f"not due (last retrain {age / 86400:.1f} days ago, no persistent drift)"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="only print the decision")
    args = parser.parse_args()
    due, why = decide(time.time(), last_retrain(), drifting_hosts())
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} retrain-when-due: {why}"
    print(line)
    if args.dry_run or not due:
        return 0
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as log:
        log.write(line + "\n")
    env = {**os.environ, "RETRAIN_REASON": why}
    # a fixed script of this repo, no user input in the command line
    script = str(REPO / "scripts" / "retrain.sh")
    return subprocess.call(["bash", script], cwd=REPO, env=env)  # noqa: S603, S607


if __name__ == "__main__":
    sys.exit(main())
