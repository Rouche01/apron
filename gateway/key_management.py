"""Tenant key management: list, issue, soft-revoke, and rotate hashed keys.

All mutations run through ``TenantRegistry.mutate_tenant`` (flock + re-read +
persist-before-memory) and store only SHA-256 hashes via ``build_tenant_key``.
Plaintext keys are returned once to the caller; audit lines carry the actor,
tenant id, key id, kind, and hash fingerprint (first 8 hex chars) — never the
plaintext or the full hash.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from provisioning import (
    build_tenant_key,
    generate_api_key,
    new_key_id,
    utc_now_iso,
)
from tenancy import KEY_KIND_AGENT, KEY_KINDS, Tenant, TenantKey, TenantRegistry

logger = logging.getLogger("computer.gateway.keys")

KEY_ACTOR_SVC = "svc"
KEY_ACTOR_PROVISIONING = "provisioning"
_KEY_ID_ATTEMPTS = 16


def key_fingerprint(key: TenantKey) -> str:
    """First 8 hex chars of the stored SHA-256 hash (audit-safe)."""
    return key.hash[:8]


def key_metadata(key: TenantKey) -> dict[str, Any]:
    """Public key metadata; never includes the hash or any plaintext key."""
    return {
        "id": key.id,
        "kind": key.kind,
        "label": key.label,
        "created_at": key.created_at,
        "revoked_at": key.revoked_at,
    }


_EPOCH_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _created_sort_key(key: TenantKey) -> tuple[datetime, str]:
    """Order by parsed UTC timestamp (handles offsets/fractions), then id."""
    text = key.created_at
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        dt = _EPOCH_UTC
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt.astimezone(timezone.utc), key.id)


def list_keys(tenant: Tenant) -> list[dict[str, Any]]:
    """All tenant keys (active and revoked), metadata only, oldest first."""
    return [
        key_metadata(key)
        for key in sorted(tenant.keys, key=_created_sort_key)
    ]


def _existing_key_ids(registry: TenantRegistry) -> set[str]:
    return {key.id for tenant in registry.iter_tenants() for key in tenant.keys}


def _allocate_key_id(registry: TenantRegistry) -> str:
    used = _existing_key_ids(registry)
    for _ in range(_KEY_ID_ATTEMPTS):
        candidate = new_key_id()
        if candidate not in used:
            return candidate
    raise RuntimeError("could not allocate a unique key id")


def _normalize_label(label: str | None) -> str | None:
    if label is None:
        return None
    return label.strip() or None


def issue_key(
    registry: TenantRegistry,
    tenant_id: str,
    *,
    kind: str = KEY_KIND_AGENT,
    label: str | None = None,
    actor: str,
) -> tuple[Tenant, TenantKey, str]:
    """Append a new hashed key; return ``(tenant, key record, plaintext)``.

    Raises ``KeyError`` when the tenant does not exist and ``ValueError`` for
    an unknown key kind.
    """
    if kind not in KEY_KINDS:
        raise ValueError(f"unknown key kind: {kind!r}")
    plaintext = generate_api_key(kind)
    key_id = _allocate_key_id(registry)
    record = build_tenant_key(
        plaintext,
        kind=kind,
        key_id=key_id,
        label=_normalize_label(label),
    )

    def _add(tenant: Tenant) -> Tenant:
        if any(key.id == record.id for key in tenant.keys):
            raise ValueError(f"duplicate key id {record.id!r}")
        return replace(tenant, keys=tenant.keys + (record,))

    updated = registry.mutate_tenant(tenant_id, _add)
    issued = next(key for key in updated.keys if key.id == record.id)
    logger.info(
        "keys audit action=key_issue actor=%s tenant=%s key=%s kind=%s fp=%s",
        actor,
        tenant_id,
        issued.id,
        issued.kind,
        key_fingerprint(issued),
    )
    return updated, issued, plaintext


def revoke_key(
    registry: TenantRegistry,
    tenant_id: str,
    *,
    key_id: str,
    actor: str,
) -> tuple[Tenant, TenantKey]:
    """Soft-revoke an active key (keep the entry for audit).

    Unknown, cross-tenant, and already-revoked key ids all raise ``KeyError``
    so routes can answer 404 without leaking existence.
    """
    revoked: TenantKey | None = None

    def _revoke(tenant: Tenant) -> Tenant:
        nonlocal revoked
        target = next((key for key in tenant.keys if key.id == key_id), None)
        if target is None or target.revoked_at is not None:
            raise KeyError(f"key {key_id!r} not found")
        revoked = replace(target, revoked_at=utc_now_iso())
        return replace(
            tenant,
            keys=tuple(revoked if key.id == key_id else key for key in tenant.keys),
        )

    updated = registry.mutate_tenant(tenant_id, _revoke)
    assert revoked is not None
    logger.info(
        "keys audit action=key_revoke actor=%s tenant=%s key=%s kind=%s fp=%s",
        actor,
        tenant_id,
        revoked.id,
        revoked.kind,
        key_fingerprint(revoked),
    )
    return updated, revoked


def rotate_key(
    registry: TenantRegistry,
    tenant_id: str,
    *,
    key_id: str,
    actor: str,
) -> tuple[Tenant, TenantKey, TenantKey, str]:
    """Atomically revoke an active key and issue a same-kind/label replacement.

    Returns ``(tenant, new_key, old_key, new_plaintext)``; the plaintext is
    returned once and only its hash is stored. Unknown, cross-tenant, and
    revoked key ids raise ``KeyError``.
    """
    new_id = _allocate_key_id(registry)
    plaintext: str | None = None
    old_key: TenantKey | None = None
    new_key: TenantKey | None = None

    def _rotate(tenant: Tenant) -> Tenant:
        nonlocal plaintext, old_key, new_key
        found = next((key for key in tenant.keys if key.id == key_id), None)
        if found is None or found.revoked_at is not None:
            raise KeyError(f"key {key_id!r} not found")
        generated = generate_api_key(found.kind)
        replacement = build_tenant_key(
            generated,
            kind=found.kind,
            key_id=new_id,
            label=found.label,
        )
        revoked = replace(found, revoked_at=utc_now_iso())
        plaintext = generated
        old_key = revoked
        new_key = replacement
        keys = tuple(
            revoked if key.id == key_id else key for key in tenant.keys
        ) + (replacement,)
        return replace(tenant, keys=keys)

    updated = registry.mutate_tenant(tenant_id, _rotate)
    assert (
        plaintext is not None and old_key is not None and new_key is not None
    )
    logger.info(
        "keys audit action=key_rotate actor=%s tenant=%s old_key=%s "
        "new_key=%s kind=%s old_fp=%s new_fp=%s",
        actor,
        tenant_id,
        old_key.id,
        new_key.id,
        new_key.kind,
        key_fingerprint(old_key),
        key_fingerprint(new_key),
    )
    return updated, new_key, old_key, plaintext
