"""Unit tests for LeaseStateStore + SessionPool persist/apply."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from inventory import WorkerSpec
from lease_state import LeaseStateRow, LeaseStateStore, row_from_slot
from pool import SessionPool
from workers.base import LiveBurstWorker, SpawnedWorker


class FakeWorkerFactory:
    name = "fake"

    def __init__(self) -> None:
        self.destroyed: list[str] = []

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
        return []


def _workers() -> list[WorkerSpec]:
    return [
        WorkerSpec(id="desk1", url="http://w1:8000", vnc_url="http://vnc/1", kind="desktop"),
        WorkerSpec(id="desk2", url="http://w2:8000", vnc_url="http://vnc/2", kind="desktop"),
    ]


def test_store_round_trip(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    now = datetime.now(timezone.utc)
    row = LeaseStateRow(
        seat_id="desk1",
        state="leased",
        session_id="sid-1",
        kind="desktop",
        agent_id="agent",
        job_id="job-a",
        expires_at=now + timedelta(seconds=600),
        tenant_id="t1",
        parked_ttl_sec=300,
        base_url="http://w1:8000",
        vnc_url="http://vnc/1",
        attached_workspace_id="ws-1",
        workspace_auto_export=True,
        vnc_token="view-token-1",
        vnc_token_expires_at=now + timedelta(seconds=600),
        vnc_control_code_hash="a" * 64,
        vnc_control_code_expires_at=now + timedelta(seconds=300),
        vnc_control_until=now + timedelta(seconds=600),
    )
    store.write_rows([row])
    loaded = store.load()
    assert set(loaded) == {"desk1"}
    assert loaded["desk1"].session_id == "sid-1"
    assert loaded["desk1"].state == "leased"
    assert loaded["desk1"].agent_id == "agent"
    assert loaded["desk1"].expires_at is not None
    assert loaded["desk1"].attached_workspace_id == "ws-1"
    assert loaded["desk1"].workspace_auto_export is True
    assert loaded["desk1"].vnc_token == "view-token-1"
    assert loaded["desk1"].vnc_token_expires_at == now + timedelta(seconds=600)
    assert loaded["desk1"].vnc_control_code_hash == "a" * 64
    assert loaded["desk1"].vnc_control_code_expires_at == now + timedelta(
        seconds=300
    )
    assert loaded["desk1"].vnc_control_until == now + timedelta(seconds=600)
    assert loaded["desk1"].parked_ttl_sec == 300


def test_store_drops_corrupt_rows(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    path = tmp_path / "leases.json"
    path.write_text(
        '{"version":1,"seats":[{"seat_id":"x","state":"free","session_id":""},'
        '{"seat_id":"desk1","state":"parked","session_id":"ok"}]}',
        encoding="utf-8",
    )
    loaded = store.load()
    assert set(loaded) == {"desk1"}


def test_pool_persist_and_apply_reserved(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    info = pool.lease(kind="desktop", agent_id="a1", job_id="j1")
    assert info is not None
    assert info.seat_id == "desk1"
    sid = info.session_id

    loaded = store.load()
    assert loaded["desk1"].session_id == sid
    assert loaded["desk1"].state == "leased"

    pool.release(sid)
    loaded = store.load()
    assert loaded["desk1"].state == "parked"
    assert loaded["desk1"].session_id == sid

    # Fresh pool simulates gateway restart.
    pool2 = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    stats = pool2.apply_lease_state()
    assert stats["applied"] == 1
    assert stats["deferred_burst"] == 0
    seats = {s["id"]: s for s in pool2.list_seats()}
    assert seats["desk1"]["state"] == "parked"
    assert seats["desk1"]["session_id"] == sid

    acq = pool2.acquire(sid)
    assert acq.info is not None
    assert acq.info.seat_id == "desk1"


def test_pool_persists_workspace_attach(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    info = pool.lease(kind="desktop", job_id="j-ws")
    assert info is not None
    assert pool.set_workspace_attach(
        info.session_id, "ws-abc", auto_export=True, status="ready"
    )

    loaded = store.load()
    assert loaded["desk1"].attached_workspace_id == "ws-abc"
    assert loaded["desk1"].workspace_auto_export is True
    assert loaded["desk1"].workspace_status == "ready"

    pool.release(info.session_id)
    pool2 = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    pool2.apply_lease_state()
    attached, auto = pool2.get_workspace_attach(info.session_id)
    assert attached == "ws-abc"
    assert auto is True
    assert pool2.get_workspace_status(info.session_id) == "ready"


def test_pool_recycle_clears_state(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    info = pool.lease(kind="desktop")
    assert info
    pool.recycle(info.session_id)
    assert store.load() == {}


def test_burst_row_deferred_on_apply(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    store.write_rows(
        [
            LeaseStateRow(
                seat_id="desk-burst-deadbeef",
                state="parked",
                session_id="burst-sid",
                kind="desktop",
                ephemeral=True,
                factory_handle="job-desk-burst-deadbeef",
                base_url="http://desk-burst-deadbeef:8000",
                vnc_url="http://vnc/burst",
                parked_at=datetime.now(timezone.utc),
            )
        ]
    )
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=FakeWorkerFactory(),
        desktop_burst_max=1,
        lease_state_store=store,
    )
    stats = pool.apply_lease_state()
    assert stats["deferred_burst"] == 1
    assert stats["applied"] == 0
    assert "desk-burst-deadbeef" not in {s["id"] for s in pool.list_seats()}
    deferred = pool.deferred_burst_rows()
    assert deferred["desk-burst-deadbeef"].session_id == "burst-sid"
    # Persist must retain deferred until reconcile adopts/drops.
    pool.persist_lease_state()
    assert "desk-burst-deadbeef" in store.load()


def test_burst_lease_persists(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    factory = FakeWorkerFactory()
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=1,
        lease_state_store=store,
    )
    pool.lease(kind="desktop")
    pool.lease(kind="desktop")
    third = pool.lease(kind="desktop")
    assert third is not None
    assert third.seat_id.startswith("desk-burst-")
    loaded = store.load()
    assert third.seat_id in loaded
    assert loaded[third.seat_id].ephemeral is True
    assert loaded[third.seat_id].session_id == third.session_id

    pool.recycle(third.session_id)
    assert third.seat_id not in store.load()


def test_pool_persists_preserve_state_and_seat_state_status(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    info = pool.lease(kind="desktop", job_id="j-ps", preserve_state=True)
    assert info is not None
    assert info.preserve_state is True
    assert info.seat_state_status == "none"
    pool.set_workspace_attach(
        info.session_id, "ws-ps", auto_export=False, status="ready"
    )
    pool.set_seat_state_status(info.session_id, "ready")

    loaded = store.load()
    assert loaded["desk1"].preserve_state is True
    assert loaded["desk1"].seat_state_status == "ready"

    pool.release(info.session_id)
    pool2 = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    pool2.apply_lease_state()
    acq = pool2.acquire(info.session_id)
    assert acq.info is not None
    assert acq.info.preserve_state is True
    assert acq.info.seat_state_status == "ready"
    assert pool2.get_seat_state_status(info.session_id) == "ready"


def test_apply_row_drops_unknown_seat_state_status(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    row = LeaseStateRow(
        seat_id="desk1",
        state="parked",
        session_id="sid-x",
        kind="desktop",
        preserve_state=True,
        seat_state_status="bogus",
    )
    store.write_rows([row])
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    pool.apply_lease_state()
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert slot.preserve_state is True
    assert slot.seat_state_status == "none"


def test_row_from_slot_skips_free():
    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert row_from_slot(slot) is None


def test_parked_ttl_slot_persist_and_restore_across_restart(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    info = pool.lease(kind="desktop", job_id="j-ttl", parked_ttl_sec=300)
    assert info is not None
    slot = pool.get_seat("desk1")
    assert slot is not None and slot.parked_ttl_sec == 300
    assert store.load()["desk1"].parked_ttl_sec == 300

    # Survives park and persists while parked.
    pool.release(info.session_id)
    assert store.load()["desk1"].state == "parked"
    assert store.load()["desk1"].parked_ttl_sec == 300

    # Fresh pool simulating gateway restart restores the slot's TTL.
    pool2 = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    pool2.apply_lease_state()
    restored = pool2.get_seat("desk1")
    assert restored is not None
    assert restored.parked_ttl_sec == 300
    assert pool2.parked_ttl_for(restored) == 300

    # Acquire keeps the tenant TTL (survives park/acquire).
    acq = pool2.acquire(info.session_id)
    assert acq.info is not None
    assert restored.parked_ttl_sec == 300
    assert store.load()["desk1"].parked_ttl_sec == 300


def test_lease_state_missing_parked_ttl_defaults_to_none(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    (tmp_path / "leases.json").write_text(
        '{"version":1,"seats":[{"seat_id":"desk1","state":"parked",'
        '"session_id":"sid-legacy","kind":"desktop",'
        '"parked_at":"2026-01-01T00:00:00Z"}]}',
        encoding="utf-8",
    )
    loaded = store.load()
    assert loaded["desk1"].parked_ttl_sec is None

    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    pool.apply_lease_state()
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert slot.parked_ttl_sec is None
    assert pool.parked_ttl_for(slot) == 1800  # global default
