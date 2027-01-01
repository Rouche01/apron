"""Apron Gateway — model-agnostic session lease + observe/act proxy."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

import billing as billing_mod
import providers  # noqa: F401 — registers CloudPhoneProvider impls (phone-harness, …)
import runtime
from abuse import RateLimitConfig, SlidingWindowLimiter
from billing import load_config_from_env
from inventory import load_workers
from lease_state import LeaseStateStore
from pool import SessionPool
from providers import registered_names
from recording import RecordingStore
from recording_lifecycle import _finish_pending_videos
from routes.admin import router as admin_router
from routes.billing import router as billing_router
from routes.keys import router as keys_router
from routes.recordings import router as recordings_router
from routes.seats import router as seats_router
from routes.sessions import router as sessions_router
from routes.tenants import router as tenants_router
from routes.usage import router as usage_router
from routes.wallet import router as wallet_router
from routes.workspaces import router as workspaces_router
from session_lifecycle import _finish_pending_watch_revocations
from tenancy import load_registry_from_env
from usage import UsageLedger
from wallet import WalletLedger
from wallet_rating import WalletRates, charge_due
from watch_auth import scrub_vnc_url
from workers import build_worker_factory
from workspace import WorkspaceStore
from workspace_sync import (
    _finish_seat_state_exports,
    _maybe_auto_export_workspace,
    _resume_pending_workspace_imports,
)

logger = logging.getLogger("computer.gateway")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DEFAULT_TTL = int(os.environ.get("SESSION_TTL_SEC", "600"))
PARKED_TTL = int(os.environ.get("PARKED_TTL_SEC", "1800"))
runtime.PUBLIC_BASE = os.environ.get("GATEWAY_PUBLIC_BASE", "http://localhost:9000").rstrip("/")
runtime.API_TOKEN = os.environ.get("COMPUTER_API_TOKEN", "").strip()

_WORKERS = load_workers()
_registered = registered_names()
for _w in _WORKERS:
    if _w.provider and _w.provider not in _registered:
        raise RuntimeError(
            f"inventory seat {_w.id!r} provider={_w.provider!r} is not registered; "
            f"known: {sorted(_registered) or '(none)'}"
        )
_FACTORY = build_worker_factory()
_LEASE_STATE = LeaseStateStore.from_env()
runtime.usage_ledger = UsageLedger.from_env()
# Prepaid wallet (Phase 5): off unless WALLET_ENABLED=1 → self-host unchanged.
runtime.wallet = WalletLedger.from_env()
runtime.wallet_rates = WalletRates.from_env() if runtime.wallet is not None else None
runtime.pool = SessionPool(
    _WORKERS,
    default_ttl_sec=DEFAULT_TTL,
    parked_ttl_sec=PARKED_TTL,
    worker_factory=_FACTORY,
    lease_state_store=_LEASE_STATE,
    usage_sink=runtime.usage_ledger.record if runtime.usage_ledger is not None else None,
)
if _LEASE_STATE is not None:
    # Restore reserved seats now; ephemeral rows stay deferred until k3s reconcile.
    runtime.pool.apply_lease_state()
runtime.recordings = RecordingStore()
runtime.workspaces = WorkspaceStore()

try:
    runtime.tenants = load_registry_from_env()
except (OSError, ValueError, json.JSONDecodeError) as e:
    raise RuntimeError(f"invalid TENANTS_PATH: {e}") from e
if runtime.tenants is not None:
    for _t in runtime.tenants.iter_tenants():
        if _t.max_recording_bytes:
            runtime.recordings.set_quota_bytes(_t.id, _t.max_recording_bytes)
        # Reuse recording byte quota for durable workspaces when set (hosted).
        if _t.max_recording_bytes:
            runtime.workspaces.set_quota_bytes(_t.id, _t.max_recording_bytes)

# Hosted abuse rate limits (active when TENANTS_PATH is set; see auth.require_tenant / billing).
runtime.rate_limiter = SlidingWindowLimiter(RateLimitConfig.from_env())


# Bounded round-robin cursor for reaper watch-token re-push probes.
_watch_repush_cursor = 0


def _repush_missing_watch_tokens(*, max_checks: int = 8) -> int:
    """Re-push view tokens lost by a restarted worker.

    Worker /health reports `watch_token_present` (Phase B). Missing field or
    unreachable health = unknown (old worker) → no action. Bounded per tick.
    """
    global _watch_repush_cursor
    pool = runtime.pool
    assert pool is not None
    entries = pool.leased_watch_tokens()
    if not entries:
        return 0
    count = min(max(1, max_checks), len(entries))
    start = _watch_repush_cursor % len(entries)
    window = [entries[(start + i) % len(entries)] for i in range(count)]
    _watch_repush_cursor = (start + count) % len(entries)
    pushed = 0
    for entry in window:
        present = pool.worker_watch_token_present(entry.worker_url)
        if present is not False:
            continue
        ok = pool.push_watch_token(entry.worker_url, entry.token, entry.expires_at)
        pushed += 1
        logger.info(
            "watch token re-push session=%s seat=%s worker=%s ok=%s",
            entry.session_id,
            entry.seat_id,
            entry.worker_url,
            ok,
        )
    return pushed


_WALLET_CHARGE_LAST_MONO: float | None = None


def _wallet_charge_cycle() -> None:
    """Charge due wallet usage when the cadence elapsed (never raises)."""
    global _WALLET_CHARGE_LAST_MONO
    if runtime.wallet is None or runtime.wallet_rates is None or runtime.usage_ledger is None:
        return
    now_mono = time.monotonic()
    if (
        _WALLET_CHARGE_LAST_MONO is not None
        and now_mono - _WALLET_CHARGE_LAST_MONO < runtime.wallet_rates.charge_interval_sec
    ):
        return
    _WALLET_CHARGE_LAST_MONO = now_mono
    try:
        charges = charge_due(
            wallet=runtime.wallet, usage=runtime.usage_ledger, rates=runtime.wallet_rates
        )
    except Exception as e:
        logger.warning("wallet charge cycle failed: %s", e)
        return
    for event in charges:
        logger.info(
            "wallet charge tenant=%s amount_micro_usd=%s period_end=%s",
            event.tenant_id,
            event.amount_micro_usd,
            event.period_end,
        )


def _reap_cycle() -> None:
    """One reaper tick: mirror expiring workspaces, sweep parks, pull videos, finalize journals, TTL sweep."""
    # Lease TTL → park (no reset). Parked idle TTL → free + Firefox reset.
    pool = runtime.pool
    recordings = runtime.recordings
    assert pool is not None
    assert recordings is not None
    # Mirror workspace work dirs while slots are still held (before sweep frees/resets).
    for sid in pool.workspace_auto_export_candidates():
        try:
            _maybe_auto_export_workspace(sid, ending_only=True, timeout=15.0)
        except Exception as e:
            logger.warning("workspace auto-export reaper failed session=%s: %s", sid, e)
    urls = pool.sweep_expired()
    _finish_pending_videos()
    _finish_seat_state_exports()
    _finish_pending_watch_revocations()
    for sid in pool.drain_recording_finalizes():
        recordings.finalize(sid)
    for worker_url in urls:
        logger.info("parked idle TTL; recycling worker %s", worker_url)
        pool.reset_worker(worker_url)
    _repush_missing_watch_tokens()
    _wallet_charge_cycle()
    for sid in recordings.sweep():
        logger.info("recording TTL swept session=%s", sid)


def _reaper_loop(stop: threading.Event) -> None:
    while not stop.wait(15):
        _reap_cycle()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    stop = threading.Event()
    t = threading.Thread(target=_reaper_loop, args=(stop,), daemon=True, name="lease-reaper")
    t.start()
    # Burst Jobs ∩ deferred LeaseState (reserved already applied at import).
    reconciled = False
    pool = runtime.pool
    assert pool is not None
    # Mirror workspace work dirs for seats expiring while the gateway was down,
    # before reconcile/sweep can free or destroy them.
    for sid in pool.workspace_auto_export_candidates():
        try:
            _maybe_auto_export_workspace(sid, ending_only=True, timeout=15.0)
        except Exception as e:
            logger.warning("workspace auto-export startup failed session=%s: %s", sid, e)
    if (
        getattr(_FACTORY, "name", "") == "k3s"
        or pool.deferred_burst_rows()
        or pool.deferred_warm_rows()
    ):
        try:
            stats = pool.reconcile_pool()
            logger.info("pool reconcile on startup: %s", stats)
            reconciled = True
        except Exception as e:
            logger.warning("pool reconcile on startup failed: %s", e)
    if not reconciled:
        # Warm-floor ensure even without a burst backend (disabled backend logs once).
        for _kind in ("desktop", "phone"):
            pool.retire_warm_extras(_kind)
            pool.ensure_warm_floor(_kind)
    # Resume importing workspaces after reconcile adopted deferred burst/warm rows.
    _resume_pending_workspace_imports()
    if runtime.tenants:
        logger.info(
            "tenancy enabled: %d tenants (ops key %s)",
            len(runtime.tenants.tenant_ids()),
            "set" if runtime.API_TOKEN else "unset",
        )
        _pb = runtime.PUBLIC_BASE.lower()
        if "localhost" in _pb or "127.0.0.1" in _pb:
            logger.warning(
                "TENANTS_PATH set but GATEWAY_PUBLIC_BASE=%s looks local — "
                "hosted customers need a public HTTPS origin (see docs/hosted.md)",
                runtime.PUBLIC_BASE,
            )
    elif not runtime.API_TOKEN:
        logger.warning("COMPUTER_API_TOKEN unset — gateway auth is disabled (dev only)")
    if billing_mod.billing_enabled():
        if load_config_from_env() is None:
            logger.warning(
                "STRIPE_SECRET_KEY set but billing config incomplete "
                "(webhook secret + success/cancel URLs)"
            )
        elif runtime.tenants is None:
            logger.warning(
                "billing configured but TENANTS_PATH unset — "
                "/v1/billing/* will return 503 until tenancy is enabled"
            )
        else:
            logger.info("billing enabled (Stripe top-up Checkout + webhook)")
    if runtime.tenants is not None:
        rate_limiter = runtime.rate_limiter
        assert rate_limiter is not None
        cfg = rate_limiter.config
        logger.info(
            "abuse limits: general_rpm=%s observe_rpm=%s billing_rpm=%s",
            cfg.general_rpm,
            cfg.observe_rpm,
            cfg.billing_rpm,
        )
    if runtime.usage_ledger is not None:
        logger.info("usage ledger enabled path=%s", runtime.usage_ledger.path)
    if runtime.wallet is not None:
        logger.info(
            "wallet ledger enabled path=%s charge_interval_sec=%s",
            runtime.wallet.path,
            runtime.wallet_rates.charge_interval_sec if runtime.wallet_rates else None,
        )
        if runtime.wallet_rates is not None and (
            runtime.wallet_rates.desktop_usd_per_hour == 0
            and runtime.wallet_rates.phone_usd_per_hour == 0
            and runtime.wallet_rates.storage_usd_per_gb_month == 0
        ):
            logger.warning(
                "wallet enabled but all WALLET_RATE_* are 0; usage will not be charged"
            )
    inv = os.environ.get("WORKER_INVENTORY_PATH", "").strip() or "(legacy WORKER_URLS)"
    logger.info(
        "gateway ready: %d workers, public_base=%s, inventory=%s, "
        "burst_backend=%s desktop_burst_max=%s phone_burst_max=%s",
        pool.worker_count,
        runtime.PUBLIC_BASE,
        inv,
        _FACTORY.name,
        pool.burst_max_for("desktop"),
        pool.burst_max_for("phone"),
    )
    for w in _WORKERS:
        logger.info(
            "seat id=%s kind=%s provider=%s url=%s vnc_url=%s",
            w.id,
            w.kind,
            w.provider or "-",
            w.url,
            scrub_vnc_url(w.vnc_url),
        )
    yield
    stop.set()


app = FastAPI(
    title="Apron Gateway",
    version="0.5.0",
    description=(
        "Model-agnostic computer sessions (desktop or phone): lease a worker by kind, "
        "screenshot/act, soft-release (park warm), acquire or job_id-reattach, recycle to wipe. "
        "Inference stays outside — any agent can bind via this OpenAPI."
    ),
    lifespan=lifespan,
)


app.include_router(wallet_router)
app.include_router(billing_router)
app.include_router(admin_router)
app.include_router(usage_router)
app.include_router(recordings_router)
app.include_router(seats_router)
app.include_router(sessions_router)
app.include_router(keys_router)
app.include_router(tenants_router)
app.include_router(workspaces_router)


@app.middleware("http")
async def job_id_log(request: Request, call_next):
    job = request.headers.get("x-job-id")
    started = time.perf_counter()
    response: Response = await call_next(request)
    ms = (time.perf_counter() - started) * 1000
    if job:
        logger.info(
            "job_id=%s %s %s -> %s (%.1fms)",
            job,
            request.method,
            request.url.path,
            response.status_code,
            ms,
        )
    return response
