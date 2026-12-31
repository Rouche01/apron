"""Session lifecycle, observe/act proxy, and watch-control endpoints (``/v1/sessions*``)."""

from __future__ import annotations

import base64
import logging
from datetime import datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field

import runtime
import seat_video
from auth import TenantDep, _require_session_access
from inventory import SeatKind
from pool import SeatPinError, WorkspaceStatus
from providers.base import CloudPhoneProviderError
from recording import RecordingQuotaExceeded, resolve_record_flag
from routes.recordings import (
    _ensure_recording_entry,
    _finalize_recording,
    _finish_pending_videos,
    _finish_video,
    _note_video_error,
    _start_video_for_lease,
)
from routes.workspaces import (
    _WORK_IO_TIMEOUT,
    _cancel_workspace_import,
    _import_workspace_to_session,
    _maybe_auto_export_workspace,
    _perform_seat_state_export,
    _require_workspace_access,
    _require_workspace_ready,
    _workspace_import_gens,
    _workspace_import_gens_lock,
    _workspace_import_pool,
)
from wallet import WalletLedgerError, format_usd
from watch_auth import (
    DEFAULT_CONTROL_CODE_TTL_SEC,
    DEFAULT_CONTROL_TTL_SEC,
    format_utc,
    generate_control_code,
    hash_control_code,
)
from workers.base import WorkerFactoryError

router = APIRouter()

logger = logging.getLogger("computer.gateway")


class LeaseRequest(BaseModel):
    agent_id: str | None = None
    job_id: str | None = None
    ttl_sec: int | None = Field(default=None, ge=30, le=86400)
    kind: SeatKind = Field(
        default="desktop",
        description="Seat kind to lease: desktop (default) or phone",
    )
    seat_id: str | None = Field(
        default=None,
        description=(
            "Exact seat pin. Required to use a physical phone seat; "
            "without it, kind=phone claims cloud seats only."
        ),
    )
    record: bool | None = Field(
        default=None,
        description=(
            "Opt-in session recording journal (screenshots/actions). "
            "When omitted, uses RECORD_SESSIONS_DEFAULT."
        ),
    )
    record_video: bool | None = Field(
        default=None,
        description=(
            "Desktop only: record the seat screen (worker-side ffmpeg x11grab) "
            "for each leased interval; stored under /v1/recordings/{id}/video. "
            "Default off."
        ),
    )
    workspace_id: str | None = Field(
        default=None,
        description=(
            "Desktop only: after a fresh free claim, stash this durable workspace and "
            "import into SEAT_WORK_DIR in the background (replace=true). "
            "Lease returns immediately with workspace_status=importing. "
            "Reattach (job_id / parked pin) skips import."
        ),
    )
    new_seat: bool = Field(
        default=False,
        description=(
            "Skip parked-seat reattach for job_id and claim a fresh seat "
            "(use with seat_id overrides or to force a clean seat)."
        ),
    )
    workspace_auto_export: bool = Field(
        default=False,
        description=(
            "When true with workspace_id on a fresh attach, mirror-export into that "
            "same id on soft park / recycle (never creates a new workspace)."
        ),
    )
    preserve_state: bool | None = Field(
        default=None,
        description=(
            "Desktop only, requires workspace_id: opt-in snapshot of the Firefox "
            "profile (cookies, logins, tabs) into the workspace on recycle / "
            "parked-idle sweep, restored on the next fresh lease of that workspace. "
            "Persists browser credentials in the workspace — off by default."
        ),
    )
    seat_work_max_bytes: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Desktop: require a seat whose SEAT_WORK_MAX_BYTES capacity is at least "
            "this large. Undersized warm seats are skipped; may lease-burst with "
            "injected SEAT_WORK_MAX_BYTES when burst is enabled."
        ),
    )


class LeaseResponse(BaseModel):
    session_id: str
    api_base: str
    vnc_url: str
    vnc_token: str | None = None
    vnc_token_expires_at: datetime | None = None
    expires_at: datetime
    kind: SeatKind = "desktop"
    seat_id: str | None = None
    agent_id: str | None = None
    job_id: str | None = None
    recording: bool = False
    record_video: bool = False
    workspace_id: str | None = None
    workspace_status: WorkspaceStatus = "none"
    preserve_state: bool = False
    seat_state_status: str = "none"
    seat_work_max_bytes: int | None = None


