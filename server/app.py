import base64
import os
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

import record as record_mod
import seat_state as seat_state_mod
import utility as utility_mod
import watch_state as watch_state_mod


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
    """Populate SEAT_WORK_DIR from SEAT_SEED_DIR (Compose bind) before first lease."""
    try:
        n = utility_mod.seed_seat_work()
        if n:
            print(f"seat work seeded {n} item(s) from {utility_mod.seat_seed_dir()}")
    except utility_mod.SeatWorkQuotaExceeded as e:
        print(f"seat work seed refused (quota): {e}")
    except OSError as e:
        print(f"seat work seed skipped: {e}")
    yield


app = FastAPI(lifespan=_lifespan)

# Per-seat worker control token (set by gateway on spawned k3s Jobs). When
# unset, worker routes behave exactly as before (self-host / Compose static
# inventory). GET /health stays tokenless for readiness probes.
SEAT_TOKEN_ENV = "APRON_SEAT_TOKEN"
SEAT_TOKEN_HEADER = "X-Apron-Seat-Token"
_SEAT_TOKEN_EXEMPT_PATHS = frozenset({"/health", "/ready"})


@app.middleware("http")
async def require_seat_token(request: Request, call_next):
    expected = os.environ.get(SEAT_TOKEN_ENV, "").strip()
    if not expected:
        return await call_next(request)
    if (
        request.method in ("GET", "HEAD")
        and request.url.path in _SEAT_TOKEN_EXEMPT_PATHS
    ):
        return await call_next(request)
    presented = request.headers.get(SEAT_TOKEN_HEADER)
    if not presented:
        return JSONResponse(
            status_code=401,
            content={
                "detail": {
                    "error": "seat_token_missing",
                    "message": f"{SEAT_TOKEN_HEADER} header required",
                }
            },
        )
    if not secrets.compare_digest(
        presented.encode("utf-8", "surrogateescape"),
        expected.encode("utf-8", "surrogateescape"),
    ):
        return JSONResponse(
            status_code=403,
            content={
                "detail": {
                    "error": "seat_token_invalid",
                    "message": "invalid worker control token",
                }
            },
        )
    return await call_next(request)


DISPLAY = os.environ.get("DISPLAY", ":1")
SCREENSHOT_PATH = "/tmp/screen.png"
START_FIREFOX = os.environ.get("START_FIREFOX", "/opt/start-firefox.sh")
FIREFOX_PROFILE = os.environ.get(
    "FIREFOX_PROFILE",
    "/home/agent/.mozilla/firefox/relay-agent",
)
PROFILE_NAME = "relay-agent"
# Bounded waits (tests monkeypatch these directly).
FIREFOX_START_WAIT_SEC = float(os.environ.get("SEAT_FIREFOX_START_WAIT_SEC", "20"))
FIREFOX_EXPORT_STOP_SEC = float(os.environ.get("SEAT_FIREFOX_EXPORT_STOP_SEC", "15"))
BEGIN_PENDING_WAIT_SEC = float(os.environ.get("SEAT_BEGIN_WAIT_SEC", "15"))

# Lazy-start coordination: while a begin / state import is pending, requests wait
# briefly instead of starting a blank Firefox over a pending restore.
_SEAT_OP_LOCK = threading.Lock()
_SEAT_STATE_COND = threading.Condition()
_SEAT_PENDING = False
_SEAT_RESTORE_PENDING = False


# Common model-guessed key names → xdotool keysyms (chords split on '+').
KEY_ALIASES = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "del": "Delete",
    "delete": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
}


def normalize_key_chord(chord: str) -> str:
    """Map common key-name aliases while preserving modifiers/chords."""
    parts = chord.split("+")
    normalized = [
        KEY_ALIASES.get(part.strip().lower(), part.strip()) if part.strip() else part
        for part in parts
    ]
    return "+".join(normalized)


