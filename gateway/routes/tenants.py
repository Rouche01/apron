"""Server-side tenant provisioning endpoint (``POST /v1/admin/tenants``).

Bearer ``PROVISIONING_TOKEN`` only — never the ops token or a tenant API key,
and never mapped to an ops context. Creates a shared-pool PAYG tenant and
returns its freshly generated API key once (only the SHA-256 digest is
persisted). Returns 404 when ``PROVISIONING_TOKEN`` is unset or tenancy is off
(OSS mode), so the route is indistinguishable from a missing path there.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

import runtime
from auth import _enforce_provisioning_ip_limit
from provisioning import (
    create_payg_tenant,
    provisioning_token_configured,
    provisioning_token_conflict,
    provisioning_token_valid,
)

router = APIRouter()

_security = HTTPBearer(auto_error=False)


class CreateTenantBody(BaseModel):
    email: str | None = Field(default=None, max_length=320)
    plan: str | None = Field(default=None, max_length=64)
    max_concurrent_leases: int | None = Field(default=None, strict=True, ge=1)
    max_lease_ttl_sec: int | None = Field(default=None, strict=True, ge=30)
    parked_ttl_sec: int | None = Field(default=None, strict=True, ge=30)
    max_recording_bytes: int | None = Field(default=None, strict=True, ge=1)


def _require_provisioning_token(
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


@router.post("/v1/admin/tenants", tags=["provisioning"], status_code=201)
def create_tenant_endpoint(
    _auth: Annotated[None, Depends(_require_provisioning_token)],
    response: Response,
    body: Annotated[CreateTenantBody | None, Body()] = None,
) -> dict[str, Any]:
    """Create a shared-pool PAYG tenant; return its API key once."""
    body = body or CreateTenantBody()
    reg = runtime.tenants
    if reg is None:
        raise HTTPException(status_code=404, detail="Not Found")
    if reg.path is None:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": "tenant registry is not writable",
                "code": "provisioning_unavailable",
            },
        )
    try:
        tenant, api_key = create_payg_tenant(
            reg,
            email=body.email,
            plan=body.plan,
            max_concurrent_leases=body.max_concurrent_leases,
            max_lease_ttl_sec=body.max_lease_ttl_sec,
            parked_ttl_sec=body.parked_ttl_sec,
            max_recording_bytes=body.max_recording_bytes,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    response.headers["Cache-Control"] = "no-store"
    return {
        "tenant_id": tenant.id,
        "api_key": api_key,
        "tenant": {
            "id": tenant.id,
            "email": tenant.email,
            "plan": tenant.plan,
            "shared_pool": tenant.shared_pool,
            "seat_ids": sorted(tenant.seat_ids),
            "max_concurrent_leases": tenant.max_concurrent_leases,
            "max_lease_ttl_sec": tenant.max_lease_ttl_sec,
            "parked_ttl_sec": tenant.parked_ttl_sec,
            "max_recording_bytes": tenant.max_recording_bytes,
        },
    }