class HeartbeatRequest(BaseModel):
    ttl_sec: int | None = Field(default=None, ge=30, le=86400)


class AcquireRequest(BaseModel):
    ttl_sec: int | None = Field(default=None, ge=30, le=86400)
    agent_id: str | None = None


class ActionBody(BaseModel):
    type: str
    x: int | None = None
    y: int | None = None
    x1: int | None = None
    y1: int | None = None
    x2: int | None = None
    y2: int | None = None
    text: str | None = None
    direction: str = "down"
    amount: int = 3
    duration_ms: int | None = None
    settle_ms: int | None = None
    package: str | None = None
    uri: str | None = None
    ref: str | None = None


class UtilityBody(BaseModel):
    """Kimoyo-shaped seat utilities (desktop spike). Phone → 404."""

    op: str
    query: str | None = None
    tool: str | None = None
    argv: list[str] | None = None
    args: dict[str, Any] | None = None


def _api_base(session_id: str) -> str:
    return f"{runtime.PUBLIC_BASE}/v1/sessions/{session_id}"


def _lease_response(info) -> LeaseResponse:
    status = getattr(info, "workspace_status", None) or "none"
    if status not in ("none", "importing", "ready", "failed"):
        status = "none"
    seat_status = getattr(info, "seat_state_status", None) or "none"
    if seat_status not in ("none", "restoring", "ready", "error"):
        seat_status = "none"
    return LeaseResponse(
        session_id=info.session_id,
        api_base=_api_base(info.session_id),
        vnc_url=info.vnc_url,
        vnc_token=getattr(info, "vnc_token", None),
        vnc_token_expires_at=getattr(info, "vnc_token_expires_at", None),
        expires_at=info.expires_at,
        kind=info.kind,
        seat_id=info.seat_id or None,
        agent_id=info.agent_id,
        job_id=info.job_id,
        recording=bool(getattr(info, "recording", False)),
        record_video=bool(getattr(info, "record_video", False)),
        workspace_id=getattr(info, "workspace_id", None) or None,
        workspace_status=cast(WorkspaceStatus, status),
        preserve_state=bool(getattr(info, "preserve_state", False)),
        seat_state_status=seat_status,
        seat_work_max_bytes=getattr(info, "seat_work_max_bytes", None),
    )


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
    video = pool.take_video_recording(session_id) if held else None
    worker_url = pool.recycle(session_id)
    if worker_url:
        try:
            _finish_video(session_id, worker_url=worker_url, handle=video)
            _finish_pending_videos()
        finally:
            pool.flush_pending_destroys()
    try:
        _finalize_recording(session_id)
    except Exception:
        pass
    if worker_url:
        try:
            pool.reset_worker(worker_url, hard=True)
        except Exception as e:
            logger.warning(
                "reset after failed workspace attach session=%s: %s", session_id, e
            )


def _finish_pending_watch_revocations() -> None:
    """Revoke watch view tokens queued by park / lease-TTL expiry (best effort)."""
    pool = runtime.pool
    assert pool is not None
    for item in pool.drain_watch_revocations():
        ok = pool.revoke_watch_token(item.worker_url, token=item.token)
        logger.info(
            "watch revocation session=%s worker=%s ok=%s",
            item.session_id,
            item.worker_url,
            ok,
        )


def _start_recording_for_lease(
    info, *, record: bool | None, tenant_id: str | None = None
) -> bool:
    """Create journal + set slot flag when record resolves true. Returns recording on."""
    pool = runtime.pool
    recordings = runtime.recordings
    assert pool is not None
    assert recordings is not None
    if not resolve_record_flag(record):
        pool.set_recording(info.session_id, False)
        return False
    try:
        recordings.start(
            info.session_id,
            kind=info.kind,
            seat_id=info.seat_id or None,
            agent_id=info.agent_id,
            job_id=info.job_id,
            tenant_id=tenant_id,
        )
    except RecordingQuotaExceeded as e:
        logger.warning(
            "recording quota session=%s tenant=%s used=%s limit=%s",
            info.session_id,
            tenant_id,
            e.used,
            e.limit,
        )
        pool.set_recording(info.session_id, False)
        return False
    except ValueError as e:
        logger.warning("recording start failed session=%s: %s", info.session_id, e)
        pool.set_recording(info.session_id, False)
        return False
    pool.set_recording(info.session_id, True)
    return True


