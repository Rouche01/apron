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
from key_helpers import tenant_with_keys

import runtime  # noqa: E402
from billing import (  # noqa: E402
    TOPUP_MAX_CENTS,
    TOPUP_MIN_CENTS,
    StripeAPIError,
)
from provisioning import (  # noqa: E402
    build_tenant_key,
    create_payg_tenant,
    generate_api_key,
    provisioning_token_valid,
)
from tenancy import TenantRegistry, hash_api_key  # noqa: E402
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
        tenant_with_keys("acme", "key-acme", seat_ids=frozenset({"desk1"}))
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
    server_key = data["server_key"]
    assert tid.startswith("t_") and len(tid) == 14
    assert api_key.startswith("cwa_")
    assert server_key.startswith("svc_")
    assert api_key != server_key
    assert data["tenant"] == {
        "id": tid,
        "email": "buyer@example.com",
        "plan": "pro",
        "shared_pool": True,
        "managed_by": "provisioner",
        "seat_ids": [],
        "max_concurrent_leases": 3,
        "max_lease_ttl_sec": 600,
        "parked_ttl_sec": 300,
        "max_recording_bytes": 1000,
    }

    # Both keys authenticate via the registry as a shared-pool PAYG tenant.
    ctx = reg.authenticate_key(api_key)
    assert ctx is not None
    assert ctx.id == tid
    assert ctx.shared_pool is True
    assert ctx.seat_ids is None
    assert ctx.max_concurrent_leases == 3
    assert ctx.key_kind == "agent"
    assert ctx.key_id is not None
    server_ctx = reg.authenticate_key(server_key)
    assert server_ctx is not None
    assert server_ctx.id == tid
    assert server_ctx.shared_pool is True
    assert server_ctx.key_kind == "server"
    assert server_ctx.key_id is not None and server_ctx.key_id != ctx.key_id

    # Only the hashes are stored; the plaintext keys appear nowhere on disk.
    stored = reg.get(tid)
    assert stored is not None
    assert stored.managed_by == "provisioner"
    assert {k.kind for k in stored.keys} == {"agent", "server"}
    assert {k.hash for k in stored.keys} == {
        hash_api_key(api_key),
        hash_api_key(server_key),
    }
    raw = tenants_path.read_text(encoding="utf-8")
    assert api_key not in raw
    assert server_key not in raw
    row = json.loads(raw)["tenants"][0]
    assert "api_keys" not in row and "api_key_hashes" not in row
    assert row["managed_by"] == "provisioner"
    assert row["shared_pool"] is True
    assert row["email"] == "buyer@example.com"
    assert row["plan"] == "pro"
    assert {e["kind"] for e in row["keys"]} == {"agent", "server"}
    assert {e["hash"] for e in row["keys"]} == {
        hash_api_key(api_key),
        hash_api_key(server_key),
    }
    for entry in row["keys"]:
        assert entry["id"].startswith("k_")
        assert entry["created_at"]

    # Reload from disk keeps both hashed keys working.
    reg.reload()
    assert reg.authenticate_key(api_key) is not None
    assert reg.authenticate_key(server_key) is not None

    # Audit line carries action/tenant/key ids/kinds/fingerprints, never plaintext.
    create_messages = [
        rec.message for rec in caplog.records if "action=create" in rec.message
    ]
    assert len(create_messages) == 1
    audit = create_messages[0]
    assert tid in audit
    for plaintext, kind in ((api_key, "agent"), (server_key, "server")):
        record = next(k for k in stored.keys if k.hash == hash_api_key(plaintext))
        assert kind in audit
        assert record.id in audit
        assert record.hash[:8] in audit
    assert api_key not in caplog.text
    assert server_key not in caplog.text


