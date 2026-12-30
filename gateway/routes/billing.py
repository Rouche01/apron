"""Hosted billing endpoints (``/v1/billing/*``): Checkout, portal, webhook, top-up.

Checkout/portal/webhook are the Stripe subscription flow; top-up starts a
one-off Stripe Checkout (``mode=payment``) for a prepaid wallet, credited by
the signed ``checkout.session.*`` webhook (:mod:`wallet_topup`), never here.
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
    InsufficientSeats,
    StripeAPIError,
    StripeClient,
    WebhookSignatureError,
    get_plan,
    list_plans,
    load_config_from_env,
    mark_api_key_revealed,
    parse_webhook_event,
    plan_id_from_subscription,
    provision_from_checkout_session,
    resize_tenant_plan,
    suspend_tenant,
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


class BillingCheckoutRequest(BaseModel):
    email: str
    plan: str = Field(description="starter | pro")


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


def _sync_tenant_recording_quotas() -> None:
    """Refresh RecordingStore quotas from the live tenant registry."""
    tenants = runtime.tenants
    recordings = runtime.recordings
    if tenants is None or recordings is None:
        return
    for t in tenants.iter_tenants():
        recordings.set_quota_bytes(t.id, t.max_recording_bytes)


def _seats_snapshot() -> list[dict[str, Any]]:
    pool = runtime.pool
    return pool.list_seats() if pool is not None else []


@router.post("/v1/billing/topup", tags=["billing"])
def billing_topup(
    ctx: TenantDep,
    body: TopupRequest,
) -> dict[str, Any]:
    """Start a one-off Stripe Checkout top-up for the calling tenant."""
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


@router.get("/v1/billing/plans", tags=["billing"])
def billing_plans(request: Request):
    """Public plan matrix (seats + whether a Stripe price id is configured)."""
    _enforce_billing_ip_limit(request)
    return {"plans": list_plans()}


@router.post("/v1/billing/checkout", tags=["billing"])
def billing_checkout(request: Request, body: BillingCheckoutRequest):
    """Start Stripe Checkout (subscription). Public — no Bearer required."""
    _enforce_billing_ip_limit(request)
    cfg = _require_billing_config()
    _require_billing_tenants()
    try:
        plan = get_plan(body.plan)
        stripe = StripeClient(cfg)
        try:
            session = stripe.create_checkout_session(email=body.email, plan=plan)
        finally:
            stripe.close()
    except StripeAPIError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    except BillingError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {
        "url": session["url"],
        "checkout_session_id": session["id"],
    }


@router.get("/v1/billing/checkout/{session_id}", tags=["billing"])
def billing_checkout_reveal(request: Request, session_id: str):
    """Success-page key reveal: api_key returned once, then revealed=true."""
    _enforce_billing_ip_limit(request)
    cfg = _require_billing_config()
    reg = _require_billing_tenants()
    stripe = StripeClient(cfg)
    try:
        try:
            session = stripe.retrieve_checkout_session(session_id)
        except StripeAPIError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
    finally:
        stripe.close()

    if str(session.get("status") or "") != "complete":
        raise HTTPException(status_code=404, detail="checkout session not complete")

    customer = session.get("customer")
    customer_id = customer if isinstance(customer, str) else None
    if isinstance(customer, dict):
        customer_id = str(customer.get("id") or "") or None
    if not customer_id:
        raise HTTPException(status_code=404, detail="checkout session has no customer")

    tenant = reg.get_by_stripe_customer(customer_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="tenant not provisioned yet")

    seat_ids = sorted(tenant.seat_ids)
    base = {
        "tenant_id": tenant.id,
        "plan": tenant.plan,
        "seat_ids": seat_ids,
        "email": tenant.email,
    }
    if tenant.api_key_revealed_at:
        return {**base, "api_key": None, "revealed": True}

    if not tenant.api_keys:
        raise HTTPException(status_code=404, detail="tenant has no api key")

    api_key = sorted(tenant.api_keys)[0]
    mark_api_key_revealed(reg, tenant)
    return {**base, "api_key": api_key, "revealed": False}


@router.post("/v1/billing/portal", tags=["billing"])
def billing_portal(ctx: TenantDep):
    """Stripe Customer Portal (invoices / cancel). Requires tenant Bearer."""
    cfg = _require_billing_config()
    reg = _require_billing_tenants()
    if ctx.is_ops or not ctx.id:
        raise HTTPException(
            status_code=400,
            detail="portal requires a customer API key (not ops)",
        )
    tenant = reg.get(ctx.id)
    if tenant is None or not tenant.stripe_customer_id:
        raise HTTPException(status_code=404, detail="no stripe customer for tenant")
    stripe = StripeClient(cfg)
    try:
        try:
            portal = stripe.create_portal_session(
                customer_id=tenant.stripe_customer_id
            )
        except (BillingError, StripeAPIError) as e:
            raise HTTPException(status_code=502, detail=str(e)) from e
    finally:
        stripe.close()
    return {"url": portal["url"]}


@router.post("/v1/billing/webhook", tags=["billing"])
async def billing_webhook(
    request: Request,
    stripe_signature: Annotated[str | None, Header(alias="Stripe-Signature")] = None,
):
    """Stripe webhook: provision on checkout, suspend/resize on subscription events."""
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

    try:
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
            if etype != "checkout.session.completed":
                return {"ok": True, "ignored": etype}
            tenant = provision_from_checkout_session(
                obj, registry=reg, seats_snapshot=_seats_snapshot()
            )
            _sync_tenant_recording_quotas()
            logger.info(
                "billing webhook provisioned tenant=%s plan=%s seats=%s",
                tenant.id,
                tenant.plan,
                sorted(tenant.seat_ids),
            )
            return {"ok": True, "tenant_id": tenant.id}

        if etype == "customer.subscription.deleted":
            customer_id = str(obj.get("customer") or "").strip()
            tenant = reg.get_by_stripe_customer(customer_id) if customer_id else None
            if tenant is not None:
                suspend_tenant(reg, tenant)
                _sync_tenant_recording_quotas()
                logger.info("billing webhook suspended tenant=%s", tenant.id)
            return {"ok": True}

        if etype == "customer.subscription.updated":
            customer_id = str(obj.get("customer") or "").strip()
            tenant = reg.get_by_stripe_customer(customer_id) if customer_id else None
            if tenant is None:
                return {"ok": True, "skipped": "unknown_customer"}
            status = str(obj.get("status") or "")
            if status in ("canceled", "unpaid", "incomplete_expired"):
                suspend_tenant(reg, tenant)
                _sync_tenant_recording_quotas()
                logger.info(
                    "billing webhook suspended tenant=%s status=%s",
                    tenant.id,
                    status,
                )
                return {"ok": True, "suspended": True}
            plan_id = plan_id_from_subscription(obj)
            if plan_id:
                plan = get_plan(plan_id)
                resize_tenant_plan(
                    reg,
                    tenant,
                    plan=plan,
                    seats_snapshot=_seats_snapshot(),
                )
                _sync_tenant_recording_quotas()
                logger.info(
                    "billing webhook resized tenant=%s plan=%s",
                    tenant.id,
                    plan_id,
                )
            return {"ok": True}

    except InsufficientSeats as e:
        # 500 so Stripe retries when capacity frees up
        logger.error("billing webhook insufficient seats: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e
    except BillingError as e:
        logger.error("billing webhook error type=%s: %s", etype, e)
        raise HTTPException(status_code=500, detail=str(e)) from e

    return {"ok": True, "ignored": etype}
