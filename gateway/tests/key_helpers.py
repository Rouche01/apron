"""Test helpers for building hashed tenant ``keys`` rows and ``Tenant`` objects."""

from __future__ import annotations

from typing import Any

from tenancy import Tenant, TenantKey, hash_api_key

DEFAULT_CREATED_AT = "2026-01-01T00:00:00Z"


def tenant_key(
    plaintext: str,
    *,
    kind: str = "agent",
    key_id: str | None = None,
    label: str | None = None,
    created_at: str = DEFAULT_CREATED_AT,
    revoked_at: str | None = None,
) -> TenantKey:
    digest = hash_api_key(plaintext)
    return TenantKey(
        id=key_id or f"k_{digest[:12]}",
        hash=digest,
        kind=kind,
        created_at=created_at,
        label=label,
        revoked_at=revoked_at,
    )


def key_entry(
    plaintext: str,
    *,
    kind: str = "agent",
    key_id: str | None = None,
    label: str | None = None,
    created_at: str = DEFAULT_CREATED_AT,
    revoked_at: str | None = None,
) -> dict[str, Any]:
    key = tenant_key(
        plaintext,
        kind=kind,
        key_id=key_id,
        label=label,
        created_at=created_at,
        revoked_at=revoked_at,
    )
    entry: dict[str, Any] = {
        "id": key.id,
        "hash": key.hash,
        "kind": key.kind,
        "created_at": key.created_at,
    }
    if key.label is not None:
        entry["label"] = key.label
    if key.revoked_at is not None:
        entry["revoked_at"] = key.revoked_at
    return entry


def tenant_row(
    tenant_id: str,
    *keys: str | dict[str, Any],
    **fields: Any,
) -> dict[str, Any]:
    entries = [key_entry(k) if isinstance(k, str) else k for k in keys]
    row: dict[str, Any] = {
        "id": tenant_id,
        "keys": entries,
        "seat_ids": fields.pop("seat_ids", []),
    }
    row.update(fields)
    return row


def tenant_with_keys(
    tenant_id: str,
    *keys: str | TenantKey,
    key_kind: str = "agent",
    **fields: Any,
) -> Tenant:
    parsed = tuple(
        tenant_key(k, kind=key_kind) if isinstance(k, str) else k for k in keys
    )
    fields.setdefault("seat_ids", frozenset())
    if not isinstance(fields["seat_ids"], frozenset):
        fields["seat_ids"] = frozenset(fields["seat_ids"])
    return Tenant(id=tenant_id, keys=parsed, **fields)