@router.post("/v1/sessions", response_model=LeaseResponse, tags=["sessions"])
def create_session(
    ctx: TenantDep,
    body: LeaseRequest = LeaseRequest(),
    x_job_id: Annotated[str | None, Header()] = None,
):
    """Lease a free worker of the requested kind, or reattach a parked seat when job_id matches.

    Phone without seat_id uses cloud seats only; pass seat_id to pin a physical (or any) seat.
    Optional workspace_id (desktop): background import after a fresh free claim;
    lease returns with workspace_status=importing (fail-closed recycle if import fails).
    """
    pool = runtime.pool
    workspaces = runtime.workspaces
    assert pool is not None
    assert workspaces is not None
    job_id = body.job_id or x_job_id
    kind: SeatKind = body.kind
    workspace_id = (body.workspace_id or "").strip() or None
    preserve_state = bool(body.preserve_state) if body.preserve_state is not None else False
    if workspace_id and kind == "phone":
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "workspace_id is desktop-only",
                "code": "workspace_phone_unsupported",
            },
        )
    if preserve_state and kind == "phone":
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "preserve_state is desktop-only",
                "code": "preserve_state_phone_unsupported",
            },
        )
    if preserve_state and not workspace_id:
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "preserve_state requires workspace_id",
                "code": "preserve_state_requires_workspace",
            },
        )
    # Validate workspace before claim so we do not burn a seat on 404.
    if workspace_id:
        _require_workspace_access(ctx, workspace_id)
        if not workspaces.get(workspace_id):
            raise HTTPException(status_code=404, detail="workspace not found")
    allowed = ctx.allowed_seat_ids()
    tenant_id = None if ctx.is_ops else ctx.id
    parked_ttl_sec = None if ctx.is_ops else ctx.parked_ttl_sec
    ttl_sec = ctx.clamp_ttl_sec(body.ttl_sec)
    if (
        tenant_id
        and ctx.max_concurrent_leases is not None
        and not pool.tenant_lease_is_reattach(
            tenant_id, kind=kind, job_id=job_id, seat_id=body.seat_id
        )
        and pool.tenant_held_count(tenant_id) >= ctx.max_concurrent_leases
    ):
        raise HTTPException(
            status_code=429,
            detail={
                "ok": False,
                "error": "tenant concurrent lease cap reached",
                "code": "tenant_lease_cap",
                "tenant_id": tenant_id,
                "held": pool.tenant_held_count(tenant_id),
                "max_concurrent_leases": ctx.max_concurrent_leases,
            },
        )
    # Prepaid wallet gate: block new leases below the reserve. Ops / OSS /
    # self-host (wallet off), tenants without wallet activity, and parked-seat
    # reattach are exempt; running leases are never killed.
    if runtime.wallet is not None and tenant_id:
        try:
            balance, has_wallet_activity = runtime.wallet.balance_and_activity(tenant_id)
        except WalletLedgerError as e:
            logger.warning("wallet unavailable for lease gate: %s", e)
            raise HTTPException(
                status_code=503,
                detail={
                    "ok": False,
                    "error": "wallet ledger unavailable",
                    "code": "wallet_unavailable",
                },
            ) from e
        if ctx.shared_pool or has_wallet_activity:
            # Probe reattach only for enforced tenants (subscription tenants
            # with no wallet activity skip both the probe and the gate).
            if not pool.tenant_lease_is_reattach(
                tenant_id, kind=kind, job_id=job_id, seat_id=body.seat_id
            ):
                reserve = (
                    runtime.wallet_rates.min_lease_reserve_micro_usd()
                    if runtime.wallet_rates is not None
                    else 0
                )
                insufficient = (
                    balance < reserve if reserve > 0 else balance <= 0
                )
                if insufficient:
                    raise HTTPException(
                        status_code=402,
                        detail={
                            "ok": False,
                            "error": "insufficient balance",
                            "code": "insufficient_balance",
                            "balance_micro_usd": balance,
                            "balance_usd": format_usd(balance),
                            "reserve_usd": format_usd(reserve),
                            "topup_endpoint": f"{runtime.PUBLIC_BASE}/v1/billing/topup",
                        },
                    )
    try:
        info = pool.lease(
            agent_id=body.agent_id,
            job_id=job_id,
            ttl_sec=ttl_sec,
            kind=kind,
            seat_id=body.seat_id,
            allowed_seat_ids=allowed,
            tenant_id=tenant_id,
            parked_ttl_sec=parked_ttl_sec,
            seat_work_max_bytes=body.seat_work_max_bytes,
            workspace_id=workspace_id,
            new_seat=bool(body.new_seat),
            preserve_state=preserve_state,
        )
    except SeatPinError as e:
        status = {
            "seat_not_found": 404,
            "seat_kind_mismatch": 400,
            "seat_busy": 409,
            "seat_work_too_small": 400,
        }.get(e.code, 400)
        raise HTTPException(
            status_code=status,
            detail={
                "ok": False,
                "error": str(e),
                "kind": kind,
                "code": e.code,
                "seat_id": body.seat_id,
            },
        ) from e
    except CloudPhoneProviderError as e:
        detail: dict = {
            "ok": False,
            "error": str(e),
            "kind": kind,
            "code": e.code,
        }
        if e.retry_after_seconds is not None:
            detail["retry_after_seconds"] = e.retry_after_seconds
        raise HTTPException(status_code=503, detail=detail) from e
    except WorkerFactoryError as e:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": str(e),
                "kind": kind,
                "code": e.code or "burst_failed",
                "burst_max": pool.burst_max_for(kind),
                "burst_in_use": pool.burst_count_for(kind),
            },
        ) from e
    if not info:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": f"no free {kind} workers",
                "kind": kind,
                "free": pool.free_count(),
                "free_for_kind": pool.free_count_for(kind),
                "claimable_free_for_kind": pool.claimable_free_count_for(kind),
                "parked": pool.parked_count(),
                "burst_max": pool.burst_max_for(kind),
                "burst_in_use": pool.burst_count_for(kind),
            },
        )
    # Synchronous per-lease watch token push (before begin / lease response).
    if info.kind == "desktop":
        _push_lease_watch_token(info)
    recording = _start_recording_for_lease(
        info, record=body.record, tenant_id=tenant_id
    )
    info.recording = recording
    video_recording = _start_video_for_lease(
        info, requested=body.record_video, tenant_id=tenant_id
    )
    info.record_video = video_recording

    # Fresh free claim + workspace_id → stash + async prepare (do not block lease).
    if workspace_id and not info.reattached:
        pool.set_workspace_attach(
            info.session_id,
            workspace_id,
            auto_export=bool(body.workspace_auto_export),
            status="importing",
        )
        info.workspace_id = workspace_id
        info.workspace_auto_export = bool(body.workspace_auto_export)
        info.workspace_status = "importing"
    elif info.reattached:
        # Echo whatever survived park (LeaseState); ignore request workspace_id.
        attached, auto = pool.get_workspace_attach(info.session_id)
        info.workspace_id = attached
        info.workspace_auto_export = auto
        info.workspace_status = pool.get_workspace_status(info.session_id)
    if not info.reattached and info.kind == "desktop":
        # Lazy Firefox start + optional profile restore on every fresh desktop claim.
        initial_state_status = "none"
        if workspace_id:
            try:
                meta = workspaces.get(workspace_id) or {}
                if meta.get("seat_state"):
                    initial_state_status = "restoring"
            except Exception:
                pass
        pool.set_seat_state_status(info.session_id, initial_state_status)
        info.seat_state_status = initial_state_status
        _schedule_prepare_seat(info.session_id, workspace_id)

    logger.info(
        "leased session=%s kind=%s seat=%s agent=%s job=%s worker=%s recording=%s "
        "record_video=%s workspace=%s status=%s auto_export=%s preserve_state=%s "
        "seat_state=%s tenant=%s",
        info.session_id,
        info.kind,
        info.seat_id,
        info.agent_id,
        info.job_id,
        info.worker_base_url,
        recording,
        video_recording,
        info.workspace_id or "-",
        getattr(info, "workspace_status", "none"),
        info.workspace_auto_export,
        getattr(info, "preserve_state", False),
        getattr(info, "seat_state_status", "none"),
        tenant_id or "-",
    )
    return _lease_response(info)


