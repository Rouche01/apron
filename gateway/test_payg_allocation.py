"""PR A pay-as-you-go allocation: shared_pool entitlement, burst attribution, layered concurrency."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")
os.environ.setdefault(
    "RECORDING_DIR", str(_GATEWAY_DIR / ".pytest_recordings_payg")
)

from fastapi.testclient import TestClient  # noqa: E402

from inventory import WorkerSpec  # noqa: E402
from pool import SessionPool  # noqa: E402
from recording import RecordingStore  # noqa: E402
from tenancy import (  # noqa: E402
    Tenant,
    TenantRegistry,
    effective_max_concurrent_leases,
    filter_seats,
    ops_context,
    oss_context,
)
from usage import UsageLedger  # noqa: E402
from workers.base import SpawnedWorker  # noqa: E402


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
    monkeypatch.setattr(app_mod, "tenants", reg)
    monkeypatch.setattr(app_mod, "API_TOKEN", "ops-token")
    monkeypatch.setattr(
        app_mod, "recordings", RecordingStore(tmp_path / "rec", ttl_sec=3600)
    )
    monkeypatch.setattr(app_mod, "pool", pool)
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
            {"id": "payg", "api_keys": ["key-payg"], "shared_pool": True},
            {"id": "acme", "api_keys": ["key-acme"], "seat_ids": ["desk1"]},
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
            api_keys=frozenset({"key-payg"}),
            seat_ids=frozenset(),
            shared_pool=True,
        )
    )
    reg2.upsert_tenant(
        Tenant(
            id="acme",
            api_keys=frozenset({"key-acme"}),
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
                "api_keys": ["key-payg"],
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
                api_keys=frozenset({"key-payg"}),
                seat_ids=frozenset({"desk1"}),
                shared_pool=True,
            )
        )


def test_shared_pool_tenant_leases_any_free_seat(tmp_path: Path):
    path = _write_tenants(
        tmp_path,
        [
            {"id": "payg", "api_keys": ["key-payg"], "shared_pool": True},
            {"id": "acme", "api_keys": ["key-acme"], "seat_ids": ["desk1"]},
        ],
    )
    reg = TenantRegistry.from_path(path)
    payg = reg.authenticate_key("key-payg")
    acme = reg.authenticate_key("key-acme")
    assert payg is not None and acme is not None

    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    a = pool.lease(
        kind="desktop",
        allowed_seat_ids=payg.allowed_seat_ids(),
        tenant_id=payg.id,
    )
    b = pool.lease(
        kind="desktop",
        allowed_seat_ids=payg.allowed_seat_ids(),
        tenant_id=payg.id,
    )
    assert a is not None and b is not None
    assert {a.seat_id, b.seat_id} == {"desk1", "desk2"}
    assert pool.session_tenant(a.session_id) == "payg"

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
        desktop_burst_max=1,
        phone_burst_max=0,
        usage_sink=ledger.record,
    )
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [
            {"id": "payg", "api_keys": ["key-payg"], "shared_pool": True},
            {"id": "acme", "api_keys": ["key-acme"], "seat_ids": ["desk1"]},
        ],
        pool,
    )
    import app as app_mod

    monkeypatch.setattr(app_mod, "usage_ledger", ledger)
    payg = {"Authorization": "Bearer key-payg"}

    reserved = tc.post("/v1/sessions", headers=payg, json={"job_id": "j1"})
    assert reserved.status_code == 200, reserved.text
    reserved2 = tc.post("/v1/sessions", headers=payg, json={"job_id": "j2"})
    assert reserved2.status_code == 200, reserved2.text
    burst = tc.post("/v1/sessions", headers=payg, json={"job_id": "j3"})
    assert burst.status_code == 200, burst.text
    burst_sid = burst.json()["session_id"]
    burst_seat = burst.json()["seat_id"]
    assert burst_seat.startswith("desk-burst-")

    lease_events = [e for e in ledger.load() if e.event == "lease"]
    assert len(lease_events) == 3
    assert all(e.tenant_id == "payg" for e in lease_events)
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


def test_shared_pool_api_lists_and_leases_any_seat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [
            {"id": "payg", "api_keys": ["key-payg"], "shared_pool": True},
            {"id": "acme", "api_keys": ["key-acme"], "seat_ids": ["desk1"]},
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

    # Allowlist tenant claims desk1; shared-pool tenant then claims desk2.
    a = tc.post("/v1/sessions", headers=acme, json={"job_id": "j-acme"})
    assert a.status_code == 200, a.text
    assert a.json()["seat_id"] == "desk1"
    p = tc.post("/v1/sessions", headers=payg, json={"job_id": "j-payg"})
    assert p.status_code == 200, p.text
    assert p.json()["seat_id"] == "desk2"

    # Cross-tenant session ids stay 404 (auth remains tenant-scoped).
    a_sid = a.json()["session_id"]
    assert tc.get(f"/v1/sessions/{a_sid}/screenshot", headers=payg).status_code == 404

    # Ops unchanged.
    ops = {"Authorization": "Bearer ops-token"}
    assert {s["id"] for s in tc.get("/v1/seats", headers=ops).json()["seats"]} == {
        "desk1",
        "desk2",
    }


# --- layered max_concurrent_leases ------------------------------------------


def test_effective_max_concurrent_leases_precedence(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", raising=False)

    def _tenant(**kw) -> Tenant:
        return Tenant(
            id="t",
            api_keys=frozenset(),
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
                "api_keys": ["key-1"],
                "seat_ids": ["desk1"],
                "plan": "starter",
            },
            {
                "id": "explicit",
                "api_keys": ["key-2"],
                "seat_ids": ["desk2"],
                "plan": "pro",
                "max_concurrent_leases": 5,
            },
            {
                "id": "env_only",
                "api_keys": ["key-3"],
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
    assert reg.authenticate_key("key-1").max_concurrent_leases == 1  # plan > env
    assert reg.authenticate_key("key-2").max_concurrent_leases == 5  # explicit > env
    assert reg.authenticate_key("key-3").max_concurrent_leases == 7  # env default

    # Ops / OSS single-token stay unlimited even when env default is set.
    assert ops_context().max_concurrent_leases is None
    assert oss_context().max_concurrent_leases is None
    assert ops_context().is_ops is True and oss_context().is_ops is True


def test_max_concurrent_leases_parse_and_validation(tmp_path: Path):
    # Absent, null, empty → inherit (None); numeric → explicit.
    path = _write_tenants(
        tmp_path,
        [
            {"id": "a", "api_keys": ["k-a"], "seat_ids": ["desk1"]},
            {
                "id": "b",
                "api_keys": ["k-b"],
                "seat_ids": ["desk2"],
                "max_concurrent_leases": None,
            },
            {
                "id": "c",
                "api_keys": ["k-c"],
                "seat_ids": ["desk3"],
                "max_concurrent_leases": "",
            },
            {
                "id": "d",
                "api_keys": ["k-d"],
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
                            "api_keys": ["k-x"],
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
    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [
            {
                "id": "payg",
                "api_keys": ["key-payg"],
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
    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [
            {
                "id": "payg",
                "api_keys": ["key-payg"],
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
    assert {first.json()["seat_id"], second.json()["seat_id"]} == {"desk1", "desk2"}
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
