"""Hosted billing endpoints (``/v1/billing/*``): wallet top-up + Stripe webhook.

``POST /v1/billing/topup`` starts a one-off Stripe Checkout (``mode=payment``)
for a prepaid wallet, credited by the signed ``checkout.session.*`` webhook
(:mod:`wallet_topup`), never here. Subscription Checkout / portal routes were
removed pre-launch: hosted tenants are ops/``apron-web`` created in
``tenants.json`` and funded through top-ups.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field

import runtime
from auth import TenantDep, _enforce_billing_ip_limit
from billing import (
    TOPUP_MAX_CENTS,
    TOPUP_METADATA_KIND,
    TOPUP_MIN_CENTS,
    BillingConfig,
    BillingError,
    StripeAPIError,
    StripeClient,
    WebhookSignatureError,
    load_config_from_env,
    parse_webhook_event,
)
from tenancy import TenantRegistry
from wallet_topup import credit_wallet_topup

router = APIRouter()

logger = logging.getLogger("computer.gateway.billing")


class TopupRequest(BaseModel):
    amount_cents: int = Field(
        strict=True,
        ge=TOPUP_MIN_CENTS,
        le=TOPUP_MAX_CENTS,
        description=(
            f"Top-up amount in US cents ({TOPUP_MIN_CENTS}..{TOPUP_MAX_CENTS})"
        ),
    )


def _require_billing_config() -> BillingConfig:
    cfg = load_config_from_env()
    if cfg is None:
        raise HTTPException(status_code=404, detail="billing not configured")
    return cfg


def _require_billing_tenants() -> TenantRegistry:
    if runtime.tenants is None:
        raise HTTPException(
            status_code=503,
            detail="tenancy required for billing (set TENANTS_PATH)",
        )
    return runtime.tenants


@router.post("/v1/billing/topup", tags=["billing"])
def billing_topup(
    request: Request,
    ctx: TenantDep,
    body: TopupRequest,
) -> dict[str, Any]:
    """Start a one-off Stripe Checkout top-up for the calling tenant."""
    _enforce_billing_ip_limit(request)
    if runtime.wallet is None:
        raise HTTPException(
            status_code=404,
            detail={
                "ok": False,
                "error": "wallet disabled",
                "code": "wallet_disabled",
            },
        )
    cfg = _require_billing_config()
    reg = _require_billing_tenants()
    if ctx.is_ops or not ctx.id:
        raise HTTPException(
            status_code=400,
            detail="topup requires a customer API key (not ops)",
        )
    tenant = reg.get(ctx.id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="tenant not found")

    try:
        stripe = StripeClient(cfg)
        try:
            session = stripe.create_topup_checkout_session(
                tenant_id=tenant.id,
                amount_cents=body.amount_cents,
                customer_id=tenant.stripe_customer_id,
                customer_email=tenant.email,
            )
        finally:
            stripe.close()
    except (BillingError, StripeAPIError) as e:
        raise HTTPException(status_code=502, detail=str(e)) from e

    logger.info(
        "billing topup checkout created tenant=%s amount_cents=%s",
        tenant.id,
        body.amount_cents,
    )
    return {
        "session_id": session["id"],
        "url": session["url"],
        "amount_cents": body.amount_cents,
        "tenant_id": tenant.id,
    }


@router.post("/v1/billing/webhook", tags=["billing"])
async def billing_webhook(
    request: Request,
    stripe_signature: Annotated[str | None, Header(alias="Stripe-Signature")] = None,
):
    """Stripe webhook: credit wallet top-ups; ignore every other event."""
    cfg = _require_billing_config()
    reg = _require_billing_tenants()
    payload = await request.body()
    try:
        event = parse_webhook_event(
            payload, stripe_signature, secret=cfg.webhook_secret
        )
    except WebhookSignatureError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except BillingError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    etype = str(event.get("type") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    obj = data.get("object") if isinstance(data, dict) else None
    if not isinstance(obj, dict):
        raise HTTPException(status_code=400, detail="webhook missing data.object")

    if etype in (
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
    ):
        meta_raw = obj.get("metadata")
        meta = meta_raw if isinstance(meta_raw, dict) else {}
        if str(meta.get("kind") or "").strip() == TOPUP_METADATA_KIND:
            wallet = runtime.wallet
            if wallet is None:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "ok": False,
                        "error": "wallet disabled",
                        "code": "wallet_disabled",
                    },
                )
            try:
                credited = credit_wallet_topup(obj, wallet=wallet, tenants=reg)
            except BillingError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            if credited is None:
                return {"ok": True, "credited": False}
            return {
                "ok": True,
                "tenant_id": credited.tenant_id,
                "credited": True,
                "amount_cents": obj.get("amount_total"),
            }

    logger.info("billing webhook ignored event type=%s", etype)
    return {"ok": True, "ignored": etype}
