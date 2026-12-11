import base64
import os
import shutil
import socket
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

import utility as utility_mod


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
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

DISPLAY = os.environ.get("DISPLAY", ":1")
START_FIREFOX = os.environ.get("START_FIREFOX", "/opt/start-firefox.sh")
FIREFOX_PROFILE = os.environ.get(
    "FIREFOX_PROFILE",
    "/home/agent/.mozilla/firefox/relay-agent",
)
PROFILE_NAME = "relay-agent"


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
    }
    if geometry:
        body["geometry"] = geometry
    if not ok:
        raise HTTPException(status_code=503, detail=body)
    return body


def _firefox_running() -> bool:
    r = _run(["pgrep", "-f", "firefox-esr"], timeout=5)
    return r.returncode == 0 and bool(r.stdout.strip())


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


@app.post("/session/reset")
def session_reset(_body: ResetBody = ResetBody()):
    """Recycle the browser session without restarting the whole container."""
    _stop_firefox()
    profile = Path(FIREFOX_PROFILE)
    _clear_sessionstore(profile)
    try:
        subprocess.Popen(
            [START_FIREFOX],
            env={**os.environ, "DISPLAY": DISPLAY},
            start_new_session=True,
        )
    except FileNotFoundError as e:
        raise HTTPException(
            status_code=500,
            detail=f"{START_FIREFOX} not found",
        ) from e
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
    # Brief settle so the first screenshot/action is not mid-startup.
    time.sleep(1.5)
    return {"ok": True, "reset": "firefox", "profile": PROFILE_NAME, "hard": True}



@app.get("/screenshot")
def screenshot():
    r = _run(["scrot", "-o", "/tmp/screen.png"], timeout=15)
    if r.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=r.stderr.strip() or "scrot failed",
        )
    with open("/tmp/screen.png", "rb") as f:
        return {"image": base64.b64encode(f.read()).decode()}


class Action(BaseModel):
    type: str
    x: int | None = None
    y: int | None = None
    text: str | None = None
    direction: str = "down"
    amount: int = 3


@app.post("/action")
def action(a: Action):
    if a.type in ("click", "double_click", "right_click", "move"):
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
        xdo("key", a.text)
    elif a.type == "scroll":
        xdo("click", "--repeat", a.amount, 5 if a.direction == "down" else 4)
    else:
        raise HTTPException(status_code=400, detail=f"unknown action type: {a.type}")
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
