"""Hosted k3s-only shape: empty reserved inventory + factory-supplied seats."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from inventory import load_inventory_file, load_workers
from pool import SessionPool
from workers.base import LiveBurstWorker, SpawnedWorker


class FakeWorkerFactory:
    name = "fake"

    def __init__(self) -> None:
        self.spawned: list[str] = []
        self.destroyed: list[str] = []

    def spawn(
        self, kind, *, seat_id: str, seat_work_max_bytes: int | None = None
    ) -> SpawnedWorker:
        self.spawned.append(seat_id)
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


def _clear_factory_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "SEAT_BURST_BACKEND",
        "DESKTOP_BURST_MAX",
        "PHONE_BURST_MAX",
        "DESKTOP_WARM_MIN",
        "PHONE_WARM_MIN",
    ):
        monkeypatch.delenv(name, raising=False)


def _wait_for(pred, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_empty_inventory_requires_k3s_factory_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "workers.json"
    path.write_text("[]", encoding="utf-8")
    _clear_factory_env(monkeypatch)

    # Empty [] is rejected when no factory seat source is configured.
    with pytest.raises(RuntimeError, match="must be a non-empty JSON array"):
        load_inventory_file(path)

    # k3s alone with zero capacity is still a config error.
    monkeypatch.setenv("SEAT_BURST_BACKEND", "k3s")
    with pytest.raises(RuntimeError, match="must be a non-empty JSON array"):
        load_inventory_file(path)

    # Disabled backend never allows empty inventory, even with warm floor set.
    monkeypatch.setenv("SEAT_BURST_BACKEND", "disabled")
    monkeypatch.setenv("DESKTOP_WARM_MIN", "1")
    with pytest.raises(RuntimeError, match="must be a non-empty JSON array"):
        load_inventory_file(path)

    # k3s burst capacity allows an empty reserved inventory.
    monkeypatch.setenv("SEAT_BURST_BACKEND", "k3s")
    monkeypatch.setenv("DESKTOP_BURST_MAX", "2")
    assert load_inventory_file(path) == []

    # k3s warm floor alone also allows it.
    monkeypatch.setenv("DESKTOP_BURST_MAX", "0")
    monkeypatch.setenv("DESKTOP_WARM_MIN", "1")
    assert load_inventory_file(path) == []

    # And phone burst capacity (legacy/unsupported for shared pool) still parses.
    monkeypatch.setenv("DESKTOP_WARM_MIN", "0")
    monkeypatch.setenv("PHONE_BURST_MAX", "1")
    assert load_inventory_file(path) == []


def test_empty_inventory_non_array_rejected_even_with_k3s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "workers.json"
    path.write_text("{}", encoding="utf-8")
    _clear_factory_env(monkeypatch)
    monkeypatch.setenv("SEAT_BURST_BACKEND", "k3s")
    monkeypatch.setenv("DESKTOP_BURST_MAX", "2")
    with pytest.raises(RuntimeError, match="must be a non-empty JSON array"):
        load_inventory_file(path)


def test_load_workers_allows_empty_inventory_with_k3s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "workers.json"
    path.write_text("[]", encoding="utf-8")
    _clear_factory_env(monkeypatch)
    monkeypatch.setenv("WORKER_INVENTORY_PATH", str(path))
    monkeypatch.setenv("REQUIRE_WORKER_INVENTORY", "1")

    with pytest.raises(RuntimeError, match="must be a non-empty JSON array"):
        load_workers()

    monkeypatch.setenv("SEAT_BURST_BACKEND", "k3s")
    monkeypatch.setenv("DESKTOP_BURST_MAX", "2")
    assert load_workers() == []


def test_legacy_worker_env_unchanged_without_inventory(
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_factory_env(monkeypatch)
    monkeypatch.delenv("WORKER_INVENTORY_PATH", raising=False)
    monkeypatch.delenv("REQUIRE_WORKER_INVENTORY", raising=False)
    monkeypatch.setenv("WORKER_URLS", "http://127.0.0.1:8000")
    monkeypatch.setenv("WORKER_VNC_URLS", "http://127.0.0.1:6080/vnc.html")
    specs = load_workers()
    assert [s.id for s in specs] == ["desk1"]
    assert specs[0].kind == "desktop"


def test_zero_inventory_requires_enabled_factory():
    from workers.disabled import DisabledWorkerFactory

    with pytest.raises(ValueError, match="enabled worker_factory"):
        SessionPool([])
    with pytest.raises(ValueError, match="enabled worker_factory"):
        SessionPool([], worker_factory=DisabledWorkerFactory())


def test_pool_zero_inventory_spawns_warm_floor_and_serves_leases():
    factory = FakeWorkerFactory()
    pool = SessionPool(
        [],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=2,
        desktop_warm_min=1,
    )
    assert pool.worker_count == 0
    assert pool.list_seats() == []
    assert pool.ensure_warm_floor("desktop") == 1
    assert len(factory.spawned) == 1
    warm_id = factory.spawned[0]
    assert warm_id.startswith("desk-warm-")

    lease = pool.lease(kind="desktop", tenant_id="payg", factory_only=True)
    assert lease is not None and lease.seat_id == warm_id
    assert pool.recycle(lease.session_id) == lease.worker_base_url
    assert factory.destroyed == [f"job-{warm_id}"]
    assert pool.get_seat(warm_id) is None
    assert _wait_for(lambda: len(factory.spawned) == 2)
    assert factory.spawned[1].startswith("desk-warm-")


def test_app_boots_with_empty_inventory_and_k3s_factory(tmp_path: Path):
    gateway_dir = Path(__file__).resolve().parent.parent
    inventory = gateway_dir / "workers.hosted-empty.json"
    env = os.environ.copy()
    env.update(
        {
            "WORKER_INVENTORY_PATH": str(inventory),
            "REQUIRE_WORKER_INVENTORY": "1",
            "COMPUTER_API_TOKEN": "",
            "SEAT_BURST_BACKEND": "k3s",
            "DESKTOP_BURST_MAX": "2",
            "DESKTOP_WARM_MIN": "1",
            "POOL_STATE_DIR": str(tmp_path / "pool-state"),
            "RECORDING_DIR": str(tmp_path / "recordings"),
            "WORKSPACE_DIR": str(tmp_path / "workspaces"),
        }
    )
    code = (
        "import app, runtime; "
        "pool = runtime.pool; "
        "print(pool.worker_count, pool.burst_max_for('desktop'), "
        "pool.warm_min_for('desktop'))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=gateway_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "0 2 1"


def test_pool_zero_inventory_burst_only_scales():
    factory = FakeWorkerFactory()
    pool = SessionPool(
        [],
        worker_factory=factory,
        desktop_burst_max=2,
        desktop_warm_min=0,
    )
    a = pool.lease(kind="desktop", tenant_id="payg", factory_only=True)
    b = pool.lease(kind="desktop", tenant_id="payg", factory_only=True)
    assert a is not None and b is not None
    assert a.seat_id.startswith("desk-burst-")
    assert b.seat_id.startswith("desk-burst-")
    assert a.seat_id != b.seat_id
    assert pool.lease(kind="desktop", tenant_id="payg", factory_only=True) is None
