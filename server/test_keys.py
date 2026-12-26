"""Unit tests for worker key-alias normalization."""

from __future__ import annotations

from fastapi.testclient import TestClient

import app as worker_app


def test_normalize_key_chord_aliases():
    assert worker_app.normalize_key_chord("enter") == "Return"
    assert worker_app.normalize_key_chord("ENTER") == "Return"
    assert worker_app.normalize_key_chord("esc") == "Escape"
    assert worker_app.normalize_key_chord("tab") == "Tab"
    assert worker_app.normalize_key_chord("pageup") == "Prior"
    assert worker_app.normalize_key_chord("ctrl+enter") == "ctrl+Return"
    assert worker_app.normalize_key_chord("ctrl+shift+tab") == "ctrl+shift+Tab"
    assert worker_app.normalize_key_chord("Return") == "Return"
    assert worker_app.normalize_key_chord("ctrl+l") == "ctrl+l"


def test_key_action_normalizes_before_xdotool(monkeypatch):
    calls: list[tuple] = []

    def fake_xdo(*args):
        calls.append(args)

    monkeypatch.setattr(worker_app, "xdo", fake_xdo)
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)

    client = TestClient(worker_app.app)
    resp = client.post("/action", json={"type": "key", "text": "ctrl+enter"})
    assert resp.status_code == 200
    assert calls == [("key", "ctrl+Return")]


def test_key_action_requires_text(monkeypatch):
    monkeypatch.setattr(worker_app, "xdo", lambda *a: None)
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)
    client = TestClient(worker_app.app)
    resp = client.post("/action", json={"type": "key"})
    assert resp.status_code == 400
