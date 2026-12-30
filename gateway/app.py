"""Apron Gateway — model-agnostic session lease + observe/act proxy."""

from __future__ import annotations

import base64
import concurrent.futures
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

import abuse as abuse_mod
import billing as billing_mod
import physical_phone_seats
import providers  # noqa: F401 — registers CloudPhoneProvider impls (phone-harness, …)
import seat_video
from abuse import (
    BUCKET_BILLING,
    BUCKET_GENERAL,
    BUCKET_OBSERVE,
    RateLimitConfig,
    SlidingWindowLimiter,
)
from billing import (
    TOPUP_METADATA_KIND,
    BillingError,
    InsufficientSeats,
    StripeAPIError,
    StripeClient,
    WebhookSignatureError,
    get_plan,
    list_plans,
    load_config_from_env,
    mark_api_key_revealed,
    parse_webhook_event,
    plan_id_from_subscription,
    provision_from_checkout_session,
    resize_tenant_plan,
    suspend_tenant,
)
from inventory import SeatKind, load_workers
from lease_state import LeaseStateStore
from pool import SeatPinError, SeatStateExport, SessionPool, WorkspaceStatus
from providers import registered_names
from providers.base import CloudPhoneProviderError
from recording import RecordingQuotaExceeded, RecordingStore, resolve_record_flag
from routes.billing import build_billing_router
from routes.wallet import build_wallet_router
from system_info import get_system_info
from tenancy import (
    TenantContext,
    filter_seats,
    load_registry_from_env,
    ops_context,
    oss_context,
)
from usage import MeterRules, UsageLedger, build_usage_report
from wallet import WalletLedger, WalletLedgerError, format_usd
from wallet_rating import WalletRates, charge_due
from wallet_topup import credit_wallet_topup
from watch_auth import (
    DEFAULT_CONTROL_CODE_TTL_SEC,
    DEFAULT_CONTROL_TTL_SEC,
    format_utc,
    generate_control_code,
    hash_control_code,
    scrub_vnc_url,
)
from workers import build_worker_factory
from workers.base import WorkerFactoryError
from workspace import (
    ReservedArtifactPath,
    WorkspaceNotFound,
    WorkspaceQuotaExceeded,
    WorkspaceStore,
)

logger = logging.getLogger("computer.gateway")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DEFAULT_TTL = int(os.environ.get("SESSION_TTL_SEC", "600"))
PARKED_TTL = int(os.environ.get("PARKED_TTL_SEC", "1800"))
PUBLIC_BASE = os.environ.get("GATEWAY_PUBLIC_BASE", "http://localhost:9000").rstrip("/")
API_TOKEN = os.environ.get("COMPUTER_API_TOKEN", "").strip()
_WORK_IO_TIMEOUT = 120.0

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
usage_ledger = UsageLedger.from_env()
# Prepaid wallet (Phase 5): off unless WALLET_ENABLED=1 → self-host unchanged.
wallet = WalletLedger.from_env()
wallet_rates = WalletRates.from_env() if wallet is not None else None
pool = SessionPool(
    _WORKERS,
    default_ttl_sec=DEFAULT_TTL,
    parked_ttl_sec=PARKED_TTL,
    worker_factory=_FACTORY,
    lease_state_store=_LEASE_STATE,
    usage_sink=usage_ledger.record if usage_ledger is not None else None,
)
if _LEASE_STATE is not None:
    # Restore reserved seats now; ephemeral rows stay deferred until k3s reconcile.
    pool.apply_lease_state()
recordings = RecordingStore()
workspaces = WorkspaceStore()

# Background workspace import (Phase 1b) — lease returns before copy finishes.
_workspace_import_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="ws-import"
)
_workspace_import_gens: dict[str, int] = {}
_workspace_import_gens_lock = threading.Lock()
try:
    tenants = load_registry_from_env()
except (OSError, ValueError, json.JSONDecodeError) as e:
    raise RuntimeError(f"invalid TENANTS_PATH: {e}") from e
if tenants is not None:
    for _t in tenants.iter_tenants():
        if _t.max_recording_bytes:
            recordings.set_quota_bytes(_t.id, _t.max_recording_bytes)
        # Reuse recording byte quota for durable workspaces when set (hosted).
        if _t.max_recording_bytes:
            workspaces.set_quota_bytes(_t.id, _t.max_recording_bytes)

# Hosted abuse rate limits (active when TENANTS_PATH is set; see require_tenant / billing).
rate_limiter = SlidingWindowLimiter(RateLimitConfig.from_env())

_security = HTTPBearer(auto_error=False)


def _client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    if request.client and request.client.host:
        return request.client.host
    return "_"


def _rate_limit_or_429(bucket: str, key: str) -> None:
    result = rate_limiter.check(bucket, key)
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


def _enforce_billing_ip_limit(request: Request) -> None:
    """Public billing routes: per-IP limit when tenancy (hosted) is on."""
    if tenants is None:
        return
    _rate_limit_or_429(BUCKET_BILLING, _client_ip(request))


def _finish_video(
    session_id: str,
    *,
    worker_url: str,
    handle: tuple[str, int | None] | None,
) -> None:
    """Stop the worker capture, pull the MP4, store it in RecordingStore.

    Non-fatal: any failure is logged and noted in the recording manifest so the
    lease/park/recycle still succeeds.
    """
    if not handle:
        return
    recording_id, fps = handle
    try:
        pulled = seat_video.stop_and_pull(worker_url, recording_id=recording_id)
    except seat_video.SeatVideoError as e:
        logger.warning(
            "video stop/pull failed session=%s worker=%s: %s",
            session_id,
            worker_url,
            e,
        )
        _note_video_error(session_id, str(e))
        seat_video.discard_on_worker(worker_url)
        return
    except Exception as e:
        logger.warning(
            "video stop/pull failed session=%s worker=%s: %s",
            session_id,
            worker_url,
            e,
        )
        _note_video_error(session_id, str(e))
        seat_video.discard_on_worker(worker_url)
        return
    try:
        recordings.put_video(
            session_id,
            pulled["data"],
            duration_ms=int(pulled.get("duration_ms") or 0),
            fps=int(fps or seat_video.record_video_fps()),
        )
    except RecordingQuotaExceeded as e:
        logger.warning(
            "video quota exceeded session=%s used=%s limit=%s",
            session_id,
            e.used,
            e.limit,
        )
        _note_video_error(session_id, "recording quota exceeded")
    except ValueError as e:
        logger.warning("video store failed session=%s: %s", session_id, e)
    except Exception as e:
        logger.warning("video store failed session=%s: %s", session_id, e)
        _note_video_error(session_id, str(e))
    finally:
        seat_video.discard_on_worker(worker_url)


def _finish_pending_videos() -> None:
    """Drain captures queued by lease-TTL park / sweep-expire (pull before reset).

    An ephemeral seat's factory handle rides on its finalize item: the pod is
    destroyed only after the pull has finished (and even if the pull failed).
    """
    for item in pool.drain_video_finalizes():
        try:
            _finish_video(
                item.session_id,
                worker_url=item.worker_url,
                handle=(item.recording_id, item.fps) if item.recording_id else None,
            )
        finally:
            pool.destroy_ephemeral(item.destroy_handle)


def _perform_seat_state_export(
    item: SeatStateExport,
) -> tuple[bool, str | None]:
    """Snapshot a worker's Firefox profile into its workspace (never raises)."""
    if item.tenant_id is not None and not workspaces.belongs_to_tenant(
        item.workspace_id, item.tenant_id
    ):
        return False, "workspace not accessible to tenant"
    try:
        status, data = pool.worker_post(
            item.worker_url,
            "/session/state/export",
            {},
            timeout=_WORK_IO_TIMEOUT,
        )
    except Exception as e:
        return False, f"worker export request failed: {e}"
    if status >= 400:
        return False, f"worker export failed status={status} detail={data}"
    if not isinstance(data, dict) or not isinstance(data.get("tar_b64"), str):
        return False, "worker export missing tar_b64"
    try:
        raw = base64.b64decode(data["tar_b64"])
    except Exception as e:
        return False, f"invalid tar_b64: {e}"
    sha = data.get("sha256") if isinstance(data.get("sha256"), str) else None
    version = data.get("format_version")
    try:
        fmt_version = int(version) if version is not None else 1
    except (TypeError, ValueError):
        fmt_version = 1
    try:
        workspaces.put_seat_state(
            item.workspace_id,
            raw,
            sha256=sha,
            format_version=fmt_version,
            partial=bool(data.get("partial")),
        )
    except (WorkspaceNotFound, WorkspaceQuotaExceeded, ValueError) as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)
    return True, None


def _finish_seat_state_exports() -> None:
    """Export snapshots queued by the parked-idle sweep, then destroy pods."""
    for item in pool.drain_seat_state_exports():
        try:
            ok, err = _perform_seat_state_export(item)
            if ok:
                logger.info(
                    "seat state exported session=%s workspace=%s",
                    item.session_id,
                    item.workspace_id,
                )
            else:
                logger.warning(
                    "seat state export failed session=%s workspace=%s: %s",
                    item.session_id,
                    item.workspace_id,
                    err,
                )
        finally:
            pool.destroy_ephemeral(item.destroy_handle)


def _finish_pending_watch_revocations() -> None:
    """Revoke watch view tokens queued by park / lease-TTL expiry (best effort)."""
    for item in pool.drain_watch_revocations():
        ok = pool.revoke_watch_token(item.worker_url, token=item.token)
        logger.info(
            "watch revocation session=%s worker=%s ok=%s",
            item.session_id,
            item.worker_url,
            ok,
        )


# Bounded round-robin cursor for reaper watch-token re-push probes.
_watch_repush_cursor = 0


