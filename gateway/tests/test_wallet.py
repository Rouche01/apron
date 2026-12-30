"""Wallet ledger tests (payg-wallet-billing.md Phase 5, item 1)."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast

import pytest

from wallet import (
    MICRO_PER_CENT,
    MICRO_PER_USD,
    EventKind,
    WalletEvent,
    WalletLedger,
    WalletLedgerError,
    cents_to_micro_usd,
    charge_idempotency_key,
    format_usd,
    micro_usd_to_cents,
    topup_idempotency_key,
    usd_to_micro_usd,
)

T0 = datetime(2024, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
TENANT = "t_123"


def _topup(
    amount_micro: int = 10_000_000,
    *,
    ts: datetime = T0,
    tenant: str = TENANT,
    key: str | None = None,
    session_id: str | None = "cs_test_1",
) -> WalletEvent:
    return WalletEvent(
        ts=ts,
        kind="topup",
        tenant_id=tenant,
        amount_micro_usd=amount_micro,
        idempotency_key=key or topup_idempotency_key(session_id or "cs_test_1"),
        stripe_session_id=session_id,
        stripe_payment_intent="pi_test_1",
    )


def _charge(
    amount_micro: int = -500_000,
    *,
    ts: datetime = T0,
    tenant: str = TENANT,
    period_end: datetime | None = None,
    key: str | None = None,
) -> WalletEvent:
    end = period_end or ts
    return WalletEvent(
        ts=ts,
        kind="charge",
        tenant_id=tenant,
        amount_micro_usd=amount_micro,
        idempotency_key=key or charge_idempotency_key(tenant, end),
        period_start=end - timedelta(seconds=60),
        period_end=end,
        billable_active_sec=60.0,
        billable_parked_sec=0.0,
        storage_bytes=1024,
        breakdown={"active": amount_micro},
    )


def _adjust(
    amount_micro: int,
    *,
    ts: datetime = T0,
    tenant: str = TENANT,
    key: str = "adjust:ops-1",
    reason: str = "goodwill",
    actor: str = "ops@apron",
) -> WalletEvent:
    return WalletEvent(
        ts=ts,
        kind="adjust",
        tenant_id=tenant,
        amount_micro_usd=amount_micro,
        idempotency_key=key,
        reason=reason,
        actor=actor,
    )


# --- Enablement / location --------------------------------------------------


def test_wallet_disabled_by_default_and_env_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    for name in ("WALLET_ENABLED", "USAGE_DIR", "POOL_STATE_DIR"):
        monkeypatch.delenv(name, raising=False)
    assert WalletLedger.from_env() is None

    monkeypatch.setenv("WALLET_ENABLED", "0")
    monkeypatch.setenv("POOL_STATE_DIR", str(tmp_path / "pool"))
    assert WalletLedger.from_env() is None

    monkeypatch.setenv("WALLET_ENABLED", "1")
    derived = WalletLedger.from_env()
    assert derived is not None
    assert derived.path == tmp_path / "pool" / "usage" / "wallet.jsonl"

    monkeypatch.setenv("WALLET_ENABLED", "true")
    monkeypatch.setenv("USAGE_DIR", str(tmp_path / "explicit"))
    explicit = WalletLedger.from_env()
    assert explicit is not None
    assert explicit.path == tmp_path / "explicit" / "wallet.jsonl"

    monkeypatch.setenv("WALLET_ENABLED", "on")
    on_ledger = WalletLedger.from_env()
    assert on_ledger is not None
    assert on_ledger.path == tmp_path / "explicit" / "wallet.jsonl"
    # Explicit root always enables (tests), regardless of WALLET_ENABLED.
    monkeypatch.setenv("WALLET_ENABLED", "0")
    always = WalletLedger.from_env(tmp_path / "root")
    assert always is not None
    assert always.path == tmp_path / "root" / "wallet.jsonl"


# --- Money conversion -------------------------------------------------------


def test_micro_usd_conversion_determinism():
    assert MICRO_PER_USD == 1_000_000
    assert MICRO_PER_CENT == 10_000
    # 0.1 + 0.2 style: float inputs convert to the same integer as the decimal.
    assert usd_to_micro_usd(0.1) + usd_to_micro_usd(0.2) == usd_to_micro_usd(0.3)
    assert usd_to_micro_usd(0.1) == 100_000
    assert usd_to_micro_usd(0.2) == 200_000
    assert usd_to_micro_usd("0.3") == 300_000
    assert usd_to_micro_usd(1) == 1_000_000

    # Round half-up (ties away from zero), not Python's banker's rounding.
    assert usd_to_micro_usd("0.0000025") == 3  # round(2.5) would be 2
    assert usd_to_micro_usd("0.0000005") == 1  # round(0.5) would be 0
    assert usd_to_micro_usd("-0.0000025") == -3
    assert usd_to_micro_usd("0.0000014") == 1

    # Tiny per-second amounts never collapse to zero in storage.
    per_second = usd_to_micro_usd(usd_to_micro_usd(0.02) / MICRO_PER_USD / 3600)
    assert per_second == 6  # $0.02/h => 5.55... micro-USD/s, stored as 6
    assert sum(per_second for _ in range(1000)) == 6000
    assert micro_usd_to_cents(6000) == 1

    # Cents <-> micro-USD.
    assert cents_to_micro_usd(1) == 10_000
    assert cents_to_micro_usd(2500) == 25_000_000
    assert cents_to_micro_usd("500") == 5_000_000
    assert micro_usd_to_cents(10_000) == 1
    assert micro_usd_to_cents(15_000) == 2  # 1.5 cents rounds half-up
    assert micro_usd_to_cents(-15_000) == -2
    assert micro_usd_to_cents(4_999) == 0
    assert micro_usd_to_cents(cents_to_micro_usd(1234)) == 1234

    # USD display helpers.
    assert format_usd(0) == "0.000000"
    assert format_usd(12_345_678) == "12.345678"
    assert format_usd(-1_500_000) == "-1.500000"
    assert format_usd(1_500_000, places=2) == "1.50"
    assert format_usd(-1_505_000, places=2) == "-1.51"
    assert format_usd(123_456, places=0) == "0"
    assert format_usd(500_000, places=0) == "1"

    with pytest.raises(ValueError):
        usd_to_micro_usd("not-a-number")
    with pytest.raises(ValueError):
        usd_to_micro_usd("nan")
    with pytest.raises(ValueError):
        usd_to_micro_usd(True)
    with pytest.raises(ValueError):
        format_usd(1, places=-1)


# --- Append / load / round-trip --------------------------------------------


def test_append_and_load_round_trip(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    assert ledger.load() == []

    assert ledger.append(_topup()) is True
    assert ledger.append(_charge()) is True
    assert ledger.append(_adjust(-250_000)) is True

    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    topup_row, charge_row, adjust_row = (json.loads(line) for line in lines)
    assert topup_row == {
        "ts": "2024-01-15T12:00:00Z",
        "kind": "topup",
        "tenant_id": TENANT,
        "amount_micro_usd": 10_000_000,
        "currency": "usd",
        "idempotency_key": "topup:stripe:cs_test_1",
        "stripe_session_id": "cs_test_1",
        "stripe_payment_intent": "pi_test_1",
    }
    assert charge_row == {
        "ts": "2024-01-15T12:00:00Z",
        "kind": "charge",
        "tenant_id": TENANT,
        "amount_micro_usd": -500_000,
        "currency": "usd",
        "idempotency_key": "charge:t_123:2024-01-15T12:00:00Z",
        "period_start": "2024-01-15T11:59:00Z",
        "period_end": "2024-01-15T12:00:00Z",
        "billable_active_sec": 60.0,
        "billable_parked_sec": 0.0,
        "storage_bytes": 1024,
        "breakdown": {"active": -500_000},
    }
    assert adjust_row == {
        "ts": "2024-01-15T12:00:00Z",
        "kind": "adjust",
        "tenant_id": TENANT,
        "amount_micro_usd": -250_000,
        "currency": "usd",
        "idempotency_key": "adjust:ops-1",
        "reason": "goodwill",
        "actor": "ops@apron",
    }

    events = ledger.load()
    assert [e.kind for e in events] == ["topup", "charge", "adjust"]
    assert events[0].ts == T0
    assert events[0].amount_micro_usd == 10_000_000
    assert events[0].stripe_session_id == "cs_test_1"
    assert events[0].stripe_payment_intent == "pi_test_1"
    assert events[1].period_start == T0 - timedelta(seconds=60)
    assert events[1].period_end == T0
    assert events[1].billable_active_sec == 60.0
    assert events[1].storage_bytes == 1024
    assert events[1].breakdown == {"active": -500_000}
    assert events[2].reason == "goodwill"
    assert events[2].actor == "ops@apron"
    # Round-trip is idempotent through JSON.
    assert events[1].to_json_dict() == charge_row


def test_rejects_bad_kind_and_sign():
    with pytest.raises(ValueError):
        _topup(0, key="k")
    with pytest.raises(ValueError):
        _topup(-1, key="k")
    with pytest.raises(ValueError):
        _charge(1, key="k")
    with pytest.raises(ValueError):
        WalletEvent(
            ts=T0,
            kind="charge",
            tenant_id=TENANT,
            amount_micro_usd=-1,
            idempotency_key="k",
        )  # no period_end
    with pytest.raises(ValueError):
        WalletEvent(
            ts=T0,
            # Intentionally invalid kind: the ledger must reject it at runtime.
            kind=cast(EventKind, "refund"),
            tenant_id=TENANT,
            amount_micro_usd=1,
            idempotency_key="k",
        )
    with pytest.raises(ValueError):
        WalletEvent(
            ts=T0,
            kind="topup",
            tenant_id="",
            amount_micro_usd=1,
            idempotency_key="k",
        )
    with pytest.raises(ValueError):
        WalletEvent(
            ts=T0,
            kind="topup",
            tenant_id=TENANT,
            amount_micro_usd=1,
            idempotency_key="",
        )
    with pytest.raises(ValueError):
        WalletEvent(
            ts=T0,
            kind="topup",
            tenant_id=TENANT,
            amount_micro_usd=1.5,  # type: ignore[arg-type]
            idempotency_key="k",
        )
    with pytest.raises(ValueError):
        WalletEvent(
            ts=T0,
            kind="topup",
            tenant_id=TENANT,
            amount_micro_usd=1,
            idempotency_key="k",
            currency="",
        )
    # Zero-amount charge is allowed (a window with no billable usage).
    assert _charge(0, key="k").amount_micro_usd == 0
    # Adjustments may be signed either way.
    assert _adjust(1_000).amount_micro_usd == 1_000
    assert _adjust(-1_000).amount_micro_usd == -1_000


def test_rejects_non_event_append(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    with pytest.raises(TypeError):
        ledger.append("not-an-event")  # type: ignore[arg-type]
    assert not ledger.path.exists()


# --- Idempotency ------------------------------------------------------------


def test_duplicate_idempotency_key_rejected(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    first = _topup(key="topup:stripe:cs_dup")
    assert ledger.append(first) is True
    assert ledger.append(first) is False
    assert ledger.append(
        WalletEvent(
            ts=T0 + timedelta(minutes=1),
            kind="topup",
            tenant_id=TENANT,
            amount_micro_usd=5_000_000,
            idempotency_key="topup:stripe:cs_dup",
        )
    ) is False
    assert len(ledger.load()) == 1
    assert ledger.balance_micro_usd(TENANT) == 10_000_000
    assert ledger.seen_key("topup:stripe:cs_dup") is True
    assert ledger.seen_key("topup:stripe:other") is False

    # Same key is rejected after a reload (new ledger object, same file).
    reopened = WalletLedger(tmp_path)
    assert reopened.append(first) is False
    assert len(reopened.load()) == 1


def test_restart_persistence(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    ledger.append(_topup(10_000_000))
    ledger.append(_charge(-2_000_000, period_end=T0 + timedelta(minutes=1)))

    restarted = WalletLedger(tmp_path)
    events = restarted.load()
    assert [e.kind for e in events] == ["topup", "charge"]
    assert restarted.balance_micro_usd(TENANT) == 8_000_000
    assert restarted.balance_usd(TENANT) == "8.000000"
    assert restarted.balance_cents(TENANT) == 800
    assert restarted.last_charge_period_end(TENANT) == T0 + timedelta(minutes=1)
    # A new charge key still appends; the old key does not.
    assert restarted.append(
        _charge(-1_000_000, period_end=T0 + timedelta(minutes=2))
    ) is True
    assert restarted.append(
        _charge(-1_000_000, period_end=T0 + timedelta(minutes=1))
    ) is False


def test_ledger_thread_safe_appends(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    errors: list[BaseException] = []
    accepted: list[bool] = []
    accepted_lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            for n in range(25):
                ok = ledger.append(
                    _topup(
                        1_000,
                        ts=T0 + timedelta(seconds=idx * 100 + n),
                        tenant=f"t_{idx}",
                        key=f"topup:stripe:cs_{idx}_{n}",
                        session_id=f"cs_{idx}_{n}",
                    )
                )
                with accepted_lock:
                    accepted.append(ok)
        except BaseException as e:  # pragma: no cover - surfaced by assert
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 200
    assert all(accepted)
    rows = [json.loads(line) for line in lines]
    assert len({r["idempotency_key"] for r in rows}) == 200
    assert ledger.balance_micro_usd("t_3") == 25 * 1_000


def test_concurrent_duplicate_key_accepted_once(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    results: list[bool] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        ok = ledger.append(_topup(key="topup:stripe:cs_race"))
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(True) == 1
    assert results.count(False) == 7
    assert len(ledger.load()) == 1
    assert ledger.balance_micro_usd(TENANT) == 10_000_000


# --- Balances ---------------------------------------------------------------


def test_balance_math_across_event_kinds(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    ledger.append(_topup(10_000_000, session_id="cs_a"))
    ledger.append(_charge(-3_000_000, period_end=T0 + timedelta(minutes=1)))
    ledger.append(_adjust(-1_500_000, key="adjust:1"))
    assert ledger.balance_micro_usd(TENANT) == 5_500_000
    assert ledger.balance_usd(TENANT) == "5.500000"
    assert ledger.balance_cents(TENANT) == 550

    # Negative balance is allowed (running lease overspend).
    ledger.append(_charge(-6_000_000, period_end=T0 + timedelta(minutes=2)))
    assert ledger.balance_micro_usd(TENANT) == -500_000
    assert ledger.balance_usd(TENANT) == "-0.500000"
    assert ledger.balance_cents(TENANT) == -50

    # Manual positive adjustment brings it back.
    ledger.append(_adjust(1_000_000, key="adjust:2"))
    assert ledger.balance_micro_usd(TENANT) == 500_000

    # Tenants are isolated.
    ledger.append(_topup(2_000_000, tenant="t_other", session_id="cs_b"))
    assert ledger.balance_micro_usd("t_other") == 2_000_000
    assert ledger.balance_micro_usd(TENANT) == 500_000
    assert ledger.balance_micro_usd("t_unknown") == 0
    assert ledger.balances() == {TENANT: 500_000, "t_other": 2_000_000}


def test_events_and_recent(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    ledger.append(_topup(1_000_000, session_id="cs_1"))
    ledger.append(_charge(-100_000, period_end=T0 + timedelta(minutes=1)))
    ledger.append(_topup(1_000_000, tenant="t_other", session_id="cs_2"))
    ledger.append(_adjust(50_000, key="adjust:1"))

    everything = ledger.events()
    assert len(everything) == 4
    tenant_only = ledger.events(TENANT)
    assert len(tenant_only) == 3
    assert {e.tenant_id for e in tenant_only} == {TENANT}
    assert [e.kind for e in ledger.recent(TENANT, limit=2)] == ["charge", "adjust"]
    assert ledger.recent(limit=0) == []
    assert len(ledger.recent(limit=100)) == 4


# --- Cursor helpers ---------------------------------------------------------


def test_idempotency_key_helpers_and_cursor(tmp_path: Path):
    assert topup_idempotency_key("cs_123") == "topup:stripe:cs_123"
    assert charge_idempotency_key("t_123", T0) == "charge:t_123:2024-01-15T12:00:00Z"
    with pytest.raises(ValueError):
        topup_idempotency_key("  ")
    with pytest.raises(ValueError):
        charge_idempotency_key("", T0)

    ledger = WalletLedger(tmp_path)
    assert ledger.last_charge_key(TENANT) is None
    assert ledger.last_charge_period_end(TENANT) is None
    assert ledger.last_charge_event(TENANT) is None

    ledger.append(_topup(10_000_000, session_id="cs_cursor"))
    # Top-ups and adjustments do not move the charge cursor.
    ledger.append(_adjust(1_000, key="adjust:1"))
    assert ledger.last_charge_period_end(TENANT) is None

    end_a = T0 + timedelta(minutes=1)
    end_b = T0 + timedelta(minutes=2)
    # Appended out of order: the cursor is the max period_end, not the last row.
    ledger.append(_charge(-100_000, period_end=end_b))
    ledger.append(_charge(-100_000, period_end=end_a))
    latest = ledger.last_charge_event(TENANT)
    assert latest is not None
    assert latest.period_end == end_b
    assert ledger.last_charge_key(TENANT) == charge_idempotency_key(TENANT, end_b)
    assert ledger.last_charge_period_end(TENANT) == end_b

    # Other tenants do not affect this tenant's cursor.
    ledger.append(
        _charge(-100_000, tenant="t_other", period_end=T0 + timedelta(minutes=9))
    )
    assert ledger.last_charge_period_end(TENANT) == end_b

    # Re-appending the window already charged is rejected.
    assert ledger.append(_charge(-100_000, period_end=end_b)) is False
    # The next window appends and advances the cursor.
    end_c = T0 + timedelta(minutes=3)
    assert ledger.append(_charge(-1_000, period_end=end_c)) is True
    assert ledger.last_charge_period_end(TENANT) == end_c


# --- Corrupt / missing lines ------------------------------------------------


def test_missing_and_corrupt_lines_skipped(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    assert ledger.load() == []
    assert ledger.balances() == {}
    assert ledger.balance_micro_usd(TENANT) == 0

    ledger.append(_topup(10_000_000, session_id="cs_ok"))
    raw_lines = [
        "{not json",
        "",
        json.dumps({"kind": "charge", "tenant_id": TENANT}),  # missing fields
        json.dumps(
            {
                "ts": "2024-01-15T12:00:00Z",
                "kind": "topup",
                "tenant_id": TENANT,
                "amount_micro_usd": -5,  # wrong sign for a topup
                "idempotency_key": "bad-sign",
            }
        ),
        json.dumps(
            {
                "ts": "2024-01-15T12:00:00Z",
                "kind": "charge",
                "tenant_id": TENANT,
                "amount_micro_usd": -100,
                "idempotency_key": "no-period-end",
            }
        ),
        json.dumps(
            {
                "ts": "nonsense",
                "kind": "adjust",
                "tenant_id": TENANT,
                "amount_micro_usd": 1,
                "idempotency_key": "bad-ts",
            }
        ),
        json.dumps(
            {
                "ts": "2024-01-15T12:00:00Z",
                "kind": "adjust",
                "tenant_id": TENANT,
                "amount_micro_usd": "oops",
                "idempotency_key": "bad-amount",
            }
        ),
        json.dumps(
            {
                "ts": "2024-01-15T12:00:05Z",
                "kind": "adjust",
                "tenant_id": TENANT,
                "amount_micro_usd": 250_000,
                "idempotency_key": "adjust:ok",
                "reason": "manual",
            }
        ),
    ]
    with open(ledger.path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(raw_lines) + "\n")

    events = ledger.load()
    assert [e.idempotency_key for e in events] == [
        "topup:stripe:cs_ok",
        "adjust:ok",
    ]
    assert ledger.balance_micro_usd(TENANT) == 10_250_000
    # A row that was skipped is not treated as a seen key.
    assert ledger.seen_key("no-period-end") is False
    assert ledger.seen_key("adjust:ok") is True


def test_append_after_unterminated_last_line_keeps_new_event(tmp_path: Path):
    ledger = WalletLedger(tmp_path)
    ledger.append(_topup(session_id="cs_1", key="topup:stripe:cs_1"))
    # Simulate a crash mid-write: an unterminated torn row at the end.
    raw = ledger.path.read_text(encoding="utf-8").rstrip("\n")
    ledger.path.write_text(raw + '\n{"kind":"adjust"', encoding="utf-8")

    assert ledger.append(_topup(session_id="cs_2", key="topup:stripe:cs_2")) is True
    events = ledger.load()
    assert [e.idempotency_key for e in events] == [
        "topup:stripe:cs_1",
        "topup:stripe:cs_2",
    ]
    assert ledger.balance_micro_usd(TENANT) == 20_000_000


def test_unreadable_ledger_fails_closed(tmp_path: Path, monkeypatch):
    ledger = WalletLedger(tmp_path)
    ledger.append(_topup(session_id="cs_1", key="topup:stripe:cs_1"))

    def boom(*_a, **_k):
        raise OSError("disk error")

    monkeypatch.setattr(Path, "read_text", boom)
    with pytest.raises(WalletLedgerError):
        ledger.append(_topup(session_id="cs_2", key="topup:stripe:cs_2"))
    with pytest.raises(WalletLedgerError):
        ledger.balance_micro_usd(TENANT)


def test_format_usd_small_negative_never_negative_zero():
    for places in (1, 2, 3, 4, 5):
        assert format_usd(-4, places=places) == f"0.{'0' * places}"
    assert format_usd(-4) == "-0.000004"


def test_non_usd_currency_rows_are_rejected():
    row = {
        "ts": "2024-01-15T12:00:00Z",
        "kind": "topup",
        "tenant_id": TENANT,
        "amount_micro_usd": 10_000_000,
        "currency": "eur",
        "idempotency_key": "topup:stripe:cs_eur",
    }
    assert WalletEvent.from_json_dict(row) is None
    with pytest.raises(ValueError):
        WalletEvent(
            ts=T0,
            kind="topup",
            tenant_id=TENANT,
            amount_micro_usd=10_000_000,
            idempotency_key="k",
            currency="eur",
        )


def test_float_bool_amounts_and_bad_ts_raise():
    base = {
        "ts": "2024-01-15T12:00:00Z",
        "kind": "topup",
        "tenant_id": TENANT,
        "idempotency_key": "topup:stripe:x",
    }
    assert WalletEvent.from_json_dict({**base, "amount_micro_usd": 10.0}) is None
    assert WalletEvent.from_json_dict({**base, "amount_micro_usd": True}) is None
    with pytest.raises(ValueError):
        WalletEvent(
            ts="2024-01-15T12:00:00Z",  # type: ignore[arg-type]
            kind="topup",
            tenant_id=TENANT,
            amount_micro_usd=1,
            idempotency_key="k",
        )


def test_usd_to_micro_usd_out_of_range_raises_value_error():
    with pytest.raises(ValueError):
        usd_to_micro_usd("1e30")
