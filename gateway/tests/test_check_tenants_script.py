"""Smoke tests for scripts/check-tenants.py (validate tenants.json before boot)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check-tenants.py"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_check_tenants_accepts_valid_file(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps({"tenants": [{"id": "acme", "seat_ids": ["desk1"], "keys": []}]}),
        encoding="utf-8",
    )
    r = _run(str(path))
    assert r.returncode == 0, r.stderr
    assert "OK (1 tenant(s))" in r.stdout


def test_check_tenants_reports_every_bad_row(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    {"id": "ok", "seat_ids": [], "keys": []},
                    {
                        "id": "bad-shared",
                        "seat_ids": ["desk1"],
                        "shared_pool": True,
                        "keys": [],
                    },
                    {
                        "id": "legacy",
                        "seat_ids": [],
                        "api_keys": ["sk-legacy-should-not-print"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    r = _run(str(path))
    assert r.returncode == 1
    assert "tenants[1].shared_pool requires empty seat_ids" in r.stderr
    assert "tenants[2].api_keys is no longer supported" in r.stderr
    assert "2 validation error(s)" in r.stderr
    assert "sk-legacy-should-not-print" not in r.stderr


def test_check_tenants_reads_env_path_and_usage(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(json.dumps({"tenants": []}), encoding="utf-8")
    env = dict(os.environ, TENANTS_PATH=str(path))
    r = _run(env=env)
    assert r.returncode == 0, r.stderr
    assert "OK (0 tenant(s))" in r.stdout

    assert _run(str(tmp_path / "missing.json")).returncode == 2
    assert _run("a", "b").returncode == 2