def xdo(*args):
    subprocess.run(
        ["xdotool", *map(str, args)],
        check=True,
        env={**os.environ, "DISPLAY": DISPLAY},
    )


def _run(cmd: list[str], timeout: float = 5) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "DISPLAY": DISPLAY},
    )


def _port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


@app.get("/health")
def health():
    """Liveness for control API, X display, and VNC (noVNC downstream)."""
    # DISPLAY=:1 → socket /tmp/.X11-unix/X1 (no extra apt packages)
    display_num = DISPLAY.lstrip(":").split(".")[0]
    socket_path = f"/tmp/.X11-unix/X{display_num}"
    checks: dict[str, bool] = {
        "display_socket": os.path.exists(socket_path),
        # Websockify alone is not enough — clients fail with
        # "Failed to connect to downstream server" when :5900 is down (common after reboot).
        "vnc_rfb": _port_open(5900),
        "novnc_http": _port_open(6080),
    }

    try:
        r = _run(["xdotool", "getdisplaygeometry"])
        checks["xdotool"] = r.returncode == 0
        geometry = r.stdout.strip() if r.returncode == 0 else None
    except (FileNotFoundError, subprocess.TimeoutExpired):
        checks["xdotool"] = False
        geometry = None

    ok = all(checks.values())
    body = {
        "ok": ok,
        "status": "ok" if ok else "degraded",
        "display": DISPLAY,
        "checks": checks,
        "utility_tools": utility_mod.utilities_enabled(),
        "seat_work": utility_mod.seat_work_quota_snapshot(),
        "record_video": {"ffmpeg": record_mod.ffmpeg_available()},
        "watch_token_present": watch_state_mod.watch_token_present(),
    }
    if geometry:
        body["geometry"] = geometry
    if not ok:
        raise HTTPException(status_code=503, detail=body)
    return body


# Last screenshot geometry: (image_w, image_h, display_w, display_h).
# When a screenshot is downscaled, incoming click coordinates are in the
# returned image's pixel space and are mapped back to display pixels here.
_SCREENSHOT_GEOMETRY_LOCK = threading.Lock()
_LAST_SCREENSHOT_GEOMETRY: tuple[int, int, int, int] | None = None


def _set_screenshot_geometry(image_w: int, image_h: int, display_w: int, display_h: int) -> None:
    global _LAST_SCREENSHOT_GEOMETRY
    with _SCREENSHOT_GEOMETRY_LOCK:
        _LAST_SCREENSHOT_GEOMETRY = (image_w, image_h, display_w, display_h)


def _clear_screenshot_geometry() -> None:
    global _LAST_SCREENSHOT_GEOMETRY
    with _SCREENSHOT_GEOMETRY_LOCK:
        _LAST_SCREENSHOT_GEOMETRY = None


def _map_screenshot_coords(x: int, y: int) -> tuple[int, int]:
    with _SCREENSHOT_GEOMETRY_LOCK:
        geometry = _LAST_SCREENSHOT_GEOMETRY
    if geometry is None:
        return x, y
    image_w, image_h, display_w, display_h = geometry
    if image_w <= 0 or image_h <= 0 or (image_w == display_w and image_h == display_h):
        return x, y
    return (
        max(0, min(display_w - 1, round(x * display_w / image_w))),
        max(0, min(display_h - 1, round(y * display_h / image_h))),
    )


def _resize_png(raw: bytes, target_w: int, target_h: int) -> bytes:
    ffmpeg = record_mod.ffmpeg_bin()
    if not ffmpeg:
        raise HTTPException(status_code=500, detail="ffmpeg unavailable for screenshot downscale")
    with tempfile.TemporaryDirectory(prefix="apron-shot-") as tmp:
        src = Path(tmp) / "in.png"
        dst = Path(tmp) / "out.png"
        src.write_bytes(raw)
        r = _run(
            [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(src),
                "-vf",
                f"scale={target_w}:{target_h}:flags=lanczos",
                str(dst),
            ],
            timeout=15,
        )
        if r.returncode != 0 or not dst.exists():
            raise HTTPException(
                status_code=500,
                detail=r.stderr.strip() or "ffmpeg screenshot downscale failed",
            )
        return dst.read_bytes()


