"""Per-seat worker control token helpers (gateway side).

Spawned seats (k3s lease-burst + warm-floor pods) get a distinct random
control token minted at spawn. The Job template injects it as
``APRON_SEAT_TOKEN``; the worker rejects internal routes without a matching
``X-Apron-Seat-Token`` header. Static inventory seats carry no token (header
omitted -> worker auth disabled, backwards compatible).

The token is destroyed with the single-use pod (no rotation machinery). It is
a cross-seat boundary, not an intra-seat secret: tenant code inside the pod can
read it. Never log it.
"""

from __future__ import annotations

import secrets

SEAT_TOKEN_ENV = "APRON_SEAT_TOKEN"
SEAT_TOKEN_HEADER = "X-Apron-Seat-Token"


def mint_seat_token() -> str:
    """Per-spawn random control token (URL-safe, 256 bits)."""
    return secrets.token_urlsafe(32)


def seat_token_headers(token: str | None) -> dict[str, str]:
    """Outbound worker header map; empty when the seat has no token."""
    if not token:
        return {}
    return {SEAT_TOKEN_HEADER: token}


def scrub_seat_token(text: str, token: str | None) -> str:
    """Replace a token literal before anything reaches a log line."""
    if not token:
        return text
    return str(text).replace(token, "REDACTED")
