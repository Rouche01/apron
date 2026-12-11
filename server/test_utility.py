"""Unit tests for seat utility sandbox helpers (no Docker / kimoyo required)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import utility as utility_mod


def test_args_to_argv_positional_and_flags():
    argv = utility_mod.args_to_argv(
        {
            "input": ["a.png", "b.png"],
            "width": 800,
            "no_enlarge": True,
            "skip": False,
        }
    )
    assert argv[:2] == ["a.png", "b.png"]
    assert "--width" in argv and "800" in argv
    assert "--no-enlarge" in argv
    assert "--skip" not in argv


def test_sandbox_argv_rejects_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    with pytest.raises(ValueError, match="escapes seat work"):
        utility_mod.sandbox_argv(["../secret.txt"], root=work.resolve())


def test_sandbox_argv_allows_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    work = tmp_path / "work"
    work.mkdir()
    (work / "photo.jpg").write_bytes(b"x")
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    out = utility_mod.sandbox_argv(["photo.jpg", "--width", "100"], root=work.resolve())
    assert out[0] == str((work / "photo.jpg").resolve())
    assert out[1:] == ["--width", "100"]


def test_clear_seat_work_reseeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    work = tmp_path / "work"
    seed = tmp_path / "seed"
    work.mkdir()
    seed.mkdir()
    (seed / "seeded.png").write_bytes(b"png-bytes")
    (work / "stale.txt").write_text("gone")
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("SEAT_SEED_DIR", str(seed))

    utility_mod.clear_seat_work()

    assert not (work / "stale.txt").exists()
    assert (work / "seeded.png").read_bytes() == b"png-bytes"


def test_seed_seat_work_noop_without_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.delenv("SEAT_SEED_DIR", raising=False)
    assert utility_mod.seed_seat_work() == 0
    assert list(work.iterdir()) == []


def test_utility_disabled_404(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("UTILITY_TOOLS", "0")
    monkeypatch.setenv("SEAT_WORK_DIR", str(tmp_path))
    # Import app after env so health/utility see it; app reads env at request time.
    import app as worker_app

    client = TestClient(worker_app.app)
    r = client.post("/utility", json={"op": "search", "query": "pdf"})
    assert r.status_code == 404


def test_handle_utility_run_with_fake_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    work.mkdir()
    fake = tmp_path / "fake-kimoyo"
    fake.write_text(
        "#!/bin/sh\n"
        'echo \'{"ok":true,"path":"out.txt"}\'\n'
        "exit 0\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("UTILITY_TOOLS", "1")
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("KIMOYO_BIN", str(fake))

    body = utility_mod.handle_utility(
        op="run",
        tool="file-hash",
        argv=["a.txt"],
    )
    assert body["ok"] is True
    assert body["op"] == "run"
    assert body["tool"] == "file-hash"
    assert isinstance(body["result"], dict)


def test_handle_utility_search_passes_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    work.mkdir()
    log = tmp_path / "cmd.json"
    fake = tmp_path / "fake-kimoyo"
    fake.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {log}\n"
        'echo \'{"tools":[]}\'\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("UTILITY_TOOLS", "1")
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("KIMOYO_BIN", str(fake))

    body = utility_mod.handle_utility(op="search", query="merge pdf")
    assert body["ok"] is True
    recorded = log.read_text().strip().splitlines()
    assert recorded[0] == "search"
    assert "merge" in recorded and "pdf" in recorded
    assert "--json" in recorded


def test_seat_work_usage_skips_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_bytes(b"abcd")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"x" * 1000)
    (work / "link.bin").symlink_to(outside)
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    assert utility_mod.seat_work_usage_bytes() == 4


def test_ensure_seat_work_quota_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    work.mkdir()
    (work / "big.bin").write_bytes(b"x" * 100)
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("SEAT_WORK_MAX_BYTES", "50")
    with pytest.raises(utility_mod.SeatWorkQuotaExceeded) as ei:
        utility_mod.ensure_seat_work_quota()
    assert ei.value.used == 100
    assert ei.value.limit == 50


def test_run_refuses_when_already_over_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    work.mkdir()
    (work / "big.bin").write_bytes(b"x" * 200)
    fake = tmp_path / "fake-kimoyo"
    fake.write_text("#!/bin/sh\necho '{}'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("UTILITY_TOOLS", "1")
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("SEAT_WORK_MAX_BYTES", "100")
    monkeypatch.setenv("KIMOYO_BIN", str(fake))
    with pytest.raises(utility_mod.SeatWorkQuotaExceeded):
        utility_mod.handle_utility(op="run", tool="file-hash", argv=["a.txt"])


def test_run_post_quota_after_tool_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    work.mkdir()
    fake = tmp_path / "fake-kimoyo"
    # Tool writes a large file under work, then prints ok JSON.
    fake.write_text(
        "#!/bin/sh\n"
        f"dd if=/dev/zero of={work}/out.bin bs=1 count=200 2>/dev/null\n"
        'echo \'{"ok":true}\'\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("UTILITY_TOOLS", "1")
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("SEAT_WORK_MAX_BYTES", "100")
    monkeypatch.setenv("KIMOYO_BIN", str(fake))
    with pytest.raises(utility_mod.SeatWorkQuotaExceeded):
        utility_mod.handle_utility(op="run", tool="file-hash", argv=["a.txt"])
    assert (work / "out.bin").exists()


def test_seed_refuses_when_seed_exceeds_max(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    seed = tmp_path / "seed"
    work.mkdir()
    seed.mkdir()
    (seed / "huge.bin").write_bytes(b"y" * 500)
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("SEAT_SEED_DIR", str(seed))
    monkeypatch.setenv("SEAT_WORK_MAX_BYTES", "100")
    with pytest.raises(utility_mod.SeatWorkQuotaExceeded):
        utility_mod.seed_seat_work()
    assert list(work.iterdir()) == []


def test_export_import_bundle_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_bytes(b"hello")
    nested = work / "dir"
    nested.mkdir()
    (nested / "b.bin").write_bytes(b"xyz")
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("SEAT_WORK_MAX_BYTES", "10000")

    bundle = utility_mod.export_seat_work_bundle()
    assert bundle["file_count"] == 2
    paths = {f["path"] for f in bundle["files"]}
    assert paths == {"a.txt", "dir/b.bin"}

    work2 = tmp_path / "work2"
    work2.mkdir()
    monkeypatch.setenv("SEAT_WORK_DIR", str(work2))
    out = utility_mod.import_seat_work_bundle(bundle["files"], replace=True)
    assert out["written"] == 2
    assert (work2 / "a.txt").read_bytes() == b"hello"
    assert (work2 / "dir" / "b.bin").read_bytes() == b"xyz"


def test_import_refuses_over_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("SEAT_WORK_MAX_BYTES", "10")
    import base64

    files = [
        {
            "path": "big.bin",
            "content_b64": base64.b64encode(b"x" * 50).decode("ascii"),
        }
    ]
    with pytest.raises(utility_mod.SeatWorkQuotaExceeded):
        utility_mod.import_seat_work_bundle(files, replace=True)


def test_utility_http_413_on_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    work = tmp_path / "work"
    work.mkdir()
    (work / "big.bin").write_bytes(b"x" * 200)
    monkeypatch.setenv("UTILITY_TOOLS", "1")
    monkeypatch.setenv("SEAT_WORK_DIR", str(work))
    monkeypatch.setenv("SEAT_WORK_MAX_BYTES", "50")
    import app as worker_app

    client = TestClient(worker_app.app)
    r = client.post(
        "/utility",
        json={"op": "run", "tool": "file-hash", "argv": ["a.txt"]},
    )
    assert r.status_code == 413
    detail = r.json()["detail"]
    assert detail["error"] == "seat_work_quota_exceeded"
    assert detail["max_bytes"] == 50
