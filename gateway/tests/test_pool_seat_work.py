"""Desk-size lease filter + burst SEAT_WORK_MAX_BYTES inject."""

from __future__ import annotations

from inventory import WorkerSpec
from pool import DEFAULT_SEAT_WORK_MAX_BYTES, SessionPool
from workers.base import LiveBurstWorker, SpawnedWorker


class FakeWorkerFactory:
    name = "fake"

    def __init__(self) -> None:
        self.spawned: list[str] = []
        self.spawn_work_max: list[int | None] = []
        self.destroyed: list[str] = []

    def spawn(self, kind, *, seat_id: str, seat_work_max_bytes: int | None = None) -> SpawnedWorker:
        self.spawned.append(seat_id)
        self.spawn_work_max.append(seat_work_max_bytes)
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


def _pool(*, burst_max: int = 1, factory=None) -> SessionPool:
    workers = [
        WorkerSpec(id="desk1", url="http://w1:8000", vnc_url="http://vnc/1", kind="desktop"),
        WorkerSpec(id="desk2", url="http://w2:8000", vnc_url="http://vnc/2", kind="desktop"),
    ]
    return SessionPool(
        workers,
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory or FakeWorkerFactory(),
        desktop_burst_max=burst_max,
        phone_burst_max=0,
    )


def test_lease_prefers_fitting_warm_seat(monkeypatch):
    factory = FakeWorkerFactory()
    pool = _pool(burst_max=1, factory=factory)

    def fake_probe(url: str) -> int:
        if "w1" in url:
            return 100
        return 500

    monkeypatch.setattr(pool, "_probe_seat_work_capacity", fake_probe)

    info = pool.lease(kind="desktop", seat_work_max_bytes=400)
    assert info is not None
    assert info.seat_id == "desk2"
    assert info.seat_work_max_bytes == 400
    assert factory.spawned == []


def test_lease_skips_undersized_warm_bursts(monkeypatch):
    factory = FakeWorkerFactory()
    pool = _pool(burst_max=1, factory=factory)
    monkeypatch.setattr(pool, "_probe_seat_work_capacity", lambda url: 100)

    info = pool.lease(kind="desktop", seat_work_max_bytes=500)
    assert info is not None
    assert info.seat_id.startswith("desk-burst-")
    assert factory.spawn_work_max == [500]
    assert info.seat_work_max_bytes == 500


def test_lease_too_large_burst_off_returns_none(monkeypatch):
    factory = FakeWorkerFactory()
    pool = _pool(burst_max=0, factory=factory)
    monkeypatch.setattr(pool, "_probe_seat_work_capacity", lambda url: 100)

    assert pool.lease(kind="desktop", seat_work_max_bytes=500) is None
    assert factory.spawned == []


def test_pin_undersized_raises(monkeypatch):
    from pool import SeatPinError

    pool = _pool(burst_max=0)
    monkeypatch.setattr(pool, "_probe_seat_work_capacity", lambda url: 100)
    try:
        pool.lease(kind="desktop", seat_id="desk1", seat_work_max_bytes=500)
        raise AssertionError("expected SeatPinError")
    except SeatPinError as e:
        assert e.code == "seat_work_too_small"


def test_burst_default_inject_without_request(monkeypatch):
    factory = FakeWorkerFactory()
    pool = _pool(burst_max=1, factory=factory)
    monkeypatch.setattr(
        pool, "_probe_seat_work_capacity", lambda url: DEFAULT_SEAT_WORK_MAX_BYTES
    )
    pool.lease(kind="desktop")
    pool.lease(kind="desktop")
    third = pool.lease(kind="desktop")
    assert third is not None
    assert factory.spawn_work_max[-1] == DEFAULT_SEAT_WORK_MAX_BYTES


def test_desktop_burst_template_has_seat_work_placeholder():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    template = root / "deploy" / "k3s" / "desktop-burst-job.yaml.template"
    text = template.read_text(encoding="utf-8")
    assert "SEAT_WORK_MAX_BYTES" in text
    assert "{{SEAT_WORK_MAX_BYTES}}" in text
    rendered = text.replace("{{SEAT_WORK_MAX_BYTES}}", "524288000")
    assert 'value: "524288000"' in rendered
