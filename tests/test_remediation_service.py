"""Unit tests for the remediation service skeleton."""

from fastapi.testclient import TestClient
from remediation_service import main

SAMPLE_WEBHOOK = {
    "status": "firing",
    "alerts": [
        {
            "status": "firing",
            "labels": {"alertname": "DiskFull", "host": "target-1"},
            "annotations": {"suggested_action": "clean_old_logs"},
            "startsAt": "2026-11-24T10:00:00Z",
        }
    ],
}


def test_dry_run_is_default():
    assert main.DRY_RUN is True
    assert TestClient(main.app).get("/health").json()["dry_run"] is True


def test_webhook_accepts_alertmanager_payload():
    resp = TestClient(main.app).post("/webhook/alertmanager", json=SAMPLE_WEBHOOK)
    assert resp.status_code == 200
    assert resp.json() == {"received": 1, "dry_run": True}


def test_webhook_rejects_invalid_payload():
    resp = TestClient(main.app).post("/webhook/alertmanager", json={"alerts": "nope"})
    assert resp.status_code == 422