def _firefox_running() -> bool:
    """True when a live (non-zombie) Firefox process exists."""
    r = _run(["ps", "-eo", "stat=,comm="], timeout=5)
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "firefox-esr":
                if not parts[0].startswith("Z"):
                    return True
        return False
    r = _run(["pgrep", "-f", "firefox-esr"], timeout=5)
    return r.returncode == 0 and bool(r.stdout.strip())


def _live_firefox_pids() -> list[str]:
    r = _run(["ps", "-eo", "pid=,stat=,comm="], timeout=5)
    if r.returncode != 0:
        return []
    pids: list[str] = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if (
            len(parts) >= 3
            and parts[2] == "firefox-esr"
            and not parts[1].startswith("Z")
        ):
            pids.append(parts[0])
    return pids


def _close_firefox_windows() -> bool:
    """Ask visible Firefox windows to close (WM_DELETE) for a clean shutdown."""
    closed = False
    for pid in _live_firefox_pids():
        r = _run(
            ["xdotool", "search", "--onlyvisible", "--pid", pid], timeout=5
        )
        if r.returncode != 0:
            continue
        for wid in r.stdout.split():
            if _run(["xdotool", "windowclose", wid], timeout=5).returncode == 0:
                closed = True
    return closed


def _stop_firefox() -> None:
    _run(["pkill", "-TERM", "-f", "firefox-esr"], timeout=10)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not _firefox_running():
            return
        time.sleep(0.2)
    if _firefox_running():
        _run(["pkill", "-KILL", "-f", "firefox-esr"], timeout=10)
        time.sleep(0.3)


def _stop_firefox_graceful(timeout: float | None = None) -> None:
    """Close Firefox windows so it flushes sessionstore.jsonlz4 before export.

    SIGTERM is treated as a crash by Firefox (no sessionstore.jsonlz4 is written);
    a WM_DELETE window close shuts down cleanly. Fall back to TERM/KILL only if
    the window close does not stop the browser within the bound.
    """
    wait = FIREFOX_EXPORT_STOP_SEC if timeout is None else timeout
    if not _firefox_running():
        return
    if _close_firefox_windows():
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not _firefox_running():
                return
            time.sleep(0.2)
    _run(["pkill", "-TERM", "-f", "firefox-esr"], timeout=10)
    deadline = time.monotonic() + min(wait, 3.0)
    while time.monotonic() < deadline:
        if not _firefox_running():
            return
        time.sleep(0.2)
    if _firefox_running():
        _run(["pkill", "-KILL", "-f", "firefox-esr"], timeout=10)
        time.sleep(0.3)


def _set_seat_pending(pending: bool) -> None:
    global _SEAT_PENDING
    with _SEAT_STATE_COND:
        _SEAT_PENDING = pending
        _SEAT_STATE_COND.notify_all()


def _wait_for_pending_begin(timeout: float | None = None) -> None:
    """Wait briefly while a begin/state-import is pending (never race a restore)."""
    wait = BEGIN_PENDING_WAIT_SEC if timeout is None else timeout
    deadline = time.monotonic() + wait
    with _SEAT_STATE_COND:
        while _SEAT_PENDING:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            _SEAT_STATE_COND.wait(remaining)


def _launch_firefox(*, keep_session: bool) -> subprocess.Popen:
    env = {**os.environ, "DISPLAY": DISPLAY}
    if keep_session:
        env["FIREFOX_KEEP_SESSION"] = "1"
    else:
        env.pop("FIREFOX_KEEP_SESSION", None)
    return subprocess.Popen(
        [START_FIREFOX],
        env=env,
        start_new_session=True,
    )


