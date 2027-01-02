"""Video capture bookkeeping mixin for SessionPool.

Pure move from ``pool.py`` (behavior unchanged). ``VideoMixin`` is mixed into
``SessionPool`` and expects the host class to provide the lock, queued video
finalizes and core helpers declared in the ``TYPE_CHECKING`` block below.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pool import WorkerSlot


@dataclass
class VideoFinalize:
    """A worker capture queued for stop+pull (lease-TTL park / sweep-expire).

    `destroy_handle` (optional, opaque) is an ephemeral (burst) factory handle
    to destroy **after** the caller has pulled the video off that worker.
    """

    session_id: str
    worker_url: str
    recording_id: str | None = None
    fps: int | None = None
    destroy_handle: str | None = None
    seat_token: str | None = None


class VideoMixin:
    """Per-session video capture request/handle bookkeeping (see module docstring)."""

    if TYPE_CHECKING:
        _lock: Any
        _lease_state_dirty: bool
        _pending_video_finalize: list[VideoFinalize]

        def _find_locked(self, session_id: str) -> WorkerSlot | None: ...

        def persist_lease_state(self) -> None: ...

    def set_video_requested(self, session_id: str, value: bool) -> bool:
        """Remember record_video opt-in for this session (survives park → acquire)."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            slot.video_requested = bool(value)
            self._lease_state_dirty = True
        self.persist_lease_state()
        return True

    def get_video_requested(self, session_id: str) -> bool:
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            return bool(slot.video_requested)

    def set_video_recording(
        self, session_id: str, recording_id: str | None, *, fps: int | None = None
    ) -> bool:
        """Attach (or clear) the active worker capture handle for this session."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free":
                return False
            slot.video_recording_id = recording_id
            slot.video_fps = int(fps) if (recording_id and fps is not None) else None
            self._lease_state_dirty = True
        self.persist_lease_state()
        return True

    def get_video_recording(self, session_id: str) -> tuple[str, int | None] | None:
        """(recording_id, fps) for a leased/parked session with an active capture."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free" or not slot.video_recording_id:
                return None
            return slot.video_recording_id, slot.video_fps

    def take_video_recording(
        self, session_id: str
    ) -> tuple[str, int | None] | None:
        """Atomically take the capture handle off the slot (app-driven park/recycle)."""
        with self._lock:
            slot = self._find_locked(session_id)
            if not slot or slot.state == "free" or not slot.video_recording_id:
                return None
            handle = (slot.video_recording_id, slot.video_fps)
            slot.video_recording_id = None
            slot.video_fps = None
            self._lease_state_dirty = True
        self.persist_lease_state()
        return handle

    def drain_video_finalizes(self) -> list[VideoFinalize]:
        """Captures stopped by lease-TTL park / sweep; caller must pull before reset."""
        with self._lock:
            out = list(self._pending_video_finalize)
            self._pending_video_finalize.clear()
            return out

    def _queue_video_finalize_locked(
        self, slot: WorkerSlot, *, destroy_handle: str | None = None
    ) -> bool:
        """Queue a stop+pull for this slot. Returns True when one was queued."""
        if slot.video_recording_id and slot.session_id:
            self._pending_video_finalize.append(
                VideoFinalize(
                    session_id=slot.session_id,
                    worker_url=slot.base_url,
                    recording_id=slot.video_recording_id,
                    fps=slot.video_fps,
                    destroy_handle=destroy_handle,
                    seat_token=slot.seat_token,
                )
            )
            slot.video_recording_id = None
            slot.video_fps = None
            return True
        return False