@router.post("/v1/sessions/{session_id}/heartbeat", response_model=LeaseResponse, tags=["sessions"])
def heartbeat(session_id: str, ctx: TenantDep, body: HeartbeatRequest = HeartbeatRequest()):
    _require_session_access(ctx, session_id)
    pool = runtime.pool
    assert pool is not None
    info = pool.heartbeat(session_id, ttl_sec=ctx.clamp_ttl_sec(body.ttl_sec))
    if not info:
        raise HTTPException(status_code=404, detail="session not found or expired")
    if info.kind == "desktop" and getattr(info, "vnc_token", None):
        _push_lease_watch_token(info)
    return _lease_response(info)


@router.post("/v1/sessions/{session_id}/acquire", response_model=LeaseResponse, tags=["sessions"])
def acquire_session(
    session_id: str,
    ctx: TenantDep,
    body: AcquireRequest = AcquireRequest(),
):
    """Re-lease a parked desktop by session_id (serial same-job leases)."""
    _require_session_access(ctx, session_id)
    pool = runtime.pool
    assert pool is not None
    result = pool.acquire(
        session_id,
        ttl_sec=ctx.clamp_ttl_sec(body.ttl_sec),
        agent_id=body.agent_id,
    )
    if result.error == "not_found":
        raise HTTPException(status_code=404, detail="session not found or expired")
    if result.error == "already_leased":
        raise HTTPException(status_code=409, detail="session already leased")
    assert result.info is not None
    tenant_id = None if ctx.is_ops else ctx.id
    result.info.record_video = _start_video_for_lease(
        result.info, requested=None, tenant_id=tenant_id
    )
    _push_lease_watch_token(result.info)
    logger.info(
        "acquired session=%s worker=%s record_video=%s",
        session_id,
        result.info.worker_base_url,
        result.info.record_video,
    )
    return _lease_response(result.info)


