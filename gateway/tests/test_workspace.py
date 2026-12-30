"""Unit tests for WorkspaceStore (temp dir; no Docker)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from workspace import (
    ReservedArtifactPath,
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


def test_delete_artifact(tmp_path: Path):
    store = _store(tmp_path)
    wid = store.create()["id"]
    store.put_artifact(wid, "keep.txt", b"k")
    store.put_artifact(wid, "gone.txt", b"g")
    meta = store.delete_artifact(wid, "gone.txt")
    assert meta["artifact_count"] == 1
    assert meta["bytes"] == 1
    assert store.get_artifact(wid, "gone.txt") is None
    assert store.get_artifact(wid, "keep.txt") is not None
    with pytest.raises(ValueError, match="artifact not found"):
        store.delete_artifact(wid, "gone.txt")


def test_mirror_artifacts_prunes_absent_paths(tmp_path: Path):
    store = _store(tmp_path, max_bytes=1000)
    wid = store.create()["id"]
    store.put_artifact(wid, "notes.txt", b"old")
    store.put_artifact(wid, "draft.md", b"draft")
    meta = store.mirror_artifacts(
        wid,
        [("notes.txt", b"new", "text/plain")],
    )
    assert meta["artifact_count"] == 1
    assert meta["bytes"] == 3
    assert {a["path"] for a in meta["artifacts"]} == {"notes.txt"}
    assert store.get_artifact(wid, "notes.txt") == (b"new", "text/plain")
    assert store.get_artifact(wid, "draft.md") is None


def test_mirror_artifacts_empty_clears_workspace(tmp_path: Path):
    store = _store(tmp_path)
    wid = store.create()["id"]
    store.put_artifact(wid, "a.txt", b"x")
    meta = store.mirror_artifacts(wid, [])
    assert meta["artifact_count"] == 0
    assert meta["bytes"] == 0
    assert store.get_artifact(wid, "a.txt") is None


def test_mirror_artifacts_respects_cap(tmp_path: Path):
    store = _store(tmp_path, max_bytes=5)
    wid = store.create()["id"]
    with pytest.raises(WorkspaceQuotaExceeded):
        store.mirror_artifacts(wid, [("big.bin", b"x" * 6, "application/octet-stream")])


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


def test_seat_state_put_get_delete_and_manifest(tmp_path: Path):
    store = _store(tmp_path)
    meta = store.create()
    wid = meta["id"]
    assert meta["seat_state"] is None
    assert meta["bytes"] == 0

    payload = b"tar-gz-bytes"
    updated = store.put_seat_state(wid, payload, format_version=2, partial=True)
    entry = updated["seat_state"]
    assert isinstance(entry, dict)
    assert entry["file"] == "firefox.tar.gz"
    assert entry["bytes"] == len(payload)
    assert entry["sha256"] == hashlib.sha256(payload).hexdigest()
    assert entry["format_version"] == 2
    assert entry["partial"] is True
    assert isinstance(entry["created_at"], str) and entry["created_at"].endswith("Z")
    assert updated["bytes"] == len(payload)
    assert updated["artifact_count"] == 0
    assert updated["artifacts"] == []

    got = store.get_seat_state(wid)
    assert got is not None
    data, manifest_entry = got
    assert data == payload
    assert manifest_entry == entry

    # Blob lives outside artifacts/ under {prefix}seat-state/.
    prefix = store._resolve_prefix(wid)
    assert prefix
    assert store.blob.get(f"{prefix}seat-state/firefox.tar.gz") == payload
    assert store.blob.list_keys(f"{prefix}artifacts/") == []
    assert store.blob.get(f"{prefix}artifacts/.seat-state/firefox.tar.gz") is None

    # Explicit sha256 is honored; partial defaults to False.
    updated2 = store.put_seat_state(wid, b"x", sha256="deadbeef", format_version=1)
    assert updated2["seat_state"]["sha256"] == "deadbeef"
    assert updated2["seat_state"]["partial"] is False
    assert updated2["bytes"] == 1

    # Seat state is never addressable as an artifact path.
    assert store.get_artifact(wid, "seat-state/firefox.tar.gz") is None

    deleted = store.delete_seat_state(wid)
    assert deleted["seat_state"] is None
    assert deleted["bytes"] == 0
    assert store.get_seat_state(wid) is None
    assert store.blob.get(f"{prefix}seat-state/firefox.tar.gz") is None
    # Idempotent.
    again = store.delete_seat_state(wid)
    assert again["seat_state"] is None


def test_seat_state_missing_workspace(tmp_path: Path):
    store = _store(tmp_path)
    assert store.get_seat_state("missing-id-000") is None
    with pytest.raises(WorkspaceNotFound):
        store.put_seat_state("missing-id-000", b"x")
    with pytest.raises(WorkspaceNotFound):
        store.delete_seat_state("missing-id-000")


def test_seat_state_counted_with_artifacts(tmp_path: Path):
    store = _store(tmp_path, max_bytes=100)
    wid = store.create()["id"]
    store.put_artifact(wid, "a.txt", b"12345")
    meta = store.put_seat_state(wid, b"s" * 20)
    assert meta["bytes"] == 25
    assert meta["artifact_count"] == 1
    meta = store.delete_artifact(wid, "a.txt")
    assert meta["bytes"] == 20
    meta = store.put_artifact(wid, "b.txt", b"abc")
    assert meta["bytes"] == 23
    assert meta["artifact_count"] == 1


def test_workspace_cap_includes_seat_state_bytes(tmp_path: Path):
    store = _store(tmp_path, max_bytes=10, seat_state_max_bytes=100)
    wid = store.create()["id"]
    store.put_seat_state(wid, b"s" * 6)
    with pytest.raises(WorkspaceQuotaExceeded):
        store.put_artifact(wid, "big.bin", b"x" * 5)
    meta = store.put_artifact(wid, "ok.bin", b"x" * 4)
    assert meta["bytes"] == 10
    with pytest.raises(WorkspaceQuotaExceeded):
        store.put_seat_state(wid, b"s" * 7)
    got = store.get_seat_state(wid)
    assert got is not None and got[0] == b"s" * 6
    with pytest.raises(WorkspaceQuotaExceeded):
        store.mirror_artifacts(wid, [("n.txt", b"12345", "text/plain")])


def test_seat_state_dedicated_cap(tmp_path: Path):
    store = _store(tmp_path, max_bytes=1000, seat_state_max_bytes=10)
    wid = store.create()["id"]
    with pytest.raises(WorkspaceQuotaExceeded) as exc:
        store.put_seat_state(wid, b"x" * 11)
    assert exc.value.limit == 10
    assert "SEAT_STATE_MAX_BYTES" in str(exc.value)
    assert store.get_seat_state(wid) is None
    empty = store.get(wid)
    assert empty is not None and empty["bytes"] == 0
    meta = store.put_seat_state(wid, b"x" * 10)
    assert meta["seat_state"]["bytes"] == 10


def test_seat_state_max_bytes_env_and_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("SEAT_STATE_MAX_BYTES", raising=False)
    assert WorkspaceStore(tmp_path / "default").seat_state_max_bytes == 134217728
    monkeypatch.setenv("SEAT_STATE_MAX_BYTES", "2048")
    assert WorkspaceStore(tmp_path / "env").seat_state_max_bytes == 2048


def test_mirror_preserves_seat_state(tmp_path: Path):
    store = _store(tmp_path, max_bytes=1000)
    wid = store.create()["id"]
    store.put_artifact(wid, "old.txt", b"old")
    seat_meta = store.put_seat_state(wid, b"seat-bytes")["seat_state"]
    meta = store.mirror_artifacts(wid, [("notes.txt", b"new", "text/plain")])
    assert meta["seat_state"] == seat_meta
    assert meta["bytes"] == len(b"seat-bytes") + 3
    assert meta["artifact_count"] == 1
    assert {a["path"] for a in meta["artifacts"]} == {"notes.txt"}
    assert store.get_artifact(wid, "old.txt") is None
    got = store.get_seat_state(wid)
    assert got is not None and got[0] == b"seat-bytes"
    # Empty mirror clears artifacts but keeps seat state.
    meta = store.mirror_artifacts(wid, [])
    assert meta["seat_state"] == seat_meta
    assert meta["bytes"] == len(b"seat-bytes")
    assert meta["artifact_count"] == 0
    got = store.get_seat_state(wid)
    assert got is not None and got[0] == b"seat-bytes"


def test_fork_copies_seat_state(tmp_path: Path):
    store = _store(tmp_path, max_bytes=1000)
    wid = store.create()["id"]
    store.put_artifact(wid, "a.txt", b"hello")
    seat_meta = store.put_seat_state(wid, b"seat-bytes", partial=True)["seat_state"]
    forked = store.fork(wid, label="copy")
    assert forked["seat_state"] == seat_meta
    assert forked["bytes"] == 5 + len(b"seat-bytes")
    assert forked["artifact_count"] == 1
    got = store.get_seat_state(forked["id"])
    assert got is not None
    assert got[0] == b"seat-bytes"
    assert got[1] == seat_meta
    assert store.get_artifact(forked["id"], "a.txt") == (
        b"hello",
        "application/octet-stream",
    )
    prefix = store._resolve_prefix(forked["id"])
    assert prefix
    assert store.blob.get(f"{prefix}seat-state/firefox.tar.gz") == b"seat-bytes"


def test_fork_cap_includes_seat_state_bytes(tmp_path: Path):
    store = _store(tmp_path, max_bytes=100, seat_state_max_bytes=100)
    wid = store.create()["id"]
    store.put_artifact(wid, "a.txt", b"12345")
    store.put_seat_state(wid, b"s" * 20)
    store.max_bytes = 24
    with pytest.raises(WorkspaceQuotaExceeded):
        store.fork(wid)
    store.max_bytes = 100
    store.seat_state_max_bytes = 10
    with pytest.raises(WorkspaceQuotaExceeded):
        store.fork(wid)


def test_delete_and_sweep_remove_seat_state(tmp_path: Path):
    store = _store(tmp_path, ttl_sec=60)
    wid = store.create()["id"]
    store.put_seat_state(wid, b"seat")
    prefix = store._resolve_prefix(wid)
    assert prefix and store.blob.get(f"{prefix}seat-state/firefox.tar.gz") == b"seat"
    assert store.delete(wid) is True
    assert store.blob.get(f"{prefix}seat-state/firefox.tar.gz") is None

    wid2 = store.create()["id"]
    store.put_seat_state(wid2, b"seat2")
    prefix2 = store._resolve_prefix(wid2)
    assert prefix2 and store.blob.get(f"{prefix2}seat-state/firefox.tar.gz") == b"seat2"
    meta = store._read_meta_at(prefix2)
    assert meta
    meta["expires_at"] = "2000-01-01T00:00:00Z"
    store._write_meta_at(prefix2, meta)
    assert store.sweep_expired() >= 1
    assert store.get(wid2) is None
    assert store.blob.get(f"{prefix2}seat-state/firefox.tar.gz") is None
    assert store.get_seat_state(wid2) is None


def test_seat_state_artifact_paths_rejected(tmp_path: Path):
    assert issubclass(ReservedArtifactPath, ValueError)
    store = _store(tmp_path)
    wid = store.create()["id"]
    for bad in (
        ".seat-state/firefox.tar.gz",
        ".seat-state/nested/file.txt",
        ".seat-state",
    ):
        with pytest.raises(ValueError):
            store.put_artifact(wid, bad, b"x")
        with pytest.raises(ValueError):
            store.get_artifact(wid, bad)
        with pytest.raises(ValueError):
            store.delete_artifact(wid, bad)
    with pytest.raises(ValueError):
        store.mirror_artifacts(
            wid, [(".seat-state/firefox.tar.gz", b"x", "application/gzip")]
        )
    zero = store.get(wid)
    assert zero is not None and zero["artifact_count"] == 0


def test_tenant_quota_includes_seat_state(tmp_path: Path):
    store = _store(tmp_path, max_bytes=50_000)
    store.set_quota_bytes("acme", 2_000)
    wid = store.create(tenant_id="acme")["id"]
    before = store._usage_bytes_tenant("acme")
    store.put_seat_state(wid, b"x" * 800)
    after = store._usage_bytes_tenant("acme")
    assert after - before >= 800
    with pytest.raises(WorkspaceQuotaExceeded):
        store.put_seat_state(wid, b"y" * 2_000)
