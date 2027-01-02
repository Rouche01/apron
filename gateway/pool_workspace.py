"""Workspace attach / seat-state export mixin for SessionPool.

Pure move from ``pool.py`` (behavior unchanged). ``WorkspaceMixin`` is mixed
into ``SessionPool`` and expects the host class to provide the lock, slot list,
queued seat-state exports and core helpers declared in the ``TYPE_CHECKING``
block below.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pool import SeatStateStatus, WorkerSlot, WorkspaceStatus


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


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
    seat_token: str | None = None


class WorkspaceMixin:
    """Durable workspace attach + profile-snapshot export bookings (see module docstring)."""

    if TYPE_CHECKING:
        _lock: Any
        _slots: list[WorkerSlot]
        _lease_state_dirty: bool
        _pending_seat_state_exports: list[SeatStateExport]

        def _find_locked(self, session_id: str) -> WorkerSlot | None: ...

        def parked_ttl_for(self, slot: WorkerSlot) -> int: ...

        def persist_lease_state(self) -> None: ...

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

    def workspace_auto_export_candidates(
        self, now: datetime | None = None
    ) -> list[str]:
        """Session ids due for a best-effort mirror before park/sweep frees the seat."""
        if now is None:
            now = _utcnow()
        with self._lock:
            out: list[str] = []
            for slot in self._slots:
                if not (
                    slot.session_id
                    and slot.attached_workspace_id
                    and slot.workspace_auto_export
                ):
                    continue
                if (slot.workspace_status or "none") == "importing":
                    continue
                if slot.workspace_auto_exported:
                    continue
                lease_ending = slot.state == "parked" or (
                    slot.state == "leased"
                    and slot.expires_at is not None
                    and slot.expires_at <= now
                )
                if lease_ending:
                    sid = slot.session_id
                    out.append(sid)
            return out

    def mark_workspace_auto_exported(
        self, session_id: str, *, ending_only: bool = False
    ) -> None:
        """Record that this lease interval already attempted its workspace mirror.

        In-memory per-lease guard (not persisted: a restart re-mirrors once).
        ``ending_only`` guards the reaper path against a concurrent acquire
        starting a new lease interval while the mirror HTTP call was running.
        """
        now = _utcnow()
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return
            if ending_only and slot.state == "leased" and (
                slot.expires_at is None or slot.expires_at > now
            ):
                return  # a concurrent acquire/heartbeat started a new interval
            slot.workspace_auto_exported = True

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
            seat_token=slot.seat_token,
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
                seat_token=slot.seat_token,
            )

    def drain_seat_state_exports(self) -> list[SeatStateExport]:
        """Snapshots queued by parked-idle sweep; export before reset/destroy."""
        with self._lock:
            out = list(self._pending_seat_state_exports)
            self._pending_seat_state_exports.clear()
            return out

    def sessions_needing_workspace_import(self) -> list[tuple[str, str]]:
        """(session_id, workspace_id) desktop pairs still importing (e.g. after restart).

        Parked slots already past their parked-idle TTL are skipped: the sweep
        will free/reset them, so resuming prepare would only race the reset.
        """
        now = datetime.now(timezone.utc)
        with self._lock:
            out: list[tuple[str, str]] = []
            for slot in self._slots:
                if slot.kind != "desktop":
                    continue
                if slot.state == "parked" and slot.parked_at is not None:
                    age = (now - slot.parked_at).total_seconds()
                    if age >= self.parked_ttl_for(slot):
                        continue
                if (
                    slot.state in ("leased", "parked")
                    and slot.session_id
                    and slot.attached_workspace_id
                    and (slot.workspace_status or "none") == "importing"
                ):
                    out.append((slot.session_id, slot.attached_workspace_id))
            return out
