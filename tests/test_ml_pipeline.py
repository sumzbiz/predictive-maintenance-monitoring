"""Tests for the ML pipeline on a small synthetic dataset with known failure ramps."""

import export_dataset
import numpy as np
import pandas as pd
import pytest
from ml_service import evaluation, features, forecast, labels, training
from ml_service.labels import FAILURE_TYPES, Episode
from ml_service.main import predict_hosts
from ml_service.models import ModelBundle

START = 1_700_000_000 - 1_700_000_000 % 15


def synthetic(hours: float = 4, seed: int = 0) -> tuple[pd.DataFrame, list[Episode]]:
    """Two hosts, normal noise, one ramp-to-failure episode of every type per host."""
    rng = np.random.default_rng(seed)
    ts = np.arange(START, START + hours * 3600, 15)
    frames, episodes = [], []
    for h, host in enumerate(["h1", "h2"]):
        n = len(ts)
        m = {
            "cpu": 0.1 + rng.normal(0, 0.01, n),
            "memory": 0.3 + rng.normal(0, 0.005, n),
            "disk": 0.05 + rng.normal(0, 0.001, n),
            "oom_events": np.zeros(n),
            "app_up": np.ones(n),
            "req_rate": 5 + rng.normal(0, 0.3, n),
            "error_ratio": np.abs(0.01 + rng.normal(0, 0.003, n)),
            "latency_p95": 0.045 + rng.normal(0, 0.002, n),
        }
        for k, scenario in enumerate(FAILURE_TYPES):
            s = START + (10 + 55 * k + 5 * h) * 60
            f, r = s + 15 * 60, s + 18 * 60
            ramp = (ts >= s) & (ts < f)
            frac = (ts[ramp] - s) / (f - s)
            down = (ts >= f) & (ts < r)
            if scenario == "disk_fill":
                m["disk"][ramp] = 0.05 + 0.92 * frac
                m["disk"][down] = 0.97
            elif scenario == "memory_leak":
                m["memory"][ramp] = 0.3 + 0.66 * frac
                m["oom_events"][np.where(down)[0][:4]] = 1
            elif scenario == "cpu_spike":
                m["cpu"][ramp] = 0.3 + 0.7 * frac
                m["cpu"][down] = 1.0
            else:
                m["error_ratio"][ramp] = 0.01 + 0.3 * frac
                m["latency_p95"][ramp] = 0.045 + 0.8 * frac
                m["app_up"][down] = 0
                for col in ("cpu", "memory", "req_rate", "error_ratio", "latency_p95"):
                    m[col][down] = np.nan
            episodes.append(Episode(f"{host}-{scenario}", scenario, host, s, f, f + 60, r))
        frames.append(pd.DataFrame({"timestamp": ts, "host": host, **m}))
    return pd.concat(frames, ignore_index=True), episodes


@pytest.fixture(scope="module")
def trained():
    metrics, episodes = synthetic()
    cfg = training.TrainConfig(folds=4)
    frame = training.prepare(metrics, episodes, cfg)
    oof = training.cross_validate(frame, cfg)
    scores, details = training.evaluate(frame, oof, episodes, cfg)
    bundle = training.fit_bundle(frame, cfg)
    return metrics, episodes, frame, scores, details, bundle


def test_feature_columns_and_slope():
    metrics, _ = synthetic(hours=1)
    feats = features.build_features(metrics)
    assert set(features.feature_columns()) <= set(feats.columns)
    assert not feats[features.feature_columns()].isna().any().any()
    # disk on h1 ramps 0.92 over 15 min from minute 10: slope per minute ~0.061
    row = feats[(feats["host"] == "h1") & (feats["timestamp"] == START + 24 * 60)].iloc[0]
    assert row["disk_slope_5m"] == pytest.approx(0.92 / 15, rel=0.1)


def test_monitoring_gap_does_not_create_fake_rows():
    metrics, _ = synthetic(hours=2)
    h1 = metrics[metrics["host"] == "h1"]
    gap = h1[(h1["timestamp"] < START + 1800) | (h1["timestamp"] >= START + 5400)]  # 1 h asleep
    feats = features.build_features(gap)
    assert len(feats) == len(gap)
    assert set(feats["timestamp"]) == set(gap["timestamp"])


def test_feature_mapping_matches_the_exporter():
    assert features.PROM_SERIES == export_dataset.FEATURES


def test_labels_pre_failure_in_failure_and_normal():
    metrics, episodes = synthetic(hours=1)
    feats = features.build_features(metrics)
    lab = labels.label_rows(feats, episodes, horizon_s=1800)
    ep = episodes[0]  # h1 disk_fill: fault 10..25 min, failure at 25
    at = lambda minute: lab[(feats["host"] == "h1") & (feats["timestamp"] == START + minute * 60)]  # noqa: E731
    assert at(5)["label"].item() == "none"  # before the fault: not positive
    assert at(12)["label"].item() == "disk_fill"
    assert at(24)["time_to_failure_s"].item() == pytest.approx(60)
    assert not at(26)["usable"].item()  # during the failure: excluded
    assert at(12)["segment"].item() == ep.episode_id


