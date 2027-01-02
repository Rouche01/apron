"""Prepaid wallet API + lease enforcement tests (payg-wallet-billing.md Phase 5, item 3)."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

from fastapi.testclient import TestClient  # noqa: E402
from key_helpers import tenant_row  # noqa: E402

import runtime  # noqa: E402
from inventory import WorkerSpec  # noqa: E402
from pool import SessionPool  # noqa: E402
from recording import RecordingStore  # noqa: E402
from tenancy import TenantRegistry  # noqa: E402
from usage import UsageLedger  # noqa: E402
from wallet import (  # noqa: E402
    MICRO_PER_USD,
    WalletEvent,
    WalletLedger,
    charge_idempotency_key,
    topup_idempotency_key,
    usd_to_micro_usd,
)
from wallet_rating import WalletRates  # noqa: E402
from workers.base import LiveBurstWorker, SpawnedWorker  # noqa: E402

T0 = datetime(2024, 1, 15, 12, 0, 0, tzinfo=timezone.utc)

PAYG = tenant_row("payg", "key-payg", shared_pool=True)
ACME = tenant_row("acme", "key-acme", seat_ids=["desk1"])

PAYG_AUTH = {"Authorization": "Bearer key-payg"}
ACME_AUTH = {"Authorization": "Bearer key-acme"}
OPS_AUTH = {"Authorization": "Bearer ops-token"}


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
    """Shared-pool PAYG tenants claim factory-spawned seats only."""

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


def _pool() -> SessionPool:
    return SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=FakeWorkerFactory(),
        desktop_burst_max=2,
    )


def _rates(*, low_balance: str = "1.00", reserve: str = "0") -> WalletRates:
    return WalletRates(
        desktop_usd_per_hour=Decimal("3.60"),
        phone_usd_per_hour=Decimal("0.36"),
        storage_usd_per_gb_month=Decimal("0"),
        low_balance_usd=Decimal(low_balance),
        min_lease_reserve_usd=Decimal(reserve),
        charge_interval_sec=60,
    )


def _write_tenants(tmp_path: Path, rows: list[dict]) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": rows}), encoding="utf-8")
    return path


def _patch_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict],
    pool: SessionPool,
    *,
    wallet: WalletLedger | None = None,
    rates: WalletRates | None = None,
):
    import app as app_mod
    import tenancy as tenancy_mod

    path = _write_tenants(tmp_path, rows)
    reg = tenancy_mod.TenantRegistry.from_path(path)
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    monkeypatch.setattr(runtime, "PUBLIC_BASE", "https://gw.example.test")
    monkeypatch.setattr(
        runtime, "recordings", RecordingStore(tmp_path / "rec", ttl_sec=3600)
    )
    monkeypatch.setattr(runtime, "pool", pool)
    monkeypatch.setattr(runtime, "wallet", wallet)
    monkeypatch.setattr(runtime, "wallet_rates", rates)
    monkeypatch.setattr(runtime, "usage_ledger", UsageLedger(tmp_path / "usage"))
    monkeypatch.setattr(pool, "proxy_get", lambda *a, **k: (200, {"image": "YQ=="}))
    monkeypatch.setattr(pool, "proxy_post", lambda *a, **k: (200, {"ok": True}))
    monkeypatch.setattr(
        pool,
        "worker_post",
        lambda url, path, body=None, *, timeout=None: (200, {"ok": True}),
    )
    return TestClient(app_mod.app), reg


def _topup(
    ledger: WalletLedger,
    tenant: str,
    *,
    usd: str = "10.00",
    session_id: str = "cs_1",
    ts: datetime = T0,
) -> None:
    assert ledger.append(
        WalletEvent(
            ts=ts,
            kind="topup",
            tenant_id=tenant,
            amount_micro_usd=usd_to_micro_usd(usd),
            idempotency_key=topup_idempotency_key(session_id),
            stripe_session_id=session_id,
        )
    )


def _charge(
    ledger: WalletLedger,
    tenant: str,
    *,
    usd: str = "-1.00",
    ts: datetime = T0 + timedelta(minutes=1),
    key: str | None = None,
) -> None:
    micro = usd_to_micro_usd(usd)
    assert ledger.append(
        WalletEvent(
            ts=ts,
            kind="charge",
            tenant_id=tenant,
            amount_micro_usd=micro,
            idempotency_key=key or charge_idempotency_key(tenant, ts),
            period_start=ts - timedelta(seconds=60),
            period_end=ts,
            billable_active_sec=60.0,
            breakdown={"active_desktop": -micro},
        )
    )


# --- GET /v1/wallet --------------------------------------------------------


def test_wallet_disabled_returns_404_wallet_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path, monkeypatch, [PAYG], pool, wallet=None, rates=None
    )
    r = tc.get("/v1/wallet", headers=PAYG_AUTH)
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == {
        "ok": False,
        "error": "wallet disabled",
        "code": "wallet_disabled",
    }
    ops = tc.get("/v1/wallet", headers=OPS_AUTH)
    assert ops.status_code == 404
    assert ops.json()["detail"]["code"] == "wallet_disabled"


def test_wallet_tenant_shape_low_balance_flag_cursor_recent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="5.00", session_id="cs_1", ts=T0)
    charge_ts = T0 + timedelta(minutes=1)
    _charge(wallet, "payg", usd="-1.00", ts=charge_ts)
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG, ACME],
        pool,
        wallet=wallet,
        rates=_rates(low_balance="1.00"),
    )

    r = tc.get("/v1/wallet", headers=PAYG_AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tenant_id"] == "payg"
    assert body["balance_micro_usd"] == 4 * MICRO_PER_USD
    assert body["balance_cents"] == 400
    assert body["balance_usd"] == "4.000000"
    assert body["low_balance"] is False
    assert body["low_balance_threshold_usd"] == "1.000000"
    assert body["cursor"] == "2024-01-15T12:01:00Z"
    assert [row["kind"] for row in body["recent"]] == ["topup", "charge"]
    assert body["recent"][0]["tenant_id"] == "payg"
    assert body["recent"][0]["amount_micro_usd"] == 5 * MICRO_PER_USD
    assert body["recent"][1]["amount_micro_usd"] == -1 * MICRO_PER_USD
    assert body["recent"][1]["period_end"] == "2024-01-15T12:01:00Z"

    # recent_limit caps the rows (newest last) and validates 1..200.
    limited = tc.get("/v1/wallet?recent_limit=1", headers=PAYG_AUTH)
    assert limited.status_code == 200
    assert [row["kind"] for row in limited.json()["recent"]] == ["charge"]
    assert tc.get("/v1/wallet?recent_limit=0", headers=PAYG_AUTH).status_code == 422
    assert tc.get("/v1/wallet?recent_limit=201", headers=PAYG_AUTH).status_code == 422

    # Zero balance (below 1.00) → low_balance true + warning logged.
    with caplog.at_level(logging.WARNING, logger="computer.gateway.wallet"):
        acme = tc.get("/v1/wallet", headers=ACME_AUTH)
    assert acme.status_code == 200, acme.text
    acme_body = acme.json()
    assert acme_body["tenant_id"] == "acme"
    assert acme_body["balance_micro_usd"] == 0
    assert acme_body["balance_cents"] == 0
    assert acme_body["balance_usd"] == "0.000000"
    assert acme_body["low_balance"] is True
    assert acme_body["cursor"] is None
    assert acme_body["recent"] == []
    assert "wallet low balance tenant=acme" in caplog.text


def test_wallet_low_balance_uses_configured_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="4.00", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG],
        pool,
        wallet=wallet,
        rates=_rates(low_balance="5.00"),
    )
    r = tc.get("/v1/wallet", headers=PAYG_AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["balance_micro_usd"] == 4 * MICRO_PER_USD
    assert body["low_balance"] is True
    assert body["low_balance_threshold_usd"] == "5.000000"


def test_wallet_tenant_isolation_and_ops_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="5.00", session_id="cs_1")
    _charge(wallet, "payg", usd="-1.00")
    _topup(wallet, "acme", usd="1.00", session_id="cs_2")
    _charge(wallet, "acme", usd="-0.50")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG, ACME],
        pool,
        wallet=wallet,
        rates=_rates(low_balance="1.00"),
    )

    # Tenant asking for another tenant → 404; own id explicitly is allowed.
    cross = tc.get("/v1/wallet?tenant_id=acme", headers=PAYG_AUTH)
    assert cross.status_code == 404
    own = tc.get("/v1/wallet?tenant_id=payg", headers=PAYG_AUTH)
    assert own.status_code == 200
    assert own.json()["tenant_id"] == "payg"

    # Ops filtering to one tenant gets the wallet shape.
    filtered = tc.get("/v1/wallet?tenant_id=payg", headers=OPS_AUTH)
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["tenant_id"] == "payg"
    assert filtered.json()["balance_micro_usd"] == 4 * MICRO_PER_USD
    assert filtered.json()["recent"][-1]["kind"] == "charge"

    # Ops without filter gets the summary list built from ledger balances.
    summary = tc.get("/v1/wallet", headers=OPS_AUTH)
    assert summary.status_code == 200, summary.text
    rows = {row["tenant_id"]: row for row in summary.json()["tenants"]}
    assert set(rows) == {"acme", "payg"}
    assert rows["payg"] == {
        "tenant_id": "payg",
        "balance_micro_usd": 4 * MICRO_PER_USD,
        "balance_cents": 400,
        "balance_usd": "4.000000",
        "low_balance": False,
    }
    assert rows["acme"]["balance_micro_usd"] == 500_000
    assert rows["acme"]["balance_cents"] == 50
    assert rows["acme"]["balance_usd"] == "0.500000"
    assert rows["acme"]["low_balance"] is True


def test_wallet_route_registered_and_requires_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path, monkeypatch, [PAYG], pool, wallet=wallet, rates=_rates()
    )
    paths = tc.get("/openapi.json").json()["paths"]
    assert "/v1/wallet" in paths
    assert paths["/v1/wallet"]["get"]["tags"] == ["wallet"]
    assert tc.get("/v1/wallet").status_code == 401
    assert (
        tc.get("/v1/wallet", headers={"Authorization": "Bearer nope"}).status_code
        == 401
    )


# --- lease enforcement (402 insufficient_balance) ---------------------------


def test_lease_402_insufficient_balance_shape_and_no_seat_claimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG],
        pool,
        wallet=wallet,
        rates=_rates(reserve="0"),
    )
    r = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert r.status_code == 402, r.text
    detail = r.json()["detail"]
    assert detail == {
        "ok": False,
        "error": "insufficient balance",
        "code": "insufficient_balance",
        "balance_micro_usd": 0,
        "balance_usd": "0.000000",
        "reserve_usd": "0.000000",
        "topup_endpoint": "https://gw.example.test/v1/billing/topup",
    }
    # No seat claimed/burned on 402.
    assert pool.tenant_held_count("payg") == 0
    assert pool.free_count() == 2
    assert pool.get_seat("desk1").state == "free"  # type: ignore[union-attr]
    assert pool.get_seat("desk2").state == "free"  # type: ignore[union-attr]


def test_lease_402_below_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="0.50", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG],
        pool,
        wallet=wallet,
        rates=_rates(reserve="1.00"),
    )
    r = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert r.status_code == 402, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "insufficient_balance"
    assert detail["balance_micro_usd"] == 500_000
    assert detail["balance_usd"] == "0.500000"
    assert detail["reserve_usd"] == "1.000000"
    assert pool.tenant_held_count("payg") == 0
    assert pool.free_count() == 2


def test_lease_402_negative_balance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="1.00", session_id="cs_1")
    _charge(wallet, "payg", usd="-1.50")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG],
        pool,
        wallet=wallet,
        rates=_rates(reserve="0"),
    )
    r = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert r.status_code == 402, r.text
    detail = r.json()["detail"]
    assert detail["balance_micro_usd"] == -500_000
    assert detail["balance_usd"] == "-0.500000"
    assert detail["reserve_usd"] == "0.000000"
    assert pool.tenant_held_count("payg") == 0


def test_lease_reserve_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Reserve 0: any positive balance allows a lease.
    wallet = WalletLedger(tmp_path / "wallet_one")
    _topup(wallet, "payg", usd="0.01", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path / "one",
        monkeypatch,
        [PAYG],
        pool,
        wallet=wallet,
        rates=_rates(reserve="0"),
    )
    ok = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert ok.status_code == 200, ok.text
    assert pool.tenant_held_count("payg") == 1

    # Reserve > 0: balance == reserve is sufficient (insufficient is < reserve).
    wallet2 = WalletLedger(tmp_path / "wallet_two")
    _topup(wallet2, "payg", usd="1.00", session_id="cs_2")
    pool2 = _pool()
    tc2, _reg2 = _patch_app(
        tmp_path / "two",
        monkeypatch,
        [PAYG],
        pool2,
        wallet=wallet2,
        rates=_rates(reserve="1.00"),
    )
    exact = tc2.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j2"})
    assert exact.status_code == 200, exact.text
    assert pool2.tenant_held_count("payg") == 1


def test_reattach_parked_seat_exempt_from_wallet_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="2.00", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG],
        pool,
        wallet=wallet,
        rates=_rates(reserve="1.00"),
    )
    first = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert first.status_code == 200, first.text
    sid = first.json()["session_id"]
    parked = tc.delete(f"/v1/sessions/{sid}", headers=PAYG_AUTH)
    assert parked.status_code == 200, parked.text

    # Balance falls below the reserve while the seat is parked.
    _charge(wallet, "payg", usd="-5.00", ts=T0 + timedelta(minutes=2))
    assert wallet.balance_micro_usd("payg") < 0

    reattach = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert reattach.status_code == 200, reattach.text
    assert reattach.json()["session_id"] == sid

    # A different job for a fresh seat is still refused.
    fresh = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j2"})
    assert fresh.status_code == 402, fresh.text
    assert fresh.json()["detail"]["code"] == "insufficient_balance"


def test_non_shared_tenant_without_wallet_activity_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    # Wallet is enabled and has activity for another tenant only.
    _topup(wallet, "payg", usd="5.00", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG, ACME],
        pool,
        wallet=wallet,
        rates=_rates(reserve="5.00"),
    )
    r = tc.post("/v1/sessions", headers=ACME_AUTH, json={"job_id": "j-acme"})
    assert r.status_code == 200, r.text
    assert r.json()["seat_id"] == "desk1"


def test_non_shared_tenant_with_wallet_activity_is_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "acme", usd="0.20", session_id="cs_1")
    _charge(wallet, "acme", usd="-0.30")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG, ACME],
        pool,
        wallet=wallet,
        rates=_rates(reserve="0"),
    )
    r = tc.post("/v1/sessions", headers=ACME_AUTH, json={"job_id": "j-acme"})
    assert r.status_code == 402, r.text
    assert r.json()["detail"]["code"] == "insufficient_balance"
    assert pool.tenant_held_count("acme") == 0


def test_ops_unaffected_when_wallet_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG],
        pool,
        wallet=wallet,
        rates=_rates(reserve="10.00"),
    )
    r = tc.post("/v1/sessions", headers=OPS_AUTH, json={"job_id": "j-ops"})
    assert r.status_code == 200, r.text
    # Ops leases are unattributed (tenant_id None) and never wallet-gated.
    assert pool.free_count() == 1
    assert pool.session_tenant(r.json()["session_id"]) is None


def test_wallet_none_self_host_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path, monkeypatch, [PAYG], pool, wallet=None, rates=None
    )
    r = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert r.status_code == 200, r.text


def test_running_lease_heartbeat_and_park_unaffected_by_negative_balance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="1.50", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG],
        pool,
        wallet=wallet,
        rates=_rates(reserve="1.00"),
    )
    lease = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert lease.status_code == 200, lease.text
    sid = lease.json()["session_id"]

    # Running charges drive the balance negative; the lease keeps running.
    _charge(wallet, "payg", usd="-3.00", ts=T0 + timedelta(minutes=2))
    assert wallet.balance_micro_usd("payg") == -1_500_000

    hb = tc.post(f"/v1/sessions/{sid}/heartbeat", headers=PAYG_AUTH, json={})
    assert hb.status_code == 200, hb.text
    assert hb.json()["session_id"] == sid

    # New leases are blocked while the existing lease can still park.
    blocked = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j2"})
    assert blocked.status_code == 402
    parked = tc.delete(f"/v1/sessions/{sid}", headers=PAYG_AUTH)
    assert parked.status_code == 200, parked.text


def test_reattach_pin_by_seat_id_exempt_from_wallet_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="2.00", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG],
        pool,
        wallet=wallet,
        rates=_rates(reserve="1.00"),
    )
    first = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert first.status_code == 200, first.text
    sid, seat_id = first.json()["session_id"], first.json()["seat_id"]
    assert tc.delete(f"/v1/sessions/{sid}", headers=PAYG_AUTH).status_code == 200

    _charge(wallet, "payg", usd="-5.00", ts=T0 + timedelta(minutes=2))
    assert wallet.balance_micro_usd("payg") < 0

    # Pin the parked seat by id (no job_id): reattach is still exempt.
    pin = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"seat_id": seat_id})
    assert pin.status_code == 200, pin.text
    assert pin.json()["session_id"] == sid


def test_non_shared_tenant_with_topup_only_activity_is_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "acme", usd="0.50", session_id="cs_acme")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path,
        monkeypatch,
        [PAYG, ACME],
        pool,
        wallet=wallet,
        rates=_rates(reserve="1.00"),
    )
    r = tc.post("/v1/sessions", headers=ACME_AUTH, json={"job_id": "j1"})
    assert r.status_code == 402, r.text
    assert r.json()["detail"]["code"] == "insufficient_balance"


def test_ops_wallet_summary_empty_and_unknown_tenant_zero_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path, monkeypatch, [PAYG, ACME], pool, wallet=wallet, rates=_rates()
    )
    summary = tc.get("/v1/wallet", headers=OPS_AUTH)
    assert summary.status_code == 200, summary.text
    assert summary.json() == {"tenants": []}

    zero = tc.get("/v1/wallet?tenant_id=nobody", headers=OPS_AUTH)
    assert zero.status_code == 200, zero.text
    body = zero.json()
    assert body["tenant_id"] == "nobody"
    assert body["balance_micro_usd"] == 0
    assert body["cursor"] is None
    assert body["recent"] == []


def test_oss_wallet_endpoint_returns_ops_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import app as app_mod

    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="5.00", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path, monkeypatch, [PAYG], pool, wallet=wallet, rates=_rates()
    )
    monkeypatch.setattr(runtime, "tenants", None)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    r = tc.get("/v1/wallet", headers=OPS_AUTH)
    assert r.status_code == 200, r.text
    assert r.json()["tenants"][0]["tenant_id"] == "payg"


def test_wallet_route_503_when_ledger_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="5.00", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path, monkeypatch, [PAYG], pool, wallet=wallet, rates=_rates()
    )

    def boom(*_a, **_k):
        raise OSError("disk error")

    monkeypatch.setattr(Path, "read_text", boom)
    r = tc.get("/v1/wallet", headers=PAYG_AUTH)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "wallet_unavailable"


def test_lease_gate_503_when_ledger_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    _topup(wallet, "payg", usd="5.00", session_id="cs_1")
    pool = _pool()
    tc, _reg = _patch_app(
        tmp_path, monkeypatch, [PAYG], pool, wallet=wallet, rates=_rates()
    )

    def boom(*_a, **_k):
        raise OSError("disk error")

    monkeypatch.setattr(Path, "read_text", boom)
    r = tc.post("/v1/sessions", headers=PAYG_AUTH, json={"job_id": "j1"})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "wallet_unavailable"
    assert pool.free_count() == 2
