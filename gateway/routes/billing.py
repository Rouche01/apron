"""Prepaid wallet top-up endpoint (``POST /v1/billing/topup``).

A tenant key starts a one-off Stripe Checkout (``mode=payment``) for a prepaid
wallet top-up and gets back the hosted Checkout URL. The wallet is credited by
the signed ``checkout.session.*`` webhook (:mod:`wallet_topup`), never here.

Auth helpers and the live globals still live in :mod:`app`, so the router is
built by a factory that receives them as callables (new route groups live under
``gateway/routes/``; see AGENTS.md).
"""

import logging
from typing import Annotated, Any, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from billing import (
    TOPUP_MAX_CENTS,
    TOPUP_MIN_CENTS,
    BillingConfig,
    BillingError,
    StripeAPIError,
    StripeClient,
)
from tenancy import TenantContext, TenantRegistry
from wallet import WalletLedger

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


def build_billing_router(
    *,
    require_tenant: Callable[..., TenantContext],
    get_wallet: Callable[[], WalletLedger | None],
    get_tenants: Callable[[], TenantRegistry | None],
    get_billing_config: Callable[[], BillingConfig | None],
) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/billing/topup", tags=["billing"])
    def billing_topup(
        # Eagerly evaluated (no `__future__` annotations) so FastAPI resolves
        # this closure-bound Depends(require_tenant) inside the factory.
        ctx: Annotated[TenantContext, Depends(require_tenant)],
        body: TopupRequest,
    ) -> dict[str, Any]:
        """Start a one-off Stripe Checkout top-up for the calling tenant."""
        if get_wallet() is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "ok": False,
                    "error": "wallet disabled",
                    "code": "wallet_disabled",
                },
            )
        cfg = get_billing_config()
        if cfg is None:
            raise HTTPException(status_code=404, detail="billing not configured")
        reg = get_tenants()
        if reg is None:
            raise HTTPException(
                status_code=503,
                detail="tenancy required for billing (set TENANTS_PATH)",
            )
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

    return router
