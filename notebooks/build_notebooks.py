#!/usr/bin/env python3
"""Generate (and optionally execute) the two analysis notebooks.

The notebooks are written from this script so their code is reviewable in plain Python and
always matches the library code. Execute them (outputs saved in the .ipynb) with:

    python notebooks/build_notebooks.py --execute

  01_eda.ipynb               the dataset: episodes, signals, label balance
  02_model_evaluation.ipynb  the models: metrics, ML vs classic lead time, forecast accuracy
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent

SETUP = """\
import sys, json
from pathlib import Path
REPO = Path.cwd().resolve().parent if Path.cwd().name == "notebooks" else Path.cwd().resolve()
sys.path.insert(0, str(REPO / "services" / "ml-service"))
import numpy as np, pandas as pd, matplotlib.pyplot as plt
from ml_service import training, evaluation
from ml_service.labels import load_episodes, FAILURE_TYPES, NONE
pd.set_option("display.width", 140); pd.set_option("display.max_columns", 30)
plt.rcParams["figure.dpi"] = 100
metrics_raw = training.load_metrics(REPO / "data" / "raw")
episodes = load_episodes(REPO / "data" / "labels" / "chaos_events.jsonl")
# Smoke / end-to-end tests are not part of the dataset: their windows are dropped.
excluded = [e for f in ("smoke_events.jsonl", "e2e_events.jsonl", "demo_events.jsonl")
            for e in load_episodes(REPO / "data" / "labels" / f)]
cfg = training.TrainConfig()
frame = training.prepare(metrics_raw, episodes, cfg, excluded)
print(f"{len(metrics_raw)} raw rows, {len(episodes)} episodes, {len(excluded)} excluded tests")"""

EDA = [
    (
        "md",
        "# PMIMS - Exploratory data analysis\n\nLabelled data from the local chaos "
        "experiments (`make data-gen`): every 15 s, per host, the normalised `pmims:*` series, "
        "plus the chaos episode events (start, failure, stop, recovered).",
    ),
    ("code", SETUP),
    ("md", "## 1. Dataset size"),
    (
        "code",
        """\
span_h = (metrics_raw.timestamp.max() - metrics_raw.timestamp.min()) / 3600
print(f"time span: {span_h:.2f} h, hosts: {sorted(metrics_raw.host.unique())}")
metrics_raw.groupby("host").agg(rows=("timestamp", "size")).assign(hours=lambda d: d.rows * 15 / 3600)""",
    ),
    (
        "md",
        "## 2. Chaos episodes\n\n`ramp_min` = minutes from fault start to the hard "
        "failure (the window in which a prediction is possible). `recovery_s` = from fault "
        "removal until the host was healthy again.",
    ),
    (
        "code",
        """\
eps = pd.DataFrame([{
    "scenario": e.scenario, "host": e.host,
    "ramp_min": (e.failure - e.start) / 60 if e.failure else np.nan,
    "failure_reached": e.failure is not None,
    "recovery_s": (e.recovered - e.stop) if e.recovered and e.stop else np.nan,
} for e in episodes])
display(eps)
eps.groupby("scenario").agg(episodes=("host", "size"), failures=("failure_reached", "sum"),
                            ramp_min_mean=("ramp_min", "mean"))""",
    ),
    (
        "md",
        "## 3. What each failure looks like\n\nOne example per scenario: the signal that "
        "defines the failure, from 10 min before the fault until recovery. Dashed: fault start; "
        "red: failure.",
    ),
    (
        "code",
        """\
signal_of = {"disk_fill": "disk", "memory_leak": "memory", "cpu_spike": "cpu",
             "service_crash": "error_ratio"}