def _wait_firefox_up() -> bool:
    deadline = time.monotonic() + FIREFOX_START_WAIT_SEC
    while time.monotonic() < deadline:
        if _firefox_running():
            return True
        time.sleep(0.2)
    return _firefox_running()


def _start_firefox_for_begin() -> bool:
    """Launch Firefox fresh or restored (caller holds _SEAT_OP_LOCK).

    Returns True when launched, False when already running (idempotent begin).
    """
    global _SEAT_RESTORE_PENDING
    with _SEAT_STATE_COND:
        restore = _SEAT_RESTORE_PENDING
    if _firefox_running():
        if not restore:
            _set_seat_pending(False)
            return False
        _stop_firefox()
    profile = Path(FIREFOX_PROFILE)
    if restore:
        seat_state_mod.write_user_js(profile, restore=True)
    else:
        _clear_sessionstore(profile)
    try:
        _launch_firefox(keep_session=restore)
    except FileNotFoundError as e:
        raise HTTPException(
            status_code=500,
            detail=f"{START_FIREFOX} not found",
        ) from e
    with _SEAT_STATE_COND:
        _SEAT_RESTORE_PENDING = False
    up = _wait_firefox_up()
    _set_seat_pending(False)
    if not up:
        raise HTTPException(
            status_code=503,
            detail=f"firefox did not start within {FIREFOX_START_WAIT_SEC:g}s",
        )
    return True


def ensure_firefox() -> None:
    """Safety net: early screenshot/action starts Firefox if nothing is pending."""
    if _firefox_running():
        return
    with _SEAT_OP_LOCK:
        if _firefox_running():
            return
        _set_seat_pending(True)
        try:
            _start_firefox_for_begin()
        finally:
            _set_seat_pending(False)

def _clear_sessionstore(profile: Path) -> None:
    """Idempotent wipe of crash/session restore artifacts."""
    if not profile.is_dir():
        return
    for name in ("sessionstore.jsonlz4", "recovery.jsonlz4", ".parentlock"):
        try:
            (profile / name).unlink(missing_ok=True)
        except OSError:
            pass
    backups = profile / "sessionstore-backups"
    if backups.exists():
        shutil.rmtree(backups, ignore_errors=True)


class ResetBody(BaseModel):
    """Gateway may send {hard: bool}; desktop always performs a Firefox wipe."""

    hard: bool = True


class BeginBody(BaseModel):
    """Gateway extends /session/begin with per-lease watch token fields."""

    vnc_token: str | None = None
    vnc_token_expires_at: str | None = None


class VncTokenBody(BaseModel):
    """POST /session/vnc-token: set/rotate or revoke the view token."""

    vnc_token: str | None = None
    vnc_token_expires_at: str | None = None
    revoke_token: str | None = None


class VncControlBody(BaseModel):
    """POST /session/vnc-control: arm a code hash or disable control."""

    enabled: bool
    vnc_control_code_hash: str | None = None
    vnc_control_code_expires_at: str | None = None
    vnc_control_until: str | None = None
    ttl_sec: int | None = None


def _sync_watch_x11vnc() -> None:
    """Best-effort x11vnc view-only sync; never fails the main request."""
    try:
        watch_state_mod.sync_x11vnc()
    except Exception as e:  # pragma: no cover - defensive around subprocess
        print(f"watch: x11vnc sync failed: {e}")


def _validate_watch_expiry(expires_at: str | None) -> None:
    if expires_at is None or expires_at == "":
        return
    if watch_state_mod.parse_utc(expires_at) is None:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_vnc_token_expires_at",
                "message": "vnc_token_expires_at must be ISO-8601 UTC",
            },
        )


