"""Global warm-floor spawn / retirement helpers used by SessionPool.

Pool keeps the lock and thin wrappers. This module spawns replacement seats into
``state="free"`` (``spawned_warm`` marker) when free claimable seats of a kind
drop below ``DESKTOP_WARM_MIN`` / ``PHONE_WARM_MIN``, and retires spawned-warm
seats above the floor. Static inventory is never destroyed here.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Protocol, cast

from burst_seats import phone_burst_provider
from inventory import SeatKind
from workers.base import LiveBurstWorker, WorkerFactoryError

logger = logging.getLogger("computer.gateway.warm_floor")

_WARN_INTERVAL_SEC = 60.0
_WARM_PREFIX = {"desktop": "desk-warm-", "phone": "phone-warm-"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _seat_prefix(kind: SeatKind) -> str:
    return _WARM_PREFIX["phone" if kind == "phone" else "desktop"]


class WarmFloorHost(Protocol):
    """SessionPool surface for warm-floor spawn / retire / reconcile."""

    _lock: Any
    _slots: list
    _factory: Any
    _warm_floor_inflight: set[str]
    _warm_floor_warn_at: dict[str, float]
    _warm_floor_warn_key: dict[str, str]
    _deferred_warm_rows: dict

    def warm_min_for(self, kind: SeatKind) -> int: ...

    def burst_max_for(self, kind: SeatKind) -> int: ...

    def _burst_in_use_locked(self, kind: SeatKind) -> int: ...

    def _find_seat_locked(self, seat_id: str) -> Any | None: ...

    def _mint_vnc_token_locked(self, slot: Any, now: datetime) -> None: ...

    def _park_expired_leases_locked(self, now: datetime) -> bool: ...

    def _destroy_factory_handle(
        self, handle: str | None, kind: SeatKind | None = None
    ) -> bool: ...

    def persist_lease_state(self) -> None: ...


def free_claimable_count_locked(slots: list, kind: SeatKind) -> int:
    """Free seats the default (no-pin) lease path can claim.

    Desktop: all free desktops. Phone: free cloud-provider seats only (physical
    phones still require an explicit seat_id pin).
    """
    n = 0
    for s in slots:
        if s.state != "free" or s.kind != kind:
            continue
        if kind == "phone" and not s.provider:
            continue
        n += 1
    return n


def _warm_inflight_for_kind(host: WarmFloorHost, kind: SeatKind) -> int:
    prefix = _seat_prefix(kind)
    return sum(1 for sid in host._warm_floor_inflight if sid.startswith(prefix))


def _warn_throttled(
    host: WarmFloorHost, kind: SeatKind, key: str, msg: str, *args: Any
) -> None:
    now = time.monotonic()
    last_key = host._warm_floor_warn_key.get(kind)
    last_at = host._warm_floor_warn_at.get(kind, 0.0)
    if last_key == key and now - last_at < _WARN_INTERVAL_SEC:
        return
    host._warm_floor_warn_key[kind] = key
    host._warm_floor_warn_at[kind] = now
    logger.warning(msg, *args)


def _deficit_locked(host: WarmFloorHost, kind: SeatKind) -> int:
    floor = host.warm_min_for(kind)
    if floor <= 0:
        return 0
    free = free_claimable_count_locked(host._slots, kind)
    inflight = _warm_inflight_for_kind(host, kind)
    return max(0, floor - free - inflight)


def _reserve_spawns_locked(host: WarmFloorHost, kind: SeatKind) -> list[str]:
    """Reserve seat ids (inflight) for the current floor deficit.

    Spawned-warm seats share the global ``*_BURST_MAX`` ceiling with direct
    burst seats; excess deficit is skipped (not queued).
    """
    deficit = _deficit_locked(host, kind)
    if deficit <= 0:
        return []
    max_n = host.burst_max_for(kind)
    in_use = host._burst_in_use_locked(kind)
    headroom = max_n - in_use
    if headroom <= 0:
        _warn_throttled(
            host,
            kind,
            "burst_ceiling",
            "warm floor %s demand=%s blocked by burst ceiling "
            "(in_use=%s burst_max=%s); skipping spawn",
            kind,
            deficit,
            in_use,
            max_n,
        )
        return []
    prefix = _seat_prefix(kind).rstrip("-")
    reserved: list[str] = []
    for _ in range(min(deficit, headroom)):
        seat_id = f"{prefix}-{uuid.uuid4().hex[:8]}"
        host._warm_floor_inflight.add(seat_id)
        reserved.append(seat_id)
    return reserved


def _spawn_reserved(host: WarmFloorHost, kind: SeatKind, seat_id: str) -> bool:
    """Spawn one reserved warm seat into ``free`` state (caller reserved id)."""
    from pool import DEFAULT_SEAT_WORK_MAX_BYTES, WorkerSlot

    provider = phone_burst_provider() if kind == "phone" else None
    inject_max = (
        DEFAULT_SEAT_WORK_MAX_BYTES if kind == "desktop" else None
    )
    try:
        spawned = host._factory.spawn(
            kind, seat_id=seat_id, seat_work_max_bytes=inject_max
        )
    except WorkerFactoryError as e:
        with host._lock:
            host._warm_floor_inflight.discard(seat_id)
        _warn_throttled(
            host,
            kind,
            f"spawn_error:{e.code or 'error'}",
            "warm floor spawn failed kind=%s seat=%s code=%s: %s (floor unmet)",
            kind,
            seat_id,
            e.code or "-",
            e,
        )
        return False
    except Exception as e:
        with host._lock:
            host._warm_floor_inflight.discard(seat_id)
        _warn_throttled(
            host,
            kind,
            "spawn_error:unexpected",
            "warm floor spawn failed kind=%s seat=%s: %s (floor unmet)",
            kind,
            seat_id,
            e,
        )
        return False

    with host._lock:
        host._warm_floor_inflight.discard(seat_id)
        slot = WorkerSlot(
            base_url=spawned.control_url.rstrip("/"),
            vnc_url=spawned.vnc_url,
            inventory_vnc_url=spawned.vnc_url,
            kind=spawned.kind,
            seat_id=spawned.seat_id or seat_id,
            state="free",
            ephemeral=False,
            spawned_warm=True,
            factory_handle=spawned.handle,
            seat_token=spawned.seat_token,
            provider=provider,
            seat_work_capacity_bytes=inject_max,
        )
        host._slots.append(slot)
    host.persist_lease_state()
    logger.info(
        "warm floor spawned seat=%s kind=%s handle=%s factory=%s provider=%s",
        slot.seat_id,
        slot.kind,
        slot.factory_handle,
        getattr(host._factory, "name", "-"),
        provider or "-",
    )
    return True


def ensure_warm_floor(host: WarmFloorHost, kind: SeatKind) -> int:
    """Synchronously spawn replacements for the current deficit (blocking).

    Tests and the reaper/reconcile paths call this directly. Request paths use
    ``schedule_warm_floor`` so a slow factory.spawn never delays a lease/recycle.
    """
    with host._lock:
        reserved = _reserve_spawns_locked(host, kind)
    if not reserved:
        return 0
    spawned = 0
    for seat_id in reserved:
        if _spawn_reserved(host, kind, seat_id):
            spawned += 1
    return spawned


def schedule_warm_floor(host: WarmFloorHost, kind: SeatKind) -> int:
    """Non-blocking trigger: spawn floor replacements on a daemon thread."""
    with host._lock:
        if _deficit_locked(host, kind) <= 0:
            return 0
    t = threading.Thread(
        target=ensure_warm_floor,
        args=(host, kind),
        daemon=True,
        name=f"warm-floor-{kind}",
    )
    t.start()
    return 1


def retire_warm_extras(host: WarmFloorHost, kind: SeatKind) -> int:
    """Destroy free spawned-warm seats above the floor (never static inventory)."""
    floor = host.warm_min_for(kind)
    handles: list[str] = []
    with host._lock:
        free = free_claimable_count_locked(host._slots, kind)
        excess = free - floor
        if excess <= 0:
            return 0
        candidates = [
            s
            for s in host._slots
            if s.spawned_warm and s.kind == kind and s.state == "free"
        ]
        for slot in candidates:
            if excess <= 0:
                break
            host._slots.remove(slot)
            if slot.factory_handle:
                handles.append(slot.factory_handle)
            excess -= 1
    for handle in handles:
        host._destroy_factory_handle(handle, kind)
    if handles:
        host.persist_lease_state()
        logger.info(
            "warm floor retired kind=%s seats=%s handles=%s",
            kind,
            len(handles),
            handles,
        )
    return len(handles)


def _empty_reconcile_stats() -> dict[str, int]:
    return {
        "listed": 0,
        "adopted": 0,
        "destroyed": 0,
        "dropped_deferred": 0,
        "list_failed": 0,
    }


def reconcile_warm(host: WarmFloorHost) -> dict[str, int]:
    """Intersect deferred spawned-warm rows with factory.list_live().

    Adopt Ready ∩ deferred warm rows that were leased/parked (active leases
    resume for their saved tenant/session), preserving single-use markers.
    Free warm rows are never re-adopted: a saved free row may have been used
    before the restart, so the live Job is destroyed and the floor respawns a
    fresh seat. Not-Ready / over-cap Jobs are destroyed; rows with no live
    Job are dropped (worker gone). Orphan live Jobs with no row are destroyed
    by the burst reconcile pass.
    """
    from lease_state import apply_row_to_slot
    from pool import WorkerSlot

    factory = host._factory
    list_fn = getattr(factory, "list_live", None)
    if not callable(list_fn):
        logger.info("warm-floor reconcile skipped: factory has no list_live")
        return _empty_reconcile_stats()
    try:
        live = list(cast("list[LiveBurstWorker]", list_fn()))
    except Exception as e:
        logger.warning(
            "warm-floor reconcile list_live failed (%s); skipping adopt/destroy",
            e,
        )
        return _empty_reconcile_stats() | {"list_failed": 1}

    live_by_seat = {w.seat_id: w for w in live}
    stats = _empty_reconcile_stats()
    stats["listed"] = len(live)
    destroy_handles: list[tuple[str, SeatKind]] = []

    with host._lock:
        deferred = dict(host._deferred_warm_rows)
        for w in live:
            row = deferred.get(w.seat_id)
            if row is None:
                # Orphan warm-floor Job with no saved row → destroy.
                if w.seat_id.startswith(("desk-warm-", "phone-warm-")):
                    destroy_handles.append((w.handle, w.kind))
                continue
            host._deferred_warm_rows.pop(w.seat_id, None)
            if not w.ready:
                destroy_handles.append((w.handle or row.factory_handle, w.kind or row.kind or "desktop"))
                stats["dropped_deferred"] += 1
                continue
            if row.state == "free":
                # Single-use: never return a persisted free warm pod to the
                # claimable pool — destroy it and let the floor spawn fresh.
                destroy_handles.append((w.handle or row.factory_handle, w.kind or row.kind or "desktop"))
                stats["dropped_deferred"] += 1
                continue
            kind: SeatKind = "phone" if (row.kind or w.kind) == "phone" else "desktop"
            slot = WorkerSlot(
                base_url=(row.base_url or w.control_url).rstrip("/"),
                vnc_url=row.vnc_url or w.vnc_url,
                inventory_vnc_url=row.inventory_vnc_url or row.vnc_url or w.vnc_url,
                kind=kind,
                seat_id=w.seat_id,
                ephemeral=False,
                spawned_warm=True,
                factory_handle=w.handle or row.factory_handle,
                provider=row.provider,
                warm_spawned=False,
            )
            apply_row_to_slot(slot, row)
            if slot.state == "leased" and slot.expires_at is None:
                slot.state = "parked"
                slot.parked_at = slot.parked_at or _utcnow()
            if slot.state == "parked" and slot.parked_at is None:
                slot.parked_at = _utcnow()
            if slot.state == "leased" and slot.kind == "desktop" and not slot.vnc_token:
                host._mint_vnc_token_locked(slot, _utcnow())
            host._slots.append(slot)
            stats["adopted"] += 1
            logger.info(
                "warm-floor adopted seat=%s session=%s state=%s handle=%s",
                slot.seat_id,
                slot.session_id,
                slot.state,
                slot.factory_handle,
            )

        # Deferred warm rows whose Job is gone → drop (worker no longer exists).
        for seat_id in list(host._deferred_warm_rows):
            if seat_id not in live_by_seat:
                host._deferred_warm_rows.pop(seat_id, None)
                stats["dropped_deferred"] += 1

        # Phone warm over PHONE_BURST_MAX (desktop is trimmed alongside burst).
        max_n = host.burst_max_for("phone")
        warm_phone = [s for s in host._slots if s.spawned_warm and s.kind == "phone"]
        if max_n >= 0 and len(warm_phone) > max_n:

            def _age_key(s: Any) -> datetime:
                live_w = live_by_seat.get(s.seat_id)
                if live_w and live_w.created_at is not None:
                    return live_w.created_at
                if s.parked_at is not None:
                    return s.parked_at
                if s.expires_at is not None:
                    return s.expires_at
                return datetime.min.replace(tzinfo=timezone.utc)

            warm_phone.sort(key=_age_key)
            for slot in warm_phone[: len(warm_phone) - max_n]:
                if slot.factory_handle:
                    destroy_handles.append((slot.factory_handle, slot.kind))
                host._slots.remove(slot)

        host._park_expired_leases_locked(_utcnow())

    seen: set[str] = set()
    for handle, kind in destroy_handles:
        if not handle or handle in seen:
            continue
        seen.add(handle)
        host._destroy_factory_handle(handle, kind)
        stats["destroyed"] += 1
    host.persist_lease_state()
    logger.info(
        "warm-floor reconcile listed=%s adopted=%s destroyed=%s dropped_deferred=%s",
        stats["listed"],
        stats["adopted"],
        stats["destroyed"],
        stats["dropped_deferred"],
    )
    return stats
