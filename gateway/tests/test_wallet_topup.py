"""Prepaid wallet top-up tests: Checkout creation, route + webhook credit (Phase 6)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import httpx
import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

from fastapi.testclient import TestClient  # noqa: E402

import runtime  # noqa: E402
from billing import (  # noqa: E402
    TOPUP_MAX_CENTS,
    TOPUP_MIN_CENTS,
    BillingError,
    StripeAPIError,
    StripeClient,
    require_config,
    validate_topup_amount_cents,
)
from inventory import WorkerSpec  # noqa: E402
from pool import SessionPool  # noqa: E402
from recording import RecordingStore  # noqa: E402
from tenancy import TenantRegistry  # noqa: E402
from usage import UsageLedger  # noqa: E402
from wallet import (  # noqa: E402
    MICRO_PER_USD,
    WalletLedger,
    cents_to_micro_usd,
    topup_idempotency_key,
)
from wallet_topup import credit_wallet_topup  # noqa: E402

PAYG = {
    "id": "payg",
    "api_keys": ["key-payg"],
    "shared_pool": True,
    "email": "payg@example.com",
}
BILLED = {
    "id": "billed",
    "api_keys": ["key-billed"],
    "shared_pool": True,
    "stripe_customer_id": "cus_billed",
    "email": "billed@example.com",
}
PAYG_AUTH = {"Authorization": "Bearer key-payg"}
OPS_AUTH = {"Authorization": "Bearer ops-token"}
WEBHOOK_SECRET = "whsec_topup"


def _sign(payload: bytes, secret: str = WEBHOOK_SECRET) -> str:
    t = int(time.time())
    signed = f"{t}.".encode() + payload
    sig = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def _topup_session(
    *,
    session_id: str = "cs_topup_1",
    tenant_id: str = "payg",
    amount_cents: int = 2500,
    payment_status: str = "paid",
    payment_intent: object = "pi_topup_1",
) -> dict:
    return {
        "id": session_id,
        "object": "checkout.session",
        "mode": "payment",
        "payment_status": payment_status,
        "amount_total": amount_cents,
        "currency": "usd",
        "customer": None,
        "payment_intent": payment_intent,
        "metadata": {"kind": "wallet_topup", "tenant_id": tenant_id},
    }


def _webhook_payload(etype: str, obj: dict) -> bytes:
    return json.dumps({"type": etype, "data": {"object": obj}}).encode()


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


def _billing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_topup")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv(
        "BILLING_SUCCESS_URL", "https://ex.example/wallet?sid={CHECKOUT_SESSION_ID}"
    )
    monkeypatch.setenv("BILLING_CANCEL_URL", "https://ex.example/wallet/cancel")
    monkeypatch.setenv("BILLING_PORTAL_RETURN_URL", "https://ex.example/account")


def _write_tenants(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": rows}), encoding="utf-8")
    return path


def _patch_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict],
    *,
    wallet: WalletLedger | None,
) -> tuple[TestClient, TenantRegistry]:
    import app as app_mod
    import tenancy as tenancy_mod

    _billing_env(monkeypatch)
    path = _write_tenants(tmp_path, rows)
    reg = tenancy_mod.TenantRegistry.from_path(path)
    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    monkeypatch.setattr(runtime, "pool", pool)
    monkeypatch.setattr(runtime, "wallet", wallet)
    monkeypatch.setattr(runtime, "wallet_rates", None)
    monkeypatch.setattr(runtime, "usage_ledger", UsageLedger(tmp_path / "usage"))
    monkeypatch.setattr(
        runtime, "recordings", RecordingStore(tmp_path / "rec", ttl_sec=3600)
    )
    return TestClient(app_mod.app), reg


# --- StripeClient.create_topup_checkout_session ----------------------------


def test_create_topup_checkout_session_form_fields(monkeypatch):
    _billing_env(monkeypatch)
    captured: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/checkout/sessions")
        captured.update(parse_qs(request.read().decode()))
        return httpx.Response(
            200,
            json={"id": "cs_top_1", "url": "https://checkout.stripe.com/cs_top_1"},
        )

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url="https://api.stripe.com/v1",
        auth=("sk_test_topup", ""),
    )
    stripe = StripeClient(require_config(), client=client)
    session = stripe.create_topup_checkout_session(
        tenant_id="payg", amount_cents=2500, customer_id="cus_1"
    )
    stripe.close()

    assert session["id"] == "cs_top_1"
    assert captured["mode"] == ["payment"]
    assert captured["line_items[0][price_data][currency]"] == ["usd"]
    assert captured["line_items[0][price_data][product_data][name]"] == [
        "Apron credit"
    ]
    assert captured["line_items[0][price_data][unit_amount]"] == ["2500"]
    assert captured["line_items[0][quantity]"] == ["1"]
    assert captured["metadata[tenant_id]"] == ["payg"]
    assert captured["metadata[kind]"] == ["wallet_topup"]
    assert captured["success_url"] == [
        "https://ex.example/wallet?sid={CHECKOUT_SESSION_ID}"
    ]
    assert captured["cancel_url"] == ["https://ex.example/wallet/cancel"]
    # Customer id wins over an email when both are available.
    assert captured["customer"] == ["cus_1"]
    assert "customer_email" not in captured


def test_create_topup_checkout_session_email_fallback_and_missing_url(monkeypatch):
    _billing_env(monkeypatch)
    captured: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(parse_qs(request.read().decode()))
        return httpx.Response(200, json={"id": "cs_top_2"})  # no url

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url="https://api.stripe.com/v1",
        auth=("sk_test_topup", ""),
    )
    stripe = StripeClient(require_config(), client=client)
    with pytest.raises(StripeAPIError, match="missing id/url"):
        stripe.create_topup_checkout_session(
            tenant_id="payg", amount_cents=100, customer_email="payg@example.com"
        )
    stripe.close()
    assert captured["customer_email"] == ["payg@example.com"]
    assert "customer" not in captured


def test_validate_topup_amount_bounds_and_bool(monkeypatch: pytest.MonkeyPatch):
    _billing_env(monkeypatch)
    assert validate_topup_amount_cents(TOPUP_MIN_CENTS) == TOPUP_MIN_CENTS
    assert validate_topup_amount_cents(TOPUP_MAX_CENTS) == TOPUP_MAX_CENTS
    for bad in (True, False, 0, -100, TOPUP_MIN_CENTS - 1, TOPUP_MAX_CENTS + 1, "500", 2.5):
        with pytest.raises(BillingError):
            validate_topup_amount_cents(bad)

    # The Checkout call itself refuses out-of-range amounts before hitting Stripe.
    stripe = StripeClient(require_config())
    for bad in (True, 0, TOPUP_MAX_CENTS + 1):
        with pytest.raises(BillingError):
            stripe.create_topup_checkout_session(tenant_id="payg", amount_cents=bad)
    stripe.close()


# --- credit_wallet_topup ---------------------------------------------------


def test_credit_wallet_topup_credits_once_and_ignores_replay(tmp_path: Path):
    wallet = WalletLedger(tmp_path / "wallet")
    path = _write_tenants(tmp_path, [PAYG])
    reg = TenantRegistry.from_path(path)
    now = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)

    event = credit_wallet_topup(
        _topup_session(amount_cents=2500), wallet=wallet, tenants=reg, now=now
    )
    assert event is not None
    assert event.kind == "topup"
    assert event.tenant_id == "payg"
    assert event.amount_micro_usd == cents_to_micro_usd(2500)
    assert event.idempotency_key == topup_idempotency_key("cs_topup_1")
    assert event.stripe_session_id == "cs_topup_1"
    assert event.stripe_payment_intent == "pi_topup_1"
    assert wallet.balance_micro_usd("payg") == 25 * MICRO_PER_USD

    # Replay of the same session is a no-op.
    assert (
        credit_wallet_topup(
            _topup_session(amount_cents=2500), wallet=wallet, tenants=reg, now=now
        )
        is None
    )
    assert wallet.balance_micro_usd("payg") == 25 * MICRO_PER_USD


def test_credit_wallet_topup_rejects_bad_metadata_and_unpaid_noop(tmp_path: Path):
    wallet = WalletLedger(tmp_path / "wallet")
    path = _write_tenants(tmp_path, [PAYG])
    reg = TenantRegistry.from_path(path)

    # Wrong kind / missing tenant_id / unknown tenant / non-usd / bad amount.
    bad_objects = [
        {**_topup_session(), "metadata": {"plan": "starter"}},
        {**_topup_session(), "metadata": {"kind": "wallet_topup"}},
        {},
        _topup_session(tenant_id="ghost"),
        {**_topup_session(), "currency": "eur"},
        {**_topup_session(), "amount_total": 0},
        {**_topup_session(), "amount_total": "2500"},
        {**_topup_session(), "amount_total": True},
        {**_topup_session(), "id": ""},
    ]
    for obj in bad_objects:
        with pytest.raises(BillingError):
            credit_wallet_topup(obj, wallet=wallet, tenants=reg)

    # Unpaid session: no credit, no error.
    assert (
        credit_wallet_topup(
            _topup_session(payment_status="unpaid"), wallet=wallet, tenants=reg
        )
        is None
    )
    assert wallet.events("payg") == []

    # Dict payment_intent is accepted too.
    event = credit_wallet_topup(
        _topup_session(payment_intent={"id": "pi_nested"}), wallet=wallet, tenants=reg
    )
    assert event is not None
    assert event.stripe_payment_intent == "pi_nested"


# --- POST /v1/billing/topup -------------------------------------------------


def test_topup_route_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    wallet = WalletLedger(tmp_path / "wallet")
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG, BILLED], wallet=wallet)

    mock_stripe = MagicMock()
    mock_stripe.create_topup_checkout_session.return_value = {
        "id": "cs_route_topup",
        "url": "https://checkout.stripe.com/c/pay/cs_route_topup",
    }
    with patch("routes.billing.StripeClient", return_value=mock_stripe):
        r = tc.post("/v1/billing/topup", json={"amount_cents": 2500}, headers=PAYG_AUTH)
        billed = tc.post(
            "/v1/billing/topup", json={"amount_cents": 500}, headers={
                "Authorization": "Bearer key-billed"}
        )

    assert r.status_code == 200, r.text
    assert r.json() == {
        "session_id": "cs_route_topup",
        "url": "https://checkout.stripe.com/c/pay/cs_route_topup",
        "amount_cents": 2500,
        "tenant_id": "payg",
    }
    mock_stripe.create_topup_checkout_session.assert_any_call(
        tenant_id="payg",
        amount_cents=2500,
        customer_id=None,
        customer_email="payg@example.com",
    )
    mock_stripe.close.assert_called()
    assert billed.status_code == 200, billed.text
    mock_stripe.create_topup_checkout_session.assert_any_call(
        tenant_id="billed",
        amount_cents=500,
        customer_id="cus_billed",
        customer_email="billed@example.com",
    )


def test_topup_route_disabled_and_ops_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Wallet disabled → 404 wallet_disabled
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=None)
    r = tc.post("/v1/billing/topup", json={"amount_cents": 2500}, headers=PAYG_AUTH)
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == {
        "ok": False,
        "error": "wallet disabled",
        "code": "wallet_disabled",
    }

    # Billing not configured → 404
    wallet = WalletLedger(tmp_path / "wallet")
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=wallet)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    r = tc.post("/v1/billing/topup", json={"amount_cents": 2500}, headers=PAYG_AUTH)
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "billing not configured"

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_topup")
    # Ops caller → 400 (customer key required)
    ops = tc.post("/v1/billing/topup", json={"amount_cents": 2500}, headers=OPS_AUTH)
    assert ops.status_code == 400, ops.text
    # Out-of-range / missing amounts → 422
    bad = tc.post("/v1/billing/topup", json={"amount_cents": 99}, headers=PAYG_AUTH)
    assert bad.status_code == 422
    too_big = tc.post(
        "/v1/billing/topup",
        json={"amount_cents": TOPUP_MAX_CENTS + 1},
        headers=PAYG_AUTH,
    )
    assert too_big.status_code == 422
    assert tc.post("/v1/billing/topup", json={}, headers=PAYG_AUTH).status_code == 422


def test_topup_route_stripe_error_502(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    wallet = WalletLedger(tmp_path / "wallet")
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=wallet)

    mock_stripe = MagicMock()
    mock_stripe.create_topup_checkout_session.side_effect = StripeAPIError("stripe down")
    with patch("routes.billing.StripeClient", return_value=mock_stripe):
        r = tc.post("/v1/billing/topup", json={"amount_cents": 2500}, headers=PAYG_AUTH)
    assert r.status_code == 502, r.text
    assert "stripe down" in r.json()["detail"]
    mock_stripe.close.assert_called()

    mock_stripe2 = MagicMock()
    mock_stripe2.create_topup_checkout_session.side_effect = BillingError("bad amount")
    with patch("routes.billing.StripeClient", return_value=mock_stripe2):
        r = tc.post("/v1/billing/topup", json={"amount_cents": 2500}, headers=PAYG_AUTH)
    assert r.status_code == 502, r.text


# --- Webhook: checkout.session.* wallet topup credit ------------------------


def _post_webhook(tc: TestClient, payload: bytes, signature: str | None = None):
    return tc.post(
        "/v1/billing/webhook",
        content=payload,
        headers={"Stripe-Signature": signature or _sign(payload)},
    )


def test_webhook_credits_once_replay_idempotent_then_wallet_shows_balance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=wallet)

    payload = _webhook_payload("checkout.session.completed", _topup_session())
    first = _post_webhook(tc, payload)
    assert first.status_code == 200, first.text
    assert first.json() == {
        "ok": True,
        "tenant_id": "payg",
        "credited": True,
        "amount_cents": 2500,
    }
    assert wallet.balance_micro_usd("payg") == 25 * MICRO_PER_USD

    # Stripe retries the same event → no double credit.
    replay = _post_webhook(tc, payload)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {"ok": True, "credited": False}
    assert wallet.balance_micro_usd("payg") == 25 * MICRO_PER_USD

    # GET /v1/wallet surfaces the credited balance.
    got = tc.get("/v1/wallet", headers=PAYG_AUTH)
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["balance_micro_usd"] == 25 * MICRO_PER_USD
    assert body["balance_cents"] == 2500
    assert body["balance_usd"] == "25.000000"
    assert [row["kind"] for row in body["recent"]] == ["topup"]
    assert body["recent"][0]["stripe_session_id"] == "cs_topup_1"
    assert body["recent"][0]["stripe_payment_intent"] == "pi_topup_1"


def test_webhook_async_payment_succeeded_credits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=wallet)

    # Delayed payment method: completed arrives unpaid → no credit yet.
    unpaid = _webhook_payload(
        "checkout.session.completed", _topup_session(payment_status="unpaid")
    )
    r = _post_webhook(tc, unpaid)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "credited": False}
    assert wallet.events("payg") == []

    paid = _webhook_payload(
        "checkout.session.async_payment_succeeded", _topup_session()
    )
    r = _post_webhook(tc, paid)
    assert r.status_code == 200, r.text
    assert r.json()["credited"] is True
    assert wallet.balance_micro_usd("payg") == 25 * MICRO_PER_USD

    # A late completed replay of the same session still no-ops.
    again = _post_webhook(tc, _webhook_payload("checkout.session.completed", _topup_session()))
    assert again.json() == {"ok": True, "credited": False}
    assert wallet.balance_micro_usd("payg") == 25 * MICRO_PER_USD


def test_webhook_topup_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    wallet = WalletLedger(tmp_path / "wallet")
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=wallet)

    # Unknown tenant → 400 (bad metadata; do not credit).
    unknown = _webhook_payload(
        "checkout.session.completed", _topup_session(tenant_id="ghost")
    )
    r = _post_webhook(tc, unknown)
    assert r.status_code == 400, r.text
    assert wallet.events("payg") == []

    # wallet_topup kind with missing tenant_id → 400.
    obj = _topup_session()
    obj["metadata"] = {"kind": "wallet_topup"}
    r = _post_webhook(
        tc, _webhook_payload("checkout.session.completed", obj)
    )
    assert r.status_code == 400, r.text

    # Wallet disabled → 503 (do not silently drop the credit).
    tc_off, _reg2 = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=None)
    r = _post_webhook(
        tc_off, _webhook_payload("checkout.session.completed", _topup_session())
    )
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "wallet_disabled"

    # Invalid signature is still rejected before any crediting.
    bad = tc_off.post(
        "/v1/billing/webhook",
        content=_webhook_payload("checkout.session.completed", _topup_session()),
        headers={"Stripe-Signature": "t=1,v1=nope"},
    )
    assert bad.status_code == 400


def test_webhook_non_topup_checkout_still_provisions_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("STRIPE_PRICE_STARTER", "price_starter")
    wallet = WalletLedger(tmp_path / "wallet")
    tc, reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=wallet)

    session_obj = {
        "id": "cs_sub_1",
        "status": "complete",
        "customer": "cus_sub_1",
        "subscription": "sub_sub_1",
        "customer_email": "sub@example.com",
        "metadata": {"plan": "starter"},
    }
    r = _post_webhook(
        tc, _webhook_payload("checkout.session.completed", session_obj)
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "tenant_id": "cus_sub_1"}
    tenant = reg.get_by_stripe_customer("cus_sub_1")
    assert tenant is not None
    assert tenant.plan == "starter"
    assert tenant.seat_ids == frozenset({"desk1"})
    # Subscription path never touches the wallet ledger.
    assert wallet.events() == []

    # async_payment_succeeded for a non-topup session is ignored (no provision).
    ignored = _post_webhook(
        tc,
        _webhook_payload(
            "checkout.session.async_payment_succeeded",
            {**session_obj, "id": "cs_sub_2", "customer": "cus_sub_2"},
        ),
    )
    assert ignored.status_code == 200, ignored.text
    assert ignored.json() == {
        "ok": True,
        "ignored": "checkout.session.async_payment_succeeded",
    }
    assert reg.get_by_stripe_customer("cus_sub_2") is None


def test_topup_checkout_dedicated_return_urls_configurable(
    monkeypatch: pytest.MonkeyPatch,
):
    _billing_env(monkeypatch)
    monkeypatch.setenv(
        "BILLING_TOPUP_SUCCESS_URL",
        "https://ex.example/wallet/ok?sid={CHECKOUT_SESSION_ID}",
    )
    monkeypatch.setenv("BILLING_TOPUP_CANCEL_URL", "https://ex.example/wallet/cancel")
    captured: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(parse_qs(request.read().decode()))
        return httpx.Response(
            200, json={"id": "cs_top_url", "url": "https://checkout.stripe.com/cs"}
        )

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url="https://api.stripe.com/v1",
        auth=("sk_test_topup", ""),
    )
    stripe = StripeClient(require_config(), client=client)
    stripe.create_topup_checkout_session(tenant_id="payg", amount_cents=2500)
    assert captured["success_url"] == [
        "https://ex.example/wallet/ok?sid={CHECKOUT_SESSION_ID}"
    ]
    assert captured["cancel_url"] == ["https://ex.example/wallet/cancel"]


def test_topup_route_strict_amount_body_tenant_and_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=wallet)
    mock_stripe = MagicMock()
    mock_stripe.create_topup_checkout_session.return_value = {
        "id": "cs_strict",
        "url": "https://checkout.example/cs_strict",
    }
    with patch("routes.billing.StripeClient", return_value=mock_stripe):
        assert (
            tc.post(
                "/v1/billing/topup", json={"amount_cents": "2500"}, headers=PAYG_AUTH
            ).status_code
            == 422
        )
        assert (
            tc.post(
                "/v1/billing/topup", json={"amount_cents": 2500.0}, headers=PAYG_AUTH
            ).status_code
            == 422
        )
        # A body-supplied tenant_id cannot redirect the checkout to another tenant.
        ok = tc.post(
            "/v1/billing/topup",
            json={"amount_cents": 2500, "tenant_id": "other"},
            headers=PAYG_AUTH,
        )
    assert ok.status_code == 200, ok.text
    mock_stripe.create_topup_checkout_session.assert_called_once_with(
        tenant_id="payg",
        amount_cents=2500,
        customer_id=None,
        customer_email="payg@example.com",
    )
    assert (
        tc.post("/v1/billing/topup", json={"amount_cents": 2500}).status_code == 401
    )
    assert "/v1/billing/topup" in tc.get("/openapi.json").json()["paths"]


def test_topup_route_tenancy_unset_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import app as app_mod

    wallet = WalletLedger(tmp_path / "wallet")
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=wallet)
    monkeypatch.setattr(runtime, "tenants", None)
    r = tc.post("/v1/billing/topup", json={"amount_cents": 2500}, headers=OPS_AUTH)
    assert r.status_code == 503, r.text
    assert "tenancy required" in r.json()["detail"]


def test_webhook_async_payment_failed_and_missing_status_no_credit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet = WalletLedger(tmp_path / "wallet")
    tc, _reg = _patch_app(tmp_path, monkeypatch, [PAYG], wallet=wallet)

    failed = _webhook_payload(
        "checkout.session.async_payment_failed", _topup_session(payment_status="unpaid")
    )
    r = _post_webhook(tc, failed)
    assert r.status_code == 200, r.text
    assert r.json().get("ok") is True
    assert r.json().get("credited") is not True
    assert wallet.events("payg") == []

    no_status = _topup_session()
    no_status.pop("payment_status")
    r = _post_webhook(
        tc, _webhook_payload("checkout.session.completed", no_status)
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "credited": False}
    assert wallet.events("payg") == []


def test_credit_wallet_topup_rejects_non_payment_mode(tmp_path: Path):
    from tenancy import TenantRegistry
    from wallet_topup import credit_wallet_topup as credit

    path = _write_tenants(tmp_path, [PAYG])
    reg = TenantRegistry.from_path(path)
    wallet = WalletLedger(tmp_path / "wallet")
    obj = _topup_session()
    obj["mode"] = "subscription"
    with pytest.raises(BillingError):
        credit(obj, wallet=wallet, tenants=reg)
    assert wallet.events("payg") == []
