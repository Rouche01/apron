"""Prepaid wallet read endpoint (``GET /v1/wallet``).

A tenant reads its own balance, low-balance flag, charge cursor and recent
ledger rows; ops gets a per-tenant balance summary and may filter to one
tenant with ``?tenant_id=``. Returns 404 ``wallet_disabled`` unless the wallet
ledger is enabled (``WALLET_ENABLED=1``) — self-host / OSS is unchanged.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query

import runtime
from auth import TenantDep
from wallet import WalletLedgerError
from wallet_view import (
    DEFAULT_RECENT_LIMIT,
    MAX_RECENT_LIMIT,
    build_tenant_wallet_view,
    low_balance_threshold_micro,
    money_fields,
)

router = APIRouter()

logger = logging.getLogger("computer.gateway.wallet")


@router.get("/v1/wallet", tags=["wallet"])
def get_wallet_endpoint(
    ctx: TenantDep,
    tenant_id: Annotated[
        str | None,
        Query(
            description="Tenant filter (ops only; tenants always see themselves)"
        ),
    ] = None,
    recent_limit: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_RECENT_LIMIT,
            description="Recent ledger rows to include (newest last)",
        ),
    ] = DEFAULT_RECENT_LIMIT,
) -> dict[str, Any]:
    """Prepaid wallet balance, low-balance flag, cursor + recent ledger rows.

    Tenant keys see only their own wallet; ops sees all tenants as a summary
    list and may filter with ``tenant_id``. 404 when the wallet is disabled
    (``WALLET_ENABLED`` unset) or when a tenant asks for another tenant.
    """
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

    requested = (tenant_id or "").strip() or None
    target: str | None
    if ctx.is_ops:
        target = requested
    else:
        if requested is not None and requested != ctx.id:
            raise HTTPException(status_code=404, detail="wallet not found")
        target = ctx.id
        if target is None:
            raise HTTPException(status_code=404, detail="wallet not found")

    rates = runtime.wallet_rates

    try:
        if target is None:
            # Ops without tenant_id: summary list from ledger balances.
            low_threshold_micro = low_balance_threshold_micro(rates)
            tenants = []
            for tid, balance in sorted(ledger.balances().items()):
                row: dict[str, object] = {"tenant_id": tid}
                row.update(money_fields(balance))
                row["low_balance"] = balance < low_threshold_micro
                tenants.append(row)
            return {"tenants": tenants}

        return build_tenant_wallet_view(ledger, rates, target, recent_limit)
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
