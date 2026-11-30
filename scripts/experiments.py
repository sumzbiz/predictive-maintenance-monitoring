#!/usr/bin/env python3
"""Reproduce the two model enhancements of RESULTS.md section 5 on the real datasets.

  1. after-effect: old labels vs "score the rows after recovery", each with and without the
     drop-from-peak features - alert time on healthy hosts, false alarms, lead time.
  2. drift guard: each model's training reference vs its own data and the OTHER environment's
     data - drift score and how often `drift > 4 for 30 min` (ModelDriftDetected) would fire.

Datasets (skipped if missing): the local simulation (data/raw, data/labels/chaos_events.jsonl)
and the AWS run (data/aws/raw, data/aws/labels/aws_events.jsonl; `make aws-results`).
Usage: make experiments   (writes data/eval/experiments.json; takes a few minutes)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "services" / "ml-service"))

from ml_service import drift, features, training  # noqa: E402
from ml_service.labels import NONE, load_episodes  # noqa: E402

DATASETS = {
    "local": ("data/raw", "data/labels/chaos_events.jsonl", "data/labels/smoke_events.jsonl"),
    "aws": ("data/aws/raw", "data/aws/labels/aws_events.jsonl", "data/aws/labels/e2e_events.jsonl"),
}
WINDOW_ROWS = 140  # the live service looks at 35 min of 15 s rows
EVERY = 2  # one drift evaluation every 30 s (the Prometheus rule interval)
FOR_EVALS = 60  # `for: 30m` at 30 s
KEYS = [
    "f1",
    "ml_detection_rate",
    "ml_lead_time_median_min",
    "ml_false_alarms",
    "ml_false_alarms_per_hour",
    "ml_alert_min_after_recovery_mean",
    "ml_alert_min_after_recovery_max",
    "ml_episodes_alerting_after_recovery",
    "ml_alert_min_while_healthy",
    "healthy_hours",
    "ml_alert_min_while_healthy_per_hour",
]
FULL_COLUMNS = features.feature_columns


def without_drop(include_time_of_day: bool = False) -> list[str]:
    return [c for c in FULL_COLUMNS(include_time_of_day) if not c.endswith("drop_15m")]


def load(name: str):
    raw, labels, excluded = (REPO / p for p in DATASETS[name])
    if not raw.exists() or not labels.exists():
        return None
    return training.load_metrics(raw), load_episodes(labels), load_episodes(excluded)


def after_effect(metrics, episodes, excluded) -> dict:
    out = {}
    for scored in (False, True):
        cfg = training.TrainConfig(score_after_recovery=scored)
        frame = training.prepare(metrics, episodes, cfg, excluded)
        for name, columns in (("baseline features", without_drop), ("+ drop_15m", FULL_COLUMNS)):
            training.feature_columns = columns  # the variant's feature set
            try:
                timeline = training.cross_validate_timeline(frame, cfg)
                scores, _ = training.evaluate(frame, timeline, episodes, cfg, excluded)
            finally:
                training.feature_columns = FULL_COLUMNS
            label = f"{'recovery rows scored' if scored else 'old labels'} / {name}"
            out[label] = {k: round(float(scores.get(k, float("nan"))), 3) for k in KEYS}
            print(f"  {label:42s} {out[label]}", flush=True)
    return out


def drift_replay(ref: dict, frame, experiments) -> dict:
    """Replay the live drift computation over the whole dataset, host by host."""
    scores, healthy_scores, firing, total = [], [], 0, 0
    for host, g in frame.sort_values("timestamp").groupby("host"):
        g = g.reset_index(drop=True)
        run = 0
        for end in range(WINDOW_ROWS, len(g), EVERY):
            window = g.iloc[end - WINDOW_ROWS : end]
            if window["timestamp"].iloc[-1] - window["timestamp"].iloc[0] > (WINDOW_ROWS + 8) * 15:
                run = 0  # monitoring gap: no continuous window
                continue
            found = drift.host_drift(window, ref)
            score = found["score"] if found else 0.0
            ts = window["timestamp"].iloc[-1]
            sick = any(e.host == host and e.start <= ts <= e.end for e in experiments)
            scores.append(score)
            if not sick:
                healthy_scores.append(score)
            run = run + 1 if score > drift.THRESHOLD else 0
            total += 1
            firing += run >= FOR_EVALS
    return {
        "healthy_median_score": round(float(np.median(healthy_scores)), 2),
        "share_of_evaluations_over_4": round(float(np.mean(np.array(scores) > 4)), 3),
        "share_of_time_alert_firing": round(firing / total, 3) if total else 0.0,
    }


def main() -> int:
    results: dict = {"after_effect": {}, "drift": {}}
    frames, references = {}, {}
    for name in DATASETS:
        data = load(name)
        if data is None:
            print(f"{name}: dataset not found - skipped")
            continue
        metrics, episodes, excluded = data
        print(f"== {name}: after-effect experiment")
        results["after_effect"][name] = after_effect(metrics, episodes, excluded)
        cfg = training.TrainConfig()
        frame = training.prepare(metrics, episodes, cfg, excluded)
        normal = frame[frame["usable"] & (frame["label"] == NONE) & (frame["episode_id"] == "")]
        frames[name] = (frame, episodes + excluded)
        references[name] = drift.reference_stats(normal)
    print("== drift guard (model reference -> data)")
    for model_env, ref in references.items():
        for data_env, (frame, experiments) in frames.items():
            key = f"{model_env} model on {data_env} data"
            results["drift"][key] = drift_replay(ref, frame, experiments)
            print(f"  {key:26s} {results['drift'][key]}", flush=True)
    out = REPO / "data" / "eval" / "experiments.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
