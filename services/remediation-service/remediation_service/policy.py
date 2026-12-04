"""Remediation policy: WHAT may be done, and WHEN it is allowed. No I/O here (unit-tested).

Safety model (defence in depth):
  1. ALLOWLIST  - only these actions exist; anything else is refused.
  2. POLICY     - the action is chosen from the alert's failure_type by a fixed table, never
                  taken from free text in the alert (annotations are informational only).
  3. KNOWN HOSTS- the host label must be one of the configured hosts; container names and
                  commands are built from it by the executor, never from alert text.
  4. COOLDOWN   - the same action on the same host at most once per COOLDOWN_SECONDS.
  5. RATE LIMIT - at most MAX_ACTIONS_PER_HOUR actions in total.
  6. DRY_RUN    - (in main.py) default ON: everything is decided and logged, nothing executed.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

ALLOWLIST: dict[str, str] = {
    "clean_old_logs": "free disk space: unused images/build cache, oversized container logs",
    "restart_container": "restart the CLIENS API container (clears leaks / hung processes)",
    "restart_web": "restart the public web server (Caddy) - the API and the data untouched",
    "notify_only": "no automatic action; humans are notified",
}

# failure type -> action. Same mapping as the suggested_action annotations in the rules.
# cpu_spike has no entry on purpose: the CLIENS API runs ONE worker by design (its caches
# and the voice-key failover state live in process memory), so it cannot be scaled out and a
# restart would not lower the load - people are notified instead.
POLICY: dict[str, str] = {
    "disk_fill": "clean_old_logs",
    "memory_leak": "restart_container",
    "service_crash": "restart_container",
    # The public site stops answering while the API itself is still up.
    "web_down": "restart_web",
}

# Alerts that must never trigger an automatic change.
NOTIFY_ONLY_ALERTS = {"AnomalyDetected", "TargetDown", "PredictionsStale"}


@dataclass
class Decision:
    action: str  # one of ALLOWLIST
    outcome: str  # "execute" or "skip"
    reason: str


def choose_action(labels: dict[str, str]) -> str:
    """The allowlisted action for an alert (notify_only if nothing safer applies)."""
    if labels.get("alertname") in NOTIFY_ONLY_ALERTS or labels.get("kind") == "meta":
        return "notify_only"
    return POLICY.get(labels.get("failure_type", ""), "notify_only")


class Guard:
    """Cooldown + rate limit bookkeeping (in memory; resets when the service restarts)."""

    def __init__(self, cooldown_s: float, max_per_hour: int, clock=time.time) -> None:
        self.cooldown_s = cooldown_s
        self.max_per_hour = max_per_hour
        self.clock = clock
        self.last: dict[tuple[str, str], float] = {}
        self.recent: deque[float] = deque()

    def check(self, host: str, action: str) -> str | None:
        """None if allowed now, else the reason it is not."""
        now = self.clock()
        while self.recent and now - self.recent[0] > 3600:
            self.recent.popleft()
        last = self.last.get((host, action))
        if last is not None and now - last < self.cooldown_s:
            return f"cooldown: {action} on {host} ran {now - last:.0f} s ago"
        if len(self.recent) >= self.max_per_hour:
            return f"rate limit: {self.max_per_hour} actions in the last hour"
        return None

    def record(self, host: str, action: str) -> None:
        now = self.clock()
        self.last[(host, action)] = now
        self.recent.append(now)

    def restore(self, host: str, action: str, ts: float) -> None:
        """Re-apply a decision from the audit log after a restart, so a restart can not be
        used (or happen by accident) to skip the cooldown and the hourly limit."""
        self.last[(host, action)] = max(ts, self.last.get((host, action), 0.0))
        if self.clock() - ts <= 3600:
            self.recent = deque(sorted([*self.recent, ts]))


def decide(labels: dict[str, str], status: str, known_hosts: set[str], guard: Guard) -> Decision:
    action = choose_action(labels)
    host = labels.get("host", "")
    if status != "firing":
        return Decision(action, "skip", "alert resolved")
    if action not in ALLOWLIST:  # defensive: POLICY only contains allowlisted actions
        return Decision(action, "skip", "action not in allowlist")
    if action == "notify_only":
        return Decision(action, "skip", "policy: notify only")
    if host not in known_hosts:
        return Decision(action, "skip", f"unknown host {host!r}")
    blocked = guard.check(host, action)
    if blocked:
        return Decision(action, "skip", blocked)
    return Decision(action, "execute", f"policy: {labels.get('failure_type')} -> {action}")
