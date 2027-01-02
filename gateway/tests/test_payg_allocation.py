"""PR A pay-as-you-go allocation: shared_pool entitlement, burst attribution, layered concurrency."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

from fastapi.testclient import TestClient  # noqa: E402
from key_helpers import key_entry, tenant_key  # noqa: E402

import runtime  # noqa: E402
from inventory import WorkerSpec  # noqa: E402
from pool import SeatPinError, SessionPool  # noqa: E402
from recording import RecordingStore  # noqa: E402
from tenancy import (  # noqa: E402
    Tenant,
    TenantRegistry,
    effective_max_concurrent_leases,
    effective_parked_ttl_sec,
    filter_seats,
    ops_context,
    oss_context,
)
from usage import UsageLedger  # noqa: E402
from workers.base import LiveBurstWorker, SpawnedWorker  # noqa: E402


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


class FakeWorkerFactory:
    name = "fake"

    def __init__(self) -> None:
        self.spawned: list[str] = []
        self.destroyed: list[str] = []
        self.fail_spawn = False

    def spawn(
        self, kind, *, seat_id: str, seat_work_max_bytes: int | None = None
    ) -> SpawnedWorker:
        if self.fail_spawn:
            raise RuntimeError("spawn boom")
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


def _write_tenants(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": rows}), encoding="utf-8")
    return path


def _patch_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict],
    pool: SessionPool,
):
    import app as app_mod
    import tenancy as tenancy_mod

    path = _write_tenants(tmp_path, rows)
    reg = tenancy_mod.TenantRegistry.from_path(path)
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
    return TestClient(app_mod.app), reg


# --- shared_pool entitlement ------------------------------------------------


def test_shared_pool_parse_entitlement_and_round_trip(tmp_path: Path):
    path = _write_tenants(
        tmp_path,
        [
            {"id": "payg", "keys": [key_entry("key-payg")], "shared_pool": True},
            {"id": "acme", "keys": [key_entry("key-acme")], "seat_ids": ["desk1"]},
        ],
    )
    reg = TenantRegistry.from_path(path)
    t = reg.get("payg")
    assert t is not None
    assert t.shared_pool is True
    assert t.seat_ids == frozenset()

    ctx = reg.authenticate_key("key-payg")
    assert ctx is not None
    assert ctx.id == "payg"  # auth stays tenant-scoped
    assert ctx.is_ops is False
    assert ctx.allowed_seat_ids() is None
    assert ctx.may_use_seat("desk1") is True
    assert ctx.may_use_seat("anything") is True
    seats = [{"id": "desk1"}, {"id": "desk2"}]
    assert len(filter_seats(ctx, seats)) == 2

    # Existing allowlist tenant is unchanged.
    acme = reg.authenticate_key("key-acme")
    assert acme is not None
    assert acme.allowed_seat_ids() == {"desk1"}
    assert acme.may_use_seat("desk1") is True
    assert acme.may_use_seat("desk2") is False
    assert [s["id"] for s in filter_seats(acme, seats)] == ["desk1"]

    # Upsert round-trip: shared_pool written only when true; inherited cap omitted.
    empty = tmp_path / "upsert.json"
    empty.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    reg2 = TenantRegistry.from_path(empty)
    reg2.upsert_tenant(
        Tenant(
            id="payg",
            keys=(tenant_key("key-payg"),),
            seat_ids=frozenset(),
            shared_pool=True,
        )
    )
    reg2.upsert_tenant(
        Tenant(
            id="acme",
            keys=(tenant_key("key-acme"),),
            seat_ids=frozenset({"desk1"}),
        )
    )
    disk = json.loads(empty.read_text(encoding="utf-8"))
    rows = {r["id"]: r for r in disk["tenants"]}
    assert rows["payg"].get("shared_pool") is True
    assert "max_concurrent_leases" not in rows["payg"]
    assert "shared_pool" not in rows["acme"]
    reg2.reload()
    assert reg2.get("payg").shared_pool is True  # type: ignore[union-attr]
    assert reg2.get("acme").shared_pool is False  # type: ignore[union-attr]


def test_shared_pool_requires_empty_seat_ids(tmp_path: Path):
    path = _write_tenants(
        tmp_path,
        [
            {
                "id": "payg",
                "keys": [key_entry("key-payg")],
                "shared_pool": True,
                "seat_ids": ["desk1"],
            }
        ],
    )
    with pytest.raises(ValueError, match="shared_pool requires empty seat_ids"):
        TenantRegistry.from_path(path)

    reg = TenantRegistry([], path=None)
    with pytest.raises(ValueError, match="shared_pool requires empty seat_ids"):
        reg.upsert_tenant(
            Tenant(
                id="payg",
                keys=(tenant_key("key-payg"),),
                seat_ids=frozenset({"desk1"}),
                shared_pool=True,
            )
        )


def test_shared_pool_tenant_leases_factory_seats_not_static(tmp_path: Path):
    path = _write_tenants(
        tmp_path,
        [
            {"id": "payg", "keys": [key_entry("key-payg")], "shared_pool": True},
            {"id": "acme", "keys": [key_entry("key-acme")], "seat_ids": ["desk1"]},
        ],
    )
    reg = TenantRegistry.from_path(path)
    payg = reg.authenticate_key("key-payg")
    acme = reg.authenticate_key("key-acme")
    assert payg is not None and acme is not None

    factory = FakeWorkerFactory()
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=2,
    )
    a = pool.lease(
        kind="desktop",
        allowed_seat_ids=payg.allowed_seat_ids(),
        tenant_id=payg.id,
        factory_only=True,
    )
    b = pool.lease(
        kind="desktop",
        allowed_seat_ids=payg.allowed_seat_ids(),
        tenant_id=payg.id,
        factory_only=True,
    )
    assert a is not None and b is not None
    assert {a.seat_id, b.seat_id} != {"desk1", "desk2"}
    assert a.seat_id.startswith("desk-burst-")
    assert b.seat_id.startswith("desk-burst-")
    assert a.seat_id != b.seat_id
    assert pool.session_tenant(a.session_id) == "payg"
    # Static inventory stays free and unpinned for shared-pool callers.
    seats = {s["id"]: s for s in pool.list_seats()}
    assert seats["desk1"]["state"] == "free"
    assert seats["desk2"]["state"] == "free"
    with pytest.raises(SeatPinError) as pin_err:
        pool.lease(
            kind="desktop",
            seat_id="desk1",
            allowed_seat_ids=payg.allowed_seat_ids(),
            tenant_id=payg.id,
            factory_only=True,
        )
    assert pin_err.value.code == "seat_not_found"

    # Allowlist tenant unchanged: no burst path and only its listed seat.
    pool2 = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    blocked = pool2.lease(
        kind="desktop",
        allowed_seat_ids={"desk1"},
        tenant_id="acme",
    )
    assert blocked is not None and blocked.seat_id == "desk1"
    assert (
        pool2.lease(
            kind="desktop",
            allowed_seat_ids=acme.allowed_seat_ids(),
            tenant_id=acme.id,
        )
        is None
    )


# --- burst tenant attribution -----------------------------------------------


def test_burst_attribution_events_keep_tenant_and_ephemeral(tmp_path: Path):
    ledger = UsageLedger(tmp_path)
    factory = FakeWorkerFactory()
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=60,
        worker_factory=factory,
        desktop_burst_max=1,
        phone_burst_max=0,
        usage_sink=ledger.record,
    )
    assert pool.lease(kind="desktop", tenant_id="payg") is not None
    assert pool.lease(kind="desktop", tenant_id="payg") is not None
    burst = pool.lease(kind="desktop", tenant_id="payg", job_id="job-burst")
    assert burst is not None and burst.seat_id.startswith("desk-burst-")
    slot = pool.get_seat(burst.seat_id)
    assert slot is not None
    assert slot.tenant_id == "payg"
    assert slot.ephemeral is True

    # Park → acquire keeps attribution.
    pool.release(burst.session_id)
    acq = pool.acquire(burst.session_id)
    assert acq.info is not None and acq.info.session_id == burst.session_id

    # Parked-idle expiry keeps attribution.
    pool.release(burst.session_id)
    slot = pool.get_seat(burst.seat_id)
    assert slot is not None and slot.parked_at is not None
    slot.parked_at = datetime.now(timezone.utc) - timedelta(seconds=120)
    pool.sweep_expired()
    assert pool.get_seat(burst.seat_id) is None

    burst_events = [e for e in ledger.load() if e.session_id == burst.session_id]
    assert [e.event for e in burst_events] == [
        "lease",
        "park",
        "acquire",
        "park",
        "expire",
    ]
    assert all(e.tenant_id == "payg" for e in burst_events)
    assert all(e.ephemeral is True for e in burst_events)


def test_shared_pool_burst_api_attribution_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    factory = FakeWorkerFactory()
    ledger = UsageLedger(tmp_path / "usage")
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=3,
        phone_burst_max=0,
        usage_sink=ledger.record,
    )
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [
            {"id": "payg", "keys": [key_entry("key-payg")], "shared_pool": True},
            {"id": "acme", "keys": [key_entry("key-acme")], "seat_ids": ["desk1"]},
        ],
        pool,
    )
    import app as app_mod

    monkeypatch.setattr(runtime, "usage_ledger", ledger)
    payg = {"Authorization": "Bearer key-payg"}

    # Shared-pool leases all come from the factory (static inventory excluded).
    first = tc.post("/v1/sessions", headers=payg, json={"job_id": "j1"})
    assert first.status_code == 200, first.text
    second = tc.post("/v1/sessions", headers=payg, json={"job_id": "j2"})
    assert second.status_code == 200, second.text
    burst = tc.post("/v1/sessions", headers=payg, json={"job_id": "j3"})
    assert burst.status_code == 200, burst.text
    burst_sid = burst.json()["session_id"]
    burst_seat = burst.json()["seat_id"]
    assert burst_seat.startswith("desk-burst-")
    assert len({first.json()["seat_id"], second.json()["seat_id"], burst_seat}) == 3

    lease_events = [e for e in ledger.load() if e.event == "lease"]
    assert len(lease_events) == 3
    assert all(e.tenant_id == "payg" for e in lease_events)
    assert all(e.ephemeral is True for e in lease_events)
    burst_lease = [e for e in lease_events if e.seat_id == burst_seat]
    assert len(burst_lease) == 1 and burst_lease[0].ephemeral is True

    # Lease, hold briefly, recycle so the usage interval is non-zero.
    time.sleep(0.02)
    recycled = tc.delete(f"/v1/sessions/{burst_sid}?recycle=true", headers=payg)
    assert recycled.status_code == 200, recycled.text
    recycle_events = [
        e for e in ledger.load() if e.event == "recycle" and e.session_id == burst_sid
    ]
    assert len(recycle_events) == 1
    assert recycle_events[0].tenant_id == "payg"
    assert recycle_events[0].ephemeral is True

    # /v1/usage attributes the burst session's seconds to the tenant.
    usage = tc.get("/v1/usage", headers=payg)
    assert usage.status_code == 200, usage.text
    body = usage.json()
    assert body["tenant_id"] == "payg"
    sessions = {s["session_id"]: s for s in body["sessions"]}
    assert burst_sid in sessions
    assert sessions[burst_sid]["seat_id"] == burst_seat
    assert sessions[burst_sid]["active_sec"] > 0
    assert body["active_seat_seconds"] > 0
    assert body["billable_active_seconds"] >= 30

    # Same-tenant / cross-tenant session isolation still holds.
    acme = {"Authorization": "Bearer key-acme"}
    assert tc.get(f"/v1/sessions/{burst_sid}/screenshot", headers=acme).status_code == 404


# --- shared_pool API scoping -------------------------------------------------


def test_shared_pool_api_lists_and_leases_factory_seats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=FakeWorkerFactory(),
        desktop_burst_max=2,
    )
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [
            {"id": "payg", "keys": [key_entry("key-payg")], "shared_pool": True},
            {"id": "acme", "keys": [key_entry("key-acme")], "seat_ids": ["desk1"]},
        ],
        pool,
    )
    payg = {"Authorization": "Bearer key-payg"}
    acme = {"Authorization": "Bearer key-acme"}

    payg_seats = tc.get("/v1/seats", headers=payg)
    assert payg_seats.status_code == 200
    assert {s["id"] for s in payg_seats.json()["seats"]} == {"desk1", "desk2"}
    acme_seats = tc.get("/v1/seats", headers=acme)
    assert {s["id"] for s in acme_seats.json()["seats"]} == {"desk1"}

    # Allowlist tenant claims desk1; shared-pool tenant leases a factory seat.
    a = tc.post("/v1/sessions", headers=acme, json={"job_id": "j-acme"})
    assert a.status_code == 200, a.text
    assert a.json()["seat_id"] == "desk1"
    p = tc.post("/v1/sessions", headers=payg, json={"job_id": "j-payg"})
    assert p.status_code == 200, p.text
    assert p.json()["seat_id"].startswith("desk-burst-")
    # Static desk2 stays free (never claimable by shared-pool).
    assert pool.get_seat("desk2").state == "free"  # type: ignore[union-attr]

    # Cross-tenant session ids stay 404 (auth remains tenant-scoped).
    a_sid = a.json()["session_id"]
    assert tc.get(f"/v1/sessions/{a_sid}/screenshot", headers=payg).status_code == 404

    # Ops unchanged (sees static inventory plus the live factory seat).
    ops = {"Authorization": "Bearer ops-token"}
    ops_ids = {s["id"] for s in tc.get("/v1/seats", headers=ops).json()["seats"]}
    assert {"desk1", "desk2"} <= ops_ids
    assert p.json()["seat_id"] in ops_ids


def test_shared_pool_static_pin_404_and_static_seat_never_claimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    factory = FakeWorkerFactory()
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=1,
    )
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [{"id": "payg", "keys": [key_entry("key-payg")], "shared_pool": True}],
        pool,
    )
    payg = {"Authorization": "Bearer key-payg"}

    # Free static inventory pin is rejected with 404 (no existence leak).
    pin = tc.post(
        "/v1/sessions", headers=payg, json={"seat_id": "desk1", "job_id": "j-pin"}
    )
    assert pin.status_code == 404, pin.text
    assert pin.json()["detail"]["code"] == "seat_not_found"
    assert pool.get_seat("desk1").state == "free"  # type: ignore[union-attr]

    # Default shared-pool lease comes from the factory, not static desk1/desk2.
    lease = tc.post("/v1/sessions", headers=payg, json={"job_id": "j-lease"})
    assert lease.status_code == 200, lease.text
    assert lease.json()["seat_id"].startswith("desk-burst-")
    assert pool.get_seat("desk1").state == "free"  # type: ignore[union-attr]
    assert pool.get_seat("desk2").state == "free"  # type: ignore[union-attr]
    assert len(factory.spawned) == 1


def test_shared_pool_leases_warm_floor_seat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    factory = FakeWorkerFactory()
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=2,
        desktop_warm_min=3,
    )
    assert pool.ensure_warm_floor("desktop") == 1
    warm_id = factory.spawned[0]
    assert warm_id.startswith("desk-warm-")

    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [{"id": "payg", "keys": [key_entry("key-payg")], "shared_pool": True}],
        pool,
    )
    payg = {"Authorization": "Bearer key-payg"}
    lease = tc.post("/v1/sessions", headers=payg, json={"job_id": "j-warm"})
    assert lease.status_code == 200, lease.text
    assert lease.json()["seat_id"] == warm_id
    slot = pool.get_seat(warm_id)
    assert slot is not None
    assert slot.spawned_warm is True
    assert slot.state == "leased"
    assert slot.tenant_id == "payg"
    # Static seats remain untouched for ops/allowlist callers.
    assert pool.get_seat("desk1").state == "free"  # type: ignore[union-attr]


def test_shared_pool_phone_not_claimable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    factory = FakeWorkerFactory()
    workers = [
        WorkerSpec(
            id="phone-cloud1",
            kind="phone",
            url="http://phone-cloud-1:8003",
            vnc_url="https://placeholder.invalid/watch",
            provider="phone-harness",
        ),
        WorkerSpec(
            id="phone1",
            kind="phone",
            url="http://phone-1:8003",
            vnc_url="http://localhost:6083/watch.html",
        ),
    ]
    pool = SessionPool(
        workers,
        worker_factory=factory,
        desktop_burst_max=0,
        phone_burst_max=2,
    )
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [{"id": "payg", "keys": [key_entry("key-payg")], "shared_pool": True}],
        pool,
    )
    payg = {"Authorization": "Bearer key-payg"}

    default_phone = tc.post("/v1/sessions", headers=payg, json={"kind": "phone"})
    assert default_phone.status_code == 503, default_phone.text
    assert default_phone.json()["detail"]["error"] == "no free phone workers"

    for seat_id in ("phone-cloud1", "phone1"):
        pinned = tc.post(
            "/v1/sessions",
            headers=payg,
            json={"kind": "phone", "seat_id": seat_id},
        )
        assert pinned.status_code == 404, pinned.text
        assert pinned.json()["detail"]["code"] == "seat_not_found"

    assert factory.spawned == []
    assert pool.get_seat("phone-cloud1").state == "free"  # type: ignore[union-attr]
    assert pool.get_seat("phone1").state == "free"  # type: ignore[union-attr]


# --- layered max_concurrent_leases ------------------------------------------


def test_effective_max_concurrent_leases_precedence(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", raising=False)

    def _tenant(**kw) -> Tenant:
        return Tenant(
            id="t",
            keys=(),
            seat_ids=frozenset(),
            **kw,
        )

    explicit = _tenant(max_concurrent_leases=3, plan="pro")
    plan_only = _tenant(plan="pro")
    unknown_plan = _tenant(plan="custom")
    no_plan = _tenant()

    # Explicit > plan.
    assert effective_max_concurrent_leases(explicit) == 3
    # Plan resolution.
    assert effective_max_concurrent_leases(plan_only) == 2
    # No plan → env unset → unlimited.
    assert effective_max_concurrent_leases(unknown_plan) is None
    assert effective_max_concurrent_leases(no_plan) is None

    # Plan > env default.
    monkeypatch.setenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", "4")
    assert effective_max_concurrent_leases(plan_only) == 2
    assert effective_max_concurrent_leases(unknown_plan) == 4
    assert effective_max_concurrent_leases(no_plan) == 4
    assert effective_max_concurrent_leases(explicit) == 3  # explicit > env

    # 0 / negative / non-int / empty env = unlimited.
    for bad in ("0", "-2", "abc", ""):
        monkeypatch.setenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", bad)
        assert effective_max_concurrent_leases(no_plan) is None


def test_authenticate_key_resolves_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", raising=False)
    path = _write_tenants(
        tmp_path,
        [
            {
                "id": "inherited_plan",
                "keys": [key_entry("key-1")],
                "seat_ids": ["desk1"],
                "plan": "starter",
            },
            {
                "id": "explicit",
                "keys": [key_entry("key-2")],
                "seat_ids": ["desk2"],
                "plan": "pro",
                "max_concurrent_leases": 5,
            },
            {
                "id": "env_only",
                "keys": [key_entry("key-3")],
                "shared_pool": True,
            },
        ],
    )
    reg = TenantRegistry.from_path(path)

    ctx1 = reg.authenticate_key("key-1")
    ctx2 = reg.authenticate_key("key-2")
    ctx3 = reg.authenticate_key("key-3")
    assert ctx1 is not None and ctx1.max_concurrent_leases == 1  # plan starter
    assert ctx2 is not None and ctx2.max_concurrent_leases == 5  # explicit > plan
    assert ctx3 is not None and ctx3.max_concurrent_leases is None  # unlimited

    monkeypatch.setenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", "7")
    k1 = reg.authenticate_key("key-1")
    k2 = reg.authenticate_key("key-2")
    k3 = reg.authenticate_key("key-3")
    assert k1 is not None and k2 is not None and k3 is not None
    assert k1.max_concurrent_leases == 1  # plan > env
    assert k2.max_concurrent_leases == 5  # explicit > env
    assert k3.max_concurrent_leases == 7  # env default

    # Ops / OSS single-token stay unlimited even when env default is set.
    assert ops_context().max_concurrent_leases is None
    assert oss_context().max_concurrent_leases is None
    assert ops_context().is_ops is True and oss_context().is_ops is True


def test_max_concurrent_leases_parse_and_validation(tmp_path: Path):
    # Absent, null, empty → inherit (None); numeric → explicit.
    path = _write_tenants(
        tmp_path,
        [
            {"id": "a", "keys": [key_entry("k-a")], "seat_ids": ["desk1"]},
            {
                "id": "b",
                "keys": [key_entry("k-b")],
                "seat_ids": ["desk2"],
                "max_concurrent_leases": None,
            },
            {
                "id": "c",
                "keys": [key_entry("k-c")],
                "seat_ids": ["desk3"],
                "max_concurrent_leases": "",
            },
            {
                "id": "d",
                "keys": [key_entry("k-d")],
                "seat_ids": ["desk4"],
                "max_concurrent_leases": 4,
            },
        ],
    )
    reg = TenantRegistry.from_path(path)
    assert reg.get("a").max_concurrent_leases is None  # type: ignore[union-attr]
    assert reg.get("b").max_concurrent_leases is None  # type: ignore[union-attr]
    assert reg.get("c").max_concurrent_leases is None  # type: ignore[union-attr]
    assert reg.get("d").max_concurrent_leases == 4  # type: ignore[union-attr]

    for bad in (0, -1, "abc"):
        bad_path = tmp_path / f"bad-{bad}.json"
        bad_path.write_text(
            json.dumps(
                {
                    "tenants": [
                        {
                            "id": "x",
                            "keys": [key_entry("k-x")],
                            "seat_ids": ["desk1"],
                            "max_concurrent_leases": bad,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="max_concurrent_leases"):
            TenantRegistry.from_path(bad_path)


@pytest.fixture
def payg_plan_capped_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Shared-pool tenant with plan starter (cap 1), no explicit field."""
    monkeypatch.delenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", raising=False)
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=FakeWorkerFactory(),
        desktop_burst_max=1,
    )
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [
            {
                "id": "payg",
                "keys": [key_entry("key-payg")],
                "shared_pool": True,
                "plan": "starter",
            }
        ],
        pool,
    )
    return tc, pool


