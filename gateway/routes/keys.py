"""Tenant key management endpoints.

Tenant-scoped routes (``/v1/keys*``) require the caller's own server key
(``svc_…``) and can only manage agent keys — server keys are provisioner
managed. Provisioner-scoped routes (``/v1/admin/tenants/{tenant_id}/keys*``)
use ``PROVISIONING_TOKEN``, act only on provisioner-managed shared-pool
tenants, and may manage either key kind (server-key recovery).

Responses carry key metadata only (``id``, ``kind``, ``label``,
``created_at``, ``revoked_at``) except issue/rotate, which return the
plaintext key once with ``Cache-Control: no-store``. Unknown, cross-tenant,
and already-revoked key ids all return 404.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Response
from pydantic import BaseModel, Field

import runtime
from auth import (
    TenantDep,
    enforce_tenant_not_disabled,
    require_provisioning_token,
)
from key_management import (
    KEY_ACTOR_PROVISIONING,
    KEY_ACTOR_SVC,
    issue_key,
    key_metadata,
    list_keys,
    revoke_key,
    rotate_key,
)
from provisioning import get_managed_tenant
from tenancy import Tenant, TenantContext

router = APIRouter()


class IssueKeyBody(BaseModel):
    kind: Literal["agent", "server"] = Field(
        default="agent",
        description=(
            "Key kind to issue; svc_ callers may only issue 'agent'"
        ),
    )
    label: str | None = Field(default=None, max_length=128)


def _require_server_key_tenant(ctx: TenantContext) -> Tenant:
    """Resolve the calling tenant, requiring its own active server key."""
    reg = runtime.tenants
    if reg is None:
        raise HTTPException(
            status_code=404,
            detail={
                "ok": False,
                "error": "tenancy required for keys",
                "code": "tenancy_required",
            },
        )
    if ctx.is_ops or ctx.key_kind != "server" or not ctx.id:
        raise HTTPException(
            status_code=403,
            detail={
                "ok": False,
                "error": "server key required for key management",
                "code": "key_scope",
            },
        )
    tenant = reg.get(ctx.id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="tenant not found")
    return tenant


def _forbid_svc_server_key(tenant: Tenant, key_id: str) -> None:
    """svc keys may not revoke or rotate any server key (including their own)."""
    key = next((entry for entry in tenant.keys if entry.id == key_id), None)
    if key is not None and key.kind == "server":
        raise HTTPException(
            status_code=403,
            detail={
                "ok": False,
                "error": "server keys can only be managed by the provisioner",
                "code": "key_scope",
            },
        )


def _require_managed_tenant(tenant_id: str) -> Tenant:
    reg = runtime.tenants
    if reg is None:
        raise HTTPException(status_code=404, detail="Not Found")
    tenant = get_managed_tenant(reg, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return tenant


# --- Tenant-scoped key management (svc_ server key) ------------------------


@router.get("/v1/keys", tags=["keys"])
def list_keys_endpoint(ctx: TenantDep) -> dict[str, Any]:
    """List metadata for the calling tenant's keys (active and revoked)."""
    tenant = _require_server_key_tenant(ctx)
    return {"tenant_id": tenant.id, "keys": list_keys(tenant)}


@router.post("/v1/keys", tags=["keys"], status_code=201)
def issue_key_endpoint(
    ctx: TenantDep,
    response: Response,
    body: Annotated[IssueKeyBody | None, Body()] = None,
) -> dict[str, Any]:
    """Issue a new agent key for the calling tenant (plaintext shown once)."""
    tenant = _require_server_key_tenant(ctx)
    body = body or IssueKeyBody()
    if body.kind == "server":
        raise HTTPException(
            status_code=403,
            detail={
                "ok": False,
                "error": "server keys must be issued by the provisioner",
                "code": "key_scope",
            },
        )
    enforce_tenant_not_disabled(tenant.id, disabled=tenant.disabled)
    reg = runtime.tenants
    assert reg is not None
    try:
        updated, key, plaintext = issue_key(
            reg,
            tenant.id,
            kind=body.kind,
            label=body.label,
            actor=KEY_ACTOR_SVC,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail="tenant not found") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    response.headers["Cache-Control"] = "no-store"
    return {
        "tenant_id": updated.id,
        "key": key_metadata(key),
        "api_key": plaintext,
    }


@router.delete("/v1/keys/{key_id}", tags=["keys"])
def revoke_key_endpoint(key_id: str, ctx: TenantDep) -> dict[str, Any]:
    """Soft-revoke one of the calling tenant's agent keys."""
    tenant = _require_server_key_tenant(ctx)
    _forbid_svc_server_key(tenant, key_id)
    enforce_tenant_not_disabled(tenant.id, disabled=tenant.disabled)
    reg = runtime.tenants
    assert reg is not None
    try:
        updated, key = revoke_key(
            reg, tenant.id, key_id=key_id, actor=KEY_ACTOR_SVC
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail="key not found") from e
    return {"tenant_id": updated.id, "key": key_metadata(key)}


