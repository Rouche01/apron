"""Tenant storage quotas stay in sync with tenant writes (no restart needed)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient
from key_helpers import tenant_row, tenant_with_keys

import runtime  # noqa: E402
from recording import RecordingStore  # noqa: E402
from tenancy import TenantRegistry  # noqa: E402
from tenant_quotas import attach_quota_sync  # noqa: E402
from workspace import WorkspaceStore  # noqa: E402

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")


def _stores(tmp_path: Path) -> tuple[RecordingStore, WorkspaceStore]:
    return RecordingStore(tmp_path / "rec"), WorkspaceStore(tmp_path / "ws")


def test_attach_quota_sync_applies_existing_and_tracks_writes(tmp_path: Path):
    rec, ws = _stores(tmp_path)
    acme = tenant_with_keys("acme", "key-acme", max_recording_bytes=5000)
    reg = TenantRegistry([acme])
    attach_quota_sync(reg, rec, ws)

    assert rec._quota == {"acme": 5000}
    assert ws._quota == {"acme": 5000}

    # A later upsert (whole row) updates both stores.
    reg.upsert_tenant(replace(acme, max_recording_bytes=9000))
    assert rec._quota == {"acme": 9000}
    assert ws._quota == {"acme": 9000}

    # A mutate_tenant that clears the quota removes the entries.
    reg.mutate_tenant("acme", lambda t: replace(t, max_recording_bytes=None))
    assert "acme" not in rec._quota
    assert "acme" not in ws._quota


def test_reload_reapplies_quotas(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    tenant_row("acme", "key-acme", max_recording_bytes=1000)
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    rec, ws = _stores(tmp_path)
    attach_quota_sync(reg, rec, ws)
    assert rec._quota == {"acme": 1000}
    assert ws._quota == {"acme": 1000}

    path.write_text(
        json.dumps(
            {
                "tenants": [
                    tenant_row("acme", "key-acme", max_recording_bytes=2500)
                ]
            }
        ),
        encoding="utf-8",
    )
    reg.reload()
    assert rec._quota == {"acme": 2500}
    assert ws._quota == {"acme": 2500}


def test_provisioning_applies_quota_without_restart(
    tmp_path: Path, monkeypatch
):
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    monkeypatch.setenv("TENANTS_PATH", str(path))
    monkeypatch.setenv("PROVISIONING_TOKEN", "prov-secret-token")

    import app as app_mod
    from abuse import RateLimitConfig, SlidingWindowLimiter

    reg = TenantRegistry.from_path(path)
    rec, ws = _stores(tmp_path)
    attach_quota_sync(reg, rec, ws)
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "recordings", rec)
    monkeypatch.setattr(runtime, "workspaces", ws)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    monkeypatch.setattr(
        runtime, "rate_limiter", SlidingWindowLimiter(RateLimitConfig())
    )
    tc = TestClient(app_mod.app)
    r = tc.post(
        "/v1/admin/tenants",
        headers={"Authorization": "Bearer prov-secret-token"},
        json={"max_recording_bytes": 4096},
    )
    assert r.status_code == 201, r.text
    tid = r.json()["tenant_id"]
    assert rec._quota[tid] == 4096
    assert ws._quota[tid] == 4096


def test_app_boot_attaches_quota_sync(tmp_path: Path):
    """gateway/app.py itself wires the sync at boot (no manual attach)."""
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    tenant_row("acme", "key-acme", max_recording_bytes=1234)
                ]
            }
        ),
        encoding="utf-8",
    )
    env = dict(
        os.environ,
        TENANTS_PATH=str(path),
        WORKER_INVENTORY_PATH=str(_GATEWAY_DIR / "workers.json"),
        REQUIRE_WORKER_INVENTORY="1",
        COMPUTER_API_TOKEN="",
        RECORDING_DIR=str(tmp_path / "rec"),
        WORKSPACE_DIR=str(tmp_path / "ws"),
        POOL_STATE_DIR=str(tmp_path / "pool"),
        USAGE_DIR=str(tmp_path / "usage"),
    )
    code = (
        "import json, runtime, app; "
        "print(json.dumps({'rec': runtime.recordings._quota, "
        "'ws': runtime.workspaces._quota}))"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(_GATEWAY_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout.strip().splitlines()[-1])
    assert data["rec"].get("acme") == 1234
    assert data["ws"].get("acme") == 1234