def _repush_missing_watch_tokens(*, max_checks: int = 8) -> int:
    """Re-push view tokens lost by a restarted worker.

    Worker /health reports `watch_token_present` (Phase B). Missing field or
    unreachable health = unknown (old worker) → no action. Bounded per tick.
    """
    global _watch_repush_cursor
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
    if wallet is None or wallet_rates is None or usage_ledger is None:
        return
    now_mono = time.monotonic()
    if (
        _WALLET_CHARGE_LAST_MONO is not None
        and now_mono - _WALLET_CHARGE_LAST_MONO < wallet_rates.charge_interval_sec
    ):
        return
    _WALLET_CHARGE_LAST_MONO = now_mono
    try:
        charges = charge_due(
            wallet=wallet, usage=usage_ledger, rates=wallet_rates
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
    """One reaper tick: sweep parks, pull videos, finalize journals, TTL sweep."""
    # Lease TTL → park (no reset). Parked idle TTL → free + Firefox reset.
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


def _resume_pending_workspace_imports() -> None:
    """Re-queue imports left as importing after gateway restart."""
    pending = pool.sessions_needing_workspace_import()
    for sid, wid in pending:
        logger.info(
            "resume workspace import session=%s workspace=%s", sid, wid
        )
        _schedule_workspace_import(sid, wid)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    stop = threading.Event()
    t = threading.Thread(target=_reaper_loop, args=(stop,), daemon=True, name="lease-reaper")
    t.start()
    _resume_pending_workspace_imports()
    # Burst Jobs ∩ deferred LeaseState (reserved already applied at import).
    reconciled = False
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
    if tenants:
        logger.info(
            "tenancy enabled: %d tenants (ops key %s)",
            len(tenants.tenant_ids()),
            "set" if API_TOKEN else "unset",
        )
        _pb = PUBLIC_BASE.lower()
        if "localhost" in _pb or "127.0.0.1" in _pb:
            logger.warning(
                "TENANTS_PATH set but GATEWAY_PUBLIC_BASE=%s looks local — "
                "hosted customers need a public HTTPS origin (see docs/hosted.md)",
                PUBLIC_BASE,
            )
    elif not API_TOKEN:
        logger.warning("COMPUTER_API_TOKEN unset — gateway auth is disabled (dev only)")
    if billing_mod.billing_enabled():
        if load_config_from_env() is None:
            logger.warning(
                "STRIPE_SECRET_KEY set but billing config incomplete "
                "(webhook secret + success/cancel/portal URLs)"
            )
        elif tenants is None:
            logger.warning(
                "billing configured but TENANTS_PATH unset — "
                "/v1/billing/* will return 503 until tenancy is enabled"
            )
        else:
            logger.info("billing enabled (Stripe Checkout + webhook)")
    if tenants is not None:
        cfg = rate_limiter.config
        logger.info(
            "abuse limits: general_rpm=%s observe_rpm=%s billing_rpm=%s",
            cfg.general_rpm,
            cfg.observe_rpm,
            cfg.billing_rpm,
        )
    if usage_ledger is not None:
        logger.info("usage ledger enabled path=%s", usage_ledger.path)
    if wallet is not None:
        logger.info(
            "wallet ledger enabled path=%s charge_interval_sec=%s",
            wallet.path,
            wallet_rates.charge_interval_sec if wallet_rates else None,
        )
        if wallet_rates is not None and (
            wallet_rates.desktop_usd_per_hour == 0
            and wallet_rates.phone_usd_per_hour == 0
            and wallet_rates.storage_usd_per_gb_month == 0
        ):
            logger.warning(
                "wallet enabled but all WALLET_RATE_* are 0; usage will not be charged"
            )
    inv = os.environ.get("WORKER_INVENTORY_PATH", "").strip() or "(legacy WORKER_URLS)"
    logger.info(
        "gateway ready: %d workers, public_base=%s, inventory=%s, "
        "burst_backend=%s desktop_burst_max=%s phone_burst_max=%s",
        pool.worker_count,
        PUBLIC_BASE,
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


def require_tenant(
    request: Request,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_security)],
) -> TenantContext:
    """Resolve Bearer → TenantContext (OSS single-token or multi-tenant keys)."""
    token = ""
    if creds is not None and creds.scheme.lower() == "bearer":
        token = (creds.credentials or "").strip()

    if tenants is not None:
        if API_TOKEN and token == API_TOKEN:
            return ops_context()
        if token:
            ctx = tenants.authenticate_key(token)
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
                return ctx
        raise HTTPException(status_code=401, detail="invalid or missing bearer token")

    # OSS: optional single COMPUTER_API_TOKEN
    if not API_TOKEN:
        return oss_context()
    if token == API_TOKEN:
        return oss_context()
    raise HTTPException(status_code=401, detail="invalid or missing bearer token")


TenantDep = Annotated[TenantContext, Depends(require_tenant)]
# Backward-compatible alias for any external imports / older patches
AuthDep = TenantDep

# Prepaid wallet reads (GET /v1/wallet); lambdas so tests can patch the globals.
app.include_router(
    build_wallet_router(
        require_tenant=require_tenant,
        get_wallet=lambda: wallet,
        get_rates=lambda: wallet_rates,
    )
)

# Prepaid wallet top-up checkout (POST /v1/billing/topup); globals via lambdas.
app.include_router(
    build_billing_router(
        require_tenant=require_tenant,
        get_wallet=lambda: wallet,
        get_tenants=lambda: tenants,
        get_billing_config=lambda: load_config_from_env(),
    )
)


def _require_session_access(ctx: TenantContext, session_id: str) -> None:
    """Cross-tenant session ids look like missing (404)."""
    if ctx.is_ops:
        return
    if pool.session_tenant(session_id) != ctx.id:
        raise HTTPException(status_code=404, detail="session not found or expired")


def _require_seat_access(ctx: TenantContext, seat_id: str) -> None:
    if ctx.may_use_seat(seat_id):
        return
    raise HTTPException(status_code=404, detail="seat not found")


class LeaseRequest(BaseModel):
    agent_id: str | None = None
    job_id: str | None = None
    ttl_sec: int | None = Field(default=None, ge=30, le=86400)
    kind: SeatKind = Field(
        default="desktop",
        description="Seat kind to lease: desktop (default) or phone",
    )
    seat_id: str | None = Field(
        default=None,
        description=(
            "Exact seat pin. Required to use a physical phone seat; "
            "without it, kind=phone claims cloud seats only."
        ),
    )
    record: bool | None = Field(
        default=None,
        description=(
            "Opt-in session recording journal (screenshots/actions). "
            "When omitted, uses RECORD_SESSIONS_DEFAULT."
        ),
    )
    record_video: bool | None = Field(
        default=None,
        description=(
            "Desktop only: record the seat screen (worker-side ffmpeg x11grab) "
            "for each leased interval; stored under /v1/recordings/{id}/video. "
            "Default off."
        ),
    )
    workspace_id: str | None = Field(
        default=None,
        description=(
            "Desktop only: after a fresh free claim, stash this durable workspace and "
            "import into SEAT_WORK_DIR in the background (replace=true). "
            "Lease returns immediately with workspace_status=importing. "
            "Reattach (job_id / parked pin) skips import."
        ),
    )
    new_seat: bool = Field(
        default=False,
        description=(
            "Skip parked-seat reattach for job_id and claim a fresh seat "
            "(use with seat_id overrides or to force a clean seat)."
        ),
    )
    workspace_auto_export: bool = Field(
        default=False,
        description=(
            "When true with workspace_id on a fresh attach, mirror-export into that "
            "same id on soft park / recycle (never creates a new workspace)."
        ),
    )
    preserve_state: bool | None = Field(
        default=None,
        description=(
            "Desktop only, requires workspace_id: opt-in snapshot of the Firefox "
            "profile (cookies, logins, tabs) into the workspace on recycle / "
            "parked-idle sweep, restored on the next fresh lease of that workspace. "
            "Persists browser credentials in the workspace — off by default."
        ),
    )
    seat_work_max_bytes: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Desktop: require a seat whose SEAT_WORK_MAX_BYTES capacity is at least "
            "this large. Undersized warm seats are skipped; may lease-burst with "
            "injected SEAT_WORK_MAX_BYTES when burst is enabled."
        ),
    )


class LeaseResponse(BaseModel):
    session_id: str
    api_base: str
    vnc_url: str
    vnc_token: str | None = None
    vnc_token_expires_at: datetime | None = None
    expires_at: datetime
    kind: SeatKind = "desktop"
    seat_id: str | None = None
    agent_id: str | None = None
    job_id: str | None = None
    recording: bool = False
    record_video: bool = False
    workspace_id: str | None = None
    workspace_status: WorkspaceStatus = "none"
    preserve_state: bool = False
    seat_state_status: str = "none"
    seat_work_max_bytes: int | None = None


class HeartbeatRequest(BaseModel):
    ttl_sec: int | None = Field(default=None, ge=30, le=86400)


class AcquireRequest(BaseModel):
    ttl_sec: int | None = Field(default=None, ge=30, le=86400)
    agent_id: str | None = None


class ActionBody(BaseModel):
    type: str
    x: int | None = None
    y: int | None = None
    x1: int | None = None
    y1: int | None = None
    x2: int | None = None
    y2: int | None = None
    text: str | None = None
    direction: str = "down"
    amount: int = 3
    duration_ms: int | None = None
    settle_ms: int | None = None
    package: str | None = None
    uri: str | None = None
    ref: str | None = None


class UtilityBody(BaseModel):
    """Kimoyo-shaped seat utilities (desktop spike). Phone → 404."""

    op: str
    query: str | None = None
    tool: str | None = None
    argv: list[str] | None = None
    args: dict[str, Any] | None = None


def _api_base(session_id: str) -> str:
    return f"{PUBLIC_BASE}/v1/sessions/{session_id}"


def _lease_response(info) -> LeaseResponse:
    status = getattr(info, "workspace_status", None) or "none"
    if status not in ("none", "importing", "ready", "failed"):
        status = "none"
    seat_status = getattr(info, "seat_state_status", None) or "none"
    if seat_status not in ("none", "restoring", "ready", "error"):
        seat_status = "none"
    return LeaseResponse(
        session_id=info.session_id,
        api_base=_api_base(info.session_id),
        vnc_url=info.vnc_url,
        vnc_token=getattr(info, "vnc_token", None),
        vnc_token_expires_at=getattr(info, "vnc_token_expires_at", None),
        expires_at=info.expires_at,
        kind=info.kind,
        seat_id=info.seat_id or None,
        agent_id=info.agent_id,
        job_id=info.job_id,
        recording=bool(getattr(info, "recording", False)),
        record_video=bool(getattr(info, "record_video", False)),
        workspace_id=getattr(info, "workspace_id", None) or None,
        workspace_status=status,  # type: ignore[arg-type]
        preserve_state=bool(getattr(info, "preserve_state", False)),
        seat_state_status=seat_status,
        seat_work_max_bytes=getattr(info, "seat_work_max_bytes", None),
    )


def _push_watch_token_values(
    *,
    session_id: str,
    seat_id: str | None,
    worker_base_url: str,
    kind: str | None,
    token: str | None,
    expires_at: datetime | None,
) -> bool:
    """Push a desktop view token; best effort (pool logs failures)."""
    if kind != "desktop" or not token:
        return False
    ok = pool.push_watch_token(worker_base_url, token, expires_at)
    if ok:
        logger.info(
            "watch token pushed session=%s seat=%s expires_at=%s",
            session_id,
            seat_id,
            format_utc(expires_at),
        )
    return ok


def _push_lease_watch_token(info) -> bool:
    """Push per-lease desktop view token synchronously before returning a lease.

    The worker also enforces the absolute `vnc_token_expires_at` and the reaper
    re-pushes if a worker restarted.
    """
    return _push_watch_token_values(
        session_id=info.session_id,
        seat_id=getattr(info, "seat_id", None),
        worker_base_url=info.worker_base_url,
        kind=getattr(info, "kind", None),
        token=getattr(info, "vnc_token", None),
        expires_at=getattr(info, "vnc_token_expires_at", None),
    )