@router.delete("/v1/sessions/{session_id}", tags=["sessions"])
def delete_session(
    session_id: str,
    ctx: TenantDep,
    recycle: Annotated[bool, Query(description="Wipe Firefox and free the worker")] = False,
    preserve_state: Annotated[
        bool | None,
        Query(
            description=(
                "Override the lease-time preserve_state flag for this recycle "
                "export (requires an attached workspace_id)"
            )
        ),
    ] = None,
):
    """Soft release parks the warm seat. Pass recycle=true to wipe and free."""
    _require_session_access(ctx, session_id)
    if recycle:
        return _recycle_session(
            session_id, preserve_state_override=preserve_state
        )
    _maybe_auto_export_workspace(session_id)
    pool = runtime.pool
    assert pool is not None
    info = pool.release(session_id)
    if not info:
        raise HTTPException(status_code=404, detail="session not found or expired")
    # Desktop soft park: revoke the watch token on the worker (queued by release).
    if info.kind == "desktop":
        _finish_pending_watch_revocations()
    # Park ends the video segment: stop + pull + store before finalizing.
    video = pool.take_video_recording(session_id)
    _finish_video(session_id, worker_url=info.worker_base_url, handle=video)
    _finalize_recording(session_id)
    # Phone: soft force-stop on park (keep app data). Desktop park stays warm (no reset).
    if info.kind == "phone":
        pool.reset_worker(info.worker_base_url, hard=False)
    logger.info(
        "parked session=%s kind=%s worker=%s",
        session_id,
        info.kind,
        info.worker_base_url,
    )
    return {"ok": True, "session_id": session_id, "parked": True}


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
    video = pool.take_video_recording(session_id) if held else None
    worker_url = pool.recycle(session_id)
    if not worker_url:
        raise HTTPException(status_code=404, detail="session not found or expired")
    try:
        # Pull the MP4 before the hard reset wipes worker temp files.
        _finish_video(session_id, worker_url=worker_url, handle=video)
        _finish_pending_videos()
    finally:
        # Ephemeral pods deferred by pool.recycle wait for the pull above.
        pool.flush_pending_destroys()
    _finalize_recording(session_id)
    pool.reset_worker(worker_url, hard=True)
    logger.info("recycled session=%s worker=%s", session_id, worker_url)
    body: dict = {"ok": True, "session_id": session_id, "recycled": True}
    if export is not None:
        body["seat_state_exported"] = bool(export_ok)
        if export_err:
            body["seat_state_error"] = export_err
    return body


class WatchControlBody(BaseModel):
    """Arm a one-time watch control code (does NOT enable x11vnc interaction)."""

    enabled: bool = Field(
        description=(
            "true: arm a short one-time control code for this leased desktop "
            "(entered in the watch overlay to enable interaction); "
            "false: revoke/disable any armed or active control."
        )
    )
    ttl_sec: int | None = Field(
        default=None,
        ge=30,
        le=3600,
        description=(
            "Control-active TTL once the overlay activates the code "
            f"(default {DEFAULT_CONTROL_TTL_SEC}s; capped by lease expiry)."
        ),
    )