fig, axes = plt.subplots(2, 2, figsize=(12, 6))
for ax, scenario in zip(axes.flat, FAILURE_TYPES):
    ep = next((e for e in episodes if e.scenario == scenario and e.failure), None)
    if ep is None:
        ax.set_title(f"{scenario}: no episode"); continue
    d = metrics_raw[(metrics_raw.host == ep.host) & (metrics_raw.timestamp.between(ep.start - 600, ep.end + 120))]
    minutes = (d.timestamp - ep.start) / 60
    ax.plot(minutes, d[signal_of[scenario]], label=signal_of[scenario])
    if scenario == "service_crash":
        ax.plot(minutes, d["latency_p95"], label="latency_p95 (s)")
    ax.axvline(0, ls="--", c="grey"); ax.axvline((ep.failure - ep.start) / 60, c="red")
    ax.set_title(f"{scenario} on {ep.host}"); ax.set_xlabel("minutes since fault start"); ax.legend()
plt.tight_layout()""",
    ),
    (
        "md",
        "## 4. Labels\n\nRows within the 30 min horizon before a failure (after the fault "
        "started) are labelled with the failure type. Rows during a failure are excluded "
        "(`usable=False`): detecting a failure that is already happening is the reactive alerts' job.",
    ),
    (
        "code",
        """\
display(frame.groupby(["usable", "label"]).size().rename("rows").to_frame())
share = (frame[frame.usable].label != NONE).mean()
print(f"positive (pre-failure) share of usable rows: {share:.1%}")""",
    ),
    (
        "md",
        "## 5. Normal vs pre-failure\n\nThe trend (slope) features separate pre-failure "
        "rows from normal rows much better than the raw levels early in a ramp - which is why "
        "the model can warn before a static threshold is crossed.",
    ),
    (
        "code",
        """\
cols = ["disk_slope_5m", "memory_slope_5m", "cpu_slope_5m", "error_ratio_slope_5m"]
usable = frame[frame.usable]
fig, axes = plt.subplots(1, 4, figsize=(14, 3.5))
for ax, col in zip(axes, cols):
    groups = [usable.loc[usable.label == lab, col] for lab in [NONE, *FAILURE_TYPES]]
    ax.boxplot(groups, showfliers=False); ax.set_xticks(range(1, 6), ["none", "disk", "mem", "cpu", "crash"])
    ax.set_title(col)
plt.tight_layout()""",
    ),
    (
        "md",
        "## 6. Observations\n\n* Every scenario shows a gradual build-up before the hard "
        "failure; the length of that build-up is the maximum possible lead time.\n"
        "* Normal operation has a slow sine-shaped load cycle (loadgen) and ~1 % background "
        "errors, so the models must not treat ordinary variation as a failure.\n"
        "* `service_crash` is preceded by rising errors and latency; a crash without any warning "
        "signs cannot be predicted by any metric-based model (a known limitation).",
    ),
]

EVAL = [
    (
        "md",
        "# PMIMS - Model evaluation\n\nOut-of-fold predictions from grouped cross-validation "
        "(rows of one episode, or one 20-minute normal block, are never split between train and "
        "test). Same code as `make train` (`services/ml-service/ml_service/training.py`).",
    ),
    ("code", SETUP),
    (
        "code",
        """\
timeline = training.cross_validate_timeline(frame, cfg)  # every row of each test fold
scores, details = training.evaluate(frame, timeline, episodes, cfg, excluded)
oof = timeline[frame.loc[timeline.index, "usable"].to_numpy()]  # the scored rows
pd.Series(scores).round(3).to_frame("value")""",
    ),
    ("md", "## 1. Row-level precision / recall vs threshold"),
    (
        "code",
        """\
labels = frame.loc[oof.index, "label"]
rows = [dict(threshold=t, **evaluation.binary_metrics(labels, oof["any"], t)) for t in np.arange(0.1, 0.95, 0.05)]
curve = pd.DataFrame(rows)
ax = curve.plot(x="threshold", y=["precision", "recall", "f1", "false_alarm_rate"], figsize=(8, 4), marker=".")
ax.axvline(cfg.threshold, c="grey", ls="--"); ax.set_ylim(0, 1.02); ax.set_title("Metrics vs alert threshold")""",
    ),
    ("md", "## 2. Failure type: confusion matrix (pre-failure rows only)"),
    (
        "code",
        """\