def _push_slot_watch_token(slot) -> bool:
    return _push_watch_token_values(
        session_id=getattr(slot, "session_id", None) or "-",
        seat_id=getattr(slot, "seat_id", None),
        worker_base_url=slot.base_url,
        kind=getattr(slot, "kind", None),
        token=getattr(slot, "vnc_token", None),
        expires_at=getattr(slot, "vnc_token_expires_at", None),
    )


def _cancel_workspace_import(session_id: str) -> None:
    """Invalidate in-flight background import for this session."""
    with _workspace_import_gens_lock:
        _workspace_import_gens[session_id] = (
            _workspace_import_gens.get(session_id, 0) + 1
        )


def _schedule_workspace_import(session_id: str, workspace_id: str) -> None:
    """Start background import; ignore completion if session was recycled/cancelled."""
    with _workspace_import_gens_lock:
        gen = _workspace_import_gens.get(session_id, 0) + 1
        _workspace_import_gens[session_id] = gen

    def _run() -> None:
        try:
            # allow_parked: soft-park mid-import / restart resume must still finish.
            _import_workspace_to_session(
                session_id, workspace_id, replace=True, allow_parked=True
            )
        except HTTPException as e:
            with _workspace_import_gens_lock:
                if _workspace_import_gens.get(session_id) != gen:
                    return
            logger.warning(
                "workspace import failed session=%s workspace=%s status=%s detail=%s",
                session_id,
                workspace_id,
                e.status_code,
                e.detail,
            )
            pool.set_workspace_status(session_id, "failed")
            _abort_fresh_lease(session_id)
            return
        except Exception as e:
            with _workspace_import_gens_lock:
                if _workspace_import_gens.get(session_id) != gen:
                    return
            logger.warning(
                "workspace import failed session=%s workspace=%s: %s",
                session_id,
                workspace_id,
                e,
            )
            pool.set_workspace_status(session_id, "failed")
            _abort_fresh_lease(session_id)
            return

        with _workspace_import_gens_lock:
            if _workspace_import_gens.get(session_id) != gen:
                return
        if pool.set_workspace_status(session_id, "ready"):
            logger.info(
                "workspace import ready session=%s workspace=%s",
                session_id,
                workspace_id,
            )

    _workspace_import_pool.submit(_run)


def _prepare_seat(session_id: str, workspace_id: str | None) -> None:
    """Restore profile (fail-open), start Firefox, import workspace work dir.

    Raises HTTPException when `begin` or the work-dir import fails (fail-closed
    recycle via `_abort_fresh_lease`). Profile restore failures are logged and
    the fresh profile is used instead.
    """
    restored = False
    restore_attempted = False
    if workspace_id:
        try:
            got = workspaces.get_seat_state(workspace_id)
        except Exception as e:
            logger.warning(
                "seat state read failed session=%s workspace=%s: %s",
                session_id,
                workspace_id,
                e,
            )
            got = None
        if got is not None:
            raw, _entry = got
            restore_attempted = True
            tar_b64 = base64.b64encode(raw).decode("ascii")
            try:
                status, data = pool.proxy_post(
                    session_id,
                    "/session/state/import",
                    {"tar_b64": tar_b64},
                    timeout=_WORK_IO_TIMEOUT,
                    allow_parked=True,
                )
                if status >= 400:
                    raise RuntimeError(f"worker status={status} detail={data}")
                restored = True
            except Exception as e:
                logger.warning(
                    "seat state restore failed (fail-open) session=%s workspace=%s: %s",
                    session_id,
                    workspace_id,
                    e,
                )
    if restore_attempted and not restored:
        pool.set_seat_state_status(session_id, "error")

    begin_body: dict[str, Any] = {}
    slot = pool.held_worker(session_id)
    if (
        slot is not None
        and slot.kind == "desktop"
        and slot.vnc_token
        and slot.vnc_token_expires_at is not None
    ):
        begin_body = {
            "vnc_token": slot.vnc_token,
            "vnc_token_expires_at": format_utc(slot.vnc_token_expires_at),
        }
    status, data = pool.proxy_post(
        session_id,
        "/session/begin",
        begin_body,
        timeout=_WORK_IO_TIMEOUT,
        allow_parked=True,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if not isinstance(data, dict) or data.get("ok") is False:
        raise HTTPException(status_code=502, detail="worker begin failed")

    if workspace_id:
        _import_workspace_to_session(
            session_id, workspace_id, replace=True, allow_parked=True
        )
    if restored:
        pool.set_seat_state_status(session_id, "ready")
    elif not restore_attempted:
        pool.set_seat_state_status(session_id, "none")


def _schedule_prepare_seat(session_id: str, workspace_id: str | None) -> None:
    """Async fresh-claim prepare (state restore + begin + workspace import)."""
    with _workspace_import_gens_lock:
        gen = _workspace_import_gens.get(session_id, 0) + 1
        _workspace_import_gens[session_id] = gen

    def _fail(status: int | None, detail: Any, error: str | None) -> None:
        with _workspace_import_gens_lock:
            if _workspace_import_gens.get(session_id) != gen:
                return
        if status is not None:
            logger.warning(
                "seat prepare failed session=%s workspace=%s status=%s detail=%s",
                session_id,
                workspace_id,
                status,
                detail,
            )
        else:
            logger.warning(
                "seat prepare failed session=%s workspace=%s: %s",
                session_id,
                workspace_id,
                error,
            )
        if workspace_id:
            pool.set_workspace_status(session_id, "failed")
        else:
            pool.set_seat_state_status(session_id, "error")
        _abort_fresh_lease(session_id)

    def _run() -> None:
        try:
            _prepare_seat(session_id, workspace_id)
        except HTTPException as e:
            _fail(e.status_code, e.detail, None)
            return
        except Exception as e:
            _fail(None, None, str(e))
            return
        with _workspace_import_gens_lock:
            if _workspace_import_gens.get(session_id) != gen:
                return
        if workspace_id and pool.set_workspace_status(session_id, "ready"):
            logger.info(
                "workspace import ready session=%s workspace=%s",
                session_id,
                workspace_id,
            )

    _workspace_import_pool.submit(_run)


def _abort_fresh_lease(session_id: str) -> None:
    """Fail-closed: recycle a just-claimed seat after attach/import failure."""
    _cancel_workspace_import(session_id)
    held = pool.held_worker(session_id)
    video = pool.take_video_recording(session_id) if held else None
    worker_url = pool.recycle(session_id)
    if worker_url:
        try:
            _finish_video(session_id, worker_url=worker_url, handle=video)
            _finish_pending_videos()
        finally:
            pool.flush_pending_destroys()
    try:
        _finalize_recording(session_id)
    except Exception:
        pass
    if worker_url:
        try:
            pool.reset_worker(worker_url, hard=True)
        except Exception as e:
            logger.warning(
                "reset after failed workspace attach session=%s: %s", session_id, e
            )


def _require_workspace_ready(session_id: str) -> None:
    """Block act/utility/workspace I/O while async import is in flight."""
    status = pool.get_workspace_status(session_id)
    if status == "importing":
        raise HTTPException(
            status_code=409,
            detail={
                "ok": False,
                "error": "workspace import still in progress",
                "code": "workspace_not_ready",
                "workspace_status": status,
            },
        )


def _import_workspace_to_session(
    session_id: str,
    workspace_id: str,
    *,
    replace: bool = True,
    allow_parked: bool = False,
) -> dict[str, Any]:
    """Push workspace artifacts into the seat work dir. Raises HTTPException."""
    meta = workspaces.get(workspace_id)
    if not meta:
        raise HTTPException(status_code=404, detail="workspace not found")

    files_out: list[dict[str, Any]] = []
    for art in meta.get("artifacts") or []:
        if not isinstance(art, dict):
            continue
        path = art.get("path")
        if not isinstance(path, str):
            continue
        got = workspaces.get_artifact(workspace_id, path)
        if got is None:
            continue
        raw, ctype = got
        files_out.append(
            {
                "path": path,
                "content_b64": base64.b64encode(raw).decode("ascii"),
                "content_type": ctype,
            }
        )

    status, data = pool.proxy_post(
        session_id,
        "/work/import",
        {"files": files_out, "replace": replace},
        timeout=_WORK_IO_TIMEOUT,
        allow_parked=allow_parked,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="worker import failed")
    return data


def _mirror_export_session_to_workspace(
    session_id: str,
    workspace_id: str,
    *,
    allow_parked: bool = False,
) -> dict[str, Any]:
    """Mirror seat work dir into an existing workspace. Raises HTTPException."""
    status, data = pool.proxy_get(
        session_id,
        "/work/export",
        timeout=_WORK_IO_TIMEOUT,
        allow_parked=allow_parked,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="worker export failed")
    files = data.get("files")
    if not isinstance(files, list):
        raise HTTPException(status_code=502, detail="worker export missing files")

    meta = workspaces.get(workspace_id)
    if not meta:
        raise HTTPException(status_code=404, detail="workspace not found")

    mirror_files: list[tuple[str, bytes, str]] = []
    for item in files:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        b64 = item.get("content_b64")
        if not isinstance(path, str) or not isinstance(b64, str):
            continue
        raw = base64.b64decode(b64)
        ctype = str(item.get("content_type") or "application/octet-stream")
        mirror_files.append((path, raw, ctype))
    try:
        meta = workspaces.mirror_artifacts(workspace_id, mirror_files)
    except WorkspaceQuotaExceeded as e:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "workspace_quota_exceeded",
                "message": str(e),
                "used_bytes": e.used,
                "max_bytes": e.limit,
            },
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except WorkspaceNotFound:
        raise HTTPException(status_code=404, detail="workspace not found") from None

    return {
        "ok": True,
        "workspace": meta,
        "exported_files": len(files),
        "seat_work": data.get("seat_work"),
    }


def _maybe_auto_export_workspace(session_id: str) -> None:
    """Best-effort mirror into attached workspace before park/recycle."""
    wid, auto = pool.get_workspace_attach(session_id)
    if not auto or not wid:
        return
    status = pool.get_workspace_status(session_id)
    if status == "importing":
        logger.info(
            "workspace auto-export skipped (still importing) session=%s workspace=%s",
            session_id,
            wid,
        )
        return
    try:
        _mirror_export_session_to_workspace(
            session_id, wid, allow_parked=True
        )
        logger.info(
            "workspace auto-export session=%s workspace=%s", session_id, wid
        )
    except HTTPException as e:
        logger.warning(
            "workspace auto-export failed session=%s workspace=%s status=%s detail=%s",
            session_id,
            wid,
            e.status_code,
            e.detail,
        )
    except Exception as e:
        logger.warning(
            "workspace auto-export failed session=%s workspace=%s: %s",
            session_id,
            wid,
            e,
        )


