"""Pytest bootstrap: keep gateway modules importable from tests/."""

from __future__ import annotations

import sys
from pathlib import Path

_GATEWAY_DIR = str(Path(__file__).resolve().parent)
if sys.path[0:1] != [_GATEWAY_DIR]:
    sys.path[:] = [p for p in sys.path if p != _GATEWAY_DIR]
    sys.path.insert(0, _GATEWAY_DIR)
