"""Server-side PAYG tenant provisioning (``POST /v1/admin/tenants``)."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import runtime  # noqa: E402
from billing import (  # noqa: E402
    TOPUP_MAX_CENTS,
    TOPUP_MIN_CENTS,
    StripeAPIError,
)
from provisioning import (  # noqa: E402
    create_payg_tenant,
    generate_api_key,
    provisioning_token_valid,
)
from tenancy import Tenant, TenantRegistry, hash_api_key  # noqa: E402
from usage import UsageLedger  # noqa: E402
from wallet import (  # noqa: E402
    MICRO_PER_USD,
    WalletEvent,
    WalletLedger,
    topup_idempotency_key,
    usd_to_micro_usd,
)
from wallet_rating import WalletRates  # noqa: E402

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

_PROV_TOKEN = "prov-secret-token"


@pytest.fixture
def provisioning_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    monkeypatch.setenv("TENANTS_PATH", str(tenants_path))
    monkeypatch.setenv("PROVISIONING_TOKEN", _PROV_TOKEN)

    import app as app_mod
    import tenancy as tenancy_mod

    reg = tenancy_mod.TenantRegistry.from_path(tenants_path)
    from abuse import RateLimitConfig, SlidingWindowLimiter

    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    monkeypatch.setattr(
        runtime, "rate_limiter", SlidingWindowLimiter(RateLimitConfig())
    )
    return TestClient(app_mod.app), reg, tenants_path


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _billing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_admin")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_admin")
    monkeypatch.setenv(
        "BILLING_SUCCESS_URL", "https://ex.example/wallet?sid={CHECKOUT_SESSION_ID}"
    )
    monkeypatch.setenv("BILLING_CANCEL_URL", "https://ex.example/wallet/cancel")


@pytest.fixture
def service_client(
    provisioning_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Provisioning client plus wallet, rates and usage ledgers for services."""
    tc, reg, tenants_path = provisioning_client
    wallet = WalletLedger(tmp_path / "wallet")
    usage_ledger = UsageLedger(tmp_path / "usage")
    monkeypatch.setattr(runtime, "wallet", wallet)
    monkeypatch.setattr(runtime, "wallet_rates", WalletRates())
    monkeypatch.setattr(runtime, "usage_ledger", usage_ledger)
    return tc, reg, tenants_path, wallet, usage_ledger


def _provision(tc: TestClient, **body: Any) -> dict[str, Any]:
    r = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json=body)
    assert r.status_code == 201, r.text
    data: dict[str, Any] = r.json()
    return data


def _seed_topup(wallet: WalletLedger, tenant_id: str) -> None:
    assert wallet.append(
        WalletEvent(
            ts=datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc),
            kind="topup",
            tenant_id=tenant_id,
            amount_micro_usd=usd_to_micro_usd("25.00"),
            idempotency_key=topup_idempotency_key("cs_seed_1"),
            stripe_session_id="cs_seed_1",
        )
    )


