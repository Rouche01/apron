"""Static checks for the launch-gate security rehearsal scripts.

Covers scripts/secret-scan.sh and scripts/hosted-reachability-check.sh against
throwaway fixture repos / compose files (live host probing is a manual
go/no-go step — see docs/hosted-ops.md "Security rehearsals").
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SECRET_SCAN = REPO_ROOT / "scripts" / "secret-scan.sh"
REACHABILITY = REPO_ROOT / "scripts" / "hosted-reachability-check.sh"


def _git_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    (tmp_path / "scripts").mkdir(parents=True)
    shutil.copy2(SECRET_SCAN, tmp_path / "scripts" / "secret-scan.sh")
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


def _run_secret_scan(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo / "scripts" / "secret-scan.sh")],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_secret_scan_flags_live_key_outside_test_paths(tmp_path: Path):
    repo = _git_repo(tmp_path, {"app/config.py": 'KEY = "sk_live_abc1234567890xyz"\n'})
    result = _run_secret_scan(repo)
    assert result.returncode == 1
    assert "app/config.py:1" in result.stderr
    # The matched secret value itself must never be printed.
    assert "sk_live_abc1234567890xyz" not in result.stderr


def test_secret_scan_ignores_tests_and_example_env(tmp_path: Path):
    repo = _git_repo(
        tmp_path,
        {
            "gateway/tests/test_x.py": 'KEY = "sk_live_abc1234567890xyz"\n',
            ".env.example": "STRIPE=sk_live_abc1234567890xyz\n",
            "README.md": "sk_live_abc1234567890xyz\n",
        },
    )
    result = _run_secret_scan(repo)
    assert result.returncode == 0, result.stderr


def _reach_repo(tmp_path: Path, compose: str) -> Path:
    (tmp_path / "scripts").mkdir(parents=True)
    (tmp_path / "deploy" / "k3s").mkdir(parents=True)
    shutil.copy2(REACHABILITY, tmp_path / "scripts" / "hosted-reachability-check.sh")
    shutil.copy2(
        REPO_ROOT / "scripts" / "hosted-security-check.sh",
        tmp_path / "scripts" / "hosted-security-check.sh",
    )
    (tmp_path / "docker-compose.hosted.yml").write_text(compose, encoding="utf-8")
    return tmp_path


def _run_reachability(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo / "scripts" / "hosted-reachability-check.sh")],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_reachability_accepts_loopback_publish(tmp_path: Path):
    repo = _reach_repo(
        tmp_path,
        "services:\n  gateway:\n    ports:\n      - \"127.0.0.1:9000:9000\"\n",
    )
    result = _run_reachability(repo)
    assert result.returncode == 0, result.stderr


def test_reachability_rejects_public_publish_block_and_flow_style(tmp_path: Path):
    block = _reach_repo(
        tmp_path / "block",
        "services:\n  gateway:\n    ports:\n      - \"9000:9000\"\n",
    )
    assert _run_reachability(block).returncode == 1

    flow = _reach_repo(
        tmp_path / "flow",
        'services:\n  gateway:\n    ports: ["9000:9000"]\n',
    )
    result = _run_reachability(flow)
    assert result.returncode == 1
    assert "non-loopback publish" in result.stderr