def _watch_control_access_error(error: str | None) -> HTTPException | None:
    if error == "not_found":
        return HTTPException(status_code=404, detail="session not found or expired")
    if error == "not_desktop":
        return HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "watch control is desktop-only",
                "code": "watch_control_desktop_only",
            },
        )
    return None


@router.post("/v1/sessions/{session_id}/watch-control", tags=["sessions"])
def watch_control(
    session_id: str, ctx: TenantDep, body: WatchControlBody
):
    """Arm a one-time control code or disable watch control (arm-code semantics).

    `enabled: true` issues a short human-typeable code, stores only its SHA-256
    hash + expiry on the lease slot, pushes hash+expiry to the worker, and
    returns the plain code once. It does NOT enable interactive x11vnc: the
    overlay must present the code to the worker to activate control for
    `ttl_sec` (single-use; re-arm to re-enable). `enabled: false` clears the
    armed/active control and tells the worker to revert to view-only.
    """
    _require_session_access(ctx, session_id)
    pool = runtime.pool
    assert pool is not None
    tenant_id = None if ctx.is_ops else ctx.id
    if not body.enabled:
        result = pool.disable_watch_control(session_id)
        err = _watch_control_access_error(result.error)
        if err is not None:
            raise err
        target = result.target
        assert target is not None
        ok = pool.push_watch_control(target.worker_url, {"enabled": False})
        logger.info(
            "watch control disabled session=%s seat=%s tenant=%s worker_ok=%s",
            session_id,
            target.seat_id,
            tenant_id or "-",
            ok,
        )
        return {"ok": True, "enabled": False, "session_id": session_id}

    ttl_sec = (
        body.ttl_sec if body.ttl_sec is not None else DEFAULT_CONTROL_TTL_SEC
    )
    code = generate_control_code()
    code_hash = hash_control_code(code)
    arm_result = pool.arm_watch_control(
        session_id,
        code_hash=code_hash,
        ttl_sec=ttl_sec,
        code_ttl_sec=DEFAULT_CONTROL_CODE_TTL_SEC,
    )
    err = _watch_control_access_error(arm_result.error)
    if err is not None:
        raise err
    arm = arm_result.arm
    assert arm is not None
    worker_body = {
        "enabled": True,
        "vnc_control_code_hash": arm.code_hash,
        "vnc_control_code_expires_at": format_utc(arm.code_expires_at),
        "vnc_control_until": format_utc(arm.control_until),
        "ttl_sec": arm.ttl_sec,
    }
    ok = pool.push_watch_control(arm.worker_url, worker_body)
    if not ok:
        # Fail closed on arm: a code the worker did not receive cannot activate.
        pool.disable_watch_control(session_id, expected_hash=arm.code_hash)
        logger.warning(
            "watch control arm failed session=%s seat=%s tenant=%s worker=%s",
            session_id,
            arm.seat_id,
            tenant_id or "-",
            arm.worker_url,
        )
        raise HTTPException(
            status_code=502,
            detail={
                "ok": False,
                "error": "worker rejected watch control arm",
                "code": "watch_control_push_failed",
            },
        )
    logger.info(
        "watch control armed session=%s seat=%s tenant=%s expires_at=%s "
        "code_expires_at=%s ttl_sec=%s",
        session_id,
        arm.seat_id,
        tenant_id or "-",
        format_utc(arm.control_until),
        format_utc(arm.code_expires_at),
        arm.ttl_sec,
    )
    return {
        "ok": True,
        "enabled": True,
        "session_id": session_id,
        "control_code": code,
        "expires_at": format_utc(arm.control_until),
        "code_expires_at": format_utc(arm.code_expires_at),
        "ttl_sec": arm.ttl_sec,
    }


class RecycleBody(BaseModel):
    preserve_state: bool | None = Field(
        default=None,
        description=(
            "Override the lease-time preserve_state flag for this recycle "
            "export (requires an attached workspace_id)"
        ),
    )


@router.post("/v1/sessions/{session_id}/recycle", tags=["sessions"])
def recycle_session(
    session_id: str, ctx: TenantDep, body: RecycleBody | None = None
):
    """Wipe Firefox and free the worker (from leased or parked)."""
    _require_session_access(ctx, session_id)
    override = body.preserve_state if body is not None else None
    return _recycle_session(session_id, preserve_state_override=override)


