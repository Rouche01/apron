"""Hosted plan catalog: tenant defaults only.

Plans are not commercial products or Stripe prices. They exist so an
ops-created tenant row can set ``plan`` and inherit defaults for fields it
omits (concurrency cap, parked-idle TTL). Billing lives in :mod:`billing`;
tenancy resolves defaults through this leaf module.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PlanSpec:
    id: str
    max_concurrent_leases: int
    # Optional plan-default parked-idle TTL (seconds); None = inherit global
    # PARKED_TTL_SEC.
    parked_ttl_sec: int | None = None


PLANS: dict[str, PlanSpec] = {
    "starter": PlanSpec(id="starter", max_concurrent_leases=1),
    "pro": PlanSpec(id="pro", max_concurrent_leases=2),
}


def get_plan(plan_id: str) -> PlanSpec:
    key = (plan_id or "").strip().lower()
    spec = PLANS.get(key)
    if spec is None:
        raise ValueError(f"unknown plan: {plan_id!r}")
    return spec
