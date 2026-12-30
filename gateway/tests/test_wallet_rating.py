"""Wallet rating/charging tests (payg-wallet-billing.md Phase 5, item 2)."""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")
os.environ.setdefault(
    "RECORDING_DIR", str(_GATEWAY_DIR / ".pytest_recordings_wallet_rating")
)
os.environ.setdefault(
    "WORKSPACE_DIR", str(_GATEWAY_DIR / ".pytest_workspaces_wallet_rating")
)

import wallet_rating as rating  # noqa: E402
from usage import MeterRules, UsageEvent, UsageLedger  # noqa: E402
from wallet import (  # noqa: E402
    MICRO_PER_USD,
    WalletEvent,
    WalletLedger,
    topup_idempotency_key,
)
from wallet_rating import (  # noqa: E402
    BYTES_PER_GB,
    WalletRates,
    charge_due,
    compute_charge,
)

T0 = datetime(2024, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
TENANT = "t_123"

# Rates chosen so 1 second of active time is exactly 1000 / 100 micro-USD:
# 3.60 USD/h = 1000 micro-USD/s (desktop), 0.36 USD/h = 100 micro-USD/s (phone).
DESKTOP_RATE = "3.60"
PHONE_RATE = "0.36"
RATE_ENV = (
    "WALLET_RATE_DESKTOP_USD_PER_HOUR",
    "WALLET_RATE_PHONE_USD_PER_HOUR",
    "WALLET_RATE_STORAGE_USD_PER_GB_MONTH",
    "WALLET_LOW_BALANCE_USD",
    "WALLET_MIN_LEASE_RESERVE_USD",
    "WALLET_CHARGE_INTERVAL_SEC",
)


def _rates(**overrides: str) -> WalletRates:
    base = {
        "desktop_usd_per_hour": Decimal(DESKTOP_RATE),
        "phone_usd_per_hour": Decimal(PHONE_RATE),
        "storage_usd_per_gb_month": Decimal("0"),
        "low_balance_usd": Decimal("1.00"),
        "min_lease_reserve_usd": Decimal("0"),
        "charge_interval_sec": 60,
    }
    base.update(overrides)
    return WalletRates(**base)


def _usage_ev(
    event: str,
    ts: datetime,
    *,
    sid: str = "s1",
    seat: str = "desk1",
    tenant: str = "t_123",
    kind: str = "desktop",
    provider: str | None = None,
) -> UsageEvent:
    return UsageEvent(
        ts=ts,
        event=event,
        tenant_id=tenant,
        seat_id=seat,
        seat_kind=kind,
        session_id=sid,
        provider=provider,
    )


def _topup(
    wallet: WalletLedger,
    *,
    ts: datetime = T0,
    amount_micro: int = 10_000_000,
    tenant: str = TENANT,
    session_id: str = "cs_test_1",
) -> None:
    wallet.append(
        WalletEvent(
            ts=ts,
            kind="topup",
            tenant_id=tenant,
            amount_micro_usd=amount_micro,
            idempotency_key=topup_idempotency_key(session_id),
            stripe_session_id=session_id,
        )
    )


def _ledgers(tmp_path: Path) -> tuple[WalletLedger, UsageLedger]:
    return WalletLedger(tmp_path / "wallet"), UsageLedger(tmp_path / "usage")


# --- Rates env --------------------------------------------------------------


def test_rates_env_defaults(monkeypatch: pytest.MonkeyPatch):
    for name in RATE_ENV:
        monkeypatch.delenv(name, raising=False)
    rates = WalletRates.from_env()
    assert rates.desktop_usd_per_hour == Decimal("0")
    assert rates.phone_usd_per_hour == Decimal("0")
    assert rates.storage_usd_per_gb_month == Decimal("0")
    assert rates.low_balance_usd == Decimal("1.00")
    assert rates.min_lease_reserve_usd == Decimal("0")
    assert rates.charge_interval_sec == 60
    assert rates.low_balance_micro_usd() == 1_000_000
    assert rates.min_lease_reserve_micro_usd() == 0


def test_rates_env_parsing_and_thresholds(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WALLET_RATE_DESKTOP_USD_PER_HOUR", "0.42")
    monkeypatch.setenv("WALLET_RATE_PHONE_USD_PER_HOUR", "1.20")
    monkeypatch.setenv("WALLET_RATE_STORAGE_USD_PER_GB_MONTH", "0.15")
    monkeypatch.setenv("WALLET_LOW_BALANCE_USD", "2.50")
    monkeypatch.setenv("WALLET_MIN_LEASE_RESERVE_USD", "0.05")
    monkeypatch.setenv("WALLET_CHARGE_INTERVAL_SEC", "30")
    rates = WalletRates.from_env()
    assert rates.desktop_usd_per_hour == Decimal("0.42")
    assert rates.phone_usd_per_hour == Decimal("1.20")
    assert rates.storage_usd_per_gb_month == Decimal("0.15")
    assert rates.low_balance_micro_usd() == 2_500_000
    assert rates.min_lease_reserve_micro_usd() == 50_000
    assert rates.charge_interval_sec == 30


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("WALLET_RATE_DESKTOP_USD_PER_HOUR", "abc"),
        ("WALLET_RATE_DESKTOP_USD_PER_HOUR", "-1"),
        ("WALLET_RATE_PHONE_USD_PER_HOUR", "nan"),
        ("WALLET_RATE_STORAGE_USD_PER_GB_MONTH", "inf"),
        ("WALLET_LOW_BALANCE_USD", "-0.01"),
        ("WALLET_MIN_LEASE_RESERVE_USD", "cheap"),
        ("WALLET_CHARGE_INTERVAL_SEC", "0"),
        ("WALLET_CHARGE_INTERVAL_SEC", "-5"),
        ("WALLET_CHARGE_INTERVAL_SEC", "1.5"),
    ],
)
def test_rates_env_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
):
    for env_name in RATE_ENV:
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        WalletRates.from_env()


