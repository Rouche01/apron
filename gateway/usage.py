"""Append-only usage ledger + report math for metered billing.

Mirrors ``LeaseStateStore``: one JSONL file under a mounted dir, single writer
lock, survives restart. The ledger stores *events* (state transitions +
periodic storage snapshots); durations are derived when the report is built.

Ledger location: ``$USAGE_DIR/usage.jsonl`` (default ``$POOL_STATE_DIR/usage``
when ``USAGE_DIR`` is unset). Disabled unless ``USAGE_ENABLED=1`` (an explicit
``root`` always enables — tests).

Billing rules live in :class:`MeterRules` and pure functions
(:func:`billable_active_seconds`, :func:`billable_parked_seconds`) so defaults
can change without touching ledger data.

See docs/metering-plan.md §1–§3.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Literal, Sequence

from parseutil import env_nonneg_int

logger = logging.getLogger("computer.gateway.usage")

USAGE_FILE = "usage.jsonl"

DEFAULT_MIN_ACTIVE_SEC = 30
DEFAULT_PARKED_FREE_GRACE_SEC = 300
DEFAULT_PARKED_RATE_FACTOR = 0.25

EventName = Literal[
    "lease", "park", "acquire", "recycle", "expire", "storage_snapshot"
]
TRANSITION_EVENTS = ("lease", "park", "acquire", "recycle", "expire")
EVENT_NAMES = (*TRANSITION_EVENTS, "storage_snapshot")

_ENABLED_TRUE = ("1", "true", "yes", "on")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _fmt_dt(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _norm_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_usage_bound(value: str | None, name: str) -> datetime | None:
    """Parse an optional ISO-8601 query bound; ``None`` when blank.

    Raises ``ValueError`` with a user-facing message on malformed input.
    """
    if value is None or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as e:
        raise ValueError(f"invalid '{name}' timestamp: {value!r}") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _env_nonneg_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        return float(default)
    if math.isnan(value) or math.isinf(value):
        return float(default)
    return max(0.0, value)


def usage_enabled() -> bool:
    raw = os.environ.get("USAGE_ENABLED", "").strip().lower()
    return raw in _ENABLED_TRUE


def resolve_usage_dir(root: str | Path | None = None) -> Path | None:
    """Return writable usage dir, or None when unset/unwritable.

    Explicit root (tests) always wins; else ``USAGE_DIR``; else
    ``$POOL_STATE_DIR/usage`` (alongside the lease snapshot).
    """
    if root is not None:
        path = Path(root)
        path.mkdir(parents=True, exist_ok=True)
        return path
    env = os.environ.get("USAGE_DIR", "").strip()
    if not env:
        pool_state = os.environ.get("POOL_STATE_DIR", "").strip()
        if pool_state:
            env = str(Path(pool_state) / "usage")
    if not env:
        return None
    path = Path(env)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.warning("USAGE_DIR %s not writable (%s); usage ledger disabled", path, e)
        return None
    return path


# --- Billing rules (pure; defaults live here, never in the ledger) ---------


@dataclass(frozen=True)
class MeterRules:
    """Billing floors/factors; safe to change without rewriting the ledger."""

    min_active_sec: int = DEFAULT_MIN_ACTIVE_SEC
    parked_free_grace_sec: int = DEFAULT_PARKED_FREE_GRACE_SEC
    parked_rate_factor: float = DEFAULT_PARKED_RATE_FACTOR

    @classmethod
    def from_env(cls) -> "MeterRules":
        return cls(
            min_active_sec=env_nonneg_int(
                "METER_MIN_ACTIVE_SEC", DEFAULT_MIN_ACTIVE_SEC
            ),
            parked_free_grace_sec=env_nonneg_int(
                "PARKED_FREE_GRACE_SEC", DEFAULT_PARKED_FREE_GRACE_SEC
            ),
            parked_rate_factor=_env_nonneg_float(
                "PARKED_RATE_FACTOR", DEFAULT_PARKED_RATE_FACTOR
            ),
        )


def is_cloud_phone(kind: str | None, provider: str | None) -> bool:
    """Cloud phone seats keep a billed vendor session while parked."""
    return kind == "phone" and bool(provider)


def billable_active_seconds(active_sec: float, rules: MeterRules) -> float:
    """Billed active seconds for one leased interval (respects the floor)."""
    floor = max(0.0, float(rules.min_active_sec))
    return max(max(0.0, float(active_sec)), floor)


def billable_parked_seconds(
    parked_sec: float,
    *,
    rules: MeterRules,
    cloud_phone: bool = False,
) -> float:
    """Weighted parked seconds: free grace (none for cloud phone), then factor."""
    sec = max(0.0, float(parked_sec))
    grace = 0.0 if cloud_phone else max(0.0, float(rules.parked_free_grace_sec))
    weighted = max(0.0, sec - grace)
    return weighted * max(0.0, float(rules.parked_rate_factor))


# --- Ledger rows -----------------------------------------------------------


@dataclass(frozen=True)
class UsageEvent:
    ts: datetime
    event: str
    tenant_id: str | None = None
    seat_id: str | None = None
    seat_kind: str | None = None
    session_id: str | None = None
    ephemeral: bool = False
    provider: str | None = None
    recordings_bytes: int | None = None
    workspaces_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.event not in EVENT_NAMES:
            raise ValueError(f"unknown usage event: {self.event!r}")
        object.__setattr__(self, "ts", _norm_dt(self.ts))

    def to_json_dict(self) -> dict[str, Any]:
        if self.event == "storage_snapshot":
            return {
                "ts": _fmt_dt(self.ts),
                "event": "storage_snapshot",
                "tenant_id": self.tenant_id,
                "recordings_bytes": int(self.recordings_bytes or 0),
                "workspaces_bytes": int(self.workspaces_bytes or 0),
            }
        return {
            "ts": _fmt_dt(self.ts),
            "event": self.event,
            "tenant_id": self.tenant_id,
            "seat_id": self.seat_id,
            "seat_kind": self.seat_kind,
            "session_id": self.session_id,
            "ephemeral": bool(self.ephemeral),
            "provider": self.provider,
        }

    @classmethod
    def from_json_dict(cls, raw: dict[str, Any]) -> "UsageEvent | None":
        if not isinstance(raw, dict):
            return None
        event = str(raw.get("event") or "").strip()
        if event not in EVENT_NAMES:
            return None
        ts = _parse_dt(raw.get("ts"))
        if ts is None:
            return None
        tenant_id = raw.get("tenant_id")
        if event == "storage_snapshot":
            return cls(
                ts=ts,
                event=event,
                tenant_id=str(tenant_id) if tenant_id is not None else None,
                recordings_bytes=_int_or_zero(raw.get("recordings_bytes")),
                workspaces_bytes=_int_or_zero(raw.get("workspaces_bytes")),
            )
        seat_kind = raw.get("seat_kind")
        return cls(
            ts=ts,
            event=event,
            tenant_id=str(tenant_id) if tenant_id is not None else None,
            seat_id=(
                str(raw["seat_id"]) if raw.get("seat_id") is not None else None
            ),
            seat_kind=str(seat_kind) if seat_kind is not None else None,
            session_id=(
                str(raw["session_id"]) if raw.get("session_id") is not None else None
            ),
            ephemeral=bool(raw.get("ephemeral")),
            provider=(
                str(raw["provider"]) if raw.get("provider") is not None else None
            ),
        )


def _int_or_zero(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


class UsageLedger:
    """Append-only JSONL usage ledger under ``root`` (single-writer lock)."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / USAGE_FILE
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, root: str | Path | None = None) -> "UsageLedger | None":
        if root is None and not usage_enabled():
            return None
        path = resolve_usage_dir(root)
        if path is None:
            logger.warning(
                "USAGE_ENABLED=1 but USAGE_DIR/POOL_STATE_DIR unset; "
                "usage ledger disabled"
            )
            return None
        ledger = cls(path)
        logger.info("usage ledger enabled path=%s", ledger.path)
        return ledger

    def append(self, event: UsageEvent) -> None:
        """Append one JSON line (serialised under the ledger lock)."""
        line = json.dumps(
            event.to_json_dict(), separators=(",", ":"), ensure_ascii=False
        )
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def record(
        self,
        event: str,
        *,
        ts: datetime | None = None,
        tenant_id: str | None = None,
        seat_id: str | None = None,
        seat_kind: str | None = None,
        session_id: str | None = None,
        ephemeral: bool = False,
        provider: str | None = None,
    ) -> None:
        """SessionPool ``usage_sink`` entry point (transition events)."""
        if event not in TRANSITION_EVENTS:
            raise ValueError(f"unknown usage transition event: {event!r}")
        self.append(
            UsageEvent(
                ts=ts or _utcnow(),
                event=event,
                tenant_id=tenant_id,
                seat_id=seat_id,
                seat_kind=seat_kind,
                session_id=session_id,
                ephemeral=bool(ephemeral),
                provider=provider,
            )
        )

    def load(self) -> list[UsageEvent]:
        """Read all valid rows in file order; corrupt lines are skipped."""
        with self._lock:
            if not self.path.is_file():
                return []
            try:
                text = self.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                logger.warning("usage ledger unreadable %s: %s", self.path, e)
                return []
        events: list[UsageEvent] = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            raw = line.strip()
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(
                    "usage ledger corrupt line %s at %s; skipped", lineno, self.path
                )
                continue
            event = UsageEvent.from_json_dict(data)
            if event is not None:
                events.append(event)
        return events


