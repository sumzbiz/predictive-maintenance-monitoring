"""Data-drift guard: is the live data still like the data the model was trained on?

Why: the classifier trained on the local simulation gave 75 % failure risk to perfectly healthy
EC2 hosts (memory idles at ~55 % on a 1 GB VM vs ~15 % in the 256 MB containers it learnt
from). Nothing in the system noticed - a person had to. This module makes that automatic.

How (simple on purpose, explainable line by line):
  * at training time the bundle stores, per signal, the median and spread of NORMAL operation
  * at prediction time, per host, the median of the live window (35 min) is compared with it:

        drift(signal) = |median_live - median_train| / spread_train

    i.e. "how many typical deviations away from normal is this host now?"
  * spread_train = max(IQR / 1.349, relative floor, absolute floor). IQR/1.349 is a robust
    standard deviation; the floors stop a signal that was almost constant in training (disk
    at exactly 7 %) from turning a harmless 0.5-point change into a huge score.
  * the host's drift score = the largest signal drift (which signal is reported too).

Medians make it robust to short spikes; a real incident also moves the median, which is why
the alert rule requires the drift for 30 minutes (longer than our fault ramps).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

DRIFT_SIGNALS = ["cpu", "memory", "disk", "req_rate", "error_ratio", "latency_p95"]
# Smallest "typical deviation" per signal (same units as the signal).
ABS_FLOOR = {
    "cpu": 0.03,  # 3 percentage points
    "memory": 0.03,
    "disk": 0.03,
    "req_rate": 0.5,  # requests / s
    "error_ratio": 0.01,
    "latency_p95": 0.01,  # seconds
}
REL_FLOOR = 0.10  # or 10 % of the normal level, whichever is larger
THRESHOLD = 4.0  # documented alert threshold (the Prometheus rule uses the same number)


def reference_stats(normal: pd.DataFrame) -> dict[str, dict[str, float]]:
    """Median + robust spread of each signal over normal-operation rows (training data)."""
    ref: dict[str, dict[str, float]] = {}
    for signal in DRIFT_SIGNALS:
        values = normal[signal].dropna().to_numpy(dtype=float) if signal in normal else []
        if len(values) < 20:
            continue
        q25, median, q75 = np.percentile(values, [25, 50, 75])
        spread = max((q75 - q25) / 1.349, REL_FLOOR * abs(median), ABS_FLOOR[signal])
        ref[signal] = {"median": float(median), "spread": float(spread), "rows": float(len(values))}
    return ref


def drift_scores(live: pd.DataFrame, ref: dict[str, dict[str, float]]) -> dict[str, float]:
    """Per signal: |live median - training median| / training spread (missing -> skipped)."""
    out: dict[str, float] = {}
    for signal, stats in ref.items():
        if signal not in live:
            continue
        values = live[signal].dropna().to_numpy(dtype=float)
        if len(values) < 10:  # under 2.5 minutes of data: no verdict
            continue
        out[signal] = abs(float(np.median(values)) - stats["median"]) / stats["spread"]
    return out


def host_drift(live: pd.DataFrame, ref: dict[str, dict[str, float]] | None) -> dict | None:
    """{'score': max drift, 'signal': which one, 'by_signal': {...}} or None without reference."""
    if not ref:
        return None
    scores = drift_scores(live, ref)
    if not scores:
        return None
    worst = max(scores, key=scores.get)
    return {
        "score": round(scores[worst], 3),
        "signal": worst,
        "by_signal": {k: round(v, 3) for k, v in scores.items()},
    }
