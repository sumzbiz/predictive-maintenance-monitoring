"""The trained model bundle used by the ML service.

One bundle = everything needed to score a feature row:
  * a RandomForest failure classifier (classes: none + the 4 failure types)
  * one IsolationForest anomaly detector per host (+ a global one for unknown hosts)
  * the feature lists and settings they were trained with

It is saved with joblib and stored as an MLflow artifact. joblib uses pickle, so a bundle must
only ever be loaded from our own MLflow server or models/ folder (never from user input).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest, RandomForestClassifier

GLOBAL = "_global"


@dataclass
class ModelBundle:
    classifier: RandomForestClassifier
    feature_columns: list[str]
    anomaly_models: dict[str, IsolationForest]
    anomaly_columns: list[str]
    horizon_s: int
    threshold: float = 0.5
    version: str = "dev"
    metrics: dict[str, float] = field(default_factory=dict)
    # Normal-operation statistics of the training data, for the drift guard (ml_service.drift).
    # A plain default (not a factory) so bundles saved before this field existed still load.
    reference: dict | None = None
    # Unix time of the newest training row: data after it is unseen by this model, which is
    # what the fair promotion test scores on (scripts/cliens_train.py, owner request 2026-12-06).
    trained_until: float | None = None

    @property
    def classes(self) -> list[str]:
        return [str(c) for c in self.classifier.classes_]

    def failure_probabilities(self, rows: pd.DataFrame) -> pd.DataFrame:
        """P(each failure type within the horizon) for each row; column 'any' = 1 - P(none)."""
        proba = self.classifier.predict_proba(rows[self.feature_columns].to_numpy())
        out = pd.DataFrame(proba, columns=self.classes, index=rows.index)
        out["any"] = 1.0 - out["none"] if "none" in out else out.sum(axis=1)
        return out.drop(columns=["none"], errors="ignore")

    def anomaly_scores(self, rows: pd.DataFrame) -> np.ndarray:
        """0..1 per row; > 0.5 means the host looks unlike its normal behaviour."""
        scores = np.zeros(len(rows))
        for i, (_, row) in enumerate(rows.iterrows()):
            model = self.anomaly_models.get(row["host"]) or self.anomaly_models[GLOBAL]
            x = row[self.anomaly_columns].to_numpy(dtype=float).reshape(1, -1)
            scores[i] = anomaly_to_unit(model.decision_function(x))[0]
        return scores

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(self, path)
        return path

    @staticmethod
    def load(path: Path) -> ModelBundle:
        bundle = joblib.load(path)  # noqa: S301 - only our own artifacts (see module docstring)
        if not isinstance(bundle, ModelBundle):
            raise TypeError(f"{path} is not a PMIMS model bundle")
        return bundle


def anomaly_to_unit(decision: np.ndarray, sharpness: float = 10.0) -> np.ndarray:
    """IsolationForest decision_function (> 0 normal, < 0 anomalous) -> 0..1 (0.5 = boundary)."""
    return 1.0 / (1.0 + np.exp(sharpness * np.asarray(decision, dtype=float)))


def train_anomaly_models(
    normal: pd.DataFrame, columns: list[str], seed: int = 42
) -> dict[str, IsolationForest]:
    """One IsolationForest per host, trained on normal operation only (+ a global model)."""

    def fit(frame: pd.DataFrame) -> IsolationForest:
        model = IsolationForest(n_estimators=200, contamination=0.01, random_state=seed)
        return model.fit(frame[columns].to_numpy(dtype=float))

    models = {host: fit(g) for host, g in normal.groupby("host") if len(g) >= 50}
    models[GLOBAL] = fit(normal)
    return models


def train_classifier(x: np.ndarray, y: np.ndarray, seed: int = 42) -> RandomForestClassifier:
    """RandomForest: robust with little data, no feature scaling needed, explainable
    (feature importances), and gives class probabilities for the confidence in alerts.
    `balanced_subsample` because failure rows are much rarer than normal rows."""
    model = RandomForestClassifier(
        n_estimators=300,
        max_depth=14,
        min_samples_leaf=5,
        class_weight="balanced_subsample",
        n_jobs=-1,
        random_state=seed,
    )
    return model.fit(x, y)
