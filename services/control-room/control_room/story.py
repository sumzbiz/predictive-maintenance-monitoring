"""Turn raw monitoring data into a story a non-specialist can follow.

Pure functions + one small class, no network: unit-tested in tests/test_control_room.py.

  host_status()  ->  healthy / at_risk / failing (+ a one-line reason) for a server card
  EventLog       ->  the "What is happening" feed: compares each new snapshot with the previous
                     one and writes plain-English sentences for what changed (alert started or
                     cleared, auto-fix taken, server failed, server healthy again)
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

HOST_NAMES = {
    "cliens": "CLIENS website",  # the live site on AWS
    "cliens-local": "CLIENS test copy",  # its production copy on this PC, for failure tests
}
# Alerts Alertmanager holds back for a host the models were never trained on (the
# ModelNotTrainedForHost inhibit rule); the Control Room mirrors that, so it never shows a
# warning nobody was sent.
HELD_BACK_WHEN_UNTRAINED = {"FailurePredicted", "AnomalyDetected"}
# Info-only alerts the remediation service records as "notify only" although nobody is
# notified (severity info): bookkeeping, not decisions, so they are not shown as actions.
BOOKKEEPING_ALERTS = {"ModelNotTrainedForHost"}
# The dead man's switch always fires on purpose (monitoring/prometheus/rules/watchdog.yml):
# not news, never shown.
ALWAYS_FIRING = {"Watchdog"}
FAILURE_NAMES = {
    "disk_fill": "a full disk",
    "memory_leak": "running out of memory",
    "cpu_spike": "a CPU overload",
    "slow_database": "a slow database",
    "service_crash": "an API crash",
    "web_down": "the website going down",
    "unknown": "unusual behaviour",
}
ACTION_TEXT = {
    "clean_old_logs": "freed disk space (unused images, oversized logs)",
    "restart_container": "restarted the API",
    "restart_web": "restarted the web server",
    "notify_only": "notified the team (no automatic fix for this)",
}
# What a waiting fix would do, as a request (Mission Control's approval card)
APPROVAL_TEXT = {
    "clean_old_logs": "free disk space",
    "restart_container": "restart the API",
    "restart_web": "restart the web server",
}
ENDED_NAMES = {  # "<server>: ... has ended"
    "FailurePredicted": "the AI warning",
    "ResourceExhaustionPredicted": "the forecast warning",
    "AnomalyDetected": "the unusual behaviour",
    "ModelDriftDetected": "the data mismatch",
    "ModelNotTrainedForHost": "the learning period",
    "DiskFull": "the disk-full alarm",
    "MemoryExhausted": "the out-of-memory alarm",
    "CpuSaturated": "the CPU alarm",
    "AppDown": "the API-down alarm",
    "CliensSiteDown": "the website-down alarm",
    "CliensSiteUnreachable": "the unreachable-site alarm",
}
HISTORY_S = 6 * 3600  # older auto-fix records are not replayed into the feed
RISK_ALERT = 0.5  # = the FailurePredicted threshold
CRITICAL = 0.95  # = the classic "it has failed" level for disk / memory
HEALTHY_AGAIN_S = 60  # a server must stay healthy this long before we say "healthy again"


def host_name(host: str) -> str:
    return HOST_NAMES.get(host, host)


def failure_name(failure_type: str | None) -> str:
    return FAILURE_NAMES.get(
        failure_type or "unknown", (failure_type or "a failure").replace("_", " ")
    )


def held_back(alerts: list[dict], untrained: set[str]) -> list[dict]:
    """The alerts without those Alertmanager inhibits for hosts the models never saw."""
    return [
        a
        for a in alerts
        if not (a.get("host") in untrained and a["alertname"] in HELD_BACK_WHEN_UNTRAINED)
    ]


def host_status(m: dict, alerts: list[dict]) -> tuple[str, str]:
    """(status, reason) for one server from its metrics `m` and the alerts about it."""
    if m.get("app_up") is None and m.get("cpu") is None:
        return "unknown", "No data from this server yet"
    learning = m.get("trained") is False  # the classifier's risk is not trusted here yet
    reactive = [a for a in alerts if a["kind"] == "reactive" and a["state"] == "firing"]
    if m.get("app_up") == 0:
        return "failing", "The API is down"
    if (m.get("disk") or 0) >= CRITICAL:
        return "failing", "The disk is full"
    if (m.get("memory") or 0) >= CRITICAL:
        return "failing", "Memory is exhausted"
    if reactive:
        return "failing", reactive[0]["summary"] or "A classic alarm is firing"
    predictive = [a for a in alerts if a["kind"] == "predictive" and a["state"] == "firing"]
    if predictive:
        return "at_risk", f"AI warning: {failure_name(predictive[0]['failure_type'])} is coming"
    if not learning and (m.get("risk") or 0) >= RISK_ALERT:
        return "at_risk", "Risk is rising - the AI is watching closely"
    tte = [v for v in (m.get("tte_disk_min"), m.get("tte_memory_min")) if v is not None]
    if tte and min(tte) < 60:
        return "at_risk", "A resource will run out within the hour"
    if learning:
        return "healthy", "Normal - the AI is still learning this site"
    return "healthy", "Everything looks normal"


def describe_alert(alert: dict, started: bool) -> dict:
    """One feed entry for an alert that started firing (or cleared)."""
    host, name = alert.get("host"), alert["alertname"]
    who = host_name(host) if host else "The system"
    if not started:
        what = ENDED_NAMES.get(name, f"the {_plain(name)} alert")
        return {"icon": "✔️", "level": "ok", "text": f"{who}: {what} has ended"}
    if name == "FailurePredicted":
        conf = alert.get("confidence") or ""
        sure = f" ({conf} sure)" if conf else ""
        text = f"AI predicts {failure_name(alert['failure_type'])} on {who} within 30 minutes{sure}"
        return {"icon": "🔮", "level": "warning", "text": text}
    if name == "ResourceExhaustionPredicted":
        resource = alert.get("resource") or "a resource"
        when = alert.get("predicted_time") or "soon"
        return {"icon": "⏳", "level": "warning", "text": f"{who}: {resource} will be full {when}"}
    if name == "AnomalyDetected":
        return {"icon": "👀", "level": "info", "text": f"{who} is behaving unusually"}
    if name == "ModelDriftDetected":
        text = (
            f"{who} no longer looks like the data the AI learnt from - its AI warnings are paused"
        )
        return {"icon": "🧭", "level": "warning", "text": text}
    if name == "ModelNotTrainedForHost":
        text = (
            f"The AI has not learnt {who} yet: its AI warnings are held back,"
            " forecasts and outside checks are on"
        )
        return {"icon": "📚", "level": "info", "text": text}
    if name == "PredictionsStale":
        return {"icon": "⚠️", "level": "warning", "text": "The AI has stopped producing predictions"}
    if alert["kind"] == "reactive":
        detail = alert.get("summary") or _plain(name)
        return {"icon": "🚨", "level": "critical", "text": f"Classic alarm: {detail}"}
    return {"icon": "🔔", "level": "info", "text": f"{who}: {alert.get('summary') or _plain(name)}"}


def describe_action(record: dict) -> dict:
    """One feed entry for a remediation decision (from the remediation service's /actions)."""
    if record.get("host") in (None, "", "unknown"):
        # An alert about PMIMS itself (e.g. TargetDown while the ML service restarts): no host.
        what = record.get("summary") or _plain(record.get("alertname", "an alert"))
        return {"icon": "⏸️", "level": "info", "text": f"PMIMS: {what} - the team is notified"}
    who = host_name(record.get("host", ""))
    action = ACTION_TEXT.get(record.get("action", ""), record.get("action", "an action"))
    outcome = record.get("outcome")
    by = record.get("decided_by")
    if outcome == "success" and by:
        text = f"Fix on {who}, approved by {by}: {action} - done"
        return {"icon": "🛠️", "level": "ok", "text": text}
    if outcome == "success":
        return {"icon": "🛠️", "level": "ok", "text": f"Auto-fix on {who}: {action} - done"}
    if outcome == "awaiting_approval":
        ask = APPROVAL_TEXT.get(record.get("action"), action)
        text = f"{who}: a fix is ready ({ask}) and waits for your approval"
        return {"icon": "✋", "level": "warning", "text": text}
    if outcome == "rejected":
        text = f"{who}: the fix was rejected{f' by {by}' if by else ''} - nothing changed"
        return {"icon": "✋", "level": "info", "text": text}
    if outcome == "expired":
        text = f"{who}: nobody approved the fix in time - nothing changed"
        return {"icon": "⌛", "level": "warning", "text": text}
    if outcome == "cancelled":
        text = f"{who}: the problem cleared before the fix was approved - nothing changed"
        return {"icon": "✔️", "level": "ok", "text": text}
    if outcome == "dry_run":
        text = f"Auto-fix on {who} would have {action} (safe test mode: nothing changed)"
        return {"icon": "🛠️", "level": "info", "text": text}
    if outcome == "failed":
        return {"icon": "❌", "level": "critical", "text": f"Auto-fix on {who} failed: {action}"}
    reason = record.get("reason") or ""
    if reason.startswith("cooldown"):
        text = f"{who}: the same fix was just applied, so it is not repeated yet (10-minute pause)"
    elif reason.startswith("the CPU load is not in the API"):
        text = (
            f"{who}: the CPU is busy outside the API, so restarting it would not help"
            " - the team is notified"
        )
    elif reason.startswith("visitors cause the CPU load"):
        text = (
            f"{who}: the load comes from visitors, so a restart would not help"
            " - the team is notified"
        )
    elif reason.startswith("rate limit"):
        text = f"{who}: auto-fix paused, the safety limit of fixes per hour is reached"
    else:
        text = f"{who}: no automatic fix for this, the team is notified"
    return {"icon": "⏸️", "level": "info", "text": text}


def _plain(alertname: str) -> str:
    """FailurePredicted -> failure predicted."""
    out = "".join(f" {c.lower()}" if c.isupper() else c for c in alertname).strip()
    return out or alertname


@dataclass
class _HostMemory:
    status: str = "unknown"
    healthy_since: float | None = None
    in_incident: bool = False
    failed: bool = False
    fixed: bool = False


@dataclass
class EventLog:
    """The feed. `update()` is called with every new snapshot; it remembers what it has already
    reported, so each change is told exactly once."""

    max_events: int = 200
    events: deque = field(default_factory=deque)
    _alerts: set = field(default_factory=set)
    _actions: set = field(default_factory=set)
    _hosts: dict = field(default_factory=dict)
    _primed: bool = False

    def add(self, entry: dict, host: str | None = None, ts: float | None = None) -> None:
        self.events.appendleft({"ts": ts or time.time(), "host": host, **entry})
        while len(self.events) > self.max_events:
            self.events.pop()

    def update(
        self, hosts: dict[str, dict], alerts: list[dict], actions: list[dict], now: float
    ) -> None:
        # 1) alerts that started firing / cleared since the last snapshot
        firing = {(a["alertname"], a.get("host"), a.get("failure_type")): a for a in alerts}
        firing = {k: a for k, a in firing.items() if a["state"] == "firing"}
        if self._primed:
            for key in firing.keys() - self._alerts:
                self.add(describe_alert(firing[key], True), firing[key].get("host"), now)
            for name, host, ftype in self._alerts - firing.keys():
                entry = {"alertname": name, "host": host, "failure_type": ftype, "kind": ""}
                self.add(describe_alert(entry, False), host, now)
        self._alerts = set(firing)

        # 2) new remediation decisions (each one once; history is shown on first start)
        for rec in sorted(actions, key=lambda r: r.get("ts", 0)):
            key = (rec.get("ts"), rec.get("host"), rec.get("action"), rec.get("status"))
            if key in self._actions:
                continue
            self._actions.add(key)
            # "resolved" notifications are bookkeeping, not decisions; very old ones are history
            if rec.get("status") == "resolved" or rec.get("ts", now) < now - HISTORY_S:
                continue
            self.add(describe_action(rec), rec.get("host"), rec.get("ts", now))
            if rec.get("outcome") == "success" and rec.get("host") in self._hosts:
                self._hosts[rec["host"]].fixed = True

        # 3) server state changes: failed / healthy again (with the honest reason). Only a real
        # warning or failure opens an incident: a short risk blip that never became an alert
        # would otherwise produce "healthy again" lines for nothing.
        alerting = {a.get("host") for a in firing.values()}
        for host, info in hosts.items():
            mem = self._hosts.setdefault(host, _HostMemory())
            status = info["status"]
            if status in ("at_risk", "failing"):
                mem.healthy_since = None
                if status == "failing" or host in alerting:
                    mem.in_incident = True
                if status == "failing" and not mem.failed:
                    mem.failed = True
                    if self._primed:
                        text = f"{host_name(host)} has FAILED: {info['reason'].lower()}"
                        self.add({"icon": "💥", "level": "critical", "text": text}, host, now)
            elif status == "healthy" and mem.in_incident:
                mem.healthy_since = mem.healthy_since or now
                if now - mem.healthy_since >= HEALTHY_AGAIN_S:
                    self.add(self._recovery_entry(host, mem), host, now)
                    self._hosts[host] = _HostMemory(status="healthy")
                    continue
            mem.status = status
        self._primed = True

    @staticmethod
    def _recovery_entry(host: str, mem: _HostMemory) -> dict:
        who = host_name(host)
        if mem.failed:
            text = f"{who} has recovered and is healthy again"
        elif mem.fixed:
            text = f"{who} is safe again - the auto-fix PREVENTED the failure"
        else:
            text = f"{who} is healthy again - no failure happened"
        return {"icon": "✅", "level": "ok", "text": text}

    def latest(self, n: int = 40) -> list[dict]:
        return list(self.events)[:n]


def demo_entry(
    kind: str, scenario: str, target: str, minutes: float | None = None, sudden: bool = False
) -> dict:
    """Feed entries for the test console (the test buttons)."""
    who, what = host_name(target), failure_name(scenario)
    if kind == "start":
        how = f"it happens suddenly after {minutes:g} minute" + ("s" if minutes != 1 else "")
        if not sudden:
            how = f"builds up over {minutes:g} minutes"
        text = f"Test started: simulating {what} on {who} ({how})"
        return {"icon": "🧪", "level": "info", "text": text}
    if kind == "stop":
        return {
            "icon": "⏹️",
            "level": "info",
            "text": f"Test stopped on {who}: the fault is removed",
        }
    return {"icon": "🏁", "level": "info", "text": f"Test on {who} finished ({what})"}


def pipeline_stage(
    hosts: dict[str, dict], alerts: list[dict], actions: list[dict], now: float
) -> int:
    """How far along the 5-step story the system is right now (for the 'How it works' panel):
    1 watching, 2 collecting (data flowing), 3 AI sees risk, 4 warning sent, 5 auto-fix taken."""
    if any(now - a.get("ts", 0) < 300 for a in actions):
        return 5
    if any(a["kind"] == "predictive" and a["state"] == "firing" for a in alerts):
        return 4
    trusted = [h for h in hosts.values() if h.get("trained") is not False]  # held-back risk
    if any((h.get("risk") or 0) >= RISK_ALERT for h in trusted) or any(
        h["status"] == "at_risk" for h in hosts.values()
    ):
        return 3
    if any(h["status"] != "unknown" for h in hosts.values()):
        return 2
    return 1
