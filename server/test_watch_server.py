"""Watch server HTTP/overlay routing + connection reaping (no websockify/Docker)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import watch_server as srv
import watch_state as ws

BASE = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
TOKEN = "watch-token-123"
CODE = "ABCD2345"
ENDED_TEXT = "Lease ended — this watch link expired. Ask for a new watch link."


def _iso(dt: datetime) -> str:
    return ws.format_utc(dt) or ""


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


@pytest.fixture
def web_root(tmp_path: Path) -> Path:
    root = tmp_path / "novnc"
    (root / "core").mkdir(parents=True)
    (root / "core" / "rfb.js").write_text("export default class RFB {}\n", encoding="utf-8")
    (root / "app").mkdir()
    (root / "app" / "ui.js").write_text("// noVNC ui\n", encoding="utf-8")
    return root


def _live_token(token: str = TOKEN, *, now: datetime = BASE, ttl: int = 600) -> None:
    ws.write_watch_token(token, _iso(now + timedelta(seconds=ttl)), now=now)


def _arm(code: str = CODE, *, now: datetime = BASE) -> None:
    ws.arm_control(
        ws.hash_control_code(code),
        _iso(now + timedelta(seconds=600)),
        control_until=_iso(now + timedelta(seconds=600)),
        ttl_sec=300,
        now=now,
    )


def _post_control(payload: dict, *, now: datetime = BASE, sync=None):
    body = json.dumps(payload).encode("utf-8")
    return srv.route_post("/session/watch/control", body, now=now, sync=sync)


def _json(resp: srv.HttpResponse) -> dict:
    return json.loads(resp.body.decode("utf-8"))


# --- wrapper / alias / static assets ----------------------------------------


def test_watch_html_live_and_ended_no_raw_403(watch_env, web_root):
    _live_token()
    live = srv.route_get("/watch.html?token=" + TOKEN, web_root=web_root, now=BASE)
    assert live.status == 200
    assert live.content_type.startswith("text/html")
    assert live.headers["Referrer-Policy"] == "no-referrer"
    assert live.headers["Cache-Control"] == "no-store"
    html = live.body.decode("utf-8")
    assert 'data-watch-state="live"' in html
    assert "View only" in html
    assert "Take control" in html
    assert "Release control" in html
    assert ENDED_TEXT in html
    assert "/session/watch/status" in html
    assert "/session/watch/control" in html
    assert "websockify?token=" in html

    # Invalid / missing token serves the friendly ended wrapper (not a raw 403).
    for path in ("/watch.html?token=wrong", "/watch.html", "/watch.html?token="):
        ended = srv.route_get(path, web_root=web_root, now=BASE)
        assert ended.status == 200, path
        assert ended.headers["Referrer-Policy"] == "no-referrer"
        body = ended.body.decode("utf-8")
        assert 'data-watch-state="ended"' in body
        assert ENDED_TEXT in body
        assert "token=wrong" not in body

    # Expired token also renders ended.
    expired = srv.route_get(
        "/watch.html?token=" + TOKEN,
        web_root=web_root,
        now=BASE + timedelta(seconds=601),
    )
    assert expired.status == 200
    assert 'data-watch-state="ended"' in expired.body.decode("utf-8")


def test_vnc_html_alias_preserves_token(watch_env, web_root):
    _live_token()
    live = srv.route_get("/vnc.html?token=" + TOKEN, web_root=web_root, now=BASE)
    assert live.status == 200
    assert 'data-watch-state="live"' in live.body.decode("utf-8")
    bad = srv.route_get("/vnc.html?token=wrong", web_root=web_root, now=BASE)
    assert bad.status == 200
    assert 'data-watch-state="ended"' in bad.body.decode("utf-8")


def test_root_redirects_to_watch_preserving_query(watch_env, web_root):
    resp = srv.route_get("/?token=abc&autoconnect=1&path=", web_root=web_root, now=BASE)
    assert resp.status == 302
    assert resp.headers["Location"] == "/watch.html?token=abc&autoconnect=1&path="
    assert resp.headers["Referrer-Policy"] == "no-referrer"
    bare = srv.route_get("/", web_root=web_root, now=BASE)
    assert bare.status == 302
    assert bare.headers["Location"] == "/watch.html"


def test_static_novnc_assets_served_and_traversal_blocked(web_root):
    js = srv.route_get("/core/rfb.js", web_root=web_root)
    assert js.status == 200
    assert "javascript" in js.content_type
    assert js.body.decode() == "export default class RFB {}\n"
    assert js.headers["Referrer-Policy"] == "no-referrer"

    ui = srv.route_get("/app/ui.js", web_root=web_root)
    assert ui.status == 200

    for path in (
        "/../etc/passwd",
        "/..%2f..%2fetc/passwd",
        "/core",
        "/core/",
        "/missing.js",
        "/",
    ):
        resp = srv.route_get(path, web_root=web_root)
        if path == "/":
            assert resp.status == 302
        else:
            assert resp.status == 404, path


def test_overlay_template_is_self_contained():
    html = srv.WATCH_HTML_PATH.read_text(encoding="utf-8")
    assert "__WATCH_STATE__" in html
    assert ENDED_TEXT in html
    assert "View only" in html
    assert "Take control" in html
    assert "Release control" in html
    assert "Control enabled · " in html
    assert "One-time control code" in html
    assert "https://" not in html and "http://" not in html
    assert "cdn" not in html.lower()
    # Token wired into the RFB WS URL rather than relying on noVNC page query.
    assert "/websockify?token=" in html
    assert "/session/watch/status" in html
    assert "/session/watch/control" in html


# --- status endpoint ---------------------------------------------------------


def test_status_endpoint_scoped_to_token(watch_env):
    _live_token()
    _arm()
    assert ws.activate_control(TOKEN, CODE, now=BASE)["ok"] is True

    live = srv.route_get(
        "/session/watch/status?token=" + TOKEN, now=BASE
    )
    assert live.status == 200
    assert live.headers["Cache-Control"] == "no-store"
    assert live.headers["Referrer-Policy"] == "no-referrer"
    payload = _json(live)
    assert set(payload) == {"state", "viewonly", "control_expires_at"}
    assert payload["state"] == "live"
    assert payload["viewonly"] is False
    assert payload["control_expires_at"] == _iso(BASE + timedelta(seconds=300))

    for path in (
        "/session/watch/status?token=wrong",
        "/session/watch/status",
        "/session/watch/status?token=",
    ):
        ended = srv.route_get(path, now=BASE)
        assert ended.status == 200
        assert _json(ended) == {
            "state": "ended",
            "viewonly": True,
            "control_expires_at": None,
        }, path


# --- control endpoint --------------------------------------------------------


def test_control_post_activate_release(watch_env):
    _live_token()
    _arm()
    syncs: list[dict] = []
    resp = _post_control(
        {"token": TOKEN, "code": "abcd-2345"},
        sync=lambda **kw: syncs.append(kw),
    )
    assert resp.status == 200
    body = _json(resp)
    assert body["ok"] is True
    assert body["enabled"] is True
    assert body["viewonly"] is False
    assert body["control_expires_at"] == _iso(BASE + timedelta(seconds=300))
    assert len(syncs) == 1
    assert ws.control_active(now=BASE) is True

    # Status reflects active control; single-use code rejected again.
    assert _json(srv.route_get("/session/watch/status?token=" + TOKEN, now=BASE))[
        "viewonly"
    ] is False
    reuse = _post_control({"token": TOKEN, "code": CODE}, sync=lambda **kw: None)
    assert reuse.status == 409
    assert _json(reuse)["error"] == "no_control_code"

    released = _post_control(
        {"token": TOKEN, "release": True},
        sync=lambda **kw: syncs.append(kw),
    )
    assert released.status == 200
    assert _json(released)["ok"] is True
    assert _json(released)["viewonly"] is True
    assert len(syncs) == 2
    assert ws.control_active(now=BASE) is False

    # release_control via action alias works too (idempotent no-op now).
    action = _post_control({"token": TOKEN, "action": "release"})
    assert action.status == 200
    assert _json(action)["released"] is False


def test_control_post_invalid_token_and_body_validation(watch_env):
    _live_token()
    _arm()
    bad_token = _post_control({"token": "nope", "code": CODE}, sync=lambda **kw: None)
    assert bad_token.status == 403
    assert _json(bad_token) == {"ok": False, "error": "watch_ended", "state": "ended"}

    missing_token = _post_control({"code": CODE}, sync=lambda **kw: None)
    assert missing_token.status == 403
    assert _json(missing_token)["error"] == "watch_ended"

    no_code = _post_control({"token": TOKEN}, sync=lambda **kw: None)
    assert no_code.status == 400
    assert _json(no_code)["error"] == "code_required"

    empty_code = _post_control({"token": TOKEN, "code": "   "}, sync=lambda **kw: None)
    assert empty_code.status == 400
    assert _json(empty_code)["error"] == "code_required"

    bad_json = srv.route_post("/session/watch/control", b"{not json", now=BASE)
    assert bad_json.status == 400
    assert _json(bad_json)["error"] == "invalid_json"

    not_object = srv.route_post("/session/watch/control", b"[]", now=BASE)
    assert not_object.status == 400

    too_big = srv.route_post(
        "/session/watch/control", b"x" * (srv.MAX_POST_BYTES + 1), now=BASE
    )
    assert too_big.status == 413

    wrong_path = srv.route_post("/other", b"{}", now=BASE)
    assert wrong_path.status == 404

    get_control = srv.route_get("/session/watch/control", now=BASE)
    assert get_control.status == 405


def test_control_post_wrong_code_and_rate_limit(watch_env):
    _live_token()
    _arm()
    for i in range(5):
        resp = _post_control(
            {"token": TOKEN, "code": "ZZZZZZZZ"},
            now=BASE + timedelta(seconds=i * 0.1),
            sync=lambda **kw: None,
        )
        assert resp.status == 403
        body = _json(resp)
        assert body["error"] == "invalid_control_code"
        assert body["attempts_remaining"] == 4 - i
    locked = _post_control(
        {"token": TOKEN, "code": CODE},
        now=BASE + timedelta(seconds=1),
        sync=lambda **kw: None,
    )
    assert locked.status == 429
    body = _json(locked)
    assert body["error"] == "rate_limited"
    assert body["retry_after_sec"] >= 1
    assert ws.control_active(now=BASE + timedelta(seconds=1)) is False

    after = BASE + timedelta(seconds=ws.RATE_LIMIT_WINDOW_SEC + 2)
    ok = _post_control(
        {"token": TOKEN, "code": CODE}, now=after, sync=lambda **kw: None
    )
    assert ok.status == 200
    assert _json(ok)["ok"] is True


# --- reaper / connection tracker --------------------------------------------


def test_reaper_loop_closes_dead_connections(watch_env):
    real_now = ws.now_utc()
    ws.write_watch_token(
        "tok-live",
        ws.format_utc(real_now + timedelta(seconds=60)),
        now=real_now,
    )
    tracker = ws.ConnectionTracker()
    closed: list[str] = []
    tracker.add("tok-live", lambda: closed.append("live"))
    tracker.add("tok-old", lambda: closed.append("old"))

    class _StopAfterOne:
        def __init__(self):
            self._first = True

        def is_set(self):
            return not self._first

        def wait(self, timeout):
            self._first = False
            return True

    srv.reaper_loop(_StopAfterOne(), tracker, interval=0.01)  # type: ignore[arg-type]
    assert closed == ["old"]
    assert tracker.tokens() == ["tok-live"]
    assert ws.validate_token("tok-live") is True


def test_reaper_loop_closes_on_token_expiry(watch_env):
    expired = ws.now_utc() - timedelta(seconds=1)
    ws.write_watch_token("tok-expired", ws.format_utc(expired), now=expired)
    tracker = ws.ConnectionTracker()
    closed: list[str] = []
    tracker.add("tok-expired", lambda: closed.append("expired"))

    class _StopAfterOne:
        def __init__(self):
            self._first = True

        def is_set(self):
            return not self._first

        def wait(self, timeout):
            self._first = False
            return True

    srv.reaper_loop(_StopAfterOne(), tracker, interval=0.01)  # type: ignore[arg-type]
    assert closed == ["expired"]
    assert not watch_env.token.exists()


def test_redact_tokens_for_logs():
    line = "GET /websockify?token=secret-token&foo=1 HTTP/1.1"
    redacted = srv.redact_tokens(line)
    assert "secret-token" not in redacted
    assert "token=REDACTED" in redacted
    assert "foo=1" in redacted


# --- entrypoint / Dockerfile wiring -----------------------------------------


def test_entrypoint_runs_watch_server_and_viewonly_default():
    root = Path(__file__).resolve().parent.parent
    text = (root / "entrypoint.sh").read_text(encoding="utf-8")
    assert "watch_server.py" in text
    assert "/opt/venv/bin/python /opt/server/watch_server.py" in text
    assert "supervise_watch_server" in text
    assert "websockify --web" not in text
    assert "wait_for_port 5900" in text
    assert "-viewonly" in text
    assert "VNC_VIEWONLY" in text
    assert "x11vnc_should_viewonly" in text
    assert "x11vnc -display \"$DISPLAY\"" in text
    assert "-nopw -localhost" in text
    assert "control_active()" in text


def test_dockerfile_builds_watch_server_capable_venv():
    root = Path(__file__).resolve().parent.parent
    df = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY server /opt/server" in df
    assert "venv --system-site-packages /opt/venv" in df
    assert "websockify" in df