def snapshot_storage(
    ledger: UsageLedger,
    *,
    recording_store: Any | None,
    workspace_store: Any | None,
    tenant_ids: Iterable[str | None],
    ts: datetime | None = None,
) -> int:
    """Append one ``storage_snapshot`` per tenant from the existing stores.

    Reuses ``RecordingStore._usage_bytes`` and
    ``WorkspaceStore._usage_bytes_tenant`` — no new accounting. Returns the
    number of rows appended.
    """
    when = ts or _utcnow()
    appended = 0
    for tid in dict.fromkeys(tenant_ids):
        recordings_bytes = 0
        workspaces_bytes = 0
        if recording_store is not None:
            recordings_bytes = int(recording_store._usage_bytes(tid))
        if workspace_store is not None:
            workspaces_bytes = int(workspace_store._usage_bytes_tenant(tid))
        ledger.append(
            UsageEvent(
                ts=when,
                event="storage_snapshot",
                tenant_id=tid,
                recordings_bytes=recordings_bytes,
                workspaces_bytes=workspaces_bytes,
            )
        )
        appended += 1
    return appended


# --- Interval math + report ------------------------------------------------


@dataclass
class UsageInterval:
    session_id: str
    seat_id: str
    seat_kind: str
    tenant_id: str | None
    ephemeral: bool
    provider: str | None
    state: Literal["active", "parked"]
    start: datetime
    end: datetime
    unclosed: bool = False
    flagged: bool = False