pos = labels != NONE
pred_type = oof.loc[pos, FAILURE_TYPES].idxmax(axis=1)
pd.crosstab(labels[pos], pred_type, rownames=["actual"], colnames=["predicted"])""",
    ),
    (
        "md",
        "## 3. Lead time: ML alert vs classic threshold alert\n\nPositive = minutes of "
        "warning BEFORE the failure. The classic rules can only fire after the failure "
        "(negative). Alerts require the condition for 2 minutes, exactly like the Prometheus rules.",
    ),
    (
        "code",
        """\
ep = details["episodes"].copy()
display(ep[["scenario", "host", "ramp_min", "detected_before_failure", "lead_time_min", "classic_lead_time_min"]].round(1))
ep.groupby("scenario")[["lead_time_min", "classic_lead_time_min"]].median().plot.bar(figsize=(8, 4))
plt.axhline(0, c="black"); plt.ylabel("minutes before failure"); plt.title("Median lead time per scenario")""",
    ),
    ("md", "## 4. Time-to-exhaustion forecast: Holt vs linear"),
    (
        "code",
        """\
fe = details["forecast_errors"]
if fe.empty:
    print("no disk_fill / memory_leak episodes")
else:
    fig, ax = plt.subplots(figsize=(6, 6))
    for method, g in fe.groupby("method"):
        ax.scatter(g.actual_min, g.predicted_min.clip(upper=60), s=10, label=method, alpha=0.6)
    ax.plot([0, 30], [0, 30], c="grey"); ax.set_xlim(0, 30); ax.set_ylim(0, 60)
    ax.set_xlabel("actual minutes to failure"); ax.set_ylabel("predicted (clipped at 60)"); ax.legend()""",
    ),
    ("md", "## 5. What the classifier relies on"),
    (
        "code",
        """\
bundle = training.fit_bundle(frame, cfg)
training.feature_importances(bundle).head(15).plot.barh(x="feature", y="importance", figsize=(7, 5), legend=False)
plt.gca().invert_yaxis()""",
    ),
    (
        "md",
        "## 6. Limitations\n\n* Small dataset (a few hours, ~2-3 episodes per scenario); "
        "the numbers have wide uncertainty. Phase 7 repeats every scenario on AWS.\n"
        "* Simulated faults ramp linearly; real failures can be more irregular.\n"
        "* Lead time is bounded by the ramp length of the experiments (12-20 min here).",
    ),
]


def notebook(cells: list[tuple[str, str]]) -> dict:
    def cell(index: int, kind: str, source: str) -> dict:
        base = {"id": f"cell-{index:02d}",  # stable ids (required by nbformat 4.5+)
                "cell_type": "markdown" if kind == "md" else "code", "metadata": {},
                "source": source.splitlines(keepends=True)}  # fmt: skip
        if kind == "code":
            base.update({"execution_count": None, "outputs": []})
        return base

    return {
        "cells": [cell(i, k, s) for i, (k, s) in enumerate(cells)],
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--execute", action="store_true", help="run them and save the outputs")
    args = parser.parse_args()
    paths = []
    for name, cells in (("01_eda.ipynb", EDA), ("02_model_evaluation.ipynb", EVAL)):
        path = HERE / name
        path.write_text(json.dumps(notebook(cells), indent=1) + "\n", encoding="utf-8")
        paths.append(path)
        print(f"wrote {path}")
    if args.execute:
        import nbformat
        from nbclient import NotebookClient

        for path in paths:
            nb = nbformat.read(path, as_version=4)
            NotebookClient(nb, timeout=900, resources={"metadata": {"path": str(HERE)}}).execute()
            nbformat.write(nb, path)
            print(f"executed {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
