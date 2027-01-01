"""Hosted PAYG tenant + API-key provisioning for a server-side provisioner.

Called only by ``POST /v1/admin/tenants`` (Bearer ``PROVISIONING_TOKEN``) so a
server-side signup flow (``apron-web``) can create a shared-pool PAYG tenant
and receive the freshly generated API key once. Only the SHA-256 digest is
stored in ``tenants.json`` (``api_key_hashes``); the plaintext key is never
logged or persisted.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets

from plans import PLANS
from tenancy import Tenant, TenantRegistry, hash_api_key

logger = logging.getLogger("computer.gateway.provisioning")

API_KEY_PREFIX = "cwa_"
API_KEY_RANDOM_BYTES = 32
TENANT_ID_PREFIX = "t_"
TENANT_ID_SUFFIX_LEN = 12
_TENANT_ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_TENANT_ID_ATTEMPTS = 16


def generate_api_key() -> str:
    """Generate a fresh customer API key (``cwa_`` + 32 random bytes, urlsafe)."""
    return API_KEY_PREFIX + secrets.token_urlsafe(API_KEY_RANDOM_BYTES)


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
    from every tenant API key (plaintext or hashed).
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
    if registry is not None and registry.authenticate_key(expected) is not None:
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


def create_payg_tenant(
    registry: TenantRegistry,
    *,
    email: str | None = None,
    plan: str | None = None,
    max_concurrent_leases: int | None = None,
    max_lease_ttl_sec: int | None = None,
    parked_ttl_sec: int | None = None,
    max_recording_bytes: int | None = None,
) -> tuple[Tenant, str]:
    """Create a shared-pool PAYG tenant; return ``(tenant, plaintext_api_key)``.

    The key is generated here, returned once, and persisted only as its
    SHA-256 digest in ``api_key_hashes``.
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

    api_key = generate_api_key()
    digest = hash_api_key(api_key)
    tenant = registry.upsert_tenant(
        Tenant(
            id=_new_tenant_id(registry),
            api_keys=frozenset(),
            seat_ids=frozenset(),
            api_key_hashes=frozenset({digest}),
            max_concurrent_leases=max_conc,
            max_lease_ttl_sec=max_ttl,
            parked_ttl_sec=parked,
            max_recording_bytes=max_rec,
            email=email_clean,
            plan=plan_id,
            shared_pool=True,
        )
    )
    logger.info(
        "provisioning audit action=create tenant=%s plan=%s "
        "key_fingerprint=%s path=%s",
        tenant.id,
        tenant.plan or "-",
        digest[:8],
        registry.path,
    )
    return tenant, api_key