# --- Pure pricing -----------------------------------------------------------


def test_compute_charge_active_desktop_vs_phone():
    rates = _rates()
    amount, breakdown = compute_charge(
        rates=rates, active_desktop_sec=3600, active_phone_sec=3600
    )
    assert breakdown == {
        "active_desktop": 3_600_000,
        "active_phone": 360_000,
    }
    assert amount == -(3_600_000 + 360_000)
    assert amount <= 0

    # Per-second granularity, no float drift.
    small, bd = compute_charge(rates=rates, active_desktop_sec=1.5)
    assert bd == {"active_desktop": 1500}
    assert small == -1500


def test_compute_charge_parked_weighted_seconds_at_kind_rate():
    rates = _rates()
    # Parked seconds arrive already grace/factor-weighted from the meter rules.
    amount, breakdown = compute_charge(
        rates=rates, parked_desktop_sec=100, parked_phone_sec=100
    )
    assert breakdown == {"parked_desktop": 100_000, "parked_phone": 10_000}
    assert amount == -110_000

    # Unpriced rates produce a zero charge.
    zero, zero_bd = compute_charge(
        rates=_rates(
            desktop_usd_per_hour=Decimal("0"), phone_usd_per_hour=Decimal("0")
        ),
        active_desktop_sec=3600,
        parked_phone_sec=3600,
    )
    assert (zero, zero_bd) == (0, {})


def test_compute_charge_storage_prorata():
    # 1 GB-month at 1.00 USD over a 30-day window bills exactly 1 USD.
    rates = _rates(storage_usd_per_gb_month=Decimal("1.00"))
    amount, breakdown = compute_charge(
        rates=rates, storage_bytes=BYTES_PER_GB, window_sec=30 * 86400
    )
    assert breakdown == {"storage": MICRO_PER_USD}
    assert amount == -MICRO_PER_USD

    # One day of the same 1 GB → 1/30 of the month.
    day, day_bd = compute_charge(
        rates=rates, storage_bytes=BYTES_PER_GB, window_sec=86400
    )
    assert day_bd == {"storage": 33_333}
    assert day == -33_333

    # No window (or no bytes) → nothing priced.
    assert compute_charge(
        rates=rates, storage_bytes=BYTES_PER_GB, window_sec=0
    ) == (0, {})
    assert compute_charge(
        rates=rates, storage_bytes=0, window_sec=86400
    ) == (0, {})


