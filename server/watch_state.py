"""Per-seat Watch (noVNC) auth + control state shared by worker API and watch server.

The worker FastAPI control API (:8000, unpublished) receives token/control pushes
from the gateway and writes them to two 0600 files under ``/tmp``:

- ``/tmp/apron-watch-token``   — current per-lease view token + absolute expiry
- ``/tmp/apron-vnc-control``   — armed control-code hash/expiry, active-control
  deadline, failure-rate window, and the last applied x11vnc view-only mode

The custom watch server (:6080) reads the same files for page/WS auth, the
overlay status/control endpoints, and its background reaper (drop active
connections + auto-revert x11vnc). Paths are overridable via env for tests.
No module here imports websockify, so the whole state machine is unit-testable.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

try:  # POSIX file locking; worker image + dev hosts are POSIX
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback keeps in-process lock
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger("apron.watch")

DEFAULT_TOKEN_FILE = "/tmp/apron-watch-token"
DEFAULT_CONTROL_FILE = "/tmp/apron-vnc-control"
DEFAULT_LOCK_FILE = "/tmp/apron-watch.lock"

DEFAULT_DISPLAY = ":1"
DEFAULT_CONTROL_TTL_SEC = 300
MAX_CONTROL_TTL_SEC = 3600
RATE_LIMIT_MAX_FAILS = 5
RATE_LIMIT_WINDOW_SEC = 60
X11VNC_REMOTE_TIMEOUT_SEC = 5.0
X11VNC_RESTART_TIMEOUT_SEC = 5.0

CODE_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_CODE_STRIP_RE = re.compile(r"[^A-Z0-9]")

_LOCAL_LOCK = threading.RLock()


# --- paths / env -------------------------------------------------------------


def token_file() -> Path:
    return Path(os.environ.get("APRON_WATCH_TOKEN_FILE") or DEFAULT_TOKEN_FILE)


def control_file() -> Path:
    return Path(os.environ.get("APRON_VNC_CONTROL_FILE") or DEFAULT_CONTROL_FILE)


def lock_file() -> Path:
    return Path(os.environ.get("APRON_WATCH_LOCK_FILE") or DEFAULT_LOCK_FILE)


def viewonly_default() -> bool:
    """True unless the operator opted out via VNC_VIEWONLY=0 (interactive default)."""
    raw = (os.environ.get("VNC_VIEWONLY") or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


# --- time / parsing ----------------------------------------------------------


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now(now: datetime | float | int | None) -> datetime:
    if now is None:
        return now_utc()
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def format_utc(value: datetime | None) -> str | None:
    """ISO-8601 UTC with trailing Z (matches gateway wire format)."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_utc(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_control_code(code: str) -> str:
    """Uppercase alphanumeric (same normalization as gateway)."""
    return _CODE_STRIP_RE.sub("", str(code or "").upper())


def hash_control_code(code: str) -> str:
    return hashlib.sha256(normalize_control_code(code).encode("utf-8")).hexdigest()


def _secure_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