def test_provisioning_defaults_and_distinct_calls(provisioning_client):
    tc, reg, tenants_path = provisioning_client
    first = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    second = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    a, b = first.json(), second.json()
    assert a["tenant_id"] != b["tenant_id"]
    assert a["api_key"] != b["api_key"]
    assert a["server_key"] != b["server_key"]
    assert a["tenant"]["shared_pool"] is True
    assert a["tenant"]["managed_by"] == "provisioner"
    assert a["tenant"]["seat_ids"] == []
    assert a["tenant"]["email"] is None
    assert a["tenant"]["plan"] is None
    for key in (a["api_key"], a["server_key"], b["api_key"], b["server_key"]):
        assert reg.authenticate_key(key) is not None
    disk = json.loads(tenants_path.read_text(encoding="utf-8"))
    assert sorted(r["id"] for r in disk["tenants"]) == sorted(
        [a["tenant_id"], b["tenant_id"]]
    )
    assert all(len(r["keys"]) == 2 for r in disk["tenants"])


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
        tenant_with_keys("acme", "tenant-secret", seat_ids=frozenset())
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

    tenant, key, server_key = create_payg_tenant(
        reg, plan="Starter", email=" a@b.co "
    )
    assert tenant.plan == "starter"
    assert tenant.email == "a@b.co"
    assert tenant.shared_pool is True
    assert tenant.seat_ids == frozenset()
    assert tenant.managed_by == "provisioner"
    assert {k.kind for k in tenant.keys} == {"agent", "server"}
    assert {k.hash for k in tenant.keys} == {
        hash_api_key(key),
        hash_api_key(server_key),
    }
    assert len({k.id for k in tenant.keys}) == 2
    agent_ctx = reg.authenticate_key(key)
    server_ctx = reg.authenticate_key(server_key)
    assert agent_ctx is not None and agent_ctx.key_kind == "agent"
    assert server_ctx is not None and server_ctx.key_kind == "server"


def test_generate_api_key_and_provisioning_token(
    monkeypatch: pytest.MonkeyPatch,
):
    keys = {generate_api_key() for _ in range(20)}
    assert len(keys) == 20
    assert all(k.startswith("cwa_") and len(k) > 20 for k in keys)
    server_keys = {generate_api_key("server") for _ in range(20)}
    assert len(server_keys) == 20
    assert all(k.startswith("svc_") and len(k) > 20 for k in server_keys)
    with pytest.raises(ValueError, match="unknown key kind"):
        generate_api_key("bogus")
    built = build_tenant_key("key-b", kind="server", key_id="k_fixed")
    assert built.id == "k_fixed"
    assert built.kind == "server"
    assert built.hash == hash_api_key("key-b")
    assert built.created_at.endswith("Z")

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
        tenant_with_keys("reserved", "key-reserved", seat_ids=frozenset({"desk1"}))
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
        tenant_with_keys("reserved", "key-reserved", seat_ids=frozenset({"desk1"}))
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
        tenant_with_keys("reserved", "key-reserved", seat_ids=frozenset({"desk1"}))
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


def test_admin_services_require_managed_by(service_client, monkeypatch):
    tc, reg, _path, _wallet, _usage = service_client
    _billing_env(monkeypatch)

    # A manually added shared-pool row (no managed_by) is not provisioner-reachable.
    reg.upsert_tenant(
        tenant_with_keys(
            "manual",
            "key-manual",
            shared_pool=True,
            plan="starter",
            email="manual@example.com",
        )
    )
    mock_stripe = MagicMock()
    mock_stripe.create_topup_checkout_session.return_value = {
        "id": "cs_manual",
        "url": "https://checkout.stripe.com/c/pay/cs_manual",
    }
    with patch("billing.StripeClient", return_value=mock_stripe):
        topup = tc.post(
            "/v1/admin/tenants/manual/topup",
            headers=_auth(_PROV_TOKEN),
            json={"amount_cents": 2500},
        )
    assert topup.status_code == 404, topup.text
    assert (
        tc.get(
            "/v1/admin/tenants/manual/wallet", headers=_auth(_PROV_TOKEN)
        ).status_code
        == 404
    )
    assert (
        tc.get(
            "/v1/admin/tenants/manual/usage", headers=_auth(_PROV_TOKEN)
        ).status_code
        == 404
    )
    mock_stripe.create_topup_checkout_session.assert_not_called()

    # With managed_by=provisioner the same routes work.
    reg.upsert_tenant(
        tenant_with_keys(
            "manual_prov",
            "key-manual-prov",
            shared_pool=True,
            plan="starter",
            email="manual@example.com",
            managed_by="provisioner",
        )
    )
    assert (
        tc.get(
            "/v1/admin/tenants/manual_prov/wallet", headers=_auth(_PROV_TOKEN)
        ).status_code
        == 200
    )
    assert (
        tc.get(
            "/v1/admin/tenants/manual_prov/usage", headers=_auth(_PROV_TOKEN)
        ).status_code
        == 200
    )
    with patch("billing.StripeClient", return_value=mock_stripe):
        ok = tc.post(
            "/v1/admin/tenants/manual_prov/topup",
            headers=_auth(_PROV_TOKEN),
            json={"amount_cents": 2500},
        )
    assert ok.status_code == 200, ok.text