def test_compute_charge_breakdown_sums_to_amount():
    rates = _rates(storage_usd_per_gb_month=Decimal("0.60"))
    amount, breakdown = compute_charge(
        rates=rates,
        active_desktop_sec=61.3,
        active_phone_sec=7.7,
        parked_desktop_sec=400,
        parked_phone_sec=33,
        storage_bytes=BYTES_PER_GB // 2,
        window_sec=3600,
    )
    assert set(breakdown) == {
        "active_desktop",
        "active_phone",
        "parked_desktop",
        "parked_phone",
        "storage",
    }
    assert all(v > 0 for v in breakdown.values())
    assert -amount == sum(breakdown.values())


# --- Charge cursor + ledger -------------------------------------------------


def test_charge_due_prices_window_and_appends_charge(tmp_path: Path):
    wallet, usage = _ledgers(tmp_path)
    _topup(wallet, ts=T0)
    # 100s desktop active + 60s cloud-phone active inside (T0, T0+200].
    usage.append(_usage_ev("lease", T0 + timedelta(seconds=10), sid="s_desk"))
    usage.append(
        _usage_ev("recycle", T0 + timedelta(seconds=110), sid="s_desk")
    )
    usage.append(
        _usage_ev(
            "lease",
            T0 + timedelta(seconds=20),
            sid="s_phone",
            seat="phone1",
            kind="phone",
            provider="phone-harness",
        )
    )
    usage.append(
        _usage_ev(
            "recycle",
            T0 + timedelta(seconds=80),
            sid="s_phone",
            seat="phone1",
            kind="phone",
            provider="phone-harness",
        )
    )
    end = T0 + timedelta(seconds=200)
    charged = charge_due(
        wallet=wallet, usage=usage, rates=_rates(), now=end, usage_rules=MeterRules()
    )
    assert len(charged) == 1
    event = charged[0]
    assert event.kind == "charge"
    assert event.tenant_id == TENANT
    assert event.period_start == T0
    assert event.period_end == end
    assert event.breakdown == {
        "active_desktop": 100_000,
        "active_phone": 6_000,
    }
    assert event.amount_micro_usd == -106_000
    assert event.billable_active_sec == pytest.approx(160)
    assert event.billable_parked_sec == pytest.approx(0)

    # Persisted + balance reflects the deduction.
    assert wallet.balance_micro_usd(TENANT) == 10_000_000 - 106_000
    assert wallet.last_charge_period_end(TENANT) == end
    assert wallet.events(TENANT)[-1].kind == "charge"


def test_charge_due_tiles_windows_and_totals_match_one_big_window(
    tmp_path: Path,
):
    rules = MeterRules()
    rates = _rates()
    # Two ticks over one 600s active lease.
    wallet, usage = _ledgers(tmp_path)
    _topup(wallet, ts=T0)
    usage.append(_usage_ev("lease", T0, sid="s1"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=600), sid="s1"))

    first = charge_due(
        wallet=wallet,
        usage=usage,
        rates=rates,
        now=T0 + timedelta(seconds=300),
        usage_rules=rules,
    )
    second = charge_due(
        wallet=wallet,
        usage=usage,
        rates=rates,
        now=T0 + timedelta(seconds=600),
        usage_rules=rules,
    )
    assert len(first) == 1 and len(second) == 1
    assert first[0].period_start == T0
    assert first[0].period_end == T0 + timedelta(seconds=300)
    # Second window starts where the first ended (cursor advanced).
    assert second[0].period_start == T0 + timedelta(seconds=300)
    assert second[0].period_end == T0 + timedelta(seconds=600)
    tiled_total = -(first[0].amount_micro_usd + second[0].amount_micro_usd)

    # Same usage priced as one un-tiled window.
    big_wallet, big_usage = _ledgers(tmp_path / "big")
    _topup(big_wallet, ts=T0)
    big_usage.append(_usage_ev("lease", T0, sid="s1"))
    big_usage.append(_usage_ev("recycle", T0 + timedelta(seconds=600), sid="s1"))
    big = charge_due(
        wallet=big_wallet,
        usage=big_usage,
        rates=rates,
        now=T0 + timedelta(seconds=600),
        usage_rules=rules,
    )
    assert len(big) == 1
    assert tiled_total == -big[0].amount_micro_usd == 600_000

    # Only two charge rows: the cursor never re-bills a tiled span.
    assert [e.kind for e in wallet.events(TENANT)] == ["topup", "charge", "charge"]


