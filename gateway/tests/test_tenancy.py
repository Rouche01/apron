"""Soft tenancy: registry auth, seat allowlists, cross-tenant 404."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import runtime  # noqa: E402
from inventory import WorkerSpec
from pool import SessionPool
from recording import RecordingStore
from tenancy import Tenant, TenantRegistry, filter_seats, ops_context, oss_context


def test_registry_auth_and_duplicates(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "acme",
                        "api_keys": ["key-acme"],
                        "seat_ids": ["desk1", "desk1b"],
                        "max_concurrent_leases": 1,
                        "max_lease_ttl_sec": 120,
                    },
                    {
                        "id": "beta",
                        "api_keys": ["key-beta"],
                        "seat_ids": ["desk2"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    acme = reg.authenticate_key("key-acme")
    assert acme is not None and acme.id == "acme"
    assert acme.may_use_seat("desk1")
    assert not acme.may_use_seat("desk2")
    assert acme.max_concurrent_leases == 1
    assert acme.clamp_ttl_sec(9999) == 120
    assert acme.clamp_ttl_sec(None) == 120
    beta = reg.authenticate_key("key-beta")
    assert beta is not None and beta.max_concurrent_leases is None  # absent = inherit
    assert beta.clamp_ttl_sec(600) == 600
    assert reg.authenticate_key("nope") is None

    bad = tmp_path / "dup.json"
    bad.write_text(
        json.dumps(
            {
                "tenants": [
                    {"id": "a", "api_keys": ["same"], "seat_ids": ["desk1"]},
                    {"id": "b", "api_keys": ["same"], "seat_ids": ["desk2"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate"):
        TenantRegistry.from_path(bad)


def test_registry_empty_file_and_billing_fields(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "acme",
                        "api_keys": ["key-acme"],
                        "seat_ids": ["desk1"],
                        "email": "a@example.com",
                        "plan": "starter",
                        "stripe_customer_id": "cus_1",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    assert reg.path == path
    t = reg.get("acme")
    assert t is not None
    assert t.email == "a@example.com"
    assert t.plan == "starter"
    assert t.stripe_customer_id == "cus_1"
    assert t.seat_ids == frozenset({"desk1"})
    assert reg.get("missing") is None

    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    empty_reg = TenantRegistry.from_path(empty)
    assert empty_reg.iter_tenants() == []
    assert empty_reg.tenant_ids() == []


def test_upsert_reload_atomic(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    reg = TenantRegistry.from_path(path)

    created = reg.upsert_tenant(
        Tenant(
            id="acme",
            api_keys=frozenset({"key-acme"}),
            seat_ids=frozenset({"desk1"}),
            max_concurrent_leases=1,
            max_lease_ttl_sec=None,
            max_recording_bytes=None,
            email="a@example.com",
            plan="starter",
            stripe_customer_id="cus_1",
        )
    )
    assert created.id == "acme"
    assert reg.authenticate_key("key-acme") is not None
    stored = reg.get("acme")
    assert stored is not None and stored.seat_ids == frozenset({"desk1"})

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["tenants"][0]["id"] == "acme"
    assert on_disk["tenants"][0]["stripe_customer_id"] == "cus_1"
    assert on_disk["tenants"][0]["plan"] == "starter"
    assert not path.with_suffix(".json.tmp").exists()

    # Seat clash with another tenant
    with pytest.raises(ValueError, match="already claimed"):
        reg.upsert_tenant(
            Tenant(
                id="beta",
                api_keys=frozenset({"key-beta"}),
                seat_ids=frozenset({"desk1"}),
                max_concurrent_leases=1,
                max_lease_ttl_sec=None,
                max_recording_bytes=None,
            )
        )

    # External edit then reload
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "acme",
                        "api_keys": ["key-acme", "key-acme-2"],
                        "seat_ids": ["desk1", "desk2"],
                        "max_concurrent_leases": 2,
                        "plan": "pro",
                        "stripe_customer_id": "cus_1",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    reg.reload()
    assert reg.authenticate_key("key-acme-2") is not None
    acme = reg.get("acme")
    assert acme is not None and acme.plan == "pro"
    assert acme.seat_ids == frozenset({"desk1", "desk2"})

    # Suspend-style upsert: empty seats/keys still round-trip
    reg.upsert_tenant(
        Tenant(
            id="acme",
            api_keys=frozenset(),
            seat_ids=frozenset(),
            max_concurrent_leases=1,
            max_lease_ttl_sec=None,
            max_recording_bytes=None,
            stripe_customer_id="cus_1",
            plan="starter",
        )
    )
    reg.reload()
    acme = reg.get("acme")
    assert acme is not None
    assert acme.stripe_customer_id == "cus_1"
    assert acme.seat_ids == frozenset()
    assert reg.authenticate_key("key-acme") is None


def test_hashed_api_key_auth_and_round_trip(tmp_path: Path):
    from tenancy import hash_api_key

    key = "cwa_hashed_key_123"
    digest = hash_api_key(key)
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "payg",
                        "api_keys": [],
                        "api_key_hashes": [digest],
                        "seat_ids": [],
                        "shared_pool": True,
                        "plan": "starter",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    ctx = reg.authenticate_key(key)
    assert ctx is not None and ctx.id == "payg" and ctx.shared_pool is True
    assert reg.authenticate_key("cwa_wrong") is None
    # The stored digest itself is not a usable bearer token.
    assert reg.authenticate_key(digest) is None

    tenant = reg.get("payg")
    assert tenant is not None
    assert tenant.api_key_hashes == frozenset({digest})
    assert tenant.api_keys == frozenset()

    reg.upsert_tenant(tenant)
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert disk["tenants"][0]["api_key_hashes"] == [digest]
    reg.reload()
    assert reg.authenticate_key(key) is not None

    # Plaintext-only tenants omit api_key_hashes on rewrite.
    reg.upsert_tenant(
        Tenant(
            id="plain",
            api_keys=frozenset({"key-plain"}),
            seat_ids=frozenset(),
        )
    )
    disk = json.loads(path.read_text(encoding="utf-8"))
    rows = {r["id"]: r for r in disk["tenants"]}
    assert "api_key_hashes" not in rows["plain"]
    assert rows["payg"]["api_key_hashes"] == [digest]


@pytest.mark.parametrize(
    "bad", ["not-hex", "A" * 64, "0" * 63, "g" * 64, 123]
)
def test_invalid_api_key_hash_rejected(tmp_path: Path, bad):
    path = tmp_path / "bad-hash.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "payg",
                        "api_key_hashes": [bad],
                        "seat_ids": [],
                        "shared_pool": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="api_key_hashes"):
        TenantRegistry.from_path(path)


def test_hashed_key_duplicate_and_cross_form_rejected(tmp_path: Path):
    from tenancy import hash_api_key

    shared = hash_api_key("key-same")

    def _write(name: str, rows: list[dict]) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps({"tenants": rows}), encoding="utf-8")
        return path

    dup_hash = _write(
        "dup-hash.json",
        [
            {"id": "a", "api_key_hashes": [shared], "seat_ids": []},
            {"id": "b", "api_key_hashes": [shared], "seat_ids": []},
        ],
    )
    with pytest.raises(ValueError, match="duplicate api_key_hash"):
        TenantRegistry.from_path(dup_hash)

    cross = _write(
        "cross.json",
        [
            {"id": "a", "api_key_hashes": [shared], "seat_ids": []},
            {"id": "b", "api_keys": ["key-same"], "seat_ids": []},
        ],
    )
    with pytest.raises(ValueError, match="clashes"):
        TenantRegistry.from_path(cross)

    cross_rev = _write(
        "cross-rev.json",
        [
            {"id": "b", "api_keys": ["key-same"], "seat_ids": []},
            {"id": "a", "api_key_hashes": [shared], "seat_ids": []},
        ],
    )
    with pytest.raises(ValueError, match="clashes|duplicate"):
        TenantRegistry.from_path(cross_rev)

    # A plaintext key equal to another tenant's stored digest is rejected too.
    literal = _write(
        "literal.json",
        [
            {"id": "a", "api_key_hashes": [shared], "seat_ids": []},
            {"id": "b", "api_keys": [shared], "seat_ids": []},
        ],
    )
    with pytest.raises(ValueError, match="clashes"):
        TenantRegistry.from_path(literal)

    path = _write(
        "upsert-clash.json",
        [{"id": "a", "api_key_hashes": [shared], "seat_ids": []}],
    )
    reg = TenantRegistry.from_path(path)
    with pytest.raises(ValueError, match="already used"):
        reg.upsert_tenant(
            Tenant(
                id="b",
                api_keys=frozenset({"key-same"}),
                seat_ids=frozenset(),
            )
        )
    with pytest.raises(ValueError, match="already used"):
        reg.upsert_tenant(
            Tenant(
                id="c",
                api_keys=frozenset(),
                seat_ids=frozenset(),
                api_key_hashes=frozenset({shared}),
            )
        )


def test_upsert_write_failure_does_not_publish_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import tenancy as tenancy_mod

    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {"tenants": [{"id": "acme", "api_keys": ["key-acme"], "seat_ids": []}]}
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)

    def _boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tenancy_mod.os, "replace", _boom)
    with pytest.raises(OSError, match="disk full"):
        reg.upsert_tenant(
            Tenant(
                id="beta",
                api_keys=frozenset({"key-beta"}),
                seat_ids=frozenset(),
                shared_pool=True,
            )
        )
    # Neither the new tenant nor a stale temp file is published.
    assert reg.get("beta") is None
    assert reg.authenticate_key("key-beta") is None
    assert not path.with_suffix(".json.tmp").exists()


def test_disabled_field_round_trip(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "acme",
                        "api_keys": ["key-acme"],
                        "seat_ids": ["desk1"],
                        "disabled": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    t = reg.get("acme")
    assert t is not None and t.disabled is True
    ctx = reg.authenticate_key("key-acme")
    assert ctx is not None and ctx.disabled is True

    reg.upsert_tenant(
        Tenant(
            id="acme",
            api_keys=frozenset({"key-acme"}),
            seat_ids=frozenset({"desk1"}),
            max_concurrent_leases=1,
            max_lease_ttl_sec=None,
            max_recording_bytes=None,
            disabled=True,
        )
    )
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert disk["tenants"][0]["disabled"] is True


def test_filter_seats():
    from tenancy import TenantContext

    seats = [{"id": "desk1"}, {"id": "desk2"}]
    ctx = TenantContext(id="acme", seat_ids=frozenset({"desk1"}), is_ops=False)
    assert [s["id"] for s in filter_seats(ctx, seats)] == ["desk1"]
    assert len(filter_seats(ops_context(), seats)) == 2
    assert len(filter_seats(oss_context(), seats)) == 2


def test_pool_allowlist_lease():
    pool = SessionPool(
        [
            WorkerSpec(id="desk1", kind="desktop", url="http://w1:8000", vnc_url="http://v1"),
            WorkerSpec(id="desk2", kind="desktop", url="http://w2:8000", vnc_url="http://v2"),
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    a = pool.lease(kind="desktop", allowed_seat_ids={"desk1"}, tenant_id="acme")
    assert a is not None and a.seat_id == "desk1"
    assert pool.session_tenant(a.session_id) == "acme"

    b = pool.lease(kind="desktop", allowed_seat_ids={"desk1"}, tenant_id="acme")
    assert b is None  # desk1 taken; cannot claim desk2

    c = pool.lease(kind="desktop", allowed_seat_ids={"desk2"}, tenant_id="beta")
    assert c is not None and c.seat_id == "desk2"


_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")


@pytest.fixture
def tenant_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "acme",
                        "api_keys": ["key-acme"],
                        "seat_ids": ["desk1"],
                    },
                    {
                        "id": "beta",
                        "api_keys": ["key-beta"],
                        "seat_ids": ["desk2"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TENANTS_PATH", str(tenants_path))

    import importlib

    import app as app_mod
    import tenancy as tenancy_mod

    # Reload registry on already-imported app module
    reg = tenancy_mod.TenantRegistry.from_path(tenants_path)
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")

    store = RecordingStore(tmp_path / "rec", ttl_sec=3600)
    monkeypatch.setattr(runtime, "recordings", store)

    fake = SessionPool(
        [
            WorkerSpec(
                id="desk1",
                kind="desktop",
                url="http://worker-1:8000",
                vnc_url="http://localhost:6081/vnc.html",
            ),
            WorkerSpec(
                id="desk2",
                kind="desktop",
                url="http://worker-2:8000",
                vnc_url="http://localhost:6082/vnc.html",
            ),
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    monkeypatch.setattr(runtime, "pool", fake)
    monkeypatch.setattr(fake, "proxy_get", lambda *a, **k: (200, {"image": "YQ=="}))
    monkeypatch.setattr(fake, "proxy_post", lambda *a, **k: (200, {"ok": True}))
    monkeypatch.setattr(
        fake,
        "worker_post",
        lambda url, path, body=None, *, timeout=None: (200, {"ok": True}),
    )

    return TestClient(app_mod.app), store


def test_tenant_isolation_api(tenant_client):
    tc, _store = tenant_client
    acme = {"Authorization": "Bearer key-acme"}
    beta = {"Authorization": "Bearer key-beta"}

    seats = tc.get("/v1/seats", headers=acme)
    assert seats.status_code == 200
    ids = [s["id"] for s in seats.json()["seats"]]
    assert ids == ["desk1"]

    lease = tc.post(
        "/v1/sessions",
        headers=acme,
        json={"agent_id": "a", "job_id": "j-acme", "record": True},
    )
    assert lease.status_code == 200, lease.text
    sid = lease.json()["session_id"]
    assert lease.json()["seat_id"] == "desk1"

    # Beta cannot see acme session
    assert tc.get(f"/v1/sessions/{sid}/screenshot", headers=beta).status_code == 404

    assert tc.get(f"/v1/sessions/{sid}/screenshot", headers=acme).status_code == 200
    assert tc.delete(f"/v1/sessions/{sid}?recycle=true", headers=acme).status_code == 200

    listed = tc.get("/v1/recordings", headers=acme)
    assert listed.status_code == 200
    rows = listed.json()["recordings"]
    assert len(rows) == 1 and rows[0]["session_id"] == sid

    assert tc.get("/v1/recordings", headers=beta).json()["recordings"] == []
    assert tc.get(f"/v1/recordings/{sid}", headers=beta).status_code == 404

    # Ops sees all seats
    ops = {"Authorization": "Bearer ops-token"}
    ops_seats = tc.get("/v1/seats", headers=ops)
    assert {s["id"] for s in ops_seats.json()["seats"]} == {"desk1", "desk2"}


def test_tenant_cannot_pin_other_seat(tenant_client):
    tc, _ = tenant_client
    acme = {"Authorization": "Bearer key-acme"}
    r = tc.post(
        "/v1/sessions",
        headers=acme,
        json={"seat_id": "desk2", "kind": "desktop"},
    )
    assert r.status_code == 404


@pytest.fixture
def capped_tenant_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Acme owns desk1+desk2 but max_concurrent_leases=1 and short TTL cap."""
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "acme",
                        "api_keys": ["key-acme"],
                        "seat_ids": ["desk1", "desk2"],
                        "max_concurrent_leases": 1,
                        "max_lease_ttl_sec": 60,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    import app as app_mod
    import tenancy as tenancy_mod

    reg = tenancy_mod.TenantRegistry.from_path(tenants_path)
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    monkeypatch.setattr(runtime, "recordings", RecordingStore(tmp_path / "rec", ttl_sec=3600))

    fake = SessionPool(
        [
            WorkerSpec(
                id="desk1",
                kind="desktop",
                url="http://worker-1:8000",
                vnc_url="http://localhost:6081/vnc.html",
            ),
            WorkerSpec(
                id="desk2",
                kind="desktop",
                url="http://worker-2:8000",
                vnc_url="http://localhost:6082/vnc.html",
            ),
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    monkeypatch.setattr(runtime, "pool", fake)
    monkeypatch.setattr(fake, "proxy_post", lambda *a, **k: (200, {"ok": True}))
    monkeypatch.setattr(
        fake,
        "worker_post",
        lambda url, path, body=None, *, timeout=None: (200, {"ok": True}),
    )
    return TestClient(app_mod.app), fake


def test_tenant_concurrent_cap_429(capped_tenant_client):
    tc, pool = capped_tenant_client
    acme = {"Authorization": "Bearer key-acme"}
    first = tc.post(
        "/v1/sessions",
        headers=acme,
        json={"job_id": "j1", "ttl_sec": 600},
    )
    assert first.status_code == 200, first.text
    # TTL clamped to 60s plan cap (not requested 600)
    from datetime import datetime, timezone

    exp = datetime.fromisoformat(first.json()["expires_at"].replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    assert 0 < (exp - now).total_seconds() <= 65

    second = tc.post(
        "/v1/sessions",
        headers=acme,
        json={"job_id": "j2"},
    )
    assert second.status_code == 429, second.text
    assert second.json()["detail"]["code"] == "tenant_lease_cap"

    # Soft park still holds the seat toward the cap
    sid = first.json()["session_id"]
    assert tc.delete(f"/v1/sessions/{sid}", headers=acme).status_code == 200
    third = tc.post("/v1/sessions", headers=acme, json={"job_id": "j3"})
    assert third.status_code == 429

    # Reattach same job does not 429
    reattach = tc.post(
        "/v1/sessions",
        headers=acme,
        json={"job_id": "j1"},
    )
    assert reattach.status_code == 200, reattach.text
    assert reattach.json()["session_id"] == sid
    assert pool.tenant_held_count("acme") == 1


def test_stale_subscription_keys_ignored_and_dropped_on_rewrite(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "legacy",
                        "api_keys": ["key-legacy"],
                        "seat_ids": ["desk1"],
                        "stripe_subscription_id": "sub_legacy",
                        "api_key_revealed_at": "2026-01-01T00:00:00Z",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    tenant = reg.get("legacy")
    assert tenant is not None
    assert reg.authenticate_key("key-legacy") is not None

    reg.upsert_tenant(tenant)
    disk = json.loads(path.read_text(encoding="utf-8"))
    row = disk["tenants"][0]
    assert "stripe_subscription_id" not in row
    assert "api_key_revealed_at" not in row