@router.post("/v1/keys/{key_id}/rotate", tags=["keys"])
def rotate_key_endpoint(
    key_id: str, ctx: TenantDep, response: Response
) -> dict[str, Any]:
    """Rotate one of the calling tenant's agent keys (new plaintext once)."""
    tenant = _require_server_key_tenant(ctx)
    _forbid_svc_server_key(tenant, key_id)
    enforce_tenant_not_disabled(tenant.id, disabled=tenant.disabled)
    reg = runtime.tenants
    assert reg is not None
    try:
        updated, new_key, old_key, plaintext = rotate_key(
            reg, tenant.id, key_id=key_id, actor=KEY_ACTOR_SVC
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail="key not found") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    response.headers["Cache-Control"] = "no-store"
    return {
        "tenant_id": updated.id,
        "key": key_metadata(new_key),
        "replaced_key_id": old_key.id,
        "api_key": plaintext,
    }


# --- Provisioner-scoped key management (PROVISIONING_TOKEN) ----------------


@router.get("/v1/admin/tenants/{tenant_id}/keys", tags=["provisioning"])
def admin_list_keys_endpoint(
    tenant_id: str,
    _auth: Annotated[None, Depends(require_provisioning_token)],
) -> dict[str, Any]:
    """List key metadata for a provisioned shared-pool tenant (even disabled)."""
    tenant = _require_managed_tenant(tenant_id)
    return {"tenant_id": tenant.id, "keys": list_keys(tenant)}


@router.post(
    "/v1/admin/tenants/{tenant_id}/keys",
    tags=["provisioning"],
    status_code=201,
)
def admin_issue_key_endpoint(
    tenant_id: str,
    _auth: Annotated[None, Depends(require_provisioning_token)],
    response: Response,
    body: Annotated[IssueKeyBody | None, Body()] = None,
) -> dict[str, Any]:
    """Issue an agent or server key for a provisioned tenant (shown once)."""
    tenant = _require_managed_tenant(tenant_id)
    enforce_tenant_not_disabled(tenant.id, disabled=tenant.disabled)
    body = body or IssueKeyBody()
    reg = runtime.tenants
    assert reg is not None
    try:
        updated, key, plaintext = issue_key(
            reg,
            tenant.id,
            kind=body.kind,
            label=body.label,
            actor=KEY_ACTOR_PROVISIONING,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail="Not Found") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    response.headers["Cache-Control"] = "no-store"
    return {
        "tenant_id": updated.id,
        "key": key_metadata(key),
        "api_key": plaintext,
    }


@router.delete("/v1/admin/tenants/{tenant_id}/keys/{key_id}", tags=["provisioning"])
def admin_revoke_key_endpoint(
    tenant_id: str,
    key_id: str,
    _auth: Annotated[None, Depends(require_provisioning_token)],
) -> dict[str, Any]:
    """Soft-revoke any active key of a provisioned tenant (incl. server)."""
    tenant = _require_managed_tenant(tenant_id)
    enforce_tenant_not_disabled(tenant.id, disabled=tenant.disabled)
    reg = runtime.tenants
    assert reg is not None
    try:
        updated, key = revoke_key(
            reg, tenant.id, key_id=key_id, actor=KEY_ACTOR_PROVISIONING
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail="key not found") from e
    return {"tenant_id": updated.id, "key": key_metadata(key)}


@router.post(
    "/v1/admin/tenants/{tenant_id}/keys/{key_id}/rotate",
    tags=["provisioning"],
)
def admin_rotate_key_endpoint(
    tenant_id: str,
    key_id: str,
    _auth: Annotated[None, Depends(require_provisioning_token)],
    response: Response,
) -> dict[str, Any]:
    """Rotate any active key of a provisioned tenant (agent or server)."""
    tenant = _require_managed_tenant(tenant_id)
    enforce_tenant_not_disabled(tenant.id, disabled=tenant.disabled)
    reg = runtime.tenants
    assert reg is not None
    try:
        updated, new_key, old_key, plaintext = rotate_key(
            reg, tenant.id, key_id=key_id, actor=KEY_ACTOR_PROVISIONING
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail="key not found") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    response.headers["Cache-Control"] = "no-store"
    return {
        "tenant_id": updated.id,
        "key": key_metadata(new_key),
        "replaced_key_id": old_key.id,
        "api_key": plaintext,
    }
