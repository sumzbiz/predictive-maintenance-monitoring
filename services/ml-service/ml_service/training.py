"""Training pipeline: data -> features -> labels -> cross-validated evaluation -> final models.

Kept free of MLflow so it can be unit-tested; train.py adds the MLflow logging and promotion.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.model_selection import StratifiedGroupKFold

from ml_service import drift, evaluation
from ml_service.features import ANOMALY_COLUMNS, build_features, feature_columns
from ml_service.labels import CLASSES, NONE, Episode, label_rows
from ml_service.models import ModelBundle, train_anomaly_models, train_classifier


@dataclass
class TrainConfig:
    horizon_s: int = 1800  # predict failures in the next 30 minutes
    threshold: float = 0.5  # P(failure) needed for an alert
    alert_for_s: int = 120  # the alert rule's `for:` (2 min = 4 evaluations at 30 s)
    folds: int = 5
    seed: int = 42
    include_time_of_day: bool = False  # see features.py: needs days of data to be meaningful
    score_after_recovery: bool = True  # see labels.py: learn that "just recovered" is normal

    def params(self) -> dict:
        return asdict(self)


def load_metrics(raw_dir: Path, pattern: str = "metrics_*.csv") -> pd.DataFrame:
    """All exported metric CSVs, de-duplicated (exports may overlap)."""
    files = sorted(raw_dir.glob(pattern))
    if not files:
        raise FileNotFoundError(f"no {pattern} in {raw_dir} - run `make data-gen` first")
    df = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    return df.drop_duplicates(["timestamp", "host"]).sort_values(["host", "timestamp"])


def prepare(
    metrics: pd.DataFrame,
    episodes: list[Episode],
    cfg: TrainConfig,
    excluded: list[Episode] | None = None,
) -> pd.DataFrame:
    """Feature rows joined with their labels (`excluded` experiment windows are dropped)."""
    feats = build_features(metrics)
    labels = label_rows(
        feats,
        episodes,
        horizon_s=cfg.horizon_s,
        excluded=excluded,
        score_after_recovery=cfg.score_after_recovery,
    )
    return pd.concat([feats, labels], axis=1)


def _proba_all_classes(model, x: np.ndarray) -> np.ndarray:
    """predict_proba with a column for every class, even if a fold never saw one."""
    proba = model.predict_proba(x)
    out = np.zeros((len(x), len(CLASSES)))
    for j, cls in enumerate(model.classes_):
        out[:, CLASSES.index(cls)] = proba[:, j]
    return out


def cross_validate_timeline(frame: pd.DataFrame, cfg: TrainConfig) -> pd.DataFrame:
    """Out-of-fold class probabilities for every row of every test group - including rows
    that are not used for training/scoring (during a failure, right after it). That is the
    timeline the live service would produce, so the alert simulation can use all of it.

    Grouped: all rows of one episode (or one 20-min normal block) stay in the same fold, so
    the model is never tested on rows whose neighbours it was trained on.
    Stratified: the episodes of each failure type are spread over the folds. Plain GroupKFold
    balances only fold SIZES and can put every episode of one type into the same test fold,
    leaving the model to predict a failure type it never saw in training.
    """
    cols = feature_columns(cfg.include_time_of_day)
    usable = frame[frame["usable"]]
    x, y, groups = usable[cols].to_numpy(), usable["label"].to_numpy(), usable["segment"]
    folds = min(cfg.folds, groups.nunique())
    parts = []
    splitter = StratifiedGroupKFold(n_splits=folds, shuffle=True, random_state=cfg.seed)
    for train_idx, test_idx in splitter.split(x, y, groups):
        model = train_classifier(x[train_idx], y[train_idx], cfg.seed)
        test_rows = frame[frame["segment"].isin(set(groups.iloc[test_idx]))]
        proba = _proba_all_classes(model, test_rows[cols].to_numpy())
        parts.append(pd.DataFrame(proba, columns=CLASSES, index=test_rows.index))
    result = pd.concat(parts).sort_index()
    result["any"] = 1.0 - result[NONE]
    return result


def cross_validate(frame: pd.DataFrame, cfg: TrainConfig) -> pd.DataFrame:
    """Out-of-fold class probabilities for every usable row (the scored rows)."""
    timeline = cross_validate_timeline(frame, cfg)
    return timeline[frame.loc[timeline.index, "usable"].to_numpy()]


def evaluate(
    frame: pd.DataFrame,
    oof: pd.DataFrame,
    episodes: list[Episode],
    cfg: TrainConfig,
    excluded: list[Episode] | None = None,
) -> tuple[dict[str, float], dict[str, pd.DataFrame]]:
    """All metrics (flat dict for MLflow) plus detail tables (saved as artifacts).

    `oof`: out-of-fold predictions, from cross_validate_timeline (preferred: alerts are then
    simulated on the full timeline, incl. after recoveries) or cross_validate (scored rows
    only). Precision/recall/F1 always use the scored (usable) rows only.
    Alerts during `excluded` experiments are neither predictions nor false alarms.
    """
    every_experiment = episodes + list(excluded or [])
    timeline = oof
    oof = oof[frame.loc[oof.index, "usable"].to_numpy()]
    usable = frame.loc[oof.index]
    metrics = evaluation.binary_metrics(usable["label"], oof["any"], cfg.threshold)

    # Failure-type accuracy on the rows that are truly pre-failure.
    positive = usable["label"] != NONE
    predicted_type = oof.loc[positive, CLASSES[1:]].idxmax(axis=1)
    metrics["type_accuracy"] = float((predicted_type == usable.loc[positive, "label"]).mean())

    # Alerts as Prometheus would raise them, on the out-of-fold predictions. Rows without a
    # prediction (excluded test windows) count as "not above threshold".
    condition = pd.Series(False, index=frame.index)
    condition.loc[timeline.index] = timeline["any"] >= cfg.threshold
    onsets = evaluation.alert_onsets(frame, condition, cfg.alert_for_s)
    leads = evaluation.episode_lead_times(onsets, episodes)
    metrics.update(evaluation.summarise_leads(leads, "ml_"))
    false_count, normal_hours = evaluation.false_alarms(onsets, frame, every_experiment)
    metrics["ml_false_alarms"] = float(false_count)
    metrics["normal_hours"] = normal_hours
    metrics["ml_false_alarms_per_hour"] = false_count / normal_hours if normal_hours else 0.0
    # After-effect: an alert that started before the failure and keeps firing after recovery
    # is not a NEW false alarm, but the operator still sees a warning for a healthy host.
    firing = evaluation.firing_mask(frame, condition, cfg.alert_for_s)
    after = evaluation.firing_after_recovery(frame, firing, episodes, experiments=every_experiment)
    if len(after):
        minutes = after["alert_min_after_recovery"]
        metrics["ml_alert_min_after_recovery_mean"] = float(minutes.mean())
        metrics["ml_alert_min_after_recovery_max"] = float(minutes.max())
        metrics["ml_episodes_alerting_after_recovery"] = float((minutes > 0).sum())
    noise_min, healthy_h = evaluation.healthy_alert_minutes(frame, firing, every_experiment)
    metrics["ml_alert_min_while_healthy"] = noise_min
    metrics["healthy_hours"] = healthy_h
    metrics["ml_alert_min_while_healthy_per_hour"] = noise_min / healthy_h if healthy_h else 0.0

    classic = evaluation.classic_onsets(frame)
    classic_leads = evaluation.episode_lead_times(classic, episodes)
    metrics.update(evaluation.summarise_leads(classic_leads, "classic_"))
    classic_false, _ = evaluation.false_alarms(classic, frame, every_experiment)
    metrics["classic_false_alarms_per_hour"] = classic_false / normal_hours if normal_hours else 0.0

    tte = evaluation.evaluate_forecast(frame, episodes)
    metrics.update(evaluation.forecast_metrics(tte))

    leads = leads.merge(
        classic_leads[["episode_id", "lead_time_min"]].rename(
            columns={"lead_time_min": "classic_lead_time_min"}
        ),
        on="episode_id",
        how="left",
    )
    details = {"episodes": leads, "forecast_errors": tte}
    return metrics, details


def fit_bundle(frame: pd.DataFrame, cfg: TrainConfig, version: str = "dev") -> ModelBundle:
    """Final models on ALL usable data (the cross-validation above estimated their quality)."""
    cols = feature_columns(cfg.include_time_of_day)
    usable = frame[frame["usable"]]
    classifier = train_classifier(usable[cols].to_numpy(), usable["label"].to_numpy(), cfg.seed)
    normal = usable[(usable["label"] == NONE) & (usable["episode_id"] == "")]
    anomaly = train_anomaly_models(normal, ANOMALY_COLUMNS, cfg.seed)
    return ModelBundle(
        classifier=classifier,
        feature_columns=cols,
        anomaly_models=anomaly,
        anomaly_columns=ANOMALY_COLUMNS,
        horizon_s=cfg.horizon_s,
        threshold=cfg.threshold,
        version=version,
        reference=drift.reference_stats(normal),
        trained_until=float(frame["timestamp"].max()),
    )


def feature_importances(bundle: ModelBundle) -> pd.DataFrame:
    return (
        pd.DataFrame(
            {
                "feature": bundle.feature_columns,
                "importance": bundle.classifier.feature_importances_,
            }
        )
        .sort_values("importance", ascending=False)
        .reset_index(drop=True)
    )
