"""Recording journal + screen-video read endpoints (``/v1/recordings/*``)."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

import runtime
import seat_video
from auth import TenantDep
from inventory import SeatKind
from recording import RecordingQuotaExceeded

logger = logging.getLogger("computer.gateway.recordings")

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


def _finish_video(
    session_id: str,
    *,
    worker_url: str,
    handle: tuple[str, int | None] | None,
) -> None:
    """Stop the worker capture, pull the MP4, store it in RecordingStore.

    Non-fatal: any failure is logged and noted in the recording manifest so the
    lease/park/recycle still succeeds.
    """
    if not handle:
        return
    recordings = runtime.recordings
    assert recordings is not None
    recording_id, fps = handle
    try:
        pulled = seat_video.stop_and_pull(worker_url, recording_id=recording_id)
    except seat_video.SeatVideoError as e:
        logger.warning(
            "video stop/pull failed session=%s worker=%s: %s",
            session_id,
            worker_url,
            e,
        )
        _note_video_error(session_id, str(e))
        seat_video.discard_on_worker(worker_url)
        return
    except Exception as e:
        logger.warning(
            "video stop/pull failed session=%s worker=%s: %s",
            session_id,
            worker_url,
            e,
        )
        _note_video_error(session_id, str(e))
        seat_video.discard_on_worker(worker_url)
        return
    try:
        recordings.put_video(
            session_id,
            pulled["data"],
            duration_ms=int(pulled.get("duration_ms") or 0),
            fps=int(fps or seat_video.record_video_fps()),
        )
    except RecordingQuotaExceeded as e:
        logger.warning(
            "video quota exceeded session=%s used=%s limit=%s",
            session_id,
            e.used,
            e.limit,
        )
        _note_video_error(session_id, "recording quota exceeded")
    except ValueError as e:
        logger.warning("video store failed session=%s: %s", session_id, e)
    except Exception as e:
        logger.warning("video store failed session=%s: %s", session_id, e)
        _note_video_error(session_id, str(e))
    finally:
        seat_video.discard_on_worker(worker_url)


def _finish_pending_videos() -> None:
    """Drain captures queued by lease-TTL park / sweep-expire (pull before reset).

    An ephemeral seat's factory handle rides on its finalize item: the pod is
    destroyed only after the pull has finished (and even if the pull failed).
    """
    pool = runtime.pool
    assert pool is not None
    for item in pool.drain_video_finalizes():
        try:
            _finish_video(
                item.session_id,
                worker_url=item.worker_url,
                handle=(item.recording_id, item.fps) if item.recording_id else None,
            )
        finally:
            pool.destroy_ephemeral(item.destroy_handle)


def _note_video_error(session_id: str, error: str) -> None:
    """Best-effort: expose a non-fatal video failure in the recording manifest."""
    recordings = runtime.recordings
    assert recordings is not None
    try:
        recordings.note_video_error(session_id, error)
    except Exception as e:
        logger.warning("video error note failed session=%s: %s", session_id, e)


def _ensure_recording_entry(info, *, tenant_id: str | None) -> bool:
    """Ensure a recording manifest exists (shared id with the journal when on)."""
    recordings = runtime.recordings
    assert recordings is not None
    if recordings.get(info.session_id) is not None:
        return True
    try:
        recordings.start(
            info.session_id,
            kind=info.kind,
            seat_id=info.seat_id or None,
            agent_id=info.agent_id,
            job_id=info.job_id,
            tenant_id=tenant_id,
        )
        return True
    except RecordingQuotaExceeded as e:
        logger.warning(
            "video recording quota session=%s tenant=%s used=%s limit=%s",
            info.session_id,
            tenant_id,
            e.used,
            e.limit,
        )
    except ValueError as e:
        logger.warning(
            "video recording start failed session=%s: %s", info.session_id, e
        )
    return False


def _start_video_for_lease(
    info, *, requested: bool | None, tenant_id: str | None = None
) -> bool:
    """Start worker screen capture when record_video resolves true. Non-fatal."""
    session_id = info.session_id
    pool = runtime.pool
    recordings = runtime.recordings
    assert pool is not None
    assert recordings is not None
    if requested is not None:
        pool.set_video_requested(session_id, bool(requested))
        want = bool(requested)
    else:
        # Reattach / acquire: keep the session's prior record_video opt-in.
        want = pool.get_video_requested(session_id)
    if not want:
        return False
    if info.kind != "desktop":
        logger.warning(
            "record_video is desktop-only session=%s kind=%s",
            session_id,
            info.kind,
        )
        if recordings.get(session_id) is not None:
            _note_video_error(session_id, "video recording is desktop-only")
        return False
    if not _ensure_recording_entry(info, tenant_id=tenant_id):
        return False
    fps = seat_video.record_video_fps()
    try:
        started = seat_video.start_on_worker(
            info.worker_base_url,
            fps=fps,
            max_sec=seat_video.record_video_max_sec(),
            max_bytes=seat_video.record_video_max_bytes(),
        )
    except seat_video.SeatVideoError as e:
        logger.warning(
            "video start failed session=%s seat=%s: %s",
            session_id,
            info.seat_id,
            e,
        )
        _note_video_error(session_id, str(e))
        return False
    except Exception as e:
        logger.warning("video start failed session=%s: %s", session_id, e)
        _note_video_error(session_id, str(e))
        return False
    pool.set_video_recording(
        session_id,
        started["recording_id"],
        fps=int(started.get("fps") or fps),
    )
    return True


def _finalize_recording(session_id: str) -> None:
    pool = runtime.pool
    recordings = runtime.recordings
    assert pool is not None
    assert recordings is not None
    pool.set_recording(session_id, False)
    recordings.finalize(session_id)
