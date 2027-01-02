"""Seat inventory, phone device ops, and health/ready endpoints."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import physical_phone_seats
import runtime
from auth import TenantDep, is_privileged_ops
from tenancy import TenantContext, filter_seats

router = APIRouter()


@router.get("/health", tags=["ops"])
def health():
    pool = runtime.pool
    assert pool is not None
    return {
        "ok": True,
        "service": "computer-gateway",
        "workers": pool.worker_count,
        "leased": pool.leased_count(),
        "parked": pool.parked_count(),
        "free": pool.free_count(),
        # Factory handles (pods/VMs) whose teardown failed and is queued for
        # retry/reconcile; they still consume capacity until deleted.
        "orphan_factory_handles": len(pool.failed_destroy_handles()),
    }


@router.get("/v1/seats", tags=["ops"])
def list_seats(
    ctx: TenantDep,
    device_status: Annotated[
        bool,
        Query(
            description=(
                "If true, probe each phone seat's /device and add device_ready / "
                "device_state / device_serial (live adb). Default true."
            ),
        ),
    ] = True,
):
    """Per-worker inventory: state, session_id, vnc_url, job_id (for Desk inspect/recycle).

    Phone seats include bound_serial. With device_status=1 (default), also live
    device_ready — use GET /v1/seats/{id}/device for a single-seat preflight.
    """
    pool = runtime.pool
    assert pool is not None
    seats = filter_seats(ctx, pool.list_seats())
    body: dict = {
        "ok": True,
        "workers": pool.worker_count,
        "free": pool.free_count(),
        "leased": pool.leased_count(),
        "parked": pool.parked_count(),
        "seats": seats,
    }
    if not ctx.is_ops:
        # Tenants see inventory/capacity but never another tenant's session,
        # worker URL, Watch token, or phone bind details; live device probing
        # is ops-only.
        _redact_seats_for_tenant(pool, ctx, seats)
        return body
    if device_status:
        summary = physical_phone_seats.enrich_seats_device_status(
            seats, seat_tokens=pool.seat_tokens_by_id()
        )
        body["physical_phones"] = summary
        # Hydrate gateway bound_serial from live probe when present.
        for seat in seats:
            if seat.get("kind") != "phone":
                continue
            serial = seat.get("device_serial")
            if serial and seat.get("device_ready"):
                pool.set_seat_bound_serial(str(seat["id"]), str(serial))
                seat["bound_serial"] = serial
    return body


_FOREIGN_REDACTED_SEAT_FIELDS = (
    "session_id",
    "agent_id",
    "job_id",
    "vnc_url",
    "expires_at",
    "parked_at",
    "vnc_token_expires_at",
    "vnc_control_code_expires_at",
    "vnc_control_until",
    "bound_serial",
    "provider_session_id",
)


def _redact_seats_for_tenant(
    pool, ctx: TenantContext, seats: list[dict]
) -> None:
    """Strip internal/foreign-lease fields from a tenant's seat listing."""
    for seat in seats:
        seat.pop("worker_base_url", None)
        sid = seat.get("session_id")
        owner = pool.session_tenant(str(sid)) if sid else None
        if ctx.id and owner == ctx.id:
            continue
        for field in _FOREIGN_REDACTED_SEAT_FIELDS:
            if field in seat:
                seat[field] = None


def _require_ops(ctx: TenantContext) -> None:
    """Phone device control is an operator-only surface."""
    if is_privileged_ops(ctx):
        return
    raise HTTPException(
        status_code=403,
        detail={
            "ok": False,
            "error": "ops token required",
            "code": "ops_required",
        },
    )


class SeatBindBody(BaseModel):
    """Bind a phone seat to a USB serial or wireless adb target."""

    serial: str | None = Field(
        default=None,
        description="adb serial (USB id or ip:port after connect)",
    )
    connect: str | None = Field(
        default=None,
        description="Optional wireless/cloud host:port — runs adb connect, then binds",
    )
    unlock: str | None = Field(
        default=None,
        description="Optional vendor unlock after connect (e.g. Phone Harness shell unlock code)",
    )


class SeatPairBody(BaseModel):
    """Wireless debugging pair (adb pair) for a physical phone seat."""

    connect: str = Field(
        description="Pairing host:port from the phone's 'Pair device with pairing code' sheet",
    )
    code: str = Field(
        description="6-digit wireless debugging pairing code",
    )


@router.get("/v1/seats/{seat_id}/devices", tags=["ops"])
def seat_devices(seat_id: str, ctx: TenantDep):
    """List adb devices visible to a phone seat (Desk bind UI)."""
    _require_ops(ctx)
    pool = runtime.pool
    assert pool is not None
    slot = pool.get_seat(seat_id)
    if not slot:
        raise HTTPException(status_code=404, detail="seat not found")
    if slot.kind != "phone":
        raise HTTPException(status_code=400, detail="only phone seats expose devices")
    status, data = pool.seat_proxy_get(seat_id, "/devices")
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if isinstance(data, dict):
        # Hydrate gateway slot from worker (survives gateway recreate).
        bound = data.get("bound_serial")
        if bound:
            pool.set_seat_bound_serial(seat_id, str(bound))
        slot = pool.get_seat(seat_id) or slot
        data = {
            **data,
            "seat_id": seat_id,
            "vnc_url": pool.effective_vnc(slot),
            "state": slot.state,
        }
    return data


