"""Lease-burst spawn / destroy helpers used by SessionPool.

Pool keeps the lock and thin wrappers. This module owns WorkerFactory spawn of
ephemeral seats (desktop + phone) and factory handle teardown.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, cast

from inventory import SeatKind
from workers.base import LiveBurstWorker, WorkerFactoryError

logger = logging.getLogger("computer.gateway.burst_seats")

# Bounded immediate retry for factory teardown; persistent failures stay queued
# on the pool for sweep/reconcile retry and are covered by orphan reconcile.
DESTROY_ATTEMPTS = 3
DESTROY_RETRY_DELAY_SEC = 0.05


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def phone_burst_provider() -> str:
    return (
        os.environ.get("PHONE_BURST_PROVIDER", "phone-harness").strip()
        or "phone-harness"
    )


class BurstSeatHost(Protocol):
    """SessionPool surface for lease-burst spawn / destroy."""

    _lock: Any
    _slots: list
    _burst_inflight: set[str]
    _factory: Any
    _desktop_burst_max: int
    _phone_burst_max: int
    _deferred_burst_rows: dict
    _deferred_warm_rows: dict
    _parked_ttl: int

    def burst_max_for(self, kind: SeatKind) -> int: ...

    def _burst_in_use_locked(self, kind: SeatKind) -> int: ...

    def _lease_info(self, slot: Any) -> Any: ...

    def _mint_vnc_token_locked(self, slot: Any, now: datetime) -> None: ...

    def _emit_usage_locked(self, event: str, slot: Any, now: datetime) -> None: ...

    def _find_seat_locked(self, seat_id: str) -> Any | None: ...

    def _provision_and_bind_cloud(self, seat_id: str, *, lease_ttl_sec: int) -> None: ...

    def _abort_claimed_lease(self, seat_id: str) -> None: ...

    def _park_expired_leases_locked(self, now: datetime) -> bool: ...

    def _sweep_parked_idle_locked(
        self, now: datetime
    ) -> tuple[
        list[str], list[dict[str, str]], list[tuple[str, SeatKind]]
    ]: ...

    def _teardown_cloud(self, payload: dict[str, str]) -> None: ...

    def _destroy_factory_handle(
        self, handle: str | None, kind: SeatKind | None = None
    ) -> bool: ...

    def persist_lease_state(self) -> None: ...


def burst_in_use(slots: list, inflight: set[str], kind: SeatKind) -> int:
    live = sum(1 for s in slots if s.ephemeral and s.kind == kind)
    prefix = "phone-burst-" if kind == "phone" else "desk-burst-"
    inflight_n = sum(1 for sid in inflight if sid.startswith(prefix))
    return live + inflight_n


def destroy_factory_handle(
    factory: Any,
    handle: str | None,
    *,
    attempts: int = DESTROY_ATTEMPTS,
) -> bool:
    """Destroy a factory handle with bounded retry; True when teardown succeeded."""
    if not handle:
        return True
    max_attempts = max(1, int(attempts))
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            factory.destroy(handle)
            return True
        except Exception as e:
            last_error = e
            logger.warning(
                "factory destroy attempt %s/%s failed handle=%s: %s",
                attempt,
                max_attempts,
                handle,
                e,
            )
            if attempt < max_attempts:
                time.sleep(DESTROY_RETRY_DELAY_SEC)
    logger.error(
        "factory destroy failed after %s attempts handle=%s (orphan left for reconcile): %s",
        max_attempts,
        handle,
        last_error,
    )
    return False


def lease_burst(
    host: BurstSeatHost,
    *,
    kind: SeatKind,
    agent_id: str | None,
    job_id: str | None,
    ttl: int,
    tenant_id: str | None = None,
    parked_ttl_sec: int | None = None,
    seat_work_max_bytes: int | None = None,
    preserve_state: bool = False,
) -> Any | None:
    """Spawn an ephemeral seat when reserved inventory is exhausted.

    Phone burst: spawn ADB worker Pod, then CloudPhoneProvider.provision + bind
    (same as reserved cloud seats). Watch URL comes from the provider.
    Returns LeaseInfo or None.

    seat_work_max_bytes: injected into desktop burst Job env (SEAT_WORK_MAX_BYTES).
    """
    # Late import avoids circular import with pool at module load.
    from pool import DEFAULT_SEAT_WORK_MAX_BYTES, WorkerSlot

    max_n = host.burst_max_for(kind)
    if max_n <= 0:
        return None

    prefix = "phone-burst" if kind == "phone" else "desk-burst"
    seat_id = f"{prefix}-{uuid.uuid4().hex[:8]}"
    provider = phone_burst_provider() if kind == "phone" else None
    inject_max = (
        int(seat_work_max_bytes)
        if kind == "desktop" and seat_work_max_bytes is not None and seat_work_max_bytes > 0
        else (DEFAULT_SEAT_WORK_MAX_BYTES if kind == "desktop" else None)
    )

    with host._lock:
        if host._burst_in_use_locked(kind) >= max_n:
            return None
        host._burst_inflight.add(seat_id)

    try:
        spawned = host._factory.spawn(
            kind, seat_id=seat_id, seat_work_max_bytes=inject_max
        )
    except WorkerFactoryError:
        with host._lock:
            host._burst_inflight.discard(seat_id)
        raise
    except Exception as e:
        with host._lock:
            host._burst_inflight.discard(seat_id)
        raise WorkerFactoryError(str(e), code="spawn_failed") from e

    now = _utcnow()
    sid = str(uuid.uuid4())
    with host._lock:
        host._burst_inflight.discard(seat_id)
        slot = WorkerSlot(
            base_url=spawned.control_url.rstrip("/"),
            vnc_url=spawned.vnc_url,
            inventory_vnc_url=spawned.vnc_url,
            kind=spawned.kind,
            seat_id=spawned.seat_id or seat_id,
            state="leased",
            session_id=sid,
            agent_id=agent_id,
            job_id=job_id,
            expires_at=now + timedelta(seconds=ttl),
            ephemeral=True,
            factory_handle=spawned.handle,
            seat_token=spawned.seat_token,
            provider=provider,
            tenant_id=tenant_id,
            parked_ttl_sec=parked_ttl_sec,
            preserve_state=bool(preserve_state),
            seat_work_capacity_bytes=inject_max,
            seat_work_max_bytes=inject_max,
        )
        host._slots.append(slot)
        host._mint_vnc_token_locked(slot, now)
        host._emit_usage_locked("lease", slot, now)
        logger.info(
            "burst leased seat=%s kind=%s handle=%s factory=%s provider=%s seat_work_max=%s",
            slot.seat_id,
            slot.kind,
            slot.factory_handle,
            host._factory.name,
            provider or "-",
            inject_max if inject_max is not None else "-",
        )
        info = host._lease_info(slot)

    if provider:
        try:
            host._provision_and_bind_cloud(seat_id, lease_ttl_sec=ttl)
        except Exception:
            host._abort_claimed_lease(seat_id)
            raise
        with host._lock:
            slot = host._find_seat_locked(seat_id)
            if not slot or slot.state != "leased":
                return None
            return host._lease_info(slot)

    return info


def reconcile_burst(host: BurstSeatHost) -> dict[str, int]:
    """Intersect deferred LeaseState burst rows with factory.list_live().

    Adopt Ready desktop ∩ state; destroy orphans / not-Ready / phone / over-cap.
    On list_live failure: log and skip (no adopts, keep deferred).
    """
    from lease_state import apply_row_to_slot
    from pool import WorkerSlot

    factory = host._factory
    list_fn = getattr(factory, "list_live", None)
    if not callable(list_fn):
        logger.info("burst reconcile skipped: factory has no list_live")
        return _empty_reconcile_stats()

    try:
        live = list(cast("list[LiveBurstWorker]", list_fn()))
    except Exception as e:
        logger.warning(
            "burst reconcile list_live failed (%s); skipping adopt/destroy",
            e,
        )
        return _empty_reconcile_stats() | {"list_failed": 1}

    live_by_seat = {w.seat_id: w for w in live}
    stats = {
        "listed": len(live),
        "adopted": 0,
        "destroyed": 0,
        "dropped_deferred": 0,
        "list_failed": 0,
    }
    destroy_handles: list[tuple[str, SeatKind]] = []
    teardowns: list[dict[str, str]] = []
    urls: list[str] = []

    with host._lock:
        deferred = dict(host._deferred_burst_rows)
        deferred_warm_ids = set(getattr(host, "_deferred_warm_rows", {}) or {})

        def _is_warm_live(w: Any) -> bool:
            if w.seat_id in deferred_warm_ids:
                return True
            if w.seat_id.startswith("desk-warm-") or w.seat_id.startswith("phone-warm-"):
                return True
            slot = host._find_seat_locked(w.seat_id)
            return bool(slot is not None and getattr(slot, "spawned_warm", False))

        # Phone burst: destroy all listed Jobs except adopted/deferred warm-floor
        # seats; drop deferred (bind restore later).
        for w in live:
            if w.kind == "phone":
                if _is_warm_live(w):
                    continue
                destroy_handles.append((w.handle, w.kind))
                if w.seat_id in host._deferred_burst_rows:
                    host._deferred_burst_rows.pop(w.seat_id, None)
                    stats["dropped_deferred"] += 1

        # Desktop: not-Ready / Ready-without-state → destroy.
        for w in live:
            if w.kind != "desktop":
                continue
            if _is_warm_live(w):
                continue
            row = deferred.get(w.seat_id)
            if not w.ready or row is None:
                destroy_handles.append((w.handle, w.kind))
                if row is not None:
                    host._deferred_burst_rows.pop(w.seat_id, None)
                    stats["dropped_deferred"] += 1
                continue
            # Ready ∩ state → adopt
            host._deferred_burst_rows.pop(w.seat_id, None)
            slot = WorkerSlot(
                base_url=(row.base_url or w.control_url).rstrip("/"),
                vnc_url=row.vnc_url or w.vnc_url,
                inventory_vnc_url=row.inventory_vnc_url or row.vnc_url or w.vnc_url,
                kind="desktop",
                seat_id=w.seat_id,
                ephemeral=True,
                factory_handle=w.handle or row.factory_handle,
                warm_spawned=False,
            )
            apply_row_to_slot(slot, row)
            if slot.state == "leased" and slot.expires_at is None:
                # Invalid leased row — park so TTL sweep can reclaim.
                slot.state = "parked"
                slot.parked_at = slot.parked_at or _utcnow()
            if slot.state == "parked" and slot.parked_at is None:
                slot.parked_at = _utcnow()
            if slot.state == "leased" and not slot.vnc_token:
                # Older snapshot without a token — mint so reaper can push it.
                host._mint_vnc_token_locked(slot, _utcnow())
            host._slots.append(slot)
            stats["adopted"] += 1
            logger.info(
                "burst adopted seat=%s session=%s state=%s handle=%s",
                slot.seat_id,
                slot.session_id,
                slot.state,
                slot.factory_handle,
            )

        # Deferred desktop with no Job → drop (do not invent a seat).
        for seat_id, row in list(host._deferred_burst_rows.items()):
            if row.kind == "phone" or row.ephemeral:
                if seat_id not in live_by_seat:
                    host._deferred_burst_rows.pop(seat_id, None)
                    stats["dropped_deferred"] += 1

        # Over DESKTOP_BURST_MAX: destroy oldest ephemeral / spawned-warm
        # desktops first (both draw from the same ceiling).
        max_n = host.burst_max_for("desktop")
        ephemeral = [
            s
            for s in host._slots
            if s.kind == "desktop"
            and (s.ephemeral or getattr(s, "spawned_warm", False))
        ]
        if max_n >= 0 and len(ephemeral) > max_n:
            def _age_key(s: Any) -> datetime:
                live_w = live_by_seat.get(s.seat_id)
                if live_w and live_w.created_at is not None:
                    return live_w.created_at
                if s.parked_at is not None:
                    return s.parked_at
                if s.expires_at is not None:
                    return s.expires_at
                return datetime.min.replace(tzinfo=timezone.utc)

            ephemeral.sort(key=_age_key)
            for slot in ephemeral[: len(ephemeral) - max_n]:
                if slot.factory_handle:
                    destroy_handles.append((slot.factory_handle, slot.kind))
                host._slots.remove(slot)
                host._deferred_burst_rows.pop(slot.seat_id, None)
                deferred_warm = getattr(host, "_deferred_warm_rows", None)
                if isinstance(deferred_warm, dict):
                    deferred_warm.pop(slot.seat_id, None)

        now = _utcnow()
        host._park_expired_leases_locked(now)
        urls, teardowns, sweep_handles = host._sweep_parked_idle_locked(now)
        destroy_handles.extend(sweep_handles)

    # I/O outside lock
    for td in teardowns:
        host._teardown_cloud(td)
    # Dedupe handles preserve order
    seen: set[str] = set()
    for handle, kind in destroy_handles:
        if not handle or handle in seen:
            continue
        seen.add(handle)
        host._destroy_factory_handle(handle, kind)
        stats["destroyed"] += 1

    # Reserved idle wipe URLs are unused for burst-only reconcile; ignore urls.
    _ = urls
    host.persist_lease_state()
    logger.info(
        "burst reconcile listed=%s adopted=%s destroyed=%s dropped_deferred=%s",
        stats["listed"],
        stats["adopted"],
        stats["destroyed"],
        stats["dropped_deferred"],
    )
    return stats


def _empty_reconcile_stats() -> dict[str, int]:
    return {
        "listed": 0,
        "adopted": 0,
        "destroyed": 0,
        "dropped_deferred": 0,
        "list_failed": 0,
    }