@dataclass
class _OpenInterval:
    session_id: str
    seat_id: str
    seat_kind: str
    tenant_id: str | None
    ephemeral: bool
    provider: str | None
    state: Literal["active", "parked"]
    start: datetime


def _open_from_event(event: UsageEvent, state: Literal["active", "parked"]) -> _OpenInterval:
    return _OpenInterval(
        session_id=str(event.session_id or ""),
        seat_id=str(event.seat_id or ""),
        seat_kind=str(event.seat_kind or "desktop"),
        tenant_id=event.tenant_id,
        ephemeral=bool(event.ephemeral),
        provider=event.provider,
        state=state,
        start=event.ts,
    )


def _close_interval(
    op: _OpenInterval,
    end: datetime,
    *,
    unclosed: bool = False,
) -> UsageInterval:
    return UsageInterval(
        session_id=op.session_id,
        seat_id=op.seat_id,
        seat_kind=op.seat_kind,
        tenant_id=op.tenant_id,
        ephemeral=op.ephemeral,
        provider=op.provider,
        state=op.state,
        start=op.start,
        end=end,
        unclosed=unclosed,
        flagged=unclosed,
    )


def compute_intervals(
    events: Sequence[UsageEvent],
    *,
    tenant_id: str | None = None,
) -> list[UsageInterval]:
    """Derive active/parked intervals from transition events.

    ``lease``/``acquire`` open an active interval; ``park`` closes active and
    opens parked; ``expire`` closes active and opens parked (lease TTL, since
    the seat stays parked) or closes parked (parked-idle sweep); ``recycle``
    closes whichever interval is open. Any interval still open at the end of
    the ledger (gateway died mid-lease) is closed at the ledger's last-seen
    timestamp and flagged ``unclosed``.

    ``last_seen`` is the latest event timestamp in the full ledger (any
    tenant) — the last moment the gateway was known to be writing.
    """
    ordered = sorted(
        (e for e in events if e.event != "storage_snapshot"),
        key=lambda e: e.ts,
    )
    last_seen = ordered[-1].ts if ordered else None
    closed: list[UsageInterval] = []
    open_by_session: dict[str, _OpenInterval] = {}

    for e in ordered:
        if tenant_id is not None and e.tenant_id != tenant_id:
            continue
        sid = e.session_id or ""
        if not sid:
            continue
        if e.event in ("lease", "acquire"):
            prev = open_by_session.pop(sid, None)
            if prev is not None:
                closed.append(_close_interval(prev, e.ts))
            open_by_session[sid] = _open_from_event(e, "active")
        elif e.event == "park":
            prev = open_by_session.pop(sid, None)
            if prev is not None:
                closed.append(_close_interval(prev, e.ts))
            open_by_session[sid] = _open_from_event(e, "parked")
        elif e.event == "recycle":
            prev = open_by_session.pop(sid, None)
            if prev is not None:
                closed.append(_close_interval(prev, e.ts))
        elif e.event == "expire":
            prev = open_by_session.get(sid)
            if prev is None:
                continue
            if prev.state == "active":
                # Lease TTL: active interval closes, seat becomes parked.
                closed.append(_close_interval(prev, e.ts))
                open_by_session[sid] = _open_from_event(e, "parked")
            else:
                # Parked-idle sweep: parked interval closes, seat returns free.
                open_by_session.pop(sid)
                closed.append(_close_interval(prev, e.ts))

    for sid in sorted(open_by_session):
        op = open_by_session[sid]
        end = last_seen if last_seen is not None and last_seen >= op.start else op.start
        closed.append(_close_interval(op, end, unclosed=True))
    return closed