def test_provisioning_404_when_token_unset(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, tenants_path = provisioning_client
    monkeypatch.delenv("PROVISIONING_TOKEN", raising=False)
    r = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    assert r.status_code == 404
    assert tc.post("/v1/admin/tenants", json={}).status_code == 404
    assert reg.tenant_ids() == []
    assert json.loads(tenants_path.read_text(encoding="utf-8")) == {"tenants": []}


def test_provisioning_404_when_tenancy_off(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, _reg, _path = provisioning_client
    monkeypatch.setattr(runtime, "tenants", None)
    r = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    assert r.status_code == 404


def test_provisioning_401_rejects_missing_wrong_ops_and_tenant_keys(
    provisioning_client,
):
    tc, reg, _path = provisioning_client
    reg.upsert_tenant(
        Tenant(
            id="acme",
            api_keys=frozenset({"key-acme"}),
            seat_ids=frozenset({"desk1"}),
        )
    )
    for headers in (
        {},
        _auth("wrong-token"),
        _auth("ops-token"),
        _auth("key-acme"),
    ):
        r = tc.post("/v1/admin/tenants", headers=headers, json={})
        assert r.status_code == 401, headers
    assert reg.tenant_ids() == ["acme"]


def test_provisioning_creates_payg_tenant_and_returns_key_once(
    provisioning_client, caplog: pytest.LogCaptureFixture
):
    tc, reg, tenants_path = provisioning_client
    body = {
        "email": "buyer@example.com",
        "plan": "pro",
        "max_concurrent_leases": 3,
        "max_lease_ttl_sec": 600,
        "parked_ttl_sec": 300,
        "max_recording_bytes": 1000,
    }
    with caplog.at_level(
        logging.INFO, logger="computer.gateway.provisioning"
    ):
        r = tc.post(
            "/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json=body
        )
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "no-store"

    data = r.json()
    tid = data["tenant_id"]
    api_key = data["api_key"]
    assert tid.startswith("t_") and len(tid) == 14
    assert api_key.startswith("cwa_")
    assert data["tenant"] == {
        "id": tid,
        "email": "buyer@example.com",
        "plan": "pro",
        "shared_pool": True,
        "seat_ids": [],
        "max_concurrent_leases": 3,
        "max_lease_ttl_sec": 600,
        "parked_ttl_sec": 300,
        "max_recording_bytes": 1000,
    }

    # Key authenticates via the registry as a shared-pool PAYG tenant.
    ctx = reg.authenticate_key(api_key)
    assert ctx is not None
    assert ctx.id == tid
    assert ctx.shared_pool is True
    assert ctx.seat_ids is None
    assert ctx.max_concurrent_leases == 3

    # Only the hash is stored; the plaintext key appears nowhere on disk.
    stored = reg.get(tid)
    assert stored is not None
    assert stored.api_keys == frozenset()
    assert stored.api_key_hashes == frozenset({hash_api_key(api_key)})
    raw = tenants_path.read_text(encoding="utf-8")
    assert api_key not in raw
    row = json.loads(raw)["tenants"][0]
    assert row["api_keys"] == []
    assert row["api_key_hashes"] == [hash_api_key(api_key)]
    assert row["shared_pool"] is True
    assert row["email"] == "buyer@example.com"
    assert row["plan"] == "pro"

    # Reload from disk keeps the hashed key working.
    reg.reload()
    assert reg.authenticate_key(api_key) is not None

    # Audit line carries action/tenant/fingerprint and never the plaintext key.
    assert any(
        "action=create" in rec.message
        and tid in rec.message
        and hash_api_key(api_key)[:8] in rec.message
        for rec in caplog.records
    )
    assert api_key not in caplog.text


def test_provisioning_defaults_and_distinct_calls(provisioning_client):
    tc, reg, tenants_path = provisioning_client
    first = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    second = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    a, b = first.json(), second.json()
    assert a["tenant_id"] != b["tenant_id"]
    assert a["api_key"] != b["api_key"]
    assert a["tenant"]["shared_pool"] is True
    assert a["tenant"]["seat_ids"] == []
    assert a["tenant"]["email"] is None
    assert a["tenant"]["plan"] is None
    assert reg.authenticate_key(a["api_key"]) is not None
    assert reg.authenticate_key(b["api_key"]) is not None
    disk = json.loads(tenants_path.read_text(encoding="utf-8"))
    assert sorted(r["id"] for r in disk["tenants"]) == sorted(
        [a["tenant_id"], b["tenant_id"]]
    )


def test_provisioning_invalid_plan_returns_400(provisioning_client):
    tc, reg, tenants_path = provisioning_client
    r = tc.post(
        "/v1/admin/tenants",
        headers=_auth(_PROV_TOKEN),
        json={"plan": "enterprise"},
    )
    assert r.status_code == 400
    assert "unknown plan" in r.json()["detail"]
    assert reg.tenant_ids() == []
    assert json.loads(tenants_path.read_text(encoding="utf-8")) == {
        "tenants": []
    }


def test_provisioning_503_when_registry_unwritable(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, _reg, _path = provisioning_client
    monkeypatch.setattr(runtime, "tenants", TenantRegistry([], path=None))
    r = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "provisioning_unavailable"


def test_provisioning_503_when_token_reuses_ops_token(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, tenants_path = provisioning_client
    # runtime.API_TOKEN is "ops-token" in the fixture; reusing it must fail closed.
    monkeypatch.setenv("PROVISIONING_TOKEN", "ops-token")
    r = tc.post(
        "/v1/admin/tenants",
        headers=_auth("ops-token"),
        json={},
    )
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "provisioning_misconfigured"
    assert reg.tenant_ids() == []
    assert json.loads(tenants_path.read_text(encoding="utf-8")) == {
        "tenants": []
    }


def test_provisioning_503_when_token_matches_tenant_key(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, _path = provisioning_client
    reg.upsert_tenant(
        Tenant(
            id="acme",
            api_keys=frozenset({"tenant-secret"}),
            seat_ids=frozenset(),
        )
    )
    monkeypatch.setenv("PROVISIONING_TOKEN", "tenant-secret")
    r = tc.post(
        "/v1/admin/tenants",
        headers=_auth("tenant-secret"),
        json={},
    )
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "provisioning_misconfigured"


def test_provisioning_rate_limited(provisioning_client, monkeypatch):
    from abuse import RateLimitConfig, SlidingWindowLimiter

    tc, _reg, _path = provisioning_client
    limiter = SlidingWindowLimiter(
        RateLimitConfig(provisioning_rpm=1)
    )
    monkeypatch.setattr(runtime, "rate_limiter", limiter)
    first = tc.post(
        "/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={}
    )
    assert first.status_code == 201
    second = tc.post(
        "/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={}
    )
    assert second.status_code == 429
    assert second.json()["detail"]["code"] == "rate_limited"


def test_create_payg_tenant_validates_limits_and_plan():
    reg = TenantRegistry([], path=None)
    with pytest.raises(ValueError, match="unknown plan"):
        create_payg_tenant(reg, plan="bogus")
    with pytest.raises(ValueError, match="max_concurrent_leases"):
        create_payg_tenant(reg, max_concurrent_leases=0)
    with pytest.raises(ValueError, match="max_lease_ttl_sec"):
        create_payg_tenant(reg, max_lease_ttl_sec=10)
    with pytest.raises(ValueError, match="parked_ttl_sec"):
        create_payg_tenant(reg, parked_ttl_sec=10)
    with pytest.raises(ValueError, match="max_recording_bytes"):
        create_payg_tenant(reg, max_recording_bytes=0)
    assert reg.tenant_ids() == []

    tenant, key = create_payg_tenant(reg, plan="Starter", email=" a@b.co ")
    assert tenant.plan == "starter"
    assert tenant.email == "a@b.co"
    assert tenant.shared_pool is True
    assert tenant.seat_ids == frozenset()
    assert tenant.api_keys == frozenset()
    assert tenant.api_key_hashes == frozenset({hash_api_key(key)})
    assert reg.authenticate_key(key) is not None


def test_generate_api_key_and_provisioning_token(
    monkeypatch: pytest.MonkeyPatch,
):
    keys = {generate_api_key() for _ in range(20)}
    assert len(keys) == 20
    assert all(k.startswith("cwa_") and len(k) > 20 for k in keys)

    monkeypatch.delenv("PROVISIONING_TOKEN", raising=False)
    assert not provisioning_token_valid("anything")
    monkeypatch.setenv("PROVISIONING_TOKEN", "  secret  ")
    assert provisioning_token_valid("secret")
    assert not provisioning_token_valid("wrong")
    assert not provisioning_token_valid("")


# --- Provisioner-scoped tenant services ------------------------------------


def test_admin_topup_success_args_response_and_audit(
    service_client,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    tc, _reg, _path, _wallet, _usage = service_client
    _billing_env(monkeypatch)
    tid = _provision(tc, email="buyer@example.com")["tenant_id"]

    mock_stripe = MagicMock()
    mock_stripe.create_topup_checkout_session.return_value = {
        "id": "cs_admin_topup",
        "url": "https://checkout.stripe.com/c/pay/cs_admin_topup",
    }
    with caplog.at_level(logging.INFO, logger="computer.gateway.provisioning"):
        with patch("billing.StripeClient", return_value=mock_stripe):
            r = tc.post(
                f"/v1/admin/tenants/{tid}/topup",
                headers=_auth(_PROV_TOKEN),
                json={"amount_cents": 2500},
            )

    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    assert r.json() == {
        "session_id": "cs_admin_topup",
        "url": "https://checkout.stripe.com/c/pay/cs_admin_topup",
        "amount_cents": 2500,
        "tenant_id": tid,
    }
    mock_stripe.create_topup_checkout_session.assert_called_once_with(
        tenant_id=tid,
        amount_cents=2500,
        customer_id=None,
        customer_email="buyer@example.com",
    )
    mock_stripe.close.assert_called()
    assert any(
        "provisioning audit action=topup" in rec.message
        and tid in rec.message
        and "amount_cents=2500" in rec.message
        for rec in caplog.records
    )
    assert _PROV_TOKEN not in caplog.text


def test_admin_topup_403_when_tenant_disabled_but_reads_still_work(
    service_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, _path, _wallet, _usage = service_client
    _billing_env(monkeypatch)
    tid = _provision(tc, email="buyer@example.com")["tenant_id"]
    tenant = reg.get(tid)
    assert tenant is not None
    reg.upsert_tenant(replace(tenant, disabled=True))

    blocked = tc.post(
        f"/v1/admin/tenants/{tid}/topup",
        headers=_auth(_PROV_TOKEN),
        json={"amount_cents": 2500},
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "tenant_disabled"

    # Reads still work for support/ops visibility of a suspended tenant.
    assert (
        tc.get(
            f"/v1/admin/tenants/{tid}/wallet",
            headers=_auth(_PROV_TOKEN),
        ).status_code
        == 200
    )
    assert (
        tc.get(
            f"/v1/admin/tenants/{tid}/usage",
            headers=_auth(_PROV_TOKEN),
        ).status_code
        == 200
    )

    # Env deny-list kills top-up too.
    reg.upsert_tenant(replace(tenant, disabled=False))
    monkeypatch.setenv("ABUSE_DISABLED_TENANT_IDS", tid)
    denied = tc.post(
        f"/v1/admin/tenants/{tid}/topup",
        headers=_auth(_PROV_TOKEN),
        json={"amount_cents": 2500},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "tenant_disabled"


def test_admin_topup_401_rejects_missing_wrong_ops_and_tenant_keys(
    service_client,
):
    tc, _reg, _path, _wallet, _usage = service_client
    created = _provision(tc)
    tid = created["tenant_id"]
    api_key = created["api_key"]
    for headers in (
        {},
        _auth("wrong-token"),
        _auth("ops-token"),
        _auth(api_key),
    ):
        r = tc.post(
            f"/v1/admin/tenants/{tid}/topup",
            headers=headers,
            json={"amount_cents": 2500},
        )
        assert r.status_code == 401, (headers, r.text)


def test_admin_topup_404_unknown_and_non_shared_tenant(
    service_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, _path, _wallet, _usage = service_client
    _billing_env(monkeypatch)
    unknown = tc.post(
        "/v1/admin/tenants/t_missing/topup",
        headers=_auth(_PROV_TOKEN),
        json={"amount_cents": 2500},
    )
    assert unknown.status_code == 404

    reg.upsert_tenant(
        Tenant(
            id="reserved",
            api_keys=frozenset({"key-reserved"}),
            seat_ids=frozenset({"desk1"}),
        )
    )
    reserved = tc.post(
        "/v1/admin/tenants/reserved/topup",
        headers=_auth(_PROV_TOKEN),
        json={"amount_cents": 2500},
    )
    assert reserved.status_code == 404


def test_admin_topup_404_wallet_disabled_and_billing_unconfigured(
    service_client, monkeypatch: pytest.MonkeyPatch
):
    tc, _reg, _path, wallet, _usage = service_client
    _billing_env(monkeypatch)
    tid = _provision(tc)["tenant_id"]

    monkeypatch.setattr(runtime, "wallet", None)
    disabled = tc.post(
        f"/v1/admin/tenants/{tid}/topup",
        headers=_auth(_PROV_TOKEN),
        json={"amount_cents": 2500},
    )
    assert disabled.status_code == 404, disabled.text
    assert disabled.json()["detail"] == {
        "ok": False,
        "error": "wallet disabled",
        "code": "wallet_disabled",
    }

    monkeypatch.setattr(runtime, "wallet", wallet)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    unconfigured = tc.post(
        f"/v1/admin/tenants/{tid}/topup",
        headers=_auth(_PROV_TOKEN),
        json={"amount_cents": 2500},
    )
    assert unconfigured.status_code == 404, unconfigured.text
    assert unconfigured.json()["detail"] == "billing not configured"


def test_admin_topup_422_invalid_amount(
    service_client, monkeypatch: pytest.MonkeyPatch
):
    tc, _reg, _path, _wallet, _usage = service_client
    _billing_env(monkeypatch)
    tid = _provision(tc)["tenant_id"]
    for body in (
        {},
        {"amount_cents": TOPUP_MIN_CENTS - 1},
        {"amount_cents": TOPUP_MAX_CENTS + 1},
        {"amount_cents": "2500"},
        {"amount_cents": 2500.0},
    ):
        r = tc.post(
            f"/v1/admin/tenants/{tid}/topup",
            headers=_auth(_PROV_TOKEN),
            json=body,
        )
        assert r.status_code == 422, (body, r.text)


def test_admin_topup_502_on_stripe_error(
    service_client, monkeypatch: pytest.MonkeyPatch
):
    tc, _reg, _path, _wallet, _usage = service_client
    _billing_env(monkeypatch)
    tid = _provision(tc)["tenant_id"]
    mock_stripe = MagicMock()
    mock_stripe.create_topup_checkout_session.side_effect = StripeAPIError(
        "stripe down"
    )
    with patch("billing.StripeClient", return_value=mock_stripe):
        r = tc.post(
            f"/v1/admin/tenants/{tid}/topup",
            headers=_auth(_PROV_TOKEN),
            json={"amount_cents": 2500},
        )
    assert r.status_code == 502, r.text
    assert "stripe down" in r.json()["detail"]
    mock_stripe.close.assert_called()


def test_admin_wallet_returns_balance_for_provisioned_tenant(service_client):
    tc, _reg, _path, wallet, _usage = service_client
    tid = _provision(tc)["tenant_id"]
    _seed_topup(wallet, tid)

    r = tc.get(f"/v1/admin/tenants/{tid}/wallet", headers=_auth(_PROV_TOKEN))
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["tenant_id"] == tid
    assert body["balance_micro_usd"] == 25 * MICRO_PER_USD
    assert body["balance_cents"] == 2500
    assert body["balance_usd"] == "25.000000"
    assert body["low_balance"] is False
    assert body["low_balance_threshold_usd"] == "1.000000"
    assert body["cursor"] is None
    assert [row["kind"] for row in body["recent"]] == ["topup"]
    assert body["recent"][0]["stripe_session_id"] == "cs_seed_1"

    limited = tc.get(
        f"/v1/admin/tenants/{tid}/wallet",
        headers=_auth(_PROV_TOKEN),
        params={"recent_limit": 1},
    )
    assert limited.status_code == 200, limited.text
    assert len(limited.json()["recent"]) == 1
    too_many = tc.get(
        f"/v1/admin/tenants/{tid}/wallet",
        headers=_auth(_PROV_TOKEN),
        params={"recent_limit": 0},
    )
    assert too_many.status_code == 422


def test_admin_wallet_401_404_and_disabled(
    service_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, _path, _wallet, _usage = service_client
    created = _provision(tc)
    tid = created["tenant_id"]
    api_key = created["api_key"]

    for headers in (
        {},
        _auth("wrong-token"),
        _auth("ops-token"),
        _auth(api_key),
    ):
        r = tc.get(f"/v1/admin/tenants/{tid}/wallet", headers=headers)
        assert r.status_code == 401, (headers, r.text)

    assert (
        tc.get(
            "/v1/admin/tenants/t_missing/wallet",
            headers=_auth(_PROV_TOKEN),
        ).status_code
        == 404
    )
    reg.upsert_tenant(
        Tenant(
            id="reserved",
            api_keys=frozenset({"key-reserved"}),
            seat_ids=frozenset({"desk1"}),
        )
    )
    assert (
        tc.get(
            "/v1/admin/tenants/reserved/wallet",
            headers=_auth(_PROV_TOKEN),
        ).status_code
        == 404
    )

    monkeypatch.setattr(runtime, "wallet", None)
    disabled = tc.get(
        f"/v1/admin/tenants/{tid}/wallet", headers=_auth(_PROV_TOKEN)
    )
    assert disabled.status_code == 404, disabled.text
    assert disabled.json()["detail"]["code"] == "wallet_disabled"


def test_admin_usage_returns_report_for_provisioned_tenant(service_client):
    tc, _reg, _path, _wallet, usage_ledger = service_client
    tid = _provision(tc)["tenant_id"]
    t0 = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    usage_ledger.record(
        "lease",
        ts=t0,
        tenant_id=tid,
        seat_id="desk1",
        seat_kind="desktop",
        session_id="s_admin",
    )
    usage_ledger.record(
        "recycle",
        ts=t0 + timedelta(seconds=120),
        tenant_id=tid,
        seat_id="desk1",
        seat_kind="desktop",
        session_id="s_admin",
    )
    window = {"from": _iso(t0), "to": _iso(t0 + timedelta(seconds=600))}
    r = tc.get(
        f"/v1/admin/tenants/{tid}/usage",
        headers=_auth(_PROV_TOKEN),
        params=window,
    )
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["tenant_id"] == tid
    assert body["active_seat_seconds"] == pytest.approx(120)
    assert body["billable_active_seconds"] == pytest.approx(120)
    assert [s["session_id"] for s in body["sessions"]] == ["s_admin"]

    # A tenant with no usage still returns a zero report.
    other = _provision(tc)["tenant_id"]
    empty = tc.get(f"/v1/admin/tenants/{other}/usage", headers=_auth(_PROV_TOKEN))
    assert empty.status_code == 200, empty.text
    assert empty.json()["tenant_id"] == other
    assert empty.json()["active_seat_seconds"] == 0
    assert empty.json()["sessions"] == []

    # Malformed/inverted bounds mirror GET /v1/usage.
    bad = tc.get(
        f"/v1/admin/tenants/{tid}/usage",
        headers=_auth(_PROV_TOKEN),
        params={"from": "not-a-date"},
    )
    assert bad.status_code == 400
    inverted = tc.get(
        f"/v1/admin/tenants/{tid}/usage",
        headers=_auth(_PROV_TOKEN),
        params={
            "from": _iso(t0 + timedelta(seconds=10)),
            "to": _iso(t0),
        },
    )
    assert inverted.status_code == 400


def test_admin_usage_401_404_and_scope(service_client):
    tc, reg, _path, _wallet, _usage = service_client
    created = _provision(tc)
    tid = created["tenant_id"]
    api_key = created["api_key"]
    for headers in (
        {},
        _auth("wrong-token"),
        _auth("ops-token"),
        _auth(api_key),
    ):
        r = tc.get(f"/v1/admin/tenants/{tid}/usage", headers=headers)
        assert r.status_code == 401, (headers, r.text)

    assert (
        tc.get(
            "/v1/admin/tenants/t_missing/usage",
            headers=_auth(_PROV_TOKEN),
        ).status_code
        == 404
    )
    reg.upsert_tenant(
        Tenant(
            id="reserved",
            api_keys=frozenset({"key-reserved"}),
            seat_ids=frozenset({"desk1"}),
        )
    )
    assert (
        tc.get(
            "/v1/admin/tenants/reserved/usage",
            headers=_auth(_PROV_TOKEN),
        ).status_code
        == 404
    )


def test_admin_tenant_services_share_provisioning_gate(
    service_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, _path, _wallet, _usage = service_client
    tid = _provision(tc)["tenant_id"]
    wallet_path = f"/v1/admin/tenants/{tid}/wallet"

    # Token unset → 404.
    monkeypatch.delenv("PROVISIONING_TOKEN", raising=False)
    assert tc.get(wallet_path, headers=_auth(_PROV_TOKEN)).status_code == 404

    # Tenancy off → 404.
    monkeypatch.setenv("PROVISIONING_TOKEN", _PROV_TOKEN)
    monkeypatch.setattr(runtime, "tenants", None)
    assert tc.get(wallet_path, headers=_auth(_PROV_TOKEN)).status_code == 404

    # Token conflict → 503 provisioning_misconfigured.
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setenv("PROVISIONING_TOKEN", "ops-token")
    conflict = tc.get(wallet_path, headers=_auth("ops-token"))
    assert conflict.status_code == 503, conflict.text
    assert conflict.json()["detail"]["code"] == "provisioning_misconfigured"

    # Shared provisioning bucket rate limit (429 after the configured limit).
    monkeypatch.setenv("PROVISIONING_TOKEN", _PROV_TOKEN)
    from abuse import RateLimitConfig, SlidingWindowLimiter

    monkeypatch.setattr(
        runtime,
        "rate_limiter",
        SlidingWindowLimiter(RateLimitConfig(provisioning_rpm=1)),
    )
    assert tc.get(wallet_path, headers=_auth(_PROV_TOKEN)).status_code == 200
    second = tc.get(wallet_path, headers=_auth(_PROV_TOKEN))
    assert second.status_code == 429, second.text
    assert second.json()["detail"]["code"] == "rate_limited"
