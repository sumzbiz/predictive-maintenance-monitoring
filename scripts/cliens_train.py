#!/usr/bin/env python3
"""Train the PMIMS model for CLIENS, and report each group of hosts separately.

Same pipeline as services/ml-service/train.py (features, labels, timeline cross-validation,
evaluation, final fit), on two data sources:

  * data/cliens/raw/*.csv + data/labels/cliens_events.jsonl - the failure tests on the CLIENS
    production copy (host cliens-local) and the live site's normal behaviour (host cliens, no
    failures - never tested there); `make retrain` adds the last week every Sunday
  * the former lab's dataset (data/raw + data/labels/chaos_events.jsonl; hosts target-1/2,
    removed 2026-12-05, code at git tag lab-final): history data with many more failure
    examples than CLIENS has yet, kept in training (owner decision: keep model v4's recipe)

The metrics are reported for all data and for each group of hosts. Promotion (--promote):
  * ordinary retraining (the production model already knows every host): the FAIR test -
    both models scored on the recent data neither has seen (holdout_comparison below,
    train.should_promote_on_holdout; owner request 2026-12-06)
  * a model that ADDS hosts production never saw: the per-group, like-for-like rule
    (train.should_promote_with_new_hosts, owner decision 2026-12-02; model v4)

  .venv/bin/python scripts/cliens_train.py                 # evaluate, save a candidate
  .venv/bin/python scripts/cliens_train.py --promote       # + MLflow, promote only if better
"""

from __future__ import annotations

import argparse
import calendar
import json
import sys
import tempfile
import time
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "services" / "ml-service"))
sys.path.insert(0, str(REPO / "chaos"))

import run as chaos_run  # noqa: E402 - chaos/run.py (stdlib only): the scenario definitions
import train  # noqa: E402 - services/ml-service/train.py (promotion rule, MLflow logging)
from ml_service import evaluation, training  # noqa: E402
from ml_service.labels import CLASSES, load_episodes  # noqa: E402
from ml_service.models import ModelBundle  # noqa: E402

GROUPS = {
    "lab": ("target-1", "target-2"),  # the former simulated lab (history data)
    "cliens": ("cliens", "cliens-local"),
    "live": ("cliens",),  # the real site: normal data only, so only false alarms can happen
    "copy": ("cliens-local",),  # the local copy with the failure tests
}
# CLIENS has no fault switch, so a crash or a website outage is SUDDEN: minutes of normal data,
# then the part stops. Labelling those minutes "a failure is coming" would teach the classifier
# that normal data predicts a failure (= false alarms). These episodes measure the reactive path
# (detection, restart) and are excluded from training like the smoke/end-to-end tests. Taken
# from the scenarios' own `sudden` flag (chaos/run.py): a hand-kept list missed web_down once
# (2026-12-06, the first data generation with website-down tests: training failed).
SUDDEN = {(chaos_run.COPY_HOST, name) for name, sc in chaos_run.SCENARIOS.items() if sc.sudden}
SHOWN = [  # the numbers worth reading side by side (all are in the saved reports)
    "precision", "recall", "f1", "false_alarm_rate", "type_accuracy", "ml_episodes",
    "ml_detection_rate", "ml_lead_time_median_min", "classic_lead_time_median_min",
    "ml_false_alarms_per_hour", "ml_alert_min_while_healthy_per_hour", "normal_hours",
]  # fmt: skip


def load_all(raw_dirs: list[Path]) -> pd.DataFrame:
    frames = [training.load_metrics(d) for d in raw_dirs if any(d.glob("metrics_*.csv"))]
    df = pd.concat(frames, ignore_index=True)
    return df.drop_duplicates(["timestamp", "host"]).sort_values(["host", "timestamp"])


def normal_only_metrics(frame, oof, cfg, excluded) -> dict[str, float]:
    """Hosts with normal data only (the live site): false alarms are all that can happen."""
    condition = pd.Series(False, index=frame.index)
    condition.loc[oof.index] = oof["any"] >= cfg.threshold
    onsets = evaluation.alert_onsets(frame, condition, cfg.alert_for_s)
    false_count, normal_hours = evaluation.false_alarms(onsets, frame, excluded)
    firing = evaluation.firing_mask(frame, condition, cfg.alert_for_s)
    noise_min, healthy_h = evaluation.healthy_alert_minutes(frame, firing, excluded)
    scored = oof[frame.loc[oof.index, "usable"].to_numpy()]
    return {
        "false_alarm_rate": float((scored["any"] >= cfg.threshold).mean()) if len(scored) else 0.0,
        "ml_false_alarms": float(false_count),
        "normal_hours": normal_hours,
        "ml_false_alarms_per_hour": false_count / normal_hours if normal_hours else 0.0,
        "ml_alert_min_while_healthy_per_hour": noise_min / healthy_h if healthy_h else 0.0,
    }


