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
