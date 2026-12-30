"""Embedded read-only admin UI (/admin static shell + whitelisted assets)."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

router = APIRouter()

_ADMIN_DIR = (Path(__file__).resolve().parent.parent / "admin").resolve()
_ADMIN_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)
# Whitelist: only these files under gateway/admin/ are reachable via /admin/<file>.
_ADMIN_ASSETS: dict[str, tuple[str, str]] = {
    "index.html": ("index.html", "text/html; charset=utf-8"),
    "app.js": ("app.js", "application/javascript; charset=utf-8"),
    "styles.css": ("styles.css", "text/css; charset=utf-8"),
}


def admin_ui_enabled() -> bool:
    """True unless ADMIN_UI is 0/false/off (read per request; default enabled)."""
    raw = os.environ.get("ADMIN_UI", "1").strip().lower()
    return raw not in ("0", "false", "off")


def _admin_headers() -> dict[str, str]:
    return {
        "Content-Security-Policy": _ADMIN_CSP,
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }


def _admin_file_response(asset: str) -> FileResponse:
    filename, media_type = _ADMIN_ASSETS[asset]
    path = (_ADMIN_DIR / filename).resolve()
    if path.parent != _ADMIN_DIR or not path.is_file():
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(path, media_type=media_type, headers=_admin_headers())


@router.get("/admin", include_in_schema=False)
@router.get("/admin/", include_in_schema=False)
def admin_index():
    """Serve the static admin shell (no data, no token; assets load same-origin)."""
    if not admin_ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    return _admin_file_response("index.html")


@router.get("/admin/{asset_path:path}", include_in_schema=False)
def admin_asset(asset_path: str):
    """Serve whitelisted admin assets; anything else (incl. traversal) → 404."""
    if not admin_ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    asset = asset_path or ""
    if (
        not asset
        or "/" in asset
        or "\\" in asset
        or ".." in asset
        or "%" in asset
        or asset not in _ADMIN_ASSETS
    ):
        raise HTTPException(status_code=404, detail="Not Found")
    return _admin_file_response(asset)
