"""Time-to-exhaustion forecasting for disk and memory.

Question answered: "at the current trend, in how many hours will this resource reach the
critical level (95 %, the same level at which the failure is declared and the classic alert
fires)?"

Method: Holt's linear-trend exponential smoothing (statsmodels) on the last 30 minutes,
resampled to 1-minute means. Holt tracks a LEVEL and a TREND that both adapt over time, so it
follows a leak that speeds up or a disk that stops growing better than a straight line fitted to
the whole window. A plain linear fit is kept as the baseline it is compared against.

Why not Prophet (named in the brief): Prophet models yearly/weekly/daily seasonality and needs
days to months of history; here the question is a short-term trend over minutes, and Prophet
would add a heavy Stan dependency to the service image for no benefit. Recorded in
docs/VIVA_NOTES.md as a design decision.
"""

from __future__ import annotations

import warnings

import numpy as np

CRITICAL_LEVEL = 0.95
CAP_HOURS = 168.0  # "not within a week" - also what is reported when nothing is growing
WINDOW_ROWS = 120  # 30 min of 15 s rows
MIN_POINTS = 8  # need at least 8 one-minute points for a trend


def _per_minute(values: np.ndarray, rows_per_minute: int = 4) -> np.ndarray:
    values = values[~np.isnan(values)]
    usable = len(values) // rows_per_minute * rows_per_minute
    if usable == 0:
        return np.array([])
    return values[-usable:].reshape(-1, rows_per_minute).mean(axis=1)


def level_and_trend(series: np.ndarray, method: str = "holt") -> tuple[float, float]:
    """(current level, trend per minute) of a 1-minute series."""
    if method == "linear":
        x = np.arange(len(series))
        slope, intercept = np.polyfit(x, series, 1)
        return float(intercept + slope * x[-1]), float(slope)
    from statsmodels.tsa.holtwinters import Holt  # imported lazily: slow import

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # convergence warnings on flat series are harmless
        fit = Holt(series, initialization_method="estimated").fit()
    return float(fit.level[-1]), float(fit.trend[-1])


def time_to_exhaustion_hours(
    values: np.ndarray | list[float],
    method: str = "holt",
    critical: float = CRITICAL_LEVEL,
    cap: float = CAP_HOURS,
) -> float:
    """Hours until `values` (a utilisation ratio, one value per 15 s) reaches `critical`."""
    series = _per_minute(np.asarray(values, dtype=float)[-WINDOW_ROWS:])
    if len(series) < MIN_POINTS:
        return cap
    if series[-1] >= critical:
        return 0.0
    level, trend = level_and_trend(series, method)
    if level >= critical:
        return 0.0
    if trend <= 1e-6:  # flat or shrinking
        return cap
    return float(min(cap, (critical - level) / trend / 60))
