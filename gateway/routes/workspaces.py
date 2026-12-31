"""Durable workspaces (``/v1/workspaces*``) + session work-dir export/import."""

from __future__ import annotations

import base64
import concurrent.futures
import logging
import threading
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel

import runtime
from auth import TenantDep, _require_session_access
from pool import SeatStateExport
from tenancy import TenantContext
from workspace import ReservedArtifactPath, WorkspaceNotFound, WorkspaceQuotaExceeded

router = APIRouter()

logger = logging.getLogger("computer.gateway")

_WORK_IO_TIMEOUT = 120.0

# Background workspace import (Phase 1b) — lease returns before copy finishes.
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


def _schedule_workspace_import(session_id: str, workspace_id: str) -> None:
    """Start background import; ignore completion if session was recycled/cancelled."""
    from routes.sessions import _abort_fresh_lease

    with _workspace_import_gens_lock:
        gen = _workspace_import_gens.get(session_id, 0) + 1
        _workspace_import_gens[session_id] = gen

    def _run() -> None:
        pool = runtime.pool
        assert pool is not None
        try:
            # allow_parked: soft-park mid-import / restart resume must still finish.
            _import_workspace_to_session(
                session_id, workspace_id, replace=True, allow_parked=True
            )
        except HTTPException as e:
            with _workspace_import_gens_lock:
                if _workspace_import_gens.get(session_id) != gen:
                    return
            logger.warning(
                "workspace import failed session=%s workspace=%s status=%s detail=%s",
                session_id,
                workspace_id,
                e.status_code,
                e.detail,
            )
            pool.set_workspace_status(session_id, "failed")
            _abort_fresh_lease(session_id)
            return
        except Exception as e:
            with _workspace_import_gens_lock:
                if _workspace_import_gens.get(session_id) != gen:
                    return
            logger.warning(
                "workspace import failed session=%s workspace=%s: %s",
                session_id,
                workspace_id,
                e,
            )
            pool.set_workspace_status(session_id, "failed")
            _abort_fresh_lease(session_id)
            return

        with _workspace_import_gens_lock:
            if _workspace_import_gens.get(session_id) != gen:
                return
        if pool.set_workspace_status(session_id, "ready"):
            logger.info(
                "workspace import ready session=%s workspace=%s",
                session_id,
                workspace_id,
            )

    _workspace_import_pool.submit(_run)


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
    """Re-queue imports left as importing after gateway restart."""
    pool = runtime.pool
    assert pool is not None
    pending = pool.sessions_needing_workspace_import()
    for sid, wid in pending:
        logger.info(
            "resume workspace import session=%s workspace=%s", sid, wid
        )
        _schedule_workspace_import(sid, wid)


# --- Workspaces (durable artifacts) -----------------------------------------


class WorkspaceCreateBody(BaseModel):
    label: str | None = None


class WorkspaceForkBody(BaseModel):
    label: str | None = None


def _require_workspace_access(ctx: TenantContext, workspace_id: str) -> None:
    if ctx.is_ops:
        return
    workspaces = runtime.workspaces
    assert workspaces is not None
    if not workspaces.belongs_to_tenant(workspace_id, ctx.id or "anon"):
        raise HTTPException(status_code=404, detail="workspace not found")


@router.post("/v1/workspaces", tags=["workspaces"])
def create_workspace(ctx: TenantDep, body: WorkspaceCreateBody = WorkspaceCreateBody()):
    """Create an empty durable workspace (forkable artifact backpack)."""
    tenant_id = None if ctx.is_ops else (ctx.id or "anon")
    workspaces = runtime.workspaces
    assert workspaces is not None
    try:
        return workspaces.create(tenant_id=tenant_id, label=body.label)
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


@router.get("/v1/workspaces", tags=["workspaces"])
def list_workspaces(
    ctx: TenantDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
):
    tenant_filter = None if ctx.is_ops else (ctx.id or "anon")
    workspaces = runtime.workspaces
    assert workspaces is not None
    return {"workspaces": workspaces.list(tenant_id=tenant_filter, limit=limit)}


@router.get("/v1/workspaces/{workspace_id}", tags=["workspaces"])
def get_workspace(workspace_id: str, ctx: TenantDep):
    _require_workspace_access(ctx, workspace_id)
    workspaces = runtime.workspaces
    assert workspaces is not None
    meta = workspaces.get(workspace_id)
    if not meta:
        raise HTTPException(status_code=404, detail="workspace not found")
    return meta


