"""Worker watch token/control state + API endpoints (no websockify/Docker)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as worker_app
import watch_state as ws

BASE = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
TOKEN = "tok-abc_DEF-123"
CODE = "ABCD2345"


def _iso(dt: datetime) -> str:
    return ws.format_utc(dt) or ""


def _completed(rc: int = 0, stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, stdout=stdout, stderr="")


@pytest.fixture
def watch_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = SimpleNamespace(
        token=tmp_path / "watch-token",
        control=tmp_path / "vnc-control",
        lock=tmp_path / "watch.lock",
        tmp=tmp_path,
    )
    monkeypatch.setenv("APRON_WATCH_TOKEN_FILE", str(env.token))
    monkeypatch.setenv("APRON_VNC_CONTROL_FILE", str(env.control))
    monkeypatch.setenv("APRON_WATCH_LOCK_FILE", str(env.lock))
    monkeypatch.delenv("VNC_VIEWONLY", raising=False)
    return env


def _arm(
    code: str = CODE,
    *,
    code_expires_at: datetime | None = None,
    control_until: datetime | None = None,
    ttl_sec: int = 300,
    now: datetime = BASE,
) -> dict:
    return ws.arm_control(
        ws.hash_control_code(code),
        _iso(code_expires_at or now + timedelta(seconds=600)),
        control_until=_iso(control_until or now + timedelta(seconds=600)),
        ttl_sec=ttl_sec,
        now=now,
    )


def _setup_live_token(token: str = TOKEN, *, now: datetime = BASE, ttl: int = 600) -> None:
    ws.write_watch_token(token, _iso(now + timedelta(seconds=ttl)), now=now)


# --- token state -------------------------------------------------------------


def test_token_file_mode_and_validation(watch_env):
    _setup_live_token()
    assert stat.S_IMODE(watch_env.token.stat().st_mode) == 0o600
    stored = json.loads(watch_env.token.read_text())
    assert stored["token"] == TOKEN
    assert ws.format_utc(ws.parse_utc(stored["expires_at"])) == stored["expires_at"]
    assert ws.validate_token(TOKEN, now=BASE) is True
    assert ws.validate_token("wrong", now=BASE) is False
    assert ws.validate_token(None, now=BASE) is False
    assert ws.validate_token("", now=BASE) is False
    assert ws.watch_token_present(now=BASE) is True
    assert ws.watch_token_present(now=BASE + timedelta(seconds=601)) is False
    assert ws.validate_token(TOKEN, now=BASE + timedelta(seconds=601)) is False
    stored_token = ws.read_watch_token()
    assert stored_token is not None
    assert len(stored_token["token"]) == len(TOKEN)


def test_token_expiry_rejected_and_reaped(watch_env):
    _setup_live_token(ttl=60)
    after = BASE + timedelta(seconds=61)
    assert ws.validate_token(TOKEN, now=after) is False
    reaped = ws.reap_expired(now=after)
    assert reaped["token_expired"] is True
    assert reaped["token_present"] is False
    assert not watch_env.token.exists()
    assert ws.validate_token(TOKEN, now=BASE) is False


def test_revoke_token_stale_race_ignored(watch_env):
    _setup_live_token()
    stale = ws.revoke_watch_token(revoke_token="older-token", now=BASE)
    assert stale["ignored"] is True
    assert stale["cleared"] is False
    assert ws.validate_token(TOKEN, now=BASE) is True

    # No token at all + revoke_token is a stale no-op.
    ws.clear_watch_token(now=BASE)
    empty = ws.revoke_watch_token(revoke_token=TOKEN, now=BASE)
    assert empty["ignored"] is True
    assert empty["watch_token_present"] is False

    # Matching revoke clears; no revoke_token clears unconditionally.
    _setup_live_token()
    ok = ws.revoke_watch_token(revoke_token=TOKEN, now=BASE)
    assert ok["ignored"] is False and ok["cleared"] is True
    assert ws.validate_token(TOKEN, now=BASE) is False

    _setup_live_token("tok-2")
    assert ws.revoke_watch_token(now=BASE)["cleared"] is True
    assert ws.validate_token("tok-2", now=BASE) is False


def test_same_token_extends_expiry_and_preserves_control(watch_env):
    _setup_live_token(ttl=60)
    _arm()
    assert ws.activate_control(TOKEN, CODE, now=BASE)["ok"] is True
    assert ws.control_active(now=BASE) is True

    # Heartbeat push: same token, later expiry → keeps active control.
    result = ws.write_watch_token(
        TOKEN, _iso(BASE + timedelta(seconds=900)), now=BASE + timedelta(seconds=10)
    )
    assert result["rotated"] is False
    assert result["control_cleared"] is False
    assert ws.validate_token(TOKEN, now=BASE + timedelta(seconds=800)) is True
    assert ws.control_active(now=BASE + timedelta(seconds=10)) is True


def test_rotating_token_clears_control_and_old_token(watch_env):
    _setup_live_token()
    _arm()
    assert ws.activate_control(TOKEN, CODE, now=BASE)["ok"] is True
    result = ws.write_watch_token("tok-new", _iso(BASE + timedelta(seconds=600)), now=BASE)
    assert result["rotated"] is True
    assert result["control_cleared"] is True
    assert ws.validate_token(TOKEN, now=BASE) is False
    assert ws.validate_token("tok-new", now=BASE) is True
    assert ws.control_active(now=BASE) is False
    state = ws.read_control_state()
    assert state["code_hash"] is None and state["active_until"] is None


# --- control code / activation ----------------------------------------------


def test_control_code_normalization_and_hash(watch_env):
    assert ws.normalize_control_code(" ab-cd 23 45 ") == "ABCD2345"
    assert ws.hash_control_code("abcd-2345") == hashlib.sha256(
        b"ABCD2345"
    ).hexdigest()
    _setup_live_token()
    # Uppercase hash from a caller is normalized; separators in code ignored.
    ws.arm_control(
        ws.hash_control_code("abcd-2345").upper(),
        _iso(BASE + timedelta(seconds=600)),
        control_until=_iso(BASE + timedelta(seconds=600)),
        ttl_sec=300,
        now=BASE,
    )
    ok = ws.activate_control(TOKEN, " abcd 2345 ", now=BASE)
    assert ok["ok"] is True
    assert ok["viewonly"] is False
    assert ok["control_expires_at"] == _iso(BASE + timedelta(seconds=300))


def test_control_activation_wrong_token_and_no_code(watch_env):
    _setup_live_token()
    assert ws.activate_control("bad-token", CODE, now=BASE) == {
        "ok": False,
        "status": 403,
        "error": "watch_ended",
        "state": "ended",
    }
    assert ws.activate_control(TOKEN, CODE, now=BASE)["error"] == "no_control_code"
    _arm()
    wrong = ws.activate_control(TOKEN, "ZZZZZZZZ", now=BASE)
    assert wrong["ok"] is False
    assert wrong["status"] == 403
    assert wrong["error"] == "invalid_control_code"
    assert wrong["attempts_remaining"] == 4
    assert ws.viewonly_now(now=BASE) is True
    assert ws.control_active(now=BASE) is False


def test_control_single_use_per_activation_requires_rearm(watch_env):
    _setup_live_token()
    _arm()
    first = ws.activate_control(TOKEN, CODE, now=BASE)
    assert first["ok"] is True
    second = ws.activate_control(TOKEN, CODE, now=BASE + timedelta(seconds=1))
    assert second["ok"] is False
    assert second["error"] == "no_control_code"

    # Arming a fresh code while control is active reverts to view-only.
    _arm("WXYZ6789", now=BASE + timedelta(seconds=2))
    assert ws.control_active(now=BASE + timedelta(seconds=2)) is False
    assert ws.viewonly_now(now=BASE + timedelta(seconds=2)) is True
    ok = ws.activate_control(TOKEN, "wxyz-6789", now=BASE + timedelta(seconds=2))
    assert ok["ok"] is True
    # Consumed code rejected even if re-presented.
    assert ws.activate_control(TOKEN, "WXYZ6789", now=BASE + timedelta(seconds=3))[
        "error"
    ] == "no_control_code"


def test_control_code_expiry(watch_env):
    _setup_live_token()
    _arm(code_expires_at=BASE + timedelta(seconds=30))
    expired = ws.activate_control(TOKEN, CODE, now=BASE + timedelta(seconds=31))
    assert expired["ok"] is False
    assert expired["status"] == 410
    assert expired["error"] == "control_code_expired"
    assert ws.viewonly_now(now=BASE + timedelta(seconds=31)) is True


def test_control_ttl_capped_by_control_until(watch_env):
    _setup_live_token(ttl=900)
    _arm(ttl_sec=300, control_until=BASE + timedelta(seconds=120))
    ok = ws.activate_control(TOKEN, CODE, now=BASE)
    assert ok["ok"] is True
    assert ok["control_expires_at"] == _iso(BASE + timedelta(seconds=120))
    assert ok["remaining_sec"] == 120

    # control_until already past → activation refused, code consumed.
    _setup_live_token("tok-2", ttl=900)
    _arm("QWER2345", control_until=BASE + timedelta(seconds=5))
    late = ws.activate_control("tok-2", "QWER2345", now=BASE + timedelta(seconds=10))
    assert late["ok"] is False
    assert late["error"] == "control_window_expired"


def test_control_rate_limit_and_window_reset(watch_env):
    _setup_live_token()
    _arm()
    for i in range(5):
        res = ws.activate_control(TOKEN, "BBBBBBBB", now=BASE + timedelta(seconds=i * 0.1))
        assert res["error"] == "invalid_control_code"
        assert res["attempts_remaining"] == 4 - i
    assert res.get("retry_after_sec", 0) >= 1

    locked = ws.activate_control(TOKEN, CODE, now=BASE + timedelta(seconds=2))
    assert locked["ok"] is False
    assert locked["status"] == 429
    assert locked["error"] == "rate_limited"
    assert locked["retry_after_sec"] >= 1
    # Even a correct code is refused while rate-limited.
    assert ws.control_active(now=BASE + timedelta(seconds=2)) is False

    # After the window passes, the armed code still works (single successful use).
    after = BASE + timedelta(seconds=ws.RATE_LIMIT_WINDOW_SEC + 2)
    ok = ws.activate_control(TOKEN, CODE, now=after)
    assert ok["ok"] is True
    assert ws.control_active(now=after) is True


def test_control_ttl_validation(watch_env):
    _setup_live_token()
    with pytest.raises(ValueError):
        ws.arm_control("not-a-hash", _iso(BASE + timedelta(seconds=60)))
    with pytest.raises(ValueError):
        ws.arm_control(ws.hash_control_code(CODE), "not-a-date")
    with pytest.raises(ValueError):
        _arm(ttl_sec=0)
    with pytest.raises(ValueError):
        _arm(ttl_sec=ws.MAX_CONTROL_TTL_SEC + 1)
    with pytest.raises(ValueError):
        ws.arm_control(
            ws.hash_control_code(CODE),
            _iso(BASE + timedelta(seconds=60)),
            control_until="nope",
        )


def test_disable_and_release_control(watch_env):
    _setup_live_token()
    _arm()
    assert ws.activate_control(TOKEN, CODE, now=BASE)["ok"] is True
    # Release requires a live token; view token is enough (demotion).
    assert ws.release_control("bad", now=BASE)["error"] == "watch_ended"
    released = ws.release_control(TOKEN, now=BASE)
    assert released["ok"] is True and released["released"] is True
    assert released["viewonly"] is True
    assert released["control_expires_at"] is None
    assert ws.control_active(now=BASE) is False
    again = ws.release_control(TOKEN, now=BASE)
    assert again["ok"] is True and again["released"] is False

    _arm("QWER2345", now=BASE)
    assert ws.activate_control(TOKEN, "QWER2345", now=BASE)["ok"] is True
    disabled = ws.disable_control(now=BASE)
    assert disabled["enabled"] is False
    assert disabled["viewonly"] is True
    assert ws.control_active(now=BASE) is False
    assert ws.read_control_state()["code_hash"] is None
    # Idempotent.
    assert ws.disable_control(now=BASE)["ok"] is True


def test_control_auto_revert_on_reap(watch_env):
    _setup_live_token(ttl=900)
    _arm(code_expires_at=BASE + timedelta(seconds=600))
    ok = ws.activate_control(TOKEN, CODE, now=BASE)
    assert ok["ok"] is True
    assert ws.viewonly_now(now=BASE + timedelta(seconds=299)) is False
    st = ws.watch_status(TOKEN, now=BASE + timedelta(seconds=300))
    assert st["state"] == "live"
    assert st["viewonly"] is True
    assert st["control_expires_at"] is None

    reaped = ws.reap_expired(now=BASE + timedelta(seconds=300))
    assert reaped["control_expired"] is True
    assert reaped["token_present"] is True
    assert ws.control_active(now=BASE + timedelta(seconds=300)) is False
    assert ws.read_control_state()["active_until"] is None


def test_reap_clears_control_when_token_expires(watch_env):
    _setup_live_token(ttl=600)
    _arm(code_expires_at=BASE + timedelta(seconds=600), control_until=BASE + timedelta(seconds=600))
    assert ws.activate_control(TOKEN, CODE, now=BASE)["ok"] is True
    reaped = ws.reap_expired(now=BASE + timedelta(seconds=601))
    assert reaped["token_expired"] is True
    assert reaped["control_expired"] is True
    assert ws.read_control_state()["active_until"] is None
    assert ws.viewonly_now(now=BASE + timedelta(seconds=601)) is True


# --- status scoping ----------------------------------------------------------


def test_status_scoped_strictly_to_token(watch_env):
    _setup_live_token()
    _arm()
    assert ws.activate_control(TOKEN, CODE, now=BASE)["ok"] is True
    live = ws.watch_status(TOKEN, now=BASE)
    assert set(live) == {"state", "viewonly", "control_expires_at"}
    assert live["state"] == "live"
    assert live["viewonly"] is False
    assert live["control_expires_at"] == _iso(BASE + timedelta(seconds=300))

    ended = ws.watch_status("wrong-token", now=BASE)
    assert ended == {"state": "ended", "viewonly": True, "control_expires_at": None}
    assert ws.watch_status(None, now=BASE) == ended
    expired = ws.watch_status(TOKEN, now=BASE + timedelta(seconds=601))
    assert expired == ended


# --- x11vnc toggling ---------------------------------------------------------


def test_x11vnc_remote_command_and_enable_disable_switch(watch_env):
    assert ws.build_x11vnc_remote_cmd(True, display=":1") == [
        "x11vnc",
        "-display",
        ":1",
        "-remote",
        "viewonly",
    ]
    assert ws.build_x11vnc_remote_cmd(False, display=":7") == [
        "x11vnc",
        "-display",
        ":7",
        "-remote",
        "noviewonly",
    ]

    _setup_live_token()
    _arm()
    # Initial boot state matches view-only default → no toggle.
    assert ws.sync_x11vnc(now=BASE, runner=lambda v: True)["changed"] is False

    calls: list[bool] = []
    assert ws.activate_control(TOKEN, CODE, now=BASE)["ok"] is True
    res = ws.sync_x11vnc(now=BASE, runner=lambda v: calls.append(v) or True)
    assert res["changed"] is True and res["ok"] is True and res["method"] == "remote"
    assert calls == [False]  # noviewonly → interactive
    assert ws.read_control_state()["applied_viewonly"] is False

    # No repeated command while mode unchanged.
    res = ws.sync_x11vnc(now=BASE, runner=lambda v: calls.append(v) or True)
    assert res["changed"] is False
    assert calls == [False]

    ws.release_control(TOKEN, now=BASE)
    res = ws.sync_x11vnc(now=BASE, runner=lambda v: calls.append(v) or True)
    assert res["changed"] is True and res["method"] == "remote"
    assert calls == [False, True]  # viewonly
    assert ws.read_control_state()["applied_viewonly"] is True


def test_x11vnc_remote_runs_expected_subprocess(watch_env, monkeypatch):
    recorded: list[dict] = []

    def fake_run(cmd, **kwargs):
        recorded.append({"cmd": cmd, "env": kwargs.get("env")})
        return _completed(0)

    monkeypatch.setenv("DISPLAY", ":1")
    monkeypatch.setattr(ws.subprocess, "run", fake_run)
    assert ws.run_x11vnc_remote(False) is True
    assert recorded[-1]["cmd"] == [
        "x11vnc",
        "-display",
        ":1",
        "-remote",
        "noviewonly",
    ]
    assert recorded[-1]["env"]["DISPLAY"] == ":1"
    assert ws.run_x11vnc_remote(True) is True
    assert recorded[-1]["cmd"][-2:] == ["-remote", "viewonly"]


def test_x11vnc_fallback_restart_when_remote_fails(watch_env):
    _setup_live_token()
    _arm()
    assert ws.activate_control(TOKEN, CODE, now=BASE)["ok"] is True
    restarts: list[bool] = []
    res = ws.sync_x11vnc(
        now=BASE,
        runner=lambda _v: False,
        restart=lambda: restarts.append(True) or True,
    )
    assert res["changed"] is True
    assert res["method"] == "restart"
    assert res["restarted"] is True
    assert res["ok"] is True
    assert restarts == [True]
    assert ws.read_control_state()["applied_viewonly"] is False


def test_reaper_flags_x11vnc_interactive_mismatch_after_clear(watch_env):
    _setup_live_token()
    _arm()
    assert ws.activate_control(TOKEN, CODE, now=BASE)["ok"] is True
    assert ws.sync_x11vnc(now=BASE, runner=lambda _v: True)["changed"] is True
    assert ws.read_control_state()["applied_viewonly"] is False

    # Simulate crash right after token/control clear, before x11vnc reverts:
    # active/code are gone but x11vnc was still interactive.
    ws.revoke_watch_token(revoke_token=TOKEN, now=BASE)
    assert ws.read_control_state()["active_until"] is None
    assert ws.read_control_state()["applied_viewonly"] is False
    reaped = ws.reap_expired(now=BASE)
    assert reaped["control_expired"] is True
    calls: list[bool] = []
    res = ws.sync_x11vnc(now=BASE, runner=lambda v: calls.append(v) or True)
    assert res["changed"] is True
    assert calls == [True]
    assert ws.read_control_state()["applied_viewonly"] is True


def test_vnc_viewonly_0_interactive_default(watch_env, monkeypatch):
    monkeypatch.setenv("VNC_VIEWONLY", "0")
    _setup_live_token()
    st = ws.watch_status(TOKEN, now=BASE)
    assert st == {"state": "live", "viewonly": False, "control_expires_at": None}
    assert ws.viewonly_now(now=BASE) is False
    calls: list[bool] = []
    res = ws.sync_x11vnc(now=BASE, runner=lambda v: calls.append(v) or True)
    assert res["changed"] is False
    assert calls == []


# --- connection tracker ------------------------------------------------------


def test_connection_tracker_closes_on_revoke_rotate_and_expiry(watch_env):
    _setup_live_token(ttl=600)
    tracker = ws.ConnectionTracker()
    closed: list[str] = []

    def closer(label: str):
        return lambda: closed.append(label)

    c1 = tracker.add(TOKEN, closer("tok1"))
    stale = tracker.add("other-token", closer("stale"))
    assert len(tracker) == 2
    assert tracker.close_invalid(now=BASE) == 1
    assert closed == ["stale"]
    assert len(tracker) == 1

    # Rotate: old connection dropped, new token connection kept.
    ws.write_watch_token("tok-2", _iso(BASE + timedelta(seconds=600)), now=BASE)
    c2 = tracker.add("tok-2", closer("tok2"))
    assert tracker.close_invalid(now=BASE) == 1
    assert closed == ["stale", "tok1"]
    assert len(tracker) == 1 and tracker.tokens() == ["tok-2"]

    # Revoke: all connections dropped.
    ws.revoke_watch_token(revoke_token="tok-2", now=BASE)
    assert tracker.close_invalid(now=BASE) == 1
    assert closed == ["stale", "tok1", "tok2"]
    assert len(tracker) == 0

    # Expiry: token still stored but past expires_at → closed.
    ws.write_watch_token("tok-3", _iso(BASE + timedelta(seconds=60)), now=BASE)
    tracker.add("tok-3", closer("tok3"))
    assert tracker.close_invalid(now=BASE + timedelta(seconds=60)) == 1
    assert "tok3" in closed
    # Explicit discard on normal close removes without invoking closer again.
    c_extra = tracker.add("tok-3", closer("extra"))
    tracker.discard(c_extra)
    assert len(tracker) == 0
    assert "extra" not in closed
    tracker.discard(c1)
    tracker.discard(stale)
    tracker.discard(c2)


def test_connection_tracker_closer_error_does_not_block_others(watch_env):
    tracker = ws.ConnectionTracker()
    called: list[str] = []

    def boom():
        raise RuntimeError("socket gone")

    tracker.add("a", boom)
    tracker.add("b", lambda: called.append("b"))
    assert tracker.close_all() == 2
    assert called == ["b"]


# --- worker API endpoints ----------------------------------------------------


@pytest.fixture
def api_client(watch_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sync_calls: list[tuple] = []

    def fake_sync(*args, **kwargs):
        sync_calls.append((args, kwargs))
        return {"changed": False, "ok": True}

    monkeypatch.setattr(ws, "sync_x11vnc", fake_sync)
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "user.js").write_text("", encoding="utf-8")
    monkeypatch.setattr(worker_app, "FIREFOX_PROFILE", str(profile))
    monkeypatch.setattr(worker_app, "_stop_firefox", lambda: None)
    monkeypatch.setattr(worker_app, "_start_firefox_for_begin", lambda: False)
    monkeypatch.setattr(worker_app, "_SEAT_RESTORE_PENDING", False)
    monkeypatch.setattr(worker_app, "_SEAT_PENDING", False)
    monkeypatch.setattr(worker_app.record_mod, "wipe_recordings", lambda: 0)
    monkeypatch.setattr(worker_app.utility_mod, "clear_seat_work", lambda: 0)
    monkeypatch.setenv("SEAT_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(worker_app, "_port_open", lambda *a, **k: True)
    monkeypatch.setattr(worker_app, "_run", lambda *a, **k: _completed(0, "1280x800\n"))
    orig_exists = os.path.exists
    monkeypatch.setattr(
        worker_app.os.path,
        "exists",
        lambda p: True if str(p).startswith("/tmp/.X11-unix/") else orig_exists(p),
    )
    client = TestClient(worker_app.app)
    yield SimpleNamespace(
        client=client,
        sync_calls=sync_calls,
        env=watch_env,
        profile=profile,
    )


def test_health_reports_watch_token_present(api_client):
    r = api_client.client.get("/health")
    assert r.status_code == 200, r.text
    assert r.json()["watch_token_present"] is False

    far = ws.format_utc(ws.now_utc() + timedelta(minutes=10))
    r = api_client.client.post(
        "/session/vnc-token",
        json={"vnc_token": TOKEN, "vnc_token_expires_at": far},
    )
    assert r.status_code == 200, r.text
    assert r.json()["watch_token_present"] is True

    r = api_client.client.get("/health")
    assert r.status_code == 200, r.text
    assert r.json()["watch_token_present"] is True


def test_vnc_token_endpoint_set_rotate_and_stale_revoke(api_client):
    far = ws.format_utc(ws.now_utc() + timedelta(minutes=10))
    r = api_client.client.post(
        "/session/vnc-token", json={"vnc_token": TOKEN, "vnc_token_expires_at": far}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["watch_token_present"] is True
    assert body["rotated"] is False
    assert body["first"] is True
    assert TOKEN not in r.text
    assert ws.validate_token(TOKEN) is True
    # Reset with a fresh token for subsequent requests.
    r = api_client.client.post(
        "/session/vnc-token", json={"vnc_token": "tok-a", "vnc_token_expires_at": far}
    )
    assert r.status_code == 200, r.text
    assert r.json()["rotated"] is True
    assert r.json()["first"] is False
    r = api_client.client.post(
        "/session/vnc-token", json={"vnc_token": "tok-b", "vnc_token_expires_at": far}
    )
    assert r.status_code == 200, r.text
    assert r.json()["rotated"] is True
    assert ws.validate_token("tok-b") is True
    assert ws.validate_token("tok-a") is False

    # Stale revoke (old token) is ignored.
    r = api_client.client.post(
        "/session/vnc-token",
        json={"vnc_token": None, "vnc_token_expires_at": None, "revoke_token": "tok-a"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ignored"] is True
    assert ws.validate_token("tok-b") is True

    # Matching revoke clears token + control state.
    r = api_client.client.post(
        "/session/vnc-token",
        json={"vnc_token": None, "vnc_token_expires_at": None, "revoke_token": "tok-b"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ignored"] is False
    assert r.json()["cleared"] is True
    assert ws.watch_token_present() is False
    assert not api_client.env.token.exists()


def test_vnc_token_endpoint_validation(api_client):
    r = api_client.client.post("/session/vnc-token", json={})
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "vnc_token_required"

    r = api_client.client.post("/session/vnc-token", json={"vnc_token": ""})
    assert r.status_code == 400

    r = api_client.client.post(
        "/session/vnc-token",
        json={"vnc_token": "tok", "vnc_token_expires_at": "not-a-date"},
    )
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "invalid_vnc_token_expires_at"


def test_vnc_control_endpoint_arm_and_disable(api_client):
    far = ws.now_utc() + timedelta(minutes=10)
    assert api_client.client.post(
        "/session/vnc-token", json={"vnc_token": TOKEN, "vnc_token_expires_at": ws.format_utc(far)}
    ).status_code == 200
    code_hash = ws.hash_control_code(CODE)
    r = api_client.client.post(
        "/session/vnc-control",
        json={
            "enabled": True,
            "vnc_control_code_hash": code_hash,
            "vnc_control_code_expires_at": ws.format_utc(far),
            "vnc_control_until": ws.format_utc(far),
            "ttl_sec": 300,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["code_armed"] is True
    assert body["viewonly"] is True
    assert body["control_expires_at"] is None
    assert body["ttl_sec"] == 300
    assert code_hash not in r.text and CODE not in r.text
    state = ws.read_control_state()
    assert state["code_hash"] == code_hash
    assert state["ttl_sec"] == 300
    assert state["active_until"] is None

    # Overlay code activation then gateway disable reverts + clears.
    act = ws.activate_control(TOKEN, CODE)
    assert act["ok"] is True
    assert ws.control_active() is True
    r = api_client.client.post("/session/vnc-control", json={"enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert r.json()["enabled"] is False
    assert r.json()["viewonly"] is True
    assert ws.control_active() is False
    assert ws.read_control_state()["code_hash"] is None
    assert api_client.sync_calls  # x11vnc sync requested on arm/disable


def test_vnc_control_endpoint_validation(api_client):
    r = api_client.client.post(
        "/session/vnc-control",
        json={"enabled": True, "vnc_control_code_expires_at": _iso(BASE + timedelta(seconds=60))},
    )
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "vnc_control_code_hash_required"

    r = api_client.client.post(
        "/session/vnc-control",
        json={"enabled": True, "vnc_control_code_hash": "a" * 64},
    )
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "vnc_control_code_expires_at_required"

    far = ws.format_utc(ws.now_utc() + timedelta(minutes=5))
    for bad in (
        {"vnc_control_code_hash": "xyz", "ttl_sec": 300},
        {"vnc_control_code_hash": "a" * 64, "ttl_sec": 0},
        {"vnc_control_code_hash": "a" * 64, "ttl_sec": 7200},
        {"vnc_control_code_hash": "a" * 64, "vnc_control_until": "nope"},
    ):
        payload = {
            "enabled": True,
            "vnc_control_code_expires_at": far,
            **bad,
        }
        r = api_client.client.post("/session/vnc-control", json=payload)
        assert r.status_code == 400, payload
        assert r.json()["detail"]["error"] == "invalid_vnc_control"


def test_session_begin_accepts_token_body(api_client):
    far = ws.format_utc(ws.now_utc() + timedelta(minutes=10))
    # No body / {} keeps legacy semantics and does not clear a token.
    r = api_client.client.post("/session/begin")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    r = api_client.client.post("/session/begin", json={})
    assert r.status_code == 200, r.text
    assert ws.watch_token_present() is False

    r = api_client.client.post(
        "/session/begin",
        json={"vnc_token": "tok-begin", "vnc_token_expires_at": far},
    )
    assert r.status_code == 200, r.text
    assert ws.validate_token("tok-begin") is True

    # {} does not clear the existing token.
    assert api_client.client.post("/session/begin", json={}).status_code == 200
    assert ws.validate_token("tok-begin") is True

    # New token rotates + clears control.
    r = api_client.client.post(
        "/session/begin",
        json={"vnc_token": "tok-begin-2", "vnc_token_expires_at": far},
    )
    assert r.status_code == 200
    assert ws.validate_token("tok-begin-2") is True
    assert ws.validate_token("tok-begin") is False

    r = api_client.client.post(
        "/session/begin",
        json={"vnc_token": "tok-bad", "vnc_token_expires_at": "bogus"},
    )
    assert r.status_code == 400


def test_session_reset_clears_watch_token_and_control(api_client):
    far = ws.format_utc(ws.now_utc() + timedelta(minutes=10))
    assert api_client.client.post(
        "/session/vnc-token",
        json={"vnc_token": TOKEN, "vnc_token_expires_at": far},
    ).status_code == 200
    assert api_client.client.post(
        "/session/vnc-control",
        json={
            "enabled": True,
            "vnc_control_code_hash": ws.hash_control_code(CODE),
            "vnc_control_code_expires_at": far,
            "vnc_control_until": far,
            "ttl_sec": 300,
        },
    ).status_code == 200
    assert ws.activate_control(TOKEN, CODE)["ok"] is True

    r = api_client.client.post("/session/reset", json={"hard": False})
    assert r.status_code == 200, r.text
    assert ws.watch_token_present() is False
    assert ws.validate_token(TOKEN) is False
    assert not api_client.env.token.exists()
    state = ws.read_control_state()
    assert state["code_hash"] is None
    assert state["active_until"] is None
    assert state["applied_viewonly"] is None or state["applied_viewonly"] is True

    r = api_client.client.get("/health")
    assert r.status_code == 200, r.text
    assert r.json()["watch_token_present"] is False
