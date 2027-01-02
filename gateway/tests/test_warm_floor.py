"""PR B warm-floor manager: spawn-to-free, retirement, ceiling, reconcile, triggers."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from inventory import WorkerSpec
from lease_state import LeaseStateRow, LeaseStateStore
from pool import SessionPool
from usage import UsageLedger
from workers.base import LiveBurstWorker, SpawnedWorker, WorkerFactoryError
from workers.disabled import DisabledWorkerFactory


class FakeWorkerFactory:
    name = "fake"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.spawned: list[str] = []
        self.destroyed: list[str] = []
        self.spawn_attempts = 0
        self.fail_spawn = False
        self.spawn_delay = 0.0
        self.spawn_event: threading.Event | None = None
        self.spawn_started = threading.Event()
        self.live: list[LiveBurstWorker] = []
        self.list_error: Exception | None = None

    def spawn(
        self, kind, *, seat_id: str, seat_work_max_bytes: int | None = None
    ) -> SpawnedWorker:
        with self._lock:
            self.spawn_attempts += 1
        self.spawn_started.set()
        if self.spawn_event is not None:
            self.spawn_event.wait(timeout=5.0)
        if self.spawn_delay:
            time.sleep(self.spawn_delay)
        if self.fail_spawn:
            raise WorkerFactoryError("spawn boom", code="spawn_failed")
        with self._lock:
            self.spawned.append(seat_id)
        return SpawnedWorker(
            seat_id=seat_id,
            kind=kind,
            control_url=f"http://{seat_id}:8000",
            vnc_url=f"http://vnc/{seat_id}",
            handle=f"job-{seat_id}",
        )

    def destroy(self, handle: str) -> None:
        with self._lock:
            self.destroyed.append(handle)

    def list_live(self) -> list[LiveBurstWorker]:
        if self.list_error:
            raise self.list_error
        return list(self.live)


def _desktop_workers(n: int = 1) -> list[WorkerSpec]:
    return [
        WorkerSpec(
            id=f"desk{i + 1}",
            kind="desktop",
            url=f"http://127.0.0.1:{9 + i}",
            vnc_url=f"http://vnc/{i + 1}",
        )
        for i in range(n)
    ]


def _pool(
    factory,
    *,
    workers: list[WorkerSpec] | None = None,
    warm_min: int = 0,
    burst_max: int = 0,
    phone_warm_min: int = 0,
    phone_burst_max: int = 0,
    lease_state_store: LeaseStateStore | None = None,
    usage_sink=None,
) -> SessionPool:
    return SessionPool(
        workers if workers is not None else _desktop_workers(1),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=burst_max,
        phone_burst_max=phone_burst_max,
        desktop_warm_min=warm_min,
        phone_warm_min=phone_warm_min,
        lease_state_store=lease_state_store,
        usage_sink=usage_sink,
    )


def _wait_for(pred, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _warm_seats(pool: SessionPool) -> list[dict]:
    return [s for s in pool.list_seats() if s.get("spawned_warm")]


def _warm_slots(pool: SessionPool) -> list:
    with pool._lock:
        return [s for s in pool._slots if s.spawned_warm]


def _fake_cloud(pool: SessionPool) -> None:
    def _fake_provision(seat_id: str, *, lease_ttl_sec: int) -> None:
        with pool._lock:
            slot = pool._find_seat_locked(seat_id)
            assert slot is not None
            assert slot.provider == "phone-harness"
            slot.provider_session_id = f"sess-{seat_id}"
            slot.cloud_watch_url = f"https://watch.example/{seat_id}"
            slot.vnc_url = slot.cloud_watch_url
            slot.bound_serial = "10.0.0.1:5555"

    pool._provision_and_bind_cloud = _fake_provision  # type: ignore[method-assign]
    pool._teardown_cloud = lambda payload: None  # type: ignore[method-assign]


# --- spawn-to-free ----------------------------------------------------------


def test_floor_zero_spawns_nothing():
    factory = FakeWorkerFactory()
    pool = _pool(factory, warm_min=0, burst_max=2)
    assert pool.ensure_warm_floor("desktop") == 0
    info = pool.lease()
    assert info is not None and info.seat_id == "desk1"
    time.sleep(0.05)
    assert factory.spawned == []
    assert pool.ensure_warm_floor("phone") == 0
    assert _warm_seats(pool) == []


def test_lease_spawns_replacement_free_and_next_lease_claims_it():
    factory = FakeWorkerFactory()
    pool = _pool(factory, warm_min=1, burst_max=2)
    # Static inventory meets the floor: no spawn at startup.
    assert pool.ensure_warm_floor("desktop") == 0
    assert factory.spawned == []

    first = pool.lease()
    assert first is not None and first.seat_id == "desk1"
    assert _wait_for(lambda: len(_warm_slots(pool)) == 1)
    assert factory.spawned[0].startswith("desk-warm-")
    warm = _warm_seats(pool)
    assert len(warm) == 1
    assert warm[0]["state"] == "free"
    assert warm[0]["spawned_warm"] is True
    assert warm[0]["ephemeral"] is False

    second = pool.lease()
    assert second is not None and second.seat_id == warm[0]["id"]
    # Claiming the warm seat drops free count again → replacement spawns.
    assert _wait_for(lambda: len(_warm_slots(pool)) == 2)


def test_concurrent_ensure_spawns_deficit_only():
    factory = FakeWorkerFactory()
    factory.spawn_delay = 0.01
    pool = _pool(factory, warm_min=3, burst_max=4)
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda _: pool.ensure_warm_floor("desktop"), range(4)))
    assert sum(results) == 2  # free static=1 → deficit 2, never over-spawned
    assert len(factory.spawned) == 2
    assert len(_warm_slots(pool)) == 2
    assert pool.claimable_free_count_for("desktop") == 3


def test_slow_factory_does_not_block_lease_path():
    factory = FakeWorkerFactory()
    release = threading.Event()
    factory.spawn_event = release
    pool = _pool(factory, warm_min=1, burst_max=2)
    try:
        started = time.monotonic()
        info = pool.lease()
        elapsed = time.monotonic() - started
        assert info is not None and info.seat_id == "desk1"
        assert elapsed < 1.0
        assert factory.spawn_started.wait(2.0)
        # Background spawn is still blocked; lease already returned.
        assert _warm_slots(pool) == []
    finally:
        release.set()
    assert _wait_for(lambda: len(_warm_slots(pool)) == 1)
    assert len(factory.spawned) == 1
    assert factory.spawned[0].startswith("desk-warm-")


# --- retirement -------------------------------------------------------------


def test_recycle_retires_spawned_warm_not_inventory():
    factory = FakeWorkerFactory()
    pool = _pool(factory, workers=_desktop_workers(2), warm_min=2, burst_max=3)
    first = pool.lease()
    assert first is not None and first.seat_id == "desk1"
    assert _wait_for(lambda: len(_warm_slots(pool)) == 1)
    warm_id = _warm_slots(pool)[0].seat_id

    pool.recycle(first.session_id)
    ids = {s["id"] for s in pool.list_seats()}
    assert ids == {"desk1", "desk2"}
    assert factory.destroyed == [f"job-{warm_id}"]
    assert all(s["state"] == "free" for s in pool.list_seats())


def test_leased_or_parked_spawned_warm_not_destroyed_until_recycle():
    factory = FakeWorkerFactory()
    pool = _pool(factory, warm_min=2, burst_max=3)
    assert pool.ensure_warm_floor("desktop") == 1
    a_id = _warm_slots(pool)[0].seat_id

    desk_lease = pool.lease()
    assert desk_lease is not None and desk_lease.seat_id == "desk1"
    assert _wait_for(lambda: len(_warm_slots(pool)) == 2)

    warm_lease = pool.lease()
    assert warm_lease is not None and warm_lease.seat_id == a_id
    assert _wait_for(lambda: len(_warm_slots(pool)) == 3)

    # Scale down to 0: free spawned-warm seats retire; leased/parked survive.
    pool._desktop_warm_min = 0
    pool.release(warm_lease.session_id)
    pool.sweep_expired()
    seats = {s["id"]: s for s in pool.list_seats()}
    assert a_id in seats
    assert seats[a_id]["state"] == "parked"
    assert seats[a_id]["spawned_warm"] is True
    assert seats["desk1"]["state"] == "leased"
    assert f"job-{a_id}" not in factory.destroyed
    assert len(factory.destroyed) == 2

    pool.recycle(warm_lease.session_id)
    seats = {s["id"]: s for s in pool.list_seats()}
    assert a_id not in seats
    assert "desk1" in seats
    assert f"job-{a_id}" in factory.destroyed


def test_floor_lowered_to_zero_retires_leftovers():
    factory = FakeWorkerFactory()
    pool = _pool(factory, warm_min=2, burst_max=3)
    assert pool.ensure_warm_floor("desktop") == 1
    warm_id = _warm_slots(pool)[0].seat_id

    pool._desktop_warm_min = 0
    assert pool.retire_warm_extras("desktop") == 1
    assert {s["id"] for s in pool.list_seats()} == {"desk1"}
    assert factory.destroyed == [f"job-{warm_id}"]


# --- failure tolerance / ceiling -------------------------------------------


def test_spawn_failure_no_crash_lease_succeeds_and_warns_once(caplog):
    caplog.set_level("WARNING", logger="computer.gateway.warm_floor")
    factory = FakeWorkerFactory()
    factory.fail_spawn = True
    pool = _pool(factory, warm_min=1, burst_max=2)

    info = pool.lease()
    assert info is not None and info.seat_id == "desk1"
    assert _wait_for(lambda: factory.spawn_attempts >= 1)
    assert _wait_for(
        lambda: any(
            r.name == "computer.gateway.warm_floor" for r in caplog.records
        )
    )
    # Retries fail cleanly and do not spam warnings within the throttle window.
    assert pool.ensure_warm_floor("desktop") == 0
    assert pool.ensure_warm_floor("desktop") == 0
    assert _warm_slots(pool) == []
    warm_logs = [
        r for r in caplog.records if r.name == "computer.gateway.warm_floor"
    ]
    assert len(warm_logs) == 1


def test_disabled_worker_factory_leaves_floor_unmet_without_crash(caplog):
    caplog.set_level("WARNING", logger="computer.gateway.warm_floor")
    pool = _pool(DisabledWorkerFactory(), warm_min=1, burst_max=2)
    info = pool.lease()
    assert info is not None and info.seat_id == "desk1"
    assert pool.ensure_warm_floor("desktop") == 0
    stats = pool.reconcile_pool()
    assert stats["list_failed"] == 0
    assert _warm_slots(pool) == []
    assert _wait_for(
        lambda: any(
            r.name == "computer.gateway.warm_floor" for r in caplog.records
        )
    )


def test_spawn_counts_against_burst_ceiling():
    factory = FakeWorkerFactory()
    pool = _pool(factory, warm_min=2, burst_max=1)
    # One spawn fills both the burst ceiling and the floor (static + warm = 2).
    assert pool.ensure_warm_floor("desktop") == 1
    assert pool.burst_count_for("desktop") == 1

    first = pool.lease()
    assert first is not None and first.seat_id == "desk1"
    assert pool.ensure_warm_floor("desktop") == 0  # ceiling blocks replacement
    time.sleep(0.05)
    assert len(factory.spawned) == 1

    second = pool.lease()
    assert second is not None and second.seat_id.startswith("desk-warm-")
    assert pool.ensure_warm_floor("desktop") == 0
    # Ceiling shared with direct burst: no replacement, no burst.
    assert pool.lease() is None
    assert len(factory.spawned) == 1


# --- phone ------------------------------------------------------------------


def test_phone_warm_floor_counts_cloud_only_and_sets_provider():
    factory = FakeWorkerFactory()
    workers = [
        WorkerSpec(
            id="phone-cloud1",
            kind="phone",
            url="http://127.0.0.1:9",
            vnc_url="https://placeholder.invalid/watch",
            provider="phone-harness",
        ),
        WorkerSpec(
            id="phone1",
            kind="phone",
            url="http://127.0.0.1:10",
            vnc_url="http://localhost:6083/watch.html",
        ),
    ]
    pool = _pool(
        factory,
        workers=workers,
        phone_warm_min=1,
        phone_burst_max=2,
    )
    _fake_cloud(pool)
    assert pool.claimable_free_count_for("phone") == 1  # cloud only
    assert pool.ensure_warm_floor("phone") == 0  # cloud free meets floor

    info = pool.lease(kind="phone")
    assert info is not None and info.seat_id == "phone-cloud1"
    assert _wait_for(lambda: len(_warm_slots(pool)) == 1)

    pool._phone_warm_min = 0
    warm = _warm_seats(pool)
    assert len(warm) == 1
    assert warm[0]["id"].startswith("phone-warm-")
    assert warm[0]["state"] == "free"
    assert warm[0]["provider"] == "phone-harness"
    assert pool.claimable_free_count_for("phone") == 1

    info2 = pool.lease(kind="phone")
    assert info2 is not None and info2.seat_id == warm[0]["id"]
    assert info2.vnc_url.startswith("https://watch.example/")


def test_phone_physical_not_counted_and_ensure_spawns_provider_slot():
    factory = FakeWorkerFactory()
    workers = [
        WorkerSpec(
            id="phone1",
            kind="phone",
            url="http://127.0.0.1:9",
            vnc_url="http://localhost:6083/watch.html",
        ),
    ]
    pool = _pool(
        factory,
        workers=workers,
        phone_warm_min=1,
        phone_burst_max=2,
    )
    assert pool.free_count_for("phone") == 1
    assert pool.claimable_free_count_for("phone") == 0  # physical needs a pin
    assert pool.ensure_warm_floor("phone") == 1
    warm = _warm_seats(pool)
    assert len(warm) == 1
    assert warm[0]["state"] == "free"
    assert warm[0]["provider"] == "phone-harness"
    assert pool.claimable_free_count_for("phone") == 1
    # Physical phone still free and untouched.
    phone1 = pool.get_seat("phone1")
    assert phone1 is not None and phone1.state == "free"


# --- persistence / reconcile ------------------------------------------------


def test_spawned_warm_free_row_destroyed_and_replaced_across_reload(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    factory = FakeWorkerFactory()
    pool = _pool(
        factory,
        warm_min=2,
        burst_max=3,
        lease_state_store=store,
    )
    assert pool.ensure_warm_floor("desktop") == 1
    warm_id = factory.spawned[0]

    rows = store.load()
    assert warm_id in rows
    assert rows[warm_id].state == "free"
    assert rows[warm_id].spawned_warm is True
    assert rows[warm_id].ephemeral is False

    factory2 = FakeWorkerFactory()
    factory2.live = [
        LiveBurstWorker(
            seat_id=warm_id,
            kind="desktop",
            handle=f"job-{warm_id}",
            control_url=f"http://{warm_id}:8000",
            vnc_url=f"http://vnc/{warm_id}",
            ready=True,
            created_at=datetime.now(timezone.utc),
        )
    ]
    pool2 = _pool(
        factory2,
        warm_min=2,
        burst_max=3,
        lease_state_store=store,
    )
    stats = pool2.apply_lease_state()
    assert stats["deferred_warm"] == 1
    assert stats["deferred_burst"] == 0
    assert warm_id not in {s["id"] for s in pool2.list_seats()}
    assert warm_id in pool2.deferred_warm_rows()
    assert pool2.deferred_burst_rows() == {}

    rstats = pool2.reconcile_pool()
    # A saved free warm row is never re-adopted (it may have been used):
    # destroy the live Job and let the floor spawn a fresh replacement.
    assert rstats["adopted"] == 0
    assert rstats["destroyed"] == 1
    assert factory2.destroyed == [f"job-{warm_id}"]
    seats = {s["id"]: s for s in pool2.list_seats()}
    assert warm_id not in seats
    assert len(factory2.spawned) == 1
    new_warm_id = factory2.spawned[0]
    assert new_warm_id != warm_id
    assert seats[new_warm_id]["state"] == "free"
    assert seats[new_warm_id]["spawned_warm"] is True
    assert seats[new_warm_id]["ephemeral"] is False
    assert pool2.deferred_warm_rows() == {}


def test_spawned_warm_leased_restored_across_reload(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    factory = FakeWorkerFactory()
    pool = _pool(factory, warm_min=1, burst_max=2, lease_state_store=store)
    first = pool.lease()
    assert first is not None and first.seat_id == "desk1"
    assert _wait_for(lambda: len(_warm_slots(pool)) == 1)
    warm_lease = pool.lease()
    assert warm_lease is not None and warm_lease.seat_id.startswith("desk-warm-")
    warm_id = warm_lease.seat_id
    assert _wait_for(lambda: len(_warm_slots(pool)) == 2)

    row = store.load()[warm_id]
    assert row.state == "leased"
    assert row.spawned_warm is True
    assert row.ephemeral is False
    assert row.session_id == warm_lease.session_id

    factory2 = FakeWorkerFactory()
    factory2.live = [
        LiveBurstWorker(
            seat_id=warm_id,
            kind="desktop",
            handle=f"job-{warm_id}",
            control_url=warm_lease.worker_base_url,
            vnc_url="http://vnc/warm",
            ready=True,
            created_at=datetime.now(timezone.utc),
        )
    ]
    pool2 = _pool(factory2, warm_min=1, burst_max=2, lease_state_store=store)
    assert pool2.apply_lease_state()["deferred_warm"] >= 1
    assert warm_id in pool2.deferred_warm_rows()
    pool2.reconcile_pool()
    seats = {s["id"]: s for s in pool2.list_seats()}
    assert seats[warm_id]["state"] == "leased"
    assert seats[warm_id]["session_id"] == warm_lease.session_id
    assert seats[warm_id]["spawned_warm"] is True
    assert seats[warm_id]["ephemeral"] is False
    restored = pool2.get_seat(warm_id)
    assert restored is not None and restored.factory_handle == f"job-{warm_id}"
    # Adopted warm seat keeps single-use semantics after restart.
    pool2.recycle(warm_lease.session_id)
    assert f"job-{warm_id}" in factory2.destroyed
    assert pool2.get_seat(warm_id) is None


def test_reconcile_destroys_not_ready_and_orphan_warm_jobs(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    factory = FakeWorkerFactory()
    pool = _pool(factory, warm_min=2, burst_max=3, lease_state_store=store)
    assert pool.ensure_warm_floor("desktop") == 1
    warm_id = factory.spawned[0]

    orphan_id = "desk-warm-orphan1"
    factory2 = FakeWorkerFactory()
    factory2.live = [
        LiveBurstWorker(
            seat_id=warm_id,
            kind="desktop",
            handle=f"job-{warm_id}",
            control_url=f"http://{warm_id}:8000",
            vnc_url=f"http://vnc/{warm_id}",
            ready=False,
        ),
        LiveBurstWorker(
            seat_id=orphan_id,
            kind="desktop",
            handle=f"job-{orphan_id}",
            control_url=f"http://{orphan_id}:8000",
            vnc_url=f"http://vnc/{orphan_id}",
            ready=True,
        ),
    ]
    pool2 = _pool(factory2, warm_min=2, burst_max=3, lease_state_store=store)
    pool2.apply_lease_state()
    stats = pool2.reconcile_pool()
    assert stats["adopted"] == 0
    assert f"job-{warm_id}" in factory2.destroyed
    assert f"job-{orphan_id}" in factory2.destroyed
    assert pool2.deferred_warm_rows() == {}
    # Floor was re-ensured after reconcile (static only = 1 < floor 2).
    assert len(factory2.spawned) == 1
    warm = _warm_seats(pool2)
    assert len(warm) == 1
    assert warm[0]["id"] not in {warm_id, orphan_id}


def test_reconcile_over_cap_trims_spawned_warm(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    new = datetime(2024, 1, 1, tzinfo=timezone.utc)
    old_id, new_id = "desk-warm-old", "desk-warm-new"
    now = datetime.now(timezone.utc)
    store.write_rows(
        [
            LeaseStateRow(
                seat_id=old_id,
                state="parked",
                session_id="s-old",
                kind="desktop",
                spawned_warm=True,
                factory_handle=f"job-{old_id}",
                base_url=f"http://{old_id}:8000",
                vnc_url=f"http://vnc/{old_id}",
                parked_at=now,
            ),
            LeaseStateRow(
                seat_id=new_id,
                state="parked",
                session_id="s-new",
                kind="desktop",
                spawned_warm=True,
                factory_handle=f"job-{new_id}",
                base_url=f"http://{new_id}:8000",
                vnc_url=f"http://vnc/{new_id}",
                parked_at=now,
            ),
        ]
    )
    factory = FakeWorkerFactory()
    factory.live = [
        LiveBurstWorker(
            seat_id=old_id,
            kind="desktop",
            handle=f"job-{old_id}",
            control_url=f"http://{old_id}:8000",
            vnc_url=f"http://vnc/{old_id}",
            ready=True,
            created_at=old,
        ),
        LiveBurstWorker(
            seat_id=new_id,
            kind="desktop",
            handle=f"job-{new_id}",
            control_url=f"http://{new_id}:8000",
            vnc_url=f"http://vnc/{new_id}",
            ready=True,
            created_at=new,
        ),
    ]
    pool = _pool(
        factory,
        workers=_desktop_workers(1),
        warm_min=2,
        burst_max=1,
        lease_state_store=store,
    )
    assert pool.apply_lease_state()["deferred_warm"] == 2
    stats = pool.reconcile_pool()
    assert stats["adopted"] == 2
    seats = {s["id"]: s for s in pool.list_seats()}
    assert old_id not in seats
    assert new_id in seats
    assert seats[new_id]["spawned_warm"] is True
    assert f"job-{old_id}" in factory.destroyed
    assert factory.spawned == []


# --- reaper / startup triggers ---------------------------------------------


def test_reaper_sweep_retries_failed_floor_spawn():
    factory = FakeWorkerFactory()
    factory.fail_spawn = True
    pool = _pool(factory, warm_min=1, burst_max=2)
    first = pool.lease()
    assert first is not None and first.seat_id == "desk1"
    assert _wait_for(lambda: factory.spawn_attempts >= 1)
    assert _warm_slots(pool) == []

    factory.fail_spawn = False
    pool.sweep_expired()
    assert len(_warm_slots(pool)) == 1
    assert _warm_seats(pool)[0]["state"] == "free"


def test_reconcile_startup_ensures_floor():
    factory = FakeWorkerFactory()
    pool = _pool(factory, workers=_desktop_workers(1), warm_min=2, burst_max=3)
    # Startup path without prior apply: reconcile runs then floor is ensured.
    stats = pool.reconcile_pool()
    assert stats["list_failed"] == 0
    assert len(_warm_slots(pool)) == 1
    assert pool.claimable_free_count_for("desktop") == 2


# --- usage ledger -----------------------------------------------------------


def test_warm_floor_usage_events_not_ephemeral(tmp_path: Path):
    ledger = UsageLedger(tmp_path)
    factory = FakeWorkerFactory()
    pool = _pool(
        factory,
        warm_min=1,
        burst_max=1,
        usage_sink=ledger.record,
    )
    first = pool.lease(tenant_id="payg")
    assert first is not None and first.seat_id == "desk1"
    assert _wait_for(lambda: len(_warm_slots(pool)) == 1)
    warm_id = _warm_slots(pool)[0].seat_id

    warm_lease = pool.lease(tenant_id="payg")
    assert warm_lease is not None and warm_lease.seat_id == warm_id
    pool.recycle(warm_lease.session_id)

    events = [e for e in ledger.load() if e.session_id == warm_lease.session_id]
    assert [e.event for e in events] == ["lease", "recycle"]
    assert all(e.tenant_id == "payg" for e in events)
    assert all(e.ephemeral is False for e in events)
    # Single-use warm floor: recycle destroys the pod; the floor spawns a fresh
    # replacement (never reuses the used warm seat).
    assert pool.get_seat(warm_id) is None
    assert f"job-{warm_id}" in factory.destroyed
    assert _wait_for(lambda: len(_warm_slots(pool)) == 1)
    replacement = _warm_slots(pool)[0].seat_id
    assert replacement != warm_id
    assert pool.get_seat(replacement).state == "free"  # type: ignore[union-attr]


def test_warm_floor_park_acquire_keeps_pod_recycle_destroys_and_replaces():
    factory = FakeWorkerFactory()
    pool = _pool(factory, workers=[], warm_min=1, burst_max=2)
    assert pool.ensure_warm_floor("desktop") == 1
    warm_id = factory.spawned[0]
    # Pause floor replacement while driving the lifecycle directly.
    pool._desktop_warm_min = 0

    lease = pool.lease(kind="desktop", tenant_id="payg", factory_only=True)
    assert lease is not None and lease.seat_id == warm_id
    slot = pool.get_seat(warm_id)
    assert slot is not None
    assert slot.spawned_warm is True and slot.ephemeral is False

    # Park keeps the pod; acquire keeps the same pod (no factory destroy).
    assert pool.release(lease.session_id) is not None
    assert factory.destroyed == []
    parked = pool.get_seat(warm_id)
    assert parked is not None and parked.state == "parked"
    acq = pool.acquire(lease.session_id)
    assert acq.info is not None and acq.info.seat_id == warm_id
    assert factory.destroyed == []
    assert pool.get_seat(warm_id).state == "leased"  # type: ignore[union-attr]

    # Recycle destroys the single-use pod and the floor spawns a fresh seat.
    pool._desktop_warm_min = 1
    url = pool.recycle(lease.session_id)
    assert url == lease.worker_base_url
    assert factory.destroyed == [f"job-{warm_id}"]
    assert pool.get_seat(warm_id) is None
    assert _wait_for(lambda: len(_warm_slots(pool)) == 1)
    replacement = _warm_slots(pool)[0]
    assert replacement.seat_id != warm_id
    assert replacement.state == "free"
    assert replacement.spawned_warm is True


def test_warm_floor_sweep_destroys_warm_and_replaces():
    factory = FakeWorkerFactory()
    pool = _pool(factory, workers=[], warm_min=1, burst_max=2)
    assert pool.ensure_warm_floor("desktop") == 1
    warm_id = factory.spawned[0]
    pool._desktop_warm_min = 0

    lease = pool.lease(kind="desktop", tenant_id="payg", factory_only=True)
    assert lease is not None and lease.seat_id == warm_id
    assert pool.release(lease.session_id) is not None
    slot = pool.get_seat(warm_id)
    assert slot is not None
    slot.parked_at = datetime.now(timezone.utc) - timedelta(seconds=9999)

    pool._desktop_warm_min = 1
    urls = pool.sweep_expired()
    assert urls == []
    assert factory.destroyed == [f"job-{warm_id}"]
    assert pool.get_seat(warm_id) is None
    warm = _warm_slots(pool)
    assert len(warm) == 1
    assert warm[0].seat_id != warm_id
    assert warm[0].state == "free"
    assert warm[0].spawned_warm is True


def test_factory_seat_never_reused_across_tenants():
    factory = FakeWorkerFactory()
    pool = _pool(factory, workers=[], warm_min=1, burst_max=2)
    assert pool.ensure_warm_floor("desktop") == 1
    pool._desktop_warm_min = 0

    a = pool.lease(kind="desktop", tenant_id="tenant-a", factory_only=True)
    assert a is not None
    first_seat = a.seat_id
    pool._desktop_warm_min = 1
    pool.recycle(a.session_id)
    assert factory.destroyed == [f"job-{first_seat}"]
    assert pool.get_seat(first_seat) is None
    assert _wait_for(lambda: len(_warm_slots(pool)) == 1)

    b = pool.lease(kind="desktop", tenant_id="tenant-b", factory_only=True)
    assert b is not None
    assert b.seat_id != first_seat
    assert pool.session_tenant(b.session_id) == "tenant-b"
    assert factory.destroyed == [f"job-{first_seat}"]