def _start_recording_for_lease(
    info, *, record: bool | None, tenant_id: str | None = None
) -> bool:
    """Create journal + set slot flag when record resolves true. Returns recording on."""
    if not resolve_record_flag(record):
        pool.set_recording(info.session_id, False)
        return False
    try:
        recordings.start(
            info.session_id,
            kind=info.kind,
            seat_id=info.seat_id or None,
            agent_id=info.agent_id,
            job_id=info.job_id,
            tenant_id=tenant_id,
        )
    except RecordingQuotaExceeded as e:
        logger.warning(
            "recording quota session=%s tenant=%s used=%s limit=%s",
            info.session_id,
            tenant_id,
            e.used,
            e.limit,
        )
        pool.set_recording(info.session_id, False)
        return False
    except ValueError as e:
        logger.warning("recording start failed session=%s: %s", info.session_id, e)
        pool.set_recording(info.session_id, False)
        return False
    pool.set_recording(info.session_id, True)
    return True


def _note_video_error(session_id: str, error: str) -> None:
    """Best-effort: expose a non-fatal video failure in the recording manifest."""
    try:
        recordings.note_video_error(session_id, error)
    except Exception as e:
        logger.warning("video error note failed session=%s: %s", session_id, e)


def _ensure_recording_entry(info, *, tenant_id: str | None) -> bool:
    """Ensure a recording manifest exists (shared id with the journal when on)."""
    if recordings.get(info.session_id) is not None:
        return True
    try:
        recordings.start(
            info.session_id,
            kind=info.kind,
            seat_id=info.seat_id or None,
            agent_id=info.agent_id,
            job_id=info.job_id,
            tenant_id=tenant_id,
        )
        return True
    except RecordingQuotaExceeded as e:
        logger.warning(
            "video recording quota session=%s tenant=%s used=%s limit=%s",
            info.session_id,
            tenant_id,
            e.used,
            e.limit,
        )
    except ValueError as e:
        logger.warning(
            "video recording start failed session=%s: %s", info.session_id, e
        )
    return False


def _start_video_for_lease(
    info, *, requested: bool | None, tenant_id: str | None = None
) -> bool:
    """Start worker screen capture when record_video resolves true. Non-fatal."""
    session_id = info.session_id
    if requested is not None:
        pool.set_video_requested(session_id, bool(requested))
        want = bool(requested)
    else:
        # Reattach / acquire: keep the session's prior record_video opt-in.
        want = pool.get_video_requested(session_id)
    if not want:
        return False
    if info.kind != "desktop":
        logger.warning(
            "record_video is desktop-only session=%s kind=%s",
            session_id,
            info.kind,
        )
        if recordings.get(session_id) is not None:
            _note_video_error(session_id, "video recording is desktop-only")
        return False
    if not _ensure_recording_entry(info, tenant_id=tenant_id):
        return False
    fps = seat_video.record_video_fps()
    try:
        started = seat_video.start_on_worker(
            info.worker_base_url,
            fps=fps,
            max_sec=seat_video.record_video_max_sec(),
            max_bytes=seat_video.record_video_max_bytes(),
        )
    except seat_video.SeatVideoError as e:
        logger.warning(
            "video start failed session=%s seat=%s: %s",
            session_id,
            info.seat_id,
            e,
        )
        _note_video_error(session_id, str(e))
        return False
    except Exception as e:
        logger.warning("video start failed session=%s: %s", session_id, e)
        _note_video_error(session_id, str(e))
        return False
    pool.set_video_recording(
        session_id,
        started["recording_id"],
        fps=int(started.get("fps") or fps),
    )
    return True


def _finalize_recording(session_id: str) -> None:
    pool.set_recording(session_id, False)
    recordings.finalize(session_id)


def _sync_tenant_recording_quotas() -> None:
    """Refresh RecordingStore quotas from the live tenant registry."""
    if tenants is None:
        return
    for t in tenants.iter_tenants():
        recordings.set_quota_bytes(t.id, t.max_recording_bytes)


def _require_billing_config():
    cfg = load_config_from_env()
    if cfg is None:
        raise HTTPException(status_code=404, detail="billing not configured")
    return cfg


def _require_billing_tenants():
    if tenants is None:
        raise HTTPException(
            status_code=503,
            detail="tenancy required for billing (set TENANTS_PATH)",
        )
    return tenants


class BillingCheckoutRequest(BaseModel):
    email: str
    plan: str = Field(description="starter | pro")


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


# --- Embedded read-only admin UI (/admin) -----------------------------------

_ADMIN_DIR = (Path(__file__).resolve().parent / "admin").resolve()
_ADMIN_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)
# Whitelist: only these files under gateway/admin/ are reachable via /admin/<file>.
_ADMIN_ASSETS: dict[str, tuple[str, str]] = {
    "index.html": ("index.html", "text/html; charset=utf-8"),
    "app.js": ("app.js", "application/javascript; charset=utf-8"),
    "styles.css": ("styles.css", "text/css; charset=utf-8"),
}


def admin_ui_enabled() -> bool:
    """True unless ADMIN_UI is 0/false/off (read per request; default enabled)."""
    raw = os.environ.get("ADMIN_UI", "1").strip().lower()
    return raw not in ("0", "false", "off")


def _admin_headers() -> dict[str, str]:
    return {
        "Content-Security-Policy": _ADMIN_CSP,
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }


def _admin_file_response(asset: str) -> FileResponse:
    filename, media_type = _ADMIN_ASSETS[asset]
    path = (_ADMIN_DIR / filename).resolve()
    if path.parent != _ADMIN_DIR or not path.is_file():
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(path, media_type=media_type, headers=_admin_headers())


@app.get("/admin", include_in_schema=False)
@app.get("/admin/", include_in_schema=False)
def admin_index():
    """Serve the static admin shell (no data, no token; assets load same-origin)."""
    if not admin_ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    return _admin_file_response("index.html")


@app.get("/admin/{asset_path:path}", include_in_schema=False)
def admin_asset(asset_path: str):
    """Serve whitelisted admin assets; anything else (incl. traversal) → 404."""
    if not admin_ui_enabled():
        raise HTTPException(status_code=404, detail="Not Found")
    asset = asset_path or ""
    if (
        not asset
        or "/" in asset
        or "\\" in asset
        or ".." in asset
        or "%" in asset
        or asset not in _ADMIN_ASSETS
    ):
        raise HTTPException(status_code=404, detail="Not Found")
    return _admin_file_response(asset)


@app.get("/health", tags=["ops"])
def health():
    return {
        "ok": True,
        "service": "computer-gateway",
        "workers": pool.worker_count,
        "leased": pool.leased_count(),
        "parked": pool.parked_count(),
        "free": pool.free_count(),
    }


@app.get("/v1/seats", tags=["ops"])
def list_seats(
    ctx: TenantDep,
    device_status: Annotated[
        bool,
        Query(
            description=(
                "If true, probe each phone seat's /device and add device_ready / "
                "device_state / device_serial (live adb). Default true."
            ),
        ),
    ] = True,
):
    """Per-worker inventory: state, session_id, vnc_url, job_id (for Desk inspect/recycle).

    Phone seats include bound_serial. With device_status=1 (default), also live
    device_ready — use GET /v1/seats/{id}/device for a single-seat preflight.
    """
    seats = filter_seats(ctx, pool.list_seats())
    body: dict = {
        "ok": True,
        "workers": pool.worker_count,
        "free": pool.free_count(),
        "leased": pool.leased_count(),
        "parked": pool.parked_count(),
        "seats": seats,
    }
    if device_status:
        summary = physical_phone_seats.enrich_seats_device_status(seats)
        body["physical_phones"] = summary
        # Hydrate gateway bound_serial from live probe when present.
        for seat in seats:
            if seat.get("kind") != "phone":
                continue
            serial = seat.get("device_serial")
            if serial and seat.get("device_ready"):
                pool.set_seat_bound_serial(str(seat["id"]), str(serial))
                seat["bound_serial"] = serial
    return body


class SeatBindBody(BaseModel):
    """Bind a phone seat to a USB serial or wireless adb target."""

    serial: str | None = Field(
        default=None,
        description="adb serial (USB id or ip:port after connect)",
    )
    connect: str | None = Field(
        default=None,
        description="Optional wireless/cloud host:port — runs adb connect, then binds",
    )
    unlock: str | None = Field(
        default=None,
        description="Optional vendor unlock after connect (e.g. Phone Harness shell unlock code)",
    )


class SeatPairBody(BaseModel):
    """Wireless debugging pair (adb pair) for a physical phone seat."""

    connect: str = Field(
        description="Pairing host:port from the phone's 'Pair device with pairing code' sheet",
    )
    code: str = Field(
        description="6-digit wireless debugging pairing code",
    )


@app.get("/v1/seats/{seat_id}/devices", tags=["ops"])
def seat_devices(seat_id: str, ctx: TenantDep):
    """List adb devices visible to a phone seat (Desk bind UI)."""
    _require_seat_access(ctx, seat_id)
    slot = pool.get_seat(seat_id)
    if not slot:
        raise HTTPException(status_code=404, detail="seat not found")
    if slot.kind != "phone":
        raise HTTPException(status_code=400, detail="only phone seats expose devices")
    status, data = pool.seat_proxy_get(seat_id, "/devices")
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if isinstance(data, dict):
        # Hydrate gateway slot from worker (survives gateway recreate).
        bound = data.get("bound_serial")
        if bound:
            pool.set_seat_bound_serial(seat_id, str(bound))
        slot = pool.get_seat(seat_id) or slot
        data = {
            **data,
            "seat_id": seat_id,
            "vnc_url": pool.effective_vnc(slot),
            "state": slot.state,
        }
    return data


@app.get("/v1/seats/{seat_id}/device", tags=["ops"])
def seat_device(seat_id: str, ctx: TenantDep):
    """Current bind status for a phone seat (authoritative physical preflight).

    Prefer this before leasing a pinned physical seat: selected.state should be
    'device'. For a fleet glance, GET /v1/seats?device_status=1.
    """
    _require_seat_access(ctx, seat_id)
    slot = pool.get_seat(seat_id)
    if not slot:
        raise HTTPException(status_code=404, detail="seat not found")
    if slot.kind != "phone":
        raise HTTPException(status_code=400, detail="only phone seats expose device status")
    status, data = pool.seat_proxy_get(seat_id, "/device")
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if isinstance(data, dict):
        bound = data.get("bound_serial")
        if bound:
            pool.set_seat_bound_serial(seat_id, str(bound))
        slot = pool.get_seat(seat_id) or slot
        data = {
            **data,
            "seat_id": seat_id,
            "bound_serial": slot.bound_serial or data.get("bound_serial"),
            "vnc_url": pool.effective_vnc(slot),
            "state": slot.state,
        }
    return data


