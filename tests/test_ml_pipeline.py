"""Tests for the ML pipeline on a small synthetic dataset with known failure ramps."""

from types import SimpleNamespace

import export_dataset
import numpy as np
import pandas as pd
import pytest
from ml_service import drift, evaluation, features, forecast, labels, training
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
    oof = training.cross_validate_timeline(frame, cfg)  # full timeline: alerts after recovery too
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


def test_rows_after_recovery_are_normal_and_stay_in_the_episode_group():
    metrics, episodes = synthetic(hours=1)
    feats = features.build_features(metrics)
    ep = episodes[0]  # h1 disk_fill: failure at 25 min, recovered at 28 min
    on_h1 = feats["host"] == "h1"

    def at(lab, minute):
        return lab[on_h1 & (feats["timestamp"] == START + minute * 60)].iloc[0]

    old = labels.label_rows(feats, episodes, horizon_s=1800)
    new = labels.label_rows(feats, episodes, horizon_s=1800, score_after_recovery=True)
    assert not at(old, 29)["usable"]  # old rule: dropped for 5 min after recovery
    assert not at(new, 26)["usable"]  # still excluded while the failure lasts
    row = at(new, 29)
    assert row["usable"] and row["label"] == "none"  # "just recovered" is normal
    assert row["segment"] == ep.episode_id  # same CV fold as the episode it remembers
    later = at(new, 40)  # beyond the 5-min grace, within the 15-min feature memory
    assert later["episode_id"] == "" and later["segment"] == ep.episode_id


def test_drop_from_peak_feature_marks_a_recovery():
    metrics, _ = synthetic(hours=1)
    feats = features.build_features(metrics)
    h1 = feats[feats["host"] == "h1"].set_index("timestamp")
    assert h1.loc[START + 20 * 60, "disk_drop_15m"] < 0.02  # ramping up: at its peak
    assert h1.loc[START + 29 * 60, "disk_drop_15m"] > 0.8  # recovered: far below the peak
    assert "disk_drop_15m" not in features.ANOMALY_COLUMNS


def test_firing_mask_and_noise_on_healthy_hosts():
    frame = pd.DataFrame({"timestamp": np.arange(0, 600, 15), "host": "h"})  # 40 rows
    cond = pd.Series([False] * 10 + [True] * 20 + [False] * 10)
    firing = evaluation.firing_mask(frame, cond, for_s=60)  # needs 4 rows
    assert not firing.iloc[12] and firing.iloc[13] and firing.iloc[29] and not firing.iloc[30]
    ep = Episode("e", "disk_fill", "h", start=0, failure=200, stop=210, recovered=300)
    after = evaluation.firing_after_recovery(frame, firing, [ep], window_s=300)
    assert after["alert_min_after_recovery"].item() == pytest.approx(9 * 15 / 60)  # rows 21..29
    minutes, hours = evaluation.healthy_alert_minutes(frame, firing, [ep])
    assert minutes == pytest.approx(9 * 15 / 60)  # only the part after the recovery is noise
    assert hours == pytest.approx(19 * 15 / 3600)  # rows 21..39 are healthy


def test_drift_guard_flags_a_shifted_host_but_not_a_normal_one():
    rng = np.random.default_rng(1)
    train = pd.DataFrame(
        {"memory": 0.15 + rng.normal(0, 0.01, 500), "cpu": 0.1 + rng.normal(0, 0.01, 500)}
    )
    ref = drift.reference_stats(train)
    assert ref["memory"]["median"] == pytest.approx(0.15, abs=0.005)
    assert ref["memory"]["spread"] >= drift.ABS_FLOOR["memory"]  # floor for a quiet signal
    same = train.sample(140, random_state=0)
    assert drift.host_drift(same, ref)["score"] < 1
    aws_like = same.assign(memory=same["memory"] + 0.40)  # 15 % -> 55 %, as on the EC2 hosts
    found = drift.host_drift(aws_like, ref)
    assert found["signal"] == "memory" and found["score"] > drift.THRESHOLD
    assert drift.host_drift(same.head(5), ref) is None  # too little data: no verdict
    assert drift.host_drift(same, None) is None  # bundle without reference (older model)


