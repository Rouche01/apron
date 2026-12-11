"""Seat utility toolbox — Kimoyo-shaped search / describe / run under SEAT_WORK_DIR.

Seat work dir = hot files on the leased machine (ephemeral with recycle).
Not the same as a future durable API **workspace** (forkable artifact identity).

Hot disk ceiling: SEAT_WORK_MAX_BYTES (default 256 MiB) — fail closed on run/seed.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

_TOOL_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SAFE_REL_PATH = re.compile(
    r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._/-]+$"
)
_DEFAULT_SEAT_WORK = "/home/agent/work"
# Positive default so production is never "unlimited by accident."
_DEFAULT_SEAT_WORK_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB


class SeatWorkQuotaExceeded(Exception):
    """SEAT_WORK_DIR usage would exceed SEAT_WORK_MAX_BYTES."""

    def __init__(
        self,
        message: str,
        *,
        used: int,
        limit: int,
        extra: int = 0,
    ) -> None:
        super().__init__(message)
        self.used = used
        self.limit = limit
        self.extra = extra


def utilities_enabled() -> bool:
    return os.environ.get("UTILITY_TOOLS", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def seat_work_dir() -> Path:
    """On-seat sandbox for utility I/O. Prefer SEAT_WORK_DIR; WORKSPACE_DIR is legacy alias."""
    raw = (
        os.environ.get("SEAT_WORK_DIR")
        or os.environ.get("WORKSPACE_DIR")  # legacy spike name
        or _DEFAULT_SEAT_WORK
    ).strip() or _DEFAULT_SEAT_WORK
    path = Path(raw).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def seat_work_max_bytes() -> int:
    """Hard ceiling for SEAT_WORK_DIR. Env SEAT_WORK_MAX_BYTES; default 256 MiB."""
    raw = (os.environ.get("SEAT_WORK_MAX_BYTES") or "").strip()
    if not raw:
        return _DEFAULT_SEAT_WORK_MAX_BYTES
    try:
        n = int(raw)
    except ValueError as e:
        raise ValueError(
            f"SEAT_WORK_MAX_BYTES must be a positive integer (got {raw!r})"
        ) from e
    if n <= 0:
        raise ValueError("SEAT_WORK_MAX_BYTES must be > 0")
    return n


def tree_usage_bytes(root: Path) -> int:
    """Sum regular-file sizes under root. Does not follow symlinks."""
    root = root.resolve()
    if not root.is_dir():
        return 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # Prune symlink directories so we never walk outside the sandbox via links.
        dirnames[:] = [
            d
            for d in dirnames
            if not Path(dirpath, d).is_symlink()
        ]
        for name in filenames:
            path = Path(dirpath, name)
            try:
                st = path.lstat()
            except OSError:
                continue
            if path.is_symlink():
                continue
            if not path.is_file():
                continue
            total += int(st.st_size)
    return total


def seat_work_usage_bytes(*, root: Path | None = None) -> int:
    """Bytes currently used under SEAT_WORK_DIR."""
    return tree_usage_bytes(root or seat_work_dir())


def seat_work_quota_snapshot(*, root: Path | None = None) -> dict[str, Any]:
    """Observability for health / import preflight."""
    used = seat_work_usage_bytes(root=root)
    limit = seat_work_max_bytes()
    return {
        "used_bytes": used,
        "max_bytes": limit,
        "ok": used <= limit,
    }


def ensure_seat_work_quota(
    *,
    extra: int = 0,
    root: Path | None = None,
    label: str = "seat work",
) -> dict[str, Any]:
    """Fail closed if used + extra > SEAT_WORK_MAX_BYTES."""
    snap = seat_work_quota_snapshot(root=root)
    used = int(snap["used_bytes"])
    limit = int(snap["max_bytes"])
    need = used + max(0, int(extra))
    if need > limit:
        raise SeatWorkQuotaExceeded(
            f"{label} would use {need} bytes > SEAT_WORK_MAX_BYTES={limit}",
            used=used,
            limit=limit,
            extra=max(0, int(extra)),
        )
    return snap


def kimoyo_bin() -> str:
    return os.environ.get("KIMOYO_BIN", "kimoyo").strip() or "kimoyo"


def utility_timeout_sec() -> float:
    try:
        return max(1.0, float(os.environ.get("UTILITY_TIMEOUT_SEC", "25")))
    except ValueError:
        return 25.0


def seat_seed_dir() -> Path | None:
    """Read-only fixture tree (Compose mount). Empty/unset → no seed."""
    raw = (os.environ.get("SEAT_SEED_DIR") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_dir():
        return None
    return path.resolve()


def seed_seat_work() -> int:
    """Copy SEAT_SEED_DIR contents into SEAT_WORK_DIR. Returns items copied.

    Temporary stand-in for durable workspace import (see workspace_artifacts plan).
    Safe no-op when the seed mount is missing or empty.
    Refuses when seed alone (or seed + existing usage) would exceed SEAT_WORK_MAX_BYTES.
    """
    src = seat_seed_dir()
    if src is None:
        return 0
    dest = seat_work_dir()
    seed_bytes = tree_usage_bytes(src)
    # Approximate: seed overwrites same-named children; use seed size vs empty dest
    # plus current usage of names we will not replace is hard — fail closed on
    # seed_bytes + current if seed alone already over, else after copy.
    if seed_bytes > seat_work_max_bytes():
        raise SeatWorkQuotaExceeded(
            f"seed tree is {seed_bytes} bytes > SEAT_WORK_MAX_BYTES={seat_work_max_bytes()}",
            used=seat_work_usage_bytes(root=dest),
            limit=seat_work_max_bytes(),
            extra=seed_bytes,
        )

    n = 0
    for child in sorted(src.iterdir(), key=lambda p: p.name):
        if child.name.startswith("."):
            continue
        target = dest / child.name
        if child.is_dir():
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(child, target)
        elif child.is_file():
            shutil.copy2(child, target)
        else:
            continue
        n += 1

    ensure_seat_work_quota(label="seed seat work")
    return n


def wipe_seat_work(*, reseed: bool = False) -> None:
    """Remove all contents under SEAT_WORK_DIR. Optionally re-apply seed."""
    root = seat_work_dir()
    for child in root.iterdir():
        if child.is_symlink() or child.is_file():
            child.unlink(missing_ok=True)
        elif child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
    if reseed:
        seed_seat_work()


def clear_seat_work() -> None:
    """Wipe SEAT_WORK_DIR contents (hard session reset), then re-apply seed."""
    wipe_seat_work(reseed=True)


def _validate_rel_path(path: str) -> str:
    p = (path or "").strip().replace("\\", "/")
    if not p or not _SAFE_REL_PATH.match(p) or p.endswith("/"):
        raise ValueError(f"invalid seat work path: {path!r}")
    return p


def resolve_seat_work_path(rel: str, *, root: Path | None = None) -> Path:
    """Resolve a relative path under SEAT_WORK_DIR; refuse escapes."""
    rel = _validate_rel_path(rel)
    root = (root or seat_work_dir()).resolve()
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as e:
        raise ValueError(f"path escapes seat work dir: {rel}") from e
    return candidate


def list_seat_work_files(*, root: Path | None = None) -> list[dict[str, Any]]:
    """List regular files under SEAT_WORK_DIR (relative paths)."""
    root = (root or seat_work_dir()).resolve()
    out: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d for d in dirnames if not Path(dirpath, d).is_symlink()
        ]
        for name in filenames:
            path = Path(dirpath, name)
            try:
                st = path.lstat()
            except OSError:
                continue
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            out.append({"path": rel, "bytes": int(st.st_size)})
    out.sort(key=lambda x: x["path"])
    return out


def export_seat_work_bundle(*, root: Path | None = None) -> dict[str, Any]:
    """Snapshot SEAT_WORK_DIR as base64 file entries (for gateway workspace export)."""
    root = (root or seat_work_dir()).resolve()
    files: list[dict[str, Any]] = []
    for entry in list_seat_work_files(root=root):
        rel = entry["path"]
        data = (root / rel).read_bytes()
        ctype = mimetypes.guess_type(rel)[0] or "application/octet-stream"
        files.append(
            {
                "path": rel,
                "bytes": len(data),
                "content_type": ctype,
                "content_b64": base64.b64encode(data).decode("ascii"),
            }
        )
    return {
        "files": files,
        "file_count": len(files),
        "seat_work": seat_work_quota_snapshot(root=root),
    }


def import_seat_work_bundle(
    files: list[dict[str, Any]],
    *,
    replace: bool = True,
    root: Path | None = None,
) -> dict[str, Any]:
    """Write files into SEAT_WORK_DIR. replace=True wipes first (no seed)."""
    root = (root or seat_work_dir()).resolve()
    decoded: list[tuple[str, bytes, str]] = []
    total = 0
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("each file entry must be an object")
        rel = _validate_rel_path(str(item.get("path") or ""))
        b64 = item.get("content_b64")
        if not isinstance(b64, str):
            raise ValueError(f"missing content_b64 for {rel}")
        try:
            data = base64.b64decode(b64, validate=True)
        except Exception as e:
            raise ValueError(f"invalid content_b64 for {rel}") from e
        ctype = str(item.get("content_type") or "application/octet-stream")
        decoded.append((rel, data, ctype))
        total += len(data)

    if replace:
        wipe_seat_work(reseed=False)
        ensure_seat_work_quota(extra=total, root=root, label="workspace import")
    else:
        ensure_seat_work_quota(extra=total, root=root, label="workspace import")

    written = 0
    for rel, data, _ctype in decoded:
        dest = resolve_seat_work_path(rel, root=root)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        written += 1

    snap = ensure_seat_work_quota(root=root, label="workspace import")
    return {
        "ok": True,
        "written": written,
        "bytes": total,
        "seat_work": snap,
    }


def args_to_argv(args: dict[str, Any]) -> list[str]:
    """Map a JSON-ish args object to kimoyo CLI tokens."""
    argv: list[str] = []
    inp = args.get("input", args.get("inputs"))
    if isinstance(inp, str):
        argv.append(inp)
    elif isinstance(inp, list):
        argv.extend(str(x) for x in inp)

    for key, value in args.items():
        if key in ("input", "inputs"):
            continue
        flag = f"--{str(key).replace('_', '-')}"
        if value is None:
            continue
        if isinstance(value, bool):
            if value:
                argv.append(flag)
            continue
        if isinstance(value, list):
            for item in value:
                argv.extend([flag, str(item)])
            continue
        argv.extend([flag, str(value)])
    return argv


def _looks_like_path(token: str) -> bool:
    if not token or token.startswith("-"):
        return False
    if token.startswith("/") or token.startswith("./") or token.startswith("../"):
        return True
    if "/" in token or "\\" in token:
        return True
    # bare filename with extension or known seat-work-relative name
    if "." in token and " " not in token:
        return True
    return False


def sandbox_argv(argv: list[str], *, root: Path | None = None) -> list[str]:
    """Rewrite path-like argv tokens so they stay under the seat work dir."""
    root = (root or seat_work_dir()).resolve()
    out: list[str] = []
    for token in argv:
        if not _looks_like_path(token):
            out.append(token)
            continue
        candidate = Path(token)
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as e:
            raise ValueError(f"path escapes seat work dir: {token}") from e
        out.append(str(resolved))
    return out


def _ensure_json_flag(argv: list[str]) -> list[str]:
    if "--json" in argv:
        return argv
    return [*argv, "--json"]


def _run_kimoyo(cmd: list[str], *, timeout: float) -> dict[str, Any]:
    root = seat_work_dir()
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ},
        )
    except FileNotFoundError as e:
        raise RuntimeError(f"kimoyo binary not found: {cmd[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise TimeoutError(f"utility timed out after {timeout:.0f}s") from e

    duration_ms = int((time.monotonic() - started) * 1000)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    parsed: Any = None
    if stdout:
        try:
            parsed = json.loads(stdout)
        except json.JSONDecodeError:
            parsed = None

    files: list[str] = []
    if isinstance(parsed, dict):
        # kimoyo often reports written paths; keep relative when under seat work
        for key in ("path", "output", "wrote"):
            val = parsed.get(key)
            if isinstance(val, str) and val:
                files.append(_rel_if_under(val, root))
        written = parsed.get("files")
        if isinstance(written, list):
            for item in written:
                if isinstance(item, str):
                    files.append(_rel_if_under(item, root))
                elif isinstance(item, dict) and isinstance(item.get("path"), str):
                    files.append(_rel_if_under(item["path"], root))

    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "result": parsed,
        "files": files,
        "duration_ms": duration_ms,
        "seat_work_dir": str(root),
    }


def _rel_if_under(path: str, root: Path) -> str:
    try:
        p = Path(path)
        if not p.is_absolute():
            return path
        return str(p.resolve().relative_to(root))
    except Exception:
        return path


def handle_utility(
    *,
    op: str,
    query: str | None = None,
    tool: str | None = None,
    argv: list[str] | None = None,
    args: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute search | describe | run. Raises ValueError / TimeoutError / RuntimeError."""
    if not utilities_enabled():
        raise PermissionError("utilities disabled")

    op_norm = (op or "").strip().lower()
    binary = kimoyo_bin()
    timeout = utility_timeout_sec()

    if op_norm == "search":
        q = (query or "").strip()
        if not q:
            raise ValueError("search requires query")
        cmd = _ensure_json_flag([binary, "search", *q.split()])
        body = _run_kimoyo(cmd, timeout=timeout)
        body.update({"op": "search", "query": q})
        return body

    if op_norm == "describe":
        name = (tool or "").strip()
        if not name or not _TOOL_NAME.match(name):
            raise ValueError("describe requires a valid tool name")
        cmd = _ensure_json_flag([binary, "describe", name])
        body = _run_kimoyo(cmd, timeout=timeout)
        body.update({"op": "describe", "tool": name})
        return body

    if op_norm == "run":
        name = (tool or "").strip()
        if not name or not _TOOL_NAME.match(name):
            raise ValueError("run requires a valid tool name")
        pre = ensure_seat_work_quota(label="utility run")
        tokens = list(argv or [])
        if args:
            tokens = [*args_to_argv(args), *tokens]
        safe = sandbox_argv(tokens)
        cmd = _ensure_json_flag([binary, name, *safe])
        body = _run_kimoyo(cmd, timeout=timeout)
        body.update({"op": "run", "tool": name, "seat_work_before": pre})
        # Post-check: tool may have overshot mid-write; leave tree, fail closed.
        post = ensure_seat_work_quota(label="utility run")
        body["seat_work"] = post
        return body

    raise ValueError(f"unknown op: {op!r} (want search|describe|run)")