class DeviceRegisterBody(BaseModel):
    """Register a physical phone onto a free reserved seat (ops / Desk)."""

    serial: str | None = Field(
        default=None,
        description="adb serial (USB id or ip:port after connect)",
    )
    connect: str | None = Field(
        default=None,
        description="Wireless adb host:port — runs adb connect, then binds",
    )
    unlock: str | None = Field(
        default=None,
        description="Optional unlock after connect (usually omitted for physical)",
    )
    seat_id: str | None = Field(
        default=None,
        description="Optional exact physical seat; otherwise first free unbound phone seat",
    )


@app.post("/v1/devices/register", tags=["ops"])
def devices_register(body: DeviceRegisterBody, ctx: TenantDep):
    """Bind a physical device to a free phone seat; return seat_id for lease pin.

    Prefers a free unbound physical seat. If none and PHONE_WARM_SPAWN_MAX>0 with a
    WorkerFactory backend, spawns a warm reserved phone worker then binds.
    Human Allow once on first ADB trust. Pipeline leases with seat_id pin.
    """
    pin = (body.seat_id or "").strip() or None
    if pin:
        _require_seat_access(ctx, pin)
    elif not ctx.is_ops:
        # Customers must pin a seat in their allowlist; ops may pick any free seat.
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "seat_id required for non-ops tenants",
                "code": "seat_id_required",
            },
        )
    if not (body.serial or "").strip() and not (body.connect or "").strip():
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "serial and/or connect required",
                "code": "missing_target",
            },
        )
    status, data = pool.register_physical_device(
        serial=(body.serial or "").strip() or None,
        connect=(body.connect or "").strip() or None,
        unlock=(body.unlock or "").strip() or None,
        seat_id=pin,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


class DeviceUnregisterBody(BaseModel):
    seat_id: str = Field(description="Warm-spawned physical seat to destroy")


@app.post("/v1/devices/unregister", tags=["ops"])
def devices_unregister(body: DeviceUnregisterBody, ctx: TenantDep):
    """Destroy a register-spawned warm physical seat (unbind + WorkerFactory.destroy).

    Inventory Compose seats are not removed — use POST /v1/seats/{id}/unbind instead.
    """
    sid = (body.seat_id or "").strip()
    _require_seat_access(ctx, sid)
    status, data = pool.unregister_physical_device(sid)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


@app.post("/v1/seats/{seat_id}/pair", tags=["ops"])
def seat_pair(seat_id: str, body: SeatPairBody, ctx: TenantDep):
    """Wireless debugging pair (adb pair) using the phone worker's ~/.android keys.

    Open "Pair device with pairing code" on the phone, pass that ephemeral
    host:port + 6-digit code here, then POST /v1/seats/{id}/bind with the main
    Wireless debugging IP & port. Refused on cloud seats and while leased.
    """
    _require_seat_access(ctx, seat_id)
    status, data = pool.pair_phone_seat(
        seat_id,
        connect=(body.connect or "").strip(),
        code=(body.code or "").strip(),
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


@app.post("/v1/seats/{seat_id}/bind", tags=["ops"])
def seat_bind(seat_id: str, body: SeatBindBody, ctx: TenantDep):
    """Bind a phone seat to a device without recreating containers.

    Human must tap Allow / Authorize on the phone the first time this host's
    adb keys appear (Compose mounts ~/.android into phone-1 + scrcpy-web).
    For Wireless debugging first trust, prefer POST /v1/seats/{id}/pair first.
    Refuses while the seat is leased. Prefer POST /v1/devices/register when
    Desk should pick a free seat and return seat_id for the agent pin.
    """
    _require_seat_access(ctx, seat_id)
    if not (body.serial or "").strip() and not (body.connect or "").strip():
        raise HTTPException(status_code=400, detail="serial and/or connect required")
    status, data = pool.bind_phone_seat(
        seat_id,
        serial=(body.serial or "").strip() or None,
        connect=(body.connect or "").strip() or None,
        unlock=(body.unlock or "").strip() or None,
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


@app.post("/v1/seats/{seat_id}/unbind", tags=["ops"])
def seat_unbind(seat_id: str, ctx: TenantDep):
    """Clear runtime bind; fall back to ADB_SERIAL env on the phone worker."""
    _require_seat_access(ctx, seat_id)
    status, data = pool.unbind_phone_seat(seat_id)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    return data


@app.get("/ready", tags=["ops"])
def ready():
    """200 when at least one worker is free and a healthy worker exists."""
    free = pool.free_count()
    healthy = any(pool.worker_healthy(u) for u in pool.worker_urls())
    accept_new = free > 0 and healthy
    body = {
        "ok": accept_new,
        "healthy_workers": healthy,
        "free": free,
        "free_desktop": pool.free_count_for("desktop"),
        "free_phone": pool.free_count_for("phone"),
        "leased": pool.leased_count(),
        "parked": pool.parked_count(),
    }
    if not accept_new:
        return JSONResponse(status_code=503, content=body)
    return body


@app.get("/v1/system-info", tags=["ops"])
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
        api_token=API_TOKEN,
        workspace_store=workspaces,
        recording_store=recordings,
        rate_limiter=rate_limiter,
        pool=pool,
    )


@app.post("/v1/sessions", response_model=LeaseResponse, tags=["sessions"])
def create_session(
    ctx: TenantDep,
    body: LeaseRequest = LeaseRequest(),
    x_job_id: Annotated[str | None, Header()] = None,
):
    """Lease a free worker of the requested kind, or reattach a parked seat when job_id matches.

    Phone without seat_id uses cloud seats only; pass seat_id to pin a physical (or any) seat.
    Optional workspace_id (desktop): background import after a fresh free claim;
    lease returns with workspace_status=importing (fail-closed recycle if import fails).
    """
    job_id = body.job_id or x_job_id
    kind: SeatKind = body.kind
    workspace_id = (body.workspace_id or "").strip() or None
    preserve_state = bool(body.preserve_state) if body.preserve_state is not None else False
    if workspace_id and kind == "phone":
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "workspace_id is desktop-only",
                "code": "workspace_phone_unsupported",
            },
        )
    if preserve_state and kind == "phone":
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "preserve_state is desktop-only",
                "code": "preserve_state_phone_unsupported",
            },
        )
    if preserve_state and not workspace_id:
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "preserve_state requires workspace_id",
                "code": "preserve_state_requires_workspace",
            },
        )
    # Validate workspace before claim so we do not burn a seat on 404.
    if workspace_id:
        _require_workspace_access(ctx, workspace_id)
        if not workspaces.get(workspace_id):
            raise HTTPException(status_code=404, detail="workspace not found")
    allowed = ctx.allowed_seat_ids()
    tenant_id = None if ctx.is_ops else ctx.id
    parked_ttl_sec = None if ctx.is_ops else ctx.parked_ttl_sec
    ttl_sec = ctx.clamp_ttl_sec(body.ttl_sec)
    if (
        tenant_id
        and ctx.max_concurrent_leases is not None
        and not pool.tenant_lease_is_reattach(
            tenant_id, kind=kind, job_id=job_id, seat_id=body.seat_id
        )
        and pool.tenant_held_count(tenant_id) >= ctx.max_concurrent_leases
    ):
        raise HTTPException(
            status_code=429,
            detail={
                "ok": False,
                "error": "tenant concurrent lease cap reached",
                "code": "tenant_lease_cap",
                "tenant_id": tenant_id,
                "held": pool.tenant_held_count(tenant_id),
                "max_concurrent_leases": ctx.max_concurrent_leases,
            },
        )
    # Prepaid wallet gate: block new leases below the reserve. Ops / OSS /
    # self-host (wallet off), tenants without wallet activity, and parked-seat
    # reattach are exempt; running leases are never killed.
    if wallet is not None and tenant_id:
        try:
            balance, has_wallet_activity = wallet.balance_and_activity(tenant_id)
        except WalletLedgerError as e:
            logger.warning("wallet unavailable for lease gate: %s", e)
            raise HTTPException(
                status_code=503,
                detail={
                    "ok": False,
                    "error": "wallet ledger unavailable",
                    "code": "wallet_unavailable",
                },
            ) from e
        if ctx.shared_pool or has_wallet_activity:
            # Probe reattach only for enforced tenants (subscription tenants
            # with no wallet activity skip both the probe and the gate).
            if not pool.tenant_lease_is_reattach(
                tenant_id, kind=kind, job_id=job_id, seat_id=body.seat_id
            ):
                reserve = (
                    wallet_rates.min_lease_reserve_micro_usd()
                    if wallet_rates is not None
                    else 0
                )
                insufficient = (
                    balance < reserve if reserve > 0 else balance <= 0
                )
                if insufficient:
                    raise HTTPException(
                        status_code=402,
                        detail={
                            "ok": False,
                            "error": "insufficient balance",
                            "code": "insufficient_balance",
                            "balance_micro_usd": balance,
                            "balance_usd": format_usd(balance),
                            "reserve_usd": format_usd(reserve),
                            "topup_endpoint": f"{PUBLIC_BASE}/v1/billing/topup",
                        },
                    )
    try:
        info = pool.lease(
            agent_id=body.agent_id,
            job_id=job_id,
            ttl_sec=ttl_sec,
            kind=kind,
            seat_id=body.seat_id,
            allowed_seat_ids=allowed,
            tenant_id=tenant_id,
            parked_ttl_sec=parked_ttl_sec,
            seat_work_max_bytes=body.seat_work_max_bytes,
            workspace_id=workspace_id,
            new_seat=bool(body.new_seat),
            preserve_state=preserve_state,
        )
    except SeatPinError as e:
        status = {
            "seat_not_found": 404,
            "seat_kind_mismatch": 400,
            "seat_busy": 409,
            "seat_work_too_small": 400,
        }.get(e.code, 400)
        raise HTTPException(
            status_code=status,
            detail={
                "ok": False,
                "error": str(e),
                "kind": kind,
                "code": e.code,
                "seat_id": body.seat_id,
            },
        ) from e
    except CloudPhoneProviderError as e:
        detail: dict = {
            "ok": False,
            "error": str(e),
            "kind": kind,
            "code": e.code,
        }
        if e.retry_after_seconds is not None:
            detail["retry_after_seconds"] = e.retry_after_seconds
        raise HTTPException(status_code=503, detail=detail) from e
    except WorkerFactoryError as e:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": str(e),
                "kind": kind,
                "code": e.code or "burst_failed",
                "burst_max": pool.burst_max_for(kind),
                "burst_in_use": pool.burst_count_for(kind),
            },
        ) from e
    if not info:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": f"no free {kind} workers",
                "kind": kind,
                "free": pool.free_count(),
                "free_for_kind": pool.free_count_for(kind),
                "claimable_free_for_kind": pool.claimable_free_count_for(kind),
                "parked": pool.parked_count(),
                "burst_max": pool.burst_max_for(kind),
                "burst_in_use": pool.burst_count_for(kind),
            },
        )
    # Synchronous per-lease watch token push (before begin / lease response).
    if info.kind == "desktop":
        _push_lease_watch_token(info)
    recording = _start_recording_for_lease(
        info, record=body.record, tenant_id=tenant_id
    )
    info.recording = recording
    video_recording = _start_video_for_lease(
        info, requested=body.record_video, tenant_id=tenant_id
    )
    info.record_video = video_recording

    # Fresh free claim + workspace_id → stash + async prepare (do not block lease).
    if workspace_id and not info.reattached:
        pool.set_workspace_attach(
            info.session_id,
            workspace_id,
            auto_export=bool(body.workspace_auto_export),
            status="importing",
        )
        info.workspace_id = workspace_id
        info.workspace_auto_export = bool(body.workspace_auto_export)
        info.workspace_status = "importing"
    elif info.reattached:
        # Echo whatever survived park (LeaseState); ignore request workspace_id.
        attached, auto = pool.get_workspace_attach(info.session_id)
        info.workspace_id = attached
        info.workspace_auto_export = auto
        info.workspace_status = pool.get_workspace_status(info.session_id)
    if not info.reattached and info.kind == "desktop":
        # Lazy Firefox start + optional profile restore on every fresh desktop claim.
        initial_state_status = "none"
        if workspace_id:
            try:
                meta = workspaces.get(workspace_id) or {}
                if meta.get("seat_state"):
                    initial_state_status = "restoring"
            except Exception:
                pass
        pool.set_seat_state_status(info.session_id, initial_state_status)
        info.seat_state_status = initial_state_status
        _schedule_prepare_seat(info.session_id, workspace_id)

    logger.info(
        "leased session=%s kind=%s seat=%s agent=%s job=%s worker=%s recording=%s "
        "record_video=%s workspace=%s status=%s auto_export=%s preserve_state=%s "
        "seat_state=%s tenant=%s",
        info.session_id,
        info.kind,
        info.seat_id,
        info.agent_id,
        info.job_id,
        info.worker_base_url,
        recording,
        video_recording,
        info.workspace_id or "-",
        getattr(info, "workspace_status", "none"),
        info.workspace_auto_export,
        getattr(info, "preserve_state", False),
        getattr(info, "seat_state_status", "none"),
        tenant_id or "-",
    )
    return _lease_response(info)


