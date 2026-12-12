"""Session ↔ workspace export/import (mocked worker proxy)."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent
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

    def fake_proxy_get(session_id: str, path: str, *, timeout=None):
        if path == "/work/export":
            return 200, export_payload
        return 404, {"detail": "nope"}

    imported: dict = {}

    def fake_proxy_post(session_id: str, path: str, body=None, *, timeout=None):
        if path == "/work/import":
            imported["body"] = body
            return 200, {
                "ok": True,
                "written": len((body or {}).get("files") or []),
                "bytes": len(png),
                "seat_work": {"used_bytes": len(png), "max_bytes": 256, "ok": True},
            }
        return 404, {"detail": "nope"}

    monkeypatch.setattr(pool, "proxy_get", fake_proxy_get)
    monkeypatch.setattr(pool, "proxy_post", fake_proxy_post)

    with TestClient(app_mod.app) as c:
        yield c, info.session_id, imported, store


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
