"""Worker-side screen recording bridge — seat video lifecycle helpers.

Thin I/O helper for gateway/app.py: start capture on lease, stop + pull the MP4
on park/recycle/sweep, discard temp files. Worker :8000 stays internal.
Failures raise SeatVideoError so callers can stay non-fatal (video is optional).
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from seat_auth import seat_token_headers

logger = logging.getLogger("computer.gateway.seat_video")

DEFAULT_FPS = 10
DEFAULT_MAX_SEC = 600
DEFAULT_MAX_BYTES = 268_435_456  # 256 MiB
MIN_FPS = 1
MAX_FPS = 30

_START_TIMEOUT = 10.0
_STOP_TIMEOUT = 10.0
_PULL_TIMEOUT = 120.0
_DISCARD_TIMEOUT = 10.0


class SeatVideoError(Exception):
    """Worker recording failure (non-fatal to the lease)."""

    def __init__(self, message: str, *, code: str = "video_error") -> None:
        super().__init__(message)
        self.code = code


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
    raw = (os.environ.get(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def record_video_fps() -> int:
    """RECORD_VIDEO_FPS (default 10, clamped 1..30)."""
    return _env_int("RECORD_VIDEO_FPS", DEFAULT_FPS, minimum=MIN_FPS, maximum=MAX_FPS)


def record_video_max_sec() -> int:
    """RECORD_VIDEO_MAX_SEC (default 600)."""
    return _env_int("RECORD_VIDEO_MAX_SEC", DEFAULT_MAX_SEC)


def record_video_max_bytes() -> int:
    """RECORD_VIDEO_MAX_BYTES (default 256 MiB)."""
    return _env_int("RECORD_VIDEO_MAX_BYTES", DEFAULT_MAX_BYTES)


def _detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return resp.text.strip()[:300]
    if isinstance(data, dict):
        detail = data.get("detail")
        if isinstance(detail, dict):
            return str(detail.get("error") or detail)[:300]
        if detail is not None:
            return str(detail)[:300]
        return str(data)[:300]
    return str(data)[:300]


def _error_code(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return "video_error"
    if isinstance(data, dict) and isinstance(data.get("detail"), dict):
        code = data["detail"].get("code")
        if isinstance(code, str) and code:
            return code
    return "video_error"


def start_on_worker(
    worker_base_url: str,
    *,
    fps: int | None = None,
    max_sec: int | None = None,
    max_bytes: int | None = None,
    seat_token: str | None = None,
) -> dict[str, Any]:
    """POST /session/record/start on the worker; returns {recording_id, fps}."""
    base = worker_base_url.rstrip("/")
    headers = seat_token_headers(seat_token)
    body = {
        "fps": int(fps if fps is not None else record_video_fps()),
        "max_sec": int(max_sec if max_sec is not None else record_video_max_sec()),
        "max_bytes": int(
            max_bytes if max_bytes is not None else record_video_max_bytes()
        ),
    }
    try:
        with httpx.Client(timeout=_START_TIMEOUT) as client:
            r = client.post(
                f"{base}/session/record/start", json=body, headers=headers
            )
    except httpx.HTTPError as e:
        raise SeatVideoError(
            f"worker record start unreachable: {e}", code="worker_unreachable"
        ) from e
    if r.status_code >= 400:
        raise SeatVideoError(
            f"worker record start failed ({r.status_code}): {_detail(r)}",
            code=_error_code(r),
        )
    try:
        data = r.json()
    except ValueError as e:
        raise SeatVideoError("worker record start returned invalid JSON") from e
    rid = data.get("recording_id") if isinstance(data, dict) else None
    if not isinstance(rid, str) or not rid.strip():
        raise SeatVideoError("worker record start missing recording_id")
    return {
        "recording_id": rid.strip(),
        "fps": int(data.get("fps") or body["fps"]),
    }


def stop_and_pull(
    worker_base_url: str,
    *,
    recording_id: str | None = None,
    seat_token: str | None = None,
) -> dict[str, Any]:
    """POST /session/record/stop then GET /session/record/{id} (raw MP4 bytes)."""
    base = worker_base_url.rstrip("/")
    headers = seat_token_headers(seat_token)
    try:
        with httpx.Client(timeout=_STOP_TIMEOUT) as client:
            r = client.post(
                f"{base}/session/record/stop", json={}, headers=headers
            )
    except httpx.HTTPError as e:
        raise SeatVideoError(
            f"worker record stop unreachable: {e}", code="worker_unreachable"
        ) from e
    if r.status_code >= 400:
        raise SeatVideoError(
            f"worker record stop failed ({r.status_code}): {_detail(r)}",
            code=_error_code(r),
        )
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    rid = str(data.get("recording_id") or recording_id or "").strip()
    if not rid:
        raise SeatVideoError("worker record stop missing recording_id")
    reported_bytes = data.get("bytes")
    if isinstance(reported_bytes, int) and reported_bytes <= 0:
        err = data.get("error")
        raise SeatVideoError(
            str(err) if err else "worker recording produced no bytes",
            code="empty_recording",
        )
    try:
        with httpx.Client(timeout=_PULL_TIMEOUT) as client:
            got = client.get(f"{base}/session/record/{rid}", headers=headers)
    except httpx.HTTPError as e:
        raise SeatVideoError(
            f"worker video pull unreachable: {e}", code="worker_unreachable"
        ) from e
    if got.status_code != 200:
        raise SeatVideoError(
            f"worker video pull failed ({got.status_code}): {_detail(got)}",
            code="pull_failed",
        )
    raw = got.content
    if not raw:
        raise SeatVideoError("worker video pull returned empty body", code="pull_failed")
    try:
        duration_ms = int(data.get("duration_ms") or 0)
    except (TypeError, ValueError):
        duration_ms = 0
    return {
        "recording_id": rid,
        "data": raw,
        "bytes": len(raw),
        "duration_ms": max(0, duration_ms),
    }


def discard_on_worker(
    worker_base_url: str, *, seat_token: str | None = None
) -> bool:
    """Best-effort POST /session/record/discard (frees worker temp disk)."""
    base = worker_base_url.rstrip("/")
    headers = seat_token_headers(seat_token)
    try:
        with httpx.Client(timeout=_DISCARD_TIMEOUT) as client:
            r = client.post(
                f"{base}/session/record/discard", json={}, headers=headers
            )
        return r.status_code < 400
    except httpx.HTTPError as e:
        logger.debug("worker record discard failed url=%s: %s", base, e)
        return False