@app.post("/v1/sessions/{session_id}/heartbeat", response_model=LeaseResponse, tags=["sessions"])
def heartbeat(session_id: str, ctx: TenantDep, body: HeartbeatRequest = HeartbeatRequest()):
    _require_session_access(ctx, session_id)
    info = pool.heartbeat(session_id, ttl_sec=ctx.clamp_ttl_sec(body.ttl_sec))
    if not info:
        raise HTTPException(status_code=404, detail="session not found or expired")
    if info.kind == "desktop" and getattr(info, "vnc_token", None):
        _push_lease_watch_token(info)
    return _lease_response(info)


@app.post("/v1/sessions/{session_id}/acquire", response_model=LeaseResponse, tags=["sessions"])
def acquire_session(
    session_id: str,
    ctx: TenantDep,
    body: AcquireRequest = AcquireRequest(),
):
    """Re-lease a parked desktop by session_id (serial same-job leases)."""
    _require_session_access(ctx, session_id)
    result = pool.acquire(
        session_id,
        ttl_sec=ctx.clamp_ttl_sec(body.ttl_sec),
        agent_id=body.agent_id,
    )
    if result.error == "not_found":
        raise HTTPException(status_code=404, detail="session not found or expired")
    if result.error == "already_leased":
        raise HTTPException(status_code=409, detail="session already leased")
    assert result.info is not None
    tenant_id = None if ctx.is_ops else ctx.id
    result.info.record_video = _start_video_for_lease(
        result.info, requested=None, tenant_id=tenant_id
    )
    _push_lease_watch_token(result.info)
    logger.info(
        "acquired session=%s worker=%s record_video=%s",
        session_id,
        result.info.worker_base_url,
        result.info.record_video,
    )
    return _lease_response(result.info)


@app.delete("/v1/sessions/{session_id}", tags=["sessions"])
def delete_session(
    session_id: str,
    ctx: TenantDep,
    recycle: Annotated[bool, Query(description="Wipe Firefox and free the worker")] = False,
    preserve_state: Annotated[
        bool | None,
        Query(
            description=(
                "Override the lease-time preserve_state flag for this recycle "
                "export (requires an attached workspace_id)"
            )
        ),
    ] = None,
):
    """Soft release parks the warm seat. Pass recycle=true to wipe and free."""
    _require_session_access(ctx, session_id)
    if recycle:
        return _recycle_session(
            session_id, preserve_state_override=preserve_state
        )
    _maybe_auto_export_workspace(session_id)
    info = pool.release(session_id)
    if not info:
        raise HTTPException(status_code=404, detail="session not found or expired")
    # Desktop soft park: revoke the watch token on the worker (queued by release).
    if info.kind == "desktop":
        _finish_pending_watch_revocations()
    # Park ends the video segment: stop + pull + store before finalizing.
    video = pool.take_video_recording(session_id)
    _finish_video(session_id, worker_url=info.worker_base_url, handle=video)
    _finalize_recording(session_id)
    # Phone: soft force-stop on park (keep app data). Desktop park stays warm (no reset).
    if info.kind == "phone":
        pool.reset_worker(info.worker_base_url, hard=False)
    logger.info(
        "parked session=%s kind=%s worker=%s",
        session_id,
        info.kind,
        info.worker_base_url,
    )
    return {"ok": True, "session_id": session_id, "parked": True}


def _recycle_session(
    session_id: str, *, preserve_state_override: bool | None = None
) -> dict:
    _maybe_auto_export_workspace(session_id)
    _cancel_workspace_import(session_id)
    # Claim the snapshot transition before the slot leaves the pool (idempotent).
    export = pool.claim_seat_state_export(
        session_id, override=preserve_state_override
    )
    export_ok: bool | None = None
    export_err: str | None = None
    if export is not None:
        export_ok, export_err = _perform_seat_state_export(export)
        if export_ok:
            logger.info(
                "seat state exported session=%s workspace=%s",
                session_id,
                export.workspace_id,
            )
        else:
            logger.warning(
                "seat state export failed session=%s workspace=%s: %s",
                session_id,
                export.workspace_id,
                export_err,
            )
    held = pool.held_worker(session_id)
    video = pool.take_video_recording(session_id) if held else None
    worker_url = pool.recycle(session_id)
    if not worker_url:
        raise HTTPException(status_code=404, detail="session not found or expired")
    try:
        # Pull the MP4 before the hard reset wipes worker temp files.
        _finish_video(session_id, worker_url=worker_url, handle=video)
        _finish_pending_videos()
    finally:
        # Ephemeral pods deferred by pool.recycle wait for the pull above.
        pool.flush_pending_destroys()
    _finalize_recording(session_id)
    pool.reset_worker(worker_url, hard=True)
    logger.info("recycled session=%s worker=%s", session_id, worker_url)
    body: dict = {"ok": True, "session_id": session_id, "recycled": True}
    if export is not None:
        body["seat_state_exported"] = bool(export_ok)
        if export_err:
            body["seat_state_error"] = export_err
    return body


class WatchControlBody(BaseModel):
    """Arm a one-time watch control code (does NOT enable x11vnc interaction)."""

    enabled: bool = Field(
        description=(
            "true: arm a short one-time control code for this leased desktop "
            "(entered in the watch overlay to enable interaction); "
            "false: revoke/disable any armed or active control."
        )
    )
    ttl_sec: int | None = Field(
        default=None,
        ge=30,
        le=3600,
        description=(
            "Control-active TTL once the overlay activates the code "
            f"(default {DEFAULT_CONTROL_TTL_SEC}s; capped by lease expiry)."
        ),
    )


def _watch_control_access_error(error: str | None) -> HTTPException | None:
    if error == "not_found":
        return HTTPException(status_code=404, detail="session not found or expired")
    if error == "not_desktop":
        return HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "watch control is desktop-only",
                "code": "watch_control_desktop_only",
            },
        )
    return None


@app.post("/v1/sessions/{session_id}/watch-control", tags=["sessions"])
def watch_control(
    session_id: str, ctx: TenantDep, body: WatchControlBody
):
    """Arm a one-time control code or disable watch control (arm-code semantics).

    `enabled: true` issues a short human-typeable code, stores only its SHA-256
    hash + expiry on the lease slot, pushes hash+expiry to the worker, and
    returns the plain code once. It does NOT enable interactive x11vnc: the
    overlay must present the code to the worker to activate control for
    `ttl_sec` (single-use; re-arm to re-enable). `enabled: false` clears the
    armed/active control and tells the worker to revert to view-only.
    """
    _require_session_access(ctx, session_id)
    tenant_id = None if ctx.is_ops else ctx.id
    if not body.enabled:
        result = pool.disable_watch_control(session_id)
        err = _watch_control_access_error(result.error)
        if err is not None:
            raise err
        target = result.target
        assert target is not None
        ok = pool.push_watch_control(target.worker_url, {"enabled": False})
        logger.info(
            "watch control disabled session=%s seat=%s tenant=%s worker_ok=%s",
            session_id,
            target.seat_id,
            tenant_id or "-",
            ok,
        )
        return {"ok": True, "enabled": False, "session_id": session_id}

    ttl_sec = (
        body.ttl_sec if body.ttl_sec is not None else DEFAULT_CONTROL_TTL_SEC
    )
    code = generate_control_code()
    code_hash = hash_control_code(code)
    arm_result = pool.arm_watch_control(
        session_id,
        code_hash=code_hash,
        ttl_sec=ttl_sec,
        code_ttl_sec=DEFAULT_CONTROL_CODE_TTL_SEC,
    )
    err = _watch_control_access_error(arm_result.error)
    if err is not None:
        raise err
    arm = arm_result.arm
    assert arm is not None
    worker_body = {
        "enabled": True,
        "vnc_control_code_hash": arm.code_hash,
        "vnc_control_code_expires_at": format_utc(arm.code_expires_at),
        "vnc_control_until": format_utc(arm.control_until),
        "ttl_sec": arm.ttl_sec,
    }
    ok = pool.push_watch_control(arm.worker_url, worker_body)
    if not ok:
        # Fail closed on arm: a code the worker did not receive cannot activate.
        pool.disable_watch_control(session_id, expected_hash=arm.code_hash)
        logger.warning(
            "watch control arm failed session=%s seat=%s tenant=%s worker=%s",
            session_id,
            arm.seat_id,
            tenant_id or "-",
            arm.worker_url,
        )
        raise HTTPException(
            status_code=502,
            detail={
                "ok": False,
                "error": "worker rejected watch control arm",
                "code": "watch_control_push_failed",
            },
        )
    logger.info(
        "watch control armed session=%s seat=%s tenant=%s expires_at=%s "
        "code_expires_at=%s ttl_sec=%s",
        session_id,
        arm.seat_id,
        tenant_id or "-",
        format_utc(arm.control_until),
        format_utc(arm.code_expires_at),
        arm.ttl_sec,
    )
    return {
        "ok": True,
        "enabled": True,
        "session_id": session_id,
        "control_code": code,
        "expires_at": format_utc(arm.control_until),
        "code_expires_at": format_utc(arm.code_expires_at),
        "ttl_sec": arm.ttl_sec,
    }


