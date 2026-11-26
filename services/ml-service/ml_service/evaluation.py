"""Evaluation: is the prediction useful in practice, not only statistically?

Row level (every 15 s row that is usable):
  precision, recall, F1 of "failure within the horizon" vs "none", and the false-alarm rate
  (share of normal rows wrongly flagged).

Alert level (what an operator experiences): the predictions are turned into alerts the same way
Prometheus will do it - the probability must stay above the threshold for `for_s` seconds
(2 minutes = 2+ rule evaluations). Then per chaos episode:
  * detected?   an alert fired after the fault started and BEFORE the failure
  * lead time   failure time - alert time (minutes of warning the operator got)
and over normal operation: false alarms per hour.

The same alert simulation is run on the CLASSIC threshold rules (disk/memory >= 95 %, CPU >= 90 %
for 5 min, app down) as the baseline: they can only fire after the failure, so their "lead time"
is negative. That comparison is the core result of the project.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ml_service import forecast
from ml_service.labels import NONE, Episode

STEP_S = 15


def binary_metrics(labels: pd.Series, p_any: pd.Series, threshold: float) -> dict[str, float]:
    truth = labels != NONE
    pred = p_any >= threshold
    tp = int((truth & pred).sum())
    fp = int((~truth & pred).sum())
    fn = int((truth & ~pred).sum())
    tn = int((~truth & ~pred).sum())
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "false_alarm_rate": fp / (fp + tn) if fp + tn else 0.0,
        "positives": float(tp + fn),
        "negatives": float(fp + tn),
    }


def alert_onsets(
    frame: pd.DataFrame, condition: pd.Series, for_s: float, step: int = STEP_S
) -> pd.DataFrame:
    """Times at which an alert with `for: for_s` would start firing (one per continuous run)."""
    needed = max(1, int(round(for_s / step)))
    onsets = []
    data = frame[["timestamp", "host"]].assign(cond=condition.to_numpy())
    for host, g in data.sort_values("timestamp").groupby("host"):
        run = 0
        prev_ts = None
        for ts, cond in zip(g["timestamp"].to_numpy(), g["cond"].to_numpy(), strict=True):
            if prev_ts is not None and ts - prev_ts > 2 * step:
                run = 0  # a gap in the data breaks the run
            run = run + 1 if cond else 0
            if run == needed:
                onsets.append({"host": host, "timestamp": float(ts)})
            prev_ts = ts
    return pd.DataFrame(onsets, columns=["host", "timestamp"])


def episode_lead_times(onsets: pd.DataFrame, episodes: list[Episode]) -> pd.DataFrame:
    """Per failed episode: the first alert between fault start and failure, and its lead time."""
    rows = []
    for ep in episodes:
        if ep.failure is None:
            continue
        on_host = onsets[onsets["host"] == ep.host]["timestamp"]
        before = on_host[(on_host >= ep.start) & (on_host < ep.failure)]
        after = on_host[(on_host >= ep.failure) & (on_host <= ep.end + 300)]
        first = before.min() if len(before) else (after.min() if len(after) else np.nan)
        rows.append(
            {
                "episode_id": ep.episode_id,
                "scenario": ep.scenario,
                "host": ep.host,
                "detected_before_failure": bool(len(before)),
                "lead_time_min": (ep.failure - first) / 60 if not np.isnan(first) else np.nan,
                "ramp_min": (ep.failure - ep.start) / 60,
            }
        )
    return pd.DataFrame(rows)


def false_alarms(
    onsets: pd.DataFrame, frame: pd.DataFrame, episodes: list[Episode], grace_s: float = 300
) -> tuple[int, float]:
    """(alerts outside every chaos episode window, hours of normal operation observed)."""
    count = 0
    for _, onset in onsets.iterrows():
        inside = any(
            ep.host == onset["host"] and ep.start <= onset["timestamp"] <= ep.end + grace_s
            for ep in episodes
        )
        count += not inside
    normal_rows = int(
        ((frame["label"] == NONE) & frame["usable"] & (frame["episode_id"] == "")).sum()
    )
    return count, normal_rows * STEP_S / 3600


def classic_onsets(frame: pd.DataFrame) -> pd.DataFrame:
    """The reactive baseline: the classic alert rules (monitoring/prometheus/rules/common)."""
    rules = [
        (frame["disk"] > 0.95, 60),  # DiskFull
        (frame["memory"] > 0.95, 60),  # MemoryExhausted
        (frame["cpu"] > 0.9, 300),  # CpuSaturated
        (frame["app_up"] == 0, 60),  # AppDown
    ]
    parts = [alert_onsets(frame, cond, for_s) for cond, for_s in rules]
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def summarise_leads(leads: pd.DataFrame, prefix: str) -> dict[str, float]:
    if leads.empty:
        return {}
    detected = leads["detected_before_failure"]
    out = {
        f"{prefix}episodes": float(len(leads)),
        f"{prefix}detection_rate": float(detected.mean()),
        f"{prefix}lead_time_median_min": float(leads["lead_time_min"].median()),
        f"{prefix}lead_time_mean_min": float(leads["lead_time_min"].mean()),
    }
    if detected.any():
        out[f"{prefix}lead_time_detected_median_min"] = float(
            leads.loc[detected, "lead_time_min"].median()
        )
    return out


def evaluate_forecast(
    frame: pd.DataFrame, episodes: list[Episode], every_n_rows: int = 4
) -> pd.DataFrame:
    """Time-to-exhaustion error on disk_fill / memory_leak episodes, Holt vs linear baseline."""
    resource_of = {"disk_fill": "disk", "memory_leak": "memory"}
    rows = []
    for ep in episodes:
        resource = resource_of.get(ep.scenario)
        if not resource or ep.failure is None:
            continue
        host = frame[frame["host"] == ep.host].sort_values("timestamp")
        values = host[resource].to_numpy(dtype=float)
        stamps = host["timestamp"].to_numpy(dtype=float)
        idx = np.where((stamps >= ep.start) & (stamps < ep.failure))[0][::every_n_rows]
        for i in idx:
            history = values[max(0, i - forecast.WINDOW_ROWS + 1) : i + 1]
            actual_min = (ep.failure - stamps[i]) / 60
            for method in ("holt", "linear"):
                predicted_h = forecast.time_to_exhaustion_hours(history, method=method)
                rows.append(
                    {
                        "episode_id": ep.episode_id,
                        "scenario": ep.scenario,
                        "method": method,
                        "actual_min": actual_min,
                        "predicted_min": predicted_h * 60,
                    }
                )
    return pd.DataFrame(rows)


def forecast_metrics(errors: pd.DataFrame) -> dict[str, float]:
    """Mean / median absolute error in minutes over the last 30 minutes before the failure.

    Predictions are clipped at 120 min first: "no exhaustion foreseen" is reported as 168 h,
    and a single such value would otherwise dominate the mean.
    """
    out: dict[str, float] = {}
    if errors.empty:
        return out
    near = errors[errors["actual_min"] <= 30]
    for method, g in near.groupby("method"):
        error = (g["predicted_min"].clip(upper=120) - g["actual_min"]).abs()
        out[f"tte_mae_min_{method}"] = float(error.mean())
        out[f"tte_median_ae_min_{method}"] = float(error.median())
        out[f"tte_points_{method}"] = float(len(g))
    return out
