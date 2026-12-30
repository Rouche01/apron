"""Credit prepaid wallet top-ups from Stripe Checkout webhook objects.

Stripe I/O stays in :mod:`billing`; this module owns the *credit* half of a
wallet top-up: validate the ``checkout.session.*`` object, then append one
``topup`` row keyed on the Checkout session id so webhook replays never
double-credit.

Wallet I/O is delegated to :class:`wallet.WalletLedger`, whose ``append``
returns ``False`` for a key already in the ledger (in-process or pre-restart).
`credit_wallet_topup` therefore returns the appended event for a fresh credit
and ``None`` for a duplicate or an unpaid session — the caller acks both with
200.

See .pi/plans/payg-wallet-billing.md (Phase 6).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from billing import TOPUP_CURRENCY, TOPUP_METADATA_KIND, BillingError
from tenancy import TenantRegistry
from wallet import (
    WalletEvent,
    WalletLedger,
    cents_to_micro_usd,
    topup_idempotency_key,
)

logger = logging.getLogger("computer.gateway.wallet_topup")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _payment_intent_id(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        return str(value.get("id") or "").strip() or None
    return None


def credit_wallet_topup(
    obj: dict[str, Any],
    *,
    wallet: WalletLedger,
    tenants: TenantRegistry,
    now: datetime | None = None,
) -> WalletEvent | None:
    """Credit one paid wallet top-up Checkout session; ``None`` when not applied.

    Raises :class:`billing.BillingError` when the object is not a wallet top-up
    or is malformed (bad metadata, unknown tenant, non-USD, bad amount). An
    unpaid session is a no-op (``None``): Stripe sends ``checkout.session.
    completed`` for delayed payment methods before the money settles, and the
    later ``checkout.session.async_payment_succeeded`` delivers the credit.
    """
    meta = obj.get("metadata")
    meta = meta if isinstance(meta, dict) else {}
    if str(meta.get("kind") or "").strip() != TOPUP_METADATA_KIND:
        raise BillingError("checkout session is not a wallet topup")
    mode = obj.get("mode")
    if mode is not None and str(mode) != "payment":
        raise BillingError("wallet topup session must be mode=payment")
    tenant_id = str(meta.get("tenant_id") or "").strip()
    if not tenant_id:
        raise BillingError("checkout session metadata.tenant_id missing")
    if tenants is None or tenants.get(tenant_id) is None:
        raise BillingError(f"unknown tenant for wallet topup: {tenant_id!r}")

    if str(obj.get("payment_status") or "").strip().lower() != "paid":
        return None

    amount_total = obj.get("amount_total")
    if (
        isinstance(amount_total, bool)
        or not isinstance(amount_total, int)
        or amount_total <= 0
    ):
        raise BillingError(
            f"checkout session amount_total must be a positive integer cents amount"
            f" (got {amount_total!r})"
        )
    currency = str(obj.get("currency") or TOPUP_CURRENCY).strip().lower()
    if currency != TOPUP_CURRENCY:
        raise BillingError(f"unsupported wallet topup currency: {currency!r}")
    session_id = str(obj.get("id") or "").strip()
    if not session_id:
        raise BillingError("checkout session id missing for wallet topup")

    event = WalletEvent(
        ts=now or _utcnow(),
        kind="topup",
        tenant_id=tenant_id,
        amount_micro_usd=cents_to_micro_usd(amount_total),
        idempotency_key=topup_idempotency_key(session_id),
        currency=TOPUP_CURRENCY,
        stripe_session_id=session_id,
        stripe_payment_intent=_payment_intent_id(obj.get("payment_intent")),
    )
    if not wallet.append(event):
        logger.info(
            "wallet topup duplicate ignored tenant=%s session=%s",
            tenant_id,
            session_id,
        )
        return None
    logger.info(
        "wallet topup credited tenant=%s amount_cents=%s session=%s",
        tenant_id,
        amount_total,
        session_id,
    )
    return event
