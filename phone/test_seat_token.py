"""Per-seat worker control token middleware tests (phone worker)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app as phone_app


def test_unset_token_behaves_as_before(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("APRON_SEAT_TOKEN", raising=False)
    monkeypatch.setattr(phone_app.adbutil, "devices", lambda: [])
    monkeypatch.setattr(phone_app.adbutil, "get_bound_serial", lambda: None)
    resp = TestClient(phone_app.app).get("/devices")
    assert resp.status_code == 200


def test_missing_and_wrong_token_rejected(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APRON_SEAT_TOKEN", "phone-seat-token-1")
    client = TestClient(phone_app.app)
    missing = client.get("/devices")
    assert missing.status_code == 401
    assert missing.json()["detail"]["error"] == "seat_token_missing"
    wrong = client.get(
        "/devices", headers={"X-Apron-Seat-Token": "wrong-token"}
    )
    assert wrong.status_code == 403
    assert wrong.json()["detail"]["error"] == "seat_token_invalid"


def test_correct_token_accepted_and_health_tokenless(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("APRON_SEAT_TOKEN", "phone-seat-token-1")
    monkeypatch.setattr(phone_app.adbutil, "devices", lambda: [])
    monkeypatch.setattr(phone_app.adbutil, "get_bound_serial", lambda: None)
    monkeypatch.setattr(phone_app.adbutil, "selected_device", lambda: None)
    monkeypatch.setenv("ALLOW_EMPTY_DEVICE", "1")
    client = TestClient(phone_app.app)
    ok = client.get(
        "/devices",
        headers={"X-Apron-Seat-Token": "phone-seat-token-1"},
    )
    assert ok.status_code == 200
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["ok"] is True


def test_non_ascii_token_on_post_returns_403_not_500(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("APRON_SEAT_TOKEN", "phone-seat-token-1")
    resp = TestClient(phone_app.app).post(
        "/session/reset",
        headers={b"X-Apron-Seat-Token": b"caf\xe9-\xfc\xefcode"},
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["error"] == "seat_token_invalid"


def test_non_utf8_env_token_returns_403_not_500(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APRON_SEAT_TOKEN", "seat-\udcff-token")
    resp = TestClient(phone_app.app).get(
        "/devices", headers={"X-Apron-Seat-Token": "seat-token-1"}
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["error"] == "seat_token_invalid"
