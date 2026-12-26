"""Unit tests for the optional action settle_ms delay."""

from __future__ import annotations

from fastapi.testclient import TestClient

import app as worker_app


def _client(monkeypatch) -> tuple[TestClient, list[float]]:
    sleeps: list[float] = []
    monkeypatch.setattr(worker_app, "xdo", lambda *a: None)
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)
    monkeypatch.setattr(worker_app.time, "sleep", lambda seconds: sleeps.append(seconds))
    return TestClient(worker_app.app), sleeps


def test_settle_ms_delays_after_action(monkeypatch):
    client, sleeps = _client(monkeypatch)
    resp = client.post("/action", json={"type": "click", "x": 1, "y": 2, "settle_ms": 250})
    assert resp.status_code == 200
    assert sleeps == [0.25]


def test_settle_ms_is_capped(monkeypatch):
    client, sleeps = _client(monkeypatch)
    resp = client.post("/action", json={"type": "key", "text": "Return", "settle_ms": 99_999})
    assert resp.status_code == 200
    assert sleeps == [5.0]


def test_no_settle_does_not_sleep(monkeypatch):
    client, sleeps = _client(monkeypatch)
    resp = client.post("/action", json={"type": "key", "text": "Return"})
    assert resp.status_code == 200
    assert sleeps == []