def evaluate_group(frame, oof, episodes, cfg, excluded, hosts) -> dict[str, float]:
    sub = frame[frame["host"].isin(hosts)]
    if sub.empty:
        return {}
    sub_oof = oof[oof.index.isin(sub.index)]
    mine = [e for e in episodes if e.host in hosts]
    theirs = [e for e in excluded if e.host in hosts]
    if not mine:
        return normal_only_metrics(sub, sub_oof, cfg, theirs)
    metrics, _ = training.evaluate(sub, sub_oof, mine, cfg, theirs)
    return metrics


def production_cutoff(production: ModelBundle) -> float:
    """Newest data the production model may have seen. Bundles from before `trained_until`
    existed: their version time (YYYYmmdd-HHMMSS, the training run) - no row can be newer."""
    if getattr(production, "trained_until", None):
        return float(production.trained_until)
    return float(calendar.timegm(time.strptime(production.version, "%Y%m%d-%H%M%S")))


def holdout_comparison(frame, episodes, excluded, cfg, production: ModelBundle) -> dict:
    """Both models on the data newer than production's training (the fair test).

    challenger = this recipe trained only on rows older than the cutoff minus the horizon
    (a row's label looks one horizon ahead, so later rows would leak holdout failures).
    Episodes that straddle the cutoff are left out of the scoring."""
    cutoff = production_cutoff(production)
    hold = frame[(frame["timestamp"] > cutoff) & frame["host"].isin(GROUPS["cliens"])]
    hold_eps = [e for e in episodes if e.start > cutoff and e.host in GROUPS["cliens"]]
    straddle = [e for e in episodes if e.start <= cutoff < e.end]
    hold_excl = [e for e in excluded if e.end > cutoff] + straddle
    out = {"cutoff": cutoff, "episodes": len(hold_eps), "rows": len(hold)}
    if hold.empty:
        return {**out, "normal_hours": 0.0}
    challenger = training.fit_bundle(frame[frame["timestamp"] < cutoff - cfg.horizon_s], cfg)
    scored = {}
    for name, model in (("production", production), ("challenger", challenger)):
        predicted = model.failure_probabilities(hold)
        for cls in CLASSES[1:]:
            if cls not in predicted:
                predicted[cls] = 0.0
        scored[name] = evaluate_group(hold, predicted, hold_eps, cfg, hold_excl, GROUPS["cliens"])
    hours = scored["production"].get("normal_hours", 0.0)
    return {**out, "normal_hours": hours, **scored}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--raw-dirs", type=Path, nargs="+",
                        default=[REPO / "data/raw", REPO / "data/cliens/raw"])  # fmt: skip
    parser.add_argument("--labels", type=Path, nargs="+",
                        default=[REPO / "data/labels/chaos_events.jsonl",
                                 REPO / "data/labels/cliens_events.jsonl"])  # fmt: skip
    parser.add_argument("--exclude-labels", type=Path, nargs="*",
                        default=[REPO / "data/labels/smoke_events.jsonl",
                                 REPO / "data/labels/e2e_events.jsonl",
                                 REPO / "data/labels/demo_events.jsonl"])  # fmt: skip
    parser.add_argument("--models-dir", type=Path, default=REPO / "data/cliens/models")
    parser.add_argument("--mlflow-uri", default="http://localhost:5000")
    parser.add_argument("--promote", action="store_true", help="log to MLflow + promotion rule")
    parser.add_argument(
        "--compare", type=Path, default=REPO / "models/production.joblib",
        help="also score this (production) bundle on the CLIENS hosts it never saw",
    )  # fmt: skip
    args = parser.parse_args(argv)

    cfg = training.TrainConfig()
    every = [ep for path in args.labels for ep in load_episodes(path)]
    episodes = [ep for ep in every if (ep.host, ep.scenario) not in SUDDEN]
    excluded = [ep for path in args.exclude_labels for ep in load_episodes(path)]
    excluded += [ep for ep in every if (ep.host, ep.scenario) in SUDDEN]
    metrics_df = load_all(args.raw_dirs)
    hosts = sorted(metrics_df["host"].unique())
    print(f"hosts: {hosts}; episodes: {len(episodes)}; excluded tests: {len(excluded)}")

    frame = training.prepare(metrics_df, episodes, cfg, excluded)
    oof = training.cross_validate_timeline(frame, cfg)
    overall, details = training.evaluate(frame, oof, episodes, cfg, excluded)
    by_group = {
        name: evaluate_group(frame, oof, episodes, cfg, excluded, members)
        for name, members in GROUPS.items()
    }

    print(f"\n{'metric':40} {'all':>9}" + "".join(f" {g:>9}" for g in GROUPS))
    for key in SHOWN:
        cells = [overall.get(key)] + [by_group[g].get(key) for g in GROUPS]
        print(f"{key:40} " + " ".join("        -" if v is None else f"{v:9.3f}" for v in cells))

    production = ModelBundle.load(args.compare) if args.compare and args.compare.exists() else None
    known = set(production.anomaly_models) - {"_global"} if production else set()
    new_hosts = [h for h in hosts if h not in known] if production else []
    if production is not None and new_hosts:
        # The production model never saw these hosts, so on their rows it is as out-of-sample
        # as the candidate's cross-validated predictions: a fair, like-for-like comparison.
        rows = frame[frame["host"].isin(GROUPS["cliens"])]
        predicted = production.failure_probabilities(rows)
        for cls in CLASSES[1:]:
            if cls not in predicted:
                predicted[cls] = 0.0
        print()
        print(f"On the CLIENS hosts: production {production.version} vs this candidate")
        columns = ("prod live", "cand live", "prod copy", "cand copy")
        print(f"{'metric':40}" + "".join(f" {c:>10}" for c in columns))
        prod = {g: evaluate_group(frame, predicted, episodes, cfg, excluded, GROUPS[g])
                for g in ("live", "copy")}  # fmt: skip
        for key in SHOWN:
            cells = [prod["live"].get(key), by_group["live"].get(key),
                     prod["copy"].get(key), by_group["copy"].get(key)]  # fmt: skip
            text = " ".join("         -" if v is None else f"{v:10.3f}" for v in cells)
            print(f"{key:40} {text}")
        by_group["production_on_live"] = prod["live"]
        by_group["production_on_copy"] = prod["copy"]

    version = time.strftime("%Y%m%d-%H%M%S")
    bundle = training.fit_bundle(frame, cfg, version=version)
    bundle.metrics = overall
    report_dir = REPO / "data" / "eval" / f"{version}-cliens"
    train.write_reports(report_dir, overall, details, training.feature_importances(bundle))
    (report_dir / "metrics_by_group.json").write_text(
        json.dumps(by_group, indent=2, sort_keys=True)
    )
    args.models_dir.mkdir(parents=True, exist_ok=True)
    bundle.save(args.models_dir / "candidate.joblib")
    print(
        f"\nanomaly models for hosts: {sorted(k for k in bundle.anomaly_models if k != '_global')}"
    )
    print(f"reports: {report_dir}")

    if args.promote and not new_hosts:
        # Ordinary retraining: the fair test on the data neither model has seen.
        import mlflow

        fair = holdout_comparison(frame, episodes, excluded, cfg, production)
        (report_dir / "holdout_comparison.json").write_text(
            json.dumps(fair, indent=2, sort_keys=True, default=float)
        )
        print_holdout(fair)

        def rule(new: dict, current: dict | None) -> tuple[bool, str]:
            return train.should_promote_on_holdout(
                fair.get("challenger", {}), fair.get("production", {}),
                fair["episodes"], fair["normal_hours"],
            )  # fmt: skip

        mlflow.set_tracking_uri(args.mlflow_uri)
        with tempfile.TemporaryDirectory() as tmp:
            bundle_path = bundle.save(Path(tmp) / "bundle.joblib")
            verdict = train.log_and_promote(bundle_path, report_dir, cfg, overall, rule=rule)
        print(verdict)
        if "PROMOTED" in verdict:
            bundle.save(REPO / "models" / "production.joblib")
        return 0

    if args.promote:
        if "production_on_copy" not in by_group:
            print("no production model scored on the CLIENS hosts (--compare): not promoting")
            return 1
        import mlflow

        quiet = "ml_alert_min_while_healthy_per_hour"
        # The new hosts are judged on the failure tests (the copy) and on normal operation of
        # the real site (live), both out-of-sample for both models.
        candidate_new = {"f1": by_group["copy"].get("f1", 0.0), quiet: by_group["live"][quiet]}
        production_new = {
            "f1": by_group["production_on_copy"].get("f1", 0.0),
            quiet: by_group["production_on_live"][quiet],
        }

        def rule(new: dict, current: dict | None) -> tuple[bool, str]:
            return train.should_promote_with_new_hosts(
                new, current, by_group["lab"], candidate_new, production_new
            )

        mlflow.set_tracking_uri(args.mlflow_uri)
        with tempfile.TemporaryDirectory() as tmp:
            bundle_path = bundle.save(Path(tmp) / "bundle.joblib")
            verdict = train.log_and_promote(bundle_path, report_dir, cfg, overall, rule=rule)
        print(verdict)
        if "PROMOTED" in verdict:
            bundle.save(REPO / "models" / "production.joblib")
    return 0


def print_holdout(fair: dict) -> None:
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(fair["cutoff"]))
    print(f"\nFair test - data since production's training ({when}):"
          f" {fair['episodes']} failure tests, {fair['normal_hours']:.1f} h normal")  # fmt: skip
    if "production" not in fair:
        return
    print(f"{'metric':40} {'production':>11} {'challenger':>11}")
    for key in SHOWN:
        cells = [fair["production"].get(key), fair["challenger"].get(key)]
        print(f"{key:40} " + " ".join("          -" if v is None else f"{v:11.3f}" for v in cells))


if __name__ == "__main__":
    raise SystemExit(main())
