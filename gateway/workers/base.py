"""WorkerFactory — spawn/destroy ephemeral workers for burst seats."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from inventory import SeatKind


@dataclass(frozen=True)
class SpawnedWorker:
    """A running worker the pool can register as an ephemeral seat."""

    seat_id: str
    kind: SeatKind
    control_url: str  # worker HTTP base (screenshot/action), e.g. http://desk-burst-x:8000
    vnc_url: str  # human Watch URL (noVNC or phone watch_url placeholder)
    handle: str  # opaque id for destroy (e.g. k8s job name)
    # Per-spawn worker control token (None for fake/legacy factories).
    seat_token: str | None = None


@dataclass(frozen=True)
class LiveBurstWorker:
    """A burst Job discovered in the cluster (gateway restart reconcile)."""

    seat_id: str
    kind: SeatKind
    handle: str
    control_url: str
    vnc_url: str
    ready: bool
    created_at: datetime | None = None


class WorkerFactoryError(RuntimeError):
    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


@runtime_checkable
class WorkerFactory(Protocol):
    """Create and destroy burst workers. Reserved inventory never goes through this."""

    @property
    def name(self) -> str:
        ...

    def spawn(
        self,
        kind: SeatKind,
        *,
        seat_id: str,
        seat_work_max_bytes: int | None = None,
    ) -> SpawnedWorker:
        """Block until the worker control API is reachable (or raise).

        seat_work_max_bytes: optional SEAT_WORK_MAX_BYTES for desktop burst Jobs.
        """
        ...

    def destroy(self, handle: str) -> None:
        """Best-effort teardown; idempotent preferred."""
        ...

    def list_live(self) -> list[LiveBurstWorker]:
        """Burst Jobs labeled computer.burst/* (empty if backend has no cluster)."""
        ...
