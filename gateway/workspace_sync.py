"""Workspace attach + seat-state snapshot lifecycle (non-HTTP orchestration).

Moved verbatim from ``routes/workspaces.py`` (behavior unchanged): background
import generation tracking, seat work-dir import/mirror, seat-state export
drain, and restart resume. Raises ``HTTPException`` where the route helpers
already did.
"""

from __future__ import annotations

import base64
import concurrent.futures
import logging
import threading
from typing import Any

from fastapi import HTTPException

import runtime
from pool import SeatStateExport
from tenancy import TenantContext
from workspace import WorkspaceNotFound, WorkspaceQuotaExceeded

logger = logging.getLogger("computer.gateway")

_WORK_IO_TIMEOUT = 120.0

# Background seat prepare / workspace import — lease returns before copy finishes.
_workspace_import_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="ws-import"
)
_workspace_import_gens: dict[str, int] = {}
_workspace_import_gens_lock = threading.Lock()


def _perform_seat_state_export(
    item: SeatStateExport,
) -> tuple[bool, str | None]:
    """Snapshot a worker's Firefox profile into its workspace (never raises)."""
    workspaces = runtime.workspaces
    pool = runtime.pool
    assert workspaces is not None
    assert pool is not None
    if item.tenant_id is not None and not workspaces.belongs_to_tenant(
        item.workspace_id, item.tenant_id
    ):
        return False, "workspace not accessible to tenant"
    try:
        status, data = pool.worker_post(
            item.worker_url,
            "/session/state/export",
            {},
            timeout=_WORK_IO_TIMEOUT,
            seat_token=item.seat_token,
        )
    except Exception as e:
        return False, f"worker export request failed: {e}"
    if status >= 400:
        return False, f"worker export failed status={status} detail={data}"
    if not isinstance(data, dict) or not isinstance(data.get("tar_b64"), str):
        return False, "worker export missing tar_b64"
    try:
        raw = base64.b64decode(data["tar_b64"])
    except Exception as e:
        return False, f"invalid tar_b64: {e}"
    sha = data.get("sha256") if isinstance(data.get("sha256"), str) else None
    version = data.get("format_version")
    try:
        fmt_version = int(version) if version is not None else 1
    except (TypeError, ValueError):
        fmt_version = 1
    try:
        workspaces.put_seat_state(
            item.workspace_id,
            raw,
            sha256=sha,
            format_version=fmt_version,
            partial=bool(data.get("partial")),
        )
    except (WorkspaceNotFound, WorkspaceQuotaExceeded, ValueError) as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)
    return True, None


def _finish_seat_state_exports() -> None:
    """Export snapshots queued by the parked-idle sweep, then destroy pods."""
    pool = runtime.pool
    assert pool is not None
    for item in pool.drain_seat_state_exports():
        try:
            ok, err = _perform_seat_state_export(item)
            if ok:
                logger.info(
                    "seat state exported session=%s workspace=%s",
                    item.session_id,
                    item.workspace_id,
                )
            else:
                logger.warning(
                    "seat state export failed session=%s workspace=%s: %s",
                    item.session_id,
                    item.workspace_id,
                    err,
                )
        finally:
            pool.destroy_ephemeral(item.destroy_handle)


def _cancel_workspace_import(session_id: str) -> None:
    """Invalidate in-flight background import for this session."""
    with _workspace_import_gens_lock:
        _workspace_import_gens[session_id] = (
            _workspace_import_gens.get(session_id, 0) + 1
        )


def _require_workspace_ready(session_id: str) -> None:
    """Block act/utility/workspace I/O while async import is in flight."""
    pool = runtime.pool
    assert pool is not None
    status = pool.get_workspace_status(session_id)
    if status == "importing":
        raise HTTPException(
            status_code=409,
            detail={
                "ok": False,
                "error": "workspace import still in progress",
                "code": "workspace_not_ready",
                "workspace_status": status,
            },
        )


