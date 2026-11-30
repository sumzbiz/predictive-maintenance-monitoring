"""Feature engineering: from raw per-host metric series to one feature row per timestamp.

Input: rows of (timestamp, host, cpu, memory, disk, oom_events, app_up, req_rate, error_ratio,
latency_p95), every 15 s. These are exactly the normalised pmims:* recording rules, so the same
code works on the local simulation and on AWS.

Features per signal (cpu, memory, disk, req_rate, error_ratio, latency_p95):
  * the current value
  * rolling mean and standard deviation over 5 and 15 minutes   (level and noisiness)
  * rate of change (slope) over 5 and 15 minutes, per minute     (is it building up?)
plus: OOM kills in the last 15 min, app availability over 5 min, a "metrics missing" flag,
and time-of-day (sin/cos). Time-of-day is computed but only used when the training data covers
several days; with a few hours of data it would only teach the model WHEN experiments ran.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

STEP_S = 15  # Prometheus scrape interval = one row
PROM_SERIES = {  # column -> recording rule (identical to chaos/export_dataset.py, tested)
    "cpu": "pmims:cpu_utilisation:ratio",
    "memory": "pmims:memory_utilisation:ratio",
    "disk": "pmims:disk_utilisation:ratio",
    "oom_events": "pmims:oom_events:increase1m",
    "app_up": "pmims:app_up",
    "req_rate": "pmims:http_requests:rate1m",
    "error_ratio": "pmims:http_error_ratio:rate1m",
    "latency_p95": "pmims:http_latency_p95:seconds",
}
SIGNALS = ["cpu", "memory", "disk", "req_rate", "error_ratio", "latency_p95"]
WINDOWS = {"5m": 20, "15m": 60}  # name -> number of 15 s rows
HISTORY_S = 35 * 60  # history needed to compute one complete feature row (15 m slope of 15 m mean)
FFILL_LIMIT = 4  # bridge up to 1 min of missing scrapes; longer gaps stay "missing"


def regularise(group: pd.DataFrame, step: int = STEP_S) -> pd.DataFrame:
    """Put one host's rows on a fixed 15 s grid, so 'N rows' always means 'N x 15 s'."""
    group = group.drop_duplicates("timestamp").set_index("timestamp").sort_index()
    start = int(group.index.min()) - int(group.index.min()) % step
    grid = np.arange(start, int(group.index.max()) + step, step)
    group = group.reindex(grid, method="nearest", tolerance=step // 2)
    group.index.name = "timestamp"
    return group


def host_features(group: pd.DataFrame, step: int = STEP_S) -> pd.DataFrame:
    """Feature rows for ONE host (input already sorted/regularised or not, any order)."""
    g = regularise(group, step)
    feats = pd.DataFrame(index=g.index)
    # pmims:app_up exists whenever Prometheus was running (a DOWN app still reports up=0), so a
    # missing app_up means a gap in monitoring itself (e.g. the machine was asleep). Such rows
    # are dropped at the end instead of becoming fake "all zero" observations.
    observed = g["app_up"].notna().to_numpy()
    missing = g[["cpu", "memory"]].isna().any(axis=1)
    for signal in SIGNALS:
        x = g[signal].astype(float).ffill(limit=FFILL_LIMIT)
        feats[signal] = x
        for name, rows in WINDOWS.items():
            mean = x.rolling(rows, min_periods=max(2, rows // 4)).mean()
            feats[f"{signal}_mean_{name}"] = mean
            feats[f"{signal}_std_{name}"] = x.rolling(rows, min_periods=max(2, rows // 4)).std()
            minutes = rows * step / 60
            # Slope of the smoothed signal: change of the rolling mean per minute.
            feats[f"{signal}_slope_{name}"] = (mean - mean.shift(rows)) / minutes
        # Drop from the 15-min peak: after a recovery the 15-min windows still contain the
        # peak (high mean/std/slope look like a build-up); this says "it already came down".
        peak = x.rolling(WINDOWS["15m"], min_periods=1).max()
        feats[f"{signal}_drop_15m"] = peak - x
    oom = g["oom_events"].astype(float).fillna(0)
    feats["oom_events_15m"] = oom.rolling(WINDOWS["15m"], min_periods=1).sum()
    app_up = g["app_up"].astype(float).fillna(0)  # no scrape result = not up
    feats["app_up"] = app_up
    feats["app_up_mean_5m"] = app_up.rolling(WINDOWS["5m"], min_periods=1).mean()
    feats["metrics_missing"] = missing.astype(float)
    hours = (g.index.to_numpy() % 86400) / 3600
    feats["tod_sin"] = np.sin(2 * np.pi * hours / 24)
    feats["tod_cos"] = np.cos(2 * np.pi * hours / 24)
    feats = feats.fillna(0.0)[observed]
    feats.insert(0, "host", group["host"].iloc[0])
    return feats.reset_index()


def build_features(df: pd.DataFrame, step: int = STEP_S) -> pd.DataFrame:
    """Feature rows for all hosts in a raw metrics frame."""
    parts = [host_features(g, step) for _, g in df.groupby("host", sort=True)]
    if not parts:
        return pd.DataFrame(columns=["timestamp", "host", *feature_columns(True)])
    return pd.concat(parts, ignore_index=True)


def feature_columns(include_time_of_day: bool = False) -> list[str]:
    cols: list[str] = []
    for signal in SIGNALS:
        cols.append(signal)
        for name in WINDOWS:
            cols += [f"{signal}_mean_{name}", f"{signal}_std_{name}", f"{signal}_slope_{name}"]
        cols.append(f"{signal}_drop_15m")
    cols += ["oom_events_15m", "app_up", "app_up_mean_5m", "metrics_missing"]
    if include_time_of_day:
        cols += ["tod_sin", "tod_cos"]
    return cols


# The anomaly detector only looks at levels and variability, not at the trend features:
# "is this host behaving unusually right now?" is a different question from "is it heading
# for a failure?", which the classifier answers.
ANOMALY_COLUMNS = [
    c
    for c in feature_columns()
    if not c.endswith(("slope_5m", "slope_15m", "drop_15m")) and c != "app_up"
]