def test_load_episodes_from_events(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text(
        '{"event":"start","episode_id":"e1","scenario":"cpu_spike","host":"h","ts":10}\n'
        '{"event":"failure","episode_id":"e1","scenario":"cpu_spike","host":"h","ts":70}\n'
        '{"event":"stop","episode_id":"e1","scenario":"cpu_spike","host":"h","ts":80}\n'
    )
    (ep,) = labels.load_episodes(path)
    assert (ep.start, ep.failure, ep.stop, ep.recovered, ep.end) == (10, 70, 80, None, 80)


def test_forecast_linear_growth_and_flat():
    rows = np.linspace(0.5, 0.8, 120)  # +0.3 in 30 min = 0.01 per minute
    for method in ("holt", "linear"):
        hours = forecast.time_to_exhaustion_hours(rows, method=method)
        assert hours * 60 == pytest.approx(15, rel=0.15)  # 0.15 left / 0.01 per min
    assert forecast.time_to_exhaustion_hours(np.full(120, 0.4)) == forecast.CAP_HOURS
    assert forecast.time_to_exhaustion_hours(np.full(120, 0.97)) == 0.0
    assert forecast.time_to_exhaustion_hours([0.5, 0.6]) == forecast.CAP_HOURS  # too short


def test_alert_onsets_need_the_condition_for_the_whole_duration():
    frame = pd.DataFrame({"timestamp": np.arange(0, 300, 15), "host": "h"})
    cond = pd.Series([False] * 5 + [True] * 7 + [False] + [True] * 7)
    assert evaluation.alert_onsets(frame, cond, for_s=120).empty  # 7 rows < 8 needed
    cond.iloc[12] = True  # now 15 consecutive rows
    onsets = evaluation.alert_onsets(frame, cond, for_s=120)
    assert onsets["timestamp"].tolist() == [12 * 15]


def test_pipeline_predicts_failures_before_the_classic_alerts(trained):
    _, _, _, scores, details, _ = trained
    assert scores["f1"] > 0.7
    assert scores["ml_detection_rate"] >= 0.75
    assert scores["ml_lead_time_median_min"] > 2
    assert scores["classic_lead_time_median_min"] <= 0  # reactive: at or after the failure
    # Holt is exact once a trend exists (the first 1-2 ramp minutes are unforecastable and
    # inflate the mean), and beats the straight-line baseline.
    assert scores["tte_median_ae_min_holt"] < 1
    assert scores["tte_mae_min_holt"] < scores["tte_mae_min_linear"]
    assert set(details["episodes"]["scenario"]) == set(FAILURE_TYPES)


def test_bundle_roundtrip_and_online_prediction(trained, tmp_path):
    metrics, _, _, _, _, bundle = trained
    loaded = ModelBundle.load(bundle.save(tmp_path / "b.joblib"))
    # The online service sees only the last 35 minutes: take h1 during its disk-fill ramp.
    now = START + 23 * 60
    window = metrics[
        (metrics["timestamp"] > now - features.HISTORY_S) & (metrics["timestamp"] <= now)
    ]
    result = predict_hosts(window, loaded)
    h1 = result["h1"]
    assert h1["most_likely_failure"] == "disk_fill"
    assert h1["failure_probability"]["any"] > 0.5
    assert h1["time_to_exhaustion_hours"]["disk"] < 0.5
    assert result["h2"]["most_likely_failure"] == "disk_fill"  # h2 ramps 5 min behind h1
    # Minute 50: both hosts are between episodes -> no failure expected.
    now = START + 50 * 60
    window = metrics[
        (metrics["timestamp"] > now - features.HISTORY_S) & (metrics["timestamp"] <= now)
    ]
    calm = predict_hosts(window, loaded)
    assert all(r["failure_probability"]["any"] < 0.5 for r in calm.values())
    assert 0 <= h1["anomaly_score"] <= 1


def test_predict_without_model_still_forecasts():
    metrics, _ = synthetic(hours=1)
    result = predict_hosts(metrics, None)
    assert "failure_probability" not in result["h1"]
    assert result["h1"]["time_to_exhaustion_hours"]["memory"] == forecast.CAP_HOURS


def test_promotion_rule():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "services" / "ml-service" / "train.py"
    spec = importlib.util.spec_from_file_location("train_cli", path)
    train_cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(train_cli)
    assert train_cli.should_promote({"f1": 0.8}, None)[0]
    assert not train_cli.should_promote({"f1": 0.3}, None)[0]  # quality gate
    assert train_cli.should_promote({"f1": 0.8}, {"f1": 0.7})[0]
    assert not train_cli.should_promote({"f1": 0.7}, {"f1": 0.7})[0]


def test_excluded_experiments_are_dropped_not_counted_as_normal():
    metrics, episodes = synthetic(hours=1)
    feats = features.build_features(metrics)
    smoke = Episode("smoke-1", "disk_fill", "h2", START + 40 * 60, START + 42 * 60, None, None)
    lab = labels.label_rows(feats, episodes, horizon_s=1800, excluded=[smoke])
    window = (feats["host"] == "h2") & feats["timestamp"].between(smoke.start, smoke.end + 300)
    assert not lab.loc[window, "usable"].any()
    assert (lab.loc[window, "episode_id"] == "excluded:smoke-1").all()