@app.post("/session/vnc-token")
def session_vnc_token(body: VncTokenBody):
    """Gateway → worker: set/rotate the per-lease view token, or revoke it."""
    if "vnc_token" not in body.model_fields_set:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "vnc_token_required",
                "message": "vnc_token is required (null to revoke)",
            },
        )
    if body.vnc_token is None:
        result = watch_state_mod.revoke_watch_token(revoke_token=body.revoke_token)
        if not result.get("ignored"):
            _sync_watch_x11vnc()
        return {
            "ok": True,
            "watch_token_present": watch_state_mod.watch_token_present(),
            "ignored": bool(result.get("ignored")),
            "cleared": bool(result.get("cleared")),
            "control_cleared": bool(result.get("control_cleared")),
            "vnc_token_expires_at": None,
        }
    _validate_watch_expiry(body.vnc_token_expires_at)
    try:
        result = watch_state_mod.write_watch_token(
            body.vnc_token, body.vnc_token_expires_at
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_vnc_token", "message": str(e)},
        ) from e
    # Always reconcile x11vnc (no-op unless mode differs); covers crash/state
    # left interactive from a prior lease.
    _sync_watch_x11vnc()
    return {
        "ok": True,
        "watch_token_present": True,
        "ignored": False,
        "rotated": bool(result.get("rotated")),
        "first": bool(result.get("first")),
        "control_cleared": bool(result.get("control_cleared")),
        "vnc_token_expires_at": result.get("expires_at"),
    }


@app.post("/session/vnc-control")
def session_vnc_control(body: VncControlBody):
    """Gateway → worker: arm a hashed control code, or disable watch control."""
    if not body.enabled:
        result = watch_state_mod.disable_control()
        _sync_watch_x11vnc()
        return {
            "ok": True,
            "enabled": False,
            "code_armed": False,
            "viewonly": result["viewonly"],
            "control_expires_at": None,
        }
    if not body.vnc_control_code_hash:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "vnc_control_code_hash_required",
                "message": "enabled=true requires vnc_control_code_hash",
            },
        )
    if not body.vnc_control_code_expires_at:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "vnc_control_code_expires_at_required",
                "message": "enabled=true requires vnc_control_code_expires_at",
            },
        )
    try:
        result = watch_state_mod.arm_control(
            body.vnc_control_code_hash,
            body.vnc_control_code_expires_at,
            control_until=body.vnc_control_until,
            ttl_sec=body.ttl_sec,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_vnc_control", "message": str(e)},
        ) from e
    # Arming disables any prior active control → revert x11vnc if needed.
    _sync_watch_x11vnc()
    return {
        "ok": True,
        "enabled": True,
        "code_armed": True,
        "viewonly": result["viewonly"],
        "control_expires_at": result["control_expires_at"],
        "code_expires_at": result["code_expires_at"],
        "control_until": result["control_until"],
        "ttl_sec": result["ttl_sec"],
    }


@app.post("/session/reset")
def session_reset(_body: ResetBody = ResetBody()):
    """Recycle the browser session without restarting the whole container.

    Leaves Firefox stopped: the next fresh claim's /session/begin starts it
    (fresh or restored from imported state). Clearing the watch token/control
    state also makes the watch server drop any active watcher connections.
    """
    global _SEAT_RESTORE_PENDING
    # Recycle/sweep path: revoke watch token + armed/active control.
    watch_state_mod.clear_watch_token()
    _sync_watch_x11vnc()
    # Drop any in-flight screen capture + temp MP4s before the wipe.
    record_mod.wipe_recordings()
    _clear_screenshot_geometry()
    with _SEAT_OP_LOCK:
        _stop_firefox()
        profile = Path(FIREFOX_PROFILE)
        if _body.hard:
            # Hard recycle: wipe the whole Firefox profile (cookies, history,
            # localStorage, ...) and restore the bundled user.js so state does
            # not leak across leases on the same worker.
            seat_state_mod.reset_profile(profile)
        else:
            _clear_sessionstore(profile)
            # Drop any restore user.js so the next begin uses bundled prefs.
            seat_state_mod.write_user_js(profile, restore=False)
        with _SEAT_STATE_COND:
            _SEAT_RESTORE_PENDING = False
        _set_seat_pending(False)
    # Drop seat work dir (utility I/O) on hard wipe.
    if _body.hard:
        try:
            utility_mod.clear_seat_work()
        except utility_mod.SeatWorkQuotaExceeded as e:
            raise HTTPException(
                status_code=413,
                detail={
                    "error": "seat_work_quota_exceeded",
                    "message": str(e),
                    "used_bytes": e.used,
                    "max_bytes": e.limit,
                },
            ) from e
        except OSError:
            pass
    return {"ok": True, "reset": "firefox", "profile": PROFILE_NAME, "hard": True}


