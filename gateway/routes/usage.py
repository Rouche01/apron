"""Usage metering + system-info endpoints (``GET /v1/usage``, ``/v1/system-info``)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

import runtime
from auth import TenantDep
from system_info import get_system_info
from usage import MeterRules, build_usage_report

router = APIRouter()


def _parse_usage_bound(value: str | None, name: str) -> datetime | None:
    """Parse an optional ISO-8601 query bound; 400 on malformed input."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as e:
        raise HTTPException(
            status_code=400, detail=f"invalid '{name}' timestamp: {value!r}"
        ) from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@router.get("/v1/system-info", tags=["ops"])
def system_info(ctx: TenantDep):
    """Read-only effective gateway configuration (ops-only; secrets masked)."""
    if not ctx.is_ops:
        raise HTTPException(
            status_code=403,
            detail={
                "ok": False,
                "error": "ops token required",
                "code": "ops_required",
            },
        )
    return get_system_info(
        api_token=runtime.API_TOKEN,
        workspace_store=runtime.workspaces,
        recording_store=runtime.recordings,
        rate_limiter=runtime.rate_limiter,
        pool=runtime.pool,
    )


@router.get("/v1/usage", tags=["usage"])
def get_usage(
    ctx: TenantDep,
    from_: Annotated[
        str | None,
        Query(
            alias="from",
            description="Window start (ISO-8601; default: earliest ledger event)",
        ),
    ] = None,
    to: Annotated[
        str | None,
        Query(description="Window end (ISO-8601; default: now)"),
    ] = None,
    tenant_id: Annotated[
        str | None,
        Query(description="Tenant filter (ops only; tenants always see themselves)"),
    ] = None,
):
    """Metered seat-seconds + storage for a tenant over [from, to].

    Same auth path as recordings: ops sees all tenants (optional tenant_id
    filter), a tenant key sees only itself and cross-tenant asks are 404.
    """
    requested = (tenant_id or "").strip() or None
    if ctx.is_ops:
        target = requested
    else:
        if requested is not None and requested != ctx.id:
            raise HTTPException(status_code=404, detail="usage not found")
        target = ctx.id

    from_dt = _parse_usage_bound(from_, "from")
    to_dt = _parse_usage_bound(to, "to")
    if to_dt is None:
        to_dt = datetime.now(timezone.utc)
    events = runtime.usage_ledger.load() if runtime.usage_ledger is not None else []
    if from_dt is None:
        from_dt = min((e.ts for e in events), default=to_dt)
    if from_dt > to_dt:
        raise HTTPException(status_code=400, detail="'from' must be <= 'to'")
    return build_usage_report(
        events,
        tenant_id=target,
        from_dt=from_dt,
        to_dt=to_dt,
        rules=MeterRules.from_env(),
    )
