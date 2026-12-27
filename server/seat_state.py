"""Firefox profile snapshot export/import + restore user.js (seat state).

Phase A: worker-side snapshot of FIREFOX_PROFILE minus caches. The gateway owns
storage; this module only builds/validates the tar and writes the profile-local
restore ``user.js``. ``profile/user.js`` stays the source of truth for the
bundled prefs — the restore variant keeps them and adds ``startup.page=3`` plus
restore-on-demand prefs. ``prefs.js`` is never edited (Firefox re-applies
``user.js`` on every start).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
import time
import uuid
import zlib
from pathlib import Path
from typing import Any

FORMAT_VERSION = 1
DEFAULT_MAX_BYTES = 128 * 1024 * 1024  # 128 MiB
MARKER_NAME = "seat-state.json"

# Caches and crash/lock artifacts never belong in a snapshot.
EXCLUDED_DIR_NAMES = {
    "cache2",
    "startupCache",
    "thumbnails",
    "crashes",
    "sessionstore-backups",
    # Cache-like Firefox data (not site/login state):
    "security_state",  # cert revocation cache (crlite filters)
    "gmp-gmpopenh264",  # bundled OpenH264 plugin binaries
}
# ``recovery.jsonlz4`` is deliberately never exported or restored: it triggers
# the "Restore Session" dialog (D4). Partial exports omit it too.
# favicons/suggest are regenerable UI caches; sidecars listed explicitly.
EXCLUDED_FILE_NAMES = {
    ".parentlock",
    "lock",
    "recovery.jsonlz4",
    "favicons.sqlite",
    "favicons.sqlite-wal",
    "favicons.sqlite-shm",
    "suggest.sqlite",
    "suggest.sqlite-wal",
    "suggest.sqlite-shm",
}
# Path-scoped exclusions (relative to the profile root).
# storage/permanent/chrome/idb/3870112724rsegmnoittet-es.sqlite is the Firefox
# Remote Settings IndexedDB cache (origin "chrome", database
# "remote-settings" — verified: crash/blocklist records, not site/login state).
EXCLUDED_REL_PATHS = {
    "storage/permanent/chrome/idb/3870112724rsegmnoittet-es.sqlite",
}

RESTORE_MARKER_BEGIN = "// >>> apron seat-state restore prefs"
RESTORE_MARKER_END = "// <<< apron seat-state restore prefs"
RESTORE_PREFS = (
    'user_pref("browser.startup.page", 3);\n'
    'user_pref("browser.sessionstore.restore_on_demand", true);\n'
    'user_pref("browser.sessionstore.restore_pinned_tabs_on_demand", true);\n'
    'user_pref("browser.sessionstore.restore_hidden_tabs", false);\n'
)

# Repo copy of profile/user.js (dev/test); in the image the profile carries it.
BUNDLED_USER_JS = Path(__file__).resolve().parent.parent / "profile" / "user.js"


class SeatStateError(Exception):
    """Base for seat-state snapshot errors."""


class SeatStateInvalid(SeatStateError):
    """Corrupt/invalid tar, unsafe entry, or missing/wrong format marker."""


class SeatStateTooLarge(SeatStateError):
    """Snapshot exceeds SEAT_STATE_MAX_BYTES."""

    def __init__(self, message: str, *, size: int, limit: int) -> None:
        super().__init__(message)
        self.size = size
        self.limit = limit


def max_bytes() -> int:
    """Blob size ceiling. Env SEAT_STATE_MAX_BYTES; default 128 MiB."""
    raw = (os.environ.get("SEAT_STATE_MAX_BYTES") or "").strip()
    if not raw:
        return DEFAULT_MAX_BYTES
    try:
        n = int(raw)
    except ValueError:
        return DEFAULT_MAX_BYTES
    return n if n > 0 else DEFAULT_MAX_BYTES


def _strip_restore_block(text: str) -> str:
    idx = text.find(RESTORE_MARKER_BEGIN)
    if idx != -1:
        text = text[:idx]
    return text.rstrip() + "\n"


def _template_text(profile: Path, template: Path | None) -> str:
    candidates = [c for c in (template, profile / "user.js", BUNDLED_USER_JS) if c]
    for cand in candidates:
        try:
            if cand.is_file():
                text = cand.read_text(encoding="utf-8")
                if text.strip():
                    return _strip_restore_block(text)
        except OSError:
            continue
    return ""


def write_user_js(
    profile: Path, *, restore: bool, template: Path | None = None
) -> Path:
    """Write profile/user.js: bundled prefs (+ restore block when restore=True)."""
    profile = Path(profile)
    profile.mkdir(parents=True, exist_ok=True)
    text = _template_text(profile, template)
    if restore:
        text += f"{RESTORE_MARKER_BEGIN}\n{RESTORE_PREFS}{RESTORE_MARKER_END}\n"
    dest = profile / "user.js"
    dest.write_text(text, encoding="utf-8")
    return dest


def reset_profile(profile: Path, *, template: Path | None = None) -> dict[str, Any]:
    """Hard reset: clear all profile data and restore the bundled user.js.

    Used by hard /session/reset so cookies, history, localStorage and other
    Firefox profile data do not leak across leases on the same worker. The
    bundled user.js template is read *before* the wipe (in the image the only
    copy lives inside the profile directory).
    """
    profile = Path(profile)
    profile.mkdir(parents=True, exist_ok=True)
    template_text = _template_text(profile, template)
    removed = 0
    for entry in list(profile.iterdir()):
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            try:
                entry.unlink()
            except OSError:
                continue
        removed += 1
    dest = profile / "user.js"
    dest.write_text(template_text, encoding="utf-8")
    return {"ok": True, "removed": removed, "user_js": str(dest)}


def export_profile(
    profile: Path, *, max_bytes_limit: int | None = None
) -> dict[str, Any]:
    """Tar the profile minus caches, WAL/SHM included, with a format marker.

    Missing ``sessionstore.jsonlz4`` yields ``partial: True`` and does NOT fall
    back to ``recovery.jsonlz4``.
    """
    profile = Path(profile)
    limit = max_bytes_limit if max_bytes_limit is not None else max_bytes()
    has_sessionstore = (profile / "sessionstore.jsonlz4").is_file()
    partial = not has_sessionstore
    marker = {
        "format_version": FORMAT_VERSION,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "has_sessionstore": has_sessionstore,
        "partial": partial,
        "source": "apron-seat-state",
    }
    with tempfile.TemporaryDirectory(prefix="apron-seat-state-") as tmp:
        tar_path = Path(tmp) / "firefox.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tar:
            marker_bytes = json.dumps(marker, sort_keys=True).encode("utf-8")
            info = tarfile.TarInfo(MARKER_NAME)
            info.size = len(marker_bytes)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(marker_bytes))
            if profile.is_dir():
                for dirpath, dirnames, filenames in os.walk(profile, followlinks=False):
                    dirnames[:] = sorted(
                        d
                        for d in dirnames
                        if d not in EXCLUDED_DIR_NAMES
                        and not (Path(dirpath) / d).is_symlink()
                    )
                    rel_dir = Path(dirpath).relative_to(profile)
                    for name in sorted(filenames):
                        if name in EXCLUDED_FILE_NAMES:
                            continue
                        rel_path = (rel_dir / name).as_posix()
                        if rel_path in EXCLUDED_REL_PATHS:
                            continue
                        src = Path(dirpath) / name
                        if src.is_symlink() or not src.is_file():
                            continue
                        tar.add(src, arcname=rel_path, recursive=False)
        size = tar_path.stat().st_size
        if size > limit:
            raise SeatStateTooLarge(
                f"seat state tar is {size} bytes > SEAT_STATE_MAX_BYTES={limit}",
                size=size,
                limit=limit,
            )
        raw = tar_path.read_bytes()
    return {
        "tar_b64": base64.b64encode(raw).decode("ascii"),
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "partial": partial,
    }


def _safe_member_parts(name: str) -> tuple[str, ...]:
    norm = (name or "").replace("\\", "/")
    if not norm or norm.startswith("/"):
        raise SeatStateInvalid(f"unsafe tar entry: {name!r}")
    parts = tuple(p for p in norm.split("/") if p not in ("", "."))
    if not parts or any(p == ".." for p in parts):
        raise SeatStateInvalid(f"unsafe tar entry: {name!r}")
    return parts


def import_profile(
    profile: Path,
    tar_b64: str,
    *,
    max_bytes_limit: int | None = None,
    template: Path | None = None,
) -> dict[str, Any]:
    """Atomically replace ``profile`` from a snapshot tar.

    Validates size cap + format marker + entry paths before touching the
    existing profile; a corrupt tar raises SeatStateInvalid and leaves it as-is.
    Writes the restore user.js into the unpacked profile.
    """
    profile = Path(profile)
    limit = max_bytes_limit if max_bytes_limit is not None else max_bytes()
    if not isinstance(tar_b64, str) or not tar_b64.strip():
        raise SeatStateInvalid("tar_b64 is required")
    try:
        raw = base64.b64decode(tar_b64, validate=True)
    except Exception as e:
        raise SeatStateInvalid("invalid base64 in tar_b64") from e
    if len(raw) > limit:
        raise SeatStateTooLarge(
            f"seat state tar is {len(raw)} bytes > SEAT_STATE_MAX_BYTES={limit}",
            size=len(raw),
            limit=limit,
        )
    try:
        tar = tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz")
    except Exception as e:
        raise SeatStateInvalid("corrupt seat state tar") from e

    parent = profile.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".seat-state-stage-", dir=parent))
    backup: Path | None = None
    try:
        files: list[tuple[tuple[str, ...], tarfile.TarInfo]] = []
        marker: dict[str, Any] | None = None
        with tar:
            try:
                members = tar.getmembers()
            except Exception as e:
                raise SeatStateInvalid("corrupt seat state tar") from e
            for member in members:
                if member.name in ("", ".", "./"):
                    continue
                parts = _safe_member_parts(member.name)
                if member.isdir():
                    continue
                if not member.isfile():
                    raise SeatStateInvalid(f"unsupported tar entry: {member.name!r}")
                if parts == (MARKER_NAME,):
                    try:
                        data = tar.extractfile(member)
                        marker = json.loads((data.read() if data else b"").decode("utf-8"))
                    except (tarfile.TarError, OSError, EOFError, ValueError) as e:
                        raise SeatStateInvalid("corrupt seat-state.json marker") from e
                    continue
                files.append((parts, member))
            if not isinstance(marker, dict):
                raise SeatStateInvalid("missing seat-state.json marker")
            if marker.get("format_version") != FORMAT_VERSION:
                raise SeatStateInvalid(
                    f"unsupported format_version: {marker.get('format_version')!r}"
                )
            for parts, member in files:
                dest = staging.joinpath(*parts)
                try:
                    dest.relative_to(staging)
                except ValueError as e:
                    raise SeatStateInvalid(f"unsafe tar entry: {member.name!r}") from e
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    src = tar.extractfile(member)
                    if src is None:
                        raise SeatStateInvalid(
                            f"unreadable tar entry: {member.name!r}"
                        )
                    with dest.open("wb") as fh:
                        shutil.copyfileobj(src, fh)
                except (tarfile.TarError, EOFError, zlib.error) as e:
                    raise SeatStateInvalid("corrupt seat state tar") from e

        write_user_js(staging, restore=True, template=template)

        if profile.exists() or profile.is_symlink():
            backup = parent / f".seat-state-old-{uuid.uuid4().hex}"
            try:
                os.replace(profile, backup)
            except OSError:
                # Overlayfs refuses renaming a directory that lives in a lower
                # image layer (EXDEV). Fall back to a copy-out backup + remove.
                shutil.copytree(profile, backup, symlinks=True)
                shutil.rmtree(profile)
        os.replace(staging, profile)
        staging = None  # renamed away; do not clean up the live profile
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
            backup = None
        return {
            "ok": True,
            "files": len(files),
            "format_version": FORMAT_VERSION,
            "partial": bool(marker.get("partial")),
        }
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if backup is not None and backup.exists():
            if not profile.exists():
                os.replace(backup, profile)
            else:
                shutil.rmtree(backup, ignore_errors=True)
