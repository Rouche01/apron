"""Durable LeaseState snapshot for gateway restart (reserved + burst seats).

Current-seat snapshot on disk — not an append-only event log. Session identity
lives here; k3s list_live confirms live burst Jobs at reconcile time.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger("computer.gateway.lease_state")

SCHEMA_VERSION = 1
SNAPSHOT_NAME = "leases.json"

SlotStateName = Literal["free", "leased", "parked"]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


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


def _fmt_dt(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def resolve_pool_state_dir(root: str | Path | None = None) -> Path | None:
    """Return writable POOL_STATE_DIR, or None when unset/disabled.

    Empty / missing env → disabled (no durable lease state). Explicit root
    (tests) always used. Default Compose path: /data/pool-state.
    """
    if root is not None:
        path = Path(root)
        path.mkdir(parents=True, exist_ok=True)
        return path
    env = os.environ.get("POOL_STATE_DIR", "").strip()
    if not env:
        return None
    path = Path(env)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.warning("POOL_STATE_DIR %s not writable (%s); lease state disabled", path, e)
        return None
    return path


@dataclass
class LeaseStateRow:
    """One leased or parked seat in the snapshot."""

    seat_id: str
    state: SlotStateName
    session_id: str
    kind: str = "desktop"
    agent_id: str | None = None
    job_id: str | None = None
    expires_at: datetime | None = None
    parked_at: datetime | None = None
    tenant_id: str | None = None
    parked_ttl_sec: int | None = None
    ephemeral: bool = False
    spawned_warm: bool = False
    factory_handle: str | None = None
    seat_token: str | None = None
    base_url: str = ""
    vnc_url: str = ""
    inventory_vnc_url: str = ""
    provider: str | None = None
    provider_session_id: str | None = None
    cloud_watch_url: str | None = None
    cloud_unlock: str | None = None
    bound_serial: str | None = None
    warm_spawned: bool = False
    attached_workspace_id: str | None = None
    workspace_auto_export: bool = False
    workspace_status: str = "none"
    preserve_state: bool = False
    seat_state_status: str = "none"
    video_requested: bool = False
    video_recording_id: str | None = None
    video_fps: int | None = None
    vnc_token: str | None = None
    vnc_token_expires_at: datetime | None = None
    vnc_control_code_hash: str | None = None
    vnc_control_code_expires_at: datetime | None = None
    vnc_control_until: datetime | None = None

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "state": self.state,
            "session_id": self.session_id,
            "kind": self.kind,
            "agent_id": self.agent_id,
            "job_id": self.job_id,
            "expires_at": _fmt_dt(self.expires_at),
            "parked_at": _fmt_dt(self.parked_at),
            "tenant_id": self.tenant_id,
            "parked_ttl_sec": self.parked_ttl_sec,
            "ephemeral": bool(self.ephemeral),
            "spawned_warm": bool(self.spawned_warm),
            "factory_handle": self.factory_handle,
            "seat_token": self.seat_token,
            "base_url": self.base_url,
            "vnc_url": self.vnc_url,
            "inventory_vnc_url": self.inventory_vnc_url or self.vnc_url,
            "provider": self.provider,
            "provider_session_id": self.provider_session_id,
            "cloud_watch_url": self.cloud_watch_url,
            "cloud_unlock": self.cloud_unlock,
            "bound_serial": self.bound_serial,
            "warm_spawned": bool(self.warm_spawned),
            "attached_workspace_id": self.attached_workspace_id,
            "workspace_auto_export": bool(self.workspace_auto_export),
            "workspace_status": self.workspace_status or "none",
            "preserve_state": bool(self.preserve_state),
            "seat_state_status": self.seat_state_status or "none",
            "video_requested": bool(self.video_requested),
            "video_recording_id": self.video_recording_id,
            "video_fps": self.video_fps,
            "vnc_token": self.vnc_token,
            "vnc_token_expires_at": _fmt_dt(self.vnc_token_expires_at),
            "vnc_control_code_hash": self.vnc_control_code_hash,
            "vnc_control_code_expires_at": _fmt_dt(
                self.vnc_control_code_expires_at
            ),
            "vnc_control_until": _fmt_dt(self.vnc_control_until),
        }

    @classmethod
    def from_json_dict(cls, raw: dict[str, Any]) -> LeaseStateRow | None:
        seat_id = str(raw.get("seat_id") or "").strip()
        session_id = str(raw.get("session_id") or "").strip()
        state = str(raw.get("state") or "").strip()
        spawned_warm = bool(raw.get("spawned_warm"))
        if not seat_id or state not in ("free", "leased", "parked"):
            return None
        if state == "free":
            # Only spawned-warm seats may persist without a session (floor restore).
            if not spawned_warm:
                return None
        elif not session_id:
            return None
        kind = str(raw.get("kind") or "desktop").strip() or "desktop"
        return cls(
            seat_id=seat_id,
            state=state,  # type: ignore[arg-type]
            session_id=session_id,
            kind=kind,
            agent_id=(str(raw["agent_id"]) if raw.get("agent_id") is not None else None),
            job_id=(str(raw["job_id"]) if raw.get("job_id") is not None else None),
            expires_at=_parse_dt(raw.get("expires_at")),
            parked_at=_parse_dt(raw.get("parked_at")),
            tenant_id=(str(raw["tenant_id"]) if raw.get("tenant_id") is not None else None),
            parked_ttl_sec=(
                int(raw["parked_ttl_sec"])
                if isinstance(raw.get("parked_ttl_sec"), (int, float))
                else None
            ),
            ephemeral=bool(raw.get("ephemeral")),
            spawned_warm=spawned_warm,
            factory_handle=(
                str(raw["factory_handle"]) if raw.get("factory_handle") is not None else None
            ),
            seat_token=(
                str(raw["seat_token"]) if raw.get("seat_token") is not None else None
            ),
            base_url=str(raw.get("base_url") or "").rstrip("/"),
            vnc_url=str(raw.get("vnc_url") or ""),
            inventory_vnc_url=str(raw.get("inventory_vnc_url") or raw.get("vnc_url") or ""),
            provider=(str(raw["provider"]) if raw.get("provider") is not None else None),
            provider_session_id=(
                str(raw["provider_session_id"])
                if raw.get("provider_session_id") is not None
                else None
            ),
            cloud_watch_url=(
                str(raw["cloud_watch_url"]) if raw.get("cloud_watch_url") is not None else None
            ),
            cloud_unlock=(
                str(raw["cloud_unlock"]) if raw.get("cloud_unlock") is not None else None
            ),
            bound_serial=(
                str(raw["bound_serial"]) if raw.get("bound_serial") is not None else None
            ),
            warm_spawned=bool(raw.get("warm_spawned")),
            attached_workspace_id=(
                str(raw["attached_workspace_id"])
                if raw.get("attached_workspace_id") is not None
                else None
            ),
            workspace_auto_export=bool(raw.get("workspace_auto_export")),
            workspace_status=(
                str(raw.get("workspace_status") or "none").strip() or "none"
            ),
            preserve_state=bool(raw.get("preserve_state")),
            seat_state_status=(
                str(raw.get("seat_state_status") or "none").strip() or "none"
            ),
            video_requested=bool(raw.get("video_requested")),
            video_recording_id=(
                str(raw["video_recording_id"])
                if raw.get("video_recording_id") is not None
                else None
            ),
            video_fps=(
                int(raw["video_fps"])
                if isinstance(raw.get("video_fps"), (int, float))
                else None
            ),
            vnc_token=(
                str(raw["vnc_token"]) if raw.get("vnc_token") is not None else None
            ),
            vnc_token_expires_at=_parse_dt(raw.get("vnc_token_expires_at")),
            vnc_control_code_hash=(
                str(raw["vnc_control_code_hash"])
                if raw.get("vnc_control_code_hash") is not None
                else None
            ),
            vnc_control_code_expires_at=_parse_dt(
                raw.get("vnc_control_code_expires_at")
            ),
            vnc_control_until=_parse_dt(raw.get("vnc_control_until")),
        )


class LeaseStateStore:
    """Atomic JSON snapshot under POOL_STATE_DIR (default leases.json)."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / SNAPSHOT_NAME
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, root: str | Path | None = None) -> LeaseStateStore | None:
        path = resolve_pool_state_dir(root)
        if path is None:
            return None
        store = cls(path)
        logger.info("lease state enabled root=%s", store.root)
        return store

    def load(self) -> dict[str, LeaseStateRow]:
        """Load seat_id → row; drop corrupt / invalid entries."""
        with self._lock:
            if not self.path.is_file():
                return {}
            try:
                text = self.path.read_text(encoding="utf-8")
                data = json.loads(text)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
                logger.warning("lease state unreadable %s: %s; starting empty", self.path, e)
                return {}
            if not isinstance(data, dict):
                logger.warning("lease state root not object; starting empty")
                return {}
            seats_raw = data.get("seats")
            if not isinstance(seats_raw, list):
                logger.warning("lease state missing seats[]; starting empty")
                return {}
            out: dict[str, LeaseStateRow] = {}
            for item in seats_raw:
                if not isinstance(item, dict):
                    continue
                row = LeaseStateRow.from_json_dict(item)
                if row is None:
                    continue
                out[row.seat_id] = row
            return out

    def write_rows(self, rows: dict[str, LeaseStateRow] | list[LeaseStateRow]) -> None:
        """Replace snapshot with the given rows (atomic tmp → rename)."""
        if isinstance(rows, dict):
            items = list(rows.values())
        else:
            items = list(rows)
        payload = {
            "version": SCHEMA_VERSION,
            "updated_at": _fmt_dt(_utcnow()),
            "seats": [r.to_json_dict() for r in sorted(items, key=lambda r: r.seat_id)],
        }
        body = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(body, encoding="utf-8")
            os.replace(tmp, self.path)

    def clear(self) -> None:
        self.write_rows({})


