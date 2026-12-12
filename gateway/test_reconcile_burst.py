"""Unit tests for burst reconcile (LeaseState ∩ list_live)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from inventory import WorkerSpec
from lease_state import LeaseStateRow, LeaseStateStore
from pool import SessionPool
from workers.base import LiveBurstWorker, SpawnedWorker


class FakeWorkerFactory:
    name = "fake"

    def __init__(self) -> None:
        self.destroyed: list[str] = []
        self.live: list[LiveBurstWorker] = []
        self.list_error: Exception | None = None

    def spawn(self, kind, *, seat_id: str, seat_work_max_bytes: int | None = None) -> SpawnedWorker:
        return SpawnedWorker(
            seat_id=seat_id,
            kind=kind,
            control_url=f"http://{seat_id}:8000",
            vnc_url=f"http://vnc/{seat_id}",
            handle=f"job-{seat_id}",
        )

    def destroy(self, handle: str) -> None:
        self.destroyed.append(handle)

    def list_live(self) -> list[LiveBurstWorker]:
        if self.list_error:
            raise self.list_error
        return list(self.live)


def _workers() -> list[WorkerSpec]:
    return [
        WorkerSpec(id="desk1", url="http://w1:8000", vnc_url="http://vnc/1", kind="desktop"),
        WorkerSpec(id="desk2", url="http://w2:8000", vnc_url="http://vnc/2", kind="desktop"),
    ]


def _pool(tmp_path: Path, factory: FakeWorkerFactory, *, burst_max: int = 2) -> SessionPool:
    store = LeaseStateStore(tmp_path)
    return SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=burst_max,
        phone_burst_max=0,
        lease_state_store=store,
    )


def _burst_row(
    seat_id: str,
    *,
    session_id: str = "sid-burst",
    state: str = "parked",
    kind: str = "desktop",
) -> LeaseStateRow:
    now = datetime.now(timezone.utc)
    return LeaseStateRow(
        seat_id=seat_id,
        state=state,  # type: ignore[arg-type]
        session_id=session_id,
        kind=kind,
        ephemeral=True,
        factory_handle=f"job-{seat_id}",
        base_url=f"http://{seat_id}:8000",
        vnc_url=f"http://vnc/{seat_id}",
        parked_at=now if state == "parked" else None,
        expires_at=now + timedelta(seconds=600) if state == "leased" else None,
    )


def test_adopt_ready_intersection(tmp_path: Path):
    factory = FakeWorkerFactory()
    seat = "desk-burst-abc"
    factory.live = [
        LiveBurstWorker(
            seat_id=seat,
            kind="desktop",
            handle=f"job-{seat}",
            control_url=f"http://{seat}:8000",
            vnc_url=f"http://vnc/{seat}",
            ready=True,
            created_at=datetime.now(timezone.utc),
        )
    ]
    pool = _pool(tmp_path, factory)
    assert pool.lease_state_store is not None
    pool.lease_state_store.write_rows([_burst_row(seat, session_id="keep-me")])
    pool.apply_lease_state()
    assert seat in pool.deferred_burst_rows()

    stats = pool.reconcile_pool()
    assert stats["adopted"] == 1
    assert stats["destroyed"] == 0
    seats = {s["id"]: s for s in pool.list_seats()}
    assert seats[seat]["session_id"] == "keep-me"
    assert seats[seat]["state"] == "parked"
    assert seats[seat]["ephemeral"] is True
    assert pool.deferred_burst_rows() == {}


def test_destroy_orphan_ready_without_state(tmp_path: Path):
    factory = FakeWorkerFactory()
    seat = "desk-burst-orphan"
    factory.live = [
        LiveBurstWorker(
            seat_id=seat,
            kind="desktop",
            handle=f"job-{seat}",
            control_url=f"http://{seat}:8000",
            vnc_url=f"http://vnc/{seat}",
            ready=True,
        )
    ]
    pool = _pool(tmp_path, factory)
    stats = pool.reconcile_pool()
    assert stats["adopted"] == 0
    assert stats["destroyed"] == 1
    assert factory.destroyed == [f"job-{seat}"]


def test_destroy_not_ready(tmp_path: Path):
    factory = FakeWorkerFactory()
    seat = "desk-burst-sick"
    factory.live = [
        LiveBurstWorker(
            seat_id=seat,
            kind="desktop",
            handle=f"job-{seat}",
            control_url=f"http://{seat}:8000",
            vnc_url=f"http://vnc/{seat}",
            ready=False,
        )
    ]
    pool = _pool(tmp_path, factory)
    pool.lease_state_store.write_rows([_burst_row(seat)])  # type: ignore[union-attr]
    pool.apply_lease_state()
    stats = pool.reconcile_pool()
    assert stats["adopted"] == 0
    assert stats["destroyed"] == 1
    assert seat not in pool.deferred_burst_rows()


def test_drop_deferred_without_job(tmp_path: Path):
    factory = FakeWorkerFactory()
    factory.live = []
    pool = _pool(tmp_path, factory)
    seat = "desk-burst-gone"
    pool.lease_state_store.write_rows([_burst_row(seat)])  # type: ignore[union-attr]
    pool.apply_lease_state()
    assert seat in pool.deferred_burst_rows()
    stats = pool.reconcile_pool()
    assert stats["dropped_deferred"] == 1
    assert pool.deferred_burst_rows() == {}
    assert seat not in pool.lease_state_store.load()  # type: ignore[union-attr]


def test_list_live_failure_keeps_deferred(tmp_path: Path):
    factory = FakeWorkerFactory()
    factory.list_error = RuntimeError("kubectl down")
    pool = _pool(tmp_path, factory)
    seat = "desk-burst-hold"
    pool.lease_state_store.write_rows([_burst_row(seat)])  # type: ignore[union-attr]
    pool.apply_lease_state()
    stats = pool.reconcile_pool()
    assert stats["list_failed"] == 1
    assert seat in pool.deferred_burst_rows()
    assert factory.destroyed == []


def test_over_cap_destroys_oldest(tmp_path: Path):
    factory = FakeWorkerFactory()
    older = datetime(2020, 1, 1, tzinfo=timezone.utc)
    newer = datetime(2024, 1, 1, tzinfo=timezone.utc)
    a, b = "desk-burst-old", "desk-burst-new"
    factory.live = [
        LiveBurstWorker(
            seat_id=a,
            kind="desktop",
            handle=f"job-{a}",
            control_url=f"http://{a}:8000",
            vnc_url=f"http://vnc/{a}",
            ready=True,
            created_at=older,
        ),
        LiveBurstWorker(
            seat_id=b,
            kind="desktop",
            handle=f"job-{b}",
            control_url=f"http://{b}:8000",
            vnc_url=f"http://vnc/{b}",
            ready=True,
            created_at=newer,
        ),
    ]
    pool = _pool(tmp_path, factory, burst_max=1)
    pool.lease_state_store.write_rows(  # type: ignore[union-attr]
        [
            _burst_row(a, session_id="s-old"),
            _burst_row(b, session_id="s-new"),
        ]
    )
    pool.apply_lease_state()
    stats = pool.reconcile_pool()
    assert stats["adopted"] == 2 or stats["adopted"] >= 1
    # After cap trim only one ephemeral desktop remains.
    ephemeral = [s for s in pool.list_seats() if s.get("ephemeral")]
    assert len(ephemeral) == 1
    assert ephemeral[0]["id"] == b
    assert f"job-{a}" in factory.destroyed


def test_phone_burst_always_destroyed(tmp_path: Path):
    factory = FakeWorkerFactory()
    seat = "phone-burst-x"
    factory.live = [
        LiveBurstWorker(
            seat_id=seat,
            kind="phone",
            handle=f"job-{seat}",
            control_url=f"http://{seat}:8000",
            vnc_url="https://placeholder.invalid/watch",
            ready=True,
        )
    ]
    pool = _pool(tmp_path, factory)
    pool.lease_state_store.write_rows(  # type: ignore[union-attr]
        [_burst_row(seat, kind="phone", session_id="phone-sid")]
    )
    pool.apply_lease_state()
    stats = pool.reconcile_pool()
    assert stats["adopted"] == 0
    assert stats["destroyed"] == 1
    assert factory.destroyed == [f"job-{seat}"]
    assert seat not in {s["id"] for s in pool.list_seats()}
