"""Turn the chaos label events into a training target for every feature row.

For each row (host, t) and each chaos episode on that host:

  [ start ................ failure ......... recovered ]
         pre-failure rows    in-failure rows (excluded)

* pre-failure: t is within `horizon` before the failure AND the fault had already started.
  Label = the scenario (disk_fill, memory_leak, cpu_spike, service_crash).
  Rows before the fault started are NOT labelled positive even if a failure followed within the
  horizon: the fault did not exist yet, so nothing could be seen. Labelling them positive would
  only teach the model noise.
* in-failure: from the failure until recovery (+ grace, unless `score_after_recovery`).
  Excluded from training and scoring: detecting a failure that is already happening is the
  job of the classic reactive alerts.
* after recovery (`score_after_recovery`): "none" - the host is healthy again.
* episodes that never reached a failure: excluded (ambiguous).
* everything else: "none" (normal operation).

Each row also gets a `segment` (episode id, or a 20-minute block of normal time) used to keep
neighbouring, strongly correlated rows on the same side of a cross-validation split.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

NONE = "none"
FAILURE_TYPES = ["disk_fill", "memory_leak", "cpu_spike", "service_crash", "slow_database"]
CLASSES = [NONE, *FAILURE_TYPES]
NORMAL_BLOCK_S = 1200
AFTER_EPISODE_S = 900  # = the longest feature window: how long rows "remember" an episode


@dataclass
class Episode:
    episode_id: str
    scenario: str
    host: str
    start: float
    failure: float | None = None
    stop: float | None = None
    recovered: float | None = None

    @property
    def end(self) -> float:
        return self.recovered or self.stop or self.start


def load_episodes(path: Path) -> list[Episode]:
    """Group the JSON-lines events into episodes (start/failure/stop/recovered)."""
    episodes: dict[str, Episode] = {}
    if not path.exists():
        return []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        ep = episodes.setdefault(
            event["episode_id"],
            Episode(event["episode_id"], event["scenario"], event["host"], event["ts"]),
        )
        if event["event"] in ("start", "failure", "stop", "recovered"):
            setattr(ep, event["event"], event["ts"])
    return sorted(episodes.values(), key=lambda e: e.start)


def label_rows(
    feats: pd.DataFrame,
    episodes: list[Episode],
    horizon_s: float = 1800,
    grace_s: float = 300,
    excluded: list[Episode] | None = None,
    score_after_recovery: bool = False,
) -> pd.DataFrame:
    """Frame aligned with `feats`: label, usable, segment, episode_id, time_to_failure_s.

    `excluded`: experiments that are NOT part of the dataset (smoke tests, end-to-end tests).
    Their whole window is dropped; otherwise their real faults would count as "normal" rows
    (and their alerts as false alarms).
    `score_after_recovery`: rows after the recorded recovery are normal ("none") and used for
    training and scoring, instead of being dropped for `grace_s`. Without them the model never
    sees "just recovered" (its 15-min windows still contain the peak) and keeps alerting for
    minutes after the host is healthy again. They stay in the episode's CV group (no leakage).
    """
    ts = feats["timestamp"].astype(float)
    out = pd.DataFrame(index=feats.index)
    out["label"] = NONE
    out["usable"] = True
    out["episode_id"] = ""
    out["segment"] = (
        "normal-" + feats["host"] + "-" + (ts // NORMAL_BLOCK_S).astype(int).astype(str)
    )
    out["time_to_failure_s"] = float("nan")
    for ep in episodes:
        on_host = feats["host"] == ep.host
        end = ep.end + grace_s
        if ep.failure is None:
            mask = on_host & (ts >= ep.start) & (ts <= end)
            out.loc[mask, "usable"] = False
            out.loc[mask, ["episode_id", "segment"]] = ep.episode_id
            continue
        pre = on_host & (ts >= max(ep.failure - horizon_s, ep.start)) & (ts < ep.failure)
        out.loc[pre, "label"] = ep.scenario
        out.loc[pre, "time_to_failure_s"] = ep.failure - ts[pre]
        failure_end = ep.recovered if (score_after_recovery and ep.recovered) else end
        during = on_host & (ts >= ep.failure) & (ts < failure_end)
        out.loc[during, "usable"] = False
        # Fault present but failure still further away than the horizon: label stays "none".
        # The group also covers the feature memory after the episode (15 min), so recovery
        # rows are never in a different CV fold than the episode they remember.
        whole = on_host & (ts >= ep.start) & (ts <= end)
        out.loc[whole, ["episode_id", "segment"]] = ep.episode_id
        if score_after_recovery:  # only the CV group grows; "episode_id" keeps its meaning
            tail = on_host & (ts > end) & (ts <= ep.end + AFTER_EPISODE_S)
            out.loc[tail, "segment"] = ep.episode_id
    for ep in excluded or []:
        mask = (feats["host"] == ep.host) & (ts >= ep.start) & (ts <= ep.end + grace_s)
        out.loc[mask, "usable"] = False
        out.loc[mask, "label"] = NONE
        out.loc[mask, ["episode_id", "segment"]] = f"excluded:{ep.episode_id}"
    return out