def row_from_slot(slot: Any) -> LeaseStateRow | None:
    """Build a snapshot row from a WorkerSlot.

    Static free seats are not persisted; free spawned-warm seats are persisted so
    the floor survives a gateway restart (reconciled against factory live jobs).
    """
    state = getattr(slot, "state", None)
    session_id = getattr(slot, "session_id", None)
    seat_id = getattr(slot, "seat_id", None)
    spawned_warm = bool(getattr(slot, "spawned_warm", False))
    if not seat_id:
        return None
    if state == "free":
        if not spawned_warm:
            return None
    elif state not in ("leased", "parked") or not session_id:
        return None
    return LeaseStateRow(
        seat_id=str(seat_id),
        state=state,
        session_id=str(session_id or ""),
        kind=str(getattr(slot, "kind", "desktop") or "desktop"),
        agent_id=getattr(slot, "agent_id", None),
        job_id=getattr(slot, "job_id", None),
        expires_at=getattr(slot, "expires_at", None),
        parked_at=getattr(slot, "parked_at", None),
        tenant_id=getattr(slot, "tenant_id", None),
        parked_ttl_sec=getattr(slot, "parked_ttl_sec", None),
        ephemeral=bool(getattr(slot, "ephemeral", False)),
        spawned_warm=spawned_warm,
        factory_handle=getattr(slot, "factory_handle", None),
        seat_token=getattr(slot, "seat_token", None),
        base_url=str(getattr(slot, "base_url", "") or "").rstrip("/"),
        vnc_url=str(getattr(slot, "vnc_url", "") or ""),
        inventory_vnc_url=str(
            getattr(slot, "inventory_vnc_url", None)
            or getattr(slot, "vnc_url", "")
            or ""
        ),
        provider=getattr(slot, "provider", None),
        provider_session_id=getattr(slot, "provider_session_id", None),
        cloud_watch_url=getattr(slot, "cloud_watch_url", None),
        cloud_unlock=getattr(slot, "cloud_unlock", None),
        bound_serial=getattr(slot, "bound_serial", None),
        warm_spawned=bool(getattr(slot, "warm_spawned", False)),
        attached_workspace_id=getattr(slot, "attached_workspace_id", None),
        workspace_auto_export=bool(getattr(slot, "workspace_auto_export", False)),
        workspace_status=str(getattr(slot, "workspace_status", None) or "none"),
        preserve_state=bool(getattr(slot, "preserve_state", False)),
        seat_state_status=str(getattr(slot, "seat_state_status", None) or "none"),
        video_requested=bool(getattr(slot, "video_requested", False)),
        video_recording_id=getattr(slot, "video_recording_id", None),
        video_fps=getattr(slot, "video_fps", None),
        vnc_token=(
            getattr(slot, "vnc_token", None) if state == "leased" else None
        ),
        vnc_token_expires_at=(
            getattr(slot, "vnc_token_expires_at", None)
            if state == "leased"
            else None
        ),
        vnc_control_code_hash=(
            getattr(slot, "vnc_control_code_hash", None)
            if state == "leased"
            else None
        ),
        vnc_control_code_expires_at=(
            getattr(slot, "vnc_control_code_expires_at", None)
            if state == "leased"
            else None
        ),
        vnc_control_until=(
            getattr(slot, "vnc_control_until", None)
            if state == "leased"
            else None
        ),
    )


