"""Worker screen-recording endpoints (fake ffmpeg; no X display / Docker needed)."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import record as record_mod

FAKE_FFMPEG = r'''#!/usr/bin/env python3
import os, signal, sys, time

args = sys.argv[1:]
out = args[-1]
fixture = os.environ.get("FAKE_FFMPEG_FIXTURE", "")
mode = os.environ.get("FAKE_FFMPEG_MODE", "ok")
stop = {"v": False}

def _on_int(signum, frame):
    stop["v"] = True

signal.signal(signal.SIGINT, _on_int)

if mode == "fail":
    sys.stderr.write("x11grab: cannot open display :1\n")
    sys.exit(1)

data = b""
if fixture and os.path.exists(fixture):
    with open(fixture, "rb") as fh:
        data = fh.read()

if mode == "grow":
    with open(out, "wb") as fh:
        fh.write(data or b"\x00\x00\x00\x18ftypisom")
        fh.flush()
        while not stop["v"]:
            fh.write(b"\x00" * 4096)
            fh.flush()
            time.sleep(0.05)
    sys.exit(0)

with open(out, "wb") as fh:
    fh.write(data or b"\x00\x00\x00\x18ftypisom")
    fh.flush()
while not stop["v"]:
    time.sleep(0.05)
sys.exit(0)
'''


def _make_fixture(path: Path) -> bool:
    """Real H.264 MP4 via host ffmpeg (lavfi); fallback bytes without ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        subprocess.run(
            [
                exe,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=160x120:rate=10",
                "-t",
                "0.4",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(path),
            ],
            check=False,
            capture_output=True,
        )
        if path.is_file() and path.stat().st_size > 0:
            return True
    path.write_bytes(
        b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 512
    )
    return False


def _write_fake_ffmpeg(root: Path) -> Path:
    script = root / "fake-ffmpeg"
    script.write_text(FAKE_FFMPEG, encoding="utf-8")
    script.chmod(0o755)
    return script


@pytest.fixture
def worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = tmp_path / "fixture.mp4"
    real_mp4 = _make_fixture(fixture)
    script = _write_fake_ffmpeg(tmp_path)
    rec_dir = tmp_path / "recordings"
    monkeypatch.setenv("FFMPEG_BIN", str(script))
    monkeypatch.setenv("SEAT_RECORD_DIR", str(rec_dir))
    monkeypatch.setenv("FAKE_FFMPEG_FIXTURE", str(fixture))
    monkeypatch.setenv("FAKE_FFMPEG_MODE", "ok")
    monkeypatch.setenv("WIDTH", "640")
    monkeypatch.setenv("HEIGHT", "480")
    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setenv("UTILITY_TOOLS", "0")
    monkeypatch.setenv("SEAT_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.delenv("SEAT_SEED_DIR", raising=False)
    monkeypatch.setattr(record_mod, "_active", None)
    monkeypatch.setattr(record_mod, "_last", None)

    import app as worker_app

    # Lazy Firefox start: recording/reset must not launch or touch a real Firefox.
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)
    monkeypatch.setattr(worker_app, "FIREFOX_PROFILE", str(tmp_path / "profile"))
    (tmp_path / "profile").mkdir()

    client = TestClient(worker_app.app)
    yield client, rec_dir, real_mp4
    try:
        record_mod.discard_recording()
    except Exception:
        pass


