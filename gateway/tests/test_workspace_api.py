"""HTTP smoke for /v1/workspaces (TestClient)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")
os.environ.setdefault(
    "RECORDING_DIR", str(_GATEWAY_DIR / ".pytest_recordings_ws_api")
)
os.environ.setdefault(
    "WORKSPACE_DIR", str(_GATEWAY_DIR / ".pytest_workspaces_ws_api")
)

from fastapi.testclient import TestClient  # noqa: E402

import app as app_mod  # noqa: E402
from workspace import WorkspaceStore  # noqa: E402


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = WorkspaceStore(tmp_path / "ws", ttl_sec=3600, max_bytes=10_000)
    monkeypatch.setattr(app_mod, "workspaces", store)
    monkeypatch.setattr(app_mod, "API_TOKEN", "")
    with TestClient(app_mod.app) as c:
        yield c


def test_workspace_crud_and_fork(client: TestClient):
    r = client.post("/v1/workspaces", json={"label": "demo"})
    assert r.status_code == 200, r.text
    meta = r.json()
    wid = meta["id"]
    assert meta["label"] == "demo"
    assert meta["bytes"] == 0

    # put via store (HTTP put of artifacts comes with session export later)
    app_mod.workspaces.put_artifact(wid, "a.txt", b"hello")

    g = client.get(f"/v1/workspaces/{wid}")
    assert g.status_code == 200
    assert g.json()["bytes"] == 5

    arts = client.get(f"/v1/workspaces/{wid}/artifacts")
    assert arts.status_code == 200
    assert arts.json()["artifacts"][0]["path"] == "a.txt"

    raw = client.get(f"/v1/workspaces/{wid}/artifacts/a.txt")
    assert raw.status_code == 200
    assert raw.content == b"hello"

    fork = client.post(f"/v1/workspaces/{wid}/fork", json={"label": "copy"})
    assert fork.status_code == 200
    assert fork.json()["forked_from"] == wid
    assert fork.json()["id"] != wid

    listed = client.get("/v1/workspaces")
    assert listed.status_code == 200
    ids = {w["id"] for w in listed.json()["workspaces"]}
    assert wid in ids
    assert fork.json()["id"] in ids

    d = client.delete(f"/v1/workspaces/{wid}")
    assert d.status_code == 200
    assert client.get(f"/v1/workspaces/{wid}").status_code == 404


def test_workspace_seat_state_metadata_only_and_artifact_route_hidden(
    client: TestClient,
):
    r = client.post("/v1/workspaces", json={"label": "seat-state"})
    assert r.status_code == 200, r.text
    wid = r.json()["id"]
    assert r.json()["seat_state"] is None

    app_mod.workspaces.put_seat_state(
        wid, b"tar-bytes", format_version=1, partial=False
    )
    app_mod.workspaces.put_artifact(wid, "a.txt", b"hello")

    g = client.get(f"/v1/workspaces/{wid}")
    assert g.status_code == 200
    body = g.json()
    assert body["seat_state"] == app_mod.workspaces.get(wid)["seat_state"]
    assert body["seat_state"]["bytes"] == len(b"tar-bytes")
    assert body["seat_state"]["sha256"]
    assert body["bytes"] == len(b"tar-bytes") + 5
    assert body["artifact_count"] == 1

    arts = client.get(f"/v1/workspaces/{wid}/artifacts")
    assert arts.status_code == 200
    paths = [a["path"] for a in arts.json()["artifacts"]]
    assert paths == ["a.txt"]

    for path in (
        ".seat-state/firefox.tar.gz",
        ".seat-state/nested/file.txt",
        ".seat-state",
    ):
        hidden = client.get(f"/v1/workspaces/{wid}/artifacts/{path}")
        assert hidden.status_code == 404, (path, hidden.status_code, hidden.text)

    # Fork via HTTP carries the seat_state manifest + blob.
    fork = client.post(f"/v1/workspaces/{wid}/fork", json={})
    assert fork.status_code == 200
    fork_id = fork.json()["id"]
    assert fork.json()["seat_state"] == body["seat_state"]
    got = app_mod.workspaces.get_seat_state(fork_id)
    assert got is not None and got[0] == b"tar-bytes"

    # Deleting the workspace removes the seat-state blob with the prefix.
    prefix = app_mod.workspaces._resolve_prefix(wid)
    assert prefix
    d = client.delete(f"/v1/workspaces/{wid}")
    assert d.status_code == 200
    assert app_mod.workspaces.blob.get(f"{prefix}seat-state/firefox.tar.gz") is None
