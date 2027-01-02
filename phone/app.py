"""Phone worker — ADB control plane mirroring desktop worker endpoints."""

from __future__ import annotations

import base64
import logging
import os
import secrets
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, model_validator

import adbutil
import uia

logger = logging.getLogger("computer.phone")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(
    title="Computer Phone Worker",
    version="0.1.0",
    description=(
        "Android seat via ADB: screenshot / observe (UIAutomator) / action / "
        "soft reset / hard recycle."
    ),
)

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


def _pkg_list(env_name: str) -> list[str]:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return []
    return [p.strip() for p in raw.split(",") if p.strip()]


def _force_stop_packages() -> list[str]:
    return _pkg_list("RESET_FORCE_STOP_PACKAGES")


def _clear_packages() -> list[str]:
    # Fall back to force-stop list so recycle is never a silent no-op when only one list is set.
    cleared = _pkg_list("RECYCLE_CLEAR_PACKAGES")
    return cleared or _force_stop_packages()


class BindBody(BaseModel):
    """Bind this seat to a device visible to the worker's adb."""

    serial: str | None = None
    connect: str | None = None  # optional wireless / cloud host:port (adb connect)
    unlock: str | None = None  # optional vendor unlock after connect (e.g. Phone Harness)


class PairBody(BaseModel):
    """Wireless debugging pair (adb pair) using this worker's mounted ~/.android keys."""

    connect: str  # pairing host:port from the phone UI
    code: str  # 6-digit pairing code


@app.get("/devices")
def list_devices():
    """All transports adb currently sees (for Desk bind UI)."""
    try:
        found = adbutil.devices()
    except adbutil.AdbError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return {
        "ok": True,
        "bound_serial": adbutil.get_bound_serial(),
        "devices": found,
    }


@app.get("/device")
def device_status():
    """Current bind + selected device (if ready)."""
    try:
        found = adbutil.devices()
    except adbutil.AdbError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    selected = adbutil.selected_device()
    return {
        "ok": True,
        "bound_serial": adbutil.get_bound_serial(),
        "adb_serial_env": os.environ.get("ADB_SERIAL", "").strip() or None,
        "selected": selected,
        "devices": found,
    }


@app.post("/device/pair")
def device_pair(body: PairBody):
    """Wireless debugging pair — run before /device/bind when this host's keys are new.

    Body.connect is the ephemeral pairing IP:port; body.code is the 6-digit code.
    Does not select/bind a device; call /device/bind with the main connect port after.
    """
    connect = (body.connect or "").strip()
    code = (body.code or "").strip()
    if not connect or not code:
        raise HTTPException(status_code=400, detail="connect and code required")
    try:
        pair_out = adbutil.adb_pair(connect, code)
    except adbutil.AdbError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return {
        "ok": True,
        "connect": connect,
        "pair_result": pair_out,
        "hint": "paired — POST /device/bind with Wireless debugging IP & port (not the pairing port)",
    }


@app.post("/device/bind")
def device_bind(body: BindBody):
    """Runtime bind: optional adb connect (+ unlock), then select serial for actions.

    Physical: human Allow once (USB/wireless). Cloud providers (e.g. Phone Harness)
    pass unlock after connect — no host RSA prompt.
    """
    serial = (body.serial or "").strip() or None
    connect = (body.connect or "").strip() or None
    unlock = (body.unlock or "").strip() or None
    if not serial and not connect:
        raise HTTPException(status_code=400, detail="serial and/or connect required")

    connect_out = None
    unlock_out = None
    try:
        if connect:
            connect_out = adbutil.adb_connect(connect)
            if not serial:
                # Common wireless / cloud form: serial == connect target (host:port).
                serial = connect
        bound = adbutil.set_bound_serial(serial)
        if unlock:
            if not bound:
                raise adbutil.AdbError("unlock requires a bound serial")
            unlock_out = adbutil.adb_unlock(bound, unlock)
        selected = adbutil.selected_device()
    except adbutil.AdbError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e

    ready = bool(selected and selected.get("state") == "device")
    hint = None
    if not ready:
        hint = (
            "device not in 'device' state — authorize USB/wireless Allow on the phone, "
            "or retry unlock for cloud ADB / POST /device/pair first"
        )
    elif unlock and unlock_out and "unlocked" not in unlock_out.lower():
        # Connected but unlock output unexpected — still report result.
        hint = f"unlock returned: {unlock_out}"

    return {
        "ok": ready,
        "bound_serial": bound,
        "connect": connect,
        "connect_result": connect_out,
        "unlock": bool(unlock),
        "unlock_result": unlock_out,
        "selected": selected,
        "devices": adbutil.devices(),
        "hint": hint,
    }