def _assert_playable_mp4(path: Path, *, real_mp4: bool) -> None:
    probe = shutil.which("ffprobe")
    if probe and real_mp4:
        r = subprocess.run(
            [
                probe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 0, r.stderr
        info = json.loads(r.stdout)
        stream = info["streams"][0]
        assert stream["codec_name"] == "h264"
        return
    raw = path.read_bytes()
    assert len(raw) > 0
    assert b"ftyp" in raw[:64]


def test_start_stop_yields_playable_mp4(worker):
    client, rec_dir, real_mp4 = worker
    start = client.post(
        "/session/record/start",
        json={"fps": 10, "max_sec": 30, "max_bytes": 1_000_000},
    )
    assert start.status_code == 200, start.text
    rid = start.json()["recording_id"]
    assert rid.startswith("rec-")
    time.sleep(0.25)

    stop = client.post("/session/record/stop")
    assert stop.status_code == 200, stop.text
    body = stop.json()
    assert body["recording_id"] == rid
    assert body["bytes"] > 0
    assert body["duration_ms"] >= 0
    assert body["fps"] == 10

    mp4 = rec_dir / f"{rid}.mp4"
    assert mp4.is_file()
    assert mp4.stat().st_size == body["bytes"]
    _assert_playable_mp4(mp4, real_mp4=real_mp4)

    got = client.get(f"/session/record/{rid}")
    assert got.status_code == 200
    assert got.headers["content-type"].startswith("application/octet-stream")
    assert got.content == mp4.read_bytes()

    # stop is idempotent after finalize (returns the same finalized info)
    again = client.post("/session/record/stop")
    assert again.status_code == 200
    assert again.json()["recording_id"] == rid
    assert again.json()["bytes"] == body["bytes"]


def test_double_start_refused(worker):
    client, _rec_dir, _real = worker
    first = client.post("/session/record/start", json={"max_sec": 30})
    assert first.status_code == 200, first.text
    second = client.post("/session/record/start", json={"max_sec": 30})
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "recording_busy"
    assert client.post("/session/record/stop").status_code == 200


def test_max_sec_auto_stops(worker):
    client, rec_dir, _real = worker
    start = client.post("/session/record/start", json={"max_sec": 0.2})
    assert start.status_code == 200, start.text
    rid = start.json()["recording_id"]

    # Watcher stops ffmpeg at max_sec without a /stop call.
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if record_mod._active is None:
            break
        time.sleep(0.05)
    assert record_mod._active is None, "recording did not auto-stop at max_sec"

    got = client.get(f"/session/record/{rid}")
    assert got.status_code == 200
    stop = client.post("/session/record/stop")
    assert stop.status_code == 200
    assert stop.json()["recording_id"] == rid
    assert stop.json()["stop_reason"] == "max_sec"

    # A new recording can start after the auto-stop.
    nxt = client.post("/session/record/start", json={"max_sec": 30})
    assert nxt.status_code == 200
    assert client.post("/session/record/stop").status_code == 200
    assert list(rec_dir.glob("rec-*.mp4"))


def test_max_bytes_auto_stops(worker, monkeypatch: pytest.MonkeyPatch):
    client, _rec_dir, _real = worker
    monkeypatch.setenv("FAKE_FFMPEG_MODE", "grow")
    start = client.post(
        "/session/record/start",
        json={"max_sec": 30, "max_bytes": 8192},
    )
    assert start.status_code == 200, start.text
    rid = start.json()["recording_id"]

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if record_mod._active is None:
            break
        time.sleep(0.05)
    assert record_mod._active is None, "recording did not auto-stop at max_bytes"

    stop = client.post("/session/record/stop")
    assert stop.status_code == 200
    body = stop.json()
    assert body["recording_id"] == rid
    assert body["stop_reason"] == "max_bytes"
    assert body["bytes"] >= 8192


def test_discard_removes_file(worker):
    client, rec_dir, _real = worker
    start = client.post("/session/record/start", json={"max_sec": 30})
    assert start.status_code == 200
    rid = start.json()["recording_id"]

    discarded = client.post("/session/record/discard")
    assert discarded.status_code == 200
    assert discarded.json()["ok"] is True
    assert not (rec_dir / f"{rid}.mp4").exists()
    assert list(rec_dir.glob("rec-*")) == []

    stop = client.post("/session/record/stop")
    assert stop.status_code == 409
    assert stop.json()["detail"]["code"] == "not_recording"
    assert client.get(f"/session/record/{rid}").status_code == 404


def test_get_unknown_and_active(worker):
    client, _rec_dir, _real = worker
    assert client.get("/session/record/rec-nope").status_code == 404
    start = client.post("/session/record/start", json={"max_sec": 30})
    rid = start.json()["recording_id"]
    active = client.get(f"/session/record/{rid}")
    assert active.status_code == 409
    assert active.json()["detail"]["code"] == "recording_active"
    assert client.post("/session/record/stop").status_code == 200


def test_ffmpeg_missing_fails_closed(worker, monkeypatch: pytest.MonkeyPatch):
    client, _rec_dir, _real = worker
    monkeypatch.setenv("FFMPEG_BIN", "definitely-not-ffmpeg-xyz")
    r = client.post("/session/record/start", json={})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "ffmpeg_unavailable"
    assert client.post("/session/record/stop").status_code == 409


def test_start_failure_reports_stderr(worker, monkeypatch: pytest.MonkeyPatch):
    client, _rec_dir, _real = worker
    monkeypatch.setenv("FAKE_FFMPEG_MODE", "fail")
    r = client.post("/session/record/start", json={})
    assert r.status_code == 500
    detail = r.json()["detail"]
    assert detail["code"] == "recording_start_failed"
    assert "x11grab" in detail["error"]
    assert client.post("/session/record/stop").status_code == 409


def test_reset_wipes_recording(worker, monkeypatch: pytest.MonkeyPatch):
    client, rec_dir, _real = worker
    import app as worker_app

    # Reset stops Firefox and leaves it stopped (no eager relaunch).
    monkeypatch.setattr(worker_app, "_stop_firefox", lambda: None)
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)

    def _no_launch(**_kwargs):
        raise AssertionError("reset must not relaunch Firefox")

    monkeypatch.setattr(worker_app, "_launch_firefox", _no_launch)

    start = client.post("/session/record/start", json={"max_sec": 30})
    assert start.status_code == 200
    rid = start.json()["recording_id"]
    assert record_mod._active is not None

    reset = client.post("/session/reset", json={"hard": True})
    assert reset.status_code == 200, reset.text
    assert record_mod._active is None
    assert list(rec_dir.glob("rec-*")) == []
    assert client.post("/session/record/stop").status_code == 409
    assert client.get(f"/session/record/{rid}").status_code == 404