def _round_sec(value: float) -> float:
    return round(float(value), 3)


def build_usage_report(
    events: Sequence[UsageEvent],
    *,
    tenant_id: str | None,
    from_dt: datetime,
    to_dt: datetime,
    rules: MeterRules | None = None,
) -> dict[str, Any]:
    """Build the ``GET /v1/usage`` response body (docs/metering-plan.md §3).

    ``tenant_id=None`` aggregates every tenant (ops view). Storage is the most
    recent ``storage_snapshot`` at or before ``to_dt`` per tenant. Minimum-active
    billing is applied to each active interval that begins inside the window;
    intervals carried in from before ``from_dt`` contribute their overlap.
    """
    rules = rules or MeterRules.from_env()
    from_dt = _norm_dt(from_dt)
    to_dt = _norm_dt(to_dt)

    intervals = compute_intervals(events, tenant_id=tenant_id)
    active_total = 0.0
    parked_total = 0.0
    billable_active = 0.0
    billable_parked = 0.0
    by_kind: dict[str, dict[str, float]] = {}
    sessions: dict[str, dict[str, Any]] = {}

    for iv in intervals:
        end = iv.end
        if end < from_dt or iv.start > to_dt:
            continue
        overlap = max(
            0.0,
            (min(end, to_dt) - max(iv.start, from_dt)).total_seconds(),
        )
        if overlap <= 0.0 and not iv.flagged:
            continue
        row = sessions.setdefault(
            iv.session_id,
            {
                "session_id": iv.session_id,
                "seat_id": iv.seat_id,
                "active_sec": 0.0,
                "parked_sec": 0.0,
                "billable_parked_sec": 0.0,
            },
        )
        if iv.seat_id and not row["seat_id"]:
            row["seat_id"] = iv.seat_id
        kind = by_kind.setdefault(
            iv.seat_kind,
            {
                "active": 0.0,
                "parked": 0.0,
                "billable_active": 0.0,
                "billable_parked": 0.0,
            },
        )
        if iv.state == "active":
            active_total += overlap
            kind["active"] += overlap
            row["active_sec"] += overlap
            # The minimum-active floor is granted once per active interval:
            # bill the delta of the cumulative floor over the window so tiled
            # wallet charge windows sum to the same total as one report and a
            # lease starting near a window boundary is not floored twice.
            pre = max(0.0, (from_dt - iv.start).total_seconds())
            through = max(0.0, (min(end, to_dt) - iv.start).total_seconds())
            ba = billable_active_seconds(through, rules) if through > 0 else 0.0
            if pre > 0:
                ba -= billable_active_seconds(pre, rules)
            billable_active += ba
            kind["billable_active"] += ba
        else:
            parked_total += overlap
            kind["parked"] += overlap
            row["parked_sec"] += overlap
            # Grace is granted once per parked interval, not per query window:
            # subtract the already-accrued billable part before from_dt so a
            # report clipped mid-park (or a tiled wallet charge window) does
            # not re-grant free grace.
            cloud = is_cloud_phone(iv.seat_kind, iv.provider)
            pre = max(0.0, (from_dt - iv.start).total_seconds())
            bp = billable_parked_seconds(
                pre + overlap, rules=rules, cloud_phone=cloud
            ) - billable_parked_seconds(pre, rules=rules, cloud_phone=cloud)
            billable_parked += bp
            kind["billable_parked"] += bp
            row["billable_parked_sec"] += bp
        if iv.flagged:
            row["flagged"] = True
            row["unclosed"] = True

    storage_latest: dict[str | None, UsageEvent] = {}
    for e in events:
        if e.event != "storage_snapshot":
            continue
        if tenant_id is not None and e.tenant_id != tenant_id:
            continue
        if e.ts > to_dt:
            continue
        prev = storage_latest.get(e.tenant_id)
        if prev is None or e.ts >= prev.ts:
            storage_latest[e.tenant_id] = e
    recordings_bytes = sum(
        int(s.recordings_bytes or 0) for s in storage_latest.values()
    )
    workspaces_bytes = sum(
        int(s.workspaces_bytes or 0) for s in storage_latest.values()
    )

    sessions_out: list[dict[str, Any]] = []
    for sid in sorted(sessions):
        row = sessions[sid]
        entry: dict[str, Any] = {
            "session_id": row["session_id"],
            "seat_id": row["seat_id"],
            "active_sec": _round_sec(row["active_sec"]),
            "parked_sec": _round_sec(row["parked_sec"]),
            "billable_parked_sec": _round_sec(row["billable_parked_sec"]),
        }
        if row.get("flagged"):
            entry["flagged"] = True
            entry["unclosed"] = True
        sessions_out.append(entry)

    return {
        "tenant_id": tenant_id,
        "from": _fmt_dt(from_dt),
        "to": _fmt_dt(to_dt),
        "active_seat_seconds": _round_sec(active_total),
        "parked_seat_seconds": _round_sec(parked_total),
        "billable_active_seconds": _round_sec(billable_active),
        "billable_parked_seconds": _round_sec(billable_parked),
        "by_kind": {
            kind: {
                "active": _round_sec(by_kind[kind]["active"]),
                "parked": _round_sec(by_kind[kind]["parked"]),
                "billable_active": _round_sec(by_kind[kind]["billable_active"]),
                "billable_parked": _round_sec(by_kind[kind]["billable_parked"]),
            }
            for kind in sorted(by_kind)
        },
        "storage": {
            "recordings_bytes": recordings_bytes,
            "workspaces_bytes": workspaces_bytes,
        },
        "sessions": sessions_out,
    }
