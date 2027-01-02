"""Seat-state preserve: lazy begin, restore, export on wipe paths (TestClient)."""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

from fastapi.testclient import TestClient  # noqa: E402
from key_helpers import tenant_row  # noqa: E402

import app as app_mod  # noqa: E402
import runtime  # noqa: E402
from inventory import WorkerSpec  # noqa: E402
from lease_state import (
    LeaseStateRow,  # noqa: E402
    LeaseStateStore,  # noqa: E402
)
from pool import SeatStateExport, SessionPool  # noqa: E402
from session_lifecycle import _recycle_session  # noqa: E402
from tenancy import TenantRegistry  # noqa: E402
from workers.base import LiveBurstWorker, SpawnedWorker  # noqa: E402
from workspace import WorkspaceStore  # noqa: E402
from workspace_sync import _perform_seat_state_export  # noqa: E402

TAR = b"fake-firefox-tar-bytes"


class FakeWorker:
    """Records worker HTTP calls and stubs begin/import/export responses."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.state_imports: dict[str, str] = {}
        self.work_imports: dict[str, dict] = {}
        self.begin_calls: list[str] = []
        self.export_calls: list[str] = []
        self.export_status = 200
        self.export_tar = TAR
        self.begin_status = 200
        self.state_import_status = 200
        self.work_import_status = 200
        self.begin_gate: threading.Event | None = None
        self.begin_started = threading.Event()
        self.begin_finished = threading.Event()

    # pool.proxy_post signature
    def proxy_post(
        self,
        session_id: str,
        path: str,
        body=None,
        *,
        timeout=None,
        allow_parked=False,
    ):
        self.events.append((session_id, path))
        if path == "/session/bit":
            return 404, {"detail": "nope"}
        if path == "/session/begin":
            self.begin_started.set()
            gate = self.begin_gate
            if isinstance(gate, threading.Event):
                gate.wait(timeout=5.0)
            self.begin_calls.append(session_id)
            self.begin_finished.set()
            if self.begin_status >= 400:
                return self.begin_status, {"detail": "begin failed"}
            return 200, {"ok": True, "started": True, "restored": False}
        if path == "/session/state/import":
            self.state_imports[session_id] = str((body or {}).get("tar_b64") or "")
            if self.state_import_status >= 400:
                return self.state_import_status, {"detail": {"error": "bad state"}}
            return 200, {
                "ok": True,
                "files": 1,
                "format_version": 1,
                "partial": False,
            }
        if path == "/work/import":
            self.work_imports[session_id] = dict(body or {})
            if self.work_import_status >= 400:
                return self.work_import_status, {"detail": "import failed"}
            return 200, {"ok": True, "written": 0}
        return 404, {"detail": "nope"}

    def proxy_get(
        self, session_id: str, path: str, *, timeout=None, allow_parked=False
    ):
        self.events.append((session_id, path))
        if path == "/work/export":
            return 200, {"files": []}
        return 404, {"detail": "nope"}

    # pool.worker_post signature (export after slot leaves the pool)
    def worker_post(
        self,
        worker_url: str,
        path: str,
        body=None,
        *,
        timeout=None,
        seat_token=None,
    ):
        self.events.append((worker_url, path))
        if path == "/session/vnc-token":
            return 200, {"ok": True}
        if path == "/session/state/export":
            self.export_calls.append(worker_url)
            if self.export_status >= 400:
                return self.export_status, {"detail": {"error": "export failed"}}
            return 200, {
                "ok": True,
                "tar_b64": base64.b64encode(self.export_tar).decode("ascii"),
                "bytes": len(self.export_tar),
                "sha256": "deadbeef",
                "partial": False,
            }
        return 404, {"detail": "nope"}


def _workers() -> list[WorkerSpec]:
    return [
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
        WorkerSpec(
            id="phone-cloud1",
            kind="phone",
            url="http://phone-cloud-1:8000",
            vnc_url="http://watch.example/view",
            provider="phone-harness",
        ),
    ]


def _new_pool() -> SessionPool:
    return SessionPool(
        _workers(), default_ttl_sec=600, parked_ttl_sec=1800
    )


def _wait_status(
    client: TestClient,
    sid: str,
    *,
    workspace_status: str | None = None,
    seat_state_status: str | None = None,
    timeout: float = 2.0,
) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while time.monotonic() < deadline:
        r = client.post(f"/v1/sessions/{sid}/heartbeat", json={})
        if r.status_code == 404:
            last = {"http": 404}
            time.sleep(0.02)
            continue
        assert r.status_code == 200, r.text
        last = r.json()
        if (
            workspace_status is not None
            and last.get("workspace_status") != workspace_status
        ):
            time.sleep(0.02)
            continue
        if (
            seat_state_status is not None
            and last.get("seat_state_status") != seat_state_status
        ):
            time.sleep(0.02)
            continue
        return last
    raise AssertionError(f"status not reached within {timeout}s; last={last}")


def _wait_free(client: TestClient, pool: SessionPool, want: int = 2) -> None:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if pool.free_count_for("desktop") >= want:
            return
        time.sleep(0.02)
    raise AssertionError("desktop seats did not free within 2s")


@pytest.fixture
def seat_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = WorkspaceStore(tmp_path / "ws", ttl_sec=3600, max_bytes=50_000)
    monkeypatch.setattr(runtime, "workspaces", store)
    monkeypatch.setattr(runtime, "API_TOKEN", "")
    monkeypatch.setattr(runtime, "tenants", None)

    pool = _new_pool()
    monkeypatch.setattr(runtime, "pool", pool)
    fake = FakeWorker()
    monkeypatch.setattr(pool, "proxy_post", fake.proxy_post)
    monkeypatch.setattr(pool, "proxy_get", fake.proxy_get)
    monkeypatch.setattr(pool, "worker_post", fake.worker_post)
    resets: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        pool,
        "reset_worker",
        lambda url, hard=True, seat_token=None: resets.append((url, hard)),
    )
    monkeypatch.setattr(
        pool,
        "_provision_and_bind_cloud",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no cloud in tests")),
    )
    monkeypatch.setattr(pool, "_reconnect_cloud_adb", lambda *a, **k: None)
    with TestClient(app_mod.app) as c:
        yield c, pool, store, fake, resets


def test_recycle_export_and_next_lease_restores_state(seat_client):
    c, pool, store, fake, resets = seat_client
    wid = store.create(label="state")["id"]

    r = c.post("/v1/sessions", json={"workspace_id": wid, "preserve_state": True})
    assert r.status_code == 200, r.text
    lease = r.json()
    sid = lease["session_id"]
    assert lease["preserve_state"] is True
    assert lease["seat_id"] == "desk1"
    ready = _wait_status(
        c, sid, workspace_status="ready", seat_state_status="none"
    )
    assert ready["seat_state_status"] == "none"

    rec = c.post(f"/v1/sessions/{sid}/recycle")
    assert rec.status_code == 200, rec.text
    assert rec.json()["seat_state_exported"] is True
    assert len(fake.export_calls) == 1
    got = store.get_seat_state(wid)
    assert got is not None
    assert got[0] == TAR
    assert resets == [("http://worker-1:8000", True)]

    # Fresh claim on another seat restores the same snapshot before begin.
    r2 = c.post(
        "/v1/sessions",
        json={"workspace_id": wid, "seat_id": "desk2", "preserve_state": True},
    )
    assert r2.status_code == 200, r2.text
    lease2 = r2.json()
    sid2 = lease2["session_id"]
    assert lease2["seat_id"] == "desk2"
    assert lease2["workspace_status"] == "importing"
    ready2 = _wait_status(
        c, sid2, workspace_status="ready", seat_state_status="ready"
    )
    assert ready2["seat_state_status"] == "ready"
    assert base64.b64decode(fake.state_imports[sid2]) == TAR
    sid_events = [path for s, path in fake.events if s == sid2]
    assert sid_events.index("/session/state/import") < sid_events.index(
        "/session/begin"
    )


def test_preserve_state_off_does_not_export(seat_client):
    c, pool, store, fake, _resets = seat_client
    wid = store.create(label="plain")["id"]
    r = c.post("/v1/sessions", json={"workspace_id": wid})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    assert r.json()["preserve_state"] is False
    _wait_status(c, sid, workspace_status="ready", seat_state_status="none")

    rec = c.post(f"/v1/sessions/{sid}/recycle")
    assert rec.status_code == 200, rec.text
    assert "seat_state_exported" not in rec.json()
    assert fake.export_calls == []
    assert store.get_seat_state(wid) is None
    assert pool.free_count_for("desktop") == 2


def test_park_acquire_skips_begin_and_sweep_exports_once(seat_client, monkeypatch):
    c, pool, store, fake, resets = seat_client
    wid = store.create(label="park")["id"]
    r = c.post("/v1/sessions", json={"workspace_id": wid, "preserve_state": True})
    sid = r.json()["session_id"]
    _wait_status(c, sid, workspace_status="ready", seat_state_status="none")
    begins = len(fake.begin_calls)

    park = c.delete(f"/v1/sessions/{sid}")
    assert park.status_code == 200, park.text
    assert fake.export_calls == []
    assert store.get_seat_state(wid) is None

    acq = c.post(f"/v1/sessions/{sid}/acquire", json={})
    assert acq.status_code == 200, acq.text
    assert acq.json()["preserve_state"] is True
    assert len(fake.begin_calls) == begins  # no begin/restore on reattach

    # Park again, past PARKED_TTL_SEC, and run one reaper tick.
    assert c.delete(f"/v1/sessions/{sid}").status_code == 200
    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.parked_at = slot.parked_at - timedelta(seconds=9999)
    monkeypatch.setattr(pool, "_parked_ttl", 1)

    app_mod._reap_cycle()
    assert fake.export_calls == ["http://worker-1:8000"]
    got = store.get_seat_state(wid)
    assert got is not None and got[0] == TAR
    assert resets == [("http://worker-1:8000", True)]
    assert pool.free_count_for("desktop") == 2


def test_explicit_recycle_and_sweep_race_exports_once(seat_client, monkeypatch):
    c, pool, store, fake, _resets = seat_client
    wid = store.create(label="race")["id"]
    r = c.post("/v1/sessions", json={"workspace_id": wid, "preserve_state": True})
    sid = r.json()["session_id"]
    _wait_status(c, sid, workspace_status="ready", seat_state_status="none")
    assert c.delete(f"/v1/sessions/{sid}").status_code == 200

    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.parked_at = slot.parked_at - timedelta(seconds=9999)
    monkeypatch.setattr(pool, "_parked_ttl", 1)

    # HTTP recycle claims the transition first; sweep sees the marker.
    claimed = pool.claim_seat_state_export(sid)
    assert claimed is not None and claimed.workspace_id == wid
    assert pool.claim_seat_state_export(sid) is None

    pool.sweep_expired()
    assert pool.drain_seat_state_exports() == []
    app_mod._reap_cycle()
    assert fake.export_calls == []


def test_abort_fresh_lease_does_not_clobber_stored_seat_state(seat_client):
    c, pool, store, fake, _resets = seat_client
    wid = store.create(label="abort")["id"]
    store.put_seat_state(wid, b"good-state")
    fake.work_import_status = 500

    r = c.post("/v1/sessions", json={"workspace_id": wid, "preserve_state": True})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    _wait_free(c, pool, 2)
    assert c.post(f"/v1/sessions/{sid}/heartbeat", json={}).status_code == 404
    got = store.get_seat_state(wid)
    assert got is not None and got[0] == b"good-state"
    assert fake.export_calls == []


def test_no_workspace_fresh_lease_calls_begin_async(seat_client):
    c, pool, _store, fake, _resets = seat_client
    gate = threading.Event()
    fake.begin_gate = gate
    try:
        started = time.monotonic()
        r = c.post("/v1/sessions", json={})
        elapsed = time.monotonic() - started
        assert r.status_code == 200, r.text
        assert elapsed < 1.0  # response not blocked on Firefox/begin
        sid = r.json()["session_id"]
        assert fake.begin_started.wait(timeout=2.0)
        # Slot stays leased while begin is pending.
        assert pool.leased_count() == 1
        gate.set()
        assert fake.begin_finished.wait(timeout=2.0)
        assert fake.begin_calls == [sid]
    finally:
        gate.set()
    assert c.delete(f"/v1/sessions/{sid}").status_code == 200


def test_restore_failure_fails_open_and_still_begins(seat_client):
    c, pool, store, fake, _resets = seat_client
    wid = store.create(label="corrupt")["id"]
    store.put_seat_state(wid, b"corrupt")
    fake.state_import_status = 400

    r = c.post("/v1/sessions", json={"workspace_id": wid, "preserve_state": True})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    ready = _wait_status(c, sid, workspace_status="ready", seat_state_status="error")
    assert ready["seat_state_status"] == "error"
    assert sid in fake.begin_calls
    assert c.post(f"/v1/sessions/{sid}/heartbeat", json={}).status_code == 200


def test_export_failure_still_frees_seat(seat_client):
    c, pool, store, fake, _resets = seat_client
    wid = store.create(label="exp-fail")["id"]
    r = c.post("/v1/sessions", json={"workspace_id": wid, "preserve_state": True})
    sid = r.json()["session_id"]
    _wait_status(c, sid, workspace_status="ready", seat_state_status="none")
    fake.export_status = 500

    rec = c.post(f"/v1/sessions/{sid}/recycle")
    assert rec.status_code == 200, rec.text
    body = rec.json()
    assert body["seat_state_exported"] is False
    assert "seat_state_error" in body
    assert pool.free_count_for("desktop") == 2
    assert store.get_seat_state(wid) is None


def test_recycle_preserve_state_override(seat_client):
    c, _pool, store, fake, _resets = seat_client
    wid = store.create(label="override")["id"]
    r = c.post("/v1/sessions", json={"workspace_id": wid})
    sid = r.json()["session_id"]
    _wait_status(c, sid, workspace_status="ready")

    rec = c.post(
        f"/v1/sessions/{sid}/recycle", json={"preserve_state": True}
    )
    assert rec.status_code == 200, rec.text
    assert rec.json()["seat_state_exported"] is True
    assert store.get_seat_state(wid) is not None

    wid2 = store.create(label="override-off")["id"]
    r2 = c.post(
        "/v1/sessions", json={"workspace_id": wid2, "preserve_state": True}
    )
    sid2 = r2.json()["session_id"]
    _wait_status(c, sid2, workspace_status="ready")
    rec2 = c.delete(
        f"/v1/sessions/{sid2}",
        params={"recycle": "true", "preserve_state": "false"},
    )
    assert rec2.status_code == 200, rec2.text
    assert "seat_state_exported" not in rec2.json()
    assert store.get_seat_state(wid2) is None
    assert len(fake.export_calls) == 1


def test_preserve_state_validation(seat_client):
    c, _pool, store, _fake, _resets = seat_client
    no_ws = c.post("/v1/sessions", json={"preserve_state": True})
    assert no_ws.status_code == 400, no_ws.text
    assert no_ws.json()["detail"]["code"] == "preserve_state_requires_workspace"

    wid = store.create(label="phone-state")["id"]
    phone = c.post(
        "/v1/sessions",
        json={"kind": "phone", "workspace_id": wid, "preserve_state": True},
    )
    assert phone.status_code == 400, phone.text
    assert phone.json()["detail"]["code"] == "workspace_phone_unsupported"

    phone2 = c.post("/v1/sessions", json={"kind": "phone", "preserve_state": True})
    assert phone2.status_code == 400, phone2.text
    assert phone2.json()["detail"]["code"] == "preserve_state_phone_unsupported"


def test_tenant_cannot_restore_or_export_foreign_workspace(
    tmp_path: Path, seat_client, monkeypatch
):
    c, pool, store, fake, _resets = seat_client
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(
        json.dumps(
            {
                "tenants": [
                    tenant_row(
                        "acme", "key-acme", seat_ids=["desk1", "desk2"]
                    ),
                    tenant_row(
                        "beta", "key-beta", seat_ids=["desk1", "desk2"]
                    ),
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(tenants_path)
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")

    wid = store.create(tenant_id="acme", label="acme-secret")["id"]
    store.put_seat_state(wid, b"acme-cookies")
    beta = {"Authorization": "Bearer key-beta"}

    r = c.post(
        "/v1/sessions",
        headers=beta,
        json={"workspace_id": wid, "preserve_state": True},
    )
    assert r.status_code == 404, r.text

    # Tenant guard on the export helper refuses a foreign target too.
    before = store.get_seat_state(wid)
    ok, err = _perform_seat_state_export(
        SeatStateExport(
            session_id="sid-x",
            worker_url="http://worker-1:8000",
            workspace_id=wid,
            tenant_id="beta",
        )
    )
    assert ok is False and err
    assert store.get_seat_state(wid) == before
    assert fake.export_calls == []


def test_burst_adopt_keeps_export_target_then_recycle_exports(
    tmp_path: Path, monkeypatch
):
    class FakeFactory:
        name = "fake"

        def __init__(self) -> None:
            self.destroyed: list[str] = []

        def spawn(
            self, kind, *, seat_id: str, seat_work_max_bytes: int | None = None
        ) -> SpawnedWorker:
            raise AssertionError("spawn not expected")

        def destroy(self, handle: str) -> None:
            self.destroyed.append(handle)

        def list_live(self):
            return [
                LiveBurstWorker(
                    seat_id="desk-burst-abc",
                    kind="desktop",
                    handle="job-desk-burst-abc",
                    control_url="http://desk-burst-abc:8000",
                    vnc_url="http://vnc/burst",
                    ready=True,
                    created_at=datetime.now(timezone.utc),
                )
            ]

    store = WorkspaceStore(tmp_path / "ws", ttl_sec=3600, max_bytes=50_000)
    monkeypatch.setattr(runtime, "workspaces", store)
    monkeypatch.setattr(runtime, "API_TOKEN", "")
    monkeypatch.setattr(runtime, "tenants", None)

    wid = store.create(label="burst-state")["id"]
    lease_store = LeaseStateStore(tmp_path / "state")
    now = datetime.now(timezone.utc)
    lease_store.write_rows(
        [
            LeaseStateRow(
                seat_id="desk-burst-abc",
                state="parked",
                session_id="sid-burst",
                kind="desktop",
                ephemeral=True,
                factory_handle="job-desk-burst-abc",
                base_url="http://desk-burst-abc:8000",
                vnc_url="http://vnc/burst",
                parked_at=now,
                attached_workspace_id=wid,
                workspace_auto_export=False,
                workspace_status="ready",
                preserve_state=True,
                seat_state_status="ready",
                tenant_id=None,
            )
        ]
    )
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=FakeFactory(),
        desktop_burst_max=1,
        lease_state_store=lease_store,
    )
    assert pool.apply_lease_state()["deferred_burst"] == 1
    stats = pool.reconcile_pool()
    assert stats["adopted"] == 1
    monkeypatch.setattr(runtime, "pool", pool)

    slot = pool.get_seat("desk-burst-abc")
    assert slot is not None
    assert slot.attached_workspace_id == wid
    assert slot.preserve_state is True
    assert slot.seat_state_status == "ready"

    fake = FakeWorker()
    monkeypatch.setattr(pool, "worker_post", fake.worker_post)
    monkeypatch.setattr(pool, "proxy_get", fake.proxy_get)
    monkeypatch.setattr(pool, "reset_worker", lambda *a, **k: None)

    body = _recycle_session("sid-burst")
    assert body["recycled"] is True
    assert body["seat_state_exported"] is True
    got = store.get_seat_state(wid)
    assert got is not None and got[0] == TAR
