"""Unit tests for the desktop open_url action."""

from __future__ import annotations

from fastapi.testclient import TestClient

import app as worker_app


def test_open_url_sequence(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(worker_app, "xdo", lambda *a: calls.append(a))
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)
    client = TestClient(worker_app.app)
    resp = client.post("/action", json={"type": "open_url", "text": "https://example.com"})
    assert resp.status_code == 200
    assert calls == [
        ("key", "ctrl+l"),
        ("type", "--delay", 20, "https://example.com"),
        ("key", "Return"),
    ]


def test_open_url_requires_text(monkeypatch):
    monkeypatch.setattr(worker_app, "xdo", lambda *a: None)
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)
    client = TestClient(worker_app.app)
    resp = client.post("/action", json={"type": "open_url"})
    assert resp.status_code == 400
