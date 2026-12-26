"""Seat screen recording — worker-side ffmpeg x11grab capture (internal API).

One active recording at a time. Files land under SEAT_RECORD_DIR (default
/tmp/seat-recordings) and are wiped by /session/reset. The gateway owns the
lifecycle (start on lease, stop + pull on park/recycle); worker :8000 stays
internal.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("apron.worker.record")

DEFAULT_FPS = 10
DEFAULT_MAX_SEC = 600.0
DEFAULT_MAX_BYTES = 268_435_456  # 256 MiB
MIN_FPS = 1
MAX_FPS = 30
MAX_SEC_CEILING = 3600.0
START_WAIT_SEC = 2.0
STOP_WAIT_SEC = 5.0
POLL_SEC = 0.05

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


class RecordError(Exception):
    """Base for recording failures (mapped to HTTP statuses in app.py)."""


class RecordingBusy(RecordError):
    """A recording is already running."""


class FfmpegUnavailable(RecordError):
    """ffmpeg is not installed / not on PATH."""


class RecordingStartFailed(RecordError):
    """ffmpeg exited before the capture produced output."""


class NotRecording(RecordError):
    """No active or finalized recording."""


class RecordingStillActive(RecordError):
    """The requested recording id is still capturing (not finalized)."""


@dataclass
class _Active:
    recording_id: str
    path: Path
    err_path: Path
    started_at: float
    fps: int
    max_sec: float
    max_bytes: int
    proc: subprocess.Popen
    stop_event: threading.Event = field(default_factory=threading.Event)
    stop_reason: str | None = None
    ended_at: float | None = None
    final: "_Finalized | None" = None


@dataclass
class _Finalized:
    recording_id: str
    path: Path
    bytes: int
    duration_ms: int
    fps: int
    stop_reason: str
    error: str | None = None

    def as_dict(self) -> dict:
        out: dict = {
            "recording_id": self.recording_id,
            "bytes": self.bytes,
            "duration_ms": self.duration_ms,
            "fps": self.fps,
            "stop_reason": self.stop_reason,
        }
        if self.error:
            out["error"] = self.error
        return out


_lock = threading.RLock()
_active: _Active | None = None
_last: _Finalized | None = None


def ffmpeg_bin() -> str | None:
    """Resolve the ffmpeg binary (FFMPEG_BIN env override for tests/ops)."""
    raw = (os.environ.get("FFMPEG_BIN") or "ffmpeg").strip() or "ffmpeg"
    return shutil.which(raw)


def ffmpeg_available() -> bool:
    return ffmpeg_bin() is not None


def record_dir() -> Path:
    raw = (
        os.environ.get("SEAT_RECORD_DIR") or "/tmp/seat-recordings"
    ).strip() or "/tmp/seat-recordings"
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    return path


def display_name() -> str:
    return (os.environ.get("DISPLAY") or ":1").strip() or ":1"


def display_geometry() -> tuple[int, int]:
    """WIDTH/HEIGHT from the entrypoint (even pixels); 1280x800 fallback."""
    def _dim(name: str, default: int) -> int:
        raw = (os.environ.get(name) or "").strip()
        try:
            n = int(raw)
        except ValueError:
            return default
        if n < 2:
            return default
        return n - (n % 2)

    return _dim("WIDTH", 1280), _dim("HEIGHT", 800)


def _clamp_fps(value: int | None) -> int:
    if value is None:
        return DEFAULT_FPS
    return max(MIN_FPS, min(MAX_FPS, int(value)))


def _clamp_max_sec(value: float | None) -> float:
    if value is None:
        return DEFAULT_MAX_SEC
    return max(0.05, min(MAX_SEC_CEILING, float(value)))


def _clamp_max_bytes(value: int | None) -> int:
    if value is None:
        return DEFAULT_MAX_BYTES
    return max(1, int(value))


def _read_err_tail(err_path: Path, limit: int = 400) -> str:
    try:
        text = err_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text:
        return ""
    return text[-limit:]


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _finalize_locked(rec: _Active) -> _Finalized:
    """Build the finalized record from a stopped process. Caller holds _lock."""
    global _active, _last
    try:
        size = rec.path.stat().st_size if rec.path.is_file() else 0
    except OSError:
        size = 0
    ended = rec.ended_at if rec.ended_at is not None else time.monotonic()
    error = None
    if size <= 0:
        error = _read_err_tail(rec.err_path) or (
            f"ffmpeg produced no output (exit={rec.proc.poll()})"
        )
    fin = _Finalized(
        recording_id=rec.recording_id,
        path=rec.path,
        bytes=size,
        duration_ms=max(0, int((ended - rec.started_at) * 1000)),
        fps=rec.fps,
        stop_reason=rec.stop_reason or "stop",
        error=error,
    )
    rec.final = fin
    if _active is rec:
        _active = None
    _last = fin
    _safe_unlink(rec.err_path)
    return fin


def _mark_ended(rec: _Active, reason: str) -> None:
    if rec.ended_at is None:
        rec.ended_at = time.monotonic()
    if rec.stop_reason is None:
        rec.stop_reason = reason


def _request_stop(rec: _Active, reason: str) -> None:
    """Record the stop reason and send SIGINT so ffmpeg finalizes the MP4."""
    with _lock:
        if _active is not rec:
            return
        if rec.stop_event.is_set() and rec.ended_at is not None:
            return
        _mark_ended(rec, reason)
        try:
            rec.proc.send_signal(signal.SIGINT)
        except (ProcessLookupError, OSError):
            pass


def _cap_reason(rec: _Active) -> str | None:
    if time.monotonic() - rec.started_at >= rec.max_sec:
        return "max_sec"
    try:
        if rec.path.is_file() and rec.path.stat().st_size >= rec.max_bytes:
            return "max_bytes"
    except OSError:
        pass
    return None


def _wait_exit(rec: _Active, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while rec.proc.poll() is None and time.monotonic() < deadline:
        time.sleep(POLL_SEC)
    if rec.proc.poll() is None:
        try:
            rec.proc.kill()
        except OSError:
            pass
        try:
            rec.proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass


def _watch(rec: _Active) -> None:
    """Enforce max_sec / max_bytes and finalize if ffmpeg exits on its own."""
    while not rec.stop_event.wait(POLL_SEC):
        if rec.proc.poll() is not None:
            with _lock:
                if _active is rec:
                    _mark_ended(rec, "exited")
                    _finalize_locked(rec)
            return
        reason = _cap_reason(rec)
        if reason:
            _request_stop(rec, reason)
            _wait_exit(rec, STOP_WAIT_SEC)
            with _lock:
                if _active is rec:
                    _finalize_locked(rec)
            return


def start_recording(
    *,
    fps: int | None = None,
    max_sec: float | None = None,
    max_bytes: int | None = None,
) -> dict:
    """Spawn ffmpeg x11grab. Refuses when a recording is already active."""
    global _active, _last
    exe = ffmpeg_bin()
    if not exe:
        raise FfmpegUnavailable(
            "ffmpeg not found on PATH; install ffmpeg in the worker image"
        )
    fps_v = _clamp_fps(fps)
    max_sec_v = _clamp_max_sec(max_sec)
    max_bytes_v = _clamp_max_bytes(max_bytes)
    width, height = display_geometry()
    display = display_name()

    with _lock:
        if _active is not None:
            raise RecordingBusy("a recording is already running")
        if _last is not None:
            _safe_unlink(_last.path)
            _last = None
        rid = f"rec-{secrets.token_hex(8)}"
        out_dir = record_dir()
        out = out_dir / f"{rid}.mp4"
        err_path = out_dir / f"{rid}.err"
        cmd = [
            exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-nostdin",
            "-f",
            "x11grab",
            "-framerate",
            str(fps_v),
            "-video_size",
            f"{width}x{height}",
            "-i",
            display,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(out),
        ]
        try:
            err_fh = open(err_path, "wb")
        except OSError as e:
            raise RecordingStartFailed(str(e)) from e
        try:
            proc = subprocess.Popen(  # noqa: S603 — fixed argv, no shell
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
            )
        except FileNotFoundError as e:
            err_fh.close()
            _safe_unlink(err_path)
            raise FfmpegUnavailable(f"ffmpeg binary not found: {exe}") from e
        except OSError as e:
            err_fh.close()
            _safe_unlink(err_path)
            raise RecordingStartFailed(str(e)) from e
        finally:
            try:
                err_fh.close()
            except OSError:
                pass
        rec = _Active(
            recording_id=rid,
            path=out,
            err_path=err_path,
            started_at=time.monotonic(),
            fps=fps_v,
            max_sec=max_sec_v,
            max_bytes=max_bytes_v,
            proc=proc,
        )
        _active = rec

    # Wait briefly for ffmpeg to attach x11grab and produce bytes; fail clearly
    # when it exits immediately (bad display, missing codec, …). The cap watcher
    # starts only after this probe so a tiny max_sec cannot kill ffmpeg mid-boot.
    deadline = time.monotonic() + START_WAIT_SEC
    while time.monotonic() < deadline:
        if rec.proc.poll() is not None:
            break
        try:
            if rec.path.is_file() and rec.path.stat().st_size > 0:
                break
        except OSError:
            pass
        time.sleep(POLL_SEC)

    with _lock:
        dead = rec.proc.poll() is not None
        size = rec.path.stat().st_size if rec.path.is_file() else 0
        if dead and size <= 0:
            if _active is rec:
                _active = None
            if _last is not None and _last.recording_id == rid:
                _last = None
            detail = _read_err_tail(rec.err_path) or ""
            _safe_unlink(rec.path)
            _safe_unlink(rec.err_path)
            raise RecordingStartFailed(
                f"ffmpeg exited early (code={rec.proc.returncode}): "
                + (detail or "no output")
            )
        if _active is rec:
            if dead:
                # Wrote output then exited on its own before the watcher started.
                _mark_ended(rec, "exited")
                _finalize_locked(rec)
            else:
                watcher = threading.Thread(
                    target=_watch,
                    args=(rec,),
                    daemon=True,
                    name=f"rec-watch-{rid}",
                )
                watcher.start()
    return {"recording_id": rid, "fps": fps_v}


def stop_recording() -> dict:
    """Stop the active recording (SIGINT, bounded wait) and finalize it.

    Idempotent after finalize: repeated calls return the last finalized info.
    """
    with _lock:
        rec = _active
        if rec is None:
            if _last is not None:
                return _last.as_dict()
            raise NotRecording("no active recording")
        rec.stop_event.set()
        _mark_ended(rec, rec.stop_reason or "stop")
        try:
            rec.proc.send_signal(signal.SIGINT)
        except (ProcessLookupError, OSError):
            pass

    _wait_exit(rec, STOP_WAIT_SEC)

    with _lock:
        if _active is rec:
            return _finalize_locked(rec).as_dict()
        if rec.final is not None:
            return rec.final.as_dict()
        if _last is not None:
            return _last.as_dict()
        raise NotRecording("no active recording")


def _validate_recording_id(recording_id: str) -> str | None:
    rid = (recording_id or "").strip()
    if not rid or not _SAFE_ID.match(rid):
        return None
    return rid


def finalized_path(recording_id: str) -> Path | None:
    """Path to a finalized MP4 (None if unknown/missing; raises if still active)."""
    rid = _validate_recording_id(recording_id)
    if rid is None:
        return None
    with _lock:
        if _active is not None and _active.recording_id == rid:
            raise RecordingStillActive(f"recording {rid} is still active")
        if _last is not None and _last.recording_id == rid:
            return _last.path if _last.path.is_file() else None
    return None


def discard_recording() -> dict:
    """Stop any active capture and delete all temp recording files."""
    with _lock:
        active = _active
    if active is not None:
        try:
            stop_recording()
        except RecordError:
            pass
    removed: list[str] = []
    with _lock:
        global _last
        if _last is not None:
            _safe_unlink(_last.path)
            _safe_unlink(_last.path.with_suffix(".err"))
            removed.append(_last.recording_id)
            _last = None
        try:
            leftovers = sorted(record_dir().glob("rec-*"))
        except OSError:
            leftovers = []
        for path in leftovers:
            _safe_unlink(path)
    return {"ok": True, "discarded": removed}


def wipe_recordings() -> None:
    """/session/reset: stop capture and clear the temp directory (best effort)."""
    try:
        discard_recording()
    except RecordError as e:  # pragma: no cover — discard swallows its own errors
        logger.warning("wipe recordings failed: %s", e)
