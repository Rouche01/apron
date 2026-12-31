"""Server-side PAYG tenant provisioning (``POST /v1/admin/tenants``)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import runtime  # noqa: E402
from provisioning import (  # noqa: E402
    create_payg_tenant,
    generate_api_key,
    provisioning_token_valid,
)
from tenancy import Tenant, TenantRegistry, hash_api_key  # noqa: E402

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

_PROV_TOKEN = "prov-secret-token"


@pytest.fixture
def provisioning_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    monkeypatch.setenv("TENANTS_PATH", str(tenants_path))
    monkeypatch.setenv("PROVISIONING_TOKEN", _PROV_TOKEN)

    import app as app_mod
    import tenancy as tenancy_mod

    reg = tenancy_mod.TenantRegistry.from_path(tenants_path)
    from abuse import RateLimitConfig, SlidingWindowLimiter

    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    monkeypatch.setattr(
        runtime, "rate_limiter", SlidingWindowLimiter(RateLimitConfig())
    )
    return TestClient(app_mod.app), reg, tenants_path


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_provisioning_404_when_token_unset(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, tenants_path = provisioning_client
    monkeypatch.delenv("PROVISIONING_TOKEN", raising=False)
    r = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    assert r.status_code == 404
    assert tc.post("/v1/admin/tenants", json={}).status_code == 404
    assert reg.tenant_ids() == []
    assert json.loads(tenants_path.read_text(encoding="utf-8")) == {"tenants": []}


def test_provisioning_404_when_tenancy_off(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, _reg, _path = provisioning_client
    monkeypatch.setattr(runtime, "tenants", None)
    r = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    assert r.status_code == 404


def test_provisioning_401_rejects_missing_wrong_ops_and_tenant_keys(
    provisioning_client,
):
    tc, reg, _path = provisioning_client
    reg.upsert_tenant(
        Tenant(
            id="acme",
            api_keys=frozenset({"key-acme"}),
            seat_ids=frozenset({"desk1"}),
        )
    )
    for headers in (
        {},
        _auth("wrong-token"),
        _auth("ops-token"),
        _auth("key-acme"),
    ):
        r = tc.post("/v1/admin/tenants", headers=headers, json={})
        assert r.status_code == 401, headers
    assert reg.tenant_ids() == ["acme"]


def test_provisioning_creates_payg_tenant_and_returns_key_once(
    provisioning_client, caplog: pytest.LogCaptureFixture
):
    tc, reg, tenants_path = provisioning_client
    body = {
        "email": "buyer@example.com",
        "plan": "pro",
        "max_concurrent_leases": 3,
        "max_lease_ttl_sec": 600,
        "parked_ttl_sec": 300,
        "max_recording_bytes": 1000,
    }
    with caplog.at_level(
        logging.INFO, logger="computer.gateway.provisioning"
    ):
        r = tc.post(
            "/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json=body
        )
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "no-store"

    data = r.json()
    tid = data["tenant_id"]
    api_key = data["api_key"]
    assert tid.startswith("t_") and len(tid) == 14
    assert api_key.startswith("cwa_")
    assert data["tenant"] == {
        "id": tid,
        "email": "buyer@example.com",
        "plan": "pro",
        "shared_pool": True,
        "seat_ids": [],
        "max_concurrent_leases": 3,
        "max_lease_ttl_sec": 600,
        "parked_ttl_sec": 300,
        "max_recording_bytes": 1000,
    }

    # Key authenticates via the registry as a shared-pool PAYG tenant.
    ctx = reg.authenticate_key(api_key)
    assert ctx is not None
    assert ctx.id == tid
    assert ctx.shared_pool is True
    assert ctx.seat_ids is None
    assert ctx.max_concurrent_leases == 3

    # Only the hash is stored; the plaintext key appears nowhere on disk.
    stored = reg.get(tid)
    assert stored is not None
    assert stored.api_keys == frozenset()
    assert stored.api_key_hashes == frozenset({hash_api_key(api_key)})
    raw = tenants_path.read_text(encoding="utf-8")
    assert api_key not in raw
    row = json.loads(raw)["tenants"][0]
    assert row["api_keys"] == []
    assert row["api_key_hashes"] == [hash_api_key(api_key)]
    assert row["shared_pool"] is True
    assert row["email"] == "buyer@example.com"
    assert row["plan"] == "pro"

    # Reload from disk keeps the hashed key working.
    reg.reload()
    assert reg.authenticate_key(api_key) is not None

    # Audit line carries action/tenant/fingerprint and never the plaintext key.
    assert any(
        "action=create" in rec.message
        and tid in rec.message
        and hash_api_key(api_key)[:8] in rec.message
        for rec in caplog.records
    )
    assert api_key not in caplog.text


def test_provisioning_defaults_and_distinct_calls(provisioning_client):
    tc, reg, tenants_path = provisioning_client
    first = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    second = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    a, b = first.json(), second.json()
    assert a["tenant_id"] != b["tenant_id"]
    assert a["api_key"] != b["api_key"]
    assert a["tenant"]["shared_pool"] is True
    assert a["tenant"]["seat_ids"] == []
    assert a["tenant"]["email"] is None
    assert a["tenant"]["plan"] is None
    assert reg.authenticate_key(a["api_key"]) is not None
    assert reg.authenticate_key(b["api_key"]) is not None
    disk = json.loads(tenants_path.read_text(encoding="utf-8"))
    assert sorted(r["id"] for r in disk["tenants"]) == sorted(
        [a["tenant_id"], b["tenant_id"]]
    )


def test_provisioning_invalid_plan_returns_400(provisioning_client):
    tc, reg, tenants_path = provisioning_client
    r = tc.post(
        "/v1/admin/tenants",
        headers=_auth(_PROV_TOKEN),
        json={"plan": "enterprise"},
    )
    assert r.status_code == 400
    assert "unknown plan" in r.json()["detail"]
    assert reg.tenant_ids() == []
    assert json.loads(tenants_path.read_text(encoding="utf-8")) == {
        "tenants": []
    }


def test_provisioning_503_when_registry_unwritable(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, _reg, _path = provisioning_client
    monkeypatch.setattr(runtime, "tenants", TenantRegistry([], path=None))
    r = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={})
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "provisioning_unavailable"


def test_provisioning_503_when_token_reuses_ops_token(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, tenants_path = provisioning_client
    # runtime.API_TOKEN is "ops-token" in the fixture; reusing it must fail closed.
    monkeypatch.setenv("PROVISIONING_TOKEN", "ops-token")
    r = tc.post(
        "/v1/admin/tenants",
        headers=_auth("ops-token"),
        json={},
    )
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "provisioning_misconfigured"
    assert reg.tenant_ids() == []
    assert json.loads(tenants_path.read_text(encoding="utf-8")) == {
        "tenants": []
    }


def test_provisioning_503_when_token_matches_tenant_key(
    provisioning_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, _path = provisioning_client
    reg.upsert_tenant(
        Tenant(
            id="acme",
            api_keys=frozenset({"tenant-secret"}),
            seat_ids=frozenset(),
        )
    )
    monkeypatch.setenv("PROVISIONING_TOKEN", "tenant-secret")
    r = tc.post(
        "/v1/admin/tenants",
        headers=_auth("tenant-secret"),
        json={},
    )
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "provisioning_misconfigured"


def test_provisioning_rate_limited(provisioning_client, monkeypatch):
    from abuse import RateLimitConfig, SlidingWindowLimiter

    tc, _reg, _path = provisioning_client
    limiter = SlidingWindowLimiter(
        RateLimitConfig(provisioning_rpm=1)
    )
    monkeypatch.setattr(runtime, "rate_limiter", limiter)
    first = tc.post(
        "/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={}
    )
    assert first.status_code == 201
    second = tc.post(
        "/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json={}
    )
    assert second.status_code == 429
    assert second.json()["detail"]["code"] == "rate_limited"


def test_create_payg_tenant_validates_limits_and_plan():
    reg = TenantRegistry([], path=None)
    with pytest.raises(ValueError, match="unknown plan"):
        create_payg_tenant(reg, plan="bogus")
    with pytest.raises(ValueError, match="max_concurrent_leases"):
        create_payg_tenant(reg, max_concurrent_leases=0)
    with pytest.raises(ValueError, match="max_lease_ttl_sec"):
        create_payg_tenant(reg, max_lease_ttl_sec=10)
    with pytest.raises(ValueError, match="parked_ttl_sec"):
        create_payg_tenant(reg, parked_ttl_sec=10)
    with pytest.raises(ValueError, match="max_recording_bytes"):
        create_payg_tenant(reg, max_recording_bytes=0)
    assert reg.tenant_ids() == []

    tenant, key = create_payg_tenant(reg, plan="Starter", email=" a@b.co ")
    assert tenant.plan == "starter"
    assert tenant.email == "a@b.co"
    assert tenant.shared_pool is True
    assert tenant.seat_ids == frozenset()
    assert tenant.api_keys == frozenset()
    assert tenant.api_key_hashes == frozenset({hash_api_key(key)})
    assert reg.authenticate_key(key) is not None


def test_generate_api_key_and_provisioning_token(
    monkeypatch: pytest.MonkeyPatch,
):
    keys = {generate_api_key() for _ in range(20)}
    assert len(keys) == 20
    assert all(k.startswith("cwa_") and len(k) > 20 for k in keys)

    monkeypatch.delenv("PROVISIONING_TOKEN", raising=False)
    assert not provisioning_token_valid("anything")
    monkeypatch.setenv("PROVISIONING_TOKEN", "  secret  ")
    assert provisioning_token_valid("secret")
    assert not provisioning_token_valid("wrong")
    assert not provisioning_token_valid("")
