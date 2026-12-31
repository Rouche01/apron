"""Billing module + /v1/billing routes (wallet top-ups only)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import runtime  # noqa: E402
from billing import (
    BillingDisabled,
    WebhookSignatureError,
    load_config_from_env,
    parse_webhook_event,
    require_config,
    verify_webhook_signature,
)

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")


def test_load_config_requires_full_env(monkeypatch: pytest.MonkeyPatch):
    for name in (
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "BILLING_SUCCESS_URL",
        "BILLING_CANCEL_URL",
        "BILLING_TOPUP_SUCCESS_URL",
        "BILLING_TOPUP_CANCEL_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    assert load_config_from_env() is None
    with pytest.raises(BillingDisabled):
        require_config()

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test")
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    assert load_config_from_env() is None

    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setenv("BILLING_SUCCESS_URL", "https://ex/ok?sid={CHECKOUT_SESSION_ID}")
    monkeypatch.setenv("BILLING_CANCEL_URL", "https://ex/cancel")
    cfg = load_config_from_env()
    assert cfg is not None and cfg.secret_key == "sk_test"
    assert cfg.topup_success_url is None and cfg.topup_cancel_url is None


def _sign(payload: bytes, secret: str, ts: int | None = None) -> str:
    t = int(time.time()) if ts is None else ts
    signed = f"{t}.".encode() + payload
    sig = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def test_webhook_signature():
    payload = b'{"type":"checkout.session.completed","data":{"object":{}}}'
    secret = "whsec_test"
    header = _sign(payload, secret)
    verify_webhook_signature(payload, header, secret=secret)
    event = parse_webhook_event(payload, header, secret=secret)
    assert event["type"] == "checkout.session.completed"

    with pytest.raises(WebhookSignatureError):
        verify_webhook_signature(payload, "t=1,v1=deadbeef", secret=secret)

    with pytest.raises(WebhookSignatureError):
        verify_webhook_signature(payload, None, secret=secret)

    old = _sign(payload, secret, ts=int(time.time()) - 10_000)
    with pytest.raises(WebhookSignatureError, match="tolerance"):
        verify_webhook_signature(payload, old, secret=secret)


# --- HTTP routes -------------------------------------------------------------


def _billing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_billing")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_billing")
    monkeypatch.setenv(
        "BILLING_SUCCESS_URL",
        "https://ex.example/ok?sid={CHECKOUT_SESSION_ID}",
    )
    monkeypatch.setenv("BILLING_CANCEL_URL", "https://ex.example/cancel")


@pytest.fixture
def billing_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _billing_env(monkeypatch)
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    monkeypatch.setenv("TENANTS_PATH", str(tenants_path))

    import app as app_mod
    import tenancy as tenancy_mod

    reg = tenancy_mod.TenantRegistry.from_path(tenants_path)
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    return TestClient(app_mod.app), reg, tenants_path


def test_removed_subscription_routes_return_404(billing_client):
    tc, _reg, _path = billing_client
    assert tc.get("/v1/billing/plans").status_code == 404
    assert (
        tc.post(
            "/v1/billing/checkout",
            json={"email": "a@example.com", "plan": "starter"},
        ).status_code
        == 404
    )
    assert tc.get("/v1/billing/checkout/cs_123").status_code == 404
    assert tc.post("/v1/billing/portal").status_code == 404


def test_webhook_non_topup_checkout_ignored_no_tenant(billing_client):
    tc, reg, path = billing_client
    secret = "whsec_billing"

    event = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": "cs_sub_1",
                "status": "complete",
                "customer": "cus_route",
                "subscription": "sub_route",
                "customer_email": "route@example.com",
                "metadata": {"plan": "starter"},
            }
        },
    }
    payload = json.dumps(event).encode()

    bad = tc.post(
        "/v1/billing/webhook",
        content=payload,
        headers={"Stripe-Signature": "t=1,v1=nope"},
    )
    assert bad.status_code == 400

    ok = tc.post(
        "/v1/billing/webhook",
        content=payload,
        headers={"Stripe-Signature": _sign(payload, secret)},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"ok": True, "ignored": "checkout.session.completed"}
    assert reg.get_by_stripe_customer("cus_route") is None
    assert reg.tenant_ids() == []

    # Subscription lifecycle events are ignored too (no suspend/resize).
    for etype in (
        "customer.subscription.updated",
        "customer.subscription.deleted",
    ):
        sub_payload = json.dumps(
            {
                "type": etype,
                "data": {
                    "object": {
                        "id": "sub_route",
                        "customer": "cus_route",
                        "status": "canceled",
                        "metadata": {"plan": "pro"},
                    }
                },
            }
        ).encode()
        r = tc.post(
            "/v1/billing/webhook",
            content=sub_payload,
            headers={"Stripe-Signature": _sign(sub_payload, secret)},
        )
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "ignored": etype}

    disk = json.loads(path.read_text(encoding="utf-8"))
    assert disk["tenants"] == []


def test_billing_requires_tenancy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Billing config alone is not enough — TENANTS_PATH / registry required."""
    _billing_env(monkeypatch)
    monkeypatch.delenv("TENANTS_PATH", raising=False)

    import app as app_mod

    monkeypatch.setattr(runtime, "tenants", None)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    tc = TestClient(app_mod.app)

    payload = json.dumps(
        {
            "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_1", "metadata": {}}},
        }
    ).encode()
    r = tc.post(
        "/v1/billing/webhook",
        content=payload,
        headers={"Stripe-Signature": _sign(payload, "whsec_billing")},
    )
    assert r.status_code == 503
