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


def test_fault_injector_reads_file_and_clears(tmp_path):
    import json

    from sample_app.main import FaultInjector

    fault_file = tmp_path / "fault.json"
    injector = FaultInjector(fault_file, check_interval=0)
    injector.refresh(now=1)
    assert (injector.error_rate, injector.extra_latency_ms) == (0.0, 0.0)

    fault_file.write_text(json.dumps({"error_rate": 0.25, "extra_latency_ms": 9000}))
    injector.refresh(now=2)
    assert injector.error_rate == 0.25
    assert injector.extra_latency_ms == 5000.0  # clamped

    fault_file.write_text("{broken")  # half-written file keeps the previous values
    import os
    import time

    fresh = time.time() + 1  # a different, still fresh modification time
    os.utime(fault_file, (fresh, fresh))
    injector.refresh(now=3)
    assert injector.error_rate == 0.25

    fault_file.unlink()
    injector.refresh(now=4)
    assert (injector.error_rate, injector.extra_latency_ms) == (0.0, 0.0)


def test_fault_injector_ignores_a_stale_file(tmp_path):
    """No rewrite for 30 s = the chaos agent is gone (e.g. container restarted)."""
    from sample_app.main import FaultInjector

    fault_file = tmp_path / "fault.json"
    fault_file.write_text('{"error_rate": 0.5}')
    mtime = fault_file.stat().st_mtime
    clock = {"wall": mtime + 5}
    injector = FaultInjector(fault_file, check_interval=0, wall=lambda: clock["wall"])
    injector.refresh(now=1)
    assert injector.error_rate == 0.5
    clock["wall"] = mtime + 31
    injector.refresh(now=2)
    assert injector.error_rate == 0.0


def test_fault_injector_checks_the_file_at_most_every_interval(tmp_path):
    from sample_app.main import FaultInjector

    injector = FaultInjector(tmp_path / "fault.json", check_interval=2)
    injector.refresh(now=100)
    (tmp_path / "fault.json").write_text('{"error_rate": 1}')
    injector.refresh(now=101)  # too soon: not re-read
    assert injector.error_rate == 0.0
    injector.refresh(now=102.5)
    assert injector.error_rate == 1.0