def test_charge_due_tiled_windows_do_not_double_floor_short_lease(tmp_path: Path):
    wallet, usage = _ledgers(tmp_path)
    _topup(wallet, ts=T0)
    usage.append(_usage_ev("lease", T0 + timedelta(seconds=295), sid="s_short"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=400), sid="s_short"))
    rules = MeterRules()
    first = charge_due(
        wallet=wallet,
        usage=usage,
        rates=_rates(),
        now=T0 + timedelta(seconds=300),
        usage_rules=rules,
    )
    second = charge_due(
        wallet=wallet,
        usage=usage,
        rates=_rates(),
        now=T0 + timedelta(seconds=400),
        usage_rules=rules,
    )
    assert len(first) == 1 and len(second) == 1
    # 105s actual, not 130s: the 30s floor is granted once per lease.
    assert -(first[0].amount_micro_usd + second[0].amount_micro_usd) == 105_000


def test_charge_due_cursor_origin_uses_earliest_timestamp(tmp_path: Path):
    wallet, usage = _ledgers(tmp_path)
    _topup(wallet, ts=T0 + timedelta(seconds=100), session_id="cs_late")
    # A backdated wallet event appended later still sets the earliest origin.
    _topup(wallet, ts=T0, session_id="cs_early")
    usage.append(_usage_ev("lease", T0 + timedelta(seconds=10), sid="s1"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=60), sid="s1"))
    charged = charge_due(
        wallet=wallet,
        usage=usage,
        rates=_rates(),
        now=T0 + timedelta(seconds=100),
        usage_rules=MeterRules(),
    )
    assert len(charged) == 1
    assert charged[0].period_start == T0


def test_charge_due_same_now_is_idempotent(tmp_path: Path):
    wallet, usage = _ledgers(tmp_path)
    _topup(wallet, ts=T0)
    usage.append(_usage_ev("lease", T0, sid="s1"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=100), sid="s1"))
    end = T0 + timedelta(seconds=100)

    assert len(
        charge_due(wallet=wallet, usage=usage, rates=_rates(), now=end)
    ) == 1
    # Replay at the same instant: cursor already equals `now` → nothing.
    assert charge_due(wallet=wallet, usage=usage, rates=_rates(), now=end) == []
    # Even an earlier instant never re-bills.
    assert (
        charge_due(
            wallet=wallet,
            usage=usage,
            rates=_rates(),
            now=T0 + timedelta(seconds=50),
        )
        == []
    )
    charges = [e for e in wallet.events(TENANT) if e.kind == "charge"]
    assert len(charges) == 1
    assert wallet.last_charge_period_end(TENANT) == end


def test_charge_due_skips_zero_usage_window_without_advancing_cursor(
    tmp_path: Path,
):
    wallet, usage = _ledgers(tmp_path)
    _topup(wallet, ts=T0)
    assert charge_due(
        wallet=wallet, usage=usage, rates=_rates(), now=T0 + timedelta(seconds=60)
    ) == []
    assert [e.kind for e in wallet.events(TENANT)] == ["topup"]
    assert wallet.last_charge_period_end(TENANT) is None

    # Usage that arrives later is still billed from the wallet origin.
    usage.append(_usage_ev("lease", T0 + timedelta(seconds=120), sid="s1"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=180), sid="s1"))
    charged = charge_due(
        wallet=wallet, usage=usage, rates=_rates(), now=T0 + timedelta(seconds=200)
    )
    assert len(charged) == 1
    assert charged[0].period_start == T0
    assert charged[0].amount_micro_usd == -60_000


