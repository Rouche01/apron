"""Gateway auth + abuse rate-limit dependencies.

Reads mutable process state (``runtime.rate_limiter``, ``runtime.tenants``,
``runtime.API_TOKEN``, ``runtime.pool``) at call time so tests and the app see
the same globals.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

import abuse as abuse_mod
import runtime
from abuse import (
    BUCKET_BILLING,
    BUCKET_GENERAL,
    BUCKET_OBSERVE,
    BUCKET_PROVISIONING,
)
from provisioning import (
    provisioning_token_configured,
    provisioning_token_conflict,
    provisioning_token_valid,
)
from tenancy import TenantContext, ops_context, oss_context

_security = HTTPBearer(auto_error=False)


def _client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    if request.client and request.client.host:
        return request.client.host
    return "_"


def _rate_limit_or_429(bucket: str, key: str) -> None:
    limiter = runtime.rate_limiter
    assert limiter is not None
    result = limiter.check(bucket, key)
    if result.allowed:
        return
    headers: dict[str, str] = {}
    if result.retry_after_sec is not None:
        headers["Retry-After"] = str(max(1, int(result.retry_after_sec + 0.999)))
    raise HTTPException(
        status_code=429,
        detail={
            "error": "rate limit exceeded",
            "code": "rate_limited",
            "limit": result.limit,
            "bucket": bucket,
        },
        headers=headers,
    )


def enforce_tenant_not_disabled(tenant_id: str, *, disabled: bool) -> None:
    """Raise 403 ``tenant_disabled`` when a tenant is suspended/killed."""
    if disabled or abuse_mod.is_tenant_denied(tenant_id):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "tenant disabled",
                "code": "tenant_disabled",
                "tenant_id": tenant_id,
            },
        )


def _enforce_billing_ip_limit(request: Request) -> None:
    """Billing top-up route: per-IP limit when tenancy (hosted) is on."""
    if runtime.tenants is None:
        return
    _rate_limit_or_429(BUCKET_BILLING, _client_ip(request))


def _enforce_provisioning_ip_limit(request: Request) -> None:
    """Tenant provisioning route: per-IP limit (also throttles token guessing)."""
    if runtime.tenants is None or runtime.rate_limiter is None:
        return
    _rate_limit_or_429(BUCKET_PROVISIONING, _client_ip(request))


def require_provisioning_token(
    request: Request,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_security)],
) -> None:
    """404 when provisioning/tenancy is unavailable; else validate the token."""
    if runtime.tenants is None or not provisioning_token_configured():
        raise HTTPException(status_code=404, detail="Not Found")
    _enforce_provisioning_ip_limit(request)
    conflict = provisioning_token_conflict(
        runtime.tenants, ops_token=runtime.API_TOKEN
    )
    if conflict is not None:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": conflict,
                "code": "provisioning_misconfigured",
            },
        )
    token = ""
    if creds is not None and creds.scheme.lower() == "bearer":
        token = (creds.credentials or "").strip()
    if not provisioning_token_valid(token):
        raise HTTPException(
            status_code=401, detail="invalid or missing bearer token"
        )


# Server keys (``svc_…``, held by apron-web) are limited to wallet/usage/topup
# and the key-management prefix; every other route is 403 ``key_scope``.
_SERVER_KEY_ALLOWED_EXACT = frozenset(
    {
        ("GET", "/v1/wallet"),
        ("GET", "/v1/usage"),
        ("POST", "/v1/billing/topup"),
    }
)


def _server_key_allowed(method: str, path: str) -> bool:
    if (method.upper(), path) in _SERVER_KEY_ALLOWED_EXACT:
        return True
    return path == "/v1/keys" or path.startswith("/v1/keys/")


def _enforce_server_key_scope(ctx: TenantContext, request: Request) -> None:
    if ctx.key_kind != "server":
        return
    if _server_key_allowed(request.method, request.url.path):
        return
    raise HTTPException(
        status_code=403,
        detail={
            "ok": False,
            "error": "server key not allowed for this route",
            "code": "key_scope",
        },
    )


def require_tenant(
    request: Request,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_security)],
) -> TenantContext:
    """Resolve Bearer → TenantContext (OSS single-token or multi-tenant keys)."""
    token = ""
    if creds is not None and creds.scheme.lower() == "bearer":
        token = (creds.credentials or "").strip()

    if runtime.tenants is not None:
        if runtime.API_TOKEN and token == runtime.API_TOKEN:
            return ops_context()
        if token:
            ctx = runtime.tenants.authenticate_key(token)
            if ctx is not None:
                if ctx.disabled or abuse_mod.is_tenant_denied(ctx.id):
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "error": "tenant disabled",
                            "code": "tenant_disabled",
                            "tenant_id": ctx.id,
                        },
                    )
                # Hosted: per-tenant rate limit (stricter on screenshot/observe/action)
                bucket = (
                    BUCKET_OBSERVE
                    if abuse_mod.observe_path(request.url.path)
                    else BUCKET_GENERAL
                )
                _rate_limit_or_429(bucket, ctx.id or "_")
                _enforce_server_key_scope(ctx, request)
                return ctx
        raise HTTPException(status_code=401, detail="invalid or missing bearer token")

    # OSS: optional single COMPUTER_API_TOKEN
    if not runtime.API_TOKEN:
        return oss_context()
    if token == runtime.API_TOKEN:
        return oss_context()
    raise HTTPException(status_code=401, detail="invalid or missing bearer token")


TenantDep = Annotated[TenantContext, Depends(require_tenant)]
# Backward-compatible alias for any external imports / older patches
AuthDep = TenantDep


def is_privileged_ops(ctx: TenantContext) -> bool:
    """True only for an authenticated operator caller — use for privileged gates.

    ``TenantContext.is_ops`` is **not** an authorization check in OSS mode:
    with tenancy off there is no registry, so ``oss_context()`` is returned for
    every request — including token-less ones when ``COMPUTER_API_TOKEN`` is
    unset. Hosted ops resolves to ``ops_context()`` (id ``"ops"``) from the
    ops token; OSS additionally requires the single token to be configured.
    """
    if runtime.tenants is not None:
        return ctx.is_ops and ctx.id == "ops"
    return ctx.is_ops and bool(runtime.API_TOKEN)


def _require_session_access(ctx: TenantContext, session_id: str) -> None:
    """Cross-tenant session ids look like missing (404)."""
    if ctx.is_ops:
        return
    pool = runtime.pool
    assert pool is not None
    if pool.session_tenant(session_id) != ctx.id:
        raise HTTPException(status_code=404, detail="session not found or expired")


def _require_seat_access(ctx: TenantContext, seat_id: str) -> None:
    if ctx.may_use_seat(seat_id):
        return
    raise HTTPException(status_code=404, detail="seat not found")