def _import_workspace_to_session(
    session_id: str,
    workspace_id: str,
    *,
    replace: bool = True,
    allow_parked: bool = False,
) -> dict[str, Any]:
    """Push workspace artifacts into the seat work dir. Raises HTTPException."""
    workspaces = runtime.workspaces
    pool = runtime.pool
    assert workspaces is not None
    assert pool is not None
    meta = workspaces.get(workspace_id)
    if not meta:
        raise HTTPException(status_code=404, detail="workspace not found")

    files_out: list[dict[str, Any]] = []
    for art in meta.get("artifacts") or []:
        if not isinstance(art, dict):
            continue
        path = art.get("path")
        if not isinstance(path, str):
            continue
        got = workspaces.get_artifact(workspace_id, path)
        if got is None:
            continue
        raw, ctype = got
        files_out.append(
            {
                "path": path,
                "content_b64": base64.b64encode(raw).decode("ascii"),
                "content_type": ctype,
            }
        )

    status, data = pool.proxy_post(
        session_id,
        "/work/import",
        {"files": files_out, "replace": replace},
        timeout=_WORK_IO_TIMEOUT,
        allow_parked=allow_parked,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="worker import failed")
    return data


def _mirror_export_session_to_workspace(
    session_id: str,
    workspace_id: str,
    *,
    allow_parked: bool = False,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Mirror seat work dir into an existing workspace. Raises HTTPException."""
    workspaces = runtime.workspaces
    pool = runtime.pool
    assert workspaces is not None
    assert pool is not None
    status, data = pool.proxy_get(
        session_id,
        "/work/export",
        timeout=timeout if timeout is not None else _WORK_IO_TIMEOUT,
        allow_parked=allow_parked,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="worker export failed")
    files = data.get("files")
    if not isinstance(files, list):
        raise HTTPException(status_code=502, detail="worker export missing files")

    meta = workspaces.get(workspace_id)
    if not meta:
        raise HTTPException(status_code=404, detail="workspace not found")

    mirror_files: list[tuple[str, bytes, str]] = []
    for item in files:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        b64 = item.get("content_b64")
        if not isinstance(path, str) or not isinstance(b64, str):
            continue
        raw = base64.b64decode(b64)
        ctype = str(item.get("content_type") or "application/octet-stream")
        mirror_files.append((path, raw, ctype))
    try:
        meta = workspaces.mirror_artifacts(workspace_id, mirror_files)
    except WorkspaceQuotaExceeded as e:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "workspace_quota_exceeded",
                "message": str(e),
                "used_bytes": e.used,
                "max_bytes": e.limit,
            },
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except WorkspaceNotFound:
        raise HTTPException(status_code=404, detail="workspace not found") from None

    return {
        "ok": True,
        "workspace": meta,
        "exported_files": len(files),
        "seat_work": data.get("seat_work"),
    }


def _maybe_auto_export_workspace(
    session_id: str,
    *,
    ending_only: bool = False,
    timeout: float | None = None,
) -> None:
    """Best-effort mirror into attached workspace before park/recycle/sweep."""
    pool = runtime.pool
    assert pool is not None
    wid, auto = pool.get_workspace_attach(session_id)
    if not auto or not wid:
        return
    status = pool.get_workspace_status(session_id)
    if status == "importing":
        logger.info(
            "workspace auto-export skipped (still importing) session=%s workspace=%s",
            session_id,
            wid,
        )
        return
    try:
        _mirror_export_session_to_workspace(
            session_id, wid, allow_parked=True, timeout=timeout
        )
        logger.info(
            "workspace auto-export session=%s workspace=%s", session_id, wid
        )
    except HTTPException as e:
        logger.warning(
            "workspace auto-export failed session=%s workspace=%s status=%s detail=%s",
            session_id,
            wid,
            e.status_code,
            e.detail,
        )
    except Exception as e:
        logger.warning(
            "workspace auto-export failed session=%s workspace=%s: %s",
            session_id,
            wid,
            e,
        )
    pool.mark_workspace_auto_exported(session_id, ending_only=ending_only)


def _resume_pending_workspace_imports() -> None:
    """Re-run the full fresh-claim prepare for sessions left importing at restart.

    Restores seat state, calls ``/session/begin``, then imports the workspace —
    the same pipeline as ``create_session`` so Firefox and the watch token are
    recovered too, not just the work-dir files.
    """
    from session_lifecycle import _schedule_prepare_seat

    pool = runtime.pool
    assert pool is not None
    pending = pool.sessions_needing_workspace_import()
    for sid, wid in pending:
        logger.info(
            "resume seat prepare session=%s workspace=%s", sid, wid
        )
        _schedule_prepare_seat(sid, wid)


def _require_workspace_access(ctx: TenantContext, workspace_id: str) -> None:
    if ctx.is_ops:
        return
    workspaces = runtime.workspaces
    assert workspaces is not None
    if not workspaces.belongs_to_tenant(workspace_id, ctx.id or "anon"):
        raise HTTPException(status_code=404, detail="workspace not found")
