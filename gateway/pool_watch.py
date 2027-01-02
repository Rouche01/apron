"""Desktop watch (noVNC) view-token / control-code lifecycle mixin for SessionPool.

Pure move from ``pool.py`` (behavior unchanged). ``WatchMixin`` is mixed into
``SessionPool`` and expects the host class to provide the lock, slot list, watch
revocation queue and core helpers declared in the ``TYPE_CHECKING`` block below.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal

from physical_phone_seats import vnc_url_with_udid
from watch_auth import format_utc, mint_view_token, watch_url_with_token

if TYPE_CHECKING:
    from pool import WorkerSlot

logger = logging.getLogger("computer.gateway.pool")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class WatchRevocation:
    """A parked/freed desktop watch token queued for worker revocation.

    `token` is the old view token so the worker can ignore a stale revoke that
    raced with a rotate/re-push for a newer lease interval.
    """

    session_id: str
    worker_url: str
    token: str | None = None
    seat_token: str | None = None


@dataclass
class WatchTokenState:
    """Leased desktop watch token snapshot (reaper re-push after worker restart)."""

    session_id: str
    seat_id: str
    worker_url: str
    token: str
    expires_at: datetime | None = None


@dataclass
class WatchControlArm:
    """Result of atomically arming a watch control code on a leased desktop."""

    session_id: str
    seat_id: str
    worker_url: str
    code_hash: str
    code_expires_at: datetime
    control_until: datetime
    ttl_sec: int


@dataclass
class WatchControlTarget:
    session_id: str
    seat_id: str
    worker_url: str


@dataclass
class WatchControlResult:
    arm: WatchControlArm | None = None
    target: WatchControlTarget | None = None
    error: Literal["not_found", "not_desktop"] | None = None


class WatchMixin:
    """Desktop watch token + control-code bookkeeping (see module docstring)."""

    if TYPE_CHECKING:
        _lock: Any
        _slots: list[WorkerSlot]
        _lease_state_dirty: bool
        _pending_watch_revocations: list[WatchRevocation]
        _timeout: float

        def _find_locked(self, session_id: str) -> WorkerSlot | None: ...

        def _park_expired_leases_locked(self, now: datetime) -> bool: ...

        def persist_lease_state(self) -> None: ...

        def _flush_lease_state_if_dirty(self) -> None: ...

        def worker_post(
            self,
            worker_url: str,
            path: str,
            body: dict | None = None,
            *,
            timeout: float | None = None,
            seat_token: str | None = None,
        ) -> tuple[int, Any]: ...

        def worker_health(
            self, worker_base_url: str, *, timeout: float = 1.0
        ) -> dict[str, Any] | None: ...

    def _clear_watch_fields_locked(self, slot: WorkerSlot) -> None:
        slot.vnc_token = None
        slot.vnc_token_expires_at = None
        slot.vnc_control_code_hash = None
        slot.vnc_control_code_expires_at = None
        slot.vnc_control_until = None

    def _mint_vnc_token_locked(self, slot: WorkerSlot, now: datetime) -> None:
        """Mint/rotate the per-lease desktop watch token (under lock)."""
        if slot.kind != "desktop" or slot.provider or slot.cloud_watch_url:
            return
        if slot.state != "leased" or slot.expires_at is None:
            return
        slot.vnc_token = mint_view_token()
        slot.vnc_token_expires_at = slot.expires_at
        # A new lease interval invalidates any code armed for the prior one.
        slot.vnc_control_code_hash = None
        slot.vnc_control_code_expires_at = None
        slot.vnc_control_until = None
        self._lease_state_dirty = True

    def _queue_watch_revocation_locked(self, slot: WorkerSlot) -> bool:
        """Queue a worker watch revocation for this park/free transition.

        Clears watch auth state on the slot. At most one revocation is queued
        per transition because the fields are cleared here.
        """
        had_watch = bool(
            slot.vnc_token or slot.vnc_control_code_hash or slot.vnc_control_until
        )
        if had_watch and slot.kind == "desktop" and slot.session_id:
            self._pending_watch_revocations.append(
                WatchRevocation(
                    session_id=slot.session_id,
                    worker_url=slot.base_url,
                    token=slot.vnc_token,
                    seat_token=slot.seat_token,
                )
            )
            self._lease_state_dirty = True
        self._clear_watch_fields_locked(slot)
        return had_watch

    def _expire_watch_control_codes_locked(self, now: datetime) -> bool:
        """Auto-expire unused armed codes (gateway-side mirror of worker check)."""
        changed = False
        for slot in self._slots:
            if slot.state != "leased" or not slot.vnc_control_code_hash:
                continue
            deadline = slot.vnc_control_code_expires_at or slot.vnc_control_until
            if deadline is not None and deadline <= now:
                slot.vnc_control_code_hash = None
                slot.vnc_control_code_expires_at = None
                slot.vnc_control_until = None
                changed = True
        return changed

    def effective_vnc(self, slot: WorkerSlot) -> str:
        # Cloud HITL: vendor watch_url (not scrcpy / udid).
        if slot.cloud_watch_url:
            return slot.cloud_watch_url
        base = slot.inventory_vnc_url or slot.vnc_url
        if slot.kind == "phone" and slot.bound_serial and not slot.provider:
            return vnc_url_with_udid(base, slot.bound_serial)
        # Per-lease desktop view token: only while leased; free/parked stay tokenless.
        if slot.kind == "desktop" and slot.state == "leased" and slot.vnc_token:
            return watch_url_with_token(
                slot.vnc_url,
                token=slot.vnc_token,
                expires_at=slot.vnc_token_expires_at,
            )
        return slot.vnc_url

    def _effective_vnc(self, slot: WorkerSlot) -> str:
        return self.effective_vnc(slot)

    def drain_watch_revocations(self) -> list[WatchRevocation]:
        """Watch revocations queued by park / lease-TTL expiry; reaper drains."""
        with self._lock:
            out = list(self._pending_watch_revocations)
            self._pending_watch_revocations.clear()
            return out

    def leased_watch_tokens(self) -> list[WatchTokenState]:
        """Leased desktop slots carrying a live view token (reaper re-push)."""
        with self._lock:
            self._park_expired_leases_locked(_utcnow())
            out: list[WatchTokenState] = []
            for slot in self._slots:
                if (
                    slot.kind == "desktop"
                    and slot.state == "leased"
                    and slot.session_id
                    and slot.vnc_token
                ):
                    out.append(
                        WatchTokenState(
                            session_id=slot.session_id,
                            seat_id=slot.seat_id,
                            worker_url=slot.base_url,
                            token=slot.vnc_token,
                            expires_at=slot.vnc_token_expires_at,
                        )
                    )
        self._flush_lease_state_if_dirty()
        return out

    def arm_watch_control(
        self,
        session_id: str,
        *,
        code_hash: str,
        ttl_sec: int,
        code_ttl_sec: int,
    ) -> WatchControlResult:
        """Arm a pending one-time control code hash on a leased desktop slot."""
        now = _utcnow()
        arm: WatchControlArm | None = None
        error: Literal["not_found", "not_desktop"] | None = None
        with self._lock:
            self._park_expired_leases_locked(now)
            slot = self._find_locked(session_id)
            if not slot or slot.state != "leased" or slot.expires_at is None:
                error = "not_found"
            elif slot.kind != "desktop":
                error = "not_desktop"
            else:
                control_until = slot.expires_at
                code_expires_at = now + timedelta(seconds=max(1, int(code_ttl_sec)))
                if code_expires_at > control_until:
                    code_expires_at = control_until
                slot.vnc_control_code_hash = code_hash
                slot.vnc_control_code_expires_at = code_expires_at
                slot.vnc_control_until = control_until
                self._lease_state_dirty = True
                arm = WatchControlArm(
                    session_id=session_id,
                    seat_id=slot.seat_id,
                    worker_url=slot.base_url,
                    code_hash=code_hash,
                    code_expires_at=code_expires_at,
                    control_until=control_until,
                    ttl_sec=int(ttl_sec),
                )
        if arm is not None:
            self.persist_lease_state()
        else:
            self._flush_lease_state_if_dirty()
        return WatchControlResult(arm=arm, error=error)

    def disable_watch_control(
        self, session_id: str, *, expected_hash: str | None = None
    ) -> WatchControlResult:
        """Clear armed/active control fields on a leased desktop slot."""
        now = _utcnow()
        target: WatchControlTarget | None = None
        error: Literal["not_found", "not_desktop"] | None = None
        changed = False
        with self._lock:
            self._park_expired_leases_locked(now)
            slot = self._find_locked(session_id)
            if not slot or slot.state != "leased":
                error = "not_found"
            elif slot.kind != "desktop":
                error = "not_desktop"
            else:
                target = WatchControlTarget(
                    session_id=session_id,
                    seat_id=slot.seat_id,
                    worker_url=slot.base_url,
                )
                if (
                    expected_hash is None
                    or slot.vnc_control_code_hash == expected_hash
                ):
                    if (
                        slot.vnc_control_code_hash
                        or slot.vnc_control_code_expires_at
                        or slot.vnc_control_until
                    ):
                        changed = True
                    slot.vnc_control_code_hash = None
                    slot.vnc_control_code_expires_at = None
                    slot.vnc_control_until = None
                    if changed:
                        self._lease_state_dirty = True
        if target is not None and changed:
            self.persist_lease_state()
        else:
            self._flush_lease_state_if_dirty()
        return WatchControlResult(target=target, error=error)

    def _watch_timeout(self) -> float:
        return min(5.0, max(0.5, self._timeout))

    def _post_watch(
        self,
        worker_url: str,
        path: str,
        body: dict[str, Any],
        *,
        label: str,
        seat_token: str | None = None,
    ) -> bool:
        """Best-effort watch auth push/revoke; failures are logged and never fatal."""
        try:
            kwargs: dict[str, Any] = {"timeout": self._watch_timeout()}
            if seat_token:
                kwargs["seat_token"] = seat_token
            status, _data = self.worker_post(worker_url, path, body, **kwargs)
        except Exception as e:
            logger.warning("%s failed worker=%s: %s", label, worker_url, e)
            return False
        if status >= 400:
            logger.warning("%s failed worker=%s status=%s", label, worker_url, status)
            return False
        return True

    def push_watch_token(
        self,
        worker_url: str,
        token: str | None,
        expires_at: datetime | None,
    ) -> bool:
        """POST /session/vnc-token: set/replace view token (or clear when null)."""
        body = {
            "vnc_token": token,
            "vnc_token_expires_at": format_utc(expires_at) if expires_at else None,
        }
        return self._post_watch(
            worker_url, "/session/vnc-token", body, label="watch token push"
        )

    def revoke_watch_token(
        self,
        worker_url: str,
        *,
        token: str | None = None,
        seat_token: str | None = None,
    ) -> bool:
        """POST /session/vnc-token with null token → clear watch state + close WS.

        `revoke_token` lets the worker ignore a stale revoke that raced with a
        newer rotate/re-push for the same worker.
        """
        body: dict[str, Any] = {"vnc_token": None, "vnc_token_expires_at": None}
        if token:
            body["revoke_token"] = token
        return self._post_watch(
            worker_url,
            "/session/vnc-token",
            body,
            label="watch token revoke",
            seat_token=seat_token,
        )

    def push_watch_control(self, worker_url: str, body: dict[str, Any]) -> bool:
        """POST /session/vnc-control (arm hash+expiry, or {enabled: false})."""
        return self._post_watch(
            worker_url, "/session/vnc-control", body, label="watch control push"
        )

    def worker_watch_token_present(self, worker_base_url: str) -> bool | None:
        """Worker /health `watch_token_present`; None if missing (old worker)."""
        data = self.worker_health(worker_base_url)
        if not isinstance(data, dict):
            return None
        val = data.get("watch_token_present")
        return val if isinstance(val, bool) else None
