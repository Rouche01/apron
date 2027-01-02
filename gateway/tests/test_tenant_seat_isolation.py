"""Cross-tenant seat isolation: listing redaction, parked-pin ownership, device ops-only."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

from fastapi.testclient import TestClient  # noqa: E402
from key_helpers import key_entry  # noqa: E402

import runtime  # noqa: E402
from inventory import WorkerSpec  # noqa: E402
from pool import SessionPool  # noqa: E402
from recording import RecordingStore  # noqa: E402
from tenancy import TenantRegistry  # noqa: E402
from workers.base import LiveBurstWorker, SpawnedWorker  # noqa: E402


class FakeWorkerFactory:
    """Shared-pool tenants claim only factory-spawned seats."""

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


def _workers() -> list[WorkerSpec]:
    return [
        WorkerSpec(
            id="desk1",
            kind="desktop",
            url="http://worker-1:8000",
            vnc_url="http://localhost:6081/vnc.html",
        ),
        WorkerSpec(
            id="desk2",
            kind="desktop",
            url="http://worker-2:8000",
            vnc_url="http://localhost:6082/vnc.html",
        ),
    ]


@pytest.fixture
def seat_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import app as app_mod
    import tenancy as tenancy_mod

    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "payg-a",
                        "keys": [key_entry("key-a")],
                        "shared_pool": True,
                    },
                    {
                        "id": "payg-b",
                        "keys": [key_entry("key-b")],
                        "shared_pool": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    pool = SessionPool(
        _workers(),
        worker_factory=FakeWorkerFactory(),
        desktop_burst_max=2,
    )
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    monkeypatch.setattr(
        runtime, "recordings", RecordingStore(tmp_path / "rec", ttl_sec=3600)
    )
    monkeypatch.setattr(runtime, "pool", pool)
    monkeypatch.setattr(pool, "proxy_get", lambda *a, **k: (200, {"image": "YQ=="}))
    monkeypatch.setattr(pool, "proxy_post", lambda *a, **k: (200, {"ok": True}))
    monkeypatch.setattr(
        pool,
        "worker_post",
        lambda url, path, body=None, *, timeout=None: (200, {"ok": True}),
    )
    return TestClient(app_mod.app), pool


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_shared_pool_seat_list_redacts_foreign_lease_and_blocks_parked_pin(
    seat_client,
):
    tc, pool = seat_client
    a, b = _auth("key-a"), _auth("key-b")

    lease = tc.post("/v1/sessions", headers=a, json={"agent_id": "agent-a"})
    assert lease.status_code == 200, lease.text
    sid_a = lease.json()["session_id"]
    seat_a = lease.json()["seat_id"]

    # Park A's seat (soft release keeps tenant/session ownership).
    parked = tc.delete(f"/v1/sessions/{sid_a}", headers=a)
    assert parked.status_code == 200, parked.text

    # A still sees its own parked lease details.
    own = {s["id"]: s for s in tc.get("/v1/seats", headers=a).json()["seats"]}
    assert own[seat_a]["session_id"] == sid_a
    assert own[seat_a]["vnc_url"]
    assert "worker_base_url" not in own[seat_a]

    # B sees inventory/capacity but none of A's lease secrets/internal URLs.
    foreign = {s["id"]: s for s in tc.get("/v1/seats", headers=b).json()["seats"]}
    assert {"desk1", "desk2"} <= set(foreign)
    row = foreign[seat_a]
    assert row["state"] == "parked"
    assert row["session_id"] is None
    assert row["job_id"] is None
    assert row["agent_id"] is None
    assert row["vnc_url"] is None
    assert row["expires_at"] is None
    assert row["parked_at"] is None
    assert "worker_base_url" not in row
    assert sid_a not in json.dumps(foreign)

    # B cannot pin A's parked seat (404, no takeover, A still owns it).
    hijack = tc.post(
        "/v1/sessions", headers=b, json={"seat_id": seat_a, "job_id": "j-b"}
    )
    assert hijack.status_code == 404, hijack.text
    assert hijack.json()["detail"]["code"] == "seat_not_found"
    assert pool.session_tenant(sid_a) == "payg-a"
    still_a = tc.get(f"/v1/sessions/{sid_a}/screenshot", headers=a)
    assert still_a.status_code == 200
    assert tc.get(f"/v1/sessions/{sid_a}/screenshot", headers=b).status_code == 404

    # A can still pin its own parked seat by seat_id (same tenant allowed).
    own_pin = tc.post(
        "/v1/sessions", headers=a, json={"seat_id": seat_a, "job_id": "j-a"}
    )
    assert own_pin.status_code == 200, own_pin.text
    assert own_pin.json()["session_id"] == sid_a

    # Park again, then A can reacquire its own parked seat by session_id.
    assert tc.delete(f"/v1/sessions/{sid_a}", headers=a).status_code == 200
    acq = tc.post(f"/v1/sessions/{sid_a}/acquire", headers=a, json={})
    assert acq.status_code == 200, acq.text
    assert acq.json()["session_id"] == sid_a

    # B can still lease a factory seat (not A's, and never static inventory).
    b_lease = tc.post("/v1/sessions", headers=b, json={})
    assert b_lease.status_code == 200, b_lease.text
    assert b_lease.json()["seat_id"].startswith("desk-burst-")
    assert b_lease.json()["seat_id"] != seat_a
    assert b_lease.json()["session_id"] != sid_a


def test_device_control_endpoints_are_ops_only(seat_client):
    tc, _pool = seat_client
    tenant = _auth("key-b")
    ops = _auth("ops-token")

    calls = [
        ("GET", "/v1/seats/desk2/devices", None),
        ("GET", "/v1/seats/desk2/device", None),
        (
            "POST",
            "/v1/devices/register",
            {"seat_id": "desk2", "serial": "emulator-5554"},
        ),
        ("POST", "/v1/devices/unregister", {"seat_id": "desk2"}),
        (
            "POST",
            "/v1/seats/desk2/pair",
            {"connect": "127.0.0.1:5555", "code": "123456"},
        ),
        ("POST", "/v1/seats/desk2/bind", {"serial": "emulator-5554"}),
        ("POST", "/v1/seats/desk2/unbind", {}),
    ]
    for method, path, body in calls:
        r = tc.request(method, path, headers=tenant, json=body)
        assert r.status_code == 403, (method, path, r.text)
        detail = r.json()["detail"]
        assert detail["code"] == "ops_required"

    # Ops passes the auth gate (desktop seat → kind error from the route).
    ops_device = tc.get("/v1/seats/desk2/device", headers=ops)
    assert ops_device.status_code == 400
    assert "only phone seats" in ops_device.text
