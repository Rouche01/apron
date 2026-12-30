"""Append-only prepaid wallet ledger (pay-as-you-go billing).

Mirrors :mod:`usage`: one JSONL file under a mounted dir, single writer lock,
survives restart. The ledger stores *events* (top-ups, usage charges, manual
adjustments); the balance is the sum of the events per tenant.

Ledger location: ``$USAGE_DIR/wallet.jsonl`` (default ``$POOL_STATE_DIR/usage``
when ``USAGE_DIR`` is unset, alongside the usage ledger). Disabled unless
``WALLET_ENABLED=1`` (an explicit ``root`` always enables — tests). Self-host /
OSS is unchanged when unset.

Accounting unit: integer **micro-USD** (``1 USD = 1_000_000`` micro-USD). No
floats are ever stored as money; USD inputs are converted once, deterministically
(round half-up, see :func:`usd_to_micro_usd`), Stripe cent amounts map to
``1 cent = 10_000`` micro-USD, and display rounding happens only at read time.

Idempotency: every event carries an ``idempotency_key`` that is unique for the
life of the ledger. Appending a key that was already written (in this process
or before a restart) is a no-op. Key shapes come from the helpers below:
top-ups key on the Stripe payment object id, charges key on tenant + period end.

See .pi/plans/payg-wallet-billing.md (Phase 5).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

# Intentional coupling: wallet rows use the exact same timestamp formatting /
# parsing as usage rows so charge window ends and idempotency keys line up.
from usage import _fmt_dt, _norm_dt, _parse_dt, resolve_usage_dir

logger = logging.getLogger("computer.gateway.wallet")

WALLET_FILE = "wallet.jsonl"

MICRO_PER_USD = 1_000_000
MICRO_PER_CENT = 10_000

EventKind = Literal["topup", "charge", "adjust"]
EVENT_KINDS = ("topup", "charge", "adjust")

DEFAULT_CURRENCY = "usd"
_SUPPORTED_CURRENCIES = ("usd",)

_ENABLED_TRUE = ("1", "true", "yes", "on")


class WalletLedgerError(RuntimeError):
    """Raised when the wallet ledger exists but cannot be read safely.

    Failing closed matters for money: treating an unreadable ledger as empty
    would zero every balance and bypass idempotency (a replayed top-up could
    credit twice).
    """


# Process-wide per-path locks so two WalletLedger instances for the same file
# cannot race the dedupe (items 2/3 construct them independently).
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def wallet_enabled() -> bool:
    raw = os.environ.get("WALLET_ENABLED", "").strip().lower()
    return raw in _ENABLED_TRUE


# --- Money helpers (integer micro-USD; deterministic half-up rounding) -----


def _check_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    return value


def usd_to_micro_usd(value: str | int | float | Decimal) -> int:
    """Convert a USD amount to integer micro-USD (round half-up).

    Floats go through ``Decimal(str(value))`` so ``0.1 + 0.2``-style binary
    noise never leaks into stored amounts. Rounding is ``ROUND_HALF_UP`` —
    ties round away from zero, deliberately *not* Python's built-in banker's
    rounding, so ``2.5`` micro-USD becomes ``3`` and ``0.5`` becomes ``1``.
    """
    if isinstance(value, bool):
        raise ValueError(f"USD amount must be a number, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    else:
        try:
            dec = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as e:
            raise ValueError(f"invalid USD amount: {value!r}") from e
    if not dec.is_finite():
        raise ValueError(f"invalid USD amount: {value!r}")
    try:
        scaled = (dec * MICRO_PER_USD).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    except InvalidOperation as e:
        raise ValueError(f"USD amount out of range: {value!r}") from e
    return int(scaled)


def cents_to_micro_usd(cents: int | str) -> int:
    """Stripe cent amount -> micro-USD (``1 cent = 10_000`` micro-USD)."""
    if isinstance(cents, bool):
        raise ValueError(f"cents must be an integer, got {cents!r}")
    if isinstance(cents, str):
        try:
            cents = int(cents.strip())
        except ValueError as e:
            raise ValueError(f"invalid cents amount: {cents!r}") from e
    return _check_int(cents, "cents") * MICRO_PER_CENT


def micro_usd_to_cents(micro_usd: int) -> int:
    """Micro-USD -> cents for display, rounding half away from zero."""
    m = _check_int(micro_usd, "micro_usd")
    sign = -1 if m < 0 else 1
    return sign * ((abs(m) + (MICRO_PER_CENT // 2)) // MICRO_PER_CENT)


def format_usd(micro_usd: int, *, places: int = 6) -> str:
    """Micro-USD -> USD decimal string (no currency symbol).

    ``places`` defaults to 6 so the string round-trips the micro-USD integer
    exactly; pass ``places=2`` for a cents-style display (half away from zero).
    """
    if places < 0:
        raise ValueError(f"places must be >= 0, got {places!r}")
    m = _check_int(micro_usd, "micro_usd")
    sign = "-" if m < 0 else ""
    m = abs(m)
    if places == 0:
        rounded = (m + (MICRO_PER_USD // 2)) // MICRO_PER_USD
        return (sign if rounded else "") + str(rounded)
    if places >= 6:
        whole, frac = divmod(m, MICRO_PER_USD)
        frac_str = f"{frac:06d}" + "0" * (places - 6)
        return f"{sign}{whole}.{frac_str}"
    unit = 10 ** (6 - places)
    rounded = (m + (unit // 2)) // unit
    whole, frac = divmod(rounded, 10**places)
    if rounded == 0:
        sign = ""  # never render "-0.00"
    return f"{sign}{whole}.{frac:0{places}d}"


# --- Idempotency key shapes ------------------------------------------------


def topup_idempotency_key(stripe_object_id: str) -> str:
    """Key a top-up on its Stripe payment object id.

    Pass the stable id of the payment that produced the credit (Checkout
    ``checkout.session.id`` preferred, else ``payment_intent`` id). Use one id
    shape per payment path: a session id and a payment intent id for the same
    payment are different keys.
    """
    ref = str(stripe_object_id or "").strip()
    if not ref:
        raise ValueError("stripe_object_id must be non-empty")
    return f"topup:stripe:{ref}"


def charge_idempotency_key(tenant_id: str, period_end: datetime) -> str:
    """Key a charge on tenant + billing window end: ``charge:<tenant>:<iso>``.

    The window end is formatted UTC ISO-8601 (``...Z``), the same instant the
    cursor helpers read back from charge events.
    """
    tid = str(tenant_id or "").strip()
    if not tid:
        raise ValueError("tenant_id must be non-empty")
    if not isinstance(period_end, datetime):
        raise ValueError(f"period_end must be a datetime, got {period_end!r}")
    return f"charge:{tid}:{_fmt_dt(period_end)}"


# --- Ledger rows -----------------------------------------------------------


@dataclass(frozen=True)
class WalletEvent:
    """One wallet ledger row.

    ``amount_micro_usd`` is signed: top-ups are positive credits, charges are
    non-positive deductions, adjustments may go either way. Kind-specific
    fields (Stripe ids / charge window + breakdown / adjustment reason) are
    ``None``/zero when they do not apply.
    """

    ts: datetime
    kind: EventKind
    tenant_id: str
    amount_micro_usd: int
    idempotency_key: str
    currency: str = DEFAULT_CURRENCY
    # topup
    stripe_session_id: str | None = None
    stripe_payment_intent: str | None = None
    # charge
    period_start: datetime | None = None
    period_end: datetime | None = None
    billable_active_sec: float = 0.0
    billable_parked_sec: float = 0.0
    storage_bytes: int = 0
    breakdown: dict[str, int] = field(default_factory=dict)
    # adjust
    reason: str | None = None
    actor: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in EVENT_KINDS:
            raise ValueError(f"unknown wallet event kind: {self.kind!r}")
        if not isinstance(self.tenant_id, str) or not self.tenant_id.strip():
            raise ValueError("wallet event requires a non-empty tenant_id")
        if not isinstance(self.idempotency_key, str) or not self.idempotency_key.strip():
            raise ValueError("wallet event requires a non-empty idempotency_key")
        _check_int(self.amount_micro_usd, "amount_micro_usd")
        for bk, bv in (self.breakdown or {}).items():
            _check_int(bv, f"breakdown[{bk!r}]")
        if self.kind == "topup" and self.amount_micro_usd <= 0:
            raise ValueError("topup amount_micro_usd must be > 0")
        if self.kind == "charge" and self.amount_micro_usd > 0:
            raise ValueError("charge amount_micro_usd must be <= 0")
        if self.kind == "charge" and self.period_end is None:
            raise ValueError("charge event requires period_end")
        currency = str(self.currency or "").strip().lower()
        if not currency:
            raise ValueError("wallet event requires a currency")
        if currency not in _SUPPORTED_CURRENCIES:
            raise ValueError(f"unsupported wallet currency: {currency!r}")
        if not isinstance(self.ts, datetime):
            raise ValueError(f"wallet event ts must be a datetime, got {self.ts!r}")
        if self.period_start is not None and not isinstance(
            self.period_start, datetime
        ):
            raise ValueError("wallet event period_start must be a datetime")
        if self.period_end is not None and not isinstance(self.period_end, datetime):
            raise ValueError("wallet event period_end must be a datetime")
        object.__setattr__(self, "currency", currency)
        object.__setattr__(self, "ts", _norm_dt(self.ts))
        object.__setattr__(
            self,
            "period_start",
            _norm_dt(self.period_start) if self.period_start is not None else None,
        )
        object.__setattr__(
            self,
            "period_end",
            _norm_dt(self.period_end) if self.period_end is not None else None,
        )

    def to_json_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "ts": _fmt_dt(self.ts),
            "kind": self.kind,
            "tenant_id": self.tenant_id,
            "amount_micro_usd": int(self.amount_micro_usd),
            "currency": self.currency,
            "idempotency_key": self.idempotency_key,
        }
        if self.kind == "topup":
            row["stripe_session_id"] = self.stripe_session_id
            row["stripe_payment_intent"] = self.stripe_payment_intent
        elif self.kind == "charge":
            row["period_start"] = (
                _fmt_dt(self.period_start) if self.period_start is not None else None
            )
            row["period_end"] = (
                _fmt_dt(self.period_end) if self.period_end is not None else None
            )
            row["billable_active_sec"] = round(float(self.billable_active_sec), 3)
            row["billable_parked_sec"] = round(float(self.billable_parked_sec), 3)
            row["storage_bytes"] = int(self.storage_bytes)
            row["breakdown"] = {
                str(k): v for k, v in (self.breakdown or {}).items()
            }
        else:
            row["reason"] = self.reason
            row["actor"] = self.actor
        return row

    @classmethod
    def from_json_dict(cls, raw: dict[str, Any]) -> "WalletEvent | None":
        if not isinstance(raw, dict):
            return None
        kind = str(raw.get("kind") or "").strip()
        if kind not in EVENT_KINDS:
            return None
        ts = _parse_dt(raw.get("ts"))
        if ts is None:
            return None
        tenant_id = raw.get("tenant_id")
        if tenant_id is None or not str(tenant_id).strip():
            return None
        amount = raw.get("amount_micro_usd")
        if isinstance(amount, bool) or not isinstance(amount, int):
            return None
        key = str(raw.get("idempotency_key") or "").strip()
        if not key:
            return None
        currency = str(raw.get("currency") or DEFAULT_CURRENCY)
        try:
            if kind == "topup":
                return cls(
                    ts=ts,
                    kind="topup",
                    tenant_id=str(tenant_id),
                    amount_micro_usd=amount,
                    idempotency_key=key,
                    currency=currency,
                    stripe_session_id=_opt_str(raw.get("stripe_session_id")),
                    stripe_payment_intent=_opt_str(raw.get("stripe_payment_intent")),
                )
            if kind == "charge":
                period_end = _parse_dt(raw.get("period_end"))
                if period_end is None:
                    return None
                return cls(
                    ts=ts,
                    kind="charge",
                    tenant_id=str(tenant_id),
                    amount_micro_usd=amount,
                    idempotency_key=key,
                    currency=currency,
                    period_start=_parse_dt(raw.get("period_start")),
                    period_end=period_end,
                    billable_active_sec=_float_or_zero(raw.get("billable_active_sec")),
                    billable_parked_sec=_float_or_zero(
                        raw.get("billable_parked_sec")
                    ),
                    storage_bytes=_int_or_zero(raw.get("storage_bytes")),
                    breakdown=_micro_dict(raw.get("breakdown")),
                )
            return cls(
                ts=ts,
                kind="adjust",
                tenant_id=str(tenant_id),
                amount_micro_usd=amount,
                idempotency_key=key,
                currency=currency,
                reason=_opt_str(raw.get("reason")),
                actor=_opt_str(raw.get("actor")),
            )
        except ValueError:
            return None


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int_or_zero(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _float_or_zero(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _micro_dict(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in value.items():
        if isinstance(v, bool) or not isinstance(v, int):
            continue
        out[str(k)] = v
    return out


class WalletLedger:
    """Append-only JSONL wallet ledger under ``root`` (single-writer lock)."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / WALLET_FILE
        self._lock = _lock_for(self.path)

    @classmethod
    def from_env(cls, root: str | Path | None = None) -> "WalletLedger | None":
        if root is None and not wallet_enabled():
            return None
        path = resolve_usage_dir(root)
        if path is None:
            logger.warning(
                "WALLET_ENABLED=1 but USAGE_DIR/POOL_STATE_DIR unset; "
                "wallet ledger disabled"
            )
            return None
        ledger = cls(path)
        logger.info("wallet ledger enabled path=%s", ledger.path)
        return ledger

    def _read_events_unlocked(self) -> list[WalletEvent]:
        if not self.path.is_file():
            return []
        try:
            # errors="replace": one torn multibyte char must not make the whole
            # file undecodable; line-level JSON parsing drops just that row.
            text = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            raise WalletLedgerError(
                f"wallet ledger unreadable: {self.path}: {e}"
            ) from e
        events: list[WalletEvent] = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            raw = line.strip()
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(
                    "wallet ledger corrupt line %s at %s; skipped", lineno, self.path
                )
                continue
            event = WalletEvent.from_json_dict(data)
            if event is not None:
                events.append(event)
            else:
                logger.warning(
                    "wallet ledger invalid row %s at %s; skipped", lineno, self.path
                )
        return events

    def _seen_keys_unlocked(self) -> set[str]:
        return {e.idempotency_key for e in self._read_events_unlocked()}

    def append(self, event: WalletEvent) -> bool:
        """Append one JSON line; returns False if the idempotency key was seen.

        Seen keys are derived from the ledger file under the write lock, so
        duplicates are rejected across restarts as well as within a process.
        """
        if not isinstance(event, WalletEvent):
            raise TypeError(f"expected WalletEvent, got {type(event).__name__}")
        line = json.dumps(
            event.to_json_dict(), separators=(",", ":"), ensure_ascii=False
        )
        with self._lock:
            if event.idempotency_key in self._seen_keys_unlocked():
                return False
            self.root.mkdir(parents=True, exist_ok=True)
            # A crash mid-write can leave the last line unterminated; writing
            # onto it would merge the new event into an unparseable row and
            # silently lose the credit/charge while returning True.
            needs_nl = False
            if self.path.is_file():
                with open(self.path, "rb") as r:
                    r.seek(0, os.SEEK_END)
                    if r.tell() > 0:
                        r.seek(-1, os.SEEK_END)
                        needs_nl = r.read(1) != b"\n"
            with open(self.path, "a", encoding="utf-8") as fh:
                if needs_nl:
                    fh.write("\n")
                fh.write(line + "\n")
        return True

    def load(self) -> list[WalletEvent]:
        """Read all valid rows in file order; corrupt lines are skipped."""
        with self._lock:
            return self._read_events_unlocked()

    def seen_key(self, idempotency_key: str) -> bool:
        """True when ``idempotency_key`` is already in the ledger."""
        with self._lock:
            return idempotency_key in self._seen_keys_unlocked()

    def events(self, tenant_id: str | None = None) -> list[WalletEvent]:
        """All events (file order), optionally filtered to one tenant."""
        events = self.load()
        if tenant_id is None:
            return events
        return [e for e in events if e.tenant_id == tenant_id]

    def recent(
        self, tenant_id: str | None = None, *, limit: int = 50
    ) -> list[WalletEvent]:
        """The last ``limit`` events (file order, newest last)."""
        events = self.events(tenant_id)
        if limit <= 0:
            return []
        return events[-limit:]

    def balance_micro_usd(self, tenant_id: str) -> int:
        """Signed balance in micro-USD (negative = overspent)."""
        return sum(e.amount_micro_usd for e in self.events(tenant_id))

    def balance_and_activity(self, tenant_id: str) -> tuple[int, bool]:
        """Signed balance (micro-USD) + wallet-activity flag from one ledger read.

        The lease gate needs both: non-shared-pool tenants are only enforced
        once they have wallet activity.
        """
        events = self.events(tenant_id)
        return sum(e.amount_micro_usd for e in events), bool(events)

    def balance_cents(self, tenant_id: str) -> int:
        return micro_usd_to_cents(self.balance_micro_usd(tenant_id))

    def balance_usd(self, tenant_id: str) -> str:
        return format_usd(self.balance_micro_usd(tenant_id))

    def balances(self) -> dict[str, int]:
        """Balance in micro-USD for every tenant with ledger activity."""
        out: dict[str, int] = {}
        for e in self.load():
            out[e.tenant_id] = out.get(e.tenant_id, 0) + e.amount_micro_usd
        return out

    def last_charge_event(self, tenant_id: str) -> WalletEvent | None:
        """Most recent charge for ``tenant_id`` by billing window end.

        Ties (same ``period_end``) keep the later row in file order.
        """
        latest: WalletEvent | None = None
        latest_end: datetime | None = None
        for e in self.events(tenant_id):
            if e.kind != "charge" or e.period_end is None:
                continue
            if latest is None or latest_end is None or e.period_end >= latest_end:
                latest = e
                latest_end = e.period_end
        return latest

    def last_charge_key(self, tenant_id: str) -> str | None:
        """Idempotency key of the latest charge (``None`` when never charged)."""
        event = self.last_charge_event(tenant_id)
        return event.idempotency_key if event is not None else None

    def last_charge_period_end(self, tenant_id: str) -> datetime | None:
        """Charge cursor: window end of the latest charge, or ``None``.

        Usage charging resumes from this instant (charge ``(cursor, now]``).
        """
        event = self.last_charge_event(tenant_id)
        return event.period_end if event is not None else None
