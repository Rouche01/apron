"""Per-tenant prepaid wallet payload builder.

Shared by ``GET /v1/wallet`` (tenant/ops-filtered reads) and the
provisioner-only ``GET /v1/admin/tenants/{tenant_id}/wallet`` route.
"""

from __future__ import annotations

import logging
from typing import Any

from usage import _fmt_dt
from wallet import WalletLedger, format_usd, micro_usd_to_cents
from wallet_rating import WalletRates

logger = logging.getLogger("computer.gateway.wallet")

DEFAULT_RECENT_LIMIT = 50
MAX_RECENT_LIMIT = 200


def money_fields(balance_micro_usd: int) -> dict[str, int | str]:
    """Balance fields shared by tenant views and the ops summary list."""
    return {
        "balance_micro_usd": balance_micro_usd,
        "balance_cents": micro_usd_to_cents(balance_micro_usd),
        "balance_usd": format_usd(balance_micro_usd),
    }


def low_balance_threshold_micro(rates: WalletRates | None) -> int:
    """Effective low-balance threshold in micro-USD (defaults when rates unset)."""
    if rates is not None:
        return rates.low_balance_micro_usd()
    return WalletRates().low_balance_micro_usd()


def build_tenant_wallet_view(
    ledger: WalletLedger,
    rates: WalletRates | None,
    tenant_id: str,
    recent_limit: int = DEFAULT_RECENT_LIMIT,
) -> dict[str, Any]:
    """Per-tenant wallet payload: balance, low-balance flag, cursor, recent rows.

    ``WalletLedgerError`` from an unreadable ledger propagates to the caller.
    """
    low_threshold_micro = low_balance_threshold_micro(rates)
    balance = ledger.balance_micro_usd(tenant_id)
    low_balance = balance < low_threshold_micro
    if low_balance:
        logger.warning(
            "wallet low balance tenant=%s balance_micro_usd=%s "
            "threshold_micro_usd=%s",
            tenant_id,
            balance,
            low_threshold_micro,
        )
    cursor = ledger.last_charge_period_end(tenant_id)
    recent = [
        event.to_json_dict()
        for event in ledger.recent(tenant_id, limit=recent_limit)
    ]
    return {
        "tenant_id": tenant_id,
        "balance_micro_usd": balance,
        "balance_cents": micro_usd_to_cents(balance),
        "balance_usd": format_usd(balance),
        "low_balance": low_balance,
        "low_balance_threshold_usd": format_usd(low_threshold_micro),
        "cursor": _fmt_dt(cursor) if cursor is not None else None,
        "recent": recent,
    }