def test_charge_due_cursor_starts_at_first_topup_no_backfill(tmp_path: Path):
    wallet, usage = _ledgers(tmp_path)
    # Usage before the tenant had any wallet event is never billed.
    usage.append(_usage_ev("lease", T0, sid="s_old"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=300), sid="s_old"))
    _topup(wallet, ts=T0 + timedelta(seconds=300))

    # No usage after the top-up yet → nothing to charge.
    assert (
        charge_due(
            wallet=wallet,
            usage=usage,
            rates=_rates(),
            now=T0 + timedelta(seconds=600),
        )
        == []
    )

    # A lease spanning the top-up only bills the post-top-up part.
    usage.append(_usage_ev("lease", T0 + timedelta(seconds=400), sid="s_new"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=700), sid="s_new"))
    charged = charge_due(
        wallet=wallet, usage=usage, rates=_rates(), now=T0 + timedelta(seconds=700)
    )
    assert len(charged) == 1
    # Window (T0+300, T0+700] → 300s of s_new.
    assert charged[0].period_start == T0 + timedelta(seconds=300)
    assert charged[0].amount_micro_usd == -300_000


def test_charge_due_skips_tenants_without_wallet_events(tmp_path: Path):
    wallet, usage = _ledgers(tmp_path)
    usage.append(_usage_ev("lease", T0, sid="s1"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=100), sid="s1"))
    assert (
        charge_due(
            wallet=wallet,
            usage=usage,
            rates=_rates(),
            now=T0 + timedelta(seconds=200),
        )
        == []
    )
    # Explicitly naming a tenant with no wallet events is a no-op too.
    assert (
        charge_due(
            wallet=wallet,
            usage=usage,
            rates=_rates(),
            tenant_ids=["ghost"],
            now=T0 + timedelta(seconds=200),
        )
        == []
    )
    assert wallet.events() == []


def test_charge_due_recharges_after_more_usage(tmp_path: Path):
    wallet, usage = _ledgers(tmp_path)
    _topup(wallet, ts=T0)
    usage.append(_usage_ev("lease", T0, sid="s1"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=100), sid="s1"))
    first = charge_due(
        wallet=wallet, usage=usage, rates=_rates(), now=T0 + timedelta(seconds=100)
    )
    assert len(first) == 1

    usage.append(_usage_ev("lease", T0 + timedelta(seconds=150), sid="s2"))
    usage.append(_usage_ev("recycle", T0 + timedelta(seconds=250), sid="s2"))
    second = charge_due(
        wallet=wallet, usage=usage, rates=_rates(), now=T0 + timedelta(seconds=300)
    )
    assert len(second) == 1
    assert second[0].amount_micro_usd == -100_000
    assert wallet.balance_micro_usd(TENANT) == 10_000_000 - 200_000
    assert wallet.last_charge_period_end(TENANT) == T0 + timedelta(seconds=300)


def test_charge_due_isolates_per_tenant_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    wallet, usage = _ledgers(tmp_path)
    _topup(wallet, ts=T0, tenant="bad", session_id="cs_bad")
    _topup(wallet, ts=T0, tenant="good", session_id="cs_good")
    for tenant, seat in (("bad", "desk1"), ("good", "desk2")):
        usage.append(
            _usage_ev(
                "lease", T0, sid=f"s_{tenant}", seat=seat, tenant=tenant
            )
        )
        usage.append(
            _usage_ev(
                "recycle",
                T0 + timedelta(seconds=100),
                sid=f"s_{tenant}",
                seat=seat,
                tenant=tenant,
            )
        )

    real_report = rating.build_usage_report

    def flaky_report(events, *, tenant_id, **kwargs):
        if tenant_id == "bad":
            raise RuntimeError("boom")
        return real_report(events, tenant_id=tenant_id, **kwargs)

    monkeypatch.setattr(rating, "build_usage_report", flaky_report)

    charged = charge_due(
        wallet=wallet,
        usage=usage,
        rates=_rates(),
        now=T0 + timedelta(seconds=200),
    )
    assert [e.tenant_id for e in charged] == ["good"]
    assert charged[0].amount_micro_usd == -100_000
    assert wallet.events("bad")[-1].kind == "topup"
    assert wallet.events("good")[-1].kind == "charge"