@app.post("/session/begin")
def session_begin(body: BeginBody | None = None):
    """Idempotently start Firefox for a fresh lease (fresh or restored profile).

    The gateway also sends the per-lease watch token here (optional; `{}` for
    phone/legacy) so a fresh lease's watch link works even if the async prepare
    races the synchronous token push.
    """
    if body is not None and body.vnc_token is not None:
        _validate_watch_expiry(body.vnc_token_expires_at)
        try:
            watch_state_mod.write_watch_token(
                body.vnc_token, body.vnc_token_expires_at
            )
        except ValueError as e:
            raise HTTPException(
                status_code=400,
                detail={"error": "invalid_vnc_token", "message": str(e)},
            ) from e
        _sync_watch_x11vnc()
    with _SEAT_OP_LOCK:
        with _SEAT_STATE_COND:
            restore = _SEAT_RESTORE_PENDING
        _set_seat_pending(True)
        try:
            started = _start_firefox_for_begin()
        except Exception:
            _set_seat_pending(False)
            raise
        return {
            "ok": True,
            "started": started,
            "restored": restore if started else False,
            "profile": PROFILE_NAME,
        }


class StateImportBody(BaseModel):
    """Gateway → worker: base64 tar of a Firefox profile snapshot."""

    tar_b64: str


@app.post("/session/state/export")
def session_state_export():
    """Gracefully stop Firefox, tar the profile (caches excluded), stay stopped."""
    global _SEAT_RESTORE_PENDING
    with _SEAT_OP_LOCK:
        _set_seat_pending(True)
        try:
            _stop_firefox_graceful()
            try:
                bundle = seat_state_mod.export_profile(Path(FIREFOX_PROFILE))
            except seat_state_mod.SeatStateTooLarge as e:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "error": "seat_state_too_large",
                        "message": str(e),
                        "size": e.size,
                        "max_bytes": e.limit,
                    },
                ) from e
            with _SEAT_STATE_COND:
                _SEAT_RESTORE_PENDING = False
            return {"ok": True, **bundle}
        finally:
            _set_seat_pending(False)


@app.post("/session/state/import")
def session_state_import(body: StateImportBody):
    """Atomically replace the profile from a snapshot; next begin restores it."""
    global _SEAT_RESTORE_PENDING
    with _SEAT_OP_LOCK:
        if _firefox_running():
            _stop_firefox()
        _set_seat_pending(True)
        try:
            result = seat_state_mod.import_profile(
                Path(FIREFOX_PROFILE), body.tar_b64
            )
        except seat_state_mod.SeatStateTooLarge as e:
            _set_seat_pending(False)
            raise HTTPException(
                status_code=413,
                detail={
                    "error": "seat_state_too_large",
                    "message": str(e),
                    "size": e.size,
                    "max_bytes": e.limit,
                },
            ) from e
        except seat_state_mod.SeatStateInvalid as e:
            _set_seat_pending(False)
            raise HTTPException(
                status_code=400,
                detail={"error": "seat_state_invalid", "message": str(e)},
            ) from e
        except Exception:
            _set_seat_pending(False)
            raise
        with _SEAT_STATE_COND:
            _SEAT_RESTORE_PENDING = True
            # Keep _SEAT_PENDING high until /session/begin consumes the restore.
        return {"ok": True, "profile": PROFILE_NAME, **result}


