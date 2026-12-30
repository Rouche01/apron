"""Exclusive session leases over a fixed set of workers (desktop or phone).

Worker states:
  free   — available for a new lease (clean / soft-reset as appropriate)
  leased — exclusive input claim (lease TTL)
  parked — warm seat kept for the same session_id/job_id (parked idle TTL)

SessionPool owns the lock, WorkerSlot state machine (lease / park / recycle /
sweep), and HTTP proxy. Collaborator modules hold kind-specific I/O:

  cloud_phone_seats     — CloudPhoneProvider provision / bind / teardown
  physical_phone_seats  — physical phone register / bind / unbind / warm spawn / Watch udid
  burst_seats           — WorkerFactory ephemeral spawn / destroy
  warm_floor            — global warm-floor spawn-to-free / retirement / reconcile

Thin wrappers on SessionPool keep FastAPI + test monkeypatches stable.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal

import httpx

import burst_seats
import cloud_phone_seats
import physical_phone_seats
import warm_floor
from inventory import SeatKind, WorkerSpec
from lease_state import (
    LeaseStateRow,
    LeaseStateStore,
    apply_row_to_slot,
    row_from_slot,
)
from parseutil import env_nonneg_int
from physical_phone_seats import vnc_url_with_udid
from watch_auth import format_utc, mint_view_token, watch_url_with_token
from workers.base import WorkerFactory
from workers.disabled import DisabledWorkerFactory

logger = logging.getLogger("computer.gateway.pool")

SlotState = Literal["free", "leased", "parked"]
WorkspaceStatus = Literal["none", "importing", "ready", "failed"]
SeatStateStatus = Literal["none", "restoring", "ready", "error"]

# Matches server/utility.py default SEAT_WORK_MAX_BYTES (256 MiB).
DEFAULT_SEAT_WORK_MAX_BYTES = 256 * 1024 * 1024


class SeatPinError(Exception):
    """Exact seat_id lease failed (not found / busy / kind mismatch)."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _clamp_ttl(ttl: int, *, minimum: int = 30) -> int:
    return ttl if ttl >= minimum else minimum


@dataclass
class WorkerSlot:
    base_url: str
    vnc_url: str
    kind: SeatKind = "desktop"
    seat_id: str = ""
    state: SlotState = "free"
    session_id: str | None = None
    agent_id: str | None = None
    job_id: str | None = None
    expires_at: datetime | None = None  # lease TTL; only while leased
    parked_at: datetime | None = None  # parked idle clock
    bound_serial: str | None = None  # phone runtime bind (Watch udid)
    inventory_vnc_url: str = ""  # original inventory vnc_url (before udid rewrite)
    provider: str | None = None  # inventory cloud provider id (e.g. phone-harness)
    provider_session_id: str | None = None  # live cloud session
    cloud_watch_url: str | None = None
    cloud_unlock: str | None = None
    ephemeral: bool = False  # lease-burst seat (destroyed on recycle)
    warm_spawned: bool = False  # register-spawned reserved physical (kept until unregister)
    spawned_warm: bool = False  # warm-floor replacement (free-to-free; retired above floor)
    factory_handle: str | None = None  # WorkerFactory.destroy id
    recording: bool = False  # opt-in journal capture (gateway RecordingStore)
    tenant_id: str | None = None  # soft tenancy owner while leased/parked
    parked_ttl_sec: int | None = None  # per-tenant parked-idle TTL (None = pool default)
    attached_workspace_id: str | None = None  # durable workspace auto-attached on lease
    workspace_auto_export: bool = False  # mirror into attached id on park/recycle
    workspace_status: WorkspaceStatus = "none"  # async import progress
    preserve_state: bool = False  # opt-in: snapshot Firefox profile on wipe paths
    seat_state_status: SeatStateStatus = "none"  # restore outcome for this claim
    seat_state_exported: bool = False  # per-transition guard: export at most once
    seat_work_capacity_bytes: int | None = None  # from worker /health (desktop)
    seat_work_max_bytes: int | None = None  # effective ceiling advertised on lease
    video_requested: bool = False  # record_video opt-in (survives park → acquire)
    video_recording_id: str | None = None  # active worker capture id (lease interval)
    video_fps: int | None = None  # fps requested for the active capture
    vnc_token: str | None = None  # per-lease desktop watch view token (leased only)
    vnc_token_expires_at: datetime | None = None  # absolute = lease expires_at
    vnc_control_code_hash: str | None = None  # sha256 of armed one-time code
    vnc_control_code_expires_at: datetime | None = None  # unused code expiry
    vnc_control_until: datetime | None = None  # absolute cap for control (lease end)


@dataclass
class LeaseInfo:
    session_id: str
    worker_base_url: str
    vnc_url: str
    expires_at: datetime
    kind: SeatKind = "desktop"
    seat_id: str = ""
    agent_id: str | None = None
    job_id: str | None = None
    recording: bool = False
    reattached: bool = False  # job_id / parked pin — skip workspace re-import
    workspace_id: str | None = None
    workspace_auto_export: bool = False
    workspace_status: WorkspaceStatus = "none"
    preserve_state: bool = False
    seat_state_status: SeatStateStatus = "none"
    seat_work_max_bytes: int | None = None
    record_video: bool = False
    vnc_token: str | None = None
    vnc_token_expires_at: datetime | None = None


@dataclass
class VideoFinalize:
    """A worker capture queued for stop+pull (lease-TTL park / sweep-expire).

    `destroy_handle` (optional, opaque) is an ephemeral (burst) factory handle
    to destroy **after** the caller has pulled the video off that worker.
    """

    session_id: str
    worker_url: str
    recording_id: str | None = None
    fps: int | None = None
    destroy_handle: str | None = None


@dataclass
class SeatStateExport:
    """A profile snapshot queued for export before the seat is wiped.

    `destroy_handle` (optional, opaque) is an ephemeral (burst) factory handle
    to destroy **after** the export (or video pull) finishes.
    """

    session_id: str
    worker_url: str
    workspace_id: str
    tenant_id: str | None = None
    destroy_handle: str | None = None


@dataclass
class WatchRevocation:
    """A parked/freed desktop watch token queued for worker revocation.

    `token` is the old view token so the worker can ignore a stale revoke that
    raced with a rotate/re-push for a newer lease interval.
    """

    session_id: str
    worker_url: str
    token: str | None = None


@dataclass
class WatchTokenState:
    """Leased desktop watch token snapshot (reaper re-push after worker restart)."""

    session_id: str
    seat_id: str
    worker_url: str
    token: str
    expires_at: datetime | None = None


@dataclass
class WatchControlArm:
    """Result of atomically arming a watch control code on a leased desktop."""

    session_id: str
    seat_id: str
    worker_url: str
    code_hash: str
    code_expires_at: datetime
    control_until: datetime
    ttl_sec: int


@dataclass
class WatchControlTarget:
    session_id: str
    seat_id: str
    worker_url: str


@dataclass
class WatchControlResult:
    arm: WatchControlArm | None = None
    target: WatchControlTarget | None = None
    error: Literal["not_found", "not_desktop"] | None = None


@dataclass
class AcquireResult:
    info: LeaseInfo | None = None
    error: Literal["not_found", "already_leased"] | None = None


