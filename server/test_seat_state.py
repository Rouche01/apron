"""Worker seat-state snapshot/restore + lazy Firefox begin (no real Firefox)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import struct
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as worker_app
import seat_state as seat_state_mod

BUNDLED_USER_JS = Path(__file__).resolve().parent.parent / "profile" / "user.js"


def _completed(rc: int = 0, stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr="")


def _png_bytes(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + b"IHDR"
        + ihdr
        + b"\x00\x00\x00\x00"
    )


def _seed_profile(profile: Path, *, sessionstore: bool = True) -> None:
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "user.js").write_text(BUNDLED_USER_JS.read_text(), encoding="utf-8")
    if sessionstore:
        (profile / "sessionstore.jsonlz4").write_bytes(b"sessionstore-bytes")
    (profile / "cookies.sqlite").write_bytes(b"sqlite-main")
    (profile / "cookies.sqlite-wal").write_bytes(b"sqlite-wal")
    (profile / "cookies.sqlite-shm").write_bytes(b"sqlite-shm")


def _tar_names(raw: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        return set(tar.getnames())


def _tar_marker(raw: bytes) -> dict:
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        fh = tar.extractfile("seat-state.json")
        assert fh is not None
        return json.loads(fh.read().decode("utf-8"))


def _raw_tar(entries: list[tuple[str, bytes]], *, marker: dict | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if marker is None:
            marker = {
                "format_version": seat_state_mod.FORMAT_VERSION,
                "partial": False,
            }
        marker_bytes = json.dumps(marker).encode("utf-8")
        info = tarfile.TarInfo("seat-state.json")
        info.size = len(marker_bytes)
        tar.addfile(info, io.BytesIO(marker_bytes))
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    profile = tmp_path / "profile"
    _seed_profile(profile)
    state = {"running": False}
    launches: list[dict] = []

    def fake_launch(*, keep_session: bool):
        launches.append(
            {
                "keep_session": keep_session,
                "sessionstore": (profile / "sessionstore.jsonlz4").is_file(),
                "user_js": (profile / "user.js").read_text(encoding="utf-8")
                if (profile / "user.js").is_file()
                else "",
            }
        )
        state["running"] = True
        return None

    def fake_run(cmd, timeout=5):
        if cmd and cmd[0] == "pkill":
            state["running"] = False
        return _completed(0)

    monkeypatch.setattr(worker_app, "FIREFOX_PROFILE", str(profile))
    monkeypatch.setattr(worker_app, "START_FIREFOX", str(tmp_path / "start-firefox.sh"))
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: state["running"])
    monkeypatch.setattr(worker_app, "_launch_firefox", fake_launch)
    monkeypatch.setattr(
        worker_app,
        "_stop_firefox",
        lambda: state.__setitem__("running", False),
    )
    monkeypatch.setattr(
        worker_app,
        "_close_firefox_windows",
        lambda: (state.__setitem__("running", False), True)[1],
    )
    monkeypatch.setattr(worker_app, "_run", fake_run)
    monkeypatch.setattr(worker_app, "_SEAT_PENDING", False)
    monkeypatch.setattr(worker_app, "_SEAT_RESTORE_PENDING", False)
    monkeypatch.setattr(worker_app, "BEGIN_PENDING_WAIT_SEC", 2.0)
    monkeypatch.setattr(worker_app, "FIREFOX_START_WAIT_SEC", 0.5)
    monkeypatch.setattr(worker_app, "FIREFOX_EXPORT_STOP_SEC", 0.5)
    monkeypatch.delenv("SEAT_STATE_MAX_BYTES", raising=False)

    client = TestClient(worker_app.app)
    yield SimpleNamespace(
        client=client,
        profile=profile,
        state=state,
        launches=launches,
        tmp=tmp_path,
    )
    worker_app._SEAT_PENDING = False
    worker_app._SEAT_RESTORE_PENDING = False


def _export(worker) -> dict:
    resp = worker.client.post("/session/state/export")
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- export ---------------------------------------------------------------


def test_export_excludes_caches_includes_wal_shm(worker):
    profile = worker.profile
    for d, name in (
        ("cache2", "entry"),
        ("startupCache", "x"),
        ("thumbnails", "t.png"),
        ("crashes", "c"),
    ):
        (profile / d).mkdir()
        (profile / d / name).write_bytes(b"cache")
    (profile / ".parentlock").write_text("lock")
    (profile / "lock").write_text("lock")

    body = _export(worker)
    raw = base64.b64decode(body["tar_b64"])
    names = _tar_names(raw)

    assert "sessionstore.jsonlz4" in names
    assert "cookies.sqlite-wal" in names
    assert "cookies.sqlite-shm" in names
    assert "seat-state.json" in names
    assert not any(n.startswith("cache2/") for n in names)
    assert not any(n.startswith("startupCache/") for n in names)
    assert not any(n.startswith("thumbnails/") for n in names)
    assert not any(n.startswith("crashes/") for n in names)
    assert ".parentlock" not in names
    assert "lock" not in names
    assert body["partial"] is False
    assert body["bytes"] == len(raw)
    assert body["sha256"] == hashlib.sha256(raw).hexdigest()
    assert _tar_marker(raw)["format_version"] == seat_state_mod.FORMAT_VERSION


def test_export_excludes_cache_like_profile_data_keeps_state(worker):
    profile = worker.profile
    # Large/cache-like data that must not bloat snapshots.
    (profile / "security_state").mkdir()
    (profile / "security_state" / "crlite.filter").write_bytes(b"cert-cache")
    (profile / "gmp-gmpopenh264").mkdir()
    (profile / "gmp-gmpopenh264" / "libgmpopenh264.so").write_bytes(b"plugin")
    for name in (
        "favicons.sqlite",
        "favicons.sqlite-wal",
        "favicons.sqlite-shm",
        "suggest.sqlite",
        "suggest.sqlite-wal",
        "suggest.sqlite-shm",
    ):
        (profile / name).write_bytes(b"cache")
    chrome_idb = profile / "storage" / "permanent" / "chrome" / "idb"
    chrome_idb.mkdir(parents=True)
    (chrome_idb / "3870112724rsegmnoittet-es.sqlite").write_bytes(b"remote-settings")
    (chrome_idb / "other-chrome.sqlite").write_bytes(b"keep-chrome-other")
    # State that must stay in the snapshot.
    (profile / "places.sqlite").write_bytes(b"history")
    site_storage = profile / "storage" / "default" / "https+++example.com"
    site_storage.mkdir(parents=True)
    (site_storage / "ls.data").write_bytes(b"localStorage")
    (profile / "logins.json").write_text("{}", encoding="utf-8")

    body = _export(worker)
    names = _tar_names(base64.b64decode(body["tar_b64"]))

    assert not any(n.startswith("security_state/") for n in names)
    assert not any(n.startswith("gmp-gmpopenh264/") for n in names)
    for excluded in (
        "favicons.sqlite",
        "favicons.sqlite-wal",
        "favicons.sqlite-shm",
        "suggest.sqlite",
        "suggest.sqlite-wal",
        "suggest.sqlite-shm",
        "storage/permanent/chrome/idb/3870112724rsegmnoittet-es.sqlite",
    ):
        assert excluded not in names
    assert "storage/permanent/chrome/idb/other-chrome.sqlite" in names
    assert "places.sqlite" in names
    assert "cookies.sqlite" in names
    assert "logins.json" in names
    assert "storage/default/https+++example.com/ls.data" in names


def test_export_missing_sessionstore_is_partial_without_recovery(worker):
    profile = worker.profile
    (profile / "sessionstore.jsonlz4").unlink()
    (profile / "recovery.jsonlz4").write_bytes(b"recovery-bytes")

    body = _export(worker)
    raw = base64.b64decode(body["tar_b64"])
    names = _tar_names(raw)

    assert body["partial"] is True
    assert "sessionstore.jsonlz4" not in names
    assert "recovery.jsonlz4" not in names
    assert _tar_marker(raw)["partial"] is True


def test_export_size_cap_413(worker, monkeypatch):
    (worker.profile / "places.sqlite").write_bytes(b"\x00" * 5000)
    monkeypatch.setenv("SEAT_STATE_MAX_BYTES", "200")
    resp = worker.client.post("/session/state/export")
    assert resp.status_code == 413
    assert resp.json()["detail"]["error"] == "seat_state_too_large"


def test_export_graceful_close_stops_without_pkill(worker, monkeypatch):
    state = worker.state
    state["running"] = True
    closed = {"n": 0}

    def fake_close():
        closed["n"] += 1
        state["running"] = False
        return True

    calls: list[list[str]] = []

    def fake_run(cmd, timeout=5):
        calls.append(cmd)
        return _completed(0)

    monkeypatch.setattr(worker_app, "_close_firefox_windows", fake_close)
    monkeypatch.setattr(worker_app, "_run", fake_run)
    monkeypatch.setattr(worker_app.time, "sleep", lambda _s: None)
    monkeypatch.setattr(worker_app, "FIREFOX_EXPORT_STOP_SEC", 10.0)

    worker_app._stop_firefox_graceful()

    assert closed["n"] == 1
    assert not any(c and c[0] == "pkill" for c in calls)


def test_export_kills_after_grace_timeout(worker, monkeypatch):
    state = worker.state
    state["running"] = True
    monkeypatch.setattr(worker_app, "_firefox_running", lambda: True)
    monkeypatch.setattr(worker_app, "_close_firefox_windows", lambda: False)
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=5):
        calls.append(cmd)
        return _completed(0)

    monkeypatch.setattr(worker_app, "_run", fake_run)
    monkeypatch.setattr(worker_app.time, "sleep", lambda _s: None)
    monkeypatch.setattr(worker_app, "FIREFOX_EXPORT_STOP_SEC", 0.0)

    worker_app._stop_firefox_graceful()

    assert calls[0][:2] == ["pkill", "-TERM"]
    assert calls[-1][:2] == ["pkill", "-KILL"]


def test_close_firefox_windows_uses_xdotool_windowclose(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=5):
        calls.append(cmd)
        if cmd[:2] == ["ps", "-eo"]:
            return _completed(0, "123 Sl firefox-esr\n")
        if cmd[:2] == ["xdotool", "search"]:
            return _completed(0, "456 789\n")
        return _completed(0)

    monkeypatch.setattr(worker_app, "_run", fake_run)

    assert worker_app._close_firefox_windows() is True
    assert ["xdotool", "windowclose", "456"] in calls
    assert ["xdotool", "windowclose", "789"] in calls


def test_firefox_running_ignores_zombies(monkeypatch):
    monkeypatch.setattr(
        worker_app,
        "_run",
        lambda cmd, timeout=5: _completed(0, "Z firefox-esr\n"),
    )
    assert worker_app._firefox_running() is False

    monkeypatch.setattr(
        worker_app,
        "_run",
        lambda cmd, timeout=5: _completed(0, "Sl firefox-esr\n"),
    )
    assert worker_app._firefox_running() is True


def test_export_leaves_firefox_stopped_and_clears_restore(worker):
    worker.state["running"] = True
    worker_app._SEAT_RESTORE_PENDING = True
    _export(worker)
    assert worker.state["running"] is False
    assert worker_app._SEAT_RESTORE_PENDING is False


# --- import ---------------------------------------------------------------


def test_import_replaces_profile_and_writes_restore_user_js(worker):
    body = _export(worker)
    # Plant stale files in the target profile that the snapshot must replace.
    (worker.profile / "stale.txt").write_text("old")
    (worker.profile / "cookies.sqlite").write_bytes(b"old-cookies")
    (worker.profile / "sessionstore.jsonlz4").unlink()

    resp = worker.client.post("/session/state/import", json={"tar_b64": body["tar_b64"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True
    assert not (worker.profile / "stale.txt").exists()
    assert (worker.profile / "cookies.sqlite").read_bytes() == b"sqlite-main"
    assert (worker.profile / "sessionstore.jsonlz4").read_bytes() == b"sessionstore-bytes"
    assert worker.launches == []
    assert worker_app._SEAT_RESTORE_PENDING is True
    assert worker_app._SEAT_PENDING is True

    user_js = (worker.profile / "user.js").read_text(encoding="utf-8")
    for kept in (
        "browser.sessionstore.resume_from_crash",
        "browser.sessionstore.max_resumed_crashes",
        "datareporting.policy.dataSubmissionEnabled",
        "toolkit.telemetry.reportingpolicy.firstRun",
        "browser.shell.checkDefaultBrowser",
        "browser.aboutwelcome.enabled",
        "browser.startup.homepage_override.mstone",
    ):
        assert kept in user_js
    assert 'user_pref("browser.startup.page", 3);' in user_js
    assert 'user_pref("browser.sessionstore.restore_on_demand", true);' in user_js
    assert (
        'user_pref("browser.sessionstore.restore_pinned_tabs_on_demand", true);'
        in user_js
    )
    assert 'user_pref("browser.sessionstore.restore_hidden_tabs", false);' in user_js
    assert user_js.count(seat_state_mod.RESTORE_MARKER_BEGIN) == 1


def test_import_handles_overlayfs_exdev_swap(worker, monkeypatch):
    body = _export(worker)
    (worker.profile / "stale.txt").write_text("old")
    real_replace = seat_state_mod.os.replace

    def flaky_replace(src, dst):
        if Path(src) == worker.profile:
            raise OSError(18, "Invalid cross-device link")
        return real_replace(src, dst)

    monkeypatch.setattr(seat_state_mod.os, "replace", flaky_replace)

    resp = worker.client.post(
        "/session/state/import", json={"tar_b64": body["tar_b64"]}
    )
    assert resp.status_code == 200, resp.text
    assert not (worker.profile / "stale.txt").exists()
    assert (worker.profile / "cookies.sqlite").read_bytes() == b"sqlite-main"
    assert (worker.profile / "sessionstore.jsonlz4").exists()


def test_write_restore_user_js_is_idempotent(worker):
    profile = worker.profile
    seat_state_mod.write_user_js(profile, restore=True)
    seat_state_mod.write_user_js(profile, restore=True)
    text = (profile / "user.js").read_text(encoding="utf-8")
    assert text.count(seat_state_mod.RESTORE_MARKER_BEGIN) == 1
    assert text.count('user_pref("browser.startup.page", 3);') == 1


def test_import_corrupt_tar_leaves_profile_untouched(worker):
    original = (worker.profile / "cookies.sqlite").read_bytes()
    (worker.profile / "keep.txt").write_text("keep")

    bad = base64.b64encode(b"definitely not a tar").decode("ascii")
    resp = worker.client.post("/session/state/import", json={"tar_b64": bad})
    assert resp.status_code == 400
    assert resp.json()["detail"]["error"] == "seat_state_invalid"
    assert (worker.profile / "cookies.sqlite").read_bytes() == original
    assert (worker.profile / "keep.txt").read_text() == "keep"
    assert worker_app._SEAT_RESTORE_PENDING is False
    assert worker_app._SEAT_PENDING is False

    # A valid gzip tar with a bad format marker is also rejected untouched.
    wrong = _raw_tar([("cookies.sqlite", b"new")], marker={"format_version": 99})
    resp = worker.client.post(
        "/session/state/import",
        json={"tar_b64": base64.b64encode(wrong).decode("ascii")},
    )
    assert resp.status_code == 400
    assert (worker.profile / "cookies.sqlite").read_bytes() == original


def test_import_path_traversal_rejected(worker):
    original = (worker.profile / "cookies.sqlite").read_bytes()
    evil = _raw_tar([("../evil.txt", b"pwn")])
    resp = worker.client.post(
        "/session/state/import",
        json={"tar_b64": base64.b64encode(evil).decode("ascii")},
    )
    assert resp.status_code == 400
    assert not (worker.tmp / "evil.txt").exists()
    assert (worker.profile / "cookies.sqlite").read_bytes() == original


def test_import_size_cap_413(worker, monkeypatch):
    monkeypatch.setenv("SEAT_STATE_MAX_BYTES", "50")
    body = _raw_tar([("cookies.sqlite", b"\x00" * 2000)])
    resp = worker.client.post(
        "/session/state/import",
        json={"tar_b64": base64.b64encode(body).decode("ascii")},
    )
    assert resp.status_code == 413
    assert resp.json()["detail"]["error"] == "seat_state_too_large"


# --- begin ----------------------------------------------------------------


def test_begin_fresh_clears_sessionstore_and_is_idempotent(worker):
    assert (worker.profile / "sessionstore.jsonlz4").exists()
    resp = worker.client.post("/session/begin")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["started"] is True
    assert body["restored"] is False
    assert len(worker.launches) == 1
    assert worker.launches[0]["keep_session"] is False
    assert worker.launches[0]["sessionstore"] is False

    again = worker.client.post("/session/begin")
    assert again.status_code == 200
    assert again.json()["started"] is False
    assert len(worker.launches) == 1


def test_begin_after_import_restores_sessionstore(worker):
    exported = _export(worker)
    resp = worker.client.post(
        "/session/state/import", json={"tar_b64": exported["tar_b64"]}
    )
    assert resp.status_code == 200
    assert worker.launches == []

    begin = worker.client.post("/session/begin")
    assert begin.status_code == 200, begin.text
    assert begin.json()["restored"] is True
    assert begin.json()["started"] is True
    assert len(worker.launches) == 1
    launch = worker.launches[0]
    assert launch["keep_session"] is True
    assert launch["sessionstore"] is True
    assert 'user_pref("browser.startup.page", 3);' in launch["user_js"]
    assert worker_app._SEAT_RESTORE_PENDING is False
    assert worker_app._SEAT_PENDING is False


def test_screenshot_waits_for_pending_begin(worker, monkeypatch):
    target = worker.tmp / "screen.png"
    png = _png_bytes(320, 200)

    def fake_run(cmd, timeout=5):
        if cmd and cmd[0] == "scrot":
            target.write_bytes(png)
        return _completed(0)

    monkeypatch.setattr(worker_app, "_run", fake_run)
    monkeypatch.setattr(worker_app, "SCREENSHOT_PATH", str(target))
    monkeypatch.setattr(worker_app, "_resize_png", lambda _raw, w, h: _png_bytes(w, h))
    monkeypatch.setattr(worker_app, "BEGIN_PENDING_WAIT_SEC", 2.0)

    worker.state["running"] = False
    worker_app._SEAT_PENDING = True

    def finish_begin():
        time.sleep(0.25)
        worker.state["running"] = True
        worker_app._set_seat_pending(False)

    thread = threading.Thread(target=finish_begin)
    thread.start()
    started = time.monotonic()
    resp = worker.client.get("/screenshot")
    elapsed = time.monotonic() - started
    thread.join()

    assert resp.status_code == 200, resp.text
    assert elapsed >= 0.2
    # Did not launch a blank Firefox while begin was pending.
    assert worker.launches == []


def test_action_waits_for_pending_begin(worker, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(worker_app, "xdo", lambda *a: calls.append(a))
    monkeypatch.setattr(worker_app, "BEGIN_PENDING_WAIT_SEC", 2.0)

    worker.state["running"] = False
    worker_app._SEAT_PENDING = True

    def finish_begin():
        time.sleep(0.25)
        worker.state["running"] = True
        worker_app._set_seat_pending(False)

    thread = threading.Thread(target=finish_begin)
    thread.start()
    started = time.monotonic()
    resp = worker.client.post("/action", json={"type": "key", "text": "Return"})
    elapsed = time.monotonic() - started
    thread.join()

    assert resp.status_code == 200, resp.text
    assert elapsed >= 0.2
    assert worker.launches == []
    assert calls == [("key", "Return")]


def test_ensure_firefox_starts_on_early_screenshot(worker, monkeypatch):
    target = worker.tmp / "screen.png"
    png = _png_bytes(320, 200)

    def fake_run(cmd, timeout=5):
        if cmd and cmd[0] == "scrot":
            target.write_bytes(png)
        return _completed(0)

    monkeypatch.setattr(worker_app, "_run", fake_run)
    monkeypatch.setattr(worker_app, "SCREENSHOT_PATH", str(target))
    worker.state["running"] = False

    resp = worker.client.get("/screenshot")
    assert resp.status_code == 200, resp.text
    assert len(worker.launches) == 1
    assert worker.launches[0]["keep_session"] is False
    assert worker.state["running"] is True


def test_reset_leaves_firefox_stopped_and_clears_restore(worker, monkeypatch):
    exported = _export(worker)
    worker.client.post(
        "/session/state/import", json={"tar_b64": exported["tar_b64"]}
    )
    worker.state["running"] = True
    worker_app._SEAT_RESTORE_PENDING = True
    launches_before = len(worker.launches)

    resp = worker.client.post("/session/reset", json={"hard": True})
    assert resp.status_code == 200, resp.text
    assert worker.state["running"] is False
    assert len(worker.launches) == launches_before
    assert not (worker.profile / "sessionstore.jsonlz4").exists()
    assert worker_app._SEAT_RESTORE_PENDING is False
    assert worker_app._SEAT_PENDING is False
    user_js = (worker.profile / "user.js").read_text(encoding="utf-8")
    assert seat_state_mod.RESTORE_MARKER_BEGIN not in user_js
    assert "browser.sessionstore.resume_from_crash" in user_js

    # Next begin starts fresh after a reset.
    begin = worker.client.post("/session/begin")
    assert begin.status_code == 200
    assert begin.json()["restored"] is False
    assert worker.launches[-1]["keep_session"] is False


def test_hard_reset_wipes_profile_data_and_keeps_bundled_user_js(
    worker, monkeypatch
):
    profile = worker.profile
    (profile / "places.sqlite").write_bytes(b"history")
    (profile / "prefs.js").write_text("prefs\n", encoding="utf-8")
    storage = profile / "storage" / "default"
    storage.mkdir(parents=True)
    (storage / "ls.data").write_text("localStorage", encoding="utf-8")
    # Simulate the container: no repo template fallback, only profile/user.js.
    monkeypatch.setattr(
        seat_state_mod, "BUNDLED_USER_JS", worker.tmp / "missing-template.js"
    )
    # A restore user.js from a previous import must not survive the hard reset.
    seat_state_mod.write_user_js(profile, restore=True)

    resp = worker.client.post("/session/reset", json={"hard": True})
    assert resp.status_code == 200, resp.text
    assert not (profile / "cookies.sqlite").exists()
    assert not (profile / "cookies.sqlite-wal").exists()
    assert not (profile / "places.sqlite").exists()
    assert not (profile / "prefs.js").exists()
    assert not (profile / "storage").exists()
    assert not (profile / "sessionstore.jsonlz4").exists()
    user_js = (profile / "user.js").read_text(encoding="utf-8")
    assert "browser.sessionstore.resume_from_crash" in user_js
    assert "browser.startup.page" in user_js
    assert '\nuser_pref("browser.startup.page", 3);' not in user_js
    assert seat_state_mod.RESTORE_MARKER_BEGIN not in user_js


def test_soft_reset_keeps_profile_data(worker):
    profile = worker.profile
    (profile / "places.sqlite").write_bytes(b"history")
    resp = worker.client.post("/session/reset", json={"hard": False})
    assert resp.status_code == 200, resp.text
    assert (profile / "cookies.sqlite").read_bytes() == b"sqlite-main"
    assert (profile / "places.sqlite").read_bytes() == b"history"
    assert not (profile / "sessionstore.jsonlz4").exists()