class RecordStartBody(BaseModel):
    """Internal gateway→worker capture start; caps default to env/constants."""

    fps: int | None = Field(default=None, ge=1, le=30)
    max_sec: float | None = Field(default=None, gt=0)
    max_bytes: int | None = Field(default=None, ge=1)


@app.post("/session/record/start")
def session_record_start(body: RecordStartBody = RecordStartBody()):
    """Start ffmpeg x11grab on the seat display (internal; gateway only)."""
    _wait_for_pending_begin()
    ensure_firefox()
    try:
        return record_mod.start_recording(
            fps=body.fps, max_sec=body.max_sec, max_bytes=body.max_bytes
        )
    except record_mod.RecordingBusy as e:
        raise HTTPException(
            status_code=409,
            detail={"error": str(e), "code": "recording_busy"},
        ) from e
    except record_mod.FfmpegUnavailable as e:
        raise HTTPException(
            status_code=503,
            detail={"error": str(e), "code": "ffmpeg_unavailable"},
        ) from e
    except record_mod.RecordingStartFailed as e:
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "code": "recording_start_failed"},
        ) from e


@app.post("/session/record/stop")
def session_record_stop():
    """Stop the active capture (SIGINT → finalized MP4) and return its stats."""
    try:
        return record_mod.stop_recording()
    except record_mod.NotRecording as e:
        raise HTTPException(
            status_code=409,
            detail={"error": str(e), "code": "not_recording"},
        ) from e


@app.get("/session/record/{recording_id}")
def session_record_get(recording_id: str):
    """Stream a finalized MP4 so the gateway can pull it before the wipe."""
    try:
        path = record_mod.finalized_path(recording_id)
    except record_mod.RecordingStillActive as e:
        raise HTTPException(
            status_code=409,
            detail={"error": str(e), "code": "recording_active"},
        ) from e
    if path is None:
        raise HTTPException(status_code=404, detail="recording not found")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"{recording_id}.mp4",
    )


@app.post("/session/record/discard")
def session_record_discard():
    """Stop if running and delete the temp recording file(s)."""
    return record_mod.discard_recording()