def test_layered_cap_enforced_counts_leased_and_parked(payg_plan_capped_client):
    tc, pool = payg_plan_capped_client
    payg = {"Authorization": "Bearer key-payg"}

    first = tc.post("/v1/sessions", headers=payg, json={"job_id": "j1"})
    assert first.status_code == 200, first.text
    sid = first.json()["session_id"]

    second = tc.post("/v1/sessions", headers=payg, json={"job_id": "j2"})
    assert second.status_code == 429, second.text
    assert second.json()["detail"]["code"] == "tenant_lease_cap"
    assert second.json()["detail"]["max_concurrent_leases"] == 1

    # Parked still holds the cap.
    assert tc.delete(f"/v1/sessions/{sid}", headers=payg).status_code == 200
    third = tc.post("/v1/sessions", headers=payg, json={"job_id": "j3"})
    assert third.status_code == 429

    # Reattach same job does not 429.
    reattach = tc.post("/v1/sessions", headers=payg, json={"job_id": "j1"})
    assert reattach.status_code == 200, reattach.text
    assert reattach.json()["session_id"] == sid
    assert pool.tenant_held_count("payg") == 1


@pytest.fixture
def payg_explicit_override_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Shared-pool tenant: explicit max_concurrent_leases=2 overrides plan starter (1)."""
    monkeypatch.delenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", raising=False)
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=FakeWorkerFactory(),
        desktop_burst_max=2,
    )
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [
            {
                "id": "payg",
                "keys": [key_entry("key-payg")],
                "shared_pool": True,
                "plan": "starter",
                "max_concurrent_leases": 2,
            }
        ],
        pool,
    )
    return tc, pool


def test_explicit_concurrency_overrides_plan(payg_explicit_override_client):
    tc, pool = payg_explicit_override_client
    payg = {"Authorization": "Bearer key-payg"}
    first = tc.post("/v1/sessions", headers=payg, json={"job_id": "j1"})
    second = tc.post("/v1/sessions", headers=payg, json={"job_id": "j2"})
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    seats = {first.json()["seat_id"], second.json()["seat_id"]}
    assert len(seats) == 2
    assert all(s.startswith("desk-burst-") for s in seats)
    assert pool.tenant_held_count("payg") == 2

    third = tc.post("/v1/sessions", headers=payg, json={"job_id": "j3"})
    assert third.status_code == 429
    assert third.json()["detail"]["max_concurrent_leases"] == 2


# --- self-host / ops unchanged ----------------------------------------------


def test_ops_and_oss_contexts_unrestricted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", "2")
    seats = [{"id": "desk1"}, {"id": "desk2"}]
    for ctx in (ops_context(), oss_context()):
        assert ctx.allowed_seat_ids() is None
        assert ctx.may_use_seat("any") is True
        assert len(filter_seats(ctx, seats)) == 2
        assert ctx.max_concurrent_leases is None
        assert ctx.parked_ttl_sec is None  # inherit global PARKED_TTL_SEC


# --- per-tenant parked TTL (Phase 3) ----------------------------------------


def test_parked_ttl_parse_validation_and_round_trip(tmp_path: Path):
    path = _write_tenants(
        tmp_path,
        [
            {"id": "absent", "keys": [key_entry("k-a")], "seat_ids": ["desk1"]},
            {
                "id": "null",
                "keys": [key_entry("k-b")],
                "seat_ids": ["desk2"],
                "parked_ttl_sec": None,
            },
            {
                "id": "empty",
                "keys": [key_entry("k-c")],
                "seat_ids": ["desk3"],
                "parked_ttl_sec": "",
            },
            {
                "id": "explicit",
                "keys": [key_entry("k-d")],
                "seat_ids": ["desk4"],
                "parked_ttl_sec": 300,
            },
        ],
    )
    reg = TenantRegistry.from_path(path)
    assert reg.get("absent").parked_ttl_sec is None  # type: ignore[union-attr]
    assert reg.get("null").parked_ttl_sec is None  # type: ignore[union-attr]
    assert reg.get("empty").parked_ttl_sec is None  # type: ignore[union-attr]
    assert reg.get("explicit").parked_ttl_sec == 300  # type: ignore[union-attr]

    for bad in (29, 0, -1, "abc"):
        bad_path = tmp_path / f"bad-parked-{bad}.json"
        bad_path.write_text(
            json.dumps(
                {
                    "tenants": [
                        {
                            "id": "x",
                            "keys": [key_entry("k-x")],
                            "seat_ids": ["desk1"],
                            "parked_ttl_sec": bad,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="parked_ttl_sec"):
            TenantRegistry.from_path(bad_path)

    # Upsert round-trip: written when set, omitted when None.
    empty_path = tmp_path / "upsert-parked.json"
    empty_path.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    reg2 = TenantRegistry.from_path(empty_path)
    reg2.upsert_tenant(
        Tenant(
            id="with_ttl",
            keys=(tenant_key("k-1"),),
            seat_ids=frozenset({"desk1"}),
            parked_ttl_sec=300,
        )
    )
    reg2.upsert_tenant(
        Tenant(
            id="no_ttl",
            keys=(tenant_key("k-2"),),
            seat_ids=frozenset({"desk2"}),
        )
    )
    disk = json.loads(empty_path.read_text(encoding="utf-8"))
    rows = {r["id"]: r for r in disk["tenants"]}
    assert rows["with_ttl"]["parked_ttl_sec"] == 300
    assert "parked_ttl_sec" not in rows["no_ttl"]
    reg2.reload()
    assert reg2.get("with_ttl").parked_ttl_sec == 300  # type: ignore[union-attr]
    assert reg2.get("no_ttl").parked_ttl_sec is None  # type: ignore[union-attr]


def test_effective_parked_ttl_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from plans import PLANS, PlanSpec

    monkeypatch.setitem(
        PLANS,
        "parked_plan",
        PlanSpec(
            id="parked_plan",
            max_concurrent_leases=1,
            parked_ttl_sec=600,
        ),
    )

    def _tenant(**kw) -> Tenant:
        return Tenant(
            id="t",
            keys=(),
            seat_ids=frozenset(),
            **kw,
        )

    explicit = _tenant(parked_ttl_sec=300, plan="parked_plan")
    plan_only = _tenant(plan="parked_plan")
    default_plan = _tenant(plan="starter")
    unknown_plan = _tenant(plan="custom")
    no_plan = _tenant()

    assert effective_parked_ttl_sec(explicit) == 300  # explicit > plan
    assert effective_parked_ttl_sec(plan_only) == 600  # plan default
    assert effective_parked_ttl_sec(default_plan) is None  # inherit global
    assert effective_parked_ttl_sec(unknown_plan) is None
    assert effective_parked_ttl_sec(no_plan) is None

    path = _write_tenants(
        tmp_path,
        [
            {
                "id": "plan_only",
                "keys": [key_entry("k-1")],
                "seat_ids": ["desk1"],
                "plan": "parked_plan",
            },
            {
                "id": "override",
                "keys": [key_entry("k-2")],
                "seat_ids": ["desk2"],
                "plan": "parked_plan",
                "parked_ttl_sec": 300,
            },
            {
                "id": "inherit",
                "keys": [key_entry("k-3")],
                "shared_pool": True,
            },
        ],
    )
    reg = TenantRegistry.from_path(path)
    assert reg.authenticate_key("k-1").parked_ttl_sec == 600  # type: ignore[union-attr]
    assert reg.authenticate_key("k-2").parked_ttl_sec == 300  # type: ignore[union-attr]
    assert reg.authenticate_key("k-3").parked_ttl_sec is None  # type: ignore[union-attr]


def test_parked_ttl_api_lease_slot_and_reattach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=FakeWorkerFactory(),
        desktop_burst_max=2,
    )
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [
            {
                "id": "payg",
                "keys": [key_entry("key-payg")],
                "shared_pool": True,
                "parked_ttl_sec": 300,
            },
            {
                "id": "plain",
                "keys": [key_entry("key-plain")],
                "seat_ids": ["desk2"],
            },
        ],
        pool,
    )
    payg = {"Authorization": "Bearer key-payg"}
    plain = {"Authorization": "Bearer key-plain"}
    ops = {"Authorization": "Bearer ops-token"}

    first = tc.post("/v1/sessions", headers=payg, json={"job_id": "j1"})
    assert first.status_code == 200, first.text
    sid = first.json()["session_id"]
    seat_id = first.json()["seat_id"]
    slot = pool.get_seat(seat_id)
    assert slot is not None and slot.parked_ttl_sec == 300
    assert pool.parked_ttl_for(slot) == 300

    # Park then reattach same job: slot keeps the tenant TTL.
    assert tc.delete(f"/v1/sessions/{sid}", headers=payg).status_code == 200
    reattach = tc.post("/v1/sessions", headers=payg, json={"job_id": "j1"})
    assert reattach.status_code == 200, reattach.text
    assert reattach.json()["seat_id"] == seat_id
    assert reattach.json()["session_id"] == sid
    slot = pool.get_seat(seat_id)
    assert slot is not None and slot.parked_ttl_sec == 300
    assert tc.delete(f"/v1/sessions/{sid}?recycle=true", headers=payg).status_code == 200

    # Ops reattach of the same job must preserve the tenant's stored TTL.
    second = tc.post("/v1/sessions", headers=payg, json={"job_id": "j1"})
    assert second.status_code == 200, second.text
    second_sid = second.json()["session_id"]
    second_seat = second.json()["seat_id"]
    assert tc.delete(f"/v1/sessions/{second_sid}", headers=payg).status_code == 200
    ops_reattach = tc.post("/v1/sessions", headers=ops, json={"job_id": "j1"})
    assert ops_reattach.status_code == 200, ops_reattach.text
    assert ops_reattach.json()["seat_id"] == second_seat
    assert ops_reattach.json()["session_id"] == second_sid
    slot = pool.get_seat(second_seat)
    assert slot is not None and slot.parked_ttl_sec == 300
    assert pool.parked_ttl_for(slot) == 300
    assert tc.delete(
        f"/v1/sessions/{second_sid}?recycle=true", headers=ops
    ).status_code == 200

    # Tenant without the field inherits the pool default (slot has None).
    other = tc.post("/v1/sessions", headers=plain, json={"job_id": "j2"})
    assert other.status_code == 200, other.text
    other_sid = other.json()["session_id"]
    other_slot = pool.get_seat(other.json()["seat_id"])
    assert other_slot is not None and other_slot.parked_ttl_sec is None
    assert pool.parked_ttl_for(other_slot) == 1800
    assert tc.delete(f"/v1/sessions/{other_sid}?recycle=true", headers=plain).status_code == 200

    # Ops lease: no tenant → global default.
    ops_lease = tc.post("/v1/sessions", headers=ops, json={"job_id": "j-ops"})
    assert ops_lease.status_code == 200, ops_lease.text
    ops_slot = pool.get_seat(ops_lease.json()["seat_id"])
    assert ops_slot is not None and ops_slot.parked_ttl_sec is None
    assert pool.parked_ttl_for(ops_slot) == 1800


def test_parked_ttl_tenant_reattach_updates_and_clears():
    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    first = pool.lease(
        kind="desktop", job_id="j-ttl", tenant_id="t1", parked_ttl_sec=600
    )
    assert first is not None
    sid, seat_id = first.session_id, first.seat_id
    pool.release(sid)
    slot = pool.get_seat(seat_id)
    assert slot is not None and slot.parked_ttl_sec == 600

    # Same tenant reattaching after the resolved TTL changed → updates the slot.
    again = pool.lease(
        kind="desktop", job_id="j-ttl", tenant_id="t1", parked_ttl_sec=300
    )
    assert again is not None and again.session_id == sid
    slot = pool.get_seat(seat_id)
    assert slot is not None and slot.parked_ttl_sec == 300
    pool.release(sid)

    # Tenant TTL removed (None) → slot falls back to the global default.
    cleared = pool.lease(
        kind="desktop", job_id="j-ttl", tenant_id="t1", parked_ttl_sec=None
    )
    assert cleared is not None and cleared.session_id == sid
    slot = pool.get_seat(seat_id)
    assert slot is not None and slot.parked_ttl_sec is None
    assert pool.parked_ttl_for(slot) == 1800


def test_burst_lease_stores_parked_ttl():
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=FakeWorkerFactory(),
        desktop_burst_max=1,
        phone_burst_max=0,
    )
    assert pool.lease(kind="desktop", tenant_id="payg", parked_ttl_sec=300) is not None
    assert pool.lease(kind="desktop", tenant_id="payg", parked_ttl_sec=300) is not None
    burst = pool.lease(kind="desktop", tenant_id="payg", parked_ttl_sec=300)
    assert burst is not None and burst.seat_id.startswith("desk-burst-")
    slot = pool.get_seat(burst.seat_id)
    assert slot is not None and slot.parked_ttl_sec == 300
    assert pool.parked_ttl_for(slot) == 300


def test_sweep_uses_per_slot_parked_ttl_and_grace_boundary():
    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    grace = pool.lease(kind="desktop", tenant_id="t300", parked_ttl_sec=300)
    default = pool.lease(kind="desktop", tenant_id="tdefault")
    assert grace is not None and default is not None
    assert pool.release(grace.session_id) is not None
    assert pool.release(default.session_id) is not None
    grace_slot = pool.get_seat(grace.seat_id)
    default_slot = pool.get_seat(default.seat_id)
    assert grace_slot is not None and default_slot is not None

    now = datetime.now(timezone.utc)
    # Both parked just before the 300 s grace boundary: neither recycles.
    grace_slot.parked_at = now - timedelta(seconds=299)
    default_slot.parked_at = now - timedelta(seconds=299)
    assert pool.sweep_expired() == []
    assert pool.get_seat(grace.seat_id).state == "parked"  # type: ignore[union-attr]

    # Past 300 s: the tenant-300 slot recycles; the default (1800 s) stays parked.
    grace_slot.parked_at = now - timedelta(seconds=301)
    assert pool.sweep_expired() == [grace_slot.base_url]
    assert pool.get_seat(grace.seat_id).state == "free"  # type: ignore[union-attr]
    assert pool.get_seat(grace.seat_id).parked_ttl_sec is None  # type: ignore[union-attr]
    assert pool.get_seat(default.seat_id).state == "parked"  # type: ignore[union-attr]

    # Default slot still parked right after 300 s (no parked-idle recycle);
    # it recycles only after the global 1800 s TTL.
    default_slot.parked_at = now - timedelta(seconds=1801)
    assert pool.sweep_expired() == [default_slot.base_url]


def test_parked_ttl_min_clamp_30():
    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    short = pool.lease(kind="desktop", parked_ttl_sec=5)
    normal = pool.lease(kind="desktop")
    assert short is not None and normal is not None
    short_slot = pool.get_seat(short.seat_id)
    normal_slot = pool.get_seat(normal.seat_id)
    assert short_slot is not None and normal_slot is not None
    assert short_slot.parked_ttl_sec == 5  # stored as given
    assert pool.parked_ttl_for(short_slot) == 30  # clamped min 30
    assert pool.parked_ttl_for(normal_slot) == 1800  # global default
    assert pool.release(short.session_id) is not None

    now = datetime.now(timezone.utc)
    short_slot.parked_at = now - timedelta(seconds=29)
    assert pool.sweep_expired() == []
    short_slot.parked_at = now - timedelta(seconds=31)
    assert pool.sweep_expired() == [short_slot.base_url]


def test_plans_catalog_get_plan():
    from plans import get_plan

    assert get_plan("starter").max_concurrent_leases == 1
    assert get_plan("PRO").id == "pro"
    with pytest.raises(ValueError):
        get_plan("unknown-plan")
