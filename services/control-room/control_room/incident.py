"""The "Latest incident" story: fault start -> AI warning -> auto-fix -> outcome.

Built only from records that survive restarts (so it is still right after a reboot):
  * the chaos label files (data/labels/*_events.jsonl): when the fault really started, whether
    and when the failure happened, when the server recovered (ground truth)
  * the Prometheus alert history: when the first predictive alert fired
  * the remediation audit (/actions, restored from its audit file): the first fix decision
Pure functions, unit-tested in tests/test_control_room.py.
"""

from __future__ import annotations

import json
from pathlib import Path

LABEL_FILES = ("demo_events.jsonl", "e2e_events.jsonl", "cliens_events.jsonl")
SOURCES = {
    "demo_events.jsonl": "the test console",
    "e2e_events.jsonl": "an end-to-end test",
    "cliens_events.jsonl": "a dataset experiment",
}
# Faults without a build-up (chaos/run.py `sudden`): nothing to predict, so the story is
# detection + automatic repair + how long the site was down.
SUDDEN = {"service_crash", "web_down"}
STALE_S = 2 * 3600  # a start without stop after 2 h is an interrupted record, not "running"
NEVER = {
    "disk_fill": "the disk never got full",
    "memory_leak": "memory never ran out",
    "cpu_spike": "the CPU never maxed out",
    "slow_database": "the API never got slow",
    "service_crash": "the API never went down",
    "web_down": "the website never went down",
}
PROBLEM = {
    "disk_fill": "The disk started filling up",
    "memory_leak": "A memory leak started",
    "cpu_spike": "A CPU overload started",
    "slow_database": "Heavy queries started piling up in the database",
    "service_crash": "Test started: the API will stop",
    "web_down": "Test started: the web server will stop",
}


def read_episodes(labels_dir: Path, tail_lines: int = 400) -> list[dict]:
    """Episodes (grouped events) from the newest lines of every label file."""
    episodes: dict[str, dict] = {}
    for name in LABEL_FILES:
        path = labels_dir / name
        if not path.exists():
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-tail_lines:]
        for line in lines:
            try:
                ev = json.loads(line)
                ep = episodes.setdefault(
                    ev["episode_id"],
                    {
                        "episode_id": ev["episode_id"],
                        "scenario": ev["scenario"],
                        "host": ev["host"],
                        "source": SOURCES[name],
                    },
                )
                ep[ev["event"]] = float(ev["ts"])
                if ev["event"] == "start":
                    ep["ramp_s"] = float(ev.get("ramp_seconds", 0))
                if ev["event"] == "stop":
                    ep["failure_reached"] = ev.get("failure_reached")
            except (ValueError, KeyError, TypeError):
                continue
    return [e for e in episodes.values() if "start" in e]


def latest(episodes: list[dict]) -> dict | None:
    return max(episodes, key=lambda e: e["start"], default=None)


def first_fix(actions: list[dict], host: str, start: float, until: float) -> dict | None:
    """The first real fix decision for the host during the incident (not skips/bookkeeping)."""
    fixes = [
        a
        for a in actions
        if a.get("host") == host
        and a.get("outcome") in ("success", "dry_run", "failed")
        and a.get("status", "firing") == "firing"
        and start <= float(a.get("ts", 0)) <= until
    ]
    return min(fixes, key=lambda a: a["ts"], default=None)


