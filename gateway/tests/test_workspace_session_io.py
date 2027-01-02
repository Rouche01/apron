"""Session ↔ workspace export/import (mocked worker proxy)."""

from __future__ import annotations

import base64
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

import app as app_mod  # noqa: E402
import runtime  # noqa: E402
from inventory import WorkerSpec  # noqa: E402
from pool import SessionPool  # noqa: E402
from workers.base import SpawnedWorker  # noqa: E402
from workspace import WorkspaceStore  # noqa: E402
from workspace_sync import _resume_pending_workspace_imports  # noqa: E402


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = WorkspaceStore(tmp_path / "ws", ttl_sec=3600, max_bytes=50_000)
    monkeypatch.setattr(runtime, "workspaces", store)
    monkeypatch.setattr(runtime, "API_TOKEN", "")

    pool = SessionPool(
        [
            WorkerSpec(
                id="desk1",
                kind="desktop",
                url="http://worker-1:8000",
                vnc_url="http://localhost:6081/vnc.html",
            )
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    info = pool.lease(kind="desktop")
    assert info is not None
    monkeypatch.setattr(runtime, "pool", pool)

    png = b"hello-seat"
    export_payload = {
        "files": [
            {
                "path": "note.txt",
                "bytes": len(png),
                "content_type": "text/plain",
                "content_b64": base64.b64encode(png).decode("ascii"),
            }
        ],
        "file_count": 1,
        "seat_work": {"used_bytes": len(png), "max_bytes": 256, "ok": True},
    }

    def fake_proxy_get(session_id: str, path: str, *, timeout=None, allow_parked=False):
        if path == "/work/export":
            return 200, export_payload
        return 404, {"detail": "nope"}

    imported: dict = {}

    def fake_proxy_post(session_id: str, path: str, body=None, *, timeout=None, allow_parked=False):
        if path == "/work/import":
            imported["body"] = body
            return 200, {
                "ok": True,
                "written": len((body or {}).get("files") or []),
                "bytes": len(png),
                "seat_work": {"used_bytes": len(png), "max_bytes": 256, "ok": True},
            }
        if path in ("/session/begin", "/session/state/import"):
            return 200, {"ok": True}
        return 404, {"detail": "nope"}

    monkeypatch.setattr(pool, "proxy_get", fake_proxy_get)
    monkeypatch.setattr(pool, "proxy_post", fake_proxy_post)
    monkeypatch.setattr(
        pool,
        "worker_post",
        lambda url, path, body=None, *, timeout=None, seat_token=None: (
            200,
            {"ok": True},
        ),
    )

    with TestClient(app_mod.app) as c:
        yield c, info.session_id, imported, store


def _wait_workspace_status(c, sid: str, want: str, *, timeout: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        r = c.post(f"/v1/sessions/{sid}/heartbeat", json={})
        if r.status_code == 404:
            last = {"workspace_status": "gone", "http": 404}
            time.sleep(0.02)
            continue
        assert r.status_code == 200, r.text
        last = r.json()
        if last.get("workspace_status") == want:
            return last
        time.sleep(0.02)
    raise AssertionError(
        f"workspace_status != {want!r} within {timeout}s; last={last}"
    )


@pytest.fixture
def free_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Pool with a free desktop (and optional phone) for lease-attach tests."""
    store = WorkspaceStore(tmp_path / "ws", ttl_sec=3600, max_bytes=50_000)
    monkeypatch.setattr(runtime, "workspaces", store)
    monkeypatch.setattr(runtime, "API_TOKEN", "")

    pool = SessionPool(
        [
            WorkerSpec(
                id="desk1",
                kind="desktop",
                url="http://worker-1:8000",
                vnc_url="http://localhost:6081/vnc.html",
            ),
            WorkerSpec(
                id="phone-cloud1",
                kind="phone",
                url="http://phone-cloud-1:8000",
                vnc_url="http://watch.example/view",
                provider="phone-harness",
            ),
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    monkeypatch.setattr(runtime, "pool", pool)

    seat_bytes = b"from-workspace"
    export_payload = {
        "files": [
            {
                "path": "note.txt",
                "bytes": len(seat_bytes),
                "content_type": "text/plain",
                "content_b64": base64.b64encode(seat_bytes).decode("ascii"),
            }
        ],
        "file_count": 1,
        "seat_work": {"used_bytes": len(seat_bytes), "max_bytes": 256, "ok": True},
    }
    imported: dict = {}
    import_status = {"code": 200}
    # Optional gate: set Event cleared to block import; set() to release.
    import_gate: dict = {"event": None}
    # Worker proxy_post call log + begin failure toggle for resume tests.
    recorded: dict = {"events": [], "begin_status": {"code": 200}}

    def fake_proxy_get(session_id: str, path: str, *, timeout=None, allow_parked=False):
        if path == "/work/export":
            return 200, export_payload
        return 404, {"detail": "nope"}

    def fake_proxy_post(session_id: str, path: str, body=None, *, timeout=None, allow_parked=False):
        recorded["events"].append((session_id, path, body))
        if path == "/session/state/import":
            return 200, {"ok": True}
        if path == "/session/begin":
            if recorded["begin_status"]["code"] >= 400:
                return recorded["begin_status"]["code"], {"detail": "begin failed"}
            return 200, {"ok": True}
        if path == "/work/import":
            gate = import_gate.get("event")
            if isinstance(gate, threading.Event):
                gate.wait(timeout=5.0)
            imported["body"] = body
            if import_status["code"] >= 400:
                return import_status["code"], {
                    "error": "seat_work_quota_exceeded",
                    "message": "too big",
                }
            return 200, {
                "ok": True,
                "written": len((body or {}).get("files") or []),
                "bytes": len(seat_bytes),
                "seat_work": {
                    "used_bytes": len(seat_bytes),
                    "max_bytes": 256,
                    "ok": True,
                },
            }
        return 404, {"detail": "nope"}

    monkeypatch.setattr(pool, "proxy_get", fake_proxy_get)
    monkeypatch.setattr(pool, "proxy_post", fake_proxy_post)
    monkeypatch.setattr(pool, "reset_worker", lambda *a, **k: None)
    monkeypatch.setattr(
        pool,
        "worker_post",
        lambda url, path, body=None, *, timeout=None, seat_token=None: (
            200,
            {"ok": True},
        ),
    )

    # Cloud provision would hit network — stub claim path for phone tests.
    def no_cloud(*a, **k):
        raise RuntimeError("cloud provision should not run in this test")

    monkeypatch.setattr(pool, "_provision_and_bind_cloud", no_cloud)
    monkeypatch.setattr(pool, "_reconnect_cloud_adb", lambda *a, **k: None)

    with TestClient(app_mod.app) as c:
        yield (
            c,
            pool,
            store,
            imported,
            import_status,
            export_payload,
            import_gate,
            recorded,
        )


def test_session_export_creates_workspace(client):
    c, sid, _imported, store = client
    r = c.post(
        f"/v1/sessions/{sid}/workspace/export",
        json={"label": "from-seat"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["exported_files"] == 1
    wid = body["workspace"]["id"]
    got = store.get_artifact(wid, "note.txt")
    assert got is not None
    assert got[0] == b"hello-seat"


def test_session_export_with_id_mirrors_prunes(client):
    """Export into an existing workspace mirrors the seat (drops durable-only paths)."""
    c, sid, _imported, store = client
    wid = store.create(label="existing")["id"]
    store.put_artifact(wid, "note.txt", b"stale", content_type="text/plain")
    store.put_artifact(wid, "draft.md", b"keep-me-not", content_type="text/markdown")

    r = c.post(
        f"/v1/sessions/{sid}/workspace/export",
        json={"workspace_id": wid},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["workspace"]["id"] == wid
    assert body["workspace"]["artifact_count"] == 1
    assert store.get_artifact(wid, "note.txt") == (b"hello-seat", "text/plain")
    assert store.get_artifact(wid, "draft.md") is None


def test_session_import_pushes_to_worker(client):
    c, sid, imported, store = client
    wid = store.create(label="pack")["id"]
    store.put_artifact(wid, "note.txt", b"hello-seat", content_type="text/plain")

    r = c.post(
        f"/v1/sessions/{sid}/workspace/import",
        json={"workspace_id": wid, "replace": True},
    )
    assert r.status_code == 200, r.text
    assert imported["body"]["replace"] is True
    assert imported["body"]["files"][0]["path"] == "note.txt"
    assert base64.b64decode(imported["body"]["files"][0]["content_b64"]) == b"hello-seat"


def test_lease_workspace_id_imports_async(free_pool):
    c, pool, store, imported, _status, _export, _gate, _recorded = free_pool
    wid = store.create(label="attach")["id"]
    store.put_artifact(wid, "note.txt", b"from-workspace", content_type="text/plain")

    r = c.post("/v1/sessions", json={"workspace_id": wid})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["workspace_id"] == wid
    assert body["workspace_status"] == "importing"
    assert body["seat_id"] == "desk1"
    ready = _wait_workspace_status(c, body["session_id"], "ready")
    assert ready["workspace_id"] == wid
    assert imported["body"]["replace"] is True
    assert base64.b64decode(imported["body"]["files"][0]["content_b64"]) == b"from-workspace"
    attached, auto = pool.get_workspace_attach(body["session_id"])
    assert attached == wid
    assert auto is False
    assert pool.get_workspace_status(body["session_id"]) == "ready"


def test_lease_workspace_import_413_recycles_async(free_pool):
    c, pool, store, imported, import_status, _export, _gate, _recorded = free_pool
    wid = store.create(label="huge")["id"]
    store.put_artifact(wid, "note.txt", b"from-workspace", content_type="text/plain")
    import_status["code"] = 413

    r = c.post("/v1/sessions", json={"workspace_id": wid})
    assert r.status_code == 200, r.text
    assert r.json()["workspace_status"] == "importing"
    sid = r.json()["session_id"]

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if pool.free_count_for("desktop") == 1:
            break
        time.sleep(0.02)
    assert pool.free_count_for("desktop") == 1
    seats = {s.seat_id: s for s in pool._slots}
    assert seats["desk1"].state == "free"
    assert seats["desk1"].attached_workspace_id is None
    # Session gone after fail-closed recycle.
    hb = c.post(f"/v1/sessions/{sid}/heartbeat", json={})
    assert hb.status_code == 404


def test_lease_workspace_id_phone_rejected(free_pool):
    c, _pool, store, _imported, _status, _export, _gate, _recorded = free_pool
    wid = store.create(label="phone-no")["id"]
    r = c.post("/v1/sessions", json={"kind": "phone", "workspace_id": wid})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "workspace_phone_unsupported"


def test_lease_action_409_while_importing(free_pool):
    c, pool, store, imported, _status, _export, import_gate, _recorded = free_pool
    gate = threading.Event()
    import_gate["event"] = gate
    wid = store.create(label="slow")["id"]
    store.put_artifact(wid, "note.txt", b"from-workspace", content_type="text/plain")

    r = c.post("/v1/sessions", json={"workspace_id": wid})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    assert r.json()["workspace_status"] == "importing"

    act = c.post(
        f"/v1/sessions/{sid}/action",
        json={"type": "click", "x": 1, "y": 1},
    )
    assert act.status_code == 409, act.text
    assert act.json()["detail"]["code"] == "workspace_not_ready"

    gate.set()
    _wait_workspace_status(c, sid, "ready")
    assert "body" in imported


def test_lease_auto_export_on_delete_mirrors(free_pool):
    c, pool, store, imported, _status, export_payload, _gate, _recorded = free_pool
    wid = store.create(label="auto")["id"]
    store.put_artifact(wid, "note.txt", b"old", content_type="text/plain")
    store.put_artifact(wid, "gone.md", b"prune-me", content_type="text/markdown")

    r = c.post(
        "/v1/sessions",
        json={"workspace_id": wid, "workspace_auto_export": True},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    assert r.json()["workspace_id"] == wid
    _wait_workspace_status(c, sid, "ready")
    attached, auto = pool.get_workspace_attach(sid)
    assert attached == wid and auto is True

    # Soft park → auto mirror from seat export payload (note.txt only).
    pr = c.delete(f"/v1/sessions/{sid}")
    assert pr.status_code == 200, pr.text
    assert store.get_artifact(wid, "note.txt") == (b"from-workspace", "text/plain")
    assert store.get_artifact(wid, "gone.md") is None
    # Still parked with attach flags for later recycle.
    attached2, auto2 = pool.get_workspace_attach(sid)
    assert attached2 == wid and auto2 is True


@pytest.fixture
def reaper_workspace_pool(free_pool, monkeypatch):
    """free_pool + reaper-safe stubs + an ordered /work/export + reset event log."""
    c, pool, store, _imported, _status, export_payload, _gate, _recorded = free_pool
    events: list[tuple] = []
    export_status = {"code": 200}
    fake_get = pool.proxy_get

    def counting_proxy_get(session_id, path, *, timeout=None, allow_parked=False):
        if path == "/work/export":
            events.append(("export", session_id))
            if export_status["code"] >= 400:
                return export_status["code"], {"detail": "export boom"}
        return fake_get(session_id, path, timeout=timeout, allow_parked=allow_parked)

    monkeypatch.setattr(pool, "proxy_get", counting_proxy_get)
    monkeypatch.setattr(pool, "worker_watch_token_present", lambda *a, **k: True)
    monkeypatch.setattr(
        pool,
        "reset_worker",
        lambda url, *, hard=True: events.append(("reset", url, hard)),
    )
    return c, pool, store, export_payload, events, export_status


def _export_events(events: list[tuple]) -> list[tuple]:
    return [event for event in events if event[0] == "export"]


def _lease_auto_export(c, pool, wid: str) -> str:
    r = c.post(
        "/v1/sessions",
        json={"workspace_id": wid, "workspace_auto_export": True},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    _wait_workspace_status(c, sid, "ready")
    return sid


def _set_export_payload(export_payload: dict, content: bytes) -> None:
    export_payload["files"] = [
        {
            "path": "note.txt",
            "bytes": len(content),
            "content_type": "text/plain",
            "content_b64": base64.b64encode(content).decode("ascii"),
        }
    ]
    export_payload["file_count"] = 1
    export_payload["seat_work"]["used_bytes"] = len(content)


def test_reaper_mirrors_workspace_on_lease_ttl_expiry(reaper_workspace_pool):
    c, pool, store, export_payload, events, _status = reaper_workspace_pool
    wid = store.create(label="ttl")["id"]
    store.put_artifact(wid, "note.txt", b"old", content_type="text/plain")
    store.put_artifact(wid, "stale.md", b"prune-me", content_type="text/markdown")
    sid = _lease_auto_export(c, pool, wid)
    assert _export_events(events) == []

    _set_export_payload(export_payload, b"ttl-new")
    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)

    app_mod._reap_cycle()

    assert _export_events(events) == [("export", sid)]
    assert store.get_artifact(wid, "note.txt") == (b"ttl-new", "text/plain")
    assert store.get_artifact(wid, "stale.md") is None
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert slot.state == "parked"
    assert slot.workspace_auto_exported is True
    # Next tick must not mirror the same lease interval again.
    app_mod._reap_cycle()
    assert _export_events(events) == [("export", sid)]


def test_reaper_mirrors_parked_expired_slot_before_sweep_reset(
    reaper_workspace_pool, monkeypatch
):
    c, pool, store, export_payload, events, _status = reaper_workspace_pool
    wid = store.create(label="sweep")["id"]
    sid = _lease_auto_export(c, pool, wid)
    _set_export_payload(export_payload, b"sweep-new")

    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    # Non-reaper pool call parks the expired lease first.
    parked = pool.get_seat("desk1")
    assert parked is not None and parked.state == "parked"
    # Parked idle past TTL: sweep would free + reset the worker on this tick.
    parked.parked_at = datetime.now(timezone.utc) - timedelta(seconds=9999)
    monkeypatch.setattr(pool, "_parked_ttl", 1)

    app_mod._reap_cycle()

    exports = _export_events(events)
    resets = [event for event in events if event[0] == "reset"]
    assert exports == [("export", sid)]
    assert resets == [("reset", "http://worker-1:8000", True)]
    assert events.index(exports[0]) < events.index(resets[0])
    assert store.get_artifact(wid, "note.txt") == (b"sweep-new", "text/plain")
    slot = pool.get_seat("desk1")
    assert slot is not None and slot.state == "free"
    assert slot.workspace_auto_exported is False


def test_explicit_park_then_reaper_does_not_double_export(
    reaper_workspace_pool, monkeypatch
):
    c, pool, store, export_payload, events, _status = reaper_workspace_pool
    wid = store.create(label="park")["id"]
    sid = _lease_auto_export(c, pool, wid)
    _set_export_payload(export_payload, b"park-new")

    pr = c.delete(f"/v1/sessions/{sid}")
    assert pr.status_code == 200, pr.text
    assert _export_events(events) == [("export", sid)]
    assert store.get_artifact(wid, "note.txt") == (b"park-new", "text/plain")
    slot = pool.get_seat("desk1")
    assert slot is not None and slot.state == "parked"
    assert slot.workspace_auto_exported is True

    app_mod._reap_cycle()
    assert _export_events(events) == [("export", sid)]

    # Even when parked idle TTL frees the seat, the guard prevents a second mirror.
    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.parked_at = datetime.now(timezone.utc) - timedelta(seconds=9999)
    monkeypatch.setattr(pool, "_parked_ttl", 1)
    app_mod._reap_cycle()
    assert _export_events(events) == [("export", sid)]
    slot = pool.get_seat("desk1")
    assert slot is not None and slot.state == "free"


def test_reacquire_then_ttl_expiry_exports_again(reaper_workspace_pool):
    c, pool, store, export_payload, events, _status = reaper_workspace_pool
    wid = store.create(label="reacquire")["id"]
    sid = _lease_auto_export(c, pool, wid)
    _set_export_payload(export_payload, b"first")
    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    app_mod._reap_cycle()
    assert _export_events(events) == [("export", sid)]
    assert store.get_artifact(wid, "note.txt") == (b"first", "text/plain")

    acq = c.post(f"/v1/sessions/{sid}/acquire", json={})
    assert acq.status_code == 200, acq.text
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert slot.workspace_auto_exported is False

    _set_export_payload(export_payload, b"second")
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    app_mod._reap_cycle()
    assert _export_events(events) == [("export", sid), ("export", sid)]
    assert store.get_artifact(wid, "note.txt") == (b"second", "text/plain")


def test_reaper_skips_workspace_auto_export_while_importing(
    reaper_workspace_pool,
):
    c, pool, store, export_payload, events, _status = reaper_workspace_pool
    wid = store.create(label="importing")["id"]
    sid = _lease_auto_export(c, pool, wid)
    _set_export_payload(export_payload, b"later")
    assert pool.set_workspace_status(sid, "importing")

    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    assert pool.workspace_auto_export_candidates() == []

    app_mod._reap_cycle()
    assert _export_events(events) == []

    # Once the import settles, the parked lease is still eligible on the next tick.
    assert pool.set_workspace_status(sid, "ready")
    app_mod._reap_cycle()
    assert _export_events(events) == [("export", sid)]
    assert store.get_artifact(wid, "note.txt") == (b"later", "text/plain")


def test_reaper_auto_export_failure_is_non_fatal_and_marked(
    reaper_workspace_pool,
):
    c, pool, store, _export_payload, events, export_status = reaper_workspace_pool
    wid = store.create(label="fail")["id"]
    sid = _lease_auto_export(c, pool, wid)
    export_status["code"] = 500
    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)

    app_mod._reap_cycle()  # must not raise

    assert _export_events(events) == [("export", sid)]
    slot = pool.get_seat("desk1")
    assert slot is not None and slot.state == "parked"
    assert slot.workspace_auto_exported is True
    assert store.get_artifact(wid, "note.txt") is None

    # Marked after the failed attempt: no retry loop on the next tick.
    app_mod._reap_cycle()
    assert _export_events(events) == [("export", sid)]


class _BurstFactory:
    name = "fake"

    def __init__(self, events: list[tuple]) -> None:
        self.events = events
        self.destroyed: list[str] = []

    def spawn(
        self, kind, *, seat_id: str, seat_work_max_bytes: int | None = None
    ) -> SpawnedWorker:
        return SpawnedWorker(
            seat_id=seat_id,
            kind=kind,
            control_url=f"http://{seat_id}:8000",
            vnc_url=f"http://vnc/{seat_id}",
            handle=f"job-{seat_id}",
        )

    def destroy(self, handle: str) -> None:
        self.events.append(("destroy", handle))
        self.destroyed.append(handle)

    def list_live(self) -> list:
        return []


def test_reaper_mirrors_ephemeral_slot_before_factory_destroy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    events: list[tuple] = []
    factory = _BurstFactory(events)
    store = WorkspaceStore(tmp_path / "ws", ttl_sec=3600, max_bytes=50_000)
    monkeypatch.setattr(runtime, "workspaces", store)
    monkeypatch.setattr(runtime, "API_TOKEN", "")
    workers = [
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
    ]
    pool = SessionPool(
        workers,
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=1,
        phone_burst_max=0,
    )
    monkeypatch.setattr(runtime, "pool", pool)

    assert pool.lease(kind="desktop") is not None
    assert pool.lease(kind="desktop") is not None
    burst = pool.lease(kind="desktop")
    assert burst is not None and burst.seat_id.startswith("desk-burst-")
    wid = store.create(label="burst")["id"]
    assert pool.set_workspace_attach(
        burst.session_id, wid, auto_export=True, status="ready"
    )
    # Park the ephemeral seat and age it past parked idle TTL (sweep destroys pod).
    assert pool.release(burst.session_id) is not None
    slot = pool.get_seat(burst.seat_id)
    assert slot is not None and slot.state == "parked"
    slot.parked_at = datetime.now(timezone.utc) - timedelta(seconds=9999)
    monkeypatch.setattr(pool, "_parked_ttl", 1)

    payload = {
        "files": [
            {
                "path": "note.txt",
                "bytes": 5,
                "content_type": "text/plain",
                "content_b64": base64.b64encode(b"burst").decode("ascii"),
            }
        ],
        "file_count": 1,
        "seat_work": {"used_bytes": 5, "max_bytes": 256, "ok": True},
    }

    def fake_proxy_get(session_id, path, *, timeout=None, allow_parked=False):
        if path == "/work/export":
            events.append(("export", session_id))
            return 200, payload
        return 404, {"detail": "nope"}

    monkeypatch.setattr(pool, "proxy_get", fake_proxy_get)
    monkeypatch.setattr(pool, "worker_post", lambda *a, **k: (200, {"ok": True}))
    monkeypatch.setattr(pool, "worker_watch_token_present", lambda *a, **k: True)

    app_mod._reap_cycle()

    export_index = events.index(("export", burst.session_id))
    destroy_index = next(i for i, e in enumerate(events) if e[0] == "destroy")
    assert export_index < destroy_index
    assert factory.destroyed == [f"job-{burst.seat_id}"]
    assert store.get_artifact(wid, "note.txt") == (b"burst", "text/plain")
    assert burst.seat_id not in {s["id"] for s in pool.list_seats()}


def test_workspace_auto_exported_flag_resets_on_lease_transitions(free_pool):
    _c, pool, _store, _imported, _status, _export, _gate, _recorded = free_pool
    info = pool.lease(kind="desktop", job_id="job-reset")
    assert info is not None
    sid = info.session_id
    assert pool.set_workspace_attach(sid, "ws-reset", auto_export=True, status="ready")
    slot = pool.get_seat("desk1")
    assert slot is not None

    pool.mark_workspace_auto_exported(sid)
    assert slot.workspace_auto_exported is True

    # job_id reattach of a parked seat resets the guard.
    assert pool.release(sid) is not None
    reattached = pool.lease(kind="desktop", job_id="job-reset")
    assert reattached is not None and reattached.session_id == sid
    assert slot.workspace_auto_exported is False

    # /acquire path resets too.
    slot.workspace_auto_exported = True
    assert pool.release(sid) is not None
    acq = pool.acquire(sid)
    assert acq.info is not None and acq.info.session_id == sid
    assert slot.workspace_auto_exported is False

    # Pinning a parked seat resets too.
    slot.workspace_auto_exported = True
    assert pool.release(sid) is not None
    pinned = pool.lease(kind="desktop", seat_id="desk1")
    assert pinned is not None and pinned.session_id == sid
    assert slot.workspace_auto_exported is False

    # Recycle → free clears the guard; free-claim resets any stale value.
    slot.workspace_auto_exported = True
    assert pool.recycle(sid) == "http://worker-1:8000"
    assert slot.state == "free"
    assert slot.workspace_auto_exported is False

    slot.workspace_auto_exported = True
    fresh = pool.lease(kind="desktop")
    assert fresh is not None
    assert slot.workspace_auto_exported is False


def test_mark_auto_exported_ending_only_skips_new_lease_interval(free_pool):
    c, pool, store, imported, _status, export_payload, _gate, _recorded = free_pool
    wid = store.create(label="race")["id"]
    r = c.post(
        "/v1/sessions",
        json={"workspace_id": wid, "workspace_auto_export": True},
    )
    sid = r.json()["session_id"]
    _wait_workspace_status(c, sid, "ready")
    seat = r.json()["seat_id"]

    # Leased with a live expiry => a concurrent acquire started a new interval;
    # the reaper's ending_only mark must not stick to it.
    pool.mark_workspace_auto_exported(sid, ending_only=True)
    slot = pool.get_seat(seat)
    assert slot is not None and slot.workspace_auto_exported is False

    # Parked (lease ended) => the mark applies.
    assert c.delete(f"/v1/sessions/{sid}").status_code == 200
    pool.mark_workspace_auto_exported(sid, ending_only=True)
    slot = pool.get_seat(seat)
    assert slot is not None and slot.workspace_auto_exported is True


def test_resume_pending_workspace_imports_runs_full_prepare(free_pool):
    c, pool, store, imported, _status, _export, _gate, recorded = free_pool
    wid = store.create(label="resume")["id"]
    store.put_artifact(wid, "note.txt", b"from-workspace", content_type="text/plain")
    store.put_seat_state(wid, b"resume-profile")

    r = c.post("/v1/sessions", json={"workspace_id": wid, "preserve_state": True})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    ready = _wait_workspace_status(c, sid, "ready")
    assert ready["seat_state_status"] == "ready"

    # Simulate a restart mid-prepare: the slot rehydrates as importing/restoring.
    recorded["events"].clear()
    imported.clear()
    pool.set_workspace_status(sid, "importing")
    pool.set_seat_state_status(sid, "restoring")
    assert pool.sessions_needing_workspace_import() == [(sid, wid)]

    _resume_pending_workspace_imports()

    ready2 = _wait_workspace_status(c, sid, "ready")
    assert ready2["seat_state_status"] == "ready"
    events = [(path, body) for event_sid, path, body in recorded["events"] if event_sid == sid]
    paths = [path for path, _body in events]
    assert "/session/state/import" in paths
    assert "/session/begin" in paths
    assert "/work/import" in paths
    assert paths.index("/session/state/import") < paths.index("/session/begin")
    assert paths.index("/session/begin") < paths.index("/work/import")
    begin_body = next(body for path, body in events if path == "/session/begin")
    assert begin_body and begin_body.get("vnc_token")
    assert begin_body.get("vnc_token_expires_at")
    assert "body" in imported


def test_resume_pending_workspace_import_failure_is_fail_closed(
    free_pool, monkeypatch: pytest.MonkeyPatch
):
    c, pool, store, _imported, _status, _export, _gate, recorded = free_pool
    wid = store.create(label="resume-fail")["id"]
    store.put_artifact(wid, "note.txt", b"from-workspace", content_type="text/plain")

    r = c.post("/v1/sessions", json={"workspace_id": wid})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    _wait_workspace_status(c, sid, "ready")

    statuses: list[str] = []
    original = pool.set_workspace_status

    def spy(session_id: str, status: str):
        statuses.append(status)
        return original(session_id, status)

    monkeypatch.setattr(pool, "set_workspace_status", spy)
    recorded["events"].clear()
    pool.set_workspace_status(sid, "importing")
    pool.set_seat_state_status(sid, "restoring")
    recorded["begin_status"]["code"] = 500

    _resume_pending_workspace_imports()

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and pool.free_count_for("desktop") != 1:
        time.sleep(0.02)
    assert pool.free_count_for("desktop") == 1
    assert "failed" in statuses
    assert pool.sessions_needing_workspace_import() == []
    hb = c.post(f"/v1/sessions/{sid}/heartbeat", json={})
    assert hb.status_code == 404


def test_ready_session_not_resumed(free_pool):
    c, pool, store, _imported, _status, _export, _gate, recorded = free_pool
    wid = store.create(label="ready")["id"]
    r = c.post("/v1/sessions", json={"workspace_id": wid})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    _wait_workspace_status(c, sid, "ready")

    recorded["events"].clear()
    assert pool.sessions_needing_workspace_import() == []
    _resume_pending_workspace_imports()
    time.sleep(0.05)
    assert recorded["events"] == []
    assert pool.get_workspace_status(sid) == "ready"


def test_resume_skips_parked_slot_past_parked_ttl_and_phone(free_pool):
    c, pool, store, _imported, _status, _export, _gate, _recorded = free_pool
    wid = store.create(label="skip-expired")["id"]
    r = c.post("/v1/sessions", json={"workspace_id": wid})
    sid = r.json()["session_id"]
    _wait_workspace_status(c, sid, "ready")
    pool.set_workspace_status(sid, "importing")
    assert pool.sessions_needing_workspace_import() == [(sid, wid)]

    assert c.delete(f"/v1/sessions/{sid}").status_code == 200
    slot = pool.get_seat(r.json()["seat_id"])
    assert slot is not None
    slot.parked_at = datetime.now(timezone.utc) - timedelta(seconds=9999)
    assert pool.sessions_needing_workspace_import() == []
