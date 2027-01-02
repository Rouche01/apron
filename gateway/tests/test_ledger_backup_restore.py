"""Backup + restore round-trip for tenants.json and the wallet/usage ledgers.

Covers launch-gate item 7: a backup of the three money/identity state files
must be restorable into a fresh environment with identical behaviour —
tenant auth/entitlements, wallet balances, charge cursor, idempotency, and
usage reports. Exercised through the real ``scripts/ledger-backup.sh``.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from key_helpers import key_entry, tenant_row

from tenancy import TenantRegistry
from usage import UsageEvent, UsageLedger, build_usage_report
from wallet import (
    WalletEvent,
    WalletLedger,
    charge_idempotency_key,
    topup_idempotency_key,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKUP_SCRIPT = REPO_ROOT / "scripts" / "ledger-backup.sh"

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _run_backup(out_dir: Path, *, tenants: Path, usage_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "bash",
            str(BACKUP_SCRIPT),
            "--out",
            str(out_dir),
            "--tenants",
            str(tenants),
            "--usage-dir",
            str(usage_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _fixture_state(root: Path) -> tuple[Path, Path, str]:
    """tenants.json + wallet.jsonl + usage.jsonl with realistic events."""
    tenants_dir = root / "tenants"
    tenants_dir.mkdir(parents=True, exist_ok=True)
    tenants_path = tenants_dir / "tenants.json"
    agent_key = "cwa_backup_restore_agent"
    revoked_key = "cwa_backup_restore_revoked"
    doc = {
        "tenants": [
            tenant_row(
                "acme",
                agent_key,
                key_entry(
                    revoked_key,
                    key_id="k_revoked_test",
                    revoked_at="2026-01-02T00:00:00Z",
                ),
                shared_pool=True,
                max_concurrent_leases=2,
                parked_ttl_sec=300,
                max_recording_bytes=1024,
            )
        ]
    }
    tenants_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    usage_dir = root / "usage"
    usage_dir.mkdir(parents=True, exist_ok=True)
    wallet = WalletLedger(usage_dir)
    assert wallet.append(
        WalletEvent(
            ts=T0,
            kind="topup",
            tenant_id="acme",
            amount_micro_usd=5_000_000,
            idempotency_key=topup_idempotency_key("cs_test_backup_1"),
            stripe_session_id="cs_test_backup_1",
            stripe_payment_intent="pi_test_backup_1",
        )
    )
    period_end = T0 + timedelta(seconds=120)
    assert wallet.append(
        WalletEvent(
            ts=period_end,
            kind="charge",
            tenant_id="acme",
            amount_micro_usd=-250_000,
            idempotency_key=charge_idempotency_key("acme", period_end),
            period_start=T0,
            period_end=period_end,
            billable_active_sec=120.0,
            billable_parked_sec=0.0,
            storage_bytes=1024,
            breakdown={"active": -250_000},
        )
    )

    usage = UsageLedger(usage_dir)
    usage.append(
        UsageEvent(
            ts=T0,
            event="lease",
            tenant_id="acme",
            seat_id="desk-1",
            seat_kind="desktop",
            session_id="sess-1",
        )
    )
    usage.append(
        UsageEvent(
            ts=T0 + timedelta(seconds=120),
            event="recycle",
            tenant_id="acme",
            seat_id="desk-1",
            seat_kind="desktop",
            session_id="sess-1",
        )
    )
    return tenants_path, usage_dir, agent_key


def test_backup_restore_round_trip_preserves_balances_and_tenant_auth(tmp_path: Path):
    tenants_path, usage_dir, agent_key = _fixture_state(tmp_path)

    before_wallet = WalletLedger(usage_dir)
    before_balance = before_wallet.balance_micro_usd("acme")
    before_cursor = before_wallet.last_charge_key("acme")
    before_period_end = before_wallet.last_charge_period_end("acme")
    before_report = build_usage_report(
        UsageLedger(usage_dir).load(),
        tenant_id=None,
        from_dt=T0 - timedelta(minutes=1),
        to_dt=T0 + timedelta(hours=1),
    )

    backup_root = tmp_path / "backup"
    result = _run_backup(backup_root, tenants=tenants_path, usage_dir=usage_dir)
    assert result.returncode == 0, result.stderr
    snapshots = list(backup_root.glob("ledger-backup-*"))
    assert len(snapshots) == 1
    snapshot = snapshots[0]
    assert {p.name for p in snapshot.iterdir()} == {
        "tenants.json",
        "wallet.jsonl",
        "usage.jsonl",
        "SHA256SUMS",
    }

    # Restore into a fresh environment and reload with the real readers.
    restored_root = tmp_path / "restored"
    restored_tenants_dir = restored_root / "tenants"
    restored_usage_dir = restored_root / "usage"
    restored_tenants_dir.mkdir(parents=True)
    restored_usage_dir.mkdir(parents=True)
    (restored_tenants_dir / "tenants.json").write_bytes(
        (snapshot / "tenants.json").read_bytes()
    )
    for name in ("wallet.jsonl", "usage.jsonl"):
        (restored_usage_dir / name).write_bytes((snapshot / name).read_bytes())

    registry = TenantRegistry.from_path(restored_tenants_dir / "tenants.json")
    ctx = registry.authenticate_key(agent_key)
    assert ctx is not None and ctx.id == "acme"
    assert ctx.shared_pool is True
    assert ctx.max_concurrent_leases == 2
    assert ctx.parked_ttl_sec == 300
    tenant = registry.get("acme")
    assert tenant is not None and tenant.max_recording_bytes == 1024
    assert registry.authenticate_key("cwa_backup_restore_revoked") is None

    restored_wallet = WalletLedger(restored_usage_dir)
    assert restored_wallet.balance_micro_usd("acme") == before_balance
    assert restored_wallet.last_charge_key("acme") == before_cursor
    assert restored_wallet.last_charge_period_end("acme") == before_period_end

    # Idempotency survives the restore: re-appending the same charge is a no-op.
    period_end = T0 + timedelta(seconds=120)
    assert not restored_wallet.append(
        WalletEvent(
            ts=period_end,
            kind="charge",
            tenant_id="acme",
            amount_micro_usd=-250_000,
            idempotency_key=charge_idempotency_key("acme", period_end),
            period_start=T0,
            period_end=period_end,
            billable_active_sec=120.0,
            billable_parked_sec=0.0,
            storage_bytes=1024,
            breakdown={"active": -250_000},
        )
    )
    assert restored_wallet.balance_micro_usd("acme") == before_balance

    after_report = build_usage_report(
        UsageLedger(restored_usage_dir).load(),
        tenant_id=None,
        from_dt=T0 - timedelta(minutes=1),
        to_dt=T0 + timedelta(hours=1),
    )
    assert after_report == before_report


def test_backup_script_rejects_torn_jsonl_line(tmp_path: Path):
    tenants_path, usage_dir, _ = _fixture_state(tmp_path)
    with open(usage_dir / "wallet.jsonl", "a", encoding="utf-8") as fh:
        fh.write('{"ts": "2026-01-01T12:00:00Z", "kind": "topup", "tenan')  # torn

    result = _run_backup(tmp_path / "backup", tenants=tenants_path, usage_dir=usage_dir)
    assert result.returncode != 0
    assert "INVALID wallet.jsonl" in result.stderr
    # A failed verification must leave no snapshot behind.
    assert list((tmp_path / "backup").glob("ledger-backup-*")) == []


def test_backup_script_skips_missing_optional_ledgers(tmp_path: Path):
    tenants_path, usage_dir, _ = _fixture_state(tmp_path)
    (usage_dir / "usage.jsonl").unlink()

    result = _run_backup(tmp_path / "backup", tenants=tenants_path, usage_dir=usage_dir)
    assert result.returncode == 0, result.stderr
    assert "usage.jsonl" in result.stderr  # skipped notice
    snapshots = list((tmp_path / "backup").glob("ledger-backup-*"))
    assert {p.name for p in snapshots[0].iterdir()} == {
        "tenants.json",
        "wallet.jsonl",
        "SHA256SUMS",
    }


def test_backup_script_fails_when_tenants_file_missing(tmp_path: Path):
    _tenants_path, usage_dir, _ = _fixture_state(tmp_path)
    result = _run_backup(
        tmp_path / "backup",
        tenants=tmp_path / "does-not-exist" / "tenants.json",
        usage_dir=usage_dir,
    )
    assert result.returncode == 2
    assert "tenants file not found" in result.stderr
    assert list((tmp_path / "backup").glob("ledger-backup-*")) == []


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
