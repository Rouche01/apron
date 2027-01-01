"""Hosted PAYG tenant + API-key provisioning for a server-side provisioner.

Called only by ``POST /v1/admin/tenants`` (Bearer ``PROVISIONING_TOKEN``) so a
server-side signup flow (``apron-web``) can create a shared-pool PAYG tenant
and receive the freshly generated agent (``cwa_``) + server (``svc_``) keys
once. Only the SHA-256 digests are stored in ``tenants.json`` (structured
``keys`` entries); plaintext keys are never logged or persisted.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
from datetime import datetime, timezone

from plans import PLANS
from tenancy import (
    KEY_KIND_AGENT,
    KEY_KIND_SERVER,
    KEY_KINDS,
    Tenant,
    TenantKey,
    TenantRegistry,
    hash_api_key,
)

logger = logging.getLogger("computer.gateway.provisioning")

API_KEY_PREFIX = "cwa_"
SERVER_KEY_PREFIX = "svc_"
API_KEY_RANDOM_BYTES = 32
KEY_ID_PREFIX = "k_"
KEY_ID_LEN = 12
_KEY_ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_KEY_ID_ATTEMPTS = 16
TENANT_ID_PREFIX = "t_"
TENANT_ID_SUFFIX_LEN = 12
_TENANT_ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_TENANT_ID_ATTEMPTS = 16


def generate_api_key(kind: str = KEY_KIND_AGENT) -> str:
    """Generate a fresh tenant API key (``cwa_`` agent / ``svc_`` server)."""
    if kind == KEY_KIND_AGENT:
        prefix = API_KEY_PREFIX
    elif kind == KEY_KIND_SERVER:
        prefix = SERVER_KEY_PREFIX
    else:
        raise ValueError(f"unknown key kind: {kind!r}")
    return prefix + secrets.token_urlsafe(API_KEY_RANDOM_BYTES)


def new_key_id() -> str:
    """Random key id (``k_`` + 12 lowercase alnum); unique across the registry."""
    return KEY_ID_PREFIX + "".join(
        secrets.choice(_KEY_ID_ALPHABET) for _ in range(KEY_ID_LEN)
    )


def utc_now_iso() -> str:
    """Current UTC time as an ISO-8601 timestamp with a ``Z`` suffix."""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def build_tenant_key(
    plaintext: str,
    *,
    kind: str = KEY_KIND_AGENT,
    key_id: str | None = None,
    label: str | None = None,
    created_at: str | None = None,
) -> TenantKey:
    """Build a ``TenantKey`` storing only the SHA-256 hash of ``plaintext``."""
    if kind not in KEY_KINDS:
        raise ValueError(f"unknown key kind: {kind!r}")
    if not plaintext:
        raise ValueError("plaintext key is required")
    return TenantKey(
        id=key_id or new_key_id(),
        hash=hash_api_key(plaintext),
        kind=kind,
        created_at=created_at or utc_now_iso(),
        label=label,
    )


def provisioning_token_configured() -> bool:
    """True when ``PROVISIONING_TOKEN`` is set and non-empty (read per call)."""
    return bool(os.environ.get("PROVISIONING_TOKEN", "").strip())


def provisioning_token_valid(token: str) -> bool:
    """Constant-time check of a caller-supplied token against ``PROVISIONING_TOKEN``."""
    expected = os.environ.get("PROVISIONING_TOKEN", "").strip()
    if not expected or not token:
        return False
    return hmac.compare_digest(
        token.encode("utf-8"), expected.encode("utf-8")
    )


def provisioning_token_conflict(
    registry: TenantRegistry | None,
    *,
    ops_token: str | None = None,
) -> str | None:
    """Return a reason when ``PROVISIONING_TOKEN`` reuses another secret.

    Fail closed: the provisioner token must be distinct from the ops token and
    from every tenant API key hash (active or revoked).
    """
    expected = os.environ.get("PROVISIONING_TOKEN", "").strip()
    if not expected:
        return None
    ops = (
        ops_token
        if ops_token is not None
        else os.environ.get("COMPUTER_API_TOKEN", "")
    ).strip()
    if ops and hmac.compare_digest(
        expected.encode("utf-8"), ops.encode("utf-8")
    ):
        return "PROVISIONING_TOKEN must not equal COMPUTER_API_TOKEN"
    if registry is not None:
        digest = hash_api_key(expected)
        if any(
            key.hash == digest
            for tenant in registry.iter_tenants()
            for key in tenant.keys
        ):
            return "PROVISIONING_TOKEN must not match a tenant API key"
    return None


def _new_tenant_id(registry: TenantRegistry) -> str:
    for _ in range(_TENANT_ID_ATTEMPTS):
        suffix = "".join(
            secrets.choice(_TENANT_ID_ALPHABET)
            for _ in range(TENANT_ID_SUFFIX_LEN)
        )
        tid = TENANT_ID_PREFIX + suffix
        if registry.get(tid) is None:
            return tid
    raise RuntimeError("could not allocate a unique tenant id")


def _new_key_id(existing: set[str]) -> str:
    for _ in range(_KEY_ID_ATTEMPTS):
        kid = new_key_id()
        if kid not in existing:
            return kid
    raise RuntimeError("could not allocate a unique key id")


def _validate_limit(
    name: str, value: int | None, *, minimum: int
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _normalize_plan(plan: str | None) -> str | None:
    if plan is None:
        return None
    candidate = str(plan).strip().lower()
    if not candidate:
        return None
    if candidate not in PLANS:
        raise ValueError(f"unknown plan: {plan!r}")
    return candidate


def get_managed_tenant(
    registry: TenantRegistry, tenant_id: str
) -> Tenant | None:
    """Return a provisioner-managed shared-pool tenant, else ``None``.

    Provisioner-scoped routes (``/v1/admin/tenants/{id}/…``) act only on
    tenants created by ``create_payg_tenant``: ``shared_pool: true`` **and**
    ``managed_by == "provisioner"``. Manually added shared-pool rows and
    unknown ids alike return ``None``.
    """
    tenant = registry.get(tenant_id)
    if (
        tenant is None
        or not tenant.shared_pool
        or tenant.managed_by != "provisioner"
    ):
        return None
    return tenant


def create_payg_tenant(
    registry: TenantRegistry,
    *,
    email: str | None = None,
    plan: str | None = None,
    max_concurrent_leases: int | None = None,
    max_lease_ttl_sec: int | None = None,
    parked_ttl_sec: int | None = None,
    max_recording_bytes: int | None = None,
) -> tuple[Tenant, str, str]:
    """Create a shared-pool PAYG tenant; return ``(tenant, api_key, server_key)``.

    Generates an agent key (``cwa_…``) and a server key (``svc_…``), returning
    both plaintext keys once. Only their SHA-256 digests are persisted as
    structured ``keys`` entries; ``managed_by`` marks the tenant as provisioned.
    """
    plan_id = _normalize_plan(plan)
    max_conc = _validate_limit(
        "max_concurrent_leases", max_concurrent_leases, minimum=1
    )
    max_ttl = _validate_limit("max_lease_ttl_sec", max_lease_ttl_sec, minimum=30)
    parked = _validate_limit("parked_ttl_sec", parked_ttl_sec, minimum=30)
    max_rec = _validate_limit(
        "max_recording_bytes", max_recording_bytes, minimum=1
    )
    email_clean = (email or "").strip() or None

    api_key = generate_api_key(KEY_KIND_AGENT)
    server_key = generate_api_key(KEY_KIND_SERVER)
    existing_ids = {k.id for t in registry.iter_tenants() for k in t.keys}
    agent_id = _new_key_id(existing_ids)
    existing_ids.add(agent_id)
    server_id = _new_key_id(existing_ids)
    agent_key = build_tenant_key(api_key, kind=KEY_KIND_AGENT, key_id=agent_id)
    server_key_record = build_tenant_key(
        server_key, kind=KEY_KIND_SERVER, key_id=server_id
    )
    tenant = registry.upsert_tenant(
        Tenant(
            id=_new_tenant_id(registry),
            seat_ids=frozenset(),
            keys=(agent_key, server_key_record),
            max_concurrent_leases=max_conc,
            max_lease_ttl_sec=max_ttl,
            parked_ttl_sec=parked,
            max_recording_bytes=max_rec,
            email=email_clean,
            plan=plan_id,
            shared_pool=True,
            managed_by="provisioner",
        )
    )
    key_summary = ",".join(
        f"{key.kind}:{key.id}:{key.hash[:8]}"
        for key in sorted(tenant.keys, key=lambda k: (k.kind, k.id))
    )
    logger.info(
        "provisioning audit action=create tenant=%s plan=%s keys=%s path=%s",
        tenant.id,
        tenant.plan or "-",
        key_summary,
        registry.path,
    )
    return tenant, api_key, server_key
