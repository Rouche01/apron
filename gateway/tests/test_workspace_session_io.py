"""Session ↔ workspace export/import (mocked worker proxy)."""

from __future__ import annotations

import base64
import os
import threading
import time
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")
os.environ.setdefault(
    "RECORDING_DIR", str(_GATEWAY_DIR / ".pytest_recordings_ws_io")
)
os.environ.setdefault(
    "WORKSPACE_DIR", str(_GATEWAY_DIR / ".pytest_workspaces_ws_io")
)

from fastapi.testclient import TestClient  # noqa: E402

import app as app_mod  # noqa: E402
from inventory import WorkerSpec  # noqa: E402
from pool import SessionPool  # noqa: E402
from workspace import WorkspaceStore  # noqa: E402


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = WorkspaceStore(tmp_path / "ws", ttl_sec=3600, max_bytes=50_000)
    monkeypatch.setattr(app_mod, "workspaces", store)
    monkeypatch.setattr(app_mod, "API_TOKEN", "")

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
    monkeypatch.setattr(app_mod, "pool", pool)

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
        lambda url, path, body=None, *, timeout=None: (200, {"ok": True}),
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
    monkeypatch.setattr(app_mod, "workspaces", store)
    monkeypatch.setattr(app_mod, "API_TOKEN", "")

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
    monkeypatch.setattr(app_mod, "pool", pool)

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

    def fake_proxy_get(session_id: str, path: str, *, timeout=None, allow_parked=False):
        if path == "/work/export":
            return 200, export_payload
        return 404, {"detail": "nope"}

    def fake_proxy_post(session_id: str, path: str, body=None, *, timeout=None, allow_parked=False):
        if path in ("/session/begin", "/session/state/import"):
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
        lambda url, path, body=None, *, timeout=None: (200, {"ok": True}),
    )

    # Cloud provision would hit network — stub claim path for phone tests.
    def no_cloud(*a, **k):
        raise RuntimeError("cloud provision should not run in this test")

    monkeypatch.setattr(pool, "_provision_and_bind_cloud", no_cloud)
    monkeypatch.setattr(pool, "_reconnect_cloud_adb", lambda *a, **k: None)

    with TestClient(app_mod.app) as c:
        yield c, pool, store, imported, import_status, export_payload, import_gate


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
    c, pool, store, imported, _status, _export, _gate = free_pool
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
    c, pool, store, imported, import_status, _export, _gate = free_pool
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
    c, _pool, store, _imported, _status, _export, _gate = free_pool
    wid = store.create(label="phone-no")["id"]
    r = c.post("/v1/sessions", json={"kind": "phone", "workspace_id": wid})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["code"] == "workspace_phone_unsupported"


def test_lease_action_409_while_importing(free_pool):
    c, pool, store, imported, _status, _export, import_gate = free_pool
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
    c, pool, store, imported, _status, export_payload, _gate = free_pool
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