# --- Reaper wiring ----------------------------------------------------------


@pytest.fixture
def reaper_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import app as app_mod

    wallet, usage = _ledgers(tmp_path)
    _topup(wallet, ts=datetime.now(timezone.utc) - timedelta(hours=1))
    monkeypatch.setattr(app_mod, "wallet", wallet)
    monkeypatch.setattr(app_mod, "wallet_rates", _rates())
    monkeypatch.setattr(app_mod, "usage_ledger", usage)
    monkeypatch.setattr(app_mod, "_WALLET_CHARGE_LAST_MONO", None)
    return app_mod, wallet, usage


def test_reaper_charges_when_wallet_enabled(reaper_app):
    app_mod, wallet, usage = reaper_app
    now = datetime.now(timezone.utc)
    usage.append(_usage_ev("lease", now - timedelta(hours=1), sid="s1"))
    usage.append(_usage_ev("recycle", now - timedelta(seconds=600), sid="s1"))

    app_mod._reap_cycle()

    charges = [e for e in wallet.events(TENANT) if e.kind == "charge"]
    assert len(charges) == 1
    assert charges[0].amount_micro_usd < 0
    assert wallet.balance_micro_usd(TENANT) < 10_000_000


def test_reaper_respects_charge_interval(
    reaper_app, monkeypatch: pytest.MonkeyPatch
):
    app_mod, _wallet, _usage = reaper_app
    calls: list[dict] = []

    def spy(**kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(app_mod, "charge_due", spy)

    # First tick charges (no previous run recorded).
    app_mod._reap_cycle()
    assert len(calls) == 1
    first_mono = app_mod._WALLET_CHARGE_LAST_MONO
    assert first_mono is not None

    # Next tick inside the interval is gated off.
    app_mod._reap_cycle()
    assert len(calls) == 1
    assert app_mod._WALLET_CHARGE_LAST_MONO == first_mono

    # Once the cadence elapsed the next tick charges again.
    app_mod._WALLET_CHARGE_LAST_MONO = (
        time.monotonic() - app_mod.wallet_rates.charge_interval_sec - 1
    )
    app_mod._reap_cycle()
    assert len(calls) == 2


def test_reaper_survives_charge_failures(
    reaper_app, monkeypatch: pytest.MonkeyPatch
):
    app_mod, wallet, usage = reaper_app
    now = datetime.now(timezone.utc)
    usage.append(_usage_ev("lease", now - timedelta(hours=1), sid="s1"))
    usage.append(_usage_ev("recycle", now - timedelta(seconds=600), sid="s1"))

    def boom(**_kwargs):
        raise RuntimeError("charge exploded")

    monkeypatch.setattr(app_mod, "charge_due", boom)
    app_mod._reap_cycle()  # must not raise
    assert [e.kind for e in wallet.events(TENANT)] == ["topup"]


def test_reaper_does_nothing_when_wallet_disabled(
    reaper_app, monkeypatch: pytest.MonkeyPatch
):
    app_mod, wallet, usage = reaper_app
    now = datetime.now(timezone.utc)
    usage.append(_usage_ev("lease", now - timedelta(hours=1), sid="s1"))
    usage.append(_usage_ev("recycle", now - timedelta(seconds=600), sid="s1"))
    # WALLET_ENABLED unset → WalletLedger.from_env() is None at import.
    monkeypatch.setattr(app_mod, "wallet", None)
    monkeypatch.setattr(app_mod, "wallet_rates", None)

    app_mod._reap_cycle()

    assert [e.kind for e in wallet.events(TENANT)] == ["topup"]
    assert app_mod._WALLET_CHARGE_LAST_MONO is None
