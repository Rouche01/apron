"""Unit tests for worker screenshot geometry helpers."""

from __future__ import annotations

import base64
import struct

from fastapi.testclient import TestClient

import app as worker_app


def _png_bytes(width: int, height: int) -> bytes:
    """Minimal PNG header + IHDR chunk (enough for dimension parsing)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + b"IHDR"
        + ihdr
        + b"\x00\x00\x00\x00"
    )


def test_png_dimensions_reads_ihdr():
    assert worker_app._png_dimensions(_png_bytes(1280, 720)) == (1280, 720)


def test_png_dimensions_rejects_invalid_data():
    assert worker_app._png_dimensions(b"not a png") is None
    assert worker_app._png_dimensions(b"") is None


def test_map_screenshot_coords_scales_back_to_display():
    worker_app._clear_screenshot_geometry()
    try:
        worker_app._set_screenshot_geometry(640, 360, 1280, 720)
        assert worker_app._map_screenshot_coords(100, 50) == (200, 100)
        assert worker_app._map_screenshot_coords(639, 359) == (1278, 718)
        worker_app._set_screenshot_geometry(1280, 720, 1280, 720)
        assert worker_app._map_screenshot_coords(100, 50) == (100, 50)
    finally:
        worker_app._clear_screenshot_geometry()


def test_screenshot_scale_returns_downscaled_dims(monkeypatch, tmp_path):
    raw = _png_bytes(1280, 720)
    target = tmp_path / "screen.png"

    class FakeRun:
        returncode = 0
        stderr = ""

    def fake_run(cmd, timeout=15):
        target.write_bytes(raw)
        return FakeRun()

    monkeypatch.setattr(worker_app, "_run", fake_run)
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)
    monkeypatch.setattr(worker_app, "SCREENSHOT_PATH", str(target))
    monkeypatch.setattr(
        worker_app, "_resize_png", lambda _raw, w, h: _png_bytes(w, h)
    )

    client = TestClient(worker_app.app)
    resp = client.get("/screenshot?max_width=640")
    assert resp.status_code == 200
    body = resp.json()
    assert body["width"] == 640
    assert body["height"] == 360
    assert body["display_width"] == 1280
    assert body["display_height"] == 720
    worker_app._clear_screenshot_geometry()


def test_screenshot_returns_width_and_height(monkeypatch, tmp_path):
    raw = _png_bytes(1280, 720)
    target = tmp_path / "screen.png"

    class FakeRun:
        returncode = 0
        stderr = ""

    def fake_run(cmd, timeout=15):
        target.write_bytes(raw)
        return FakeRun()

    monkeypatch.setattr(worker_app, "_run", fake_run)
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)
    monkeypatch.setattr(worker_app, "SCREENSHOT_PATH", str(target))

    client = TestClient(worker_app.app)
    resp = client.get("/screenshot")
    assert resp.status_code == 200
    body = resp.json()
    assert body["width"] == 1280
    assert body["height"] == 720
    assert body["display_width"] == 1280
    assert body["display_height"] == 720
    assert base64.b64decode(body["image"]) == raw
    worker_app._clear_screenshot_geometry()
