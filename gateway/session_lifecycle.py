"""Session lifecycle helpers (fresh-claim prepare, recycle, watch-token push/revoke).

Moved verbatim from ``routes/sessions.py`` (behavior unchanged). Route handlers
(lease/acquire/park/recycle endpoints + response models) stay in
``routes/sessions.py`` and import these helpers.
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime
from typing import Any

from fastapi import HTTPException

import runtime
from recording_lifecycle import (
    _finalize_recording,
    _finish_pending_videos,
    _finish_video,
)
from watch_auth import format_utc
from workspace_sync import (
    _WORK_IO_TIMEOUT,
    _cancel_workspace_import,
    _import_workspace_to_session,
    _maybe_auto_export_workspace,
    _perform_seat_state_export,
    _workspace_import_gens,
    _workspace_import_gens_lock,
    _workspace_import_pool,
)

logger = logging.getLogger("computer.gateway")


def _push_watch_token_values(
    *,
    session_id: str,
    seat_id: str | None,
    worker_base_url: str,
    kind: str | None,
    token: str | None,
    expires_at: datetime | None,
) -> bool:
    """Push a desktop view token; best effort (pool logs failures)."""
    if kind != "desktop" or not token:
        return False
    pool = runtime.pool
    assert pool is not None
    ok = pool.push_watch_token(worker_base_url, token, expires_at)
    if ok:
        logger.info(
            "watch token pushed session=%s seat=%s expires_at=%s",
            session_id,
            seat_id,
            format_utc(expires_at),
        )
    return ok


def _push_lease_watch_token(info) -> bool:
    """Push per-lease desktop view token synchronously before returning a lease.

    The worker also enforces the absolute `vnc_token_expires_at` and the reaper
    re-pushes if a worker restarted.
    """
    return _push_watch_token_values(
        session_id=info.session_id,
        seat_id=getattr(info, "seat_id", None),
        worker_base_url=info.worker_base_url,
        kind=getattr(info, "kind", None),
        token=getattr(info, "vnc_token", None),
        expires_at=getattr(info, "vnc_token_expires_at", None),
    )


def _push_slot_watch_token(slot) -> bool:
    return _push_watch_token_values(
        session_id=getattr(slot, "session_id", None) or "-",
        seat_id=getattr(slot, "seat_id", None),
        worker_base_url=slot.base_url,
        kind=getattr(slot, "kind", None),
        token=getattr(slot, "vnc_token", None),
        expires_at=getattr(slot, "vnc_token_expires_at", None),
    )


def _prepare_seat(session_id: str, workspace_id: str | None) -> None:
    """Restore profile (fail-open), start Firefox, import workspace work dir.

    Raises HTTPException when `begin` or the work-dir import fails (fail-closed
    recycle via `_abort_fresh_lease`). Profile restore failures are logged and
    the fresh profile is used instead.
    """
    workspaces = runtime.workspaces
    pool = runtime.pool
    assert workspaces is not None
    assert pool is not None
    restored = False
    restore_attempted = False
    if workspace_id:
        try:
            got = workspaces.get_seat_state(workspace_id)
        except Exception as e:
            logger.warning(
                "seat state read failed session=%s workspace=%s: %s",
                session_id,
                workspace_id,
                e,
            )
            got = None
        if got is not None:
            raw, _entry = got
            restore_attempted = True
            tar_b64 = base64.b64encode(raw).decode("ascii")
            try:
                status, data = pool.proxy_post(
                    session_id,
                    "/session/state/import",
                    {"tar_b64": tar_b64},
                    timeout=_WORK_IO_TIMEOUT,
                    allow_parked=True,
                )
                if status >= 400:
                    raise RuntimeError(f"worker status={status} detail={data}")
                restored = True
            except Exception as e:
                logger.warning(
                    "seat state restore failed (fail-open) session=%s workspace=%s: %s",
                    session_id,
                    workspace_id,
                    e,
                )
    if restore_attempted and not restored:
        pool.set_seat_state_status(session_id, "error")

    begin_body: dict[str, Any] = {}
    slot = pool.held_worker(session_id)
    if (
        slot is not None
        and slot.kind == "desktop"
        and slot.vnc_token
        and slot.vnc_token_expires_at is not None
    ):
        begin_body = {
            "vnc_token": slot.vnc_token,
            "vnc_token_expires_at": format_utc(slot.vnc_token_expires_at),
        }
    status, data = pool.proxy_post(
        session_id,
        "/session/begin",
        begin_body,
        timeout=_WORK_IO_TIMEOUT,
        allow_parked=True,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if not isinstance(data, dict) or data.get("ok") is False:
        raise HTTPException(status_code=502, detail="worker begin failed")

    if workspace_id:
        _import_workspace_to_session(
            session_id, workspace_id, replace=True, allow_parked=True
        )
    if restored:
        pool.set_seat_state_status(session_id, "ready")
    elif not restore_attempted:
        pool.set_seat_state_status(session_id, "none")


def _schedule_prepare_seat(session_id: str, workspace_id: str | None) -> None:
    """Async fresh-claim / restart-resume prepare (state restore + begin + import)."""
    with _workspace_import_gens_lock:
        gen = _workspace_import_gens.get(session_id, 0) + 1
        _workspace_import_gens[session_id] = gen

    def _fail(status: int | None, detail: Any, error: str | None) -> None:
        with _workspace_import_gens_lock:
            if _workspace_import_gens.get(session_id) != gen:
                return
        if status is not None:
            logger.warning(
                "seat prepare failed session=%s workspace=%s status=%s detail=%s",
                session_id,
                workspace_id,
                status,
                detail,
            )
        else:
            logger.warning(
                "seat prepare failed session=%s workspace=%s: %s",
                session_id,
                workspace_id,
                error,
            )
        pool = runtime.pool
        assert pool is not None
        if workspace_id:
            pool.set_workspace_status(session_id, "failed")
        else:
            pool.set_seat_state_status(session_id, "error")
        _abort_fresh_lease(session_id)

    def _run() -> None:
        try:
            _prepare_seat(session_id, workspace_id)
        except HTTPException as e:
            _fail(e.status_code, e.detail, None)
            return
        except Exception as e:
            _fail(None, None, str(e))
            return
        with _workspace_import_gens_lock:
            if _workspace_import_gens.get(session_id) != gen:
                return
        pool = runtime.pool
        assert pool is not None
        if workspace_id and pool.set_workspace_status(session_id, "ready"):
            logger.info(
                "workspace import ready session=%s workspace=%s",
                session_id,
                workspace_id,
            )

    _workspace_import_pool.submit(_run)


def _abort_fresh_lease(session_id: str) -> None:
    """Fail-closed: recycle a just-claimed seat after attach/import failure."""
    _cancel_workspace_import(session_id)
    pool = runtime.pool
    assert pool is not None
    held = pool.held_worker(session_id)
    seat_token = held.seat_token if held else None
    video = pool.take_video_recording(session_id) if held else None
    worker_url = pool.recycle(session_id)
    if worker_url:
        try:
            _finish_video(
                session_id, worker_url=worker_url, handle=video, seat_token=seat_token
            )
            _finish_pending_videos()
        finally:
            pool.flush_pending_destroys()
    try:
        _finalize_recording(session_id)
    except Exception:
        pass
    if worker_url:
        try:
            pool.reset_worker(worker_url, hard=True, seat_token=seat_token)
        except Exception as e:
            logger.warning(
                "reset after failed workspace attach session=%s: %s", session_id, e
            )


def _finish_pending_watch_revocations() -> None:
    """Revoke watch view tokens queued by park / lease-TTL expiry (best effort)."""
    pool = runtime.pool
    assert pool is not None
    for item in pool.drain_watch_revocations():
        ok = pool.revoke_watch_token(
            item.worker_url, token=item.token, seat_token=item.seat_token
        )
        logger.info(
            "watch revocation session=%s worker=%s ok=%s",
            item.session_id,
            item.worker_url,
            ok,
        )


def _recycle_session(
    session_id: str, *, preserve_state_override: bool | None = None
) -> dict:
    _maybe_auto_export_workspace(session_id)
    _cancel_workspace_import(session_id)
    pool = runtime.pool
    assert pool is not None
    # Claim the snapshot transition before the slot leaves the pool (idempotent).
    export = pool.claim_seat_state_export(
        session_id, override=preserve_state_override
    )
    export_ok: bool | None = None
    export_err: str | None = None
    if export is not None:
        export_ok, export_err = _perform_seat_state_export(export)
        if export_ok:
            logger.info(
                "seat state exported session=%s workspace=%s",
                session_id,
                export.workspace_id,
            )
        else:
            logger.warning(
                "seat state export failed session=%s workspace=%s: %s",
                session_id,
                export.workspace_id,
                export_err,
            )
    held = pool.held_worker(session_id)
    seat_token = held.seat_token if held else None
    video = pool.take_video_recording(session_id) if held else None
    worker_url = pool.recycle(session_id)
    if not worker_url:
        raise HTTPException(status_code=404, detail="session not found or expired")
    try:
        # Pull the MP4 before the hard reset wipes worker temp files.
        _finish_video(
            session_id, worker_url=worker_url, handle=video, seat_token=seat_token
        )
        _finish_pending_videos()
    finally:
        # Ephemeral pods deferred by pool.recycle wait for the pull above.
        pool.flush_pending_destroys()
    _finalize_recording(session_id)
    pool.reset_worker(worker_url, hard=True, seat_token=seat_token)
    logger.info("recycled session=%s worker=%s", session_id, worker_url)
    body: dict = {"ok": True, "session_id": session_id, "recycled": True}
    if export is not None:
        body["seat_state_exported"] = bool(export_ok)
        if export_err:
            body["seat_state_error"] = export_err
    return body