class RecycleBody(BaseModel):
    preserve_state: bool | None = Field(
        default=None,
        description=(
            "Override the lease-time preserve_state flag for this recycle "
            "export (requires an attached workspace_id)"
        ),
    )


@app.post("/v1/sessions/{session_id}/recycle", tags=["sessions"])
def recycle_session(
    session_id: str, ctx: TenantDep, body: RecycleBody | None = None
):
    """Wipe Firefox and free the worker (from leased or parked)."""
    _require_session_access(ctx, session_id)
    override = body.preserve_state if body is not None else None
    return _recycle_session(session_id, preserve_state_override=override)


@app.get("/v1/sessions/{session_id}/screenshot", tags=["observe"])
def screenshot(
    session_id: str,
    ctx: TenantDep,
    max_width: int | None = Query(default=None, ge=1, le=8192),
    scale: float | None = Query(default=None, gt=0, le=1),
):
    _require_session_access(ctx, session_id)
    query = []
    if max_width is not None:
        query.append(f"max_width={max_width}")
    if scale is not None:
        query.append(f"scale={scale}")
    worker_path = "/screenshot" + ("?" + "&".join(query) if query else "")
    status, data = pool.proxy_get(session_id, worker_path)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if pool.is_recording(session_id):
        frame_b64 = data.get("image") if isinstance(data, dict) else None
        recordings.append(
            session_id, kind="screenshot", ok=True, frame_b64=frame_b64
        )
    return data


@app.get("/v1/sessions/{session_id}/observe", tags=["observe"])
def observe(
    session_id: str,
    ctx: TenantDep,
    max_elements: Annotated[int, Query(ge=1, le=500)] = 200,
):
    """Phone: screenshot + trimmed UIAutomator elements. Desktop workers return 404."""
    _require_session_access(ctx, session_id)
    status, data = pool.proxy_get(
        session_id, f"/observe?max_elements={max_elements}"
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if pool.is_recording(session_id):
        elements_n = None
        frame_b64 = None
        if isinstance(data, dict):
            frame_b64 = data.get("image")
            els = data.get("elements")
            if isinstance(els, list):
                elements_n = len(els)
        recordings.append(
            session_id,
            kind="observe",
            ok=True,
            frame_b64=frame_b64,
            elements_n=elements_n,
        )
    return data


@app.post("/v1/sessions/{session_id}/action", tags=["act"])
def action(session_id: str, body: ActionBody, ctx: TenantDep):
    _require_session_access(ctx, session_id)
    _require_workspace_ready(session_id)
    payload = body.model_dump(exclude_none=True)
    status, data = pool.proxy_post(session_id, "/action", payload)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if pool.is_recording(session_id):
        recordings.append(session_id, kind="action", ok=True, body=payload)
    return data


@app.post("/v1/sessions/{session_id}/utility", tags=["act"])
def utility(session_id: str, body: UtilityBody, ctx: TenantDep):
    """Desktop seat utilities (Kimoyo search/describe/run). Phone seats → 404.

    Opt-in on the worker via UTILITY_TOOLS=1. Paths are sandboxed to SEAT_WORK_DIR.
    """
    _require_session_access(ctx, session_id)
    _require_workspace_ready(session_id)
    slot = pool.worker_for(session_id)
    if not slot:
        raise HTTPException(status_code=404, detail="session not found or expired")
    if slot.kind == "phone":
        raise HTTPException(
            status_code=404, detail="utilities are desktop-only (phone seat)"
        )
    payload = body.model_dump(exclude_none=True)
    status, data = pool.proxy_post(session_id, "/utility", payload)
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if pool.is_recording(session_id):
        compact = {
            "op": payload.get("op"),
            "tool": payload.get("tool"),
            "query": payload.get("query"),
        }
        if isinstance(data, dict):
            compact["ok"] = data.get("ok")
            compact["duration_ms"] = data.get("duration_ms")
            files = data.get("files")
            if isinstance(files, list):
                compact["files"] = files[:20]
        recordings.append(session_id, kind="utility", ok=True, body=compact)
    return data


@app.post("/v1/sessions/{session_id}/reset", tags=["sessions"])
def reset_session(session_id: str, ctx: TenantDep):
    """Reset Firefox on the leased worker without releasing the lease."""
    _require_session_access(ctx, session_id)
    status, data = pool.proxy_post(session_id, "/session/reset", {})
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    # Worker reset clears watch state (Phase B); re-push the live lease token.
    slot = pool.worker_for(session_id)
    if slot is not None:
        _push_slot_watch_token(slot)
    return data


@app.get("/v1/recordings", tags=["recordings"])
def list_recordings(
    ctx: TenantDep,
    job_id: Annotated[str | None, Query()] = None,
    kind: Annotated[SeatKind | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
):
    """List session recording journals (survive park/recycle; TTL via RECORDING_TTL_SEC)."""
    tenant_filter = None if ctx.is_ops else ctx.id
    return {
        "recordings": recordings.list(
            job_id=job_id, kind=kind, tenant_id=tenant_filter, limit=limit
        ),
    }


@app.get("/v1/recordings/{session_id}", tags=["recordings"])
def get_recording(session_id: str, ctx: TenantDep):
    """Recording manifest: meta + events (frame paths relative; no embedded base64)."""
    if not ctx.is_ops and not recordings.belongs_to_tenant(session_id, ctx.id or ""):
        raise HTTPException(status_code=404, detail="recording not found")
    manifest = recordings.get(session_id)
    if not manifest:
        raise HTTPException(status_code=404, detail="recording not found")
    return manifest


@app.get("/v1/recordings/{session_id}/frames/{name}", tags=["recordings"])
def get_recording_frame(session_id: str, name: str, ctx: TenantDep):
    """Serve a captured PNG frame from a recording journal."""
    if not ctx.is_ops and not recordings.belongs_to_tenant(session_id, ctx.id or ""):
        raise HTTPException(status_code=404, detail="frame not found")
    data = recordings.get_frame(session_id, name)
    if data is None:
        raise HTTPException(status_code=404, detail="frame not found")
    return Response(content=data, media_type="image/png")


@app.get("/v1/recordings/{session_id}/video", tags=["recordings"])
def get_recording_video(
    session_id: str,
    ctx: TenantDep,
    segment: Annotated[
        int | None,
        Query(ge=1, description="Leased-interval segment index (default: latest)"),
    ] = None,
):
    """Serve the worker-captured MP4 (tenant-scoped, 404 across tenants)."""
    if not ctx.is_ops and not recordings.belongs_to_tenant(session_id, ctx.id or ""):
        raise HTTPException(status_code=404, detail="video not found")
    data = recordings.get_video(session_id, segment=segment)
    if data is None:
        raise HTTPException(status_code=404, detail="video not found")
    return Response(content=data, media_type="video/mp4")


# --- Usage (metering; additive, opt-in ledger) -----------------------------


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


@app.get("/v1/usage", tags=["usage"])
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
    events = usage_ledger.load() if usage_ledger is not None else []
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


# --- Workspaces (durable artifacts) -----------------------------------------


class WorkspaceCreateBody(BaseModel):
    label: str | None = None


class WorkspaceForkBody(BaseModel):
    label: str | None = None


def _require_workspace_access(ctx: TenantContext, workspace_id: str) -> None:
    if ctx.is_ops:
        return
    if not workspaces.belongs_to_tenant(workspace_id, ctx.id or "anon"):
        raise HTTPException(status_code=404, detail="workspace not found")


@app.post("/v1/workspaces", tags=["workspaces"])
def create_workspace(ctx: TenantDep, body: WorkspaceCreateBody = WorkspaceCreateBody()):
    """Create an empty durable workspace (forkable artifact backpack)."""
    tenant_id = None if ctx.is_ops else (ctx.id or "anon")
    try:
        return workspaces.create(tenant_id=tenant_id, label=body.label)
    except WorkspaceQuotaExceeded as e:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "workspace_quota_exceeded",
                "message": str(e),
                "used_bytes": e.used,
                "max_bytes": e.limit,
            },
        ) from e


@app.get("/v1/workspaces", tags=["workspaces"])
def list_workspaces(
    ctx: TenantDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
):
    tenant_filter = None if ctx.is_ops else (ctx.id or "anon")
    return {"workspaces": workspaces.list(tenant_id=tenant_filter, limit=limit)}


@app.get("/v1/workspaces/{workspace_id}", tags=["workspaces"])
def get_workspace(workspace_id: str, ctx: TenantDep):
    _require_workspace_access(ctx, workspace_id)
    meta = workspaces.get(workspace_id)
    if not meta:
        raise HTTPException(status_code=404, detail="workspace not found")
    return meta


@app.get("/v1/workspaces/{workspace_id}/artifacts", tags=["workspaces"])
def list_workspace_artifacts(workspace_id: str, ctx: TenantDep):
    _require_workspace_access(ctx, workspace_id)
    meta = workspaces.get(workspace_id)
    if not meta:
        raise HTTPException(status_code=404, detail="workspace not found")
    return {
        "id": meta["id"],
        "artifacts": meta.get("artifacts") or [],
        "bytes": meta.get("bytes") or 0,
        "max_bytes": meta.get("max_bytes"),
    }


@app.get("/v1/workspaces/{workspace_id}/artifacts/{path:path}", tags=["workspaces"])
def get_workspace_artifact(workspace_id: str, path: str, ctx: TenantDep):
    _require_workspace_access(ctx, workspace_id)
    try:
        got = workspaces.get_artifact(workspace_id, path)
    except ReservedArtifactPath as e:
        raise HTTPException(status_code=404, detail="artifact not found") from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if got is None:
        raise HTTPException(status_code=404, detail="artifact not found")
    data, ctype = got
    return Response(content=data, media_type=ctype)


