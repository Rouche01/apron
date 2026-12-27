"""Per-lease Watch (noVNC) auth helpers: view tokens + armed control codes.

Phase A gateway side of the watch-auth contract (Phase B worker consumes):

- View token: random URL-safe string minted per desktop lease interval
  (fresh lease, acquire, reattach). Appended to the leased desktop ``vnc_url``
  as ``?token=<token>&expires_at=<ISO-8601 Z>``. Cleared on park / recycle /
  sweep; rotated on the next lease interval.
- Control code: short human-typeable one-time code armed through
  ``POST /v1/sessions/{id}/watch-control``. Only ``sha256(normalized code)``
  (lowercase hex) is persisted / pushed to the worker; the plain code is
  returned once to the authenticated caller and never logged.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

DEFAULT_CONTROL_TTL_SEC = 300
DEFAULT_CONTROL_CODE_TTL_SEC = 600
MIN_CONTROL_TTL_SEC = 30
MAX_CONTROL_TTL_SEC = 3600

# Unambiguous alphabet: no 0/O, 1/I/L.
CONTROL_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CONTROL_CODE_LENGTH = 8

_SENSITIVE_QUERY_KEYS = frozenset(
    {"token", "expires_at", "code", "control_code", "vnc_token", "revoke_token"}
)


def mint_view_token() -> str:
    """Per-lease random view token (URL-safe, 256 bits)."""
    return secrets.token_urlsafe(32)


def generate_control_code() -> str:
    """Short one-time control code (uppercase unambiguous alphabet)."""
    return "".join(
        secrets.choice(CONTROL_CODE_ALPHABET) for _ in range(CONTROL_CODE_LENGTH)
    )


def normalize_control_code(code: str) -> str:
    """Uppercase + strip separators; worker applies the same normalization."""
    return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


def hash_control_code(code: str) -> str:
    """SHA-256 hex of the normalized control code (stored / pushed value)."""
    return hashlib.sha256(
        normalize_control_code(code).encode("utf-8")
    ).hexdigest()


def format_utc(value: datetime | None) -> str | None:
    """Wire format: ISO-8601 UTC with trailing Z."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_utc(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def with_query_params(url: str, params: Mapping[str, str]) -> str:
    """Preserve existing query params/fragment; replace matching keys and append."""
    if not url:
        return url
    parsed = urlparse(url)
    pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k not in params
    ]
    pairs.extend((k, str(v)) for k, v in params.items())
    return urlunparse(parsed._replace(query=urlencode(pairs)))


def watch_url_with_token(
    url: str, *, token: str, expires_at: datetime | str | None = None
) -> str:
    """Append ``token`` + absolute ``expires_at`` to a desktop watch URL."""
    params: dict[str, str] = {"token": token}
    expires = format_utc(expires_at) if isinstance(expires_at, datetime) else expires_at
    if expires:
        params["expires_at"] = str(expires)
    return with_query_params(url, params)


def scrub_vnc_url(url: str) -> str:
    """Redact watch auth query values before logging a vnc_url."""
    if not url:
        return url
    parsed = urlparse(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    if not any(k in _SENSITIVE_QUERY_KEYS for k, _ in pairs):
        return url
    scrubbed = [
        (k, "REDACTED" if k in _SENSITIVE_QUERY_KEYS else v) for k, v in pairs
    ]
    return urlunparse(parsed._replace(query=urlencode(scrubbed)))
