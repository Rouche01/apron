"""Rate wallet usage from the usage ledger and charge it to the wallet ledger.

:mod:`wallet` is the pure ledger (append-only events, integer micro-USD);
:mod:`usage` is the pure meter report. This module is the bridge the reaper
calls: it prices a tenant's billable usage for the window since that tenant's
charge cursor and appends one ``charge`` row.

Pricing (:func:`compute_charge`) is deterministic money math in
:class:`~decimal.Decimal` — each component (active desktop, active phone,
parked desktop, parked phone, storage) is converted to micro-USD and rounded
half-up independently, then summed. Parked seconds arrive already weighted by
the meter rules (free grace + ``PARKED_RATE_FACTOR``), so they are priced at
the seat kind's active hourly rate.

Storage is prorated over the charge window:

    bytes / 1024**3 * storage_usd_per_gb_month * window_sec / (30 * 86400)

i.e. GB = 1024**3 bytes and a month = 30 days. Values are estimates until
invoice-less wallet billing settles on real rates.

Cursor semantics: the charge cursor is the latest ``charge`` row's
``period_end``, or — before the first charge — the tenant's earliest wallet
event (so usage from before the tenant ever had a wallet is never
backfilled). Windows tile ``(cursor, now]``. A window priced at zero is
skipped with no row, so the cursor advances only when there is something to
charge; the next window then re-covers that idle span.

See .pi/plans/payg-wallet-billing.md (Phase 5).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Iterable, Sequence

from usage import (
    MeterRules,
    UsageLedger,
    _norm_dt,
    build_usage_report,
)
from wallet import (
    MICRO_PER_USD,
    WalletEvent,
    WalletLedger,
    charge_idempotency_key,
)

logger = logging.getLogger("computer.gateway.wallet_rating")

SECONDS_PER_HOUR = 3600
BYTES_PER_GB = 1024**3
DAYS_PER_MONTH = 30
SECONDS_PER_MONTH = DAYS_PER_MONTH * 86400

DEFAULT_LOW_BALANCE_USD = "1.00"
DEFAULT_MIN_LEASE_RESERVE_USD = "0"
DEFAULT_CHARGE_INTERVAL_SEC = 60


def _env_decimal(name: str, default: str) -> Decimal:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return Decimal(default)
    try:
        value = Decimal(raw)
    except InvalidOperation as e:
        raise ValueError(f"{name} must be a USD amount, got {raw!r}") from e
    if not value.is_finite() or value < 0:
        raise ValueError(
            f"{name} must be a non-negative finite USD amount, got {raw!r}"
        )
    return value


def _env_int_ge_one(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as e:
        raise ValueError(f"{name} must be an integer >= 1, got {raw!r}") from e
    if value < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {raw!r}")
    return value


@dataclass(frozen=True)
class WalletRates:
    """Wallet pricing + thresholds (gateway env; see plan "Rates env")."""

    desktop_usd_per_hour: Decimal = Decimal("0")
    phone_usd_per_hour: Decimal = Decimal("0")
    storage_usd_per_gb_month: Decimal = Decimal("0")
    low_balance_usd: Decimal = Decimal(DEFAULT_LOW_BALANCE_USD)
    min_lease_reserve_usd: Decimal = Decimal(DEFAULT_MIN_LEASE_RESERVE_USD)
    charge_interval_sec: int = DEFAULT_CHARGE_INTERVAL_SEC

    @classmethod
    def from_env(cls) -> "WalletRates":
        """Load rates/thresholds from env.

        Unset rate variables price at zero; an invalid value raises
        ``ValueError`` so misconfigured money settings fail loudly.
        """
        return cls(
            desktop_usd_per_hour=_env_decimal("WALLET_RATE_DESKTOP_USD_PER_HOUR", "0"),
            phone_usd_per_hour=_env_decimal("WALLET_RATE_PHONE_USD_PER_HOUR", "0"),
            storage_usd_per_gb_month=_env_decimal(
                "WALLET_RATE_STORAGE_USD_PER_GB_MONTH", "0"
            ),
            low_balance_usd=_env_decimal(
                "WALLET_LOW_BALANCE_USD", DEFAULT_LOW_BALANCE_USD
            ),
            min_lease_reserve_usd=_env_decimal(
                "WALLET_MIN_LEASE_RESERVE_USD", DEFAULT_MIN_LEASE_RESERVE_USD
            ),
            charge_interval_sec=_env_int_ge_one(
                "WALLET_CHARGE_INTERVAL_SEC", DEFAULT_CHARGE_INTERVAL_SEC
            ),
        )

    def low_balance_micro_usd(self) -> int:
        return _usd_to_micro(self.low_balance_usd)

    def min_lease_reserve_micro_usd(self) -> int:
        return _usd_to_micro(self.min_lease_reserve_usd)


def _usd_to_micro(value: Decimal) -> int:
    return int((value * MICRO_PER_USD).to_integral_value(rounding=ROUND_HALF_UP))


def _component_micro(usd: Decimal) -> int:
    """One priced component in integer micro-USD (half-up, never negative)."""
    micro = _usd_to_micro(usd)
    return micro if micro > 0 else 0


def compute_charge(
    *,
    rates: WalletRates,
    active_desktop_sec: float = 0.0,
    active_phone_sec: float = 0.0,
    parked_desktop_sec: float = 0.0,
    parked_phone_sec: float = 0.0,
    storage_bytes: int = 0,
    window_sec: float = 0.0,
) -> tuple[int, dict[str, int]]:
    """Price one charge window.

    Returns ``(amount_micro_usd, breakdown)`` where ``amount_micro_usd`` is
    signed (``<= 0``, the deduction) and ``breakdown`` holds the positive
    micro-USD component amounts (non-zero entries only; they sum to
    ``-amount_micro_usd``).

    Parked seconds are already grace/factor-weighted by the meter rules and
    bill at the seat kind's active hourly rate.
    """
    hourly = {
        "active_desktop": (rates.desktop_usd_per_hour, active_desktop_sec),
        "active_phone": (rates.phone_usd_per_hour, active_phone_sec),
        "parked_desktop": (rates.desktop_usd_per_hour, parked_desktop_sec),
        "parked_phone": (rates.phone_usd_per_hour, parked_phone_sec),
    }
    breakdown: dict[str, int] = {}
    for name, (rate_per_hour, seconds) in hourly.items():
        sec = Decimal(str(max(0.0, float(seconds))))
        if sec <= 0 or rate_per_hour <= 0:
            continue
        micro = _component_micro(rate_per_hour * sec / SECONDS_PER_HOUR)
        if micro > 0:
            breakdown[name] = micro

    bytes_ = max(0, int(storage_bytes))
    window = Decimal(str(max(0.0, float(window_sec))))
    if bytes_ > 0 and rates.storage_usd_per_gb_month > 0 and window > 0:
        micro = _component_micro(
            rates.storage_usd_per_gb_month
            * Decimal(bytes_)
            / Decimal(BYTES_PER_GB)
            * window
            / Decimal(SECONDS_PER_MONTH)
        )
        if micro > 0:
            breakdown["storage"] = micro

    total = sum(breakdown.values())
    return -total, breakdown


def _charge_cursor(events: Sequence[WalletEvent]) -> datetime | None:
    """Window start for the next charge from one tenant's wallet events.

    Latest charge ``period_end``, else the earliest event timestamp (never
    backfill usage from before the tenant had a wallet). ``None`` when the
    tenant has no wallet events at all.
    """
    charge_ends = [
        e.period_end for e in events if e.kind == "charge" and e.period_end
    ]
    if charge_ends:
        return max(charge_ends)
    return min((e.ts for e in events), default=None)


def charge_due(
    *,
    wallet: WalletLedger,
    usage: UsageLedger,
    rates: WalletRates,
    tenant_ids: Iterable[str] | None = None,
    now: datetime | None = None,
    usage_rules: MeterRules | None = None,
) -> list[WalletEvent]:
    """Append one ``charge`` per tenant with priced usage since its cursor.

    Reaper entry point: never raises for a single tenant (failures are
    logged and the next tenant proceeds). Zero-amount windows append nothing.
    """
    end = _norm_dt(now or datetime.now(timezone.utc))
    tenants = (
        list(tenant_ids)
        if tenant_ids is not None
        else sorted(wallet.balances())
    )
    usage_events = usage.load()
    # One wallet-ledger read per cycle; cursors are derived from this list.
    wallet_events_by_tenant: dict[str, list[WalletEvent]] = {}
    for ev in wallet.load():
        wallet_events_by_tenant.setdefault(ev.tenant_id, []).append(ev)
    charged: list[WalletEvent] = []
    for tenant in tenants:
        try:
            cursor = _charge_cursor(wallet_events_by_tenant.get(tenant, []))
            if cursor is None or end <= cursor:
                continue
            report = build_usage_report(
                usage_events,
                tenant_id=tenant,
                from_dt=cursor,
                to_dt=end,
                rules=usage_rules,
            )
            by_kind = report["by_kind"]
            desktop = by_kind.get("desktop", {})
            phone = by_kind.get("phone", {})
            storage = report["storage"]
            storage_bytes = int(storage["recordings_bytes"]) + int(
                storage["workspaces_bytes"]
            )
            amount, breakdown = compute_charge(
                rates=rates,
                active_desktop_sec=desktop.get("billable_active", 0.0),
                active_phone_sec=phone.get("billable_active", 0.0),
                parked_desktop_sec=desktop.get("billable_parked", 0.0),
                parked_phone_sec=phone.get("billable_parked", 0.0),
                storage_bytes=storage_bytes,
                window_sec=(end - cursor).total_seconds(),
            )
            if amount == 0:
                continue
            event = WalletEvent(
                ts=end,
                kind="charge",
                tenant_id=tenant,
                amount_micro_usd=amount,
                idempotency_key=charge_idempotency_key(tenant, end),
                period_start=cursor,
                period_end=end,
                billable_active_sec=float(report["billable_active_seconds"]),
                billable_parked_sec=float(report["billable_parked_seconds"]),
                storage_bytes=storage_bytes,
                breakdown=breakdown,
            )
            if wallet.append(event):
                charged.append(event)
        except Exception as e:
            logger.warning("wallet charge failed tenant=%s: %s", tenant, e)
            continue
    return charged
