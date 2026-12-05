"""'Inside the AI': the running model explained in plain English.

Reads the evaluation report that `train.py` wrote for exactly the model version the ML service
is using (data/eval/<version>/metrics.json + feature_importances.csv): no number is typed in by
hand. Pure functions, unit-tested.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
from pathlib import Path

SIGNALS = {
    "cpu": "CPU load",
    "memory": "memory use",
    "disk": "disk use",
    "req_rate": "traffic",
    "error_ratio": "error rate",
    "latency_p95": "response time",
}
PARTS = {  # feature-name suffix -> how it is described
    "": "{s} right now",
    "_mean_5m": "average {s}, last 5 minutes",
    "_mean_15m": "average {s}, last 15 minutes",
    "_std_5m": "how jumpy the {s} is, last 5 minutes",
    "_std_15m": "how jumpy the {s} is, last 15 minutes",
    "_slope_5m": "how fast the {s} is changing, last 5 minutes",
    "_slope_15m": "how fast the {s} is changing, last 15 minutes",
    "_drop_15m": "how far the {s} has dropped from its recent peak",
}
OTHER = {
    "oom_events_15m": "out-of-memory kills, last 15 minutes",
    "app_up": "whether the app answers right now",
    "app_up_mean_5m": "how often the app answered, last 5 minutes",
    "metrics_missing": "missing measurements",
    "tod_sin": "time of day",
    "tod_cos": "time of day",
}


def plain_feature(name: str) -> str:
    if name in OTHER:
        return OTHER[name]
    for signal, words in SIGNALS.items():
        if name.startswith(signal):
            template = PARTS.get(name[len(signal) :])
            if template:
                text = template.format(s=words)
                return text[0].upper() + text[1:]
    return name.replace("_", " ")


def build(version: str | None, eval_root: Path, top: int = 8) -> dict | None:
    """The card for one model version, or None if its report is not available."""
    if not version or "/" in version or ".." in version:
        return None
    # CLIENS models keep their report in "<version>-cliens" (scripts/cliens_train.py)
    folder = next(
        (f for f in (eval_root / version, eval_root / f"{version}-cliens") if f.is_dir()),
        eval_root / version,
    )
    try:
        metrics = json.loads((folder / "metrics.json").read_text(encoding="utf-8"))
        with (folder / "feature_importances.csv").open(encoding="utf-8") as fh:
            rows = [(r["feature"], float(r["importance"])) for r in csv.DictReader(fh)]
    except (OSError, ValueError, KeyError):
        return None
    rows.sort(key=lambda r: r[1], reverse=True)
    biggest = rows[0][1] if rows else 1.0
    try:
        trained = dt.datetime.strptime(version, "%Y%m%d-%H%M%S").replace(tzinfo=dt.UTC)
        trained_text = trained.strftime("%d %b %Y, %H:%M UTC")
    except ValueError:
        trained_text = version
    episodes = int(metrics.get("ml_episodes", 0))
    detected = round(metrics.get("ml_detection_rate", 0) * episodes)
    facts = [
        {
            "value": f"{episodes} failures",
            "label": f"recorded on purpose to learn from, plus "
            f"{metrics.get('normal_hours', 0):.1f} hours of normal running",
        },
        {
            "value": f"{detected} / {episodes}",
            "label": "of those failures predicted in advance, tested on data it had not seen",
        },
        {
            "value": f"{metrics.get('ml_lead_time_median_min', 0):.1f} min",
            "label": "typical warning time before the failure",
        },
        {
            "value": f"{metrics.get('f1', 0) * 100:.0f} %",
            "label": "accuracy score (F1)",
        },
        {
            "value": f"{metrics.get('type_accuracy', 0) * 100:.0f} %",
            "label": "of warnings name the right kind of problem",
        },
    ]
    return {
        "version": version,
        "trained": trained_text,
        "facts": facts,
        "features": [
            {"name": n, "plain": plain_feature(n), "weight": round(v / biggest, 3)}
            for n, v in rows[:top]
        ],
        "source": f"data/eval/{folder.name}/ (written when the model was trained)",
    }
