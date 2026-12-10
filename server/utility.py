"""Seat utility toolbox — Kimoyo-shaped search / describe / run under SEAT_WORK_DIR.

Seat work dir = hot files on the leased machine (ephemeral with recycle).
Not the same as a future durable API **workspace** (forkable artifact identity).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

_TOOL_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_DEFAULT_SEAT_WORK = "/home/agent/work"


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
    """
    src = seat_seed_dir()
    if src is None:
        return 0
    dest = seat_work_dir()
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
    return n


def clear_seat_work() -> None:
    """Wipe SEAT_WORK_DIR contents (hard session reset), then re-apply seed."""
    root = seat_work_dir()
    for child in root.iterdir():
        if child.is_symlink() or child.is_file():
            child.unlink(missing_ok=True)
        elif child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
    seed_seat_work()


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
        tokens = list(argv or [])
        if args:
            tokens = [*args_to_argv(args), *tokens]
        safe = sandbox_argv(tokens)
        cmd = _ensure_json_flag([binary, name, *safe])
        body = _run_kimoyo(cmd, timeout=timeout)
        body.update({"op": "run", "tool": name})
        return body

    raise ValueError(f"unknown op: {op!r} (want search|describe|run)")
