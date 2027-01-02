#!/usr/bin/env python3
"""Validate a tenants.json before recreating the gateway.

The gateway fails fast at boot on the first invalid row
(``gateway/app.py`` wraps it in ``RuntimeError("invalid TENANTS_PATH: ...")``),
which takes the whole gateway down. Run this first to see **every** invalid row
with its index and reason — it reuses the loader's own validation
(``tenancy.validate_tenants_document``).

Usage:
    python3 scripts/check-tenants.py gateway/tenants.json
    python3 scripts/check-tenants.py            # reads $TENANTS_PATH

Exit 0 = file valid; 1 = invalid or unreadable (errors on stderr);
2 = usage / missing path.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_GATEWAY_DIR = Path(__file__).resolve().parent.parent / "gateway"
if str(_GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_DIR))

from tenancy import validate_tenants_document  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) > 2:
        print("usage: check-tenants.py [path-to-tenants.json]", file=sys.stderr)
        return 2
    if len(argv) == 2:
        path = Path(argv[1])
    else:
        env_path = os.environ.get("TENANTS_PATH", "").strip()
        if not env_path:
            print(
                "usage: check-tenants.py [path-to-tenants.json] "
                "(or set TENANTS_PATH)",
                file=sys.stderr,
            )
            return 2
        path = Path(env_path)
    if not path.is_file():
        print(f"TENANTS_PATH not found: {path}", file=sys.stderr)
        return 2
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        print(f"{path}: cannot read tenants JSON: {e}", file=sys.stderr)
        return 1
    errors = validate_tenants_document(raw)
    if errors:
        for error in errors:
            print(f"{path}: {error}", file=sys.stderr)
        print(
            f"{path}: {len(errors)} validation error(s); the gateway would "
            "refuse to boot",
            file=sys.stderr,
        )
        return 1
    print(f"{path}: OK ({len(raw['tenants'])} tenant(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
