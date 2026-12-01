#!/usr/bin/env python3
"""Train, evaluate, log to MLflow and (only if better) promote the PMIMS models.

  python services/ml-service/train.py                      # uses data/raw + data/labels
  python services/ml-service/train.py --no-mlflow          # offline: only writes models/

Steps
  1. load the exported metrics (data/raw/metrics_*.csv) and the chaos labels
  2. build features + labels, cross-validate the failure classifier (grouped by episode)
  3. evaluate: precision / recall / F1 / false-alarm rate, alert lead time vs the classic
     rules, time-to-exhaustion error (Holt vs linear)
  4. train the final bundle on all data, log everything to MLflow as a new model version
  5. promote: the new version gets the `production` alias only if its cross-validated F1 is
     higher than the current production version's (and above a minimum quality gate)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ml_service import training  # noqa: E402
from ml_service.labels import load_episodes  # noqa: E402

# Repository root when run from a checkout (services/ml-service/train.py); inside the image the
# script is /app/train.py, which has no grand-parent: use / (data is mounted at /data there).
_HERE = Path(__file__).resolve()
REPO = _HERE.parents[2] if len(_HERE.parents) > 2 else Path("/")
MODEL_NAME = "pmims-failure-predictor"
EXPERIMENT = "pmims-failure-prediction"
PRIMARY_METRIC = "f1"
MIN_PRIMARY = 0.5  # never promote a model worse than this, even if nothing is in production


def should_promote(new: dict[str, float], current: dict[str, float] | None) -> tuple[bool, str]:
    score = new.get(PRIMARY_METRIC, 0.0)
    if score < MIN_PRIMARY:
        return False, f"{PRIMARY_METRIC}={score:.3f} is below the quality gate {MIN_PRIMARY}"
    if current is None:
        return True, "no production model yet"
    old = current.get(PRIMARY_METRIC, 0.0)
    if score > old:
        return True, f"{PRIMARY_METRIC} {score:.3f} > production {old:.3f}"
    return False, f"{PRIMARY_METRIC} {score:.3f} <= production {old:.3f}"


def write_reports(out_dir: Path, metrics: dict, details: dict, importances) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=2, sort_keys=True))
    for name, table in details.items():
        table.to_csv(out_dir / f"{name}.csv", index=False)
    importances.to_csv(out_dir / "feature_importances.csv", index=False)


def log_and_promote(bundle_path: Path, report_dir: Path, cfg, metrics: dict) -> str:
    import mlflow
    from mlflow.exceptions import MlflowException
    from mlflow.tracking import MlflowClient

    mlflow.set_experiment(EXPERIMENT)
    client = MlflowClient()
    with mlflow.start_run(run_name=f"train-{time.strftime('%Y%m%d-%H%M%S')}") as run:
        mlflow.log_params(cfg.params())
        mlflow.log_metrics({k: v for k, v in metrics.items() if v == v})  # drop NaN
        mlflow.log_artifact(str(bundle_path), artifact_path="model")
        mlflow.log_artifacts(str(report_dir), artifact_path="evaluation")
        source = f"{run.info.artifact_uri}/model"

    try:
        client.get_registered_model(MODEL_NAME)
    except MlflowException:
        client.create_registered_model(MODEL_NAME, description="PMIMS failure predictor bundle")
    version = client.create_model_version(MODEL_NAME, source=source, run_id=run.info.run_id)

    try:
        current = client.get_model_version_by_alias(MODEL_NAME, "production")
        current_metrics = client.get_run(current.run_id).data.metrics
    except MlflowException:
        current, current_metrics = None, None
    promote, reason = should_promote(metrics, current_metrics)
    client.set_model_version_tag(MODEL_NAME, version.version, "promotion", reason)
    if promote:
        client.set_registered_model_alias(MODEL_NAME, "production", version.version)
    verdict = "PROMOTED to production" if promote else "kept as candidate"
    return f"model version {version.version}: {verdict} ({reason})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--raw-dir", type=Path, default=REPO / "data" / "raw")
    parser.add_argument("--labels", type=Path, default=REPO / "data/labels/chaos_events.jsonl")
    parser.add_argument("--horizon-min", type=float, default=30)
    parser.add_argument("--models-dir", type=Path, default=REPO / "models")
    parser.add_argument(
        "--mlflow-uri", default=os.getenv("MLFLOW_TRACKING_URI", "http://localhost:5000")
    )
    parser.add_argument(
        "--exclude-labels",
        type=Path,
        nargs="*",
        default=[
            REPO / "data/labels/smoke_events.jsonl",
            REPO / "data/labels/e2e_events.jsonl",
            REPO / "data/labels/demo_events.jsonl",  # Control Room "Try it" buttons
        ],
        help="experiments NOT part of the dataset (smoke / end-to-end tests): windows dropped",
    )
    parser.add_argument("--no-mlflow", action="store_true")
    args = parser.parse_args(argv)

    cfg = training.TrainConfig(horizon_s=int(args.horizon_min * 60))
    episodes = load_episodes(args.labels)
    excluded = [ep for path in args.exclude_labels for ep in load_episodes(path)]
    failed = sum(e.failure is not None for e in episodes)
    print(f"episodes: {len(episodes)} ({failed} reached failure); excluded tests: {len(excluded)}")
    frame = training.prepare(training.load_metrics(args.raw_dir), episodes, cfg, excluded)
    counts = frame[frame["usable"]]["label"].value_counts().to_dict()
    print(f"rows: {len(frame)}, usable label counts: {counts}")

    oof = training.cross_validate_timeline(frame, cfg)  # full timeline: alerts after recovery too
    metrics, details = training.evaluate(frame, oof, episodes, cfg, excluded)
    version = time.strftime("%Y%m%d-%H%M%S")
    bundle = training.fit_bundle(frame, cfg, version=version)
    bundle.metrics = metrics

    report_dir = REPO / "data" / "eval" / version
    write_reports(report_dir, metrics, details, training.feature_importances(bundle))
    with tempfile.TemporaryDirectory() as tmp:
        bundle_path = bundle.save(Path(tmp) / "bundle.joblib")
        args.models_dir.mkdir(parents=True, exist_ok=True)
        bundle.save(args.models_dir / "candidate.joblib")
        if args.no_mlflow:
            verdict = "MLflow skipped (--no-mlflow)"
        else:
            import mlflow

            mlflow.set_tracking_uri(args.mlflow_uri)
            verdict = log_and_promote(bundle_path, report_dir, cfg, metrics)
            if "PROMOTED" in verdict:
                bundle.save(args.models_dir / "production.joblib")

    print(json.dumps({k: round(v, 4) for k, v in sorted(metrics.items())}, indent=2))
    print(f"reports: {report_dir}")
    print(verdict)
    return 0


if __name__ == "__main__":
    sys.exit(main())
