"""Soft tenancy: registry auth, seat allowlists, cross-tenant 404."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from key_helpers import key_entry, tenant_key, tenant_row, tenant_with_keys

import runtime  # noqa: E402
from inventory import WorkerSpec
from pool import SessionPool
from recording import RecordingStore
from tenancy import (
    Tenant,
    TenantKey,
    TenantRegistry,
    filter_seats,
    hash_api_key,
    ops_context,
    oss_context,
    validate_tenants_document,
)


def test_registry_auth_and_duplicates(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    tenant_row(
                        "acme",
                        "key-acme",
                        seat_ids=["desk1", "desk1b"],
                        max_concurrent_leases=1,
                        max_lease_ttl_sec=120,
                    ),
                    tenant_row("beta", "key-beta", seat_ids=["desk2"]),
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    acme = reg.authenticate_key("key-acme")
    assert acme is not None and acme.id == "acme"
    assert acme.key_kind == "agent"
    assert acme.key_id == tenant_key("key-acme").id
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
                    tenant_row("a", "same", seat_ids=["desk1"]),
                    tenant_row("b", "same", seat_ids=["desk2"]),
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
                    tenant_row(
                        "acme",
                        "key-acme",
                        seat_ids=["desk1"],
                        email="a@example.com",
                        plan="starter",
                        stripe_customer_id="cus_1",
                    )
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
        tenant_with_keys(
            "acme",
            "key-acme",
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
            tenant_with_keys(
                "beta",
                "key-beta",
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
                    tenant_row(
                        "acme",
                        "key-acme",
                        "key-acme-2",
                        seat_ids=["desk1", "desk2"],
                        max_concurrent_leases=2,
                        plan="pro",
                        stripe_customer_id="cus_1",
                    )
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
        tenant_with_keys(
            "acme",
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


def test_structured_key_auth_and_round_trip(tmp_path: Path):
    key = "cwa_hashed_key_123"
    digest = hash_api_key(key)
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "payg",
                        "keys": [
                            {
                                "id": "k_agent1",
                                "hash": digest,
                                "kind": "agent",
                                "label": "primary",
                                "created_at": "2026-01-01T00:00:00Z",
                            }
                        ],
                        "seat_ids": [],
                        "shared_pool": True,
                        "plan": "starter",
                        "managed_by": "provisioner",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    ctx = reg.authenticate_key(key)
    assert ctx is not None and ctx.id == "payg" and ctx.shared_pool is True
    assert ctx.key_kind == "agent"
    assert ctx.key_id == "k_agent1"
    assert reg.authenticate_key("cwa_wrong") is None
    # The stored digest itself is not a usable bearer token.
    assert reg.authenticate_key(digest) is None

    tenant = reg.get("payg")
    assert tenant is not None
    assert tenant.keys == (
        TenantKey(
            id="k_agent1",
            hash=digest,
            kind="agent",
            created_at="2026-01-01T00:00:00Z",
            label="primary",
        ),
    )
    assert tenant.managed_by == "provisioner"

    reg.upsert_tenant(tenant)
    disk = json.loads(path.read_text(encoding="utf-8"))
    row = disk["tenants"][0]
    assert row["keys"] == [
        {
            "id": "k_agent1",
            "hash": digest,
            "kind": "agent",
            "label": "primary",
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    assert "api_keys" not in row and "api_key_hashes" not in row
    assert row["managed_by"] == "provisioner"
    reg.reload()
    assert reg.authenticate_key(key) is not None

    # Tenants without label/revoked_at/managed_by omit those fields on rewrite.
    reg.upsert_tenant(tenant_with_keys("plain", "key-plain"))
    disk = json.loads(path.read_text(encoding="utf-8"))
    rows = {r["id"]: r for r in disk["tenants"]}
    assert rows["plain"]["keys"] == [
        {
            "id": tenant_key("key-plain").id,
            "hash": hash_api_key("key-plain"),
            "kind": "agent",
            "created_at": "2026-01-01T00:00:00Z",
        }
    ]
    assert "managed_by" not in rows["plain"]
    assert "label" not in rows["plain"]["keys"][0]
    assert "revoked_at" not in rows["plain"]["keys"][0]
    assert rows["payg"]["keys"] == row["keys"]


def test_revoked_key_no_longer_authenticates(tmp_path: Path):
    path = tmp_path / "revoked.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    tenant_row(
                        "acme",
                        key_entry(
                            "key-revoked",
                            revoked_at="2026-02-01T00:00:00Z",
                        ),
                        "key-live",
                        seat_ids=["desk1"],
                    )
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    assert reg.authenticate_key("key-revoked") is None
    ctx = reg.authenticate_key("key-live")
    assert ctx is not None and ctx.id == "acme" and ctx.key_kind == "agent"
    tenant = reg.get("acme")
    assert tenant is not None and len(tenant.keys) == 2
    revoked = [k for k in tenant.keys if k.revoked_at is not None]
    assert len(revoked) == 1
    assert revoked[0].id == tenant_key("key-revoked").id

    # Serialization keeps the revoked entry (audit trail).
    reg.upsert_tenant(tenant)
    disk = json.loads(path.read_text(encoding="utf-8"))
    entries = {e["id"]: e for e in disk["tenants"][0]["keys"]}
    revoked_id = tenant_key("key-revoked").id
    assert entries[revoked_id]["revoked_at"] == "2026-02-01T00:00:00Z"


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
                        "keys": [
                            {
                                "id": "k_bad",
                                "hash": bad,
                                "kind": "agent",
                                "created_at": "2026-01-01T00:00:00Z",
                            }
                        ],
                        "seat_ids": [],
                        "shared_pool": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="hash"):
        TenantRegistry.from_path(path)


def test_duplicate_key_id_and_hash_rejected(tmp_path: Path):
    shared = hash_api_key("key-same")

    def _write(name: str, rows: list[dict]) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps({"tenants": rows}), encoding="utf-8")
        return path

    def _entry(key_id: str, digest: str) -> dict:
        return {
            "id": key_id,
            "hash": digest,
            "kind": "agent",
            "created_at": "2026-01-01T00:00:00Z",
        }

    dup_hash = _write(
        "dup-hash.json",
        [
            {"id": "a", "keys": [_entry("k_a", shared)], "seat_ids": []},
            {"id": "b", "keys": [_entry("k_b", shared)], "seat_ids": []},
        ],
    )
    with pytest.raises(ValueError, match="duplicate key hash"):
        TenantRegistry.from_path(dup_hash)

    dup_hash_same_tenant = _write(
        "dup-hash-same.json",
        [
            {
                "id": "a",
                "keys": [_entry("k_a", shared), _entry("k_b", shared)],
                "seat_ids": [],
            }
        ],
    )
    with pytest.raises(ValueError, match="duplicate key hash"):
        TenantRegistry.from_path(dup_hash_same_tenant)

    dup_id = _write(
        "dup-id.json",
        [
            {"id": "a", "keys": [_entry("k_same", shared)], "seat_ids": []},
            {
                "id": "b",
                "keys": [_entry("k_same", hash_api_key("other-key"))],
                "seat_ids": [],
            },
        ],
    )
    with pytest.raises(ValueError, match="duplicate key id"):
        TenantRegistry.from_path(dup_id)

    # Duplicate is rejected even when one copy is revoked.
    revoked_dup = _write(
        "dup-revoked.json",
        [
            {
                "id": "a",
                "keys": [
                    _entry("k_a", shared),
                    {
                        **_entry("k_b", shared),
                        "revoked_at": "2026-02-01T00:00:00Z",
                    },
                ],
                "seat_ids": [],
            }
        ],
    )
    with pytest.raises(ValueError, match="duplicate key hash"):
        TenantRegistry.from_path(revoked_dup)

    # Upsert rejects a key clash against another tenant.
    path = _write(
        "upsert-clash.json",
        [{"id": "a", "keys": [_entry("k_a", shared)], "seat_ids": []}],
    )
    reg = TenantRegistry.from_path(path)
    with pytest.raises(ValueError, match="duplicate key hash"):
        reg.upsert_tenant(
            tenant_with_keys(
                "b",
                TenantKey(
                    id="k_b",
                    hash=shared,
                    kind="agent",
                    created_at="2026-01-01T00:00:00Z",
                ),
            )
        )
    with pytest.raises(ValueError, match="duplicate key id"):
        reg.upsert_tenant(
            tenant_with_keys(
                "c",
                TenantKey(
                    id="k_a",
                    hash=hash_api_key("key-other"),
                    kind="agent",
                    created_at="2026-01-01T00:00:00Z",
                ),
            )
        )


def test_legacy_key_fields_rejected(tmp_path: Path):
    for legacy_row in (
        {"id": "acme", "api_keys": ["key-acme"], "seat_ids": []},
        {
            "id": "acme",
            "api_key_hashes": [hash_api_key("key-acme")],
            "seat_ids": [],
        },
        {"id": "acme", "api_keys": [], "seat_ids": []},
    ):
        path = tmp_path / "legacy.json"
        path.write_text(json.dumps({"tenants": [legacy_row]}), encoding="utf-8")
        with pytest.raises(ValueError, match="no longer supported"):
            TenantRegistry.from_path(path)


@pytest.mark.parametrize(
    "bad_key, match",
    [
        (
            {
                "id": "",
                "hash": "0" * 64,
                "kind": "agent",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "id is required",
        ),
        (
            {
                "id": "k_a",
                "hash": "0" * 64,
                "kind": "bogus",
                "created_at": "2026-01-01T00:00:00Z",
            },
            "kind",
        ),
        (
            {
                "id": "k_a",
                "hash": "0" * 64,
                "kind": "agent",
                "created_at": "",
            },
            "created_at",
        ),
        (
            {
                "id": "k_a",
                "hash": "0" * 64,
                "kind": "agent",
                "created_at": "2026-01-01T00:00:00Z",
                "label": 5,
            },
            "label",
        ),
        (
            {
                "id": "k_a",
                "hash": "0" * 64,
                "kind": "agent",
                "created_at": "2026-01-01T00:00:00Z",
                "revoked_at": "",
            },
            "revoked_at",
        ),
        (
            {
                "id": "k_a",
                "hash": "0" * 64,
                "kind": "agent",
                "created_at": "not-a-date",
            },
            "ISO-8601",
        ),
        (
            {
                "id": "k_a",
                "hash": "0" * 64,
                "kind": "agent",
                "created_at": "2026-01-01T00:00:00Z",
                "revoked_at": "2026-13-99",
            },
            "ISO-8601",
        ),
        ("not-an-object", "must be an object"),
    ],
)
def test_invalid_key_entry_rejected(tmp_path: Path, bad_key, match: str):
    path = tmp_path / "bad-key.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {"id": "payg", "keys": [bad_key], "seat_ids": []}
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=match):
        TenantRegistry.from_path(path)


def test_upsert_write_failure_does_not_publish_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import tenancy as tenancy_mod

    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps({"tenants": [tenant_row("acme", "key-acme")]}),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)

    def _boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tenancy_mod.os, "replace", _boom)
    with pytest.raises(OSError, match="disk full"):
        reg.upsert_tenant(
            tenant_with_keys("beta", "key-beta", shared_pool=True)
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
                    tenant_row(
                        "acme", "key-acme", seat_ids=["desk1"], disabled=True
                    )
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
        tenant_with_keys(
            "acme",
            "key-acme",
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
                    tenant_row("acme", "key-acme", seat_ids=["desk1"]),
                    tenant_row("beta", "key-beta", seat_ids=["desk2"]),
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
                    tenant_row(
                        "acme",
                        "key-acme",
                        seat_ids=["desk1", "desk2"],
                        max_concurrent_leases=1,
                        max_lease_ttl_sec=60,
                    )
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
                    tenant_row(
                        "legacy",
                        "key-legacy",
                        seat_ids=["desk1"],
                        stripe_subscription_id="sub_legacy",
                        api_key_revealed_at="2026-01-01T00:00:00Z",
                    )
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


def test_context_key_fields_none_for_ops_and_oss():
    assert ops_context().key_kind is None and ops_context().key_id is None
    assert oss_context().key_kind is None and oss_context().key_id is None


def test_mutate_tenant_persists_and_merges_sequential_updates(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps({"tenants": [tenant_row("acme", "key-acme", seat_ids=["desk1"])]}),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)

    added = reg.mutate_tenant(
        "acme",
        lambda t: replace(t, keys=t.keys + (tenant_key("key-added"),)),
    )
    added_id = tenant_key("key-added").id
    acme_id = tenant_key("key-acme").id
    assert {k.id for k in added.keys} == {acme_id, added_id}
    assert reg.authenticate_key("key-added") is not None
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert {e["id"] for e in disk["tenants"][0]["keys"]} == {acme_id, added_id}

    # Second mutation (revoke) starts from the latest persisted row.
    revoked_at = "2026-02-01T00:00:00Z"
    revoked = reg.mutate_tenant(
        "acme",
        lambda t: replace(
            t,
            keys=tuple(
                replace(k, revoked_at=revoked_at) if k.id == acme_id else k
                for k in t.keys
            ),
        ),
    )
    assert {k.id for k in revoked.keys} == {acme_id, added_id}
    assert reg.authenticate_key("key-acme") is None
    assert reg.authenticate_key("key-added") is not None
    disk = json.loads(path.read_text(encoding="utf-8"))
    entries = {e["id"]: e for e in disk["tenants"][0]["keys"]}
    assert entries[acme_id]["revoked_at"] == revoked_at
    assert "revoked_at" not in entries[added_id]

    # Missing tenant, id change, and duplicate key are rejected without writing.
    with pytest.raises(KeyError):
        reg.mutate_tenant("ghost", lambda t: t)
    with pytest.raises(ValueError, match="cannot change tenant id"):
        reg.mutate_tenant("acme", lambda t: replace(t, id="other"))
    before = path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate key hash"):
        reg.mutate_tenant(
            "acme",
            lambda t: replace(
                t, keys=t.keys + (tenant_key("key-added", key_id="k_other"),)
            ),
        )
    assert path.read_text(encoding="utf-8") == before
    unchanged = reg.get("acme")
    assert unchanged is not None and len(unchanged.keys) == 2


def test_mutate_tenant_rejects_seat_overlap_with_other_tenant(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    tenant_row("acme", "key-acme", seat_ids=["desk1"]),
                    tenant_row("beta", "key-beta", seat_ids=["desk2"]),
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)
    before = path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="already claimed"):
        reg.mutate_tenant(
            "beta",
            lambda t: replace(t, seat_ids=frozenset({"desk1", "desk2"})),
        )
    assert path.read_text(encoding="utf-8") == before
    beta = reg.get("beta")
    assert beta is not None and beta.seat_ids == frozenset({"desk2"})


def test_mutate_tenant_rereads_disk_before_applying(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps({"tenants": [tenant_row("acme", "key-a")]}), encoding="utf-8"
    )
    reg = TenantRegistry.from_path(path)
    # Simulate another process adding a key on disk after this registry loaded.
    path.write_text(
        json.dumps({"tenants": [tenant_row("acme", "key-a", "key-external")]}),
        encoding="utf-8",
    )
    updated = reg.mutate_tenant(
        "acme", lambda t: replace(t, keys=t.keys + (tenant_key("key-b"),))
    )
    expected = {
        tenant_key("key-a").id,
        tenant_key("key-external").id,
        tenant_key("key-b").id,
    }
    assert {k.id for k in updated.keys} == expected
    assert reg.authenticate_key("key-external") is not None
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert {e["id"] for e in disk["tenants"][0]["keys"]} == expected


def test_mutate_tenant_in_memory_without_path():
    reg = TenantRegistry([tenant_with_keys("acme", "key-acme")], path=None)
    updated = reg.mutate_tenant(
        "acme", lambda t: replace(t, max_concurrent_leases=2)
    )
    assert updated.max_concurrent_leases == 2
    got = reg.get("acme")
    assert got is not None and got.max_concurrent_leases == 2
    with pytest.raises(KeyError):
        reg.mutate_tenant("missing", lambda t: t)


def test_mutate_write_failure_does_not_publish_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import tenancy as tenancy_mod

    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps({"tenants": [tenant_row("acme", "key-acme")]}),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(path)

    def _boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tenancy_mod.os, "replace", _boom)
    with pytest.raises(OSError, match="disk full"):
        reg.mutate_tenant(
            "acme",
            lambda t: replace(t, keys=t.keys + (tenant_key("key-beta"),)),
        )
    assert reg.authenticate_key("key-beta") is None
    assert reg.authenticate_key("key-acme") is not None
    acme = reg.get("acme")
    assert acme is not None and len(acme.keys) == 1
    assert not path.with_suffix(".json.tmp").exists()
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert len(disk["tenants"][0]["keys"]) == 1


def test_validate_tenants_document_reports_every_bad_row():
    raw = {
        "tenants": [
            tenant_row("ok", "key-ok"),
            tenant_row(
                "bad-shared", "key-shared", shared_pool=True, seat_ids=["desk1"]
            ),
            {"id": "legacy", "api_keys": ["plaintext"]},
            {"seat_ids": []},
        ]
    }
    errors = validate_tenants_document(raw)
    assert len(errors) == 3
    text = "\n".join(errors)
    assert "tenants[1].shared_pool requires empty seat_ids" in text
    assert "tenants[2].api_keys is no longer supported" in text
    assert "tenants[3].id is required" in text
    assert validate_tenants_document({"tenants": [tenant_row("ok", "key-ok")]}) == []
    assert validate_tenants_document({}) == ['tenants file must be {"tenants": [...]}']


def test_validate_tenants_document_reports_cross_row_errors():
    raw = {"tenants": [tenant_row("dup", "key-a"), tenant_row("dup", "key-b")]}
    errors = validate_tenants_document(raw)
    assert errors == ["duplicate tenant id 'dup'"]

    raw = {"tenants": [tenant_row("a", "same-key"), tenant_row("b", "same-key")]}
    errors = validate_tenants_document(raw)
    assert len(errors) == 1 and "duplicate key hash" in errors[0]