# --- file IO -----------------------------------------------------------------


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    closed = False
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            closed = True
            json.dump(data, fh, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


@contextmanager
def state_lock() -> Iterator[None]:
    """Cross-process lock protecting read-modify-write of the state files."""
    path = lock_file()
    with _LOCAL_LOCK:
        fd = -1
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except OSError:
                    pass
        except OSError:
            fd = -1
        try:
            yield
        finally:
            if fd >= 0:
                if fcntl is not None:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(fd)
                except OSError:
                    pass


# --- token state -------------------------------------------------------------


def _read_token_locked() -> dict[str, Any] | None:
    data = _read_json(token_file())
    if not data:
        return None
    token = data.get("token")
    if not isinstance(token, str) or not token:
        return None
    raw_exp = data.get("expires_at")
    if raw_exp is None or raw_exp == "":
        expires: datetime | None = None
    else:
        expires = parse_utc(raw_exp)
        if expires is None:
            # Malformed expiry fails closed (treated as expired).
            expires = datetime.fromtimestamp(0, tz=timezone.utc)
    return {"token": token, "expires_at": expires}


def _token_live(token_state: dict[str, Any] | None, now: datetime) -> bool:
    if not token_state:
        return False
    expires = token_state.get("expires_at")
    return expires is None or expires > now


def read_watch_token() -> dict[str, Any] | None:
    """Return the stored token dict (never log the token) or None."""
    state = _read_token_locked()
    if state is None:
        return None
    return {"token": state["token"], "expires_at": format_utc(state["expires_at"])}


def watch_token_present(now: datetime | float | int | None = None) -> bool:
    """Worker /health flag: a live view token is stored."""
    return _token_live(_read_token_locked(), _now(now))


def validate_token(token: str | None, now: datetime | float | int | None = None) -> bool:
    if not isinstance(token, str) or not token:
        return False
    state = _read_token_locked()
    if not _token_live(state, _now(now)):
        return False
    assert state is not None
    return _secure_eq(state["token"], token)


def write_watch_token(
    token: str,
    expires_at: datetime | str | None = None,
    now: datetime | float | int | None = None,
) -> dict[str, Any]:
    """Set or rotate the view token. Same token only extends expiry (heartbeat).

    A new/rotated token (or the first token after restart/reset) also clears any
    armed/active control state so a new lease starts view-only.
    """
    if not isinstance(token, str) or not token.strip():
        raise ValueError("vnc_token must be a non-empty string")
    if len(token) > 512:
        raise ValueError("vnc_token too long")
    if expires_at is None or expires_at == "":
        exp: datetime | None = None
    elif isinstance(expires_at, datetime):
        exp = _now(expires_at)
    else:
        exp = parse_utc(expires_at)
        if exp is None:
            raise ValueError("vnc_token_expires_at must be ISO-8601 UTC")
    now_dt = _now(now)
    with state_lock():
        existing = _read_token_locked()
        previous_token = existing["token"] if existing else None
        rotated = previous_token is not None and not _secure_eq(previous_token, token)
        first = previous_token is None
        revived = existing is not None and not _token_live(existing, now_dt)
        _atomic_write_json(
            token_file(), {"token": token, "expires_at": format_utc(exp)}
        )
        control_cleared = False
        if rotated or first or revived:
            control_cleared = _clear_control_locked(now_dt)
    logger.info(
        "watch token set expires_at=%s rotated=%s first=%s control_cleared=%s",
        format_utc(exp),
        rotated,
        first,
        control_cleared,
    )
    return {
        "token": token,
        "expires_at": format_utc(exp),
        "rotated": rotated,
        "first": first,
        "control_cleared": control_cleared,
    }


def revoke_watch_token(
    revoke_token: str | None = None,
    now: datetime | float | int | None = None,
) -> dict[str, Any]:
    """Clear the view token and control state. Stale revokes are ignored.

    When ``revoke_token`` is given it must match the current token; a mismatch
    (revoke raced with a newer rotate/re-push) is a no-op.
    """
    now_dt = _now(now)
    with state_lock():
        existing = _read_token_locked()
        if revoke_token is not None:
            if existing is None or not _secure_eq(existing["token"], str(revoke_token)):
                return {
                    "ok": True,
                    "ignored": True,
                    "cleared": False,
                    "control_cleared": False,
                    "watch_token_present": _token_live(existing, now_dt),
                }
        existed = token_file().exists()
        try:
            token_file().unlink()
        except FileNotFoundError:
            pass
        control_cleared = _clear_control_locked(now_dt)
    logger.info(
        "watch token revoked cleared=%s control_cleared=%s", existed, control_cleared
    )
    return {
        "ok": True,
        "ignored": False,
        "cleared": existed,
        "control_cleared": control_cleared,
        "watch_token_present": False,
    }


def clear_watch_token(now: datetime | float | int | None = None) -> dict[str, Any]:
    """Unconditional token + control wipe (used by /session/reset)."""
    return revoke_watch_token(revoke_token=None, now=now)


# --- control state -----------------------------------------------------------


def _default_control_state(applied_viewonly: Any = None) -> dict[str, Any]:
    applied = applied_viewonly if isinstance(applied_viewonly, bool) else None
    return {
        "code_hash": None,
        "code_expires_at": None,
        "control_until": None,
        "ttl_sec": DEFAULT_CONTROL_TTL_SEC,
        "active_until": None,
        "failed_attempts": [],
        "applied_viewonly": applied,
    }


def _read_control_locked() -> dict[str, Any]:
    raw = _read_json(control_file())
    if not raw:
        return _default_control_state()
    state = _default_control_state(raw.get("applied_viewonly"))
    code_hash = raw.get("code_hash")
    if isinstance(code_hash, str) and code_hash.strip():
        state["code_hash"] = code_hash.strip().lower()
    state["code_expires_at"] = raw.get("code_expires_at") or None
    state["control_until"] = raw.get("control_until") or None
    ttl = raw.get("ttl_sec")
    if isinstance(ttl, int) and not isinstance(ttl, bool) and ttl > 0:
        state["ttl_sec"] = ttl
    state["active_until"] = raw.get("active_until") or None
    failures_raw = raw.get("failed_attempts")
    if isinstance(failures_raw, list):
        failures: list[float] = []
        for item in failures_raw:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                failures.append(float(item))
        state["failed_attempts"] = failures
    return state


def read_control_state() -> dict[str, Any]:
    """Copy of the control state file (no secrets beyond the code hash)."""
    with state_lock():
        return dict(_read_control_locked())


def _clear_control_locked(now: datetime | int | float | None = None) -> bool:
    """Reset armed/active control (preserving applied x11vnc mode for sync)."""
    prev = _read_control_locked()
    had_state = bool(
        prev.get("code_hash")
        or prev.get("active_until")
        or prev.get("failed_attempts")
    )
    if not had_state:
        return False
    new_state = _default_control_state(applied_viewonly=prev.get("applied_viewonly"))
    _atomic_write_json(control_file(), new_state)
    return True


def clear_control_state() -> bool:
    with state_lock():
        return _clear_control_locked()


def _active_until(state: dict[str, Any]) -> datetime | None:
    return parse_utc(state.get("active_until"))


def _control_active(state: dict[str, Any], now: datetime) -> bool:
    active = _active_until(state)
    return active is not None and active > now


def control_active(now: datetime | float | int | None = None) -> bool:
    """True while interactive control is active (used by entrypoint restart check)."""
    now_dt = _now(now)
    return _control_active(_read_control_locked(), now_dt)


def _viewonly_now(state: dict[str, Any], now: datetime) -> bool:
    if not viewonly_default():
        return False
    return not _control_active(state, now)


def viewonly_now(now: datetime | float | int | None = None) -> bool:
    now_dt = _now(now)
    return _viewonly_now(_read_control_locked(), now_dt)


def _normalize_code_hash(code_hash: str) -> str:
    if not isinstance(code_hash, str):
        raise ValueError("vnc_control_code_hash must be a hex sha256 string")
    normalized = code_hash.strip().lower()
    if not CODE_HASH_RE.match(normalized):
        raise ValueError("vnc_control_code_hash must be 64 hex characters")
    return normalized


def _normalize_ttl(ttl_sec: Any) -> int:
    if ttl_sec is None:
        return DEFAULT_CONTROL_TTL_SEC
    if isinstance(ttl_sec, bool) or not isinstance(ttl_sec, int):
        raise ValueError("ttl_sec must be an integer")
    if ttl_sec < 1 or ttl_sec > MAX_CONTROL_TTL_SEC:
        raise ValueError(f"ttl_sec must be between 1 and {MAX_CONTROL_TTL_SEC}")
    return ttl_sec


def arm_control(
    code_hash: str,
    code_expires_at: datetime | str,
    *,
    control_until: datetime | str | None = None,
    ttl_sec: Any = None,
    now: datetime | float | int | None = None,
) -> dict[str, Any]:
    """Store the expected code hash + expiries; disables any active control."""
    normalized_hash = _normalize_code_hash(code_hash)
    code_exp = parse_utc(code_expires_at)
    if code_exp is None:
        raise ValueError("vnc_control_code_expires_at must be ISO-8601 UTC")
    until = parse_utc(control_until) if control_until is not None else None
    if control_until is not None and until is None:
        raise ValueError("vnc_control_until must be ISO-8601 UTC")
    ttl = _normalize_ttl(ttl_sec)
    now_dt = _now(now)
    with state_lock():
        prev = _read_control_locked()
        state = _default_control_state(applied_viewonly=prev.get("applied_viewonly"))
        state.update(
            {
                "code_hash": normalized_hash,
                "code_expires_at": format_utc(code_exp),
                "control_until": format_utc(until),
                "ttl_sec": ttl,
            }
        )
        _atomic_write_json(control_file(), state)
        viewonly = _viewonly_now(state, now_dt)
    logger.info(
        "watch control armed code_expires_at=%s control_until=%s ttl_sec=%s",
        format_utc(code_exp),
        format_utc(until),
        ttl,
    )
    return {
        "ok": True,
        "code_expires_at": format_utc(code_exp),
        "control_until": format_utc(until),
        "ttl_sec": ttl,
        "viewonly": viewonly,
        "control_expires_at": None,
    }


def disable_control(now: datetime | float | int | None = None) -> dict[str, Any]:
    """Clear armed/active control (gateway ``{"enabled": false}``)."""
    now_dt = _now(now)
    with state_lock():
        had = _clear_control_locked(now_dt)
        state = _read_control_locked()
        viewonly = _viewonly_now(state, now_dt)
    if had:
        logger.info("watch control disabled")
    return {
        "ok": True,
        "enabled": False,
        "code_armed": False,
        "viewonly": viewonly,
        "control_expires_at": None,
    }


def _pruned_failures(state: dict[str, Any], now: datetime) -> list[float]:
    cutoff = now.timestamp() - RATE_LIMIT_WINDOW_SEC
    return [t for t in state.get("failed_attempts", []) if t > cutoff]


def _rate_limit(failures: list[float], now: datetime) -> tuple[bool, int]:
    if len(failures) < RATE_LIMIT_MAX_FAILS:
        return True, 0
    oldest = min(failures)
    retry = int(math.ceil(oldest + RATE_LIMIT_WINDOW_SEC - now.timestamp()))
    return False, max(1, retry)


def activate_control(
    token: str | None,
    code: str | None,
    now: datetime | float | int | None = None,
) -> dict[str, Any]:
    """Validate the one-time control code for a live view token and arm TTL."""
    now_dt = _now(now)
    if not validate_token(token, now_dt):
        return {"ok": False, "status": 403, "error": "watch_ended", "state": "ended"}
    with state_lock():
        state = _read_control_locked()
        failures = _pruned_failures(state, now_dt)
        allowed, retry_after = _rate_limit(failures, now_dt)
        if not allowed:
            if failures != state.get("failed_attempts"):
                state["failed_attempts"] = failures
                _atomic_write_json(control_file(), state)
            logger.warning("watch control rate limited retry_after_sec=%s", retry_after)
            return {
                "ok": False,
                "status": 429,
                "error": "rate_limited",
                "retry_after_sec": retry_after,
            }
        code_hash = state.get("code_hash")
        code_exp = parse_utc(state.get("code_expires_at"))
        if not code_hash:
            return {"ok": False, "status": 409, "error": "no_control_code"}
        if code_exp is not None and now_dt >= code_exp:
            state["code_hash"] = None
            state["code_expires_at"] = None
            _atomic_write_json(control_file(), state)
            logger.info("watch control code expired")
            return {"ok": False, "status": 410, "error": "control_code_expired"}
        normalized = normalize_control_code(code or "")
        presented_hash = hash_control_code(normalized)
        if not normalized or not _secure_eq(presented_hash, code_hash):
            failures.append(now_dt.timestamp())
            state["failed_attempts"] = failures
            _atomic_write_json(control_file(), state)
            remaining = max(0, RATE_LIMIT_MAX_FAILS - len(failures))
            logger.warning(
                "watch control failed attempt attempts_remaining=%s", remaining
            )
            payload: dict[str, Any] = {
                "ok": False,
                "status": 403,
                "error": "invalid_control_code",
                "attempts_remaining": remaining,
            }
            allowed_now, retry = _rate_limit(failures, now_dt)
            if not allowed_now:
                payload["retry_after_sec"] = retry
            return payload
        ttl = int(state.get("ttl_sec") or DEFAULT_CONTROL_TTL_SEC)
        until = now_dt + timedelta(seconds=ttl)
        control_until = parse_utc(state.get("control_until"))
        if control_until is not None and control_until < until:
            until = control_until
        if until <= now_dt:
            state["code_hash"] = None
            state["code_expires_at"] = None
            _atomic_write_json(control_file(), state)
            logger.info("watch control window expired before activation")
            return {
                "ok": False,
                "status": 410,
                "error": "control_window_expired",
            }
        state.update(
            {
                "code_hash": None,
                "code_expires_at": None,
                "active_until": format_utc(until),
                "failed_attempts": [],
            }
        )
        _atomic_write_json(control_file(), state)
        viewonly = _viewonly_now(state, now_dt)
    remaining_sec = max(0, round((until - now_dt).total_seconds()))
    logger.info(
        "watch control activated expires_at=%s remaining_sec=%s",
        format_utc(until),
        remaining_sec,
    )
    return {
        "ok": True,
        "status": 200,
        "enabled": True,
        "viewonly": viewonly,
        "control_expires_at": format_utc(until),
        "remaining_sec": remaining_sec,
    }


def release_control(
    token: str | None,
    now: datetime | float | int | None = None,
) -> dict[str, Any]:
    """Overlay-initiated release of active control (view token is enough)."""
    now_dt = _now(now)
    if not validate_token(token, now_dt):
        return {"ok": False, "status": 403, "error": "watch_ended", "state": "ended"}
    released = False
    with state_lock():
        state = _read_control_locked()
        active = _active_until(state)
        if active is not None:
            released = active > now_dt
            state["active_until"] = None
            _atomic_write_json(control_file(), state)
        viewonly = _viewonly_now(state, now_dt)
    if released:
        logger.info("watch control released")
    return {
        "ok": True,
        "status": 200,
        "enabled": False,
        "released": released,
        "viewonly": viewonly,
        "control_expires_at": None,
    }


def watch_status(
    token: str | None,
    now: datetime | float | int | None = None,
) -> dict[str, Any]:
    """Overlay status payload, scoped strictly to the presented token."""
    now_dt = _now(now)
    if not validate_token(token, now_dt):
        return {"state": "ended", "viewonly": True, "control_expires_at": None}
    state = _read_control_locked()
    active = _active_until(state)
    active_future = active is not None and active > now_dt
    viewonly = False if not viewonly_default() else not active_future
    return {
        "state": "live",
        "viewonly": viewonly,
        "control_expires_at": format_utc(active) if active_future else None,
    }


# --- expiry / reaper ---------------------------------------------------------


def reap_expired(now: datetime | float | int | None = None) -> dict[str, Any]:
    """Purge expired token/code/active-control state; report what changed.

    Called periodically by the watch server and on demand from tests/endpoints.
    Does not touch sockets or x11vnc (callers enforce connections + sync mode).
    """
    now_dt = _now(now)
    token_expired = False
    with state_lock():
        token_state = _read_token_locked()
        token_present = _token_live(token_state, now_dt)
        if token_state is not None and not token_present:
            try:
                token_file().unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("failed to remove expired watch token: %s", exc)
            token_expired = True
            logger.info("watch token expired")
        control_expired = False
        state = _read_control_locked()
        changed = False
        if not token_present:
            had_active = state.get("active_until") is not None
            if (
                state.get("code_hash")
                or state.get("active_until")
                or state.get("failed_attempts")
            ):
                state = _default_control_state(
                    applied_viewonly=state.get("applied_viewonly")
                )
                changed = True
                if had_active:
                    control_expired = True
            # Crash between clearing state and toggling x11vnc: converge back
            # to the default mode even when no armed/active fields remain.
            applied = state.get("applied_viewonly")
            if isinstance(applied, bool) and applied != viewonly_default():
                control_expired = True
        else:
            failures = _pruned_failures(state, now_dt)
            if failures != state.get("failed_attempts"):
                state["failed_attempts"] = failures
                changed = True
            code_exp = parse_utc(state.get("code_expires_at"))
            if state.get("code_hash") and code_exp is not None and now_dt >= code_exp:
                state["code_hash"] = None
                state["code_expires_at"] = None
                changed = True
            active = _active_until(state)
            if state.get("active_until") is not None and (
                active is None or active <= now_dt
            ):
                state["active_until"] = None
                changed = True
                control_expired = True
                logger.info("watch control auto-reverted")
        if changed:
            _atomic_write_json(control_file(), state)
    return {
        "token_present": token_present,
        "token_expired": token_expired,
        "control_expired": control_expired,
    }


# --- x11vnc view-only / control toggle ---------------------------------------


def build_x11vnc_remote_cmd(viewonly: bool, display: str | None = None) -> list[str]:
    disp = display or os.environ.get("DISPLAY") or DEFAULT_DISPLAY
    return [
        "x11vnc",
        "-display",
        disp,
        "-remote",
        "viewonly" if viewonly else "noviewonly",
    ]


def _x11vnc_env(env: dict[str, str] | None = None) -> dict[str, str]:
    out = dict(os.environ if env is None else env)
    out.setdefault("DISPLAY", DEFAULT_DISPLAY)
    if not out.get("XAUTHORITY"):
        candidate = Path(out.get("HOME", "/home/agent")) / ".Xauthority"
        if candidate.is_file():
            out["XAUTHORITY"] = str(candidate)
    return out


def run_x11vnc_remote(viewonly: bool) -> bool:
    """Live-toggle the running x11vnc via ``-remote viewonly|noviewonly``."""
    cmd = build_x11vnc_remote_cmd(viewonly)
    mode = "viewonly" if viewonly else "noviewonly"
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=X11VNC_REMOTE_TIMEOUT_SEC,
            env=_x11vnc_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("x11vnc -remote %s failed: %s", mode, exc)
        return False
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip().splitlines()
        logger.warning(
            "x11vnc -remote %s exit=%s %s",
            mode,
            r.returncode,
            detail[-1][:200] if detail else "",
        )
        return False
    return True


def restart_x11vnc() -> bool:
    """Fallback: signal running x11vnc; entrypoint supervisor restarts it in the right mode."""
    try:
        r = subprocess.run(
            ["pkill", "-TERM", "-x", "x11vnc"],
            capture_output=True,
            text=True,
            timeout=X11VNC_RESTART_TIMEOUT_SEC,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("x11vnc restart signal failed: %s", exc)
        return False
    if r.returncode != 0:
        logger.warning("x11vnc restart signal exit=%s", r.returncode)
        return False
    return True


def sync_x11vnc(
    now: datetime | float | int | None = None,
    *,
    runner: Callable[[bool], bool] | None = None,
    restart: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Apply desired x11vnc mode (view-only default vs control active) if changed."""
    now_dt = _now(now)
    with state_lock():
        state = _read_control_locked()
        desired = _viewonly_now(state, now_dt)
        applied = state.get("applied_viewonly")
        if not isinstance(applied, bool):
            applied = viewonly_default()
        if applied == desired:
            return {
                "changed": False,
                "ok": True,
                "viewonly": desired,
                "method": None,
                "restarted": False,
            }
    run_fn = runner or run_x11vnc_remote
    restart_fn = restart or restart_x11vnc
    ok = False
    try:
        ok = bool(run_fn(desired))
    except Exception as exc:  # pragma: no cover - defensive around subprocess
        logger.warning("x11vnc remote toggle raised: %s", exc)
        ok = False
    method = "remote"
    restarted = False
    if not ok:
        method = "restart"
        try:
            restarted = bool(restart_fn())
        except Exception as exc:  # pragma: no cover - defensive around subprocess
            logger.warning("x11vnc restart fallback raised: %s", exc)
            restarted = False
        ok = restarted
    if ok:
        with state_lock():
            state = _read_control_locked()
            if _viewonly_now(state, now_dt) == desired:
                state["applied_viewonly"] = desired
                _atomic_write_json(control_file(), state)
        logger.info(
            "x11vnc mode applied viewonly=%s method=%s", desired, method
        )
    else:
        logger.warning("x11vnc mode apply failed viewonly=%s", desired)
    return {
        "changed": True,
        "ok": ok,
        "viewonly": desired,
        "method": method,
        "restarted": restarted,
    }


# --- active WS connection tracker -------------------------------------------


class TrackedConnection:
    __slots__ = ("token", "closer")

    def __init__(self, token: str | None, closer: Callable[[], Any]) -> None:
        self.token = token or ""
        self.closer = closer


class ConnectionTracker:
    """Tracks active WS handlers (one per connected watcher) and closes them.

    The watch server registers each proxied WebSocket with its lease view token
    and a closer callable; revoke/rotate/expiry enforcement calls
    ``close_invalid`` with the token validator.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connections: list[TrackedConnection] = []

    def add(
        self, token: str | None, closer: Callable[[], Any]
    ) -> TrackedConnection:
        conn = TrackedConnection(token, closer)
        with self._lock:
            self._connections.append(conn)
        return conn

    def discard(self, conn: TrackedConnection | None) -> None:
        if conn is None:
            return
        with self._lock:
            for idx, existing in enumerate(self._connections):
                if existing is conn:
                    del self._connections[idx]
                    break

    def __len__(self) -> int:
        with self._lock:
            return len(self._connections)

    def tokens(self) -> list[str]:
        with self._lock:
            return [c.token for c in self._connections]

    def close_where(self, predicate: Callable[[str], bool]) -> int:
        with self._lock:
            targets = [c for c in self._connections if predicate(c.token)]
            if targets:
                target_ids = {id(c) for c in targets}
                self._connections = [
                    c for c in self._connections if id(c) not in target_ids
                ]
        for conn in targets:
            try:
                conn.closer()
            except Exception as exc:
                logger.warning("closing watch connection failed: %s", exc)
        return len(targets)

    def close_all(self) -> int:
        return self.close_where(lambda _token: True)

    def close_invalid(
        self,
        validator: Callable[[str], bool] | None = None,
        now: datetime | float | int | None = None,
    ) -> int:
        check = validator or (lambda token: validate_token(token, now))
        return self.close_where(lambda token: not check(token))