@app.post("/device/unbind")
def device_unbind():
    """Clear runtime bind; fall back to ADB_SERIAL env (if set)."""
    bound = adbutil.set_bound_serial(None)
    return {
        "ok": True,
        "bound_serial": bound,
        "adb_serial_env": os.environ.get("ADB_SERIAL", "").strip() or None,
        "selected": adbutil.selected_device(),
        "devices": adbutil.devices(),
    }


@app.get("/health")
def health():
    """adbd + selected device; optional scrcpy-web URL is inventory-side (HITL)."""
    checks: dict[str, bool] = {}
    detail: dict = {"ok": False, "kind": "phone", "checks": checks}

    try:
        found = adbutil.devices()
        checks["adb"] = True
        detail["devices"] = found
    except adbutil.AdbError as e:
        checks["adb"] = False
        detail["error"] = str(e)
        raise HTTPException(status_code=503, detail=detail) from e

    selected = adbutil.selected_device()
    serial_env = os.environ.get("ADB_SERIAL", "").strip() or None
    detail["adb_serial_env"] = serial_env
    detail["bound_serial"] = adbutil.get_bound_serial()
    # Cloud seats: healthy with adb only until gateway binds after lease.
    allow_empty = os.environ.get("ALLOW_EMPTY_DEVICE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    detail["allow_empty_device"] = allow_empty

    if not selected:
        checks["device"] = False
        if allow_empty:
            checks["adb"] = True
            detail["ok"] = True
            detail["hint"] = "no device yet — waiting for gateway cloud bind"
            return detail
        detail["error"] = "no device in 'device' state" + (
            f" matching ADB_SERIAL={serial_env}" if serial_env else ""
        )
        raise HTTPException(status_code=503, detail=detail)

    if selected.get("state") == "ambiguous":
        checks["device"] = False
        detail["error"] = "multiple devices connected; set ADB_SERIAL"
        detail["selected"] = selected
        raise HTTPException(status_code=503, detail=detail)

    if selected.get("state") != "device":
        checks["device"] = False
        detail["selected"] = selected
        detail["error"] = f"device state is {selected.get('state')!r}, want 'device'"
        raise HTTPException(status_code=503, detail=detail)

    checks["device"] = True
    detail["selected"] = selected
    size = adbutil.wm_size()
    if size:
        detail["geometry"] = {"width": size[0], "height": size[1]}
        checks["wm_size"] = True
    else:
        checks["wm_size"] = False

    # HITL is scrcpy-web URL in gateway inventory; optional probe only.
    hitl = os.environ.get("SCRCPY_WEB_URL", "").strip()
    if hitl:
        detail["scrcpy_web_url"] = hitl

    detail["ok"] = checks.get("adb") and checks.get("device")
    detail["status"] = "ok" if detail["ok"] else "degraded"
    if not detail["ok"]:
        raise HTTPException(status_code=503, detail=detail)
    return detail


@app.get("/screenshot")
def screenshot():
    try:
        png = adbutil.screencap_png()
    except adbutil.AdbError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    return {"image": base64.b64encode(png).decode()}


@app.get("/observe")
def observe(max_elements: int = 200):
    """Screenshot + trimmed UIAutomator tree (text, content-desc, bounds, ref)."""
    max_elements = max(1, min(500, max_elements))
    try:
        png = adbutil.screencap_png()
        elements = uia.observe_elements(max_elements=max_elements)
        size = adbutil.wm_size()
    except adbutil.AdbError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    body: dict = {
        "ok": True,
        "image": base64.b64encode(png).decode(),
        "elements": elements,
        "element_count": len(elements),
    }
    if size:
        body["geometry"] = {"width": size[0], "height": size[1]}
    return body


class Action(BaseModel):
    type: str
    x: int | None = None
    y: int | None = None
    x1: int | None = None
    y1: int | None = None
    x2: int | None = None
    y2: int | None = None
    text: str | None = None
    direction: str = "down"
    amount: int = 3
    duration_ms: int | None = None
    settle_ms: int | None = None
    package: str | None = None
    uri: str | None = None
    ref: str | None = None


def _resolve_xy(a: Action) -> tuple[int, int]:
    if a.ref:
        el = uia.find_element_by_ref(a.ref)
        if not el:
            raise HTTPException(status_code=404, detail=f"ref not found in current tree: {a.ref}")
        c = el["center"]
        return int(c["x"]), int(c["y"])
    if a.x is None or a.y is None:
        raise HTTPException(status_code=400, detail="requires x,y or ref")
    return a.x, a.y


@app.post("/action")
def action(a: Action):
    try:
        if a.type in ("click", "tap"):
            x, y = _resolve_xy(a)
            adbutil.tap(x, y)
        elif a.type == "double_click":
            x, y = _resolve_xy(a)
            adbutil.tap(x, y)
            adbutil.tap(x, y)
        elif a.type == "long_press":
            x, y = _resolve_xy(a)
            adbutil.long_press(x, y, a.duration_ms or 800)
        elif a.type == "swipe":
            if None in (a.x1, a.y1, a.x2, a.y2):
                raise HTTPException(status_code=400, detail="swipe requires x1,y1,x2,y2")
            adbutil.swipe(a.x1, a.y1, a.x2, a.y2, a.duration_ms or 300)  # type: ignore[arg-type]
        elif a.type == "scroll":
            # Approximate desktop scroll with a vertical swipe around mid-screen.
            size = adbutil.wm_size() or (1080, 2400)
            w, h = size
            cx = a.x if a.x is not None else w // 2
            cy = a.y if a.y is not None else h // 2
            delta = max(80, min(h // 3, 200 * max(1, a.amount)))
            if a.direction == "up":
                adbutil.swipe(cx, cy, cx, min(h - 1, cy + delta), a.duration_ms or 300)
            else:
                adbutil.swipe(cx, cy, cx, max(0, cy - delta), a.duration_ms or 300)
        elif a.type == "type":
            if a.text is None:
                raise HTTPException(status_code=400, detail="type requires text")
            adbutil.type_text(a.text)
        elif a.type == "key":
            if not a.text:
                raise HTTPException(status_code=400, detail="key requires text (e.g. back, home)")
            adbutil.keyevent(a.text)
        elif a.type == "launch":
            if not a.package and not a.uri:
                raise HTTPException(status_code=400, detail="launch requires package or uri")
            adbutil.launch(package=a.package, uri=a.uri)
        elif a.type == "move":
            # No hover on phone; accept as no-op for shared agent loops.
            pass
        elif a.type == "right_click":
            if a.x is None or a.y is None:
                raise HTTPException(status_code=400, detail="right_click requires x,y")
            adbutil.long_press(a.x, a.y, a.duration_ms or 800)
        else:
            raise HTTPException(status_code=400, detail=f"unknown action type: {a.type}")
    except adbutil.AdbError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    if a.settle_ms:
        import time as _time

        _time.sleep(max(0, min(int(a.settle_ms), 5000)) / 1000.0)
    return {"ok": True, "type": a.type}


class ResetBody(BaseModel):
    hard: bool = False
    mode: Literal["soft", "hard"] | None = None

    @model_validator(mode="after")
    def _resolve_mode(self) -> ResetBody:
        if self.mode == "hard":
            self.hard = True
        elif self.mode == "soft":
            self.hard = False
        return self


@app.post("/session/reset")
def session_reset(body: ResetBody = ResetBody()):
    """Soft (default): force-stop packages. Hard: pm clear (recycle / idle wipe)."""
    try:
        if body.hard:
            pkgs = _clear_packages()
            if not pkgs:
                logger.warning("hard reset with empty RECYCLE_CLEAR_PACKAGES / RESET_FORCE_STOP_PACKAGES")
            cleared = adbutil.pm_clear(pkgs) if pkgs else []
            return {"ok": True, "reset": "hard", "cleared": cleared}
        pkgs = _force_stop_packages()
        stopped = adbutil.force_stop(pkgs) if pkgs else []
        return {"ok": True, "reset": "soft", "force_stopped": stopped}
    except adbutil.AdbError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/session/recycle")
def session_recycle():
    """Explicit hard wipe — same as POST /session/reset with hard=true."""
    return session_reset(ResetBody(hard=True))