def test_drift_v2_psi_and_ks_see_a_changed_shape_that_the_median_misses():
    rng = np.random.default_rng(2)
    train = pd.DataFrame({"cpu": 0.30 + rng.normal(0, 0.05, 2000)})
    ref = drift.reference_stats(train)
    assert sum(ref["cpu"]["shares"]) == pytest.approx(1.0)
    same = pd.DataFrame({"cpu": 0.30 + rng.normal(0, 0.05, 360)})  # 6 h at 1 min
    found = drift.host_drift(same.tail(140), ref, same)
    assert found["psi"]["cpu"] < 0.1 and found["ks"]["cpu"] < 0.15  # stable
    # Same median, but now the host swings wildly: the median score cannot see it.
    wild = pd.DataFrame({"cpu": 0.30 + rng.normal(0, 0.25, 360)})
    found = drift.host_drift(wild.tail(140), ref, wild)
    assert found["score"] < drift.THRESHOLD
    assert found["psi"]["cpu"] > drift.PSI_THRESHOLD and found["ks"]["cpu"] > 0.2
    # A nearly constant signal (disk) does not "drift" after a harmless 0.1-point change.
    disk = pd.DataFrame({"disk": np.full(500, 0.070)})
    disk_ref = drift.reference_stats(disk)
    disk_now = pd.DataFrame({"disk": np.full(360, 0.071)})
    moved = drift.host_drift(disk_now.tail(140), disk_ref, disk_now)
    assert moved["psi"]["disk"] < 0.01
    # References from before v2 (no shares) keep the median score only.
    old = {"cpu": {k: v for k, v in ref["cpu"].items() if k != "shares"}}
    assert drift.host_drift(same, old, same)["psi"] == {}
    assert drift.host_drift(same, ref, same.head(100))["psi"] == {}  # under 3 h: no shape
    assert drift.host_drift(same, ref)["psi"] == {}  # no 6-hour window (yet)


def test_psi_and_ks_formulas():
    even = np.full(4, 0.25)
    assert drift.psi(even, even) == 0 and drift.ks(even, even) == 0
    shifted = np.array([0.0, 0.0, 0.5, 0.5])
    assert drift.ks(shifted, even) == pytest.approx(0.5)
    assert drift.psi(shifted, even) > 1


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
    assert scores["ml_alert_min_while_healthy_per_hour"] >= 0  # noise metric is reported
    assert "ml_alert_min_after_recovery_mean" in scores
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
    # Drift guard: calm hosts look like the training data.
    assert all(r["drift"]["score"] < drift.THRESHOLD for r in calm.values())
    # A bundle saved before the drift guard existed has no reference: predictions still work.
    loaded.reference = None
    old = predict_hosts(window, loaded)
    assert "drift" not in old["h1"] and "failure_probability" in old["h1"]
    # Hosts in the training data are trusted; a host the models never saw (a new website)
    # is flagged, so Alertmanager can hold back its classifier/anomaly alerts.
    assert calm["h1"]["trained_on_host"] is True
    stranger = window.assign(host=window["host"].replace({"h1": "new-site"}))
    unseen = predict_hosts(stranger, loaded)
    assert unseen["new-site"]["trained_on_host"] is False
    assert unseen["h2"]["trained_on_host"] is True


def test_no_predictions_for_a_host_whose_data_has_stopped(trained):
    """2026-12-02: the live site's data stopped for 48 minutes, yet risks kept being published
    for it (two false warnings). Only hosts with fresh data are scored."""
    metrics, _, _, _, _, bundle = trained
    now = START + 23 * 60
    window = metrics[
        (metrics["timestamp"] > now - features.HISTORY_S) & (metrics["timestamp"] <= now)
    ]
    assert set(predict_hosts(window, bundle, now=now)) == {"h1", "h2"}
    stopped = window[~((window["host"] == "h2") & (window["timestamp"] > now - 300))]
    fresh = predict_hosts(stopped, bundle, now=now)  # h2's data stopped 5 minutes ago
    assert set(fresh) == {"h1"} and "failure_probability" in fresh["h1"]
    assert predict_hosts(window, bundle, now=now + 600) == {}  # nothing observed for 10 min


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


