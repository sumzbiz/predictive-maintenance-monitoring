"""Unit tests for the ML service skeleton: health, metric contract, Prometheus check."""

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from ml_service import main


def test_health():
    with TestClient(main.app) as client:
        assert client.get("/health").json()["status"] == "ok"


def test_prediction_metrics_are_declared():
    # Set one sample of each gauge, then check the names Prometheus will scrape.
    main.ANOMALY_SCORE.labels(host="t").set(0.1)
    main.FAILURE_PROBABILITY.labels(host="t", failure_type="disk_fill").set(0.2)
    main.TIME_TO_EXHAUSTION.labels(host="t", resource="disk").set(3)
    main.HOST_TRAINED.labels(host="t").set(1)
    body = TestClient(main.app).get("/metrics").text
    for name in (
        "pmims_anomaly_score",
        "pmims_failure_probability",
        "pmims_time_to_exhaustion_hours",
        "pmims_ml_host_trained",
    ):
        assert name in body


def test_check_prometheus_ok_and_down():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if "ready" in request.url.path else 404)

    async def run(transport):
        async with httpx.AsyncClient(transport=transport) as client:
            return await main.check_prometheus(client)

    assert asyncio.run(run(httpx.MockTransport(handler))) is True

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert asyncio.run(run(httpx.MockTransport(broken))) is False


def test_cycle_fetches_history_and_publishes_forecasts(monkeypatch):
    """One prediction cycle against a fake Prometheus: disk on h1 grows 1 % per minute."""
    now = 1_700_000_000.0
    stamps = [now - 1800 + 15 * i for i in range(121)]

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        if query == "pmims:disk_utilisation:ratio":
            values = [[t, str(0.5 + (t - stamps[0]) / 60 * 0.01)] for t in stamps]
        elif query == "pmims:app_up":
            values = [[t, "1"] for t in stamps]
        else:
            values = [[t, "0.1"] for t in stamps]
        result = [{"metric": {"host": "h1"}, "values": values}]
        return httpx.Response(200, json={"status": "success", "data": {"result": result}})

    monkeypatch.setattr(main.time, "time", lambda: now)
    monkeypatch.setattr(main.MODELS, "refresh", lambda: None)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await main.cycle(client)

    asyncio.run(run())
    disk_hours = main.LAST_PREDICTIONS["h1"]["time_to_exhaustion_hours"]["disk"]
    assert disk_hours * 60 == pytest.approx(15, rel=0.15)  # 0.95 - 0.8 at 0.01 / min
    body = TestClient(main.app).get("/metrics").text
    assert 'pmims_time_to_exhaustion_hours{host="h1",resource="disk"}' in body
    assert TestClient(main.app).get("/predictions").json()["h1"]["timestamp"] == now


def test_a_host_without_fresh_data_is_withdrawn_from_metrics():
    """Its old values must not linger on /metrics, or alerts would keep firing on them."""
    r = {
        "time_to_exhaustion_hours": {"disk": 5.0, "memory": 168.0},
        "failure_probability": {"memory_leak": 0.7, "any": 0.7},
        "anomaly_score": 0.2,
        "trained_on_host": True,
        "drift": {"by_signal": {"cpu": 1.5}},
    }
    main.publish({"gone": r, "kept": r})
    assert 'host="gone"' in TestClient(main.app).get("/metrics").text
    main.publish({"kept": r})
    body = TestClient(main.app).get("/metrics").text
    assert 'host="gone"' not in body
    assert 'pmims_failure_probability{failure_type="memory_leak",host="kept"} 0.7' in body
