"""Durable workspaces (``/v1/workspaces*``) + session work-dir export/import."""

from __future__ import annotations

import base64
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel

import runtime
from auth import TenantDep, _require_session_access
from workspace import ReservedArtifactPath, WorkspaceNotFound, WorkspaceQuotaExceeded
from workspace_sync import (
    _WORK_IO_TIMEOUT,
    _import_workspace_to_session,
    _mirror_export_session_to_workspace,
    _require_workspace_access,
    _require_workspace_ready,
)

router = APIRouter()

# --- Workspaces (durable artifacts) -----------------------------------------


class WorkspaceCreateBody(BaseModel):
    label: str | None = None


class WorkspaceForkBody(BaseModel):
    label: str | None = None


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
