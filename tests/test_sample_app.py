"""Unit tests for the sample app: endpoints work and metrics are recorded correctly."""

from fastapi.testclient import TestClient
from sample_app import main


def test_health_and_root():
    client = TestClient(main.app)
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/").json()["service"] == "sample-app"


def test_items_success(monkeypatch):
    monkeypatch.setattr(main, "BASE_ERROR_RATE", 0.0)  # never fail
    client = TestClient(main.app)
    resp = client.get("/api/items")
    assert resp.status_code == 200
    assert len(resp.json()["items"]) == 1


def test_items_error_is_counted(monkeypatch):
    monkeypatch.setattr(main, "BASE_ERROR_RATE", 1.0)  # always fail
    client = TestClient(main.app)
    before = _counter("/api/items", "500")
    assert client.get("/api/items").status_code == 500
    assert _counter("/api/items", "500") == before + 1


def test_metrics_exposed_and_use_route_template():
    client = TestClient(main.app)
    client.get("/health")
    body = client.get("/metrics").text
    assert "http_requests_total" in body
    assert "http_request_duration_seconds_bucket" in body
    assert 'path="/health"' in body
    assert 'path="/metrics"' not in body  # scrapes are not measured


def _counter(path: str, status: str) -> float:
    value = main.REQUESTS.labels("GET", path, status)._value.get()
    return float(value)