@router.get("/v1/seats/{seat_id}/device", tags=["ops"])
def seat_device(seat_id: str, ctx: TenantDep):
    """Current bind status for a phone seat (authoritative physical preflight).

    Prefer this before leasing a pinned physical seat: selected.state should be
    'device'. For a fleet glance, GET /v1/seats?device_status=1.
    """
    _require_ops(ctx)
    pool = runtime.pool
    assert pool is not None
    slot = pool.get_seat(seat_id)
    if not slot:
        raise HTTPException(status_code=404, detail="seat not found")
    if slot.kind != "phone":
        raise HTTPException(status_code=400, detail="only phone seats expose device status")
    status, data = pool.seat_proxy_get(seat_id, "/device")
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if isinstance(data, dict):
        bound = data.get("bound_serial")
        if bound:
            pool.set_seat_bound_serial(seat_id, str(bound))
        slot = pool.get_seat(seat_id) or slot
        data = {
            **data,
            "seat_id": seat_id,
            "bound_serial": slot.bound_serial or data.get("bound_serial"),
            "vnc_url": pool.effective_vnc(slot),
            "state": slot.state,
        }
    return data


class DeviceRegisterBody(BaseModel):
    """Register a physical phone onto a free reserved seat (ops / Desk)."""

    serial: str | None = Field(
        default=None,
        description="adb serial (USB id or ip:port after connect)",
    )
    connect: str | None = Field(
        default=None,
        description="Wireless adb host:port — runs adb connect, then binds",
    )
    unlock: str | None = Field(
        default=None,
        description="Optional unlock after connect (usually omitted for physical)",
    )
    seat_id: str | None = Field(
        default=None,
        description="Optional exact physical seat; otherwise first free unbound phone seat",
    )


@router.post("/v1/devices/register", tags=["ops"])
def devices_register(body: DeviceRegisterBody, ctx: TenantDep):
    """Bind a physical device to a free phone seat; return seat_id for lease pin.

    Prefers a free unbound physical seat. If none and PHONE_WARM_SPAWN_MAX>0 with a
    WorkerFactory backend, spawns a warm reserved phone worker then binds.
    Human Allow once on first ADB trust. Pipeline leases with seat_id pin.
    """
    _require_ops(ctx)
    pin = (body.seat_id or "").strip() or None
    if not (body.serial or "").strip() and not (body.connect or "").strip():
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "serial and/or connect required",
                "code": "missing_target",
            },
        )
    pool = runtime.pool
    assert pool is not None
    status, data = pool.register_physical_device(
        serial=(body.serial or "").strip() or None,
        connect=(body.connect or "").strip() or None,
        unlock=(body.unlock or "").strip() or None,
        seat_id=pin,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


class DeviceUnregisterBody(BaseModel):
    seat_id: str = Field(description="Warm-spawned physical seat to destroy")


@router.post("/v1/devices/unregister", tags=["ops"])
def devices_unregister(body: DeviceUnregisterBody, ctx: TenantDep):
    """Destroy a register-spawned warm physical seat (unbind + WorkerFactory.destroy).

    Inventory Compose seats are not removed — use POST /v1/seats/{id}/unbind instead.
    """
    _require_ops(ctx)
    sid = (body.seat_id or "").strip()
    pool = runtime.pool
    assert pool is not None
    status, data = pool.unregister_physical_device(sid)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


@router.post("/v1/seats/{seat_id}/pair", tags=["ops"])
def seat_pair(seat_id: str, body: SeatPairBody, ctx: TenantDep):
    """Wireless debugging pair (adb pair) using the phone worker's ~/.android keys.

    Open "Pair device with pairing code" on the phone, pass that ephemeral
    host:port + 6-digit code here, then POST /v1/seats/{id}/bind with the main
    Wireless debugging IP & port. Refused on cloud seats and while leased.
    """
    _require_ops(ctx)
    pool = runtime.pool
    assert pool is not None
    status, data = pool.pair_phone_seat(
        seat_id,
        connect=(body.connect or "").strip(),
        code=(body.code or "").strip(),
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


@router.post("/v1/seats/{seat_id}/bind", tags=["ops"])
def seat_bind(seat_id: str, body: SeatBindBody, ctx: TenantDep):
    """Bind a phone seat to a device without recreating containers.

    Human must tap Allow / Authorize on the phone the first time this host's
    adb keys appear (Compose mounts ~/.android into phone-1 + scrcpy-web).
    For Wireless debugging first trust, prefer POST /v1/seats/{id}/pair first.
    Refuses while the seat is leased. Prefer POST /v1/devices/register when
    Desk should pick a free seat and return seat_id for the agent pin.
    """
    _require_ops(ctx)
    if not (body.serial or "").strip() and not (body.connect or "").strip():
        raise HTTPException(status_code=400, detail="serial and/or connect required")
    pool = runtime.pool
    assert pool is not None
    status, data = pool.bind_phone_seat(
        seat_id,
        serial=(body.serial or "").strip() or None,
        connect=(body.connect or "").strip() or None,
        unlock=(body.unlock or "").strip() or None,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


@router.post("/v1/seats/{seat_id}/unbind", tags=["ops"])
def seat_unbind(seat_id: str, ctx: TenantDep):
    """Clear runtime bind; fall back to ADB_SERIAL env on the phone worker."""
    _require_ops(ctx)
    pool = runtime.pool
    assert pool is not None
    status, data = pool.unbind_phone_seat(seat_id)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


@router.get("/ready", tags=["ops"])
def ready():
    """200 when at least one worker is free and a healthy worker exists."""
    pool = runtime.pool
    assert pool is not None
    free = pool.free_count()
    healthy = any(pool.worker_healthy(u) for u in pool.worker_urls())
    accept_new = free > 0 and healthy
    body = {
        "ok": accept_new,
        "healthy_workers": healthy,
        "free": free,
        "free_desktop": pool.free_count_for("desktop"),
        "free_phone": pool.free_count_for("phone"),
        "leased": pool.leased_count(),
        "parked": pool.parked_count(),
    }
    if not accept_new:
        return JSONResponse(status_code=503, content=body)
    return body
