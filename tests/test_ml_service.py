"""Unit tests for the ML service skeleton: health, metric contract, Prometheus check."""

import asyncio

import httpx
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
    body = TestClient(main.app).get("/metrics").text
    for name in (
        "pmims_anomaly_score",
        "pmims_failure_probability",
        "pmims_time_to_exhaustion_hours",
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
