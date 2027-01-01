"""Server-side PAYG tenant provisioning + provisioner-scoped tenant services.

``POST /v1/admin/tenants`` creates a shared-pool PAYG tenant and returns its
freshly generated agent (``cwa_``) and server (``svc_``) keys once.
``POST /v1/admin/tenants/{id}/topup``, ``GET /v1/admin/tenants/{id}/wallet``
and ``GET /v1/admin/tenants/{id}/usage`` let a server-side provisioner
(``apron-web``) start top-ups and read wallet / usage for a provisioned tenant
(``managed_by == "provisioner"``) without storing the customer key.

Bearer ``PROVISIONING_TOKEN`` only — never the ops token or a tenant API key,
and never mapped to an ops context. Returns 404 when ``PROVISIONING_TOKEN`` is
unset or tenancy is off (OSS mode), so the routes are indistinguishable from
missing paths there.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

import runtime
from auth import _enforce_provisioning_ip_limit, enforce_tenant_not_disabled
from billing import (
    TOPUP_MAX_CENTS,
    TOPUP_MIN_CENTS,
    BillingConfig,
    BillingError,
    StripeAPIError,
    load_config_from_env,
    start_topup_checkout,
)
from provisioning import (
    create_payg_tenant,
    provisioning_token_configured,
    provisioning_token_conflict,
    provisioning_token_valid,
)
from tenancy import Tenant
from usage import MeterRules, build_usage_report, parse_usage_bound
from wallet import WalletLedger, WalletLedgerError
from wallet_view import (
    DEFAULT_RECENT_LIMIT,
    MAX_RECENT_LIMIT,
    build_tenant_wallet_view,
)

router = APIRouter()

logger = logging.getLogger("computer.gateway.provisioning")

_security = HTTPBearer(auto_error=False)


class CreateTenantBody(BaseModel):
    email: str | None = Field(default=None, max_length=320)
    plan: str | None = Field(default=None, max_length=64)
    max_concurrent_leases: int | None = Field(default=None, strict=True, ge=1)
    max_lease_ttl_sec: int | None = Field(default=None, strict=True, ge=30)
    parked_ttl_sec: int | None = Field(default=None, strict=True, ge=30)
    max_recording_bytes: int | None = Field(default=None, strict=True, ge=1)


class TenantTopupBody(BaseModel):
    amount_cents: int = Field(
        strict=True,
        ge=TOPUP_MIN_CENTS,
        le=TOPUP_MAX_CENTS,
        description=(
            f"Top-up amount in US cents ({TOPUP_MIN_CENTS}..{TOPUP_MAX_CENTS})"
        ),
    )


def _require_provisioning_token(
    request: Request,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_security)],
) -> None:
    """404 when provisioning/tenancy is unavailable; else validate the token."""
    if runtime.tenants is None or not provisioning_token_configured():
        raise HTTPException(status_code=404, detail="Not Found")
    _enforce_provisioning_ip_limit(request)
    conflict = provisioning_token_conflict(
        runtime.tenants, ops_token=runtime.API_TOKEN
    )
    if conflict is not None:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": conflict,
                "code": "provisioning_misconfigured",
            },
        )
    token = ""
    if creds is not None and creds.scheme.lower() == "bearer":
        token = (creds.credentials or "").strip()
    if not provisioning_token_valid(token):
        raise HTTPException(
            status_code=401, detail="invalid or missing bearer token"
        )


def _require_shared_pool_tenant(tenant_id: str) -> Tenant:
    """Provisioner routes only act on provisioner-managed shared-pool tenants."""
    reg = runtime.tenants
    if reg is None:
        raise HTTPException(status_code=404, detail="Not Found")
    tenant = reg.get(tenant_id)
    if (
        tenant is None
        or not tenant.shared_pool
        or tenant.managed_by != "provisioner"
    ):
        raise HTTPException(status_code=404, detail="Not Found")
    return tenant


def _require_wallet_ledger() -> WalletLedger:
    ledger = runtime.wallet
    if ledger is None:
        raise HTTPException(
            status_code=404,
            detail={
                "ok": False,
                "error": "wallet disabled",
                "code": "wallet_disabled",
            },
        )
    return ledger


def _require_billing_config() -> BillingConfig:
    cfg = load_config_from_env()
    if cfg is None:
        raise HTTPException(status_code=404, detail="billing not configured")
    return cfg


@router.post("/v1/admin/tenants", tags=["provisioning"], status_code=201)
def create_tenant_endpoint(
    _auth: Annotated[None, Depends(_require_provisioning_token)],
    response: Response,
    body: Annotated[CreateTenantBody | None, Body()] = None,
) -> dict[str, Any]:
    """Create a shared-pool PAYG tenant; return its agent + server keys once."""
    body = body or CreateTenantBody()
    reg = runtime.tenants
    if reg is None:
        raise HTTPException(status_code=404, detail="Not Found")
    if reg.path is None:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": "tenant registry is not writable",
                "code": "provisioning_unavailable",
            },
        )
    try:
        tenant, api_key, server_key = create_payg_tenant(
            reg,
            email=body.email,
            plan=body.plan,
            max_concurrent_leases=body.max_concurrent_leases,
            max_lease_ttl_sec=body.max_lease_ttl_sec,
            parked_ttl_sec=body.parked_ttl_sec,
            max_recording_bytes=body.max_recording_bytes,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    response.headers["Cache-Control"] = "no-store"
    return {
        "tenant_id": tenant.id,
        "api_key": api_key,
        "server_key": server_key,
        "tenant": {
            "id": tenant.id,
            "email": tenant.email,
            "plan": tenant.plan,
            "shared_pool": tenant.shared_pool,
            "managed_by": tenant.managed_by,
            "seat_ids": sorted(tenant.seat_ids),
            "max_concurrent_leases": tenant.max_concurrent_leases,
            "max_lease_ttl_sec": tenant.max_lease_ttl_sec,
            "parked_ttl_sec": tenant.parked_ttl_sec,
            "max_recording_bytes": tenant.max_recording_bytes,
        },
    }


@router.post("/v1/admin/tenants/{tenant_id}/topup", tags=["provisioning"])
def tenant_topup_endpoint(
    tenant_id: str,
    _auth: Annotated[None, Depends(_require_provisioning_token)],
    response: Response,
    body: TenantTopupBody,
) -> dict[str, Any]:
    """Start a Stripe Checkout top-up for a provisioned shared-pool tenant."""
    tenant = _require_shared_pool_tenant(tenant_id)
    enforce_tenant_not_disabled(tenant.id, disabled=tenant.disabled)
    _require_wallet_ledger()
    cfg = _require_billing_config()
    try:
        session = start_topup_checkout(
            cfg,
            tenant_id=tenant.id,
            amount_cents=body.amount_cents,
            customer_id=tenant.stripe_customer_id,
            customer_email=tenant.email,
        )
    except (BillingError, StripeAPIError) as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    logger.info(
        "provisioning audit action=topup tenant=%s amount_cents=%s",
        tenant.id,
        body.amount_cents,
    )
    response.headers["Cache-Control"] = "no-store"
    return {
        "session_id": session["id"],
        "url": session["url"],
        "amount_cents": body.amount_cents,
        "tenant_id": tenant.id,
    }


@router.get("/v1/admin/tenants/{tenant_id}/wallet", tags=["provisioning"])
def tenant_wallet_endpoint(
    tenant_id: str,
    _auth: Annotated[None, Depends(_require_provisioning_token)],
    response: Response,
    recent_limit: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_RECENT_LIMIT,
            description="Recent ledger rows to include (newest last)",
        ),
    ] = DEFAULT_RECENT_LIMIT,
) -> dict[str, Any]:
    """Read the prepaid wallet for a provisioned shared-pool tenant."""
    tenant = _require_shared_pool_tenant(tenant_id)
    ledger = _require_wallet_ledger()
    try:
        payload = build_tenant_wallet_view(
            ledger, runtime.wallet_rates, tenant.id, recent_limit
        )
    except WalletLedgerError as e:
        logger.warning("wallet ledger unreadable: %s", e)
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": "wallet ledger unavailable",
                "code": "wallet_unavailable",
            },
        ) from e
    response.headers["Cache-Control"] = "no-store"
    return payload


@router.get("/v1/admin/tenants/{tenant_id}/usage", tags=["provisioning"])
def tenant_usage_endpoint(
    tenant_id: str,
    _auth: Annotated[None, Depends(_require_provisioning_token)],
    response: Response,
    from_: Annotated[
        str | None,
        Query(
            alias="from",
            description="Window start (ISO-8601; default: earliest ledger event)",
        ),
    ] = None,
    to: Annotated[
        str | None,
        Query(description="Window end (ISO-8601; default: now)"),
    ] = None,
) -> dict[str, Any]:
    """Usage report for a provisioned shared-pool tenant."""
    tenant = _require_shared_pool_tenant(tenant_id)
    try:
        from_dt = parse_usage_bound(from_, "from")
        to_dt = parse_usage_bound(to, "to")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if to_dt is None:
        to_dt = datetime.now(timezone.utc)
    events = runtime.usage_ledger.load() if runtime.usage_ledger is not None else []
    if from_dt is None:
        from_dt = min((e.ts for e in events), default=to_dt)
    if from_dt > to_dt:
        raise HTTPException(status_code=400, detail="'from' must be <= 'to'")
    response.headers["Cache-Control"] = "no-store"
    return build_usage_report(
        events,
        tenant_id=tenant.id,
        from_dt=from_dt,
        to_dt=to_dt,
        rules=MeterRules.from_env(),
    )