def _png_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Width/height from a PNG IHDR header (None when not a valid PNG)."""
    if len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    width, height = struct.unpack(">II", raw[16:24])
    return int(width), int(height)


@app.get("/screenshot")
def screenshot(
    max_width: int | None = Query(default=None, ge=1, le=8192),
    scale: float | None = Query(default=None, gt=0, le=1),
):
    _wait_for_pending_begin()
    ensure_firefox()
    r = _run(["scrot", "-o", SCREENSHOT_PATH], timeout=15)
    if r.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=r.stderr.strip() or "scrot failed",
        )
    with open(SCREENSHOT_PATH, "rb") as f:
        raw = f.read()
    dims = _png_dimensions(raw)
    if dims is not None:
        display_w, display_h = dims
        target_w = display_w
        if scale is not None:
            target_w = int(round(display_w * scale))
        if max_width is not None:
            target_w = min(target_w, max_width)
        target_w = max(1, min(display_w, target_w))
        if target_w < display_w:
            target_h = max(1, int(round(display_h * target_w / display_w)))
            raw = _resize_png(raw, target_w, target_h)
            dims = _png_dimensions(raw) or (target_w, target_h)
        image_w, image_h = dims
        # Coordinates sent to /action are in the returned image's pixel space;
        # map them back to the X display (1:1 when not downscaled).
        _set_screenshot_geometry(image_w, image_h, display_w, display_h)
        body: dict[str, Any] = {
            "image": base64.b64encode(raw).decode(),
            "width": image_w,
            "height": image_h,
            "display_width": display_w,
            "display_height": display_h,
        }
        return body
    return {"image": base64.b64encode(raw).decode()}


MAX_SETTLE_MS = 5000


class Action(BaseModel):
    type: str
    x: int | None = None
    y: int | None = None
    text: str | None = None
    direction: str = "down"
    amount: int = 3
    settle_ms: int | None = None


def _clamp_settle(value: int | None) -> int:
    if value is None:
        return 0
    return max(0, min(int(value), MAX_SETTLE_MS))


@app.post("/action")
def action(a: Action):
    _wait_for_pending_begin()
    ensure_firefox()
    if a.type in ("click", "double_click", "right_click", "move"):
        if a.x is not None and a.y is not None:
            mx, my = _map_screenshot_coords(a.x, a.y)
            xdo("mousemove", mx, my)
        else:
            xdo("mousemove", a.x, a.y)
    if a.type == "click":
        xdo("click", 1)
    elif a.type == "double_click":
        xdo("click", "--repeat", 2, 1)
    elif a.type == "right_click":
        xdo("click", 3)
    elif a.type == "type":
        xdo("type", "--delay", 20, a.text)
    elif a.type == "key":
        if not a.text:
            raise HTTPException(status_code=400, detail="key action requires text")
        xdo("key", normalize_key_chord(a.text))
    elif a.type == "scroll":
        xdo("click", "--repeat", a.amount, 5 if a.direction == "down" else 4)
    elif a.type == "open_url":
        if not a.text or not a.text.strip():
            raise HTTPException(status_code=400, detail="open_url requires text (url)")
        xdo("key", "ctrl+l")
        xdo("type", "--delay", 20, a.text.strip())
        xdo("key", "Return")
    else:
        raise HTTPException(status_code=400, detail=f"unknown action type: {a.type}")
    settle = _clamp_settle(a.settle_ms)
    if settle:
        time.sleep(settle / 1000.0)
    return {"ok": True}


class UtilityBody(BaseModel):
    op: str
    query: str | None = None
    tool: str | None = None
    argv: list[str] | None = None
    args: dict[str, Any] | None = Field(default=None)


class WorkImportBody(BaseModel):
    files: list[dict[str, Any]] = Field(default_factory=list)
    replace: bool = True


@app.get("/work")
def work_status():
    """Seat work dir listing + quota (always available; not gated on UTILITY_TOOLS)."""
    return {
        "ok": True,
        "files": utility_mod.list_seat_work_files(),
        "seat_work": utility_mod.seat_work_quota_snapshot(),
    }


@app.get("/work/export")
def work_export():
    """Bundle SEAT_WORK_DIR files as base64 for gateway workspace export."""
    return utility_mod.export_seat_work_bundle()


@app.post("/work/import")
def work_import(body: WorkImportBody):
    """Write a file bundle into SEAT_WORK_DIR (replace wipes first, no seed)."""
    try:
        return utility_mod.import_seat_work_bundle(
            body.files, replace=body.replace
        )
    except utility_mod.SeatWorkQuotaExceeded as e:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "seat_work_quota_exceeded",
                "message": str(e),
                "used_bytes": e.used,
                "max_bytes": e.limit,
            },
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/utility")
def utility(body: UtilityBody):
    """Kimoyo-shaped seat utilities (search / describe / run). Opt-in via UTILITY_TOOLS=1."""
    if not utility_mod.utilities_enabled():
        raise HTTPException(status_code=404, detail="utilities disabled")
    try:
        return utility_mod.handle_utility(
            op=body.op,
            query=body.query,
            tool=body.tool,
            argv=body.argv,
            args=body.args,
        )
    except PermissionError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except utility_mod.SeatWorkQuotaExceeded as e:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "seat_work_quota_exceeded",
                "message": str(e),
                "used_bytes": e.used,
                "max_bytes": e.limit,
            },
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except TimeoutError as e:
        raise HTTPException(status_code=504, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