def apply_row_to_slot(slot: Any, row: LeaseStateRow) -> None:
    """Copy durable fields from a row onto an existing inventory WorkerSlot."""
    slot.state = row.state
    slot.session_id = row.session_id or None
    slot.spawned_warm = bool(row.spawned_warm)
    slot.agent_id = row.agent_id
    slot.job_id = row.job_id
    slot.expires_at = row.expires_at
    slot.parked_at = row.parked_at
    slot.tenant_id = row.tenant_id
    slot.parked_ttl_sec = row.parked_ttl_sec
    slot.attached_workspace_id = row.attached_workspace_id
    slot.workspace_auto_export = bool(row.workspace_auto_export)
    status = (row.workspace_status or "none").strip() or "none"
    if status not in ("none", "importing", "ready", "failed"):
        status = "none"
    slot.workspace_status = status
    slot.preserve_state = bool(row.preserve_state)
    seat_status = (row.seat_state_status or "none").strip() or "none"
    if seat_status not in ("none", "restoring", "ready", "error"):
        seat_status = "none"
    slot.seat_state_status = seat_status
    slot.seat_state_exported = False
    slot.workspace_auto_exported = False
    if row.provider_session_id is not None:
        slot.provider_session_id = row.provider_session_id
    if row.cloud_watch_url is not None:
        slot.cloud_watch_url = row.cloud_watch_url
    if row.cloud_unlock is not None:
        slot.cloud_unlock = row.cloud_unlock
    if row.bound_serial is not None:
        slot.bound_serial = row.bound_serial
    slot.video_requested = bool(row.video_requested)
    slot.video_recording_id = row.video_recording_id
    slot.video_fps = row.video_fps
    if row.seat_token is not None:
        slot.seat_token = row.seat_token
    # Watch auth lives only while leased (parked rows must not retain tokens).
    leased = row.state == "leased"
    slot.vnc_token = row.vnc_token if leased else None
    slot.vnc_token_expires_at = row.vnc_token_expires_at if leased else None
    slot.vnc_control_code_hash = row.vnc_control_code_hash if leased else None
    slot.vnc_control_code_expires_at = (
        row.vnc_control_code_expires_at if leased else None
    )
    slot.vnc_control_until = row.vnc_control_until if leased else None
    # Prefer live inventory urls; keep cloud watch via cloud_watch_url.
    if row.bound_serial and getattr(slot, "kind", None) == "phone" and not slot.provider:
        from physical_phone_seats import vnc_url_with_udid

        base = slot.inventory_vnc_url or slot.vnc_url
        slot.vnc_url = vnc_url_with_udid(base, row.bound_serial)
