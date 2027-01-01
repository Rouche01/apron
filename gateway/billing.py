"""Hosted billing: Stripe wallet top-up Checkout + webhook signature helpers.

Billing is off when STRIPE_SECRET_KEY is unset. No Stripe SDK — httpx + HMAC.
Routes live in :mod:`routes.billing`; this module is the edge logic (config,
Stripe I/O, webhook verification). Only one-off prepaid wallet top-ups
(``mode=payment``) use Stripe; tenants are ops/``apron-web`` owned — billing
never provisions tenants or touches seat allowlists.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

logger = logging.getLogger("computer.gateway.billing")

STRIPE_API_BASE = "https://api.stripe.com/v1"
WEBHOOK_TOLERANCE_SEC = 300

# One-off prepaid wallet top-up (Checkout mode=payment, inline price_data so no
# Stripe price ids are needed). Range: $1.00 .. $1000.00 in cents.
TOPUP_MIN_CENTS = 100
TOPUP_MAX_CENTS = 100_000
TOPUP_CURRENCY = "usd"
TOPUP_PRODUCT_NAME = "Apron credit"
# Checkout metadata marker identifying wallet top-ups on the shared
# checkout.session.* webhook events.
TOPUP_METADATA_KIND = "wallet_topup"


class BillingError(Exception):
    """Base billing failure."""


class BillingDisabled(BillingError):
    """STRIPE_SECRET_KEY unset or incomplete config."""


class StripeAPIError(BillingError):
    """Stripe HTTP / API error."""


class WebhookSignatureError(BillingError):
    """Invalid or missing Stripe-Signature."""


@dataclass(frozen=True)
class BillingConfig:
    secret_key: str
    webhook_secret: str
    success_url: str
    cancel_url: str
    api_base: str = STRIPE_API_BASE
    timeout_sec: float = 30.0
    # Wallet top-up return pages (optional; fall back to signup URLs).
    topup_success_url: str | None = None
    topup_cancel_url: str | None = None


def billing_enabled() -> bool:
    return bool(os.environ.get("STRIPE_SECRET_KEY", "").strip())


def load_config_from_env() -> BillingConfig | None:
    """Return config when billing is usable; None when disabled."""
    secret = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    if not secret:
        return None
    webhook = os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
    success = os.environ.get("BILLING_SUCCESS_URL", "").strip()
    cancel = os.environ.get("BILLING_CANCEL_URL", "").strip()
    if not webhook or not success or not cancel:
        logger.warning(
            "STRIPE_SECRET_KEY set but billing incomplete "
            "(need STRIPE_WEBHOOK_SECRET, BILLING_SUCCESS_URL, BILLING_CANCEL_URL)"
        )
        return None
    topup_success = os.environ.get("BILLING_TOPUP_SUCCESS_URL", "").strip() or None
    topup_cancel = os.environ.get("BILLING_TOPUP_CANCEL_URL", "").strip() or None
    return BillingConfig(
        secret_key=secret,
        webhook_secret=webhook,
        success_url=success,
        cancel_url=cancel,
        topup_success_url=topup_success,
        topup_cancel_url=topup_cancel,
    )


def require_config() -> BillingConfig:
    cfg = load_config_from_env()
    if cfg is None:
        raise BillingDisabled("billing is not configured")
    return cfg


def validate_topup_amount_cents(amount_cents: Any) -> int:
    """Return ``amount_cents`` when it is an int inside the top-up range."""
    if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
        raise BillingError("amount_cents must be an integer")
    if not TOPUP_MIN_CENTS <= amount_cents <= TOPUP_MAX_CENTS:
        raise BillingError(
            f"amount_cents must be between {TOPUP_MIN_CENTS} and {TOPUP_MAX_CENTS}"
        )
    return amount_cents


class StripeClient:
    """Thin Stripe REST helper (top-up Checkout only)."""

    def __init__(
        self,
        config: BillingConfig,
        *,
        client: httpx.Client | None = None,
    ) -> None:
        self._config = config
        self._client = client
        self._owns_client = client is None

    def _http(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        self._client = httpx.Client(
            base_url=self._config.api_base,
            timeout=self._config.timeout_sec,
            auth=(self._config.secret_key, ""),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        return self._client

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None

    def _form_post(self, path: str, data: dict[str, str]) -> dict[str, Any]:
        try:
            r = self._http().post(path, content=urlencode(data))
        except httpx.HTTPError as e:
            raise StripeAPIError(f"stripe request failed: {e}") from e
        return self._parse_response(r)

    @staticmethod
    def _parse_response(r: httpx.Response) -> dict[str, Any]:
        try:
            body = r.json()
        except ValueError as e:
            raise StripeAPIError(
                f"stripe non-json response status={r.status_code}"
            ) from e
        if r.status_code >= 400:
            err = body.get("error") if isinstance(body, dict) else None
            msg = ""
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("code") or "")
            raise StripeAPIError(
                msg or f"stripe error status={r.status_code}"
            )
        if not isinstance(body, dict):
            raise StripeAPIError("stripe response must be an object")
        return body

    def create_topup_checkout_session(
        self,
        *,
        tenant_id: str,
        amount_cents: int,
        customer_id: str | None = None,
        customer_email: str | None = None,
    ) -> dict[str, Any]:
        """One-off prepaid wallet top-up (Checkout ``mode=payment``).

        Inline ``price_data`` so operators need no Stripe price ids; the
        webhook credits the wallet from ``amount_total`` when paid.
        """
        tid = (tenant_id or "").strip()
        if not tid:
            raise BillingError("tenant_id required for topup checkout")
        amount = validate_topup_amount_cents(amount_cents)
        data = {
            "mode": "payment",
            "success_url": self._config.topup_success_url or self._config.success_url,
            "cancel_url": self._config.topup_cancel_url or self._config.cancel_url,
            "line_items[0][price_data][currency]": TOPUP_CURRENCY,
            "line_items[0][price_data][product_data][name]": TOPUP_PRODUCT_NAME,
            "line_items[0][price_data][unit_amount]": str(amount),
            "line_items[0][quantity]": "1",
            "metadata[tenant_id]": tid,
            "metadata[kind]": TOPUP_METADATA_KIND,
        }
        cid = (customer_id or "").strip()
        email = (customer_email or "").strip()
        if cid:
            data["customer"] = cid
        elif email:
            data["customer_email"] = email
        session = self._form_post("/checkout/sessions", data)
        if not session.get("id") or not session.get("url"):
            raise StripeAPIError("checkout session missing id/url")
        return session


def start_topup_checkout(
    cfg: BillingConfig,
    *,
    tenant_id: str,
    amount_cents: int,
    customer_id: str | None = None,
    customer_email: str | None = None,
) -> dict[str, Any]:
    """Create a one-off Stripe Checkout top-up session and close the client.

    Error handling (``BillingError`` / ``StripeAPIError`` → HTTP status) stays
    in the route; this helper owns only the Stripe client lifecycle.
    """
    stripe = StripeClient(cfg)
    try:
        return stripe.create_topup_checkout_session(
            tenant_id=tenant_id,
            amount_cents=amount_cents,
            customer_id=customer_id,
            customer_email=customer_email,
        )
    finally:
        stripe.close()


def verify_webhook_signature(
    payload: bytes,
    sig_header: str | None,
    *,
    secret: str,
    tolerance_sec: int = WEBHOOK_TOLERANCE_SEC,
    now: float | None = None,
) -> None:
    """Raise WebhookSignatureError if Stripe-Signature is invalid."""
    if not sig_header:
        raise WebhookSignatureError("missing Stripe-Signature header")
    if not secret:
        raise WebhookSignatureError("webhook secret not configured")

    timestamp: str | None = None
    signatures: list[str] = []
    for part in sig_header.split(","):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k == "t":
            timestamp = v
        elif k == "v1":
            signatures.append(v)
    if not timestamp or not signatures:
        raise WebhookSignatureError("malformed Stripe-Signature header")

    try:
        ts = int(timestamp)
    except ValueError as e:
        raise WebhookSignatureError("invalid webhook timestamp") from e
    now_ts = time.time() if now is None else now
    if abs(now_ts - ts) > tolerance_sec:
        raise WebhookSignatureError("webhook timestamp outside tolerance")

    signed = f"{timestamp}.".encode("utf-8") + payload
    expected = hmac.new(
        secret.encode("utf-8"), signed, hashlib.sha256
    ).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in signatures):
        raise WebhookSignatureError("webhook signature mismatch")


def parse_webhook_event(
    payload: bytes,
    sig_header: str | None,
    *,
    secret: str,
    tolerance_sec: int = WEBHOOK_TOLERANCE_SEC,
    now: float | None = None,
) -> dict[str, Any]:
    verify_webhook_signature(
        payload,
        sig_header,
        secret=secret,
        tolerance_sec=tolerance_sec,
        now=now,
    )
    import json

    try:
        event = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise BillingError("webhook body is not valid JSON") from e
    if not isinstance(event, dict) or not event.get("type"):
        raise BillingError("webhook event missing type")
    return event