@router.get("/v1/sessions/{session_id}/screenshot", tags=["observe"])
def screenshot(
    session_id: str,
    ctx: TenantDep,
    max_width: int | None = Query(default=None, ge=1, le=8192),
    scale: float | None = Query(default=None, gt=0, le=1),
):
    _require_session_access(ctx, session_id)
    query = []
    if max_width is not None:
        query.append(f"max_width={max_width}")
    if scale is not None:
        query.append(f"scale={scale}")
    pool = runtime.pool
    recordings = runtime.recordings
    assert pool is not None
    assert recordings is not None
    worker_path = "/screenshot" + ("?" + "&".join(query) if query else "")
    status, data = pool.proxy_get(session_id, worker_path)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if pool.is_recording(session_id):
        frame_b64 = data.get("image") if isinstance(data, dict) else None
        recordings.append(
            session_id, kind="screenshot", ok=True, frame_b64=frame_b64
        )
    return data


@router.get("/v1/sessions/{session_id}/observe", tags=["observe"])
def observe(
    session_id: str,
    ctx: TenantDep,
    max_elements: Annotated[int, Query(ge=1, le=500)] = 200,
):
    """Phone: screenshot + trimmed UIAutomator elements. Desktop workers return 404."""
    _require_session_access(ctx, session_id)
    pool = runtime.pool
    recordings = runtime.recordings
    assert pool is not None
    assert recordings is not None
    status, data = pool.proxy_get(
        session_id, f"/observe?max_elements={max_elements}"
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if pool.is_recording(session_id):
        elements_n = None
        frame_b64 = None
        if isinstance(data, dict):
            frame_b64 = data.get("image")
            els = data.get("elements")
            if isinstance(els, list):
                elements_n = len(els)
        recordings.append(
            session_id,
            kind="observe",
            ok=True,
            frame_b64=frame_b64,
            elements_n=elements_n,
        )
    return data


@router.post("/v1/sessions/{session_id}/action", tags=["act"])
def action(session_id: str, body: ActionBody, ctx: TenantDep):
    _require_session_access(ctx, session_id)
    _require_workspace_ready(session_id)
    pool = runtime.pool
    recordings = runtime.recordings
    assert pool is not None
    assert recordings is not None
    payload = body.model_dump(exclude_none=True)
    status, data = pool.proxy_post(session_id, "/action", payload)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if pool.is_recording(session_id):
        recordings.append(session_id, kind="action", ok=True, body=payload)
    return data


@router.post("/v1/sessions/{session_id}/utility", tags=["act"])
def utility(session_id: str, body: UtilityBody, ctx: TenantDep):
    """Desktop seat utilities (Kimoyo search/describe/run). Phone seats → 404.

    Opt-in on the worker via UTILITY_TOOLS=1. Paths are sandboxed to SEAT_WORK_DIR.
    """
    _require_session_access(ctx, session_id)
    _require_workspace_ready(session_id)
    pool = runtime.pool
    recordings = runtime.recordings
    assert pool is not None
    assert recordings is not None
    slot = pool.worker_for(session_id)
    if not slot:
        raise HTTPException(status_code=404, detail="session not found or expired")
    if slot.kind == "phone":
        raise HTTPException(
            status_code=404, detail="utilities are desktop-only (phone seat)"
        )
    payload = body.model_dump(exclude_none=True)
    status, data = pool.proxy_post(session_id, "/utility", payload)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if pool.is_recording(session_id):
        compact = {
            "op": payload.get("op"),
            "tool": payload.get("tool"),
            "query": payload.get("query"),
        }
        if isinstance(data, dict):
            compact["ok"] = data.get("ok")
            compact["duration_ms"] = data.get("duration_ms")
            files = data.get("files")
            if isinstance(files, list):
                compact["files"] = files[:20]
        recordings.append(session_id, kind="utility", ok=True, body=compact)
    return data


@router.post("/v1/sessions/{session_id}/reset", tags=["sessions"])
def reset_session(session_id: str, ctx: TenantDep):
    """Reset Firefox on the leased worker without releasing the lease."""
    _require_session_access(ctx, session_id)
    pool = runtime.pool
    assert pool is not None
    status, data = pool.proxy_post(session_id, "/session/reset", {})
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    # Worker reset clears watch state (Phase B); re-push the live lease token.
    slot = pool.worker_for(session_id)
    if slot is not None:
        _push_slot_watch_token(slot)
    return data
