"""Tenant key management endpoints (``/v1/keys*`` + admin keys routes)."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from key_helpers import tenant_with_keys

import runtime  # noqa: E402
from tenancy import TenantRegistry, hash_api_key  # noqa: E402
from usage import UsageLedger  # noqa: E402
from wallet import WalletLedger  # noqa: E402
from wallet_rating import WalletRates  # noqa: E402

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

_PROV_TOKEN = "prov-secret-token"
_OPS_TOKEN = "ops-token"


@pytest.fixture
def keys_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    monkeypatch.setenv("TENANTS_PATH", str(tenants_path))
    monkeypatch.setenv("PROVISIONING_TOKEN", _PROV_TOKEN)
    monkeypatch.delenv("ABUSE_DISABLED_TENANT_IDS", raising=False)

    import app as app_mod
    import tenancy as tenancy_mod
    from abuse import RateLimitConfig, SlidingWindowLimiter

    reg = tenancy_mod.TenantRegistry.from_path(tenants_path)
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", _OPS_TOKEN)
    monkeypatch.setattr(
        runtime,
        "rate_limiter",
        SlidingWindowLimiter(RateLimitConfig(provisioning_rpm=1000)),
    )
    wallet = WalletLedger(tmp_path / "wallet")
    usage_ledger = UsageLedger(tmp_path / "usage")
    monkeypatch.setattr(runtime, "wallet", wallet)
    monkeypatch.setattr(runtime, "wallet_rates", WalletRates())
    monkeypatch.setattr(runtime, "usage_ledger", usage_ledger)
    return TestClient(app_mod.app), reg, tenants_path


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _provision(tc: TestClient, **body: Any) -> dict[str, Any]:
    r = tc.post("/v1/admin/tenants", headers=_auth(_PROV_TOKEN), json=body)
    assert r.status_code == 201, r.text
    data: dict[str, Any] = r.json()
    return data


def _key_of_kind(reg: TenantRegistry, tenant_id: str, kind: str) -> Any:
    tenant = reg.get(tenant_id)
    assert tenant is not None
    return next(k for k in tenant.keys if k.kind == kind)


def test_svc_key_lists_issues_revokes_and_rotates_agent_keys(keys_client):
    tc, reg, tenants_path = keys_client
    created = _provision(tc, email="buyer@example.com")
    tid = created["tenant_id"]
    server = _auth(created["server_key"])

    listed = tc.get("/v1/keys", headers=server)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["tenant_id"] == tid
    assert len(body["keys"]) == 2
    for entry in body["keys"]:
        assert set(entry) == {
            "id",
            "kind",
            "label",
            "created_at",
            "revoked_at",
        }
        assert entry["revoked_at"] is None
        assert entry["label"] is None
        assert "hash" not in entry
    assert {e["kind"] for e in body["keys"]} == {"agent", "server"}
    assert created["api_key"] not in listed.text
    assert created["server_key"] not in listed.text
    assert hash_api_key(created["api_key"]) not in listed.text

    # Issue a labeled agent key: plaintext shown once, hash stored only.
    issued = tc.post("/v1/keys", headers=server, json={"label": "ci runner"})
    assert issued.status_code == 201, issued.text
    assert issued.headers["cache-control"] == "no-store"
    data = issued.json()
    assert data["tenant_id"] == tid
    new_plaintext = data["api_key"]
    assert new_plaintext.startswith("cwa_")
    assert data["key"]["kind"] == "agent"
    assert data["key"]["label"] == "ci runner"
    assert data["key"]["revoked_at"] is None
    assert "hash" not in data["key"]
    new_id = data["key"]["id"]

    stored = reg.get(tid)
    assert stored is not None
    record = next(k for k in stored.keys if k.id == new_id)
    assert record.hash == hash_api_key(new_plaintext)
    assert record.kind == "agent"
    assert record.label == "ci runner"
    raw = tenants_path.read_text(encoding="utf-8")
    assert new_plaintext not in raw
    assert record.hash in raw
    # The new agent key authenticates on a tenant route.
    assert (
        tc.get("/v1/wallet", headers=_auth(new_plaintext)).status_code == 200
    )

    # Default kind is agent; the body may be omitted / empty.
    defaulted = tc.post("/v1/keys", headers=server, json={})
    assert defaulted.status_code == 201, defaulted.text
    defaulted_data = defaulted.json()
    assert defaulted_data["key"]["kind"] == "agent"
    assert defaulted_data["api_key"].startswith("cwa_")
    assert defaulted_data["key"]["label"] is None

    # Revoke: metadata carries revoked_at, auth dies, repeat → 404.
    revoked = tc.delete(f"/v1/keys/{new_id}", headers=server)
    assert revoked.status_code == 200, revoked.text
    rev_body = revoked.json()
    assert rev_body["tenant_id"] == tid
    assert rev_body["key"]["id"] == new_id
    assert rev_body["key"]["revoked_at"] is not None
    assert (
        tc.get("/v1/wallet", headers=_auth(new_plaintext)).status_code == 401
    )
    repeated = tc.delete(f"/v1/keys/{new_id}", headers=server)
    assert repeated.status_code == 404, repeated.text

    # Rotate an active agent key: old dies, new works, same kind/label.
    old_plaintext = defaulted_data["api_key"]
    old_id = defaulted_data["key"]["id"]
    rotated = tc.post(f"/v1/keys/{old_id}/rotate", headers=server)
    assert rotated.status_code == 200, rotated.text
    assert rotated.headers["cache-control"] == "no-store"
    rot = rotated.json()
    assert rot["tenant_id"] == tid
    assert rot["replaced_key_id"] == old_id
    assert rot["key"]["kind"] == "agent"
    assert rot["key"]["label"] is None
    assert rot["key"]["id"] != old_id
    assert rot["api_key"].startswith("cwa_")
    assert (
        tc.get("/v1/wallet", headers=_auth(old_plaintext)).status_code == 401
    )
    assert (
        tc.get("/v1/wallet", headers=_auth(rot["api_key"])).status_code == 200
    )
    # Both entries stay listed: old soft-revoked, new active.
    entries = {
        e["id"]: e
        for e in tc.get("/v1/keys", headers=server).json()["keys"]
    }
    assert entries[old_id]["revoked_at"] is not None
    assert entries[rot["key"]["id"]]["revoked_at"] is None
    # Rotating the now-revoked key → 404.
    assert (
        tc.post(f"/v1/keys/{old_id}/rotate", headers=server).status_code == 404
    )


def test_svc_key_scope_restrictions(keys_client):
    tc, reg, _path = keys_client
    created = _provision(tc)
    tid = created["tenant_id"]
    server = _auth(created["server_key"])
    agent = _auth(created["api_key"])
    ops = _auth(_OPS_TOKEN)

    # svc cannot mint server keys.
    r = tc.post("/v1/keys", headers=server, json={"kind": "server"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {
        "ok": False,
        "error": "server keys must be issued by the provisioner",
        "code": "key_scope",
    }

    # svc cannot revoke or rotate any server key (including its own).
    server_key = _key_of_kind(reg, tid, "server")
    for method, path in (
        ("DELETE", f"/v1/keys/{server_key.id}"),
        ("POST", f"/v1/keys/{server_key.id}/rotate"),
    ):
        r = tc.request(method, path, headers=server)
        assert r.status_code == 403, (method, path, r.text)
        assert r.json()["detail"]["code"] == "key_scope"
    assert tc.get("/v1/wallet", headers=server).status_code == 200

    # Agent keys and the ops token cannot use /v1/keys at all.
    agent_key = _key_of_kind(reg, tid, "agent")
    for headers in (agent, ops):
        for method, path, body in (
            ("GET", "/v1/keys", None),
            ("POST", "/v1/keys", {}),
            ("DELETE", f"/v1/keys/{agent_key.id}", None),
            ("POST", f"/v1/keys/{agent_key.id}/rotate", None),
        ):
            r = tc.request(method, path, headers=headers, json=body)
            assert r.status_code == 403, (headers, method, path, r.text)
            assert r.json()["detail"] == {
                "ok": False,
                "error": "server key required for key management",
                "code": "key_scope",
            }


def test_unknown_key_kind_422(keys_client):
    tc, _reg, _path = keys_client
    created = _provision(tc)
    r = tc.post(
        "/v1/keys",
        headers=_auth(created["server_key"]),
        json={"kind": "bogus"},
    )
    assert r.status_code == 422, r.text
    admin = tc.post(
        f"/v1/admin/tenants/{created['tenant_id']}/keys",
        headers=_auth(_PROV_TOKEN),
        json={"kind": "bogus"},
    )
    assert admin.status_code == 422, admin.text


def test_keys_tenancy_off_404(keys_client, monkeypatch: pytest.MonkeyPatch):
    tc, _reg, _path = keys_client
    monkeypatch.setattr(runtime, "tenants", None)
    for method, path, body in (
        ("GET", "/v1/keys", None),
        ("POST", "/v1/keys", {}),
        ("DELETE", "/v1/keys/k_abc", None),
        ("POST", "/v1/keys/k_abc/rotate", None),
    ):
        r = tc.request(
            method, path, headers=_auth(_OPS_TOKEN), json=body
        )
        assert r.status_code == 404, (method, path, r.text)
        assert r.json()["detail"] == {
            "ok": False,
            "error": "tenancy required for keys",
            "code": "tenancy_required",
        }
    admin = tc.get(
        "/v1/admin/tenants/t_x/keys", headers=_auth(_PROV_TOKEN)
    )
    assert admin.status_code == 404


def test_cross_tenant_key_ids_404(keys_client):
    tc, reg, _path = keys_client
    a = _provision(tc, email="a@example.com")
    b = _provision(tc, email="b@example.com")
    tid_a = a["tenant_id"]
    a_server = _auth(a["server_key"])
    b_agent = _key_of_kind(reg, b["tenant_id"], "agent")

    # Tenant A's svc key cannot touch tenant B's key id.
    assert (
        tc.delete(f"/v1/keys/{b_agent.id}", headers=a_server).status_code
        == 404
    )
    assert (
        tc.post(
            f"/v1/keys/{b_agent.id}/rotate", headers=a_server
        ).status_code
        == 404
    )
    assert tc.get("/v1/wallet", headers=_auth(b["api_key"])).status_code == 200

    # Provisioner path is scoped to the path tenant too.
    prov = _auth(_PROV_TOKEN)
    assert (
        tc.delete(
            f"/v1/admin/tenants/{tid_a}/keys/{b_agent.id}", headers=prov
        ).status_code
        == 404
    )
    assert (
        tc.post(
            f"/v1/admin/tenants/{tid_a}/keys/{b_agent.id}/rotate",
            headers=prov,
        ).status_code
        == 404
    )
    listed = tc.get(f"/v1/admin/tenants/{tid_a}/keys", headers=prov)
    assert b_agent.id not in {k["id"] for k in listed.json()["keys"]}


def test_svc_can_revoke_last_active_agent_key(keys_client):
    tc, reg, _path = keys_client
    created = _provision(tc)
    tid = created["tenant_id"]
    agent_key = _key_of_kind(reg, tid, "agent")
    r = tc.delete(
        f"/v1/keys/{agent_key.id}", headers=_auth(created["server_key"])
    )
    assert r.status_code == 200, r.text
    assert r.json()["key"]["revoked_at"] is not None
    assert (
        tc.get("/v1/wallet", headers=_auth(created["api_key"])).status_code
        == 401
    )
    # The server key still authenticates and can list the revoked entry.
    listed = tc.get("/v1/keys", headers=_auth(created["server_key"]))
    assert listed.status_code == 200
    entry = next(e for e in listed.json()["keys"] if e["id"] == agent_key.id)
    assert entry["revoked_at"] is not None


def test_disabled_and_killed_tenant_key_guards(
    keys_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, _path = keys_client
    created = _provision(tc)
    tid = created["tenant_id"]
    server = _auth(created["server_key"])
    tenant = reg.get(tid)
    assert tenant is not None
    agent_key = _key_of_kind(reg, tid, "agent")
    server_key = _key_of_kind(reg, tid, "server")

    # disabled: true → svc auth blocked with tenant_disabled.
    reg.upsert_tenant(replace(tenant, disabled=True))
    for method, path, body in (
        ("GET", "/v1/keys", None),
        ("POST", "/v1/keys", {}),
        ("DELETE", f"/v1/keys/{agent_key.id}", None),
        ("POST", f"/v1/keys/{agent_key.id}/rotate", None),
    ):
        r = tc.request(method, path, headers=server, json=body)
        assert r.status_code == 403, (method, path, r.text)
        assert r.json()["detail"]["code"] == "tenant_disabled"

    # Admin list stays readable; admin mutations are blocked.
    prov = _auth(_PROV_TOKEN)
    admin_list = tc.get(f"/v1/admin/tenants/{tid}/keys", headers=prov)
    assert admin_list.status_code == 200, admin_list.text
    assert {k["kind"] for k in admin_list.json()["keys"]} == {
        "agent",
        "server",
    }
    for method, path, body in (
        ("POST", f"/v1/admin/tenants/{tid}/keys", {"kind": "agent"}),
        ("DELETE", f"/v1/admin/tenants/{tid}/keys/{agent_key.id}", None),
        ("POST", f"/v1/admin/tenants/{tid}/keys/{agent_key.id}/rotate", None),
        ("DELETE", f"/v1/admin/tenants/{tid}/keys/{server_key.id}", None),
    ):
        r = tc.request(method, path, headers=prov, json=body)
        assert r.status_code == 403, (method, path, r.text)
        assert r.json()["detail"]["code"] == "tenant_disabled"

    # Env kill switch behaves the same.
    reg.upsert_tenant(replace(tenant, disabled=False))
    monkeypatch.setenv("ABUSE_DISABLED_TENANT_IDS", tid)
    assert tc.get("/v1/keys", headers=server).status_code == 403
    assert (
        tc.get(f"/v1/admin/tenants/{tid}/keys", headers=prov).status_code
        == 200
    )
    blocked = tc.post(
        f"/v1/admin/tenants/{tid}/keys",
        headers=prov,
        json={"kind": "agent"},
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "tenant_disabled"


def test_admin_keys_lifecycle_and_server_key_recovery(keys_client):
    tc, _reg, tenants_path = keys_client
    created = _provision(tc, email="buyer@example.com")
    tid = created["tenant_id"]
    prov = _auth(_PROV_TOKEN)
    base = f"/v1/admin/tenants/{tid}/keys"

    listed = tc.get(base, headers=prov)
    assert listed.status_code == 200, listed.text
    assert listed.json()["tenant_id"] == tid
    initial = listed.json()["keys"]
    assert len(initial) == 2
    server_record = next(k for k in initial if k["kind"] == "server")

    # Issue both kinds; plaintext once, no-store, hashed on disk only.
    agent_resp = tc.post(
        base, headers=prov, json={"kind": "agent", "label": "ops"}
    )
    assert agent_resp.status_code == 201, agent_resp.text
    assert agent_resp.headers["cache-control"] == "no-store"
    agent_data = agent_resp.json()
    assert agent_data["key"]["kind"] == "agent"
    assert agent_data["key"]["label"] == "ops"
    assert agent_data["api_key"].startswith("cwa_")

    server_resp = tc.post(base, headers=prov, json={"kind": "server"})
    assert server_resp.status_code == 201, server_resp.text
    assert server_resp.headers["cache-control"] == "no-store"
    server_data = server_resp.json()
    assert server_data["key"]["kind"] == "server"
    assert server_data["api_key"].startswith("svc_")
    new_server_plaintext = server_data["api_key"]
    assert (
        tc.get(
            "/v1/wallet", headers=_auth(new_server_plaintext)
        ).status_code
        == 200
    )
    assert (
        tc.get("/v1/usage", headers=_auth(new_server_plaintext)).status_code
        == 200
    )
    raw = tenants_path.read_text(encoding="utf-8")
    assert new_server_plaintext not in raw
    assert agent_data["api_key"] not in raw

    # Rotate a server key via the provisioner: old dies, new works.
    rotated = tc.post(
        f"{base}/{server_data['key']['id']}/rotate", headers=prov
    )
    assert rotated.status_code == 200, rotated.text
    assert rotated.headers["cache-control"] == "no-store"
    rot = rotated.json()
    assert rot["replaced_key_id"] == server_data["key"]["id"]
    assert rot["key"]["kind"] == "server"
    assert rot["key"]["id"] != server_data["key"]["id"]
    assert rot["api_key"].startswith("svc_")
    assert (
        tc.get("/v1/wallet", headers=_auth(new_server_plaintext)).status_code
        == 401
    )
    assert (
        tc.get("/v1/wallet", headers=_auth(rot["api_key"])).status_code
        == 200
    )
    # The rotated server key can manage tenant keys.
    assert tc.get("/v1/keys", headers=_auth(rot["api_key"])).status_code == 200

    # The provisioner may revoke the last active server key (recovery path).
    revoked = tc.delete(f"{base}/{rot['key']['id']}", headers=prov)
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["key"]["revoked_at"] is not None
    assert (
        tc.get("/v1/wallet", headers=_auth(rot["api_key"])).status_code == 401
    )
    # Recovery: issue a fresh server key and it works.
    recovered = tc.post(base, headers=prov, json={"kind": "server"})
    assert recovered.status_code == 201, recovered.text
    recovered_plaintext = recovered.json()["api_key"]
    assert (
        tc.get("/v1/keys", headers=_auth(recovered_plaintext)).status_code
        == 200
    )
    # Revoking the original created server key is also allowed.
    assert (
        tc.delete(f"{base}/{server_record['id']}", headers=prov).status_code
        == 200
    )


def test_admin_keys_auth_401_404_and_managed_by(
    keys_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, _path = keys_client
    created = _provision(tc)
    tid = created["tenant_id"]
    base = f"/v1/admin/tenants/{tid}/keys"
    wrong_headers = (
        {},
        _auth("wrong-token"),
        _auth(_OPS_TOKEN),
        _auth(created["api_key"]),
        _auth(created["server_key"]),
    )
    for headers in wrong_headers:
        assert tc.get(base, headers=headers).status_code == 401, headers
        assert tc.post(base, headers=headers, json={}).status_code == 401
        assert tc.delete(f"{base}/k_x", headers=headers).status_code == 401
        assert tc.post(f"{base}/k_x/rotate", headers=headers).status_code == 401

    # Token unset → 404 for every admin key route.
    prov = _auth(_PROV_TOKEN)
    monkeypatch.delenv("PROVISIONING_TOKEN", raising=False)
    assert tc.get(base, headers=prov).status_code == 404
    assert tc.post(base, headers=prov, json={}).status_code == 404
    monkeypatch.setenv("PROVISIONING_TOKEN", _PROV_TOKEN)

    # Unknown, manual shared-pool (no managed_by), and non-shared tenants → 404.
    assert (
        tc.get(
            "/v1/admin/tenants/t_missing/keys", headers=prov
        ).status_code
        == 404
    )
    reg.upsert_tenant(
        tenant_with_keys(
            "manual", "key-manual", shared_pool=True, plan="starter"
        )
    )
    reg.upsert_tenant(
        tenant_with_keys(
            "reserved",
            "key-reserved",
            seat_ids=frozenset({"desk1"}),
            managed_by="provisioner",
        )
    )
    for tenant_id in ("manual", "reserved"):
        assert (
            tc.get(
                f"/v1/admin/tenants/{tenant_id}/keys", headers=prov
            ).status_code
            == 404
        )
        assert (
            tc.post(
                f"/v1/admin/tenants/{tenant_id}/keys",
                headers=prov,
                json={},
            ).status_code
            == 404
        )

    # Managed shared-pool rows are reachable even without the create endpoint.
    reg.upsert_tenant(
        tenant_with_keys(
            "manual_prov",
            "key-manual-prov",
            shared_pool=True,
            managed_by="provisioner",
        )
    )
    assert (
        tc.get(
            "/v1/admin/tenants/manual_prov/keys", headers=prov
        ).status_code
        == 200
    )
    issued = tc.post(
        "/v1/admin/tenants/manual_prov/keys",
        headers=prov,
        json={"kind": "agent"},
    )
    assert issued.status_code == 201, issued.text


def test_revoke_and_rotate_unknown_or_revoked_keys_404(keys_client):
    tc, reg, _path = keys_client
    created = _provision(tc)
    tid = created["tenant_id"]
    server = _auth(created["server_key"])
    prov = _auth(_PROV_TOKEN)
    base = f"/v1/admin/tenants/{tid}/keys"

    # svc: unknown key id → 404.
    assert tc.delete("/v1/keys/k_missing", headers=server).status_code == 404
    assert (
        tc.post("/v1/keys/k_missing/rotate", headers=server).status_code
        == 404
    )
    agent_key = _key_of_kind(reg, tid, "agent")
    assert (
        tc.delete(f"/v1/keys/{agent_key.id}", headers=server).status_code
        == 200
    )
    assert (
        tc.delete(f"/v1/keys/{agent_key.id}", headers=server).status_code
        == 404
    )
    assert (
        tc.post(
            f"/v1/keys/{agent_key.id}/rotate", headers=server
        ).status_code
        == 404
    )

    # Admin: unknown and revoked key ids → 404 (same for both kinds).
    assert tc.delete(f"{base}/k_missing", headers=prov).status_code == 404
    assert (
        tc.post(f"{base}/k_missing/rotate", headers=prov).status_code == 404
    )
    assert (
        tc.delete(f"{base}/{agent_key.id}", headers=prov).status_code == 404
    )
    assert (
        tc.post(f"{base}/{agent_key.id}/rotate", headers=prov).status_code
        == 404
    )


def test_key_audit_lines_never_contain_secrets(
    keys_client, caplog: pytest.LogCaptureFixture
):
    tc, reg, tenants_path = keys_client
    created = _provision(tc)
    tid = created["tenant_id"]
    server = _auth(created["server_key"])

    with caplog.at_level(logging.INFO, logger="computer.gateway.keys"):
        issued = tc.post("/v1/keys", headers=server, json={"label": "audit"})
        assert issued.status_code == 201, issued.text
        issued_data = issued.json()
        issued_id = issued_data["key"]["id"]
        assert (
            tc.delete(f"/v1/keys/{issued_id}", headers=server).status_code
            == 200
        )
        second = tc.post("/v1/keys", headers=server, json={})
        assert second.status_code == 201, second.text
        second_data = second.json()
        second_id = second_data["key"]["id"]
        rotated = tc.post(f"/v1/keys/{second_id}/rotate", headers=server)
        assert rotated.status_code == 200, rotated.text
        rotated_data = rotated.json()

    messages = [
        rec.message for rec in caplog.records if "keys audit" in rec.message
    ]
    issue_msgs = [m for m in messages if "action=key_issue" in m]
    revoke_msgs = [m for m in messages if "action=key_revoke" in m]
    rotate_msgs = [m for m in messages if "action=key_rotate" in m]
    assert len(issue_msgs) == 2
    assert len(revoke_msgs) == 1
    assert len(rotate_msgs) == 1

    tenant = reg.get(tid)
    assert tenant is not None
    records = {k.id: k for k in tenant.keys}
    for msg in issue_msgs:
        assert "actor=svc" in msg
        assert tid in msg
        assert "kind=agent" in msg
    assert issued_id in issue_msgs[0]
    assert records[issued_id].hash[:8] in issue_msgs[0]

    revoke_msg = revoke_msgs[0]
    assert "actor=svc" in revoke_msg
    assert tid in revoke_msg
    assert issued_id in revoke_msg
    assert records[issued_id].hash[:8] in revoke_msg

    rotate_msg = rotate_msgs[0]
    assert "actor=svc" in rotate_msg
    assert tid in rotate_msg
    assert second_id in rotate_msg
    new_id = rotated_data["key"]["id"]
    assert new_id in rotate_msg
    assert "kind=agent" in rotate_msg
    assert records[second_id].hash[:8] in rotate_msg
    assert records[new_id].hash[:8] in rotate_msg

    # No plaintext or full hash in logs or on disk.
    for secret in (
        created["api_key"],
        created["server_key"],
        issued_data["api_key"],
        second_data["api_key"],
        rotated_data["api_key"],
    ):
        assert secret not in caplog.text
        assert secret not in tenants_path.read_text(encoding="utf-8")
    for record in tenant.keys:
        assert record.hash not in caplog.text


def test_admin_key_audit_actor_is_provisioning(
    keys_client, caplog: pytest.LogCaptureFixture
):
    tc, reg, _path = keys_client
    created = _provision(tc)
    tid = created["tenant_id"]
    prov = _auth(_PROV_TOKEN)
    base = f"/v1/admin/tenants/{tid}/keys"

    with caplog.at_level(logging.INFO, logger="computer.gateway.keys"):
        issued = tc.post(base, headers=prov, json={"kind": "server"})
        assert issued.status_code == 201, issued.text
        issued_id = issued.json()["key"]["id"]
        rotated = tc.post(f"{base}/{issued_id}/rotate", headers=prov)
        assert rotated.status_code == 200, rotated.text
        new_id = rotated.json()["key"]["id"]
        assert tc.delete(f"{base}/{new_id}", headers=prov).status_code == 200

    messages = [
        rec.message for rec in caplog.records if "keys audit" in rec.message
    ]
    assert any(
        "action=key_issue" in m and "actor=provisioning" in m and issued_id in m
        for m in messages
    )
    assert any(
        "action=key_rotate" in m
        and "actor=provisioning" in m
        and issued_id in m
        and new_id in m
        for m in messages
    )
    assert any(
        "action=key_revoke" in m and "actor=provisioning" in m and new_id in m
        for m in messages
    )
    assert all("kind=server" in m for m in messages)
    assert issued.json()["api_key"] not in caplog.text
    assert rotated.json()["api_key"] not in caplog.text
    assert created["server_key"] not in caplog.text
    tenant = reg.get(tid)
    assert tenant is not None
    assert all(k.hash not in caplog.text for k in tenant.keys)


def test_admin_keys_share_provisioning_rate_limit(
    keys_client, monkeypatch: pytest.MonkeyPatch
):
    from abuse import RateLimitConfig, SlidingWindowLimiter

    tc, _reg, _path = keys_client
    created = _provision(tc)
    monkeypatch.setattr(
        runtime,
        "rate_limiter",
        SlidingWindowLimiter(RateLimitConfig(provisioning_rpm=1)),
    )
    base = f"/v1/admin/tenants/{created['tenant_id']}/keys"
    prov = _auth(_PROV_TOKEN)
    assert tc.get(base, headers=prov).status_code == 200
    second = tc.get(base, headers=prov)
    assert second.status_code == 429, second.text
    assert second.json()["detail"]["code"] == "rate_limited"


def test_key_routes_in_openapi(keys_client):
    tc, _reg, _path = keys_client
    paths = tc.get("/openapi.json").json()["paths"]
    assert set(paths["/v1/keys"]) >= {"get", "post"}
    assert "delete" in paths["/v1/keys/{key_id}"]
    assert "post" in paths["/v1/keys/{key_id}/rotate"]
    admin_base = "/v1/admin/tenants/{tenant_id}/keys"
    assert set(paths[admin_base]) >= {"get", "post"}
    assert "delete" in paths[f"{admin_base}/{{key_id}}"]
    assert "post" in paths[f"{admin_base}/{{key_id}}/rotate"]


def test_key_management_domain_errors(tmp_path: Path):
    from key_management import (
        issue_key,
        revoke_key,
        rotate_key,
    )

    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    reg = TenantRegistry.from_path(path)

    with pytest.raises(KeyError):
        issue_key(reg, "ghost", actor="svc")
    with pytest.raises(KeyError):
        revoke_key(reg, "ghost", key_id="k_x", actor="svc")
    with pytest.raises(KeyError):
        rotate_key(reg, "ghost", key_id="k_x", actor="svc")

    reg.upsert_tenant(
        tenant_with_keys("acme", "key-acme", shared_pool=True)
    )
    with pytest.raises(ValueError, match="unknown key kind"):
        issue_key(reg, "acme", kind="bogus", actor="svc")
    with pytest.raises(KeyError):
        revoke_key(reg, "acme", key_id="k_missing", actor="svc")
    with pytest.raises(KeyError):
        rotate_key(reg, "acme", key_id="k_missing", actor="svc")
    # Failed mutations leave the tenant row unchanged.
    assert len(reg.get("acme").keys) == 1  # type: ignore[union-attr]


def test_list_keys_sorts_by_parsed_timestamp(tmp_path: Path):
    from key_helpers import tenant_key

    from key_management import list_keys

    early = tenant_key(
        "key-early",
        key_id="k_early",
        created_at="2026-01-01T01:00:00+02:00",  # 2025-12-31T23:00Z
    )
    late = tenant_key(
        "key-late",
        key_id="k_late",
        created_at="2026-01-01T00:30:00Z",
    )
    tenant = tenant_with_keys("acme", late, early)
    assert [k["id"] for k in list_keys(tenant)] == ["k_early", "k_late"]


def test_rotate_validation_error_returns_400(
    keys_client, monkeypatch: pytest.MonkeyPatch
):
    tc, reg, _path = keys_client
    created = _provision(tc)
    tid = created["tenant_id"]
    agent = _key_of_kind(reg, tid, "agent")

    def _boom(*args: Any, **kwargs: Any):
        raise ValueError(f"duplicate key id {agent.id!r}")

    monkeypatch.setattr("routes.keys.rotate_key", _boom)
    tenant_rot = tc.post(
        f"/v1/keys/{agent.id}/rotate",
        headers=_auth(created["server_key"]),
    )
    assert tenant_rot.status_code == 400
    assert "duplicate key id" in tenant_rot.json()["detail"]

    admin_rot = tc.post(
        f"/v1/admin/tenants/{tid}/keys/{agent.id}/rotate",
        headers=_auth(_PROV_TOKEN),
    )
    assert admin_rot.status_code == 400
    assert "duplicate key id" in admin_rot.json()["detail"]


def test_key_writes_preserve_unrelated_tenant_fields(keys_client):
    """Key management uses dataclasses.replace: no silent field resets."""
    tc, reg, _path = keys_client
    created = _provision(
        tc,
        email="buyer@example.com",
        max_recording_bytes=2048,
        plan="starter",
        parked_ttl_sec=120,
    )
    tid = created["tenant_id"]
    server = _auth(created["server_key"])
    prov = _auth(_PROV_TOKEN)

    before = reg.get(tid)
    assert before is not None

    issued = tc.post("/v1/keys", headers=server, json={"label": "ops"})
    assert issued.status_code == 201, issued.text
    key_id = issued.json()["key"]["id"]
    assert tc.post(f"/v1/keys/{key_id}/rotate", headers=server).status_code == 200
    mid = reg.get(tid)
    assert mid is not None
    active_agent = next(
        k for k in mid.keys if k.kind == "agent" and k.revoked_at is None
    )
    assert (
        tc.post(
            f"/v1/admin/tenants/{tid}/keys/{active_agent.id}/rotate", headers=prov
        ).status_code
        == 200
    )

    after = reg.get(tid)
    assert after is not None
    assert after.email == "buyer@example.com"
    assert after.shared_pool is True
    assert after.max_recording_bytes == 2048
    assert after.managed_by == "provisioner"
    assert after.plan == before.plan
    assert after.parked_ttl_sec == before.parked_ttl_sec
    assert after.max_concurrent_leases == before.max_concurrent_leases
