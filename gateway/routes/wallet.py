"""Prepaid wallet read endpoint (``GET /v1/wallet``).

A tenant reads its own balance, low-balance flag, charge cursor and recent
ledger rows; ops gets a per-tenant balance summary and may filter to one
tenant with ``?tenant_id=``. Returns 404 ``wallet_disabled`` unless the wallet
ledger is enabled (``WALLET_ENABLED=1``) — self-host / OSS is unchanged.

Auth helpers still live in :mod:`app`, so the router is built by a factory
that receives them as callables (new route groups live under
``gateway/routes/``; see AGENTS.md).
"""

import logging
from typing import Annotated, Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query

from tenancy import TenantContext
from usage import _fmt_dt
from wallet import WalletLedger, WalletLedgerError, format_usd, micro_usd_to_cents
from wallet_rating import WalletRates

logger = logging.getLogger("computer.gateway.wallet")

DEFAULT_RECENT_LIMIT = 50
MAX_RECENT_LIMIT = 200


def _money_fields(balance_micro_usd: int) -> dict[str, int | str]:
    return {
        "balance_micro_usd": balance_micro_usd,
        "balance_cents": micro_usd_to_cents(balance_micro_usd),
        "balance_usd": format_usd(balance_micro_usd),
    }


def build_wallet_router(
    *,
    require_tenant: Callable[..., TenantContext],
    get_wallet: Callable[[], WalletLedger | None],
    get_rates: Callable[[], WalletRates | None],
) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/wallet", tags=["wallet"])
    def get_wallet_endpoint(
        # Eagerly evaluated (no `__future__` annotations) so FastAPI resolves
        # this closure-bound Depends(require_tenant) inside the factory.
        ctx: Annotated[TenantContext, Depends(require_tenant)],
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
        ledger = get_wallet()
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

        rates = get_rates()
        low_threshold_micro = (
            rates.low_balance_micro_usd()
            if rates is not None
            else WalletRates().low_balance_micro_usd()
        )

        try:
            if target is None:
                # Ops without tenant_id: summary list from ledger balances.
                tenants = []
                for tid, balance in sorted(ledger.balances().items()):
                    row: dict[str, object] = {"tenant_id": tid}
                    row.update(_money_fields(balance))
                    row["low_balance"] = balance < low_threshold_micro
                    tenants.append(row)
                return {"tenants": tenants}

            balance = ledger.balance_micro_usd(target)
            low_balance = balance < low_threshold_micro
            if low_balance:
                logger.warning(
                    "wallet low balance tenant=%s balance_micro_usd=%s "
                    "threshold_micro_usd=%s",
                    target,
                    balance,
                    low_threshold_micro,
                )
            cursor = ledger.last_charge_period_end(target)
            recent = [
                event.to_json_dict()
                for event in ledger.recent(target, limit=recent_limit)
            ]
            return {
                "tenant_id": target,
                "balance_micro_usd": balance,
                "balance_cents": micro_usd_to_cents(balance),
                "balance_usd": format_usd(balance),
                "low_balance": low_balance,
                "low_balance_threshold_usd": format_usd(low_threshold_micro),
                "cursor": _fmt_dt(cursor) if cursor is not None else None,
                "recent": recent,
            }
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

    return router