@app.post("/v1/workspaces/{workspace_id}/fork", tags=["workspaces"])
def fork_workspace(
    workspace_id: str,
    ctx: TenantDep,
    body: WorkspaceForkBody = WorkspaceForkBody(),
):
    """Eager-copy workspace into a new id (does not mutate the parent)."""
    _require_workspace_access(ctx, workspace_id)
    try:
        return workspaces.fork(workspace_id, label=body.label)
    except WorkspaceNotFound:
        raise HTTPException(status_code=404, detail="workspace not found")
    except WorkspaceQuotaExceeded as e:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "workspace_quota_exceeded",
                "message": str(e),
                "used_bytes": e.used,
                "max_bytes": e.limit,
            },
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.delete("/v1/workspaces/{workspace_id}", tags=["workspaces"])
def delete_workspace(workspace_id: str, ctx: TenantDep):
    _require_workspace_access(ctx, workspace_id)
    if not workspaces.delete(workspace_id):
        raise HTTPException(status_code=404, detail="workspace not found")
    return {"ok": True, "id": workspace_id}


class SessionWorkspaceExportBody(BaseModel):
    """Export leased seat work dir into a durable workspace."""

    workspace_id: str | None = None  # omit → create new
    label: str | None = None


class SessionWorkspaceImportBody(BaseModel):
    workspace_id: str
    replace: bool = True  # wipe SEAT_WORK_DIR before write (no seed)


@app.post("/v1/sessions/{session_id}/workspace/export", tags=["workspaces"])
def session_workspace_export(
    session_id: str,
    ctx: TenantDep,
    body: SessionWorkspaceExportBody = SessionWorkspaceExportBody(),
):
    """Copy SEAT_WORK_DIR from the leased worker into a workspace (create or existing)."""
    _require_session_access(ctx, session_id)
    _require_workspace_ready(session_id)
    if body.workspace_id:
        _require_workspace_access(ctx, body.workspace_id)
        return _mirror_export_session_to_workspace(session_id, body.workspace_id)

    # Create new workspace then mirror seat into it.
    status, data = pool.proxy_get(
        session_id, "/work/export", timeout=_WORK_IO_TIMEOUT
    )
    if status >= 400:
        raise HTTPException(status_code=status, detail=data)
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="worker export failed")
    files = data.get("files")
    if not isinstance(files, list):
        raise HTTPException(status_code=502, detail="worker export missing files")

    tenant_id = None if ctx.is_ops else (ctx.id or "anon")
    try:
        meta = workspaces.create(tenant_id=tenant_id, label=body.label)
        wid = str(meta["id"])
        mirror_files: list[tuple[str, bytes, str]] = []
        for item in files:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            b64 = item.get("content_b64")
            if not isinstance(path, str) or not isinstance(b64, str):
                continue
            raw = base64.b64decode(b64)
            ctype = str(item.get("content_type") or "application/octet-stream")
            mirror_files.append((path, raw, ctype))
        meta = workspaces.mirror_artifacts(wid, mirror_files)
    except WorkspaceQuotaExceeded as e:
        raise HTTPException(
            status_code=413,
            detail={
                "error": "workspace_quota_exceeded",
                "message": str(e),
                "used_bytes": e.used,
                "max_bytes": e.limit,
            },
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    return {
        "ok": True,
        "workspace": meta,
        "exported_files": len(files),
        "seat_work": data.get("seat_work"),
    }


@app.post("/v1/sessions/{session_id}/workspace/import", tags=["workspaces"])
def session_workspace_import(
    session_id: str,
    ctx: TenantDep,
    body: SessionWorkspaceImportBody,
):
    """Load a workspace into the leased seat work dir (respects SEAT_WORK_MAX_BYTES)."""
    _require_session_access(ctx, session_id)
    _require_workspace_ready(session_id)
    _require_workspace_access(ctx, body.workspace_id)
    data = _import_workspace_to_session(
        session_id, body.workspace_id, replace=body.replace
    )
    return {
        "ok": True,
        "workspace_id": body.workspace_id,
        "import": data,
    }


# --- Hosted billing (Stripe) -------------------------------------------------


@app.get("/v1/billing/plans", tags=["billing"])
def billing_plans(request: Request):
    """Public plan matrix (seats + whether a Stripe price id is configured)."""
    _enforce_billing_ip_limit(request)
    return {"plans": list_plans()}


@app.post("/v1/billing/checkout", tags=["billing"])
def billing_checkout(request: Request, body: BillingCheckoutRequest):
    """Start Stripe Checkout (subscription). Public — no Bearer required."""
    _enforce_billing_ip_limit(request)
    cfg = _require_billing_config()
    _require_billing_tenants()
    try:
        plan = get_plan(body.plan)
        stripe = StripeClient(cfg)
        try:
            session = stripe.create_checkout_session(email=body.email, plan=plan)
        finally:
            stripe.close()
    except BillingError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except StripeAPIError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    return {
        "url": session["url"],
        "checkout_session_id": session["id"],
    }


@app.get("/v1/billing/checkout/{session_id}", tags=["billing"])
def billing_checkout_reveal(request: Request, session_id: str):
    """Success-page key reveal: api_key returned once, then revealed=true."""
    _enforce_billing_ip_limit(request)
    cfg = _require_billing_config()
    reg = _require_billing_tenants()
    stripe = StripeClient(cfg)
    try:
        try:
            session = stripe.retrieve_checkout_session(session_id)
        except StripeAPIError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
    finally:
        stripe.close()

    if str(session.get("status") or "") != "complete":
        raise HTTPException(status_code=404, detail="checkout session not complete")

    customer = session.get("customer")
    customer_id = customer if isinstance(customer, str) else None
    if isinstance(customer, dict):
        customer_id = str(customer.get("id") or "") or None
    if not customer_id:
        raise HTTPException(status_code=404, detail="checkout session has no customer")

    tenant = reg.get_by_stripe_customer(customer_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="tenant not provisioned yet")

    seat_ids = sorted(tenant.seat_ids)
    base = {
        "tenant_id": tenant.id,
        "plan": tenant.plan,
        "seat_ids": seat_ids,
        "email": tenant.email,
    }
    if tenant.api_key_revealed_at:
        return {**base, "api_key": None, "revealed": True}

    if not tenant.api_keys:
        raise HTTPException(status_code=404, detail="tenant has no api key")

    api_key = sorted(tenant.api_keys)[0]
    mark_api_key_revealed(reg, tenant)
    return {**base, "api_key": api_key, "revealed": False}


@app.post("/v1/billing/portal", tags=["billing"])
def billing_portal(ctx: TenantDep):
    """Stripe Customer Portal (invoices / cancel). Requires tenant Bearer."""
    cfg = _require_billing_config()
    reg = _require_billing_tenants()
    if ctx.is_ops or not ctx.id:
        raise HTTPException(
            status_code=400,
            detail="portal requires a customer API key (not ops)",
        )
    tenant = reg.get(ctx.id)
    if tenant is None or not tenant.stripe_customer_id:
        raise HTTPException(status_code=404, detail="no stripe customer for tenant")
    stripe = StripeClient(cfg)
    try:
        try:
            portal = stripe.create_portal_session(
                customer_id=tenant.stripe_customer_id
            )
        except (BillingError, StripeAPIError) as e:
            raise HTTPException(status_code=502, detail=str(e)) from e
    finally:
        stripe.close()
    return {"url": portal["url"]}


@app.post("/v1/billing/webhook", tags=["billing"])
async def billing_webhook(
    request: Request,
    stripe_signature: Annotated[str | None, Header(alias="Stripe-Signature")] = None,
):
    """Stripe webhook: provision on checkout, suspend/resize on subscription events."""
    cfg = _require_billing_config()
    reg = _require_billing_tenants()
    payload = await request.body()
    try:
        event = parse_webhook_event(
            payload, stripe_signature, secret=cfg.webhook_secret
        )
    except WebhookSignatureError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except BillingError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    etype = str(event.get("type") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    obj = data.get("object") if isinstance(data, dict) else None
    if not isinstance(obj, dict):
        raise HTTPException(status_code=400, detail="webhook missing data.object")

    try:
        if etype in (
            "checkout.session.completed",
            "checkout.session.async_payment_succeeded",
        ):
            meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
            if str(meta.get("kind") or "").strip() == TOPUP_METADATA_KIND:
                if wallet is None:
                    raise HTTPException(
                        status_code=503,
                        detail={
                            "ok": False,
                            "error": "wallet disabled",
                            "code": "wallet_disabled",
                        },
                    )
                try:
                    credited = credit_wallet_topup(obj, wallet=wallet, tenants=reg)
                except BillingError as e:
                    raise HTTPException(status_code=400, detail=str(e)) from e
                if credited is None:
                    return {"ok": True, "credited": False}
                return {
                    "ok": True,
                    "tenant_id": credited.tenant_id,
                    "credited": True,
                    "amount_cents": obj.get("amount_total"),
                }
            if etype != "checkout.session.completed":
                return {"ok": True, "ignored": etype}
            tenant = provision_from_checkout_session(
                obj, registry=reg, seats_snapshot=pool.list_seats()
            )
            _sync_tenant_recording_quotas()
            logger.info(
                "billing webhook provisioned tenant=%s plan=%s seats=%s",
                tenant.id,
                tenant.plan,
                sorted(tenant.seat_ids),
            )
            return {"ok": True, "tenant_id": tenant.id}

        if etype == "customer.subscription.deleted":
            customer_id = str(obj.get("customer") or "").strip()
            tenant = reg.get_by_stripe_customer(customer_id) if customer_id else None
            if tenant is not None:
                suspend_tenant(reg, tenant)
                _sync_tenant_recording_quotas()
                logger.info("billing webhook suspended tenant=%s", tenant.id)
            return {"ok": True}

        if etype == "customer.subscription.updated":
            customer_id = str(obj.get("customer") or "").strip()
            tenant = reg.get_by_stripe_customer(customer_id) if customer_id else None
            if tenant is None:
                return {"ok": True, "skipped": "unknown_customer"}
            status = str(obj.get("status") or "")
            if status in ("canceled", "unpaid", "incomplete_expired"):
                suspend_tenant(reg, tenant)
                _sync_tenant_recording_quotas()
                logger.info(
                    "billing webhook suspended tenant=%s status=%s",
                    tenant.id,
                    status,
                )
                return {"ok": True, "suspended": True}
            plan_id = plan_id_from_subscription(obj)
            if plan_id:
                plan = get_plan(plan_id)
                resize_tenant_plan(
                    reg,
                    tenant,
                    plan=plan,
                    seats_snapshot=pool.list_seats(),
                )
                _sync_tenant_recording_quotas()
                logger.info(
                    "billing webhook resized tenant=%s plan=%s",
                    tenant.id,
                    plan_id,
                )
            return {"ok": True}

    except InsufficientSeats as e:
        # 500 so Stripe retries when capacity frees up
        logger.error("billing webhook insufficient seats: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e
    except BillingError as e:
        logger.error("billing webhook error type=%s: %s", etype, e)
        raise HTTPException(status_code=500, detail=str(e)) from e

    return {"ok": True, "ignored": etype}
