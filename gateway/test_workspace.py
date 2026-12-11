"""Unit tests for WorkspaceStore (temp dir; no Docker)."""

from __future__ import annotations

from pathlib import Path

import pytest

from workspace import (
    WorkspaceNotFound,
    WorkspaceQuotaExceeded,
    WorkspaceStore,
)


def _store(tmp: Path, **kwargs) -> WorkspaceStore:
    opts: dict = {"ttl_sec": 3600, "max_bytes": 1000}
    opts.update(kwargs)
    return WorkspaceStore(tmp, **opts)


def test_create_put_get_list_fork(tmp_path: Path):
    store = _store(tmp_path)
    meta = store.create(label="demo")
    wid = meta["id"]
    assert meta["bytes"] == 0
    assert meta["artifact_count"] == 0
    assert meta["max_bytes"] == 1000

    updated = store.put_artifact(wid, "seeded.png", b"png-bytes", content_type="image/png")
    assert updated["bytes"] == 9
    assert updated["artifact_count"] == 1
    assert updated["artifacts"][0]["path"] == "seeded.png"

    got = store.get(wid)
    assert got is not None
    assert got["bytes"] == 9

    blob = store.get_artifact(wid, "seeded.png")
    assert blob is not None
    data, ctype = blob
    assert data == b"png-bytes"
    assert ctype == "image/png"

    listed = store.list()
    assert any(m["id"] == wid for m in listed)

    forked = store.fork(wid, label="copy")
    assert forked["id"] != wid
    assert forked["forked_from"] == wid
    assert forked["bytes"] == 9
    assert forked["label"] == "copy"
    fb = store.get_artifact(forked["id"], "seeded.png")
    assert fb is not None and fb[0] == b"png-bytes"


def test_replace_artifact_counts_delta(tmp_path: Path):
    store = _store(tmp_path, max_bytes=20)
    meta = store.create()
    wid = meta["id"]
    store.put_artifact(wid, "a.txt", b"12345")
    store.put_artifact(wid, "a.txt", b"12")
    got = store.get(wid)
    assert got is not None
    assert got["bytes"] == 2


def test_workspace_cap_fail_closed(tmp_path: Path):
    store = _store(tmp_path, max_bytes=10)
    wid = store.create()["id"]
    with pytest.raises(WorkspaceQuotaExceeded):
        store.put_artifact(wid, "big.bin", b"x" * 11)


def test_tenant_quota(tmp_path: Path):
    store = _store(tmp_path, max_bytes=50_000)
    store.set_quota_bytes("acme", 2_000)
    a = store.create(tenant_id="acme")["id"]
    store.put_artifact(a, "a.bin", b"x" * 500)
    b = store.create(tenant_id="acme")["id"]
    with pytest.raises(WorkspaceQuotaExceeded):
        store.put_artifact(b, "b.bin", b"y" * 1_800)


def test_belongs_to_tenant(tmp_path: Path):
    store = _store(tmp_path)
    wid = store.create(tenant_id="acme")["id"]
    assert store.belongs_to_tenant(wid, "acme")
    assert not store.belongs_to_tenant(wid, "other")


def test_invalid_path(tmp_path: Path):
    store = _store(tmp_path)
    wid = store.create()["id"]
    with pytest.raises(ValueError):
        store.put_artifact(wid, "../escape.txt", b"x")
    with pytest.raises(ValueError):
        store.put_artifact(wid, "/abs.txt", b"x")


def test_fork_missing(tmp_path: Path):
    store = _store(tmp_path)
    with pytest.raises(WorkspaceNotFound):
        store.fork("missing-id-000")


def test_delete_and_sweep(tmp_path: Path):
    store = _store(tmp_path, ttl_sec=60)
    wid = store.create()["id"]
    store.put_artifact(wid, "a.txt", b"hi")
    assert store.delete(wid) is True
    assert store.get(wid) is None

    # Expired sweep
    wid2 = store.create()["id"]
    prefix = store._resolve_prefix(wid2)
    assert prefix
    meta = store._read_meta_at(prefix)
    assert meta
    meta["expires_at"] = "2000-01-01T00:00:00Z"
    store._write_meta_at(prefix, meta)
    assert store.sweep_expired() >= 1
    assert store.get(wid2) is None
