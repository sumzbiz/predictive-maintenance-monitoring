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

v2 - the SHAPE of the data, not only its middle (two standard drift measures):
  * every value is first put on the same scale as above: z = (value - median_train) / spread_train
    ("typical deviations from normal"), and cut into fixed bins Z_EDGES. Using the spread with
    its floors keeps a nearly constant signal from looking drifted after a harmless change.
  * PSI (population stability index), per signal:
        PSI = sum over bins (live% - train%) * ln(live% / train%)
    rule of thumb used in credit scoring: < 0.1 stable, 0.1-0.25 some shift, > 0.25 shifted.
  * KS (Kolmogorov-Smirnov statistic) at the bin edges: the largest gap between the share of
    live values and of training values below an edge (0 = same distribution, 1 = disjoint).
  * models trained before v2 have no bin shares: they keep the median score only.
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
# Bin edges on the z scale (typical deviations): 9 bins. The middle bin is -0.5..0.5 on purpose:
# an edge AT the median splits a nearly constant signal (disk) 50/50 in training, while any short
# live window sits on one side of it - PSI 3.4 on a host's own healthy data (measured).
Z_EDGES = [-4.0, -2.0, -1.0, -0.5, 0.5, 1.0, 2.0, 4.0]
# The shape is measured on SHAPE_WINDOW_S of data, not on the 35-min window: 35 minutes of a
# slowly moving signal do not sample its distribution. A host's own healthy data, measured
# (week of 2026-11-27): PSI median 0.9 on 35-min windows, up to 1.2 on 2 h, 0.05-0.25 on 6 h.
SHAPE_WINDOW_S = 6 * 3600
SHAPE_MIN_ROWS = 180  # 3 h at the 1-min step
# Textbook "shifted" is 0.25, but that is the noise ceiling measured above: twice it.
PSI_THRESHOLD = 0.5  # the persistent-drift rule uses the same number
EPS = 1e-3  # an empty bin counts as 0.1 % (PSI is undefined for 0 %)


def _z(values: np.ndarray, stats: dict[str, float]) -> np.ndarray:
    return (values - stats["median"]) / stats["spread"]


def _bin_shares(z: np.ndarray) -> np.ndarray:
    """Share of the values in each of the len(Z_EDGES)+1 bins."""
    counts = np.bincount(np.searchsorted(Z_EDGES, z, side="right"), minlength=len(Z_EDGES) + 1)
    return counts / max(len(z), 1)


def psi(live_shares: np.ndarray, train_shares: np.ndarray) -> float:
    a = np.clip(np.asarray(live_shares, dtype=float), EPS, None)
    e = np.clip(np.asarray(train_shares, dtype=float), EPS, None)
    return float(np.sum((a - e) * np.log(a / e)))


def ks(live_shares: np.ndarray, train_shares: np.ndarray) -> float:
    """Largest gap between the two cumulative shares at the bin edges."""
    gap = np.cumsum(live_shares)[:-1] - np.cumsum(train_shares)[:-1]
    return float(np.max(np.abs(gap)))


def reference_stats(normal: pd.DataFrame) -> dict[str, dict[str, float]]:
    """Median + robust spread of each signal over normal-operation rows (training data)."""
    ref: dict[str, dict[str, float]] = {}
    for signal in DRIFT_SIGNALS:
        values = normal[signal].dropna().to_numpy(dtype=float) if signal in normal else []
        if len(values) < 20:
            continue
        q25, median, q75 = np.percentile(values, [25, 50, 75])
        spread = max((q75 - q25) / 1.349, REL_FLOOR * abs(median), ABS_FLOOR[signal])
        stats = {"median": float(median), "spread": float(spread), "rows": float(len(values))}
        shares = _bin_shares(_z(values, stats))
        ref[signal] = {**stats, "shares": [round(float(s), 6) for s in shares]}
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


def shape_scores(live: pd.DataFrame, ref: dict) -> dict[str, dict[str, float]]:
    """Per signal: {'psi': ..., 'ks': ...} (only for references with bin shares, v2+)."""
    out: dict[str, dict[str, float]] = {}
    for signal, stats in ref.items():
        if signal not in live or "shares" not in stats:
            continue
        values = live[signal].dropna().to_numpy(dtype=float)
        if len(values) < SHAPE_MIN_ROWS:
            continue
        shares = _bin_shares(_z(values, stats))
        train = np.asarray(stats["shares"], dtype=float)
        out[signal] = {"psi": psi(shares, train), "ks": ks(shares, train)}
    return out


def host_drift(
    live: pd.DataFrame, ref: dict[str, dict[str, float]] | None, long: pd.DataFrame | None = None
) -> dict | None:
    """{'score': max drift, 'signal': which one, 'by_signal': {...}, 'psi'/'ks': {...}}
    or None without reference. `live` is the 35-min window, `long` the 6-hour one (shape)."""
    if not ref:
        return None
    scores = drift_scores(live, ref)
    if not scores:
        return None
    worst = max(scores, key=scores.get)
    shape = shape_scores(long, ref) if long is not None else {}
    return {
        "score": round(scores[worst], 3),
        "signal": worst,
        "by_signal": {k: round(v, 3) for k, v in scores.items()},
        "psi": {k: round(v["psi"], 3) for k, v in shape.items()},
        "ks": {k: round(v["ks"], 3) for k, v in shape.items()},
    }