def summarise(
    ep: dict,
    warned_at: float | None,
    actions: list[dict],
    now: float,
    classic_at: float | None = None,
) -> dict:
    """Milestones + an honest headline for one incident.

    `warned_at`: first predictive alert; `classic_at`: first classic threshold alarm (the
    old way) - both from the Prometheus alert history."""
    start, host, scenario = ep["start"], ep["host"], ep["scenario"]
    failure, ended = ep.get("failure"), ep.get("recovered") or ep.get("stop")
    fix = first_fix(actions, host, start, (ended or now) + 60)
    if warned_at is not None and failure is not None and warned_at > failure + 60:
        warned_at = None  # an alert long after the failure is not an early warning

    milestones = [
        {"key": "start", "label": PROBLEM.get(scenario, "The problem started"), "ts": start}
    ]
    if warned_at is not None:
        milestones.append({"key": "warning", "label": "AI warning", "ts": warned_at})
    if fix is not None:
        label = {
            "success": "Auto-fix applied",
            "dry_run": "Auto-fix (test mode: only written down)",
            "failed": "Auto-fix failed",
        }[fix["outcome"]]
        milestones.append({"key": "fix", "label": label, "ts": float(fix["ts"])})
    if failure is not None:
        milestones.append({"key": "failure", "label": "Server failed", "ts": failure})
    if classic_at is not None:
        milestones.append({"key": "classic", "label": "Old-style alarm rang", "ts": classic_at})
    if ended is not None:
        milestones.append({"key": "end", "label": "Back to normal", "ts": ended})
    milestones.sort(key=lambda m: m["ts"])

    recovered = ep.get("recovered")
    if failure is not None and scenario in SUDDEN:
        repaired = fix is not None and fix["outcome"] == "success" and fix["ts"] >= failure
        outcome = "failed_fixed" if repaired else "failed"
        headline = "Sudden failure, repaired automatically" if repaired else "Sudden failure"
        detail = "Nothing builds up before it, so there was nothing to predict."
        if repaired:
            detail += f" The auto-fix ran {_span(float(fix['ts']) - failure)} after the failure."
        if recovered is not None:
            detail += f" Down for {_span(recovered - failure)} in total."
    elif failure is not None:
        if warned_at is not None and warned_at < failure:
            outcome, headline = "failed_warned", "Server failed, but the AI saw it coming"
            detail = f"The warning came {_span(failure - warned_at)} before the failure."
        else:
            outcome, headline = "failed", "Server failed"
            detail = "There was no early warning this time."
    elif ended is not None:
        if fix is not None and fix["outcome"] == "success":
            outcome, headline = "prevented", "Failure prevented"
            never = NEVER.get(scenario, "no failure happened")
            detail = f"Because of it, {never}."
        else:
            outcome, headline = "no_failure", "Ended without a failure"
            detail = "The experiment was stopped before the server failed."
    elif now - start > STALE_S:
        outcome, headline = "unknown", "Record incomplete"
        detail = "This experiment was interrupted (for example the computer slept)."
    else:
        outcome, headline = "running", "In progress"
        detail = (
            "The fault is still building up."
            if warned_at is not None
            else "Watch the server card: the AI should warn a few minutes after the start."
        )

    steps = []
    if warned_at is not None:
        steps.append(f"The AI warned {_span(warned_at - start)} after the problem began.")
    if fix is not None and warned_at is not None and fix["ts"] >= warned_at:
        steps.append(f"The auto-fix followed {_span(float(fix['ts']) - warned_at)} later.")
    if classic_at is not None and failure is not None and classic_at >= failure:
        classic = f"The old-style alarm rang only {_span(classic_at - failure)} after the failure."
    elif classic_at is not None:
        classic = f"The old-style alarm rang {_span(classic_at - start)} after the start."
    elif failure is not None:
        classic = "The old-style alarm never rang."
    elif outcome in ("prevented", "no_failure"):
        classic = "Old-style alarms only ring once something is already broken: here, never."
    else:
        classic = "Old-style alarms only ring once something is already broken."
    lead = failure - warned_at if failure is not None and warned_at is not None else None
    return {
        "episode_id": ep["episode_id"],
        "host": host,
        "scenario": scenario,
        "source": ep.get("source"),
        "outcome": outcome,
        "headline": headline,
        "detail": " ".join([*steps, detail]),
        "classic": classic,
        "lead_s": lead,
        "warned_after_s": None if warned_at is None else warned_at - start,
        "milestones": milestones,
        "start": start,
        "end": ended or failure or now,
        "running": outcome == "running",
    }


def _span(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f} seconds"
    return f"{seconds / 60:.1f} minutes"