@router.get("/v1/workspaces/{workspace_id}/artifacts", tags=["workspaces"])
def list_workspace_artifacts(workspace_id: str, ctx: TenantDep):
    _require_workspace_access(ctx, workspace_id)
    workspaces = runtime.workspaces
    assert workspaces is not None
    meta = workspaces.get(workspace_id)
    if not meta:
        raise HTTPException(status_code=404, detail="workspace not found")
    return {
        "id": meta["id"],
        "artifacts": meta.get("artifacts") or [],
        "bytes": meta.get("bytes") or 0,
        "max_bytes": meta.get("max_bytes"),
    }


@router.get("/v1/workspaces/{workspace_id}/artifacts/{path:path}", tags=["workspaces"])
def get_workspace_artifact(workspace_id: str, path: str, ctx: TenantDep):
    _require_workspace_access(ctx, workspace_id)
    workspaces = runtime.workspaces
    assert workspaces is not None
    try:
        got = workspaces.get_artifact(workspace_id, path)
    except ReservedArtifactPath as e:
        raise HTTPException(status_code=404, detail="artifact not found") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if got is None:
        raise HTTPException(status_code=404, detail="artifact not found")
    data, ctype = got
    return Response(content=data, media_type=ctype)


@router.post("/v1/workspaces/{workspace_id}/fork", tags=["workspaces"])
def fork_workspace(
    workspace_id: str,
    ctx: TenantDep,
    body: WorkspaceForkBody = WorkspaceForkBody(),
):
    """Eager-copy workspace into a new id (does not mutate the parent)."""
    _require_workspace_access(ctx, workspace_id)
    workspaces = runtime.workspaces
    assert workspaces is not None
    try:
        return workspaces.fork(workspace_id, label=body.label)
    except WorkspaceNotFound:
        raise HTTPException(status_code=404, detail="workspace not found")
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


@router.delete("/v1/workspaces/{workspace_id}", tags=["workspaces"])
def delete_workspace(workspace_id: str, ctx: TenantDep):
    _require_workspace_access(ctx, workspace_id)
    workspaces = runtime.workspaces
    assert workspaces is not None
    if not workspaces.delete(workspace_id):
        raise HTTPException(status_code=404, detail="workspace not found")
    return {"ok": True, "id": workspace_id}


class SessionWorkspaceExportBody(BaseModel):
    """Export leased seat work dir into a durable workspace."""

    workspace_id: str | None = None  # omit → create new
    label: str | None = None


class SessionWorkspaceImportBody(BaseModel):
    workspace_id: str
    replace: bool = True  # wipe SEAT_WORK_DIR before write (no seed)


@router.post("/v1/sessions/{session_id}/workspace/export", tags=["workspaces"])
def session_workspace_export(
    session_id: str,
    ctx: TenantDep,
    body: SessionWorkspaceExportBody = SessionWorkspaceExportBody(),
):
    """Copy SEAT_WORK_DIR from the leased worker into a workspace (create or existing)."""
    _require_session_access(ctx, session_id)
    _require_workspace_ready(session_id)
    if body.workspace_id:
        _require_workspace_access(ctx, body.workspace_id)
        return _mirror_export_session_to_workspace(session_id, body.workspace_id)

    # Create new workspace then mirror seat into it.
    pool = runtime.pool
    workspaces = runtime.workspaces
    assert pool is not None
    assert workspaces is not None
    status, data = pool.proxy_get(
        session_id, "/work/export", timeout=_WORK_IO_TIMEOUT
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="worker export failed")
    files = data.get("files")
    if not isinstance(files, list):
        raise HTTPException(status_code=502, detail="worker export missing files")

    tenant_id = None if ctx.is_ops else (ctx.id or "anon")
    try:
        meta = workspaces.create(tenant_id=tenant_id, label=body.label)
        wid = str(meta["id"])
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
        meta = workspaces.mirror_artifacts(wid, mirror_files)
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

    return {
        "ok": True,
        "workspace": meta,
        "exported_files": len(files),
        "seat_work": data.get("seat_work"),
    }


@router.post("/v1/sessions/{session_id}/workspace/import", tags=["workspaces"])
def session_workspace_import(
    session_id: str,
    ctx: TenantDep,
    body: SessionWorkspaceImportBody,
):
    """Load a workspace into the leased seat work dir (respects SEAT_WORK_MAX_BYTES)."""
    _require_session_access(ctx, session_id)
    _require_workspace_ready(session_id)
    _require_workspace_access(ctx, body.workspace_id)
    data = _import_workspace_to_session(
        session_id, body.workspace_id, replace=body.replace
    )
    return {
        "ok": True,
        "workspace_id": body.workspace_id,
        "import": data,
    }
