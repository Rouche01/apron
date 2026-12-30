"""Curated, read-only gateway system/settings descriptor + builder.

Backs ``GET /v1/system-info`` (ops-only; see docs/v1.md). This module never
iterates ``os.environ`` — only the fixed allowlist of settings below is read —
and never logs or returns secret values.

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

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, cast

import abuse as abuse_mod
import billing as billing_mod
import recording as recording_mod
import usage as usage_mod
import wallet_rating as wallet_rating_mod
import workspace as workspace_mod
from providers.phone_harness import DEFAULT_API_BASE as PHONE_HARNESS_DEFAULT_API_BASE

SERVICE_NAME = "apron-gateway"

_TRUE_VALUES = {"1", "true", "yes", "on"}
# inventory.load_workers() accepts these exact lowercase values only.
_REQUIRE_INVENTORY_TRUE = {"1", "true", "yes"}
_ADMIN_UI_OFF = {"0", "false", "off"}


@dataclass(frozen=True)
class EffectiveConfig:
    """Effective runtime objects passed in by app.py (keeps this module import-safe)."""

    api_token: str | None = None
    workspace_store: Any | None = None
    recording_store: Any | None = None
    rate_limiter: Any | None = None
    pool: Any | None = None


def _utcnow_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _env_raw(name: str) -> str:
    return os.environ.get(name, "").strip()


def _env_has(name: str) -> bool:
    return bool(_env_raw(name))


def _env_source(name: str) -> str:
    return "env" if _env_has(name) else "default"


def _env_str(name: str, default: str | None) -> str | None:
    raw = _env_raw(name)
    return raw if raw else default


def _env_int(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    raw = _env_raw(name)
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _env_number(
    name: str, default: float, *, minimum: float | None = None
) -> int | float:
    raw = _env_raw(name)
    try:
        value = float(raw) if raw else float(default)
    except ValueError:
        value = float(default)
    if minimum is not None:
        value = max(float(minimum), value)
    return int(value) if value.is_integer() else value


def _plain_number(value: Any) -> int | float:
    """Render a module-constant default as int/float (int when integral)."""
    number = float(value)
    return int(number) if number.is_integer() else number


def _effective_int(
    obj: Any | None,
    attr: str,
    env_name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if obj is not None:
        try:
            raw_value = getattr(obj, attr)
        except Exception:
            raw_value = None
        if raw_value is not None:
            try:
                value = int(raw_value)
            except (TypeError, ValueError):
                value = None
            if value is not None:
                if minimum is not None:
                    value = max(minimum, value)
                if maximum is not None:
                    value = min(maximum, value)
                return value
    return _env_int(env_name, default, minimum=minimum, maximum=maximum)


def _effective_burst_max(
    pool: Any | None, kind: str, attr: str, env_name: str, default: int = 0
) -> int:
    if pool is not None:
        getter = getattr(pool, "burst_max_for", None)
        if callable(getter):
            try:
                return max(0, int(cast(Any, getter)(kind)))
            except Exception:
                pass
        try:
            raw_value = getattr(pool, attr)
        except Exception:
            raw_value = None
        if raw_value is not None:
            try:
                return max(0, int(raw_value))
            except (TypeError, ValueError):
                pass
    return _env_int(env_name, default, minimum=0)


def _value_entry(
    key: str,
    label: str,
    *,
    value: Any,
    default: Any,
    source: str,
    restart_required: bool,
    description: str,
    unit: str | None = None,
    configured: bool | None = None,
    copyable: bool = False,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "key": key,
        "label": label,
        "value_kind": "value",
        "value": value,
    }
    if unit is not None:
        entry["unit"] = unit
    entry["default"] = default
    if configured is not None:
        entry["configured"] = bool(configured)
    if copyable:
        entry["copyable"] = True
    entry["source"] = source
    entry["restart_required"] = bool(restart_required)
    entry["description"] = description
    return entry


def _secret_entry(
    key: str,
    label: str,
    *,
    configured: bool,
    source: str,
    restart_required: bool,
    description: str,
) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "value_kind": "secret",
        "secret": True,
        "configured": bool(configured),
        "value": None,
        "source": source,
        "restart_required": bool(restart_required),
        "description": description,
    }


def _configured_entry(
    key: str,
    label: str,
    *,
    configured: bool,
    source: str,
    restart_required: bool,
    description: str,
) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "value_kind": "configured",
        "configured": bool(configured),
        "value": None,
        "source": source,
        "restart_required": bool(restart_required),
        "description": description,
    }


def _configured_env(
    key: str, label: str, description: str, *, restart_required: bool
) -> dict[str, Any]:
    return _configured_entry(
        key,
        label,
        configured=_env_has(key),
        source=_env_source(key),
        restart_required=restart_required,
        description=description,
    )


def _secret_env(
    key: str, label: str, description: str, *, restart_required: bool
) -> dict[str, Any]:
    return _secret_entry(
        key,
        label,
        configured=_env_has(key),
        source=_env_source(key),
        restart_required=restart_required,
        description=description,
    )


def _string_value_entry(
    key: str,
    label: str,
    *,
    value: str | None,
    default: str | None,
    restart_required: bool,
    description: str,
    unit: str | None = None,
    copyable: bool = False,
) -> dict[str, Any]:
    return _value_entry(
        key,
        label,
        value=value,
        default=default,
        configured=bool(value),
        source=_env_source(key),
        restart_required=restart_required,
        description=description,
        unit=unit,
        copyable=copyable,
    )


# --- Groups -----------------------------------------------------------------


def _gateway_settings(cfg: EffectiveConfig) -> list[dict[str, Any]]:
    public_base = _env_str("GATEWAY_PUBLIC_BASE", "http://localhost:9000")
    if public_base:
        public_base = public_base.rstrip("/")
    require_inventory_raw = _env_raw("REQUIRE_WORKER_INVENTORY")
    require_inventory = (
        require_inventory_raw in _REQUIRE_INVENTORY_TRUE
        if require_inventory_raw
        else False
    )
    token = (
        _env_raw("COMPUTER_API_TOKEN")
        if cfg.api_token is None
        else str(cfg.api_token or "").strip()
    )
    if _env_has("WORKER_INVENTORY_PATH"):
        inventory_source = "inventory-file"
    elif _env_has("WORKER_URLS") or _env_has("WORKER_VNC_URLS"):
        inventory_source = "legacy WORKER_URLS"
    else:
        inventory_source = "missing"
    return [
        _value_entry(
            "GATEWAY_PUBLIC_BASE",
            "Gateway public base URL",
            value=public_base,
            default="http://localhost:9000",
            configured=bool(public_base),
            source=_env_source("GATEWAY_PUBLIC_BASE"),
            restart_required=True,
            description="Public origin baked into lease api_base URLs.",
            copyable=True,
        ),
        _value_entry(
            "SESSION_TTL_SEC",
            "Default lease TTL",
            value=_env_int("SESSION_TTL_SEC", 600),
            default=600,
            unit="sec",
            source=_env_source("SESSION_TTL_SEC"),
            restart_required=True,
            description="Default lease length when a client omits ttl_sec (clamped 30..86400).",
        ),
        _value_entry(
            "PARKED_TTL_SEC",
            "Parked seat idle TTL",
            value=_env_int("PARKED_TTL_SEC", 1800),
            default=1800,
            unit="sec",
            source=_env_source("PARKED_TTL_SEC"),
            restart_required=True,
            description="Idle TTL for parked (soft-released) seats before they are recycled.",
        ),
        _secret_entry(
            "COMPUTER_API_TOKEN",
            "Gateway API token",
            configured=bool(token),
            source=_env_source("COMPUTER_API_TOKEN"),
            restart_required=True,
            description="Bearer token for /v1 (effective value captured at startup). Value is never returned.",
        ),
        _configured_env(
            "WORKER_INVENTORY_PATH",
            "Worker inventory file path",
            "Path to the seat inventory JSON (configured or not; path is not returned).",
            restart_required=True,
        ),
        _value_entry(
            "REQUIRE_WORKER_INVENTORY",
            "Require inventory file",
            value=require_inventory,
            default=False,
            source=_env_source("REQUIRE_WORKER_INVENTORY"),
            restart_required=True,
            description="Refuse the legacy WORKER_URLS inventory fallback when no inventory file is set.",
        ),
        _configured_env(
            "WORKER_URLS",
            "Legacy worker control URLs",
            "Legacy comma-separated worker control URLs (only used when WORKER_INVENTORY_PATH is unset; value is not returned).",
            restart_required=True,
        ),
        _configured_env(
            "WORKER_VNC_URLS",
            "Legacy worker VNC URLs",
            "Legacy comma-separated worker VNC URLs paired with WORKER_URLS (value is not returned).",
            restart_required=True,
        ),
        _string_value_entry(
            "INVENTORY_SOURCE",
            "Inventory source",
            value=inventory_source,
            default="missing",
            restart_required=True,
            description="Derived inventory source: inventory-file, legacy WORKER_URLS, or missing (neither env var set).",
        ),
        _configured_env(
            "POOL_STATE_DIR",
            "Pool state directory",
            "Optional directory for durable lease/park state snapshots (configured or not; path is not returned).",
            restart_required=True,
        ),
    ]


def _workspace_settings(cfg: EffectiveConfig) -> list[dict[str, Any]]:
    store = cfg.workspace_store
    ttl = _effective_int(
        store,
        "ttl_sec",
        "WORKSPACE_TTL_SEC",
        workspace_mod.DEFAULT_TTL_SEC,
        minimum=60,
    )
    max_bytes = _effective_int(
        store,
        "max_bytes",
        "WORKSPACE_MAX_BYTES",
        workspace_mod.DEFAULT_MAX_BYTES,
        minimum=1,
    )
    seat_state_max_bytes = _effective_int(
        store,
        "seat_state_max_bytes",
        "SEAT_STATE_MAX_BYTES",
        workspace_mod.DEFAULT_SEAT_STATE_MAX_BYTES,
        minimum=1,
    )
    return [
        _configured_env(
            "WORKSPACE_DIR",
            "Workspace root directory",
            "Root directory for durable workspace blobs (configured or not; path is not returned).",
            restart_required=True,
        ),
        _value_entry(
            "WORKSPACE_TTL_SEC",
            "Workspace TTL",
            value=ttl,
            default=workspace_mod.DEFAULT_TTL_SEC,
            unit="sec",
            source=_env_source("WORKSPACE_TTL_SEC"),
            restart_required=True,
            description="Delete expired durable workspaces after this age.",
        ),
        _value_entry(
            "WORKSPACE_MAX_BYTES",
            "Workspace size cap",
            value=max_bytes,
            default=workspace_mod.DEFAULT_MAX_BYTES,
            unit="bytes",
            source=_env_source("WORKSPACE_MAX_BYTES"),
            restart_required=True,
            description="Per-workspace durable size cap.",
        ),
        _value_entry(
            "SEAT_STATE_MAX_BYTES",
            "Seat state snapshot cap",
            value=seat_state_max_bytes,
            default=workspace_mod.DEFAULT_SEAT_STATE_MAX_BYTES,
            unit="bytes",
            source=_env_source("SEAT_STATE_MAX_BYTES"),
            restart_required=True,
            description="Per-workspace cap for the opt-in Firefox profile snapshot (preserve_state).",
        ),
    ]


def _recording_settings(cfg: EffectiveConfig) -> list[dict[str, Any]]:
    store = cfg.recording_store
    ttl = _effective_int(
        store,
        "ttl_sec",
        "RECORDING_TTL_SEC",
        recording_mod.DEFAULT_TTL_SEC,
        minimum=60,
    )
    max_frame_bytes = _effective_int(
        store,
        "max_frame_bytes",
        "RECORDING_MAX_FRAME_BYTES",
        recording_mod.DEFAULT_MAX_FRAME_BYTES,
        minimum=1,
    )
    backend = (_env_str("RECORDING_BACKEND", "local") or "local").lower()
    record_default_raw = _env_raw("RECORD_SESSIONS_DEFAULT")
    record_default = (
        record_default_raw.lower() in _TRUE_VALUES if record_default_raw else False
    )
    return [
        _string_value_entry(
            "RECORDING_BACKEND",
            "Recording backend",
            value=backend,
            default="local",
            restart_required=True,
            description="Recording blob backend: local, or s3 / r2 / object / minio (S3-compatible).",
        ),
        _configured_env(
            "RECORDING_DIR",
            "Recording directory",
            "Local root directory for recording journals (configured or not; path is not returned).",
            restart_required=True,
        ),
        _value_entry(
            "RECORDING_TTL_SEC",
            "Recording journal TTL",
            value=ttl,
            default=recording_mod.DEFAULT_TTL_SEC,
            unit="sec",
            source=_env_source("RECORDING_TTL_SEC"),
            restart_required=True,
            description="Delete expired recording journals after this age.",
        ),
        _value_entry(
            "RECORDING_MAX_FRAME_BYTES",
            "Max screenshot frame size",
            value=max_frame_bytes,
            default=recording_mod.DEFAULT_MAX_FRAME_BYTES,
            unit="bytes",
            source=_env_source("RECORDING_MAX_FRAME_BYTES"),
            restart_required=True,
            description="Skip screenshot frames larger than this (noted in the manifest only).",
        ),
        _string_value_entry(
            "RECORDING_S3_BUCKET",
            "Recordings S3 bucket",
            value=_env_str("RECORDING_S3_BUCKET", None),
            default=None,
            restart_required=True,
            description="S3-compatible bucket for recordings when RECORDING_BACKEND is s3.",
        ),
        _string_value_entry(
            "RECORDING_S3_PREFIX",
            "Recordings S3 prefix",
            value=_env_str("RECORDING_S3_PREFIX", "recordings"),
            default="recordings",
            restart_required=True,
            description="Key prefix inside the recordings bucket.",
        ),
        _string_value_entry(
            "RECORDING_S3_REGION",
            "Recordings S3 region",
            value=_env_str("RECORDING_S3_REGION", None),
            default=None,
            restart_required=True,
            description="Optional S3 region for the recordings bucket.",
        ),
        _configured_env(
            "RECORDING_S3_ENDPOINT",
            "Recordings S3 endpoint",
            "Optional S3-compatible endpoint override (configured or not; URL is not returned).",
            restart_required=True,
        ),
        _secret_env(
            "RECORDING_S3_ACCESS_KEY",
            "Recordings S3 access key id",
            "S3-compatible access key id. Value is never returned.",
            restart_required=True,
        ),
        _secret_env(
            "RECORDING_S3_SECRET_KEY",
            "Recordings S3 secret access key",
            "S3-compatible secret access key. Value is never returned.",
            restart_required=True,
        ),
        _value_entry(
            "RECORD_SESSIONS_DEFAULT",
            "Record sessions by default",
            value=record_default,
            default=False,
            source=_env_source("RECORD_SESSIONS_DEFAULT"),
            restart_required=False,
            description="Record every lease by default unless the lease sets record=false (read per lease).",
        ),
        _value_entry(
            "RECORD_VIDEO_FPS",
            "Screen video capture fps",
            value=_env_int("RECORD_VIDEO_FPS", 10, minimum=1, maximum=30),
            default=10,
            unit="fps",
            source=_env_source("RECORD_VIDEO_FPS"),
            restart_required=False,
            description="Worker screen capture fps for record_video leases (clamped 1..30).",
        ),
        _value_entry(
            "RECORD_VIDEO_MAX_SEC",
            "Screen video max duration",
            value=_env_int("RECORD_VIDEO_MAX_SEC", 600, minimum=1),
            default=600,
            unit="sec",
            source=_env_source("RECORD_VIDEO_MAX_SEC"),
            restart_required=False,
            description="Hard cap per leased-interval video segment in seconds.",
        ),
        _value_entry(
            "RECORD_VIDEO_MAX_BYTES",
            "Screen video max size",
            value=_env_int("RECORD_VIDEO_MAX_BYTES", 268_435_456, minimum=1),
            default=268_435_456,
            unit="bytes",
            source=_env_source("RECORD_VIDEO_MAX_BYTES"),
            restart_required=False,
            description="Hard cap per leased-interval video segment in bytes.",
        ),
    ]


def _effective_warm_min(
    pool: Any | None, kind: str, attr: str, env_name: str, default: int = 0
) -> int:
    if pool is not None:
        getter = getattr(pool, "warm_min_for", None)
        if callable(getter):
            try:
                return max(0, int(cast(Any, getter)(kind)))
            except Exception:
                pass
        try:
            raw_value = getattr(pool, attr)
        except Exception:
            raw_value = None
        if raw_value is not None:
            try:
                return max(0, int(raw_value))
            except (TypeError, ValueError):
                pass
    return _env_int(env_name, default, minimum=0)


def _usage_settings(_cfg: EffectiveConfig) -> list[dict[str, Any]]:
    raw_enabled = _env_raw("USAGE_ENABLED").lower()
    usage_enabled = raw_enabled in _TRUE_VALUES
    return [
        _value_entry(
            "USAGE_ENABLED",
            "Usage ledger enabled",
            value=usage_enabled,
            default=False,
            source=_env_source("USAGE_ENABLED"),
            restart_required=True,
            description="Record lease/park/recycle events in the append-only usage ledger (USAGE_ENABLED=1; off by default).",
        ),
        _configured_env(
            "USAGE_DIR",
            "Usage ledger directory",
            "Optional directory for the usage ledger JSONL file (default $POOL_STATE_DIR/usage; only whether set is shown).",
            restart_required=True,
        ),
        _value_entry(
            "METER_MIN_ACTIVE_SEC",
            "Minimum billable active time",
            value=_env_int(
                "METER_MIN_ACTIVE_SEC",
                usage_mod.DEFAULT_MIN_ACTIVE_SEC,
                minimum=0,
            ),
            default=usage_mod.DEFAULT_MIN_ACTIVE_SEC,
            unit="sec",
            source=_env_source("METER_MIN_ACTIVE_SEC"),
            restart_required=False,
            description="Minimum billable active seconds per lease interval (read per usage report).",
        ),
        _value_entry(
            "PARKED_FREE_GRACE_SEC",
            "Free parked grace time",
            value=_env_int(
                "PARKED_FREE_GRACE_SEC",
                usage_mod.DEFAULT_PARKED_FREE_GRACE_SEC,
                minimum=0,
            ),
            default=usage_mod.DEFAULT_PARKED_FREE_GRACE_SEC,
            unit="sec",
            source=_env_source("PARKED_FREE_GRACE_SEC"),
            restart_required=False,
            description="Parked seat-seconds before parked billing applies (cloud phone seats are never free-graced).",
        ),
        _value_entry(
            "PARKED_RATE_FACTOR",
            "Parked billing factor",
            value=_env_number(
                "PARKED_RATE_FACTOR",
                usage_mod.DEFAULT_PARKED_RATE_FACTOR,
                minimum=0.0,
            ),
            default=usage_mod.DEFAULT_PARKED_RATE_FACTOR,
            source=_env_source("PARKED_RATE_FACTOR"),
            restart_required=False,
            description="Fraction of the active rate applied to billable parked seconds (read per usage report).",
        ),
    ]


def _wallet_settings(_cfg: EffectiveConfig) -> list[dict[str, Any]]:
    raw_enabled = _env_raw("WALLET_ENABLED").lower()
    wallet_enabled = raw_enabled in _TRUE_VALUES
    rate_defaults = wallet_rating_mod.WalletRates()
    desktop_rate_default = _plain_number(rate_defaults.desktop_usd_per_hour)
    phone_rate_default = _plain_number(rate_defaults.phone_usd_per_hour)
    storage_rate_default = _plain_number(rate_defaults.storage_usd_per_gb_month)
    low_balance_default = _plain_number(wallet_rating_mod.DEFAULT_LOW_BALANCE_USD)
    min_reserve_default = _plain_number(
        wallet_rating_mod.DEFAULT_MIN_LEASE_RESERVE_USD
    )
    return [
        _value_entry(
            "WALLET_ENABLED",
            "Prepaid wallet enabled",
            value=wallet_enabled,
            default=False,
            source=_env_source("WALLET_ENABLED"),
            restart_required=True,
            description="Enable the prepaid wallet ledger, charges, and /v1/wallet (WALLET_ENABLED=1; off by default).",
        ),
        _value_entry(
            "WALLET_RATE_DESKTOP_USD_PER_HOUR",
            "Desktop wallet rate",
            value=_env_number(
                "WALLET_RATE_DESKTOP_USD_PER_HOUR",
                desktop_rate_default,
                minimum=0.0,
            ),
            default=desktop_rate_default,
            unit="USD/hour",
            source=_env_source("WALLET_RATE_DESKTOP_USD_PER_HOUR"),
            restart_required=True,
            description="Hourly USD rate for active and parked desktop seat-seconds (0 = not charged).",
        ),
        _value_entry(
            "WALLET_RATE_PHONE_USD_PER_HOUR",
            "Phone wallet rate",
            value=_env_number(
                "WALLET_RATE_PHONE_USD_PER_HOUR",
                phone_rate_default,
                minimum=0.0,
            ),
            default=phone_rate_default,
            unit="USD/hour",
            source=_env_source("WALLET_RATE_PHONE_USD_PER_HOUR"),
            restart_required=True,
            description="Hourly USD rate for active and parked phone seat-seconds (0 = not charged).",
        ),
        _value_entry(
            "WALLET_RATE_STORAGE_USD_PER_GB_MONTH",
            "Storage wallet rate",
            value=_env_number(
                "WALLET_RATE_STORAGE_USD_PER_GB_MONTH",
                storage_rate_default,
                minimum=0.0,
            ),
            default=storage_rate_default,
            unit="USD/GB-month",
            source=_env_source("WALLET_RATE_STORAGE_USD_PER_GB_MONTH"),
            restart_required=True,
            description="Monthly USD rate per GB of stored workspace/recording bytes, prorated over the charge window (0 = not charged).",
        ),
        _value_entry(
            "WALLET_LOW_BALANCE_USD",
            "Low balance threshold",
            value=_env_number(
                "WALLET_LOW_BALANCE_USD",
                low_balance_default,
                minimum=0.0,
            ),
            default=low_balance_default,
            unit="USD",
            source=_env_source("WALLET_LOW_BALANCE_USD"),
            restart_required=True,
            description="Balance below which a tenant wallet is flagged low_balance (USD).",
        ),
        _value_entry(
            "WALLET_MIN_LEASE_RESERVE_USD",
            "Minimum lease reserve",
            value=_env_number(
                "WALLET_MIN_LEASE_RESERVE_USD",
                min_reserve_default,
                minimum=0.0,
            ),
            default=min_reserve_default,
            unit="USD",
            source=_env_source("WALLET_MIN_LEASE_RESERVE_USD"),
            restart_required=True,
            description="Minimum wallet balance required for a new gated lease (USD; 0 gates only zero/negative balances).",
        ),
        _value_entry(
            "WALLET_CHARGE_INTERVAL_SEC",
            "Wallet charge interval",
            value=_env_int(
                "WALLET_CHARGE_INTERVAL_SEC",
                wallet_rating_mod.DEFAULT_CHARGE_INTERVAL_SEC,
                minimum=1,
            ),
            default=wallet_rating_mod.DEFAULT_CHARGE_INTERVAL_SEC,
            unit="sec",
            source=_env_source("WALLET_CHARGE_INTERVAL_SEC"),
            restart_required=True,
            description="Seconds between wallet charge cycles in the gateway background loop (minimum 1).",
        ),
    ]


def _abuse_settings(cfg: EffectiveConfig) -> list[dict[str, Any]]:
    if cfg.rate_limiter is not None:
        rl_config = getattr(cfg.rate_limiter, "config", None)
    else:
        rl_config = None
    if rl_config is None:
        rl_config = abuse_mod.RateLimitConfig.from_env()
    disabled_count = len(abuse_mod.disabled_tenant_ids_from_env())
    return [
        _value_entry(
            "ABUSE_RATE_LIMIT_RPM",
            "General rate limit",
            value=rl_config.general_rpm,
            default=abuse_mod.DEFAULT_RPM,
            unit="rpm",
            source=_env_source("ABUSE_RATE_LIMIT_RPM"),
            restart_required=True,
            description="Per-tenant general requests per minute when tenancy is enabled (0 disables).",
        ),
        _value_entry(
            "ABUSE_RATE_LIMIT_OBSERVE_RPM",
            "Observe rate limit",
            value=rl_config.observe_rpm,
            default=abuse_mod.DEFAULT_OBSERVE_RPM,
            unit="rpm",
            source=_env_source("ABUSE_RATE_LIMIT_OBSERVE_RPM"),
            restart_required=True,
            description="Per-tenant screenshot/observe/action requests per minute (0 disables).",
        ),
        _value_entry(
            "ABUSE_RATE_LIMIT_BILLING_RPM",
            "Billing rate limit",
            value=rl_config.billing_rpm,
            default=abuse_mod.DEFAULT_BILLING_RPM,
            unit="rpm",
            source=_env_source("ABUSE_RATE_LIMIT_BILLING_RPM"),
            restart_required=True,
            description="Per-IP public billing requests per minute (0 disables).",
        ),
        _value_entry(
            "ABUSE_DISABLED_TENANT_IDS",
            "Disabled tenants (count)",
            value=disabled_count,
            default=0,
            unit="tenants",
            source=_env_source("ABUSE_DISABLED_TENANT_IDS"),
            restart_required=False,
            description="Count of tenant ids in the env deny list (ids are never returned; 0 = none).",
        ),
    ]


def _tenancy_settings(_cfg: EffectiveConfig) -> list[dict[str, Any]]:
    api_base = (
        _env_str("PHONE_HARNESS_API_BASE", PHONE_HARNESS_DEFAULT_API_BASE)
        or PHONE_HARNESS_DEFAULT_API_BASE
    ).rstrip("/")
    burst_provider = _env_str("PHONE_BURST_PROVIDER", "phone-harness") or "phone-harness"
    return [
        _configured_env(
            "TENANTS_PATH",
            "Tenants registry path",
            "Path to the tenants JSON registry; set enables hosted tenancy (path is not returned).",
            restart_required=True,
        ),
        _secret_env(
            "PHONE_HARNESS_API_KEY",
            "Phone Harness API key",
            "Bearer key for the Phone Harness cloud phone provider. Value is never returned.",
            restart_required=True,
        ),
        _string_value_entry(
            "PHONE_HARNESS_API_BASE",
            "Phone Harness API base URL",
            value=api_base,
            default=PHONE_HARNESS_DEFAULT_API_BASE,
            restart_required=True,
            description="Phone Harness API base URL.",
            copyable=True,
        ),
        _configured_env(
            "PHONE_HARNESS_PROFILE_ID",
            "Phone Harness profile id",
            "Optional persistent Phone Harness profile id (configured or not; id is not returned).",
            restart_required=True,
        ),
        _configured_env(
            "SCRCPY_ADB_API_URL",
            "scrcpy-web ADB bind API URL",
            "Optional internal scrcpy-web ADB bind API base URL (configured or not; URL is not returned).",
            restart_required=True,
        ),
        _configured_env(
            "PHONE_HITL_URL",
            "Phone HITL watch URL",
            "Optional phone HITL watch URL override (configured or not; URL is not returned; read per request).",
            restart_required=False,
        ),
        _string_value_entry(
            "PHONE_BURST_PROVIDER",
            "Phone burst cloud provider",
            value=burst_provider,
            default="phone-harness",
            restart_required=False,
            description="Cloud phone provider id used for phone burst seats (read per operation).",
        ),
        _value_entry(
            "TENANT_DEFAULT_MAX_CONCURRENT_LEASES",
            "Default tenant concurrency cap",
            value=_env_int(
                "TENANT_DEFAULT_MAX_CONCURRENT_LEASES", 0, minimum=0
            ),
            default=0,
            unit="leases",
            source=_env_source("TENANT_DEFAULT_MAX_CONCURRENT_LEASES"),
            restart_required=False,
            description="Fallback concurrent-lease cap for hosted tenants when neither the tenant nor its plan sets one (0/unset = unlimited).",
        ),
        _value_entry(
            "PHONE_HARNESS_TIMEOUT_SEC",
            "Phone Harness timeout floor",
            value=_env_int("PHONE_HARNESS_TIMEOUT_SEC", 0, minimum=0),
            default=0,
            unit="sec",
            source=_env_source("PHONE_HARNESS_TIMEOUT_SEC"),
            restart_required=False,
            description="Optional cloud phone session timeout floor; 0 derives max(SESSION_TTL_SEC + PARKED_TTL_SEC, 900).",
        ),
    ]


def _billing_settings(_cfg: EffectiveConfig) -> list[dict[str, Any]]:
    required = (
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "BILLING_SUCCESS_URL",
        "BILLING_CANCEL_URL",
        "BILLING_PORTAL_RETURN_URL",
    )
    any_set = any(_env_has(name) for name in required)
    complete = all(_env_has(name) for name in required)
    return [
        _secret_env(
            "STRIPE_SECRET_KEY",
            "Stripe secret API key",
            "Stripe secret API key; billing is off when unset. Value is never returned.",
            restart_required=False,
        ),
        _secret_env(
            "STRIPE_WEBHOOK_SECRET",
            "Stripe webhook signing secret",
            "Stripe webhook signing secret. Value is never returned.",
            restart_required=False,
        ),
        _string_value_entry(
            "BILLING_SUCCESS_URL",
            "Checkout success URL",
            value=_env_str("BILLING_SUCCESS_URL", None),
            default=None,
            restart_required=False,
            description="Stripe Checkout success redirect URL.",
            copyable=True,
        ),
        _string_value_entry(
            "BILLING_CANCEL_URL",
            "Checkout cancel URL",
            value=_env_str("BILLING_CANCEL_URL", None),
            default=None,
            restart_required=False,
            description="Stripe Checkout cancel redirect URL.",
            copyable=True,
        ),
        _string_value_entry(
            "BILLING_PORTAL_RETURN_URL",
            "Customer portal return URL",
            value=_env_str("BILLING_PORTAL_RETURN_URL", None),
            default=None,
            restart_required=False,
            description="Stripe customer portal return URL.",
            copyable=True,
        ),
        _string_value_entry(
            "STRIPE_PRICE_STARTER",
            "Starter plan price id",
            value=_env_str("STRIPE_PRICE_STARTER", None),
            default=None,
            restart_required=False,
            description="Stripe price id for the starter plan.",
            copyable=True,
        ),
        _string_value_entry(
            "STRIPE_PRICE_PRO",
            "Pro plan price id",
            value=_env_str("STRIPE_PRICE_PRO", None),
            default=None,
            restart_required=False,
            description="Stripe price id for the pro plan.",
            copyable=True,
        ),
        _value_entry(
            "BILLING_DEFAULT_RECORDING_BYTES",
            "Default tenant recording quota",
            value=_env_int(
                "BILLING_DEFAULT_RECORDING_BYTES",
                billing_mod.DEFAULT_RECORDING_BYTES,
                minimum=0,
            ),
            default=billing_mod.DEFAULT_RECORDING_BYTES,
            unit="bytes",
            source=_env_source("BILLING_DEFAULT_RECORDING_BYTES"),
            restart_required=False,
            description="Default recording storage quota for Stripe-provisioned tenants (0 = unlimited).",
        ),
        _value_entry(
            "billing_complete",
            "Billing configured (complete)",
            value=complete,
            default=False,
            source="env" if any_set else "default",
            restart_required=False,
            description="True when the Stripe secret, webhook secret, and success/cancel/portal URLs are all set.",
        ),
    ]


def _burst_settings(cfg: EffectiveConfig) -> list[dict[str, Any]]:
    backend_raw = (_env_str("SEAT_BURST_BACKEND", "disabled") or "disabled").lower()
    backend = (
        "disabled"
        if backend_raw in ("", "disabled", "off", "none", "0")
        else backend_raw
    )
    pool = cfg.pool
    desktop_burst_max = _effective_burst_max(
        pool, "desktop", "_desktop_burst_max", "DESKTOP_BURST_MAX"
    )
    phone_burst_max = _effective_burst_max(
        pool, "phone", "_phone_burst_max", "PHONE_BURST_MAX"
    )
    warm_spawn_max = _effective_int(
        pool, "_phone_warm_spawn_max", "PHONE_WARM_SPAWN_MAX", 0, minimum=0
    )
    desktop_warm_min = _effective_warm_min(
        pool, "desktop", "_desktop_warm_min", "DESKTOP_WARM_MIN"
    )
    phone_warm_min = _effective_warm_min(
        pool, "phone", "_phone_warm_min", "PHONE_WARM_MIN"
    )
    namespace = _env_str("SEAT_BURST_NAMESPACE", "computer-burst") or "computer-burst"
    ingress_class = _env_str("SEAT_BURST_INGRESS_CLASS", "nginx") or "nginx"
    desktop_image = (
        _env_str("SEAT_BURST_DESKTOP_IMAGE", "apron-worker:local")
        or "apron-worker:local"
    )
    phone_image = (
        _env_str("SEAT_BURST_PHONE_IMAGE", "apron-phone:local")
        or "apron-phone:local"
    )
    kubectl = _env_str("KUBECTL", "kubectl") or "kubectl"
    return [
        _string_value_entry(
            "SEAT_BURST_BACKEND",
            "Burst backend",
            value=backend,
            default="disabled",
            restart_required=True,
            description="On-demand seat burst backend: disabled or k3s.",
        ),
        _value_entry(
            "DESKTOP_BURST_MAX",
            "Desktop burst max",
            value=desktop_burst_max,
            default=0,
            unit="seats",
            source=_env_source("DESKTOP_BURST_MAX"),
            restart_required=True,
            description="Max ephemeral desktop seats beyond reserved inventory.",
        ),
        _value_entry(
            "PHONE_BURST_MAX",
            "Phone burst max",
            value=phone_burst_max,
            default=0,
            unit="seats",
            source=_env_source("PHONE_BURST_MAX"),
            restart_required=True,
            description="Max ephemeral cloud phone seats beyond reserved inventory.",
        ),
        _value_entry(
            "DESKTOP_WARM_MIN",
            "Desktop warm floor",
            value=desktop_warm_min,
            default=0,
            unit="seats",
            source=_env_source("DESKTOP_WARM_MIN"),
            restart_required=True,
            description="Free spare warm desktop seats kept ready; below this floor the gateway spawns replacement seats into the free pool (0 = off). Replacements count toward DESKTOP_BURST_MAX.",
        ),
        _value_entry(
            "PHONE_WARM_MIN",
            "Phone warm floor",
            value=phone_warm_min,
            default=0,
            unit="seats",
            source=_env_source("PHONE_WARM_MIN"),
            restart_required=True,
            description="Free spare warm cloud-phone seats kept ready; below this floor the gateway spawns replacement seats into the free pool (0 = off). Replacements count toward PHONE_BURST_MAX.",
        ),
        _value_entry(
            "PHONE_WARM_SPAWN_MAX",
            "Phone warm spawn max",
            value=warm_spawn_max,
            default=0,
            unit="seats",
            source=_env_source("PHONE_WARM_SPAWN_MAX"),
            restart_required=True,
            description="Max register-spawned reserved physical phone seats.",
        ),
        _string_value_entry(
            "SEAT_BURST_NAMESPACE",
            "Burst namespace",
            value=namespace,
            default="computer-burst",
            restart_required=True,
            description="Kubernetes namespace for burst Jobs.",
        ),
        _configured_env(
            "SEAT_BURST_MANIFEST_DIR",
            "Burst manifest directory",
            "Directory containing k3s burst Job manifests (configured or not; path is not returned).",
            restart_required=True,
        ),
        _configured_env(
            "GATEWAY_BURST_VNC_BASE",
            "Burst VNC base URL template",
            "Public Watch origin template for burst seats (configured or not; template is not returned).",
            restart_required=True,
        ),
        _string_value_entry(
            "SEAT_BURST_INGRESS_CLASS",
            "Burst ingress class",
            value=ingress_class,
            default="nginx",
            restart_required=True,
            description="Ingress class used by burst Jobs.",
        ),
        _string_value_entry(
            "SEAT_BURST_DESKTOP_IMAGE",
            "Desktop burst image",
            value=desktop_image,
            default="apron-worker:local",
            restart_required=True,
            description="Container image for k3s desktop burst seats.",
        ),
        _string_value_entry(
            "SEAT_BURST_PHONE_IMAGE",
            "Phone burst image",
            value=phone_image,
            default="apron-phone:local",
            restart_required=True,
            description="Container image for k3s phone burst seats.",
        ),
        _string_value_entry(
            "KUBECTL",
            "kubectl binary",
            value=kubectl,
            default="kubectl",
            restart_required=True,
            description="kubectl binary used by the k3s burst factory.",
        ),
        _value_entry(
            "SEAT_BURST_LIST_TIMEOUT_SEC",
            "Burst list timeout",
            value=_env_number(
                "SEAT_BURST_LIST_TIMEOUT_SEC", 30.0, minimum=5.0
            ),
            default=30,
            unit="sec",
            source=_env_source("SEAT_BURST_LIST_TIMEOUT_SEC"),
            restart_required=True,
            description="Timeout for kubectl list calls in seconds (minimum 5).",
        ),
        _configured_env(
            "KUBECONFIG",
            "Kubeconfig path",
            "Kubeconfig path for the k3s burst factory (configured or not; path is not returned).",
            restart_required=True,
        ),
        _configured_env(
            "SEAT_BURST_CONTROL_URL_TEMPLATE",
            "Burst control URL template",
            "Control URL template for spawned burst seats (configured or not; template is not returned).",
            restart_required=True,
        ),
    ]


def _admin_settings(_cfg: EffectiveConfig) -> list[dict[str, Any]]:
    raw = _env_raw("ADMIN_UI")
    enabled = True if not raw else raw.lower() not in _ADMIN_UI_OFF
    return [
        _value_entry(
            "ADMIN_UI",
            "Admin UI enabled",
            value=enabled,
            default=True,
            source=_env_source("ADMIN_UI"),
            restart_required=False,
            description="Serve the /admin operator console (read per request; 0/false/off disables /admin*). /v1/system-info stays available.",
        ),
    ]


_GROUP_BUILDERS: list[
    tuple[str, str, Callable[[EffectiveConfig], list[dict[str, Any]]]]
] = [
    ("gateway", "Gateway", _gateway_settings),
    ("workspaces", "Workspaces & seat state", _workspace_settings),
    ("recordings", "Recordings", _recording_settings),
    ("usage", "Usage & metering", _usage_settings),
    ("abuse", "Abuse & rate limits", _abuse_settings),
    ("tenancy", "Tenancy, hosted & cloud", _tenancy_settings),
    ("burst", "Burst", _burst_settings),
    ("admin", "Admin UI", _admin_settings),
    ("billing", "Billing (hosted)", _billing_settings),
    ("wallet", "Prepaid wallet", _wallet_settings),
]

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
        for group_id, label, build in _GROUP_BUILDERS
    ]
    return {
        "ok": True,
        "service": SERVICE_NAME,
        "generated_at": _utcnow_iso(),
        "groups": groups,
        "notes": list(_NOTES),
    }