def test_promotion_rule_for_a_model_that_adds_hosts():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "services" / "ml-service" / "train.py"
    spec = importlib.util.spec_from_file_location("train_cli", path)
    train_cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(train_cli)
    rule = train_cli.should_promote_with_new_hosts
    current = {"f1": 0.96, "ml_detection_rate": 1.0, "ml_false_alarms_per_hour": 0.0}
    known = {"f1": 0.954, "ml_detection_rate": 1.0, "ml_false_alarms_per_hour": 0.0}
    new_hosts = {"f1": 0.912, "ml_alert_min_while_healthy_per_hour": 0.26}
    production_there = {"f1": 0.639, "ml_alert_min_while_healthy_per_hour": 59.6}
    # Lower overall F1 is fine when known hosts keep every detection and gain no false alarm,
    # and the new hosts are clearly better served (the CLIENS case, 2026-12-02).
    ok, reason = rule({"f1": 0.928}, current, known, new_hosts, production_there)
    assert ok and "per host group" in reason
    # Each guard on its own blocks the promotion.
    assert not rule({"f1": 0.3}, current, known, new_hosts, production_there)[0]
    assert not rule({"f1": 0.9}, current, {**known, "ml_detection_rate": 0.875}, new_hosts,
                    production_there)[0]  # fmt: skip
    assert not rule({"f1": 0.9}, current, {**known, "ml_false_alarms_per_hour": 0.1}, new_hosts,
                    production_there)[0]  # fmt: skip
    assert not rule({"f1": 0.9}, current, known, {**new_hosts, "f1": 0.6}, production_there)[0]
    louder = {**new_hosts, "ml_alert_min_while_healthy_per_hour": 60.0}
    assert not rule({"f1": 0.9}, current, known, louder, production_there)[0]


def _load_script(name):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_retrain_when_due_weekly_or_on_persistent_drift_but_never_in_a_loop(tmp_path):
    due = _load_script("retrain_when_due")
    day = 86400
    now = 100 * day
    assert due.decide(now, None, []) == (True, "no retrain recorded yet")
    assert due.decide(now, now - 8 * day, [])[0] is True  # a week has passed
    assert due.decide(now, now - 2 * day, [])[0] is False  # not due, no drift
    yes, why = due.decide(now, now - 2 * day, ["cliens"])
    assert yes and "drift" in why and "cliens" in why
    # Drift again 5 hours after a retrain (the new model was not better): wait, no loop.
    no, why = due.decide(now, now - 5 * 3600, ["cliens"])
    assert not no and "recent" in why
    # Without Prometheus there is nothing to export: never retrain blind.
    assert due.decide(now, None, None)[0] is False

    stamp, log = tmp_path / "last_retrain", tmp_path / "retrain.log"
    assert due.last_retrain(stamp, log) is None
    log.write_text("===== retrain x =====\n===== done 1970-01-02T00:00:00Z =====\n")
    assert due.last_retrain(stamp, log) == 86400  # retrains from before the stamp existed
    stamp.write_text("12345\n")
    assert due.last_retrain(stamp, log) == 12345.0


def test_fair_promotion_on_unseen_data():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "services" / "ml-service" / "train.py"
    spec = importlib.util.spec_from_file_location("train_cli", path)
    train_cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(train_cli)
    rule = train_cli.should_promote_on_holdout
    quiet = "ml_alert_min_while_healthy_per_hour"
    prod = {"f1": 0.70, quiet: 1.0}
    assert rule({"f1": 0.80, quiet: 1.2}, prod, 4, 10)[0]  # better F1, same quiet (tolerance)
    assert not rule({"f1": 0.70, quiet: 1.0}, prod, 4, 10)[0]  # a tie keeps production
    assert rule({"f1": 0.70, quiet: 0.2}, prod, 4, 10)[0]  # same F1, much quieter
    no, why = rule({"f1": 0.90, quiet: 3.0}, prod, 4, 10)
    assert not no and "false-alert" in why  # better F1 bought with noise: no
    no, why = rule({"f1": 0.95, quiet: 0.0}, prod, 2, 10)
    assert not no and "not enough unseen data" in why  # too few new failure tests
    assert not rule({"f1": 0.95, quiet: 0.0}, prod, 5, 1.0)[0]  # too little normal data
    assert not rule({"f1": 0.40, quiet: 0.0}, {"f1": 0.30, quiet: 0.0}, 5, 10)[0]  # quality gate


def test_production_cutoff_uses_trained_until_or_the_version_time():
    cliens_train = _load_script("cliens_train")

    assert cliens_train.production_cutoff(SimpleNamespace(trained_until=123.0, version="x")) == 123
    old = SimpleNamespace(version="20261202-020451")  # model v4, before trained_until existed
    assert cliens_train.production_cutoff(old) == 1796177091  # 2026-12-02 02:04:51 UTC


def test_every_sudden_scenario_is_kept_out_of_training():
    cliens_train = _load_script("cliens_train")
    assert {("cliens-local", "service_crash"), ("cliens-local", "web_down")} == cliens_train.SUDDEN
