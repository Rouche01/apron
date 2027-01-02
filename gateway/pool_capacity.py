"""Seat work-capacity probe + warm-floor / burst capacity mixin for SessionPool.

Pure move from ``pool.py`` (behavior unchanged). ``CapacityMixin`` is mixed into
``SessionPool``; the host surface it needs (lock/slot state, factory handles,
warm-floor and burst bookkeeping) is declared in the ``TYPE_CHECKING`` block
below and matches the ``warm_floor.WarmFloorHost`` protocol.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import httpx

import burst_seats
import warm_floor
from inventory import SeatKind

if TYPE_CHECKING:
    from datetime import datetime

    from pool import WorkerSlot

logger = logging.getLogger("computer.gateway.pool")

# Matches server/utility.py default SEAT_WORK_MAX_BYTES (256 MiB).
DEFAULT_SEAT_WORK_MAX_BYTES = 256 * 1024 * 1024


class CapacityMixin:
    """Seat work-capacity probing + warm-floor / burst capacity counts (see module docstring)."""

    if TYPE_CHECKING:
        _lock: Any
        _slots: list[WorkerSlot]
        _timeout: float
        _desktop_burst_max: int
        _phone_burst_max: int
        _desktop_warm_min: int
        _phone_warm_min: int
        _burst_inflight: set[str]
        _warm_floor_inflight: set[str]
        _failed_destroy_handles: list[tuple[str, SeatKind]]
        # The remaining members mirror warm_floor.WarmFloorHost; an explicit cast
        # is avoided so pyright override-checks them against SessionPool.
        _factory: Any
        _warm_floor_warn_at: dict[str, float]
        _warm_floor_warn_key: dict[str, str]
        _deferred_warm_rows: dict

        def _find_seat_locked(self, seat_id: str) -> WorkerSlot | None: ...

        def _mint_vnc_token_locked(
            self, slot: WorkerSlot, now: datetime
        ) -> None: ...

        def _park_expired_leases_locked(self, now: datetime) -> bool: ...

        def _destroy_factory_handle(
            self, handle: str | None, kind: SeatKind | None = None
        ) -> bool: ...

        def persist_lease_state(self) -> None: ...

    def _probe_seat_work_capacity(self, base_url: str) -> int:
        """GET worker /health → seat_work.max_bytes; default 256 MiB on failure."""
        try:
            with httpx.Client(timeout=min(5.0, self._timeout)) as client:
                r = client.get(f"{base_url.rstrip('/')}/health")
                data = r.json()
            if isinstance(data, dict):
                sw = data.get("seat_work")
                if isinstance(sw, dict) and sw.get("max_bytes") is not None:
                    n = int(sw["max_bytes"])
                    if n > 0:
                        return n
        except Exception as e:
            logger.debug("seat_work capacity probe failed url=%s: %s", base_url, e)
        return DEFAULT_SEAT_WORK_MAX_BYTES

    def refresh_seat_work_capacities(
        self,
        *,
        kind: SeatKind | None = None,
        seat_id: str | None = None,
        force: bool = False,
    ) -> None:
        """Probe desktop worker health for seat_work.max_bytes (cached on slot)."""
        targets: list[tuple[str, str]] = []
        with self._lock:
            for slot in self._slots:
                if slot.kind != "desktop":
                    continue
                if kind is not None and slot.kind != kind:
                    continue
                if seat_id is not None and slot.seat_id != seat_id:
                    continue
                if not force and slot.seat_work_capacity_bytes is not None:
                    continue
                targets.append((slot.seat_id, slot.base_url))
        for sid, url in targets:
            cap = self._probe_seat_work_capacity(url)
            with self._lock:
                slot = self._find_seat_locked(sid)
                if slot is not None:
                    slot.seat_work_capacity_bytes = cap

    def _capacity_of(self, slot: WorkerSlot) -> int:
        if slot.seat_work_capacity_bytes is not None and slot.seat_work_capacity_bytes > 0:
            return int(slot.seat_work_capacity_bytes)
        return DEFAULT_SEAT_WORK_MAX_BYTES

    def _apply_seat_work_ceiling(
        self, slot: WorkerSlot, requested: int | None
    ) -> None:
        """Set advertised seat_work_max_bytes = min(request or capacity, capacity)."""
        if slot.kind != "desktop":
            slot.seat_work_max_bytes = None
            return
        cap = self._capacity_of(slot)
        if requested is not None and requested > 0:
            slot.seat_work_max_bytes = min(int(requested), cap)
        else:
            slot.seat_work_max_bytes = cap

    def _seat_fits_work_request(
        self, slot: WorkerSlot, requested: int | None
    ) -> bool:
        if requested is None or requested <= 0 or slot.kind != "desktop":
            return True
        return self._capacity_of(slot) >= int(requested)

    def warm_min_for(self, kind: SeatKind) -> int:
        if kind == "phone":
            return self._phone_warm_min
        return self._desktop_warm_min

    def ensure_warm_floor(self, kind: SeatKind) -> int:
        """Synchronously spawn replacements for a short free-warm floor deficit."""
        self.retire_warm_extras(kind)
        return warm_floor.ensure_warm_floor(self, kind)

    def _schedule_warm_floor(self, kind: SeatKind) -> int:
        """Non-blocking floor trigger for lease/recycle request paths."""
        return warm_floor.schedule_warm_floor(self, kind)

    def retire_warm_extras(self, kind: SeatKind) -> int:
        """Destroy free spawned-warm seats above the floor (static untouched)."""
        return warm_floor.retire_warm_extras(self, kind)

    def burst_max_for(self, kind: SeatKind) -> int:
        if kind == "phone":
            return self._phone_burst_max
        return self._desktop_burst_max

    def burst_count_for(self, kind: SeatKind) -> int:
        with self._lock:
            return self._burst_in_use_locked(kind)

    def _failed_destroy_in_use_locked(self, kind: SeatKind) -> int:
        """Orphan factory handles still awaiting teardown count against capacity."""
        return sum(
            1 for _handle, handle_kind in self._failed_destroy_handles if handle_kind == kind
        )

    def _burst_in_use_locked(self, kind: SeatKind) -> int:
        total = burst_seats.burst_in_use(self._slots, self._burst_inflight, kind)
        total += sum(1 for s in self._slots if s.spawned_warm and s.kind == kind)
        prefix = "phone-warm-" if kind == "phone" else "desk-warm-"
        total += sum(1 for sid in self._warm_floor_inflight if sid.startswith(prefix))
        # Failed destroys still have a live orphan pod/VM until retry/reconcile
        # removes it, so they consume burst/warm-floor headroom too.
        total += self._failed_destroy_in_use_locked(kind)
        return total
