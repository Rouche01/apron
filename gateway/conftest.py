"""Pytest bootstrap: keep gateway modules importable from tests/."""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

_GATEWAY_DIR = str(Path(__file__).resolve().parent)
if sys.path[0:1] != [_GATEWAY_DIR]:
    sys.path[:] = [p for p in sys.path if p != _GATEWAY_DIR]
    sys.path.insert(0, _GATEWAY_DIR)

# Tests need RECORDING_DIR / WORKSPACE_DIR set before gateway modules import.
# Use one throwaway temp dir per pytest run (cleaned up when the session ends)
# instead of leaving .pytest_* dirs inside the repo.
_PYTEST_TMP = Path(tempfile.mkdtemp(prefix="apron-pytest-"))
os.environ.setdefault("RECORDING_DIR", str(_PYTEST_TMP / "recordings"))
os.environ.setdefault("WORKSPACE_DIR", str(_PYTEST_TMP / "workspaces"))


def _cleanup() -> None:
    shutil.rmtree(_PYTEST_TMP, ignore_errors=True)


def pytest_sessionfinish(session, exitstatus) -> None:  # noqa: ANN001
    _cleanup()


atexit.register(_cleanup)