def test_server_key_auth_matrix(service_client, monkeypatch):
    tc, _reg, _path, _wallet, _usage = service_client
    _billing_env(monkeypatch)
    created = _provision(tc, email="buyer@example.com")
    tid = created["tenant_id"]
    agent = _auth(created["api_key"])
    server = _auth(created["server_key"])

    # Server key allowed: wallet, usage, billing topup.
    assert tc.get("/v1/wallet", headers=server).status_code == 200
    assert tc.get("/v1/usage", headers=server).status_code == 200
    mock_stripe = MagicMock()
    mock_stripe.create_topup_checkout_session.return_value = {
        "id": "cs_server_topup",
        "url": "https://checkout.stripe.com/c/pay/cs_server_topup",
    }
    with patch("billing.StripeClient", return_value=mock_stripe):
        topup = tc.post(
            "/v1/billing/topup",
            headers=server,
            json={"amount_cents": 2500},
        )
    assert topup.status_code == 200, topup.text
    assert topup.json()["tenant_id"] == tid

    # /v1/keys is reachable with the tenant's server key (metadata only).
    listed = tc.get("/v1/keys", headers=server)
    assert listed.status_code == 200, listed.text
    assert listed.json()["tenant_id"] == tid
    assert {k["kind"] for k in listed.json()["keys"]} == {"agent", "server"}

    # Server key denied on agent/ops routes with 403 key_scope.
    for method, path, body in (
        ("POST", "/v1/sessions", {"job_id": "j"}),
        ("GET", "/v1/seats", None),
        ("GET", "/v1/system-info", None),
        ("GET", "/v1/workspaces", None),
        ("GET", "/v1/recordings", None),
    ):
        r = tc.request(method, path, headers=server, json=body)
        assert r.status_code == 403, (method, path, r.text)
        assert r.json()["detail"] == {
            "ok": False,
            "error": "server key not allowed for this route",
            "code": "key_scope",
        }

    # Agent key keeps full tenant access (including ops-only route → ops_required).
    assert tc.get("/v1/wallet", headers=agent).status_code == 200
    assert tc.get("/v1/usage", headers=agent).status_code == 200
    assert tc.get("/v1/seats", headers=agent).status_code == 200
    assert tc.get("/v1/workspaces", headers=agent).status_code == 200
    assert tc.get("/v1/recordings", headers=agent).status_code == 200
    agent_ops = tc.get("/v1/system-info", headers=agent)
    assert agent_ops.status_code == 403
    assert agent_ops.json()["detail"]["code"] == "ops_required"
    # Shared-pool tenant with an empty wallet is wallet-gated (402), not key-scoped.
    agent_lease = tc.post("/v1/sessions", headers=agent, json={"job_id": "j"})
    assert agent_lease.status_code == 402, agent_lease.text
    assert agent_lease.json()["detail"]["code"] == "insufficient_balance"


def test_server_key_disabled_tenant_still_tenant_disabled(service_client):
    tc, reg, _path, _wallet, _usage = service_client
    created = _provision(tc)
    tid = created["tenant_id"]
    server = _auth(created["server_key"])
    tenant = reg.get(tid)
    assert tenant is not None
    reg.upsert_tenant(replace(tenant, disabled=True))

    r = tc.get("/v1/seats", headers=server)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "tenant_disabled"
