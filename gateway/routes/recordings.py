"""Recording journal + screen-video read endpoints (``/v1/recordings/*``)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

import runtime
from auth import TenantDep
from inventory import SeatKind

router = APIRouter()


@router.get("/v1/recordings", tags=["recordings"])
def list_recordings(
    ctx: TenantDep,
    job_id: Annotated[str | None, Query()] = None,
    kind: Annotated[SeatKind | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
):
    """List session recording journals (survive park/recycle; TTL via RECORDING_TTL_SEC)."""
    tenant_filter = None if ctx.is_ops else ctx.id
    recordings = runtime.recordings
    assert recordings is not None
    return {
        "recordings": recordings.list(
            job_id=job_id, kind=kind, tenant_id=tenant_filter, limit=limit
        ),
    }


@router.get("/v1/recordings/{session_id}", tags=["recordings"])
def get_recording(session_id: str, ctx: TenantDep):
    """Recording manifest: meta + events (frame paths relative; no embedded base64)."""
    recordings = runtime.recordings
    assert recordings is not None
    if not ctx.is_ops and not recordings.belongs_to_tenant(session_id, ctx.id or ""):
        raise HTTPException(status_code=404, detail="recording not found")
    manifest = recordings.get(session_id)
    if not manifest:
        raise HTTPException(status_code=404, detail="recording not found")
    return manifest


@router.get("/v1/recordings/{session_id}/frames/{name}", tags=["recordings"])
def get_recording_frame(session_id: str, name: str, ctx: TenantDep):
    """Serve a captured PNG frame from a recording journal."""
    recordings = runtime.recordings
    assert recordings is not None
    if not ctx.is_ops and not recordings.belongs_to_tenant(session_id, ctx.id or ""):
        raise HTTPException(status_code=404, detail="frame not found")
    data = recordings.get_frame(session_id, name)
    if data is None:
        raise HTTPException(status_code=404, detail="frame not found")
    return Response(content=data, media_type="image/png")


@router.get("/v1/recordings/{session_id}/video", tags=["recordings"])
def get_recording_video(
    session_id: str,
    ctx: TenantDep,
    segment: Annotated[
        int | None,
        Query(ge=1, description="Leased-interval segment index (default: latest)"),
    ] = None,
):
    """Serve the worker-captured MP4 (tenant-scoped, 404 across tenants)."""
    recordings = runtime.recordings
    assert recordings is not None
    if not ctx.is_ops and not recordings.belongs_to_tenant(session_id, ctx.id or ""):
        raise HTTPException(status_code=404, detail="video not found")
    data = recordings.get_video(session_id, segment=segment)
    if data is None:
        raise HTTPException(status_code=404, detail="video not found")
    return Response(content=data, media_type="video/mp4")
