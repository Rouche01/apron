"""Curated, read-only gateway system/settings descriptor + builder.

Backs ``GET /v1/system-info`` (ops-only; see docs/v1.md). This module never
iterates ``os.environ`` — only the fixed allowlist of settings in
``system_info_groups.py`` is read — and never logs or returns secret values.

Entry shapes (every entry has key, label, value_kind, source, restart_required,
description):
- value:      ``{"value_kind": "value", "value": <typed>, "default": <typed>}``
              optional ``unit``; string entries also carry ``configured`` (true
              when the effective value is non-empty).
- secret:     ``{"value_kind": "secret", "secret": true, "configured": bool,
              "value": null}`` — no raw value, suffix, length, hash, or default.
- configured: ``{"value_kind": "configured", "configured": bool, "value": null}``
              for mount paths, identifiers, and internal infra URLs where only
              "is it set" is disclosed.

``source`` is ``"env"`` when the backing env var is present and non-empty, else
``"default"``. ``restart_required`` is false only for values read per request
or per operation; everything else is captured at gateway startup. Effective
runtime values are used where cheap (API token configured state, workspace /
recording store attributes, rate limiter config, pool burst limits) while
``source`` still follows env presence; other startup entries report the current
env value that the gateway reads at boot.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from system_info_groups import GROUP_BUILDERS as GROUP_BUILDERS
from system_info_groups import EffectiveConfig as EffectiveConfig

SERVICE_NAME = "apron-gateway"


def _utcnow_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


_NOTES = [
    "Worker-side settings (VNC_VIEWONLY, UTILITY_TOOLS, etc.) are configured in worker env / Compose and are not visible to the gateway.",
    "SEAT_BURST_KUBE_SERVER_HOST is applied by the gateway entrypoint script before startup and is not visible at runtime.",
    "Most gateway configuration is captured at startup; changing it requires restarting the gateway. Entries with restart_required=false are read per request or per operation.",
    "Some startup entries show the effective runtime value (token configured state, workspace/recording stores, rate limits, burst limits); others show the env value the gateway reads at startup.",
    "Hosted tenancy: /v1/system-info requires an ops token from COMPUTER_API_TOKEN; tenant keys are rejected with 403.",
    "Secrets are never returned — only whether they are configured.",
]


def get_system_info(
    *,
    api_token: str | None = None,
    workspace_store: Any | None = None,
    recording_store: Any | None = None,
    rate_limiter: Any | None = None,
    pool: Any | None = None,
) -> dict[str, Any]:
    """Build the curated, read-only system info response for the ops endpoint."""
    cfg = EffectiveConfig(
        api_token=api_token,
        workspace_store=workspace_store,
        recording_store=recording_store,
        rate_limiter=rate_limiter,
        pool=pool,
    )
    groups = [
        {"id": group_id, "label": label, "settings": build(cfg)}
        for group_id, label, build in GROUP_BUILDERS
    ]
    return {
        "ok": True,
        "service": SERVICE_NAME,
        "generated_at": _utcnow_iso(),
        "groups": groups,
        "notes": list(_NOTES),
    }