class SessionPool:
    def __init__(
        self,
        workers: list[WorkerSpec] | list[tuple[str, str]],
        *,
        default_ttl_sec: int = 600,
        parked_ttl_sec: int = 1800,
        http_timeout: float = 30.0,
        worker_factory: WorkerFactory | None = None,
        desktop_burst_max: int | None = None,
        phone_burst_max: int | None = None,
        phone_warm_spawn_max: int | None = None,
        desktop_warm_min: int | None = None,
        phone_warm_min: int | None = None,
        lease_state_store: LeaseStateStore | None = None,
        usage_sink: Callable[..., None] | None = None,
    ) -> None:
        if not workers:
            raise ValueError("at least one worker is required")
        self._default_ttl = default_ttl_sec
        self._parked_ttl = max(30, parked_ttl_sec)
        self._timeout = http_timeout
        self._factory: WorkerFactory = worker_factory or DisabledWorkerFactory()
        self._desktop_burst_max = (
            desktop_burst_max
            if desktop_burst_max is not None
            else env_nonneg_int("DESKTOP_BURST_MAX", 0)
        )
        self._phone_burst_max = (
            phone_burst_max
            if phone_burst_max is not None
            else env_nonneg_int("PHONE_BURST_MAX", 0)
        )
        self._phone_warm_spawn_max = (
            phone_warm_spawn_max
            if phone_warm_spawn_max is not None
            else env_nonneg_int("PHONE_WARM_SPAWN_MAX", 0)
        )
        self._desktop_warm_min = (
            desktop_warm_min
            if desktop_warm_min is not None
            else env_nonneg_int("DESKTOP_WARM_MIN", 0)
        )
        self._phone_warm_min = (
            phone_warm_min
            if phone_warm_min is not None
            else env_nonneg_int("PHONE_WARM_MIN", 0)
        )
        self._lease_state = lease_state_store
        self._usage_sink = usage_sink
        self._lock = threading.Lock()
        self._slots: list[WorkerSlot] = []
        self._pending_recording_finalize: list[str] = []
        self._pending_video_finalize: list[VideoFinalize] = []
        # Seat-state snapshots queued by parked-idle sweep (export before wipe).
        self._pending_seat_state_exports: list[SeatStateExport] = []
        # Watch view-token revocations queued by park/TTL paths (drained by reaper).
        self._pending_watch_revocations: list[WatchRevocation] = []
        # Ephemeral factory handles waiting for an app-driven video pull.
        self._pending_destroys: list[str] = []
        # seat_ids currently mid-spawn (count toward burst / warm caps)
        self._burst_inflight: set[str] = set()
        self._warm_inflight: set[str] = set()
        self._warm_floor_inflight: set[str] = set()
        # Warm-floor warning throttle (per kind key + monotonic timestamp).
        self._warm_floor_warn_key: dict[str, str] = {}
        self._warm_floor_warn_at: dict[str, float] = {}
        # Ephemeral rows loaded from disk awaiting k3s reconcile (not in _slots yet).
        self._deferred_burst_rows: dict[str, LeaseStateRow] = {}
        # Spawned-warm rows loaded from disk awaiting reconcile (not ephemeral).
        self._deferred_warm_rows: dict[str, LeaseStateRow] = {}
        self._lease_state_dirty = False
        for i, w in enumerate(workers):
            if isinstance(w, WorkerSpec):
                self._slots.append(
                    WorkerSlot(
                        base_url=w.url.rstrip("/"),
                        vnc_url=w.vnc_url,
                        inventory_vnc_url=w.vnc_url,
                        kind=w.kind,
                        seat_id=w.id or f"desk{i + 1}",
                        provider=w.provider,
                    )
                )
            else:
                u, v = w
                self._slots.append(
                    WorkerSlot(
                        base_url=u.rstrip("/"),
                        vnc_url=v,
                        inventory_vnc_url=v,
                        kind="desktop",
                        seat_id=f"desk{i + 1}",
                    )
                )

    @property
    def lease_state_store(self) -> LeaseStateStore | None:
        return self._lease_state

    def deferred_burst_rows(self) -> dict[str, LeaseStateRow]:
        """Burst LeaseState rows not yet adopted into _slots (for reconcile)."""
        with self._lock:
            return dict(self._deferred_burst_rows)

    def take_deferred_burst_row(self, seat_id: str) -> LeaseStateRow | None:
        with self._lock:
            return self._deferred_burst_rows.pop(seat_id, None)

    def drop_deferred_burst_row(self, seat_id: str) -> None:
        with self._lock:
            self._deferred_burst_rows.pop(seat_id, None)
        self.persist_lease_state()

    def deferred_warm_rows(self) -> dict[str, LeaseStateRow]:
        """Spawned-warm LeaseState rows not yet adopted into _slots (reconcile)."""
        with self._lock:
            return dict(self._deferred_warm_rows)

    def take_deferred_warm_row(self, seat_id: str) -> LeaseStateRow | None:
        with self._lock:
            return self._deferred_warm_rows.pop(seat_id, None)

    def drop_deferred_warm_row(self, seat_id: str) -> None:
        with self._lock:
            self._deferred_warm_rows.pop(seat_id, None)
        self.persist_lease_state()

    def _snapshot_rows_locked(self) -> dict[str, LeaseStateRow]:
        rows: dict[str, LeaseStateRow] = {}
        live_ids = {s.seat_id for s in self._slots}
        for slot in self._slots:
            row = row_from_slot(slot)
            if row:
                rows[row.seat_id] = row
        for seat_id, row in self._deferred_burst_rows.items():
            if seat_id not in live_ids and seat_id not in rows:
                rows[seat_id] = row
        for seat_id, row in self._deferred_warm_rows.items():
            if seat_id not in live_ids and seat_id not in rows:
                rows[seat_id] = row
        return rows

    def persist_lease_state(self) -> None:
        """Rewrite LeaseState snapshot from live slots + deferred burst rows."""
        if not self._lease_state:
            self._lease_state_dirty = False
            return
        with self._lock:
            # Drop deferred entries once the seat exists in memory.
            for seat_id in list(self._deferred_burst_rows):
                if self._find_seat_locked(seat_id):
                    self._deferred_burst_rows.pop(seat_id, None)
            for seat_id in list(self._deferred_warm_rows):
                if self._find_seat_locked(seat_id):
                    self._deferred_warm_rows.pop(seat_id, None)
            rows = self._snapshot_rows_locked()
            self._lease_state_dirty = False
        try:
            self._lease_state.write_rows(rows)
        except OSError as e:
            logger.warning("lease state write failed: %s", e)

    def _flush_lease_state_if_dirty(self) -> None:
        if self._lease_state_dirty:
            self.persist_lease_state()

    def apply_lease_state(self) -> dict[str, int]:
        """Load snapshot: restore inventory seats; defer ephemeral/warm for reconcile.

        Does not talk to k3s. Returns counts applied / deferred_burst /
        deferred_warm / dropped.
        """
        applied = 0
        deferred = 0
        deferred_warm = 0
        dropped = 0
        if not self._lease_state:
            return {
                "applied": 0,
                "deferred_burst": 0,
                "deferred_warm": 0,
                "dropped": 0,
            }
        loaded = self._lease_state.load()
        with self._lock:
            self._deferred_burst_rows.clear()
            self._deferred_warm_rows.clear()
            for seat_id, row in loaded.items():
                if row.ephemeral:
                    self._deferred_burst_rows[seat_id] = row
                    deferred += 1
                    continue
                slot = self._find_seat_locked(seat_id)
                if row.spawned_warm and not slot:
                    # Warm-floor spawned seats are not static inventory; wait
                    # for reconcile against factory.list_live().
                    self._deferred_warm_rows[seat_id] = row
                    deferred_warm += 1
                    continue
                if not slot:
                    dropped += 1
                    continue
                if slot.kind != row.kind:
                    logger.warning(
                        "lease state kind mismatch seat=%s slot=%s row=%s; drop",
                        seat_id,
                        slot.kind,
                        row.kind,
                    )
                    dropped += 1
                    continue
                apply_row_to_slot(slot, row)
                applied += 1
            # TTL pass so expired leases become parked before first request.
            now = _utcnow()
            self._park_expired_leases_locked(now)
            # Leased desktop rows from older snapshots have no token yet; mint so
            # the reaper can push one (worker /health watch_token_present).
            for slot in self._slots:
                if (
                    slot.kind == "desktop"
                    and slot.state == "leased"
                    and not slot.vnc_token
                ):
                    self._mint_vnc_token_locked(slot, now)
        self.persist_lease_state()
        logger.info(
            "lease state applied applied=%s deferred_burst=%s deferred_warm=%s dropped=%s",
            applied,
            deferred,
            deferred_warm,
            dropped,
        )
        return {
            "applied": applied,
            "deferred_burst": deferred,
            "deferred_warm": deferred_warm,
            "dropped": dropped,
        }

    def reconcile_pool(self) -> dict[str, int]:
        """Reconcile burst + spawned-warm rows with factory.list_live()."""
        warm_stats = warm_floor.reconcile_warm(self)
        burst_stats = burst_seats.reconcile_burst(self)
        stats = {
            "listed": int(burst_stats.get("listed", 0))
            + int(warm_stats.get("listed", 0)),
            "adopted": int(burst_stats.get("adopted", 0))
            + int(warm_stats.get("adopted", 0)),
            "destroyed": int(burst_stats.get("destroyed", 0))
            + int(warm_stats.get("destroyed", 0)),
            "dropped_deferred": int(burst_stats.get("dropped_deferred", 0))
            + int(warm_stats.get("dropped_deferred", 0)),
            "list_failed": max(
                int(burst_stats.get("list_failed", 0)),
                int(warm_stats.get("list_failed", 0)),
            ),
        }
        if stats["list_failed"] == 0:
            for kind in ("desktop", "phone"):
                self.retire_warm_extras(kind)  # type: ignore[arg-type]
                self.ensure_warm_floor(kind)  # type: ignore[arg-type]
        return stats

    @property
    def worker_count(self) -> int:
        return len(self._slots)

    @property
    def parked_ttl_sec(self) -> int:
        return self._parked_ttl

    def parked_ttl_for(self, slot: WorkerSlot) -> int:
        """Parked-idle TTL for this slot: tenant override (min 30 s) else pool default."""
        if slot.parked_ttl_sec is not None:
            return max(30, slot.parked_ttl_sec)
        return self._parked_ttl

    def _clear_watch_fields_locked(self, slot: WorkerSlot) -> None:
        slot.vnc_token = None
        slot.vnc_token_expires_at = None
        slot.vnc_control_code_hash = None
        slot.vnc_control_code_expires_at = None
        slot.vnc_control_until = None

    def _mint_vnc_token_locked(self, slot: WorkerSlot, now: datetime) -> None:
        """Mint/rotate the per-lease desktop watch token (under lock)."""
        if slot.kind != "desktop" or slot.provider or slot.cloud_watch_url:
            return
        if slot.state != "leased" or slot.expires_at is None:
            return
        slot.vnc_token = mint_view_token()
        slot.vnc_token_expires_at = slot.expires_at
        # A new lease interval invalidates any code armed for the prior one.
        slot.vnc_control_code_hash = None
        slot.vnc_control_code_expires_at = None
        slot.vnc_control_until = None
        self._lease_state_dirty = True

    def _queue_watch_revocation_locked(self, slot: WorkerSlot) -> bool:
        """Queue a worker watch revocation for this park/free transition.

        Clears watch auth state on the slot. At most one revocation is queued
        per transition because the fields are cleared here.
        """
        had_watch = bool(
            slot.vnc_token or slot.vnc_control_code_hash or slot.vnc_control_until
        )
        if had_watch and slot.kind == "desktop" and slot.session_id:
            self._pending_watch_revocations.append(
                WatchRevocation(
                    session_id=slot.session_id,
                    worker_url=slot.base_url,
                    token=slot.vnc_token,
                )
            )
            self._lease_state_dirty = True
        self._clear_watch_fields_locked(slot)
        return had_watch

    def _expire_watch_control_codes_locked(self, now: datetime) -> bool:
        """Auto-expire unused armed codes (gateway-side mirror of worker check)."""
        changed = False
        for slot in self._slots:
            if slot.state != "leased" or not slot.vnc_control_code_hash:
                continue
            deadline = slot.vnc_control_code_expires_at or slot.vnc_control_until
            if deadline is not None and deadline <= now:
                slot.vnc_control_code_hash = None
                slot.vnc_control_code_expires_at = None
                slot.vnc_control_until = None
                changed = True
        return changed

    def effective_vnc(self, slot: WorkerSlot) -> str:
        # Cloud HITL: vendor watch_url (not scrcpy / udid).
        if slot.cloud_watch_url:
            return slot.cloud_watch_url
        base = slot.inventory_vnc_url or slot.vnc_url
        if slot.kind == "phone" and slot.bound_serial and not slot.provider:
            return vnc_url_with_udid(base, slot.bound_serial)
        # Per-lease desktop view token: only while leased; free/parked stay tokenless.
        if slot.kind == "desktop" and slot.state == "leased" and slot.vnc_token:
            return watch_url_with_token(
                slot.vnc_url,
                token=slot.vnc_token,
                expires_at=slot.vnc_token_expires_at,
            )
        return slot.vnc_url

    def _effective_vnc(self, slot: WorkerSlot) -> str:
        return self.effective_vnc(slot)

    def _lease_info(self, slot: WorkerSlot, *, reattached: bool = False) -> LeaseInfo:
        assert slot.session_id is not None and slot.expires_at is not None
        return LeaseInfo(
            session_id=slot.session_id,
            worker_base_url=slot.base_url,
            vnc_url=self._effective_vnc(slot),
            expires_at=slot.expires_at,
            kind=slot.kind,
            seat_id=slot.seat_id,
            agent_id=slot.agent_id,
            job_id=slot.job_id,
            recording=bool(slot.recording),
            reattached=reattached,
            workspace_id=slot.attached_workspace_id,
            workspace_auto_export=bool(slot.workspace_auto_export),
            workspace_status=slot.workspace_status or "none",
            preserve_state=bool(slot.preserve_state),
            seat_state_status=slot.seat_state_status or "none",
            seat_work_max_bytes=slot.seat_work_max_bytes,
            record_video=bool(slot.video_recording_id),
            vnc_token=(
                slot.vnc_token
                if slot.kind == "desktop" and slot.state == "leased"
                else None
            ),
            vnc_token_expires_at=(
                slot.vnc_token_expires_at
                if slot.kind == "desktop" and slot.state == "leased"
                else None
            ),
        )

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

    def set_workspace_attach(
        self,
        session_id: str,
        workspace_id: str | None,
        *,
        auto_export: bool = False,
        status: WorkspaceStatus | None = None,
    ) -> bool:
        """Stash attached workspace + auto-export flag on leased/parked slot."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            slot.attached_workspace_id = workspace_id
            slot.workspace_auto_export = bool(auto_export) if workspace_id else False
            if status is not None:
                slot.workspace_status = status
            elif not workspace_id:
                slot.workspace_status = "none"
            self._lease_state_dirty = True
        self.persist_lease_state()
        return True

    def set_workspace_status(
        self, session_id: str, status: WorkspaceStatus
    ) -> bool:
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            slot.workspace_status = status
            self._lease_state_dirty = True
        self.persist_lease_state()
        return True

    def get_workspace_attach(
        self, session_id: str
    ) -> tuple[str | None, bool]:
        """Return (attached_workspace_id, workspace_auto_export) for held session."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return None, False
            return slot.attached_workspace_id, bool(slot.workspace_auto_export)

    def get_workspace_status(self, session_id: str) -> WorkspaceStatus:
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return "none"
            return slot.workspace_status or "none"

    def set_seat_state_status(
        self, session_id: str, status: SeatStateStatus
    ) -> bool:
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            slot.seat_state_status = status
            self._lease_state_dirty = True
        self.persist_lease_state()
        return True

    def get_seat_state_status(self, session_id: str) -> SeatStateStatus:
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return "none"
            return slot.seat_state_status or "none"

    def _claim_export_locked(self, slot: WorkerSlot) -> SeatStateExport | None:
        """Claim this slot's wipe transition for export (idempotent under lock)."""
        if (
            not slot.preserve_state
            or not slot.attached_workspace_id
            or not slot.session_id
            or slot.seat_state_exported
        ):
            return None
        slot.seat_state_exported = True
        return SeatStateExport(
            session_id=slot.session_id,
            worker_url=slot.base_url,
            workspace_id=slot.attached_workspace_id,
            tenant_id=slot.tenant_id,
        )

    def claim_seat_state_export(
        self, session_id: str, *, override: bool | None = None
    ) -> SeatStateExport | None:
        """Claim a wipe-time profile export; None when not applicable/already done."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return None
            if override is False:
                return None
            if override is None:
                return self._claim_export_locked(slot)
            if (
                not slot.attached_workspace_id
                or not slot.session_id
                or slot.seat_state_exported
            ):
                return None
            slot.seat_state_exported = True
            return SeatStateExport(
                session_id=session_id,
                worker_url=slot.base_url,
                workspace_id=slot.attached_workspace_id,
                tenant_id=slot.tenant_id,
            )

    def drain_seat_state_exports(self) -> list[SeatStateExport]:
        """Snapshots queued by parked-idle sweep; export before reset/destroy."""
        with self._lock:
            out = list(self._pending_seat_state_exports)
            self._pending_seat_state_exports.clear()
            return out

    def drain_watch_revocations(self) -> list[WatchRevocation]:
        """Watch revocations queued by park / lease-TTL expiry; reaper drains."""
        with self._lock:
            out = list(self._pending_watch_revocations)
            self._pending_watch_revocations.clear()
            return out

    def leased_watch_tokens(self) -> list[WatchTokenState]:
        """Leased desktop slots carrying a live view token (reaper re-push)."""
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            out: list[WatchTokenState] = []
            for slot in self._slots:
                if (
                    slot.kind == "desktop"
                    and slot.state == "leased"
                    and slot.session_id
                    and slot.vnc_token
                ):
                    out.append(
                        WatchTokenState(
                            session_id=slot.session_id,
                            seat_id=slot.seat_id,
                            worker_url=slot.base_url,
                            token=slot.vnc_token,
                            expires_at=slot.vnc_token_expires_at,
                        )
                    )
        self._flush_lease_state_if_dirty()
        return out

    def arm_watch_control(
        self,
        session_id: str,
        *,
        code_hash: str,
        ttl_sec: int,
        code_ttl_sec: int,
    ) -> WatchControlResult:
        """Arm a pending one-time control code hash on a leased desktop slot."""
        now = _utcnow()
        arm: WatchControlArm | None = None
        error: Literal["not_found", "not_desktop"] | None = None
        with self._lock:
            self._park_expired_leases_locked(now)
            slot = self._find_locked(session_id)
            if not slot or slot.state != "leased" or slot.expires_at is None:
                error = "not_found"
            elif slot.kind != "desktop":
                error = "not_desktop"
            else:
                control_until = slot.expires_at
                code_expires_at = now + timedelta(seconds=max(1, int(code_ttl_sec)))
                if code_expires_at > control_until:
                    code_expires_at = control_until
                slot.vnc_control_code_hash = code_hash
                slot.vnc_control_code_expires_at = code_expires_at
                slot.vnc_control_until = control_until
                self._lease_state_dirty = True
                arm = WatchControlArm(
                    session_id=session_id,
                    seat_id=slot.seat_id,
                    worker_url=slot.base_url,
                    code_hash=code_hash,
                    code_expires_at=code_expires_at,
                    control_until=control_until,
                    ttl_sec=int(ttl_sec),
                )
        if arm is not None:
            self.persist_lease_state()
        else:
            self._flush_lease_state_if_dirty()
        return WatchControlResult(arm=arm, error=error)

    def disable_watch_control(
        self, session_id: str, *, expected_hash: str | None = None
    ) -> WatchControlResult:
        """Clear armed/active control fields on a leased desktop slot."""
        now = _utcnow()
        target: WatchControlTarget | None = None
        error: Literal["not_found", "not_desktop"] | None = None
        changed = False
        with self._lock:
            self._park_expired_leases_locked(now)
            slot = self._find_locked(session_id)
            if not slot or slot.state != "leased":
                error = "not_found"
            elif slot.kind != "desktop":
                error = "not_desktop"
            else:
                target = WatchControlTarget(
                    session_id=session_id,
                    seat_id=slot.seat_id,
                    worker_url=slot.base_url,
                )
                if (
                    expected_hash is None
                    or slot.vnc_control_code_hash == expected_hash
                ):
                    if (
                        slot.vnc_control_code_hash
                        or slot.vnc_control_code_expires_at
                        or slot.vnc_control_until
                    ):
                        changed = True
                    slot.vnc_control_code_hash = None
                    slot.vnc_control_code_expires_at = None
                    slot.vnc_control_until = None
                    if changed:
                        self._lease_state_dirty = True
        if target is not None and changed:
            self.persist_lease_state()
        else:
            self._flush_lease_state_if_dirty()
        return WatchControlResult(target=target, error=error)

    def sessions_needing_workspace_import(self) -> list[tuple[str, str]]:
        """(session_id, workspace_id) pairs still importing (e.g. after restart)."""
        with self._lock:
            out: list[tuple[str, str]] = []
            for slot in self._slots:
                if (
                    slot.state in ("leased", "parked")
                    and slot.session_id
                    and slot.attached_workspace_id
                    and (slot.workspace_status or "none") == "importing"
                ):
                    out.append((slot.session_id, slot.attached_workspace_id))
            return out

    def held_worker(self, session_id: str) -> WorkerSlot | None:
        """Leased or parked slot (for workspace auto-export before wipe)."""
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                slot = None
        self._flush_lease_state_if_dirty()
        return slot

    def set_recording(self, session_id: str, value: bool) -> bool:
        """Toggle journal capture for a leased or parked session. Returns False if missing."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            slot.recording = bool(value)
            return True

    def is_recording(self, session_id: str) -> bool:
        with self._lock:
            slot = self._find_locked(session_id)
            return bool(slot and slot.state == "leased" and slot.recording)

    def drain_recording_finalizes(self) -> list[str]:
        """Session ids parked/freed while recording; caller should RecordingStore.finalize."""
        with self._lock:
            out = list(dict.fromkeys(self._pending_recording_finalize))
            self._pending_recording_finalize.clear()
            return out

    def drain_video_finalizes(self) -> list[VideoFinalize]:
        """Captures stopped by lease-TTL park / sweep; caller must pull before reset."""
        with self._lock:
            out = list(self._pending_video_finalize)
            self._pending_video_finalize.clear()
            return out

    def _queue_recording_finalize_locked(self, slot: WorkerSlot) -> None:
        if (
            slot.recording or slot.video_requested or slot.video_recording_id
        ) and slot.session_id:
            self._pending_recording_finalize.append(slot.session_id)
            slot.recording = False

    def _queue_video_finalize_locked(
        self, slot: WorkerSlot, *, destroy_handle: str | None = None
    ) -> bool:
        """Queue a stop+pull for this slot. Returns True when one was queued."""
        if slot.video_recording_id and slot.session_id:
            self._pending_video_finalize.append(
                VideoFinalize(
                    session_id=slot.session_id,
                    worker_url=slot.base_url,
                    recording_id=slot.video_recording_id,
                    fps=slot.video_fps,
                    destroy_handle=destroy_handle,
                )
            )
            slot.video_recording_id = None
            slot.video_fps = None
            return True
        return False

    def destroy_ephemeral(self, handle: str | None) -> None:
        """Destroy a deferred ephemeral factory handle (after its video pull)."""
        if handle:
            self._destroy_factory_handle(handle)

    def flush_pending_destroys(self) -> int:
        """Destroy ephemeral handles deferred by app-driven recycle paths."""
        with self._lock:
            handles = list(self._pending_destroys)
            self._pending_destroys.clear()
        for handle in handles:
            self._destroy_factory_handle(handle)
        return len(handles)

    def set_video_requested(self, session_id: str, value: bool) -> bool:
        """Remember record_video opt-in for this session (survives park → acquire)."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            slot.video_requested = bool(value)
            self._lease_state_dirty = True
        self.persist_lease_state()
        return True

    def get_video_requested(self, session_id: str) -> bool:
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            return bool(slot.video_requested)

    def set_video_recording(
        self, session_id: str, recording_id: str | None, *, fps: int | None = None
    ) -> bool:
        """Attach (or clear) the active worker capture handle for this session."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            slot.video_recording_id = recording_id
            slot.video_fps = int(fps) if (recording_id and fps is not None) else None
            self._lease_state_dirty = True
        self.persist_lease_state()
        return True

    def get_video_recording(self, session_id: str) -> tuple[str, int | None] | None:
        """(recording_id, fps) for a leased/parked session with an active capture."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free" or not slot.video_recording_id:
                return None
            return slot.video_recording_id, slot.video_fps

    def take_video_recording(
        self, session_id: str
    ) -> tuple[str, int | None] | None:
        """Atomically take the capture handle off the slot (app-driven park/recycle)."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free" or not slot.video_recording_id:
                return None
            handle = (slot.video_recording_id, slot.video_fps)
            slot.video_recording_id = None
            slot.video_fps = None
            self._lease_state_dirty = True
        self.persist_lease_state()
        return handle

    def worker_urls(self) -> list[str]:
        return [s.base_url for s in self._slots]

    def free_count_for(self, kind: SeatKind) -> int:
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            n = sum(1 for s in self._slots if s.state == "free" and s.kind == kind)
        self._flush_lease_state_if_dirty()
        return n

    def claimable_free_count_for(self, kind: SeatKind) -> int:
        """Free seats the default lease path will actually claim.

        Phone without seat_id is cloud-only (provider set); physical seats need a pin.
        """
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            n = warm_floor.free_claimable_count_locked(self._slots, kind)
        self._flush_lease_state_if_dirty()
        return n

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

    def _burst_in_use_locked(self, kind: SeatKind) -> int:
        total = burst_seats.burst_in_use(self._slots, self._burst_inflight, kind)
        total += sum(1 for s in self._slots if s.spawned_warm and s.kind == kind)
        prefix = "phone-warm-" if kind == "phone" else "desk-warm-"
        total += sum(1 for sid in self._warm_floor_inflight if sid.startswith(prefix))
        return total

    def _destroy_factory_handle(self, handle: str | None) -> None:
        burst_seats.destroy_factory_handle(self._factory, handle)

    def _cloud_teardown_payload_locked(self, slot: WorkerSlot) -> dict[str, str] | None:
        return cloud_phone_seats.teardown_payload(slot)

    def _clear_to_free_locked(
        self, slot: WorkerSlot, *, queue_video: bool = True
    ) -> None:
        self._queue_recording_finalize_locked(slot)
        if queue_video:
            self._queue_video_finalize_locked(slot)
        slot.state = "free"
        slot.session_id = None
        slot.agent_id = None
        slot.job_id = None
        slot.expires_at = None
        slot.parked_at = None
        slot.recording = False
        slot.video_requested = False
        slot.video_recording_id = None
        slot.video_fps = None
        slot.tenant_id = None
        slot.parked_ttl_sec = None
        slot.attached_workspace_id = None
        slot.workspace_auto_export = False
        slot.workspace_status = "none"
        slot.preserve_state = False
        slot.seat_state_status = "none"
        slot.seat_state_exported = False
        slot.seat_work_max_bytes = None
        self._clear_watch_fields_locked(slot)
        # Drop live cloud session fields; inventory provider name stays.
        slot.provider_session_id = None
        slot.cloud_watch_url = None
        slot.cloud_unlock = None
        if slot.provider:
            slot.bound_serial = None
            slot.vnc_url = slot.inventory_vnc_url

    def session_tenant(self, session_id: str) -> str | None:
        """Tenant that owns a leased or parked session, if any."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return None
            return slot.tenant_id

    def tenant_held_count(self, tenant_id: str) -> int:
        """Leased + parked slots owned by tenant_id (plan concurrent usage)."""
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            return sum(
                1
                for s in self._slots
                if s.tenant_id == tenant_id and s.state in ("leased", "parked")
            )

    def tenant_lease_is_reattach(
        self,
        tenant_id: str,
        *,
        kind: SeatKind,
        job_id: str | None,
        seat_id: str | None,
    ) -> bool:
        """True if this lease would reclaim an existing parked seat for the tenant."""
        pin = (seat_id or "").strip() or None
        jid = (job_id or "").strip() or None
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            if jid:
                for slot in self._slots:
                    if (
                        slot.state == "parked"
                        and slot.job_id == jid
                        and slot.kind == kind
                        and slot.tenant_id == tenant_id
                    ):
                        return True
            if pin:
                slot = self._find_seat_locked(pin)
                if (
                    slot
                    and slot.state == "parked"
                    and slot.kind == kind
                    and slot.tenant_id == tenant_id
                ):
                    return True
            return False

    def _seat_allowed_locked(
        self, seat_id: str, allowed_seat_ids: set[str] | None
    ) -> bool:
        if allowed_seat_ids is None:
            return True
        return seat_id in allowed_seat_ids

    def _emit_usage_locked(self, event: str, slot: WorkerSlot, now: datetime) -> None:
        """Append one usage-ledger transition (no-op without sink; never raises)."""
        sink = self._usage_sink
        if sink is None or not slot.session_id:
            return
        try:
            sink(
                event,
                ts=now,
                tenant_id=slot.tenant_id,
                seat_id=slot.seat_id,
                seat_kind=slot.kind,
                session_id=slot.session_id,
                ephemeral=bool(slot.ephemeral),
                provider=slot.provider,
            )
        except Exception as e:
            logger.warning(
                "usage sink failed event=%s seat=%s session=%s: %s",
                event,
                slot.seat_id,
                slot.session_id,
                e,
            )

    def _park_locked(
        self,
        slot: WorkerSlot,
        now: datetime,
        *,
        queue_video: bool = True,
        usage_event: str = "park",
    ) -> None:
        self._queue_recording_finalize_locked(slot)
        if queue_video:
            self._queue_video_finalize_locked(slot)
        # Clear watch auth immediately; queue worker revocation (reaper or HTTP drain).
        self._queue_watch_revocation_locked(slot)
        slot.state = "parked"
        slot.expires_at = None
        slot.parked_at = now
        # session_id / agent_id / job_id / cloud session retained for reattach
        # video_requested survives park so acquire can start a new segment.
        self._emit_usage_locked(usage_event, slot, now)

    def _park_expired_leases_locked(self, now: datetime) -> bool:
        """Park lease-TTL expiry. Returns True if any slot changed."""
        changed = False
        for slot in self._slots:
            if (
                slot.state == "leased"
                and slot.expires_at is not None
                and slot.expires_at <= now
            ):
                self._park_locked(slot, now, usage_event="expire")
                changed = True
        if self._expire_watch_control_codes_locked(now):
            changed = True
        if changed:
            self._lease_state_dirty = True
        return changed

    def _sweep_parked_idle_locked(
        self, now: datetime
    ) -> tuple[list[str], list[dict[str, str]], list[str]]:
        """Free parked slots past idle TTL.

        Returns (reset_urls for reserved seats, cloud teardowns, burst destroy handles).
        Ephemeral seats are removed (not returned to free).
        """
        urls: list[str] = []
        teardowns: list[dict[str, str]] = []
        destroy_handles: list[str] = []
        for slot in list(self._slots):
            if slot.state != "parked" or slot.parked_at is None:
                continue
            age = (now - slot.parked_at).total_seconds()
            if age < self.parked_ttl_for(slot):
                continue
            self._emit_usage_locked("expire", slot, now)
            td = self._cloud_teardown_payload_locked(slot)
            if td:
                teardowns.append(td)
            export = self._claim_export_locked(slot)
            if slot.ephemeral:
                self._queue_recording_finalize_locked(slot)
                # A pending video or seat-state export pulls from the pod first,
                # then destroys it.
                deferred = self._queue_video_finalize_locked(
                    slot,
                    destroy_handle=(
                        slot.factory_handle
                        if export is None and slot.factory_handle
                        else None
                    ),
                )
                if export is not None:
                    export.destroy_handle = slot.factory_handle
                    self._pending_seat_state_exports.append(export)
                elif slot.factory_handle and not deferred:
                    destroy_handles.append(slot.factory_handle)
                self._slots.remove(slot)
            else:
                if export is not None:
                    self._pending_seat_state_exports.append(export)
                urls.append(slot.base_url)
                self._clear_to_free_locked(slot)
        return urls, teardowns, destroy_handles

    def _teardown_cloud(self, payload: dict[str, str]) -> None:
        cloud_phone_seats.teardown(payload)

    def sweep_expired(self) -> list[str]:
        """Park lease-TTL expiry; free parked-idle slots and return URLs to reset."""
        with self._lock:
            now = _utcnow()
            self._park_expired_leases_locked(now)
            urls, teardowns, destroy_handles = self._sweep_parked_idle_locked(now)
            if urls or teardowns or destroy_handles:
                self._lease_state_dirty = True
        for td in teardowns:
            self._teardown_cloud(td)
        for handle in destroy_handles:
            self._destroy_factory_handle(handle)
        self.persist_lease_state()
        for kind in ("desktop", "phone"):
            self.retire_warm_extras(kind)  # type: ignore[arg-type]
            self.ensure_warm_floor(kind)  # type: ignore[arg-type]
        return urls

    def free_count(self) -> int:
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            n = sum(1 for s in self._slots if s.state == "free")
        self._flush_lease_state_if_dirty()
        return n

    def leased_count(self) -> int:
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            n = sum(1 for s in self._slots if s.state == "leased")
        self._flush_lease_state_if_dirty()
        return n

    def parked_count(self) -> int:
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            n = sum(1 for s in self._slots if s.state == "parked")
        self._flush_lease_state_if_dirty()
        return n

    def list_seats(self) -> list[dict[str, Any]]:
        """Per-worker inventory for ops / Desk (state, session, vnc, kind)."""
        with self._lock:
            now = _utcnow()
            self._park_expired_leases_locked(now)
            seats: list[dict[str, Any]] = []
            for slot in self._slots:
                seat: dict[str, Any] = {
                    "id": slot.seat_id,
                    "kind": slot.kind,
                    "state": slot.state,
                    "vnc_url": self._effective_vnc(slot),
                    "worker_base_url": slot.base_url,
                    "session_id": slot.session_id,
                    "agent_id": slot.agent_id,
                    "job_id": slot.job_id,
                    "expires_at": slot.expires_at.isoformat() if slot.expires_at else None,
                    "parked_at": slot.parked_at.isoformat() if slot.parked_at else None,
                    "ephemeral": slot.ephemeral,
                    "warm_spawned": slot.warm_spawned,
                    "spawned_warm": slot.spawned_warm,
                }
                if slot.kind == "desktop":
                    seat["seat_work_capacity_bytes"] = slot.seat_work_capacity_bytes
                    seat["seat_work_max_bytes"] = slot.seat_work_max_bytes
                    seat["vnc_token_expires_at"] = (
                        format_utc(slot.vnc_token_expires_at)
                        if slot.state == "leased" and slot.vnc_token
                        else None
                    )
                    seat["vnc_control_code_expires_at"] = (
                        format_utc(slot.vnc_control_code_expires_at)
                        if slot.state == "leased"
                        else None
                    )
                    seat["vnc_control_until"] = (
                        format_utc(slot.vnc_control_until)
                        if slot.state == "leased"
                        else None
                    )
                if slot.kind == "phone":
                    seat["bound_serial"] = slot.bound_serial
                    if slot.provider:
                        seat["provider"] = slot.provider
                        seat["provider_session_id"] = slot.provider_session_id
                seats.append(seat)
        self._flush_lease_state_if_dirty()
        return seats

    # --- Collaborator delegates (I/O lives in *_seats modules) ---

    def _worker_device_bind(
        self,
        worker_url: str,
        *,
        connect: str,
        unlock: str | None,
    ) -> tuple[int, Any]:
        return physical_phone_seats.worker_device_bind(
            self._timeout, worker_url, connect=connect, unlock=unlock
        )

    def _provision_and_bind_cloud(self, seat_id: str, *, lease_ttl_sec: int) -> None:
        """Provision via CloudPhoneProvider and bind the phone worker (outside lock)."""
        cloud_phone_seats.provision_and_bind(self, seat_id, lease_ttl_sec=lease_ttl_sec)

    def _reconnect_cloud_adb(self, seat_id: str) -> None:
        """Re-adb connect (+ unlock) for an existing cloud session (park → acquire)."""
        cloud_phone_seats.reconnect_adb(self, seat_id)

    def _abort_claimed_lease(self, seat_id: str) -> None:
        """Undo a claimed lease after cloud provision / burst failure."""
        destroy_handle: str | None = None
        teardown: dict[str, str] | None = None
        kind: SeatKind | None = None
        with self._lock:
            slot = self._find_seat_locked(seat_id)
            if not slot or slot.state != "leased":
                return
            kind = slot.kind
            self._emit_usage_locked("recycle", slot, _utcnow())
            teardown = self._cloud_teardown_payload_locked(slot)
            if slot.ephemeral:
                destroy_handle = slot.factory_handle
                self._slots.remove(slot)
            else:
                self._clear_to_free_locked(slot)
            self._lease_state_dirty = True
        if teardown:
            self._teardown_cloud(teardown)
        self._destroy_factory_handle(destroy_handle)
        self.persist_lease_state()
        if kind:
            self.retire_warm_extras(kind)
            self._schedule_warm_floor(kind)

    def lease(
        self,
        *,
        agent_id: str | None = None,
        job_id: str | None = None,
        ttl_sec: int | None = None,
        kind: SeatKind = "desktop",
        seat_id: str | None = None,
        allowed_seat_ids: set[str] | None = None,
        tenant_id: str | None = None,
        parked_ttl_sec: int | None = None,
        seat_work_max_bytes: int | None = None,
        workspace_id: str | None = None,
        new_seat: bool = False,
        preserve_state: bool = False,
    ) -> LeaseInfo | None:
        """Reattach a parked seat for job_id if present; else claim a free worker of kind.

        Phone without seat_id: cloud seats only (inventory provider set). Physical phone
        seats require an exact seat_id pin. Optional seat_id claims that seat if free or
        parked (raises SeatPinError otherwise).

        When reserved claimable seats of kind are full and BURST_MAX > 0, spawn via
        WorkerFactory. Cloud seats: provision + worker bind after claim. Raises
        CloudPhoneProviderError on provider/bind failure (seat returned to free).
        Raises WorkerFactoryError on burst spawn failure.

        allowed_seat_ids: when set, only those seats may be claimed (soft tenancy).
        Burst is skipped when an allowlist is set (customers cannot spawn outside pool).

        parked_ttl_sec: per-tenant parked-idle TTL stored on the slot (None =
        pool default PARKED_TTL_SEC); survives park/acquire.

        seat_work_max_bytes (desktop): only claim seats whose capacity ≥ request;
        otherwise burst with injected SEAT_WORK_MAX_BYTES (when enabled).
        """
        ttl = _clamp_ttl(ttl_sec if ttl_sec is not None else self._default_ttl)
        now = _utcnow()
        cloud_reattach_seat: str | None = None
        cloud_provision_seat: str | None = None
        info: LeaseInfo | None = None
        claimed_from_free = False
        pin = (seat_id or "").strip() or None
        work_req = (
            int(seat_work_max_bytes)
            if kind == "desktop"
            and seat_work_max_bytes is not None
            and seat_work_max_bytes > 0
            else None
        )

        # Probe desktop capacities before claim (cached unless missing).
        if kind == "desktop":
            if pin:
                self.refresh_seat_work_capacities(seat_id=pin)
            else:
                self.refresh_seat_work_capacities(kind="desktop")

        with self._lock:
            self._park_expired_leases_locked(now)

            # Reattach only when the caller did not ask for something specific:
            # an explicit pin, new_seat, or a different workspace must win.
            if job_id and not new_seat and not pin:
                for slot in self._slots:
                    if (
                        slot.state == "parked"
                        and slot.job_id == job_id
                        and slot.kind == kind
                        and self._seat_allowed_locked(slot.seat_id, allowed_seat_ids)
                        and (tenant_id is None or slot.tenant_id == tenant_id)
                        and (
                            workspace_id is None
                            or slot.attached_workspace_id == workspace_id
                        )
                    ):
                        slot.state = "leased"
                        slot.parked_at = None
                        slot.agent_id = agent_id if agent_id is not None else slot.agent_id
                        slot.expires_at = now + timedelta(seconds=ttl)
                        if tenant_id is not None:
                            slot.tenant_id = tenant_id
                            slot.parked_ttl_sec = parked_ttl_sec
                        elif parked_ttl_sec is not None:
                            slot.parked_ttl_sec = parked_ttl_sec
                        # Reattach keeps prior ceiling; refresh advertise from capacity.
                        if slot.seat_work_max_bytes is None:
                            self._apply_seat_work_ceiling(slot, None)
                        self._mint_vnc_token_locked(slot, now)
                        self._emit_usage_locked("acquire", slot, now)
                        info = self._lease_info(slot, reattached=True)
                        if slot.provider:
                            cloud_reattach_seat = slot.seat_id
                        break

            if info is None and pin:
                if not self._seat_allowed_locked(pin, allowed_seat_ids):
                    raise SeatPinError(f"seat {pin!r} not found", code="seat_not_found")
                slot = self._find_seat_locked(pin)
                if not slot:
                    raise SeatPinError(f"seat {pin!r} not found", code="seat_not_found")
                if slot.kind != kind:
                    raise SeatPinError(
                        f"seat {pin!r} is kind={slot.kind!r}, requested {kind!r}",
                        code="seat_kind_mismatch",
                    )
                if slot.state == "leased":
                    raise SeatPinError(f"seat {pin!r} is already leased", code="seat_busy")
                if slot.state not in ("free", "parked"):
                    raise SeatPinError(f"seat {pin!r} is unavailable", code="seat_busy")
                was_parked = slot.state == "parked"
                if (
                    not was_parked
                    and work_req is not None
                    and not self._seat_fits_work_request(slot, work_req)
                ):
                    raise SeatPinError(
                        f"seat {pin!r} seat_work capacity "
                        f"{self._capacity_of(slot)} < requested {work_req}",
                        code="seat_work_too_small",
                    )
                if slot.state == "free":
                    claimed_from_free = True
                    slot.session_id = str(uuid.uuid4())
                    slot.agent_id = agent_id
                    slot.job_id = job_id
                    slot.preserve_state = bool(preserve_state)
                    slot.seat_state_status = "none"
                    slot.seat_state_exported = False
                else:
                    if agent_id is not None:
                        slot.agent_id = agent_id
                    if job_id is not None:
                        slot.job_id = job_id
                slot.state = "leased"
                slot.parked_at = None
                slot.expires_at = now + timedelta(seconds=ttl)
                if tenant_id is not None:
                    slot.tenant_id = tenant_id
                    slot.parked_ttl_sec = parked_ttl_sec
                elif parked_ttl_sec is not None:
                    slot.parked_ttl_sec = parked_ttl_sec
                if not was_parked:
                    self._apply_seat_work_ceiling(slot, work_req)
                elif slot.seat_work_max_bytes is None:
                    self._apply_seat_work_ceiling(slot, None)
                self._mint_vnc_token_locked(slot, now)
                self._emit_usage_locked(
                    "acquire" if was_parked else "lease", slot, now
                )
                info = self._lease_info(slot, reattached=was_parked)
                if slot.provider:
                    if slot.provider_session_id:
                        cloud_reattach_seat = slot.seat_id
                    else:
                        cloud_provision_seat = slot.seat_id

            if info is None:
                for slot in self._slots:
                    if slot.state != "free" or slot.kind != kind:
                        continue
                    if not self._seat_allowed_locked(slot.seat_id, allowed_seat_ids):
                        continue
                    # Phone default: cloud only; physical requires seat_id pin above.
                    if kind == "phone" and not slot.provider:
                        continue
                    if not self._seat_fits_work_request(slot, work_req):
                        continue
                    claimed_from_free = True
                    sid = str(uuid.uuid4())
                    slot.state = "leased"
                    slot.session_id = sid
                    slot.agent_id = agent_id
                    slot.job_id = job_id
                    slot.expires_at = now + timedelta(seconds=ttl)
                    slot.parked_at = None
                    slot.preserve_state = bool(preserve_state)
                    slot.seat_state_status = "none"
                    slot.seat_state_exported = False
                    if tenant_id is not None:
                        slot.tenant_id = tenant_id
                        slot.parked_ttl_sec = parked_ttl_sec
                    elif parked_ttl_sec is not None:
                        slot.parked_ttl_sec = parked_ttl_sec
                    self._apply_seat_work_ceiling(slot, work_req)
                    self._mint_vnc_token_locked(slot, now)
                    self._emit_usage_locked("lease", slot, now)
                    info = self._lease_info(slot)
                    if slot.provider:
                        cloud_provision_seat = slot.seat_id
                    break

        if info is None:
            # Exact pin never falls through to burst.
            if pin:
                self._flush_lease_state_if_dirty()
                return None
            # Soft tenancy: do not burst outside the customer allowlist.
            if allowed_seat_ids is not None:
                self._flush_lease_state_if_dirty()
                return None
            return self._lease_burst(
                kind=kind,
                agent_id=agent_id,
                job_id=job_id,
                ttl=ttl,
                tenant_id=tenant_id,
                parked_ttl_sec=parked_ttl_sec,
                seat_work_max_bytes=work_req,
                preserve_state=preserve_state,
            )

        if cloud_reattach_seat:
            self._reconnect_cloud_adb(cloud_reattach_seat)
            with self._lock:
                slot = self._find_seat_locked(cloud_reattach_seat)
                if slot and slot.state == "leased":
                    info = self._lease_info(slot)
            self.persist_lease_state()
            return info

        if cloud_provision_seat:
            try:
                self._provision_and_bind_cloud(cloud_provision_seat, lease_ttl_sec=ttl)
            except Exception:
                self._abort_claimed_lease(cloud_provision_seat)
                raise
            with self._lock:
                slot = self._find_seat_locked(cloud_provision_seat)
                if not slot or slot.state != "leased":
                    self.persist_lease_state()
                    return None
                info = self._lease_info(slot)
            self.persist_lease_state()
            if claimed_from_free:
                self._schedule_warm_floor(kind)
            return info

        self.persist_lease_state()
        if claimed_from_free:
            self._schedule_warm_floor(kind)
        return info

    def _phone_burst_provider(self) -> str:
        return burst_seats.phone_burst_provider()

    def _lease_burst(
        self,
        *,
        kind: SeatKind,
        agent_id: str | None,
        job_id: str | None,
        ttl: int,
        tenant_id: str | None = None,
        parked_ttl_sec: int | None = None,
        seat_work_max_bytes: int | None = None,
        preserve_state: bool = False,
    ) -> LeaseInfo | None:
        """Spawn an ephemeral seat when reserved inventory is exhausted.

        Phone burst: spawn ADB worker Pod, then CloudPhoneProvider.provision + bind
        (same as reserved cloud seats). Watch URL comes from the provider.
        """
        info = burst_seats.lease_burst(
            self,
            kind=kind,
            agent_id=agent_id,
            job_id=job_id,
            ttl=ttl,
            tenant_id=tenant_id,
            parked_ttl_sec=parked_ttl_sec,
            seat_work_max_bytes=seat_work_max_bytes,
            preserve_state=preserve_state,
        )
        self.persist_lease_state()
        return info

    def acquire(
        self,
        session_id: str,
        *,
        ttl_sec: int | None = None,
        agent_id: str | None = None,
    ) -> AcquireResult:
        """Parked → leased for the same session_id."""
        ttl = _clamp_ttl(ttl_sec if ttl_sec is not None else self._default_ttl)
        now = _utcnow()
        cloud_seat: str | None = None
        err: Literal["not_found", "already_leased"] | None = None
        info: LeaseInfo | None = None
        with self._lock:
            self._park_expired_leases_locked(now)
            slot = self._find_locked(session_id)
            if not slot:
                err = "not_found"
            elif slot.state == "leased":
                err = "already_leased"
            elif slot.state != "parked":
                err = "not_found"
            else:
                slot.state = "leased"
                slot.parked_at = None
                if agent_id is not None:
                    slot.agent_id = agent_id
                slot.expires_at = now + timedelta(seconds=ttl)
                self._mint_vnc_token_locked(slot, now)
                self._emit_usage_locked("acquire", slot, now)
                if slot.provider:
                    cloud_seat = slot.seat_id
                info = self._lease_info(slot)

        if err is not None:
            self._flush_lease_state_if_dirty()
            return AcquireResult(error=err)

        if cloud_seat:
            self._reconnect_cloud_adb(cloud_seat)
            with self._lock:
                slot = self._find_locked(session_id)
                if slot and slot.state == "leased":
                    info = self._lease_info(slot)
        self.persist_lease_state()
        return AcquireResult(info=info)

    def heartbeat(self, session_id: str, ttl_sec: int | None = None) -> LeaseInfo | None:
        ttl = _clamp_ttl(ttl_sec if ttl_sec is not None else self._default_ttl)
        now = _utcnow()
        with self._lock:
            self._park_expired_leases_locked(now)
            slot = self._find_locked(session_id)
            if not slot or slot.state != "leased":
                info = None
            else:
                slot.expires_at = now + timedelta(seconds=ttl)
                if (
                    slot.kind == "desktop"
                    and slot.vnc_token
                    and slot.state == "leased"
                ):
                    # Keep the worker's absolute token expiry aligned with lease TTL.
                    slot.vnc_token_expires_at = slot.expires_at
                    self._lease_state_dirty = True
                info = self._lease_info(slot)
        if info is not None:
            self.persist_lease_state()
        else:
            self._flush_lease_state_if_dirty()
        return info

    def release(self, session_id: str) -> LeaseInfo | None:
        """Soft release: leased → parked. Keeps cloud provider session (billing continues)."""
        now = _utcnow()
        with self._lock:
            self._park_expired_leases_locked(now)
            slot = self._find_locked(session_id)
            if not slot or slot.state != "leased":
                info = None
            else:
                # App park finalizes the video segment synchronously after release.
                self._park_locked(slot, now, queue_video=False)
                # Synthetic expires_at for response shape (parked has no lease TTL).
                info = LeaseInfo(
                    session_id=session_id,
                    worker_base_url=slot.base_url,
                    vnc_url=self._effective_vnc(slot),
                    expires_at=now,
                    kind=slot.kind,
                    seat_id=slot.seat_id,
                    agent_id=slot.agent_id,
                    job_id=slot.job_id,
                    recording=False,
                    workspace_id=slot.attached_workspace_id,
                    workspace_auto_export=bool(slot.workspace_auto_export),
                    workspace_status=slot.workspace_status or "none",
                    preserve_state=bool(slot.preserve_state),
                    seat_state_status=slot.seat_state_status or "none",
                    seat_work_max_bytes=slot.seat_work_max_bytes,
                    record_video=bool(slot.video_recording_id),
                )
        if info is not None:
            self.persist_lease_state()
        else:
            self._flush_lease_state_if_dirty()
        return info

    def recycle(self, session_id: str) -> str | None:
        """leased|parked → free; teardown cloud / burst; return worker URL to reset.

        Ephemeral (burst) seats are removed and factory-destroyed, not returned to free.
        """
        teardown: dict[str, str] | None = None
        destroy_handle: str | None = None
        url: str | None = None
        kind: SeatKind | None = None
        with self._lock:
            now = _utcnow()
            self._park_expired_leases_locked(now)
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                pass
            else:
                kind = slot.kind
                self._emit_usage_locked("recycle", slot, now)
                url = slot.base_url
                teardown = self._cloud_teardown_payload_locked(slot)
                if slot.ephemeral:
                    destroy_handle = slot.factory_handle
                    if destroy_handle and slot.video_requested:
                        # App-driven recycle pulls the video after this returns;
                        # keep the pod alive until then (caller flushes).
                        self._pending_destroys.append(destroy_handle)
                        destroy_handle = None
                    self._slots.remove(slot)
                else:
                    # App-driven recycle takes the video handle first (sync pull).
                    self._clear_to_free_locked(slot, queue_video=False)
                self._lease_state_dirty = True
        if url is None:
            self._flush_lease_state_if_dirty()
            return None
        if teardown:
            self._teardown_cloud(teardown)
        self._destroy_factory_handle(destroy_handle)
        self.persist_lease_state()
        if kind:
            self.retire_warm_extras(kind)
            self._schedule_warm_floor(kind)
        return url

    def worker_for(self, session_id: str) -> WorkerSlot | None:
        """Return the slot only while exclusively leased (observe/act)."""
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            slot = self._find_locked(session_id)
            if not slot or slot.state != "leased":
                slot = None
        self._flush_lease_state_if_dirty()
        return slot

    def _find_locked(self, session_id: str) -> WorkerSlot | None:
        for slot in self._slots:
            if slot.session_id == session_id:
                return slot
        return None

    def _find_seat_locked(self, seat_id: str) -> WorkerSlot | None:
        for slot in self._slots:
            if slot.seat_id == seat_id:
                return slot
        return None

    def get_seat(self, seat_id: str) -> WorkerSlot | None:
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            slot = self._find_seat_locked(seat_id)
        self._flush_lease_state_if_dirty()
        return slot

    def set_seat_bound_serial(self, seat_id: str, serial: str | None) -> str | None:
        """Remember phone bind for lease/seat vnc_url (?udid=)."""
        with self._lock:
            slot = self._find_seat_locked(seat_id)
            if not slot or slot.kind != "phone":
                return None
            slot.bound_serial = str(serial).strip() if serial else None
            slot.vnc_url = self.effective_vnc(slot)
            vnc = slot.vnc_url
            if slot.state in ("leased", "parked"):
                self._lease_state_dirty = True
        self._flush_lease_state_if_dirty()
        return vnc

    def seat_proxy_get(self, seat_id: str, path: str) -> tuple[int, Any]:
        slot = self.get_seat(seat_id)
        if not slot:
            return 404, {"detail": "seat not found"}
        with httpx.Client(timeout=self._timeout) as client:
            r = client.get(f"{slot.base_url}{path}")
            try:
                data = r.json()
            except Exception:
                data = {"detail": r.text}
            return r.status_code, data

    def seat_proxy_post(
        self, seat_id: str, path: str, body: dict | None = None
    ) -> tuple[int, Any]:
        slot = self.get_seat(seat_id)
        if not slot:
            return 404, {"detail": "seat not found"}
        with httpx.Client(timeout=self._timeout) as client:
            r = client.post(f"{slot.base_url}{path}", json=body or {})
            try:
                data = r.json()
            except Exception:
                data = {"detail": r.text}
            return r.status_code, data

    # --- Physical phone (ops) — see physical_phone_seats ---

    def register_physical_device(
        self,
        *,
        serial: str | None = None,
        connect: str | None = None,
        unlock: str | None = None,
        seat_id: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Ops: bind a newly registered physical phone onto a reserved seat.

        Prefers a free unbound physical seat. If none and PHONE_WARM_SPAWN_MAX>0,
        spawns a warm reserved worker (not lease-burst ephemeral) then binds.
        Returns seat_id for pipeline pin. Warm seats survive recycle until unregister.
        """
        return physical_phone_seats.register_physical_device(
            self,
            serial=serial,
            connect=connect,
            unlock=unlock,
            seat_id=seat_id,
        )

    def unregister_physical_device(
        self,
        seat_id: str,
        *,
        force: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """Remove a register-spawned warm physical seat (unbind + destroy worker).

        Inventory Compose seats: use /v1/seats/{id}/unbind instead (not removed).
        """
        return physical_phone_seats.unregister_physical_device(self, seat_id, force=force)

    def bind_phone_seat(
        self,
        seat_id: str,
        *,
        serial: str | None = None,
        connect: str | None = None,
        unlock: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Bind a phone seat's worker (+ optional scrcpy-web) to a device.

        Refuses while the seat is leased (agent has exclusive claim).
        Optional unlock is for cloud vendors (Phone Harness); omitted for physical.
        """
        return physical_phone_seats.bind_phone_seat(
            self, seat_id, serial=serial, connect=connect, unlock=unlock
        )

    def pair_phone_seat(
        self,
        seat_id: str,
        *,
        connect: str,
        code: str,
    ) -> tuple[int, dict[str, Any]]:
        """Wireless debugging pair (adb pair) on the phone worker — does not bind."""
        return physical_phone_seats.pair_phone_seat(
            self, seat_id, connect=connect, code=code
        )

    def unbind_phone_seat(self, seat_id: str) -> tuple[int, dict[str, Any]]:
        return physical_phone_seats.unbind_phone_seat(self, seat_id)

    def proxy_get(
        self,
        session_id: str,
        path: str,
        *,
        timeout: float | None = None,
        allow_parked: bool = False,
    ) -> tuple[int, Any]:
        slot = (
            self.held_worker(session_id) if allow_parked else self.worker_for(session_id)
        )
        if not slot:
            return 404, {"detail": "session not found or expired"}
        with httpx.Client(timeout=timeout if timeout is not None else self._timeout) as client:
            r = client.get(f"{slot.base_url}{path}")
            try:
                data = r.json()
            except Exception:
                data = {"detail": r.text}
            return r.status_code, data

    def proxy_post(
        self,
        session_id: str,
        path: str,
        body: dict | None = None,
        *,
        timeout: float | None = None,
        allow_parked: bool = False,
    ) -> tuple[int, Any]:
        slot = (
            self.held_worker(session_id) if allow_parked else self.worker_for(session_id)
        )
        if not slot:
            return 404, {"detail": "session not found or expired"}
        with httpx.Client(timeout=timeout if timeout is not None else self._timeout) as client:
            r = client.post(f"{slot.base_url}{path}", json=body or {})
            try:
                data = r.json()
            except Exception:
                data = {"detail": r.text}
            return r.status_code, data

    def reset_worker(self, worker_base_url: str, *, hard: bool = True) -> None:
        """Ask worker to reset. hard=True → wipe (desktop Firefox / phone pm clear)."""
        with httpx.Client(timeout=self._timeout) as client:
            try:
                client.post(
                    f"{worker_base_url}/session/reset",
                    json={"hard": hard},
                )
            except httpx.HTTPError:
                pass

    def worker_post(
        self,
        worker_url: str,
        path: str,
        body: dict | None = None,
        *,
        timeout: float | None = None,
    ) -> tuple[int, Any]:
        """POST directly to a worker URL (used after the slot left the pool)."""
        with httpx.Client(
            timeout=timeout if timeout is not None else self._timeout
        ) as client:
            r = client.post(f"{worker_url.rstrip('/')}{path}", json=body or {})
            try:
                data = r.json()
            except Exception:
                data = {"detail": r.text}
            return r.status_code, data

    def worker_healthy(self, worker_base_url: str) -> bool:
        with httpx.Client(timeout=5.0) as client:
            try:
                r = client.get(f"{worker_base_url}/health")
                if r.status_code != 200:
                    return False
                data = r.json()
                return bool(data.get("ok", True))
            except httpx.HTTPError:
                return False

    def _watch_timeout(self) -> float:
        return min(5.0, max(0.5, self._timeout))

    def _post_watch(
        self,
        worker_url: str,
        path: str,
        body: dict[str, Any],
        *,
        label: str,
    ) -> bool:
        """Best-effort watch auth push/revoke; failures are logged and never fatal."""
        try:
            status, _data = self.worker_post(
                worker_url, path, body, timeout=self._watch_timeout()
            )
        except Exception as e:
            logger.warning("%s failed worker=%s: %s", label, worker_url, e)
            return False
        if status >= 400:
            logger.warning("%s failed worker=%s status=%s", label, worker_url, status)
            return False
        return True

    def push_watch_token(
        self,
        worker_url: str,
        token: str | None,
        expires_at: datetime | None,
    ) -> bool:
        """POST /session/vnc-token: set/replace view token (or clear when null)."""
        body = {
            "vnc_token": token,
            "vnc_token_expires_at": format_utc(expires_at) if expires_at else None,
        }
        return self._post_watch(
            worker_url, "/session/vnc-token", body, label="watch token push"
        )

    def revoke_watch_token(
        self, worker_url: str, *, token: str | None = None
    ) -> bool:
        """POST /session/vnc-token with null token → clear watch state + close WS.

        `revoke_token` lets the worker ignore a stale revoke that raced with a
        newer rotate/re-push for the same worker.
        """
        body: dict[str, Any] = {"vnc_token": None, "vnc_token_expires_at": None}
        if token:
            body["revoke_token"] = token
        return self._post_watch(
            worker_url, "/session/vnc-token", body, label="watch token revoke"
        )

    def push_watch_control(self, worker_url: str, body: dict[str, Any]) -> bool:
        """POST /session/vnc-control (arm hash+expiry, or {enabled: false})."""
        return self._post_watch(
            worker_url, "/session/vnc-control", body, label="watch control push"
        )

    def worker_health(
        self, worker_base_url: str, *, timeout: float = 1.0
    ) -> dict[str, Any] | None:
        """GET worker /health JSON (bounded timeout); None when unreachable."""
        try:
            with httpx.Client(
                timeout=min(timeout, max(0.2, self._timeout))
            ) as client:
                r = client.get(f"{worker_base_url.rstrip('/')}/health")
            if r.status_code != 200:
                return None
            data = r.json()
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def worker_watch_token_present(self, worker_base_url: str) -> bool | None:
        """Worker /health `watch_token_present`; None if missing (old worker)."""
        data = self.worker_health(worker_base_url)
        if not isinstance(data, dict):
            return None
        val = data.get("watch_token_present")
        return val if isinstance(val, bool) else None
