"""Durable workspace artifacts — forkable backpacks distinct from SEAT_WORK_DIR.

Local BlobStore layout (MVP). S3 can reuse recording_blob later via WORKSPACE_BACKEND.
Per-workspace byte cap defaults to 256 MiB (aligned with SEAT_WORK_MAX_BYTES).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from recording_blob import BlobStore, LocalBlobStore

logger = logging.getLogger("computer.gateway.workspace")

_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_TENANT = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_REL_PATH = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._/-]+$")

ANON_TENANT = "anon"
DEFAULT_TTL_SEC = 604800  # 7d
DEFAULT_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB
DEFAULT_SEAT_STATE_MAX_BYTES = 128 * 1024 * 1024  # 128 MiB
SEAT_STATE_FILE = "firefox.tar.gz"
# Reserved artifact path segment (dot-prefixed) that artifact routes must never expose.
SEAT_STATE_ARTIFACT_SEGMENT = ".seat-state"


class WorkspaceQuotaExceeded(Exception):
    """Workspace, tenant, or seat-state durable quota would be exceeded."""

    def __init__(self, message: str, *, used: int, limit: int) -> None:
        super().__init__(message)
        self.used = used
        self.limit = limit


class ReservedArtifactPath(ValueError):
    """Artifact path targets the reserved .seat-state namespace."""


class WorkspaceNotFound(Exception):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _tenant_seg(tenant_id: str | None) -> str:
    tid = (tenant_id or "").strip() or ANON_TENANT
    if not _SAFE_TENANT.match(tid):
        raise ValueError(f"invalid tenant_id: {tenant_id!r}")
    return tid


def _validate_workspace_id(workspace_id: str) -> str:
    wid = (workspace_id or "").strip()
    if not wid or not _SAFE_ID.match(wid):
        raise ValueError(f"invalid workspace_id: {workspace_id!r}")
    return wid


def _validate_artifact_path(path: str) -> str:
    p = (path or "").strip().replace("\\", "/")
    if not p or not _SAFE_REL_PATH.match(p) or p.endswith("/"):
        raise ValueError(f"invalid artifact path: {path!r}")
    return p


def _validate_artifact_rel(path: str) -> str:
    """Validate an artifact path and reject the reserved .seat-state namespace."""
    rel = _validate_artifact_path(path)
    if rel.split("/", 1)[0] == SEAT_STATE_ARTIFACT_SEGMENT:
        raise ReservedArtifactPath(f"reserved artifact path: {rel!r}")
    return rel


def build_workspace_blob_store(*, local_root: Path | None = None) -> BlobStore:
    """MVP: local only. WORKSPACE_DIR or /data/workspaces (fallback .data/workspaces)."""
    if local_root is not None:
        local_root.mkdir(parents=True, exist_ok=True)
        logger.info("workspace blob backend=local root=%s", local_root)
        return LocalBlobStore(local_root)
    env_root = os.environ.get("WORKSPACE_DIR", "").strip()
    preferred = Path(env_root or "/data/workspaces")
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        root = preferred
    except OSError:
        root = Path.cwd() / ".data" / "workspaces"
        root.mkdir(parents=True, exist_ok=True)
        logger.warning("WORKSPACE_DIR %s not writable; using %s", preferred, root)
    logger.info("workspace blob backend=local root=%s", root)
    return LocalBlobStore(root)


class WorkspaceStore:
    """Manifest + artifact blobs. Eager fork copies all keys under the workspace prefix."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        ttl_sec: int | None = None,
        max_bytes: int | None = None,
        seat_state_max_bytes: int | None = None,
        blob: BlobStore | None = None,
        quota_bytes_by_tenant: dict[str, int] | None = None,
    ) -> None:
        try:
            self.ttl_sec = max(
                60,
                int(
                    ttl_sec
                    if ttl_sec is not None
                    else os.environ.get("WORKSPACE_TTL_SEC", str(DEFAULT_TTL_SEC))
                ),
            )
        except ValueError:
            self.ttl_sec = DEFAULT_TTL_SEC
        try:
            self.max_bytes = max(
                1,
                int(
                    max_bytes
                    if max_bytes is not None
                    else os.environ.get(
                        "WORKSPACE_MAX_BYTES", str(DEFAULT_MAX_BYTES)
                    )
                ),
            )
        except ValueError:
            self.max_bytes = DEFAULT_MAX_BYTES
        try:
            self.seat_state_max_bytes = max(
                1,
                int(
                    seat_state_max_bytes
                    if seat_state_max_bytes is not None
                    else os.environ.get(
                        "SEAT_STATE_MAX_BYTES", str(DEFAULT_SEAT_STATE_MAX_BYTES)
                    )
                ),
            )
        except ValueError:
            self.seat_state_max_bytes = DEFAULT_SEAT_STATE_MAX_BYTES
        self._lock = threading.RLock()
        self._quota = dict(quota_bytes_by_tenant or {})
        if blob is not None:
            self.blob = blob
            self.root = Path(root) if root is not None else Path(".")
        else:
            local_root = Path(root) if root is not None else None
            self.blob = build_workspace_blob_store(local_root=local_root)
            self.root = (
                local_root
                if local_root is not None
                else getattr(self.blob, "root", Path("."))
            )

    def set_quota_bytes(self, tenant_id: str, limit: int | None) -> None:
        tid = (tenant_id or "").strip()
        if not tid:
            return
        with self._lock:
            if limit is None or limit <= 0:
                self._quota.pop(tid, None)
            else:
                self._quota[tid] = int(limit)

    def _prefix(self, tenant_seg: str, workspace_id: str) -> str:
        return f"t/{tenant_seg}/w/{workspace_id}/"

    def _index_key(self, workspace_id: str) -> str:
        return f"_workspaces/{workspace_id}.json"

    def _resolve_prefix(self, workspace_id: str) -> str | None:
        wid = _validate_workspace_id(workspace_id)
        raw = self.blob.get(self._index_key(wid))
        if not raw:
            return None
        try:
            idx = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        tenant_seg = str(idx.get("tenant_seg") or ANON_TENANT)
        return self._prefix(tenant_seg, wid)

    def _read_meta_at(self, prefix: str) -> dict[str, Any] | None:
        raw = self.blob.get(f"{prefix}meta.json")
        if not raw:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _write_meta_at(self, prefix: str, meta: dict[str, Any]) -> None:
        payload = (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8")
        self.blob.put(f"{prefix}meta.json", payload, content_type="application/json")

    def _artifact_key(self, prefix: str, rel_path: str) -> str:
        return f"{prefix}artifacts/{rel_path}"

    def _seat_state_key(self, prefix: str) -> str:
        """Seat-state blob lives outside the artifacts/ sub-prefix."""
        return f"{prefix}seat-state/{SEAT_STATE_FILE}"

    @staticmethod
    def _seat_state_bytes(meta: dict[str, Any]) -> int:
        entry = meta.get("seat_state")
        if not isinstance(entry, dict):
            return 0
        try:
            return max(0, int(entry.get("bytes") or 0))
        except (TypeError, ValueError):
            return 0

    def _usage_bytes_tenant(self, tenant_id: str | None) -> int:
        seg = _tenant_seg(tenant_id)
        return sum(sz for _, sz in self.blob.list_keys(f"t/{seg}/"))

    def _check_tenant_quota(self, tenant_id: str | None, *, extra: int = 0) -> None:
        tid = (tenant_id or "").strip()
        if not tid or tid not in self._quota:
            return
        limit = self._quota[tid]
        used = self._usage_bytes_tenant(tid)
        if used + extra > limit:
            raise WorkspaceQuotaExceeded(
                f"workspace tenant quota exceeded for {tid}",
                used=used,
                limit=limit,
            )

    def _check_workspace_cap(self, meta: dict[str, Any], *, extra: int = 0) -> None:
        used = int(meta.get("bytes") or 0)
        if used + extra > self.max_bytes:
            raise WorkspaceQuotaExceeded(
                f"workspace would use {used + extra} bytes > WORKSPACE_MAX_BYTES={self.max_bytes}",
                used=used,
                limit=self.max_bytes,
            )

    def belongs_to_tenant(self, workspace_id: str, tenant_id: str) -> bool:
        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                return False
            meta = self._read_meta_at(prefix)
            if not meta:
                return False
            want = (tenant_id or "").strip() or ANON_TENANT
            got = (meta.get("tenant_id") or ANON_TENANT).strip() or ANON_TENANT
            return got == want

    def create(
        self,
        *,
        tenant_id: str | None = None,
        label: str | None = None,
        ttl_sec: int | None = None,
        forked_from: str | None = None,
    ) -> dict[str, Any]:
        """Create an empty workspace. Returns meta."""
        now = _utcnow()
        ttl = max(60, int(ttl_sec)) if ttl_sec is not None else self.ttl_sec
        with self._lock:
            self._check_tenant_quota(tenant_id)
            wid = uuid.uuid4().hex
            tenant_seg = _tenant_seg(tenant_id)
            prefix = self._prefix(tenant_seg, wid)
            meta: dict[str, Any] = {
                "id": wid,
                "tenant_id": tenant_seg,
                "label": (label or "").strip() or None,
                "created_at": _iso(now),
                "updated_at": _iso(now),
                "expires_at": _iso(now + timedelta(seconds=ttl)),
                "forked_from": forked_from,
                "bytes": 0,
                "artifact_count": 0,
                "artifacts": [],
                "seat_state": None,
                "max_bytes": self.max_bytes,
            }
            self.blob.put(
                self._index_key(wid),
                json.dumps({"tenant_seg": tenant_seg, "workspace_id": wid}).encode(
                    "utf-8"
                ),
                content_type="application/json",
            )
            self._write_meta_at(prefix, meta)
            return dict(meta)

    def get(self, workspace_id: str) -> dict[str, Any] | None:
        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                return None
            meta = self._read_meta_at(prefix)
            return dict(meta) if meta else None

    def list(
        self,
        *,
        tenant_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(1000, int(limit)))
        with self._lock:
            out: list[dict[str, Any]] = []
            for key, _sz in self.blob.list_keys("_workspaces/"):
                if not key.endswith(".json"):
                    continue
                raw = self.blob.get(key)
                if not raw:
                    continue
                try:
                    idx = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                wid = str(idx.get("workspace_id") or "")
                if not wid:
                    continue
                prefix = self._resolve_prefix(wid)
                if not prefix:
                    continue
                meta = self._read_meta_at(prefix)
                if not meta:
                    continue
                if tenant_id is not None:
                    seg = _tenant_seg(tenant_id)
                    if (meta.get("tenant_id") or ANON_TENANT) != seg:
                        continue
                out.append(dict(meta))
            out.sort(key=lambda m: str(m.get("created_at") or ""), reverse=True)
            return out[:limit]

    def put_artifact(
        self,
        workspace_id: str,
        path: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        """Write/replace one artifact. Enforces per-workspace + tenant quotas."""
        rel = _validate_artifact_rel(path)
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("artifact data must be bytes")
        payload = bytes(data)
        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                raise WorkspaceNotFound(workspace_id)
            meta = self._read_meta_at(prefix)
            if not meta:
                raise WorkspaceNotFound(workspace_id)

            artifacts = list(meta.get("artifacts") or [])
            old_bytes = 0
            remaining: list[dict[str, Any]] = []
            for art in artifacts:
                if not isinstance(art, dict):
                    continue
                if art.get("path") == rel:
                    old_bytes = int(art.get("bytes") or 0)
                    continue
                remaining.append(art)

            delta = len(payload) - old_bytes
            if delta > 0:
                self._check_workspace_cap(meta, extra=delta)
                self._check_tenant_quota(meta.get("tenant_id"), extra=delta)

            key = self._artifact_key(prefix, rel)
            self.blob.put(key, payload, content_type=content_type)
            remaining.append(
                {
                    "path": rel,
                    "bytes": len(payload),
                    "content_type": content_type,
                }
            )
            remaining.sort(key=lambda a: str(a.get("path") or ""))
            meta["artifacts"] = remaining
            meta["artifact_count"] = len(remaining)
            meta["bytes"] = sum(int(a.get("bytes") or 0) for a in remaining) + (
                self._seat_state_bytes(meta)
            )
            meta["updated_at"] = _iso(_utcnow())
            self._write_meta_at(prefix, meta)
            return dict(meta)

    def get_artifact(self, workspace_id: str, path: str) -> tuple[bytes, str] | None:
        rel = _validate_artifact_rel(path)
        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                return None
            meta = self._read_meta_at(prefix)
            if not meta:
                return None
            ctype = "application/octet-stream"
            for art in meta.get("artifacts") or []:
                if isinstance(art, dict) and art.get("path") == rel:
                    ctype = str(art.get("content_type") or ctype)
                    break
            else:
                return None
            raw = self.blob.get(self._artifact_key(prefix, rel))
            if raw is None:
                return None
            return raw, ctype

    def delete_artifact(self, workspace_id: str, path: str) -> dict[str, Any]:
        """Remove one artifact blob + manifest entry. Raises WorkspaceNotFound."""
        rel = _validate_artifact_rel(path)
        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                raise WorkspaceNotFound(workspace_id)
            meta = self._read_meta_at(prefix)
            if not meta:
                raise WorkspaceNotFound(workspace_id)

            artifacts = list(meta.get("artifacts") or [])
            remaining: list[dict[str, Any]] = []
            found = False
            for art in artifacts:
                if not isinstance(art, dict):
                    continue
                if art.get("path") == rel:
                    found = True
                    continue
                remaining.append(art)
            if not found:
                raise ValueError(f"artifact not found: {rel}")

            self.blob.delete_key(self._artifact_key(prefix, rel))
            remaining.sort(key=lambda a: str(a.get("path") or ""))
            meta["artifacts"] = remaining
            meta["artifact_count"] = len(remaining)
            meta["bytes"] = sum(int(a.get("bytes") or 0) for a in remaining) + (
                self._seat_state_bytes(meta)
            )
            meta["updated_at"] = _iso(_utcnow())
            self._write_meta_at(prefix, meta)
            return dict(meta)

    def put_seat_state(
        self,
        workspace_id: str,
        data: bytes,
        *,
        sha256: str | None = None,
        format_version: int = 1,
        partial: bool = False,
    ) -> dict[str, Any]:
        """Write the workspace seat-state snapshot blob + manifest entry.

        The blob is stored outside ``artifacts/`` and is never served as an
        artifact. Enforces SEAT_STATE_MAX_BYTES, the workspace cap, and tenant
        quota; seat-state bytes count toward ``meta["bytes"]``.
        """
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("seat state data must be bytes")
        payload = bytes(data)
        size = len(payload)
        digest = (sha256 or "").strip().lower() or hashlib.sha256(payload).hexdigest()
        if size > self.seat_state_max_bytes:
            raise WorkspaceQuotaExceeded(
                f"seat state {size} bytes > SEAT_STATE_MAX_BYTES={self.seat_state_max_bytes}",
                used=size,
                limit=self.seat_state_max_bytes,
            )
        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                raise WorkspaceNotFound(workspace_id)
            meta = self._read_meta_at(prefix)
            if not meta:
                raise WorkspaceNotFound(workspace_id)

            old_seat_bytes = self._seat_state_bytes(meta)
            delta = size - old_seat_bytes
            if delta > 0:
                self._check_workspace_cap(meta, extra=delta)
                self._check_tenant_quota(meta.get("tenant_id"), extra=delta)

            self.blob.put(
                self._seat_state_key(prefix),
                payload,
                content_type="application/gzip",
            )
            meta["seat_state"] = {
                "file": SEAT_STATE_FILE,
                "bytes": size,
                "sha256": digest,
                "created_at": _iso(_utcnow()),
                "format_version": int(format_version),
                "partial": bool(partial),
            }
            meta["bytes"] = sum(
                int(a.get("bytes") or 0)
                for a in meta.get("artifacts") or []
                if isinstance(a, dict)
            ) + size
            meta["updated_at"] = _iso(_utcnow())
            self._write_meta_at(prefix, meta)
            return dict(meta)

    def get_seat_state(
        self, workspace_id: str
    ) -> tuple[bytes, dict[str, Any]] | None:
        """Return ``(blob_bytes, manifest_seat_state)`` or None when absent."""
        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                return None
            meta = self._read_meta_at(prefix)
            if not meta:
                return None
            entry = meta.get("seat_state")
            if not isinstance(entry, dict):
                return None
            raw = self.blob.get(self._seat_state_key(prefix))
            if raw is None:
                return None
            return raw, dict(entry)

    def delete_seat_state(self, workspace_id: str) -> dict[str, Any]:
        """Remove the seat-state blob + manifest entry (idempotent).

        Raises WorkspaceNotFound when the workspace itself is missing.
        """
        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                raise WorkspaceNotFound(workspace_id)
            meta = self._read_meta_at(prefix)
            if not meta:
                raise WorkspaceNotFound(workspace_id)
            self.blob.delete_key(self._seat_state_key(prefix))
            if not isinstance(meta.get("seat_state"), dict):
                return dict(meta)
            meta["seat_state"] = None
            meta["bytes"] = sum(
                int(a.get("bytes") or 0)
                for a in meta.get("artifacts") or []
                if isinstance(a, dict)
            )
            meta["updated_at"] = _iso(_utcnow())
            self._write_meta_at(prefix, meta)
            return dict(meta)

    def mirror_artifacts(
        self,
        workspace_id: str,
        files: list[tuple[str, bytes, str]],
    ) -> dict[str, Any]:
        """Replace workspace contents with exactly ``files`` (seat → durable mirror).

        Upserts each (path, data, content_type), then deletes durable paths not
        present in ``files``. Empty ``files`` clears all artifacts.
        """
        # Validate paths up front (outside lock for clearer errors).
        normalized: list[tuple[str, bytes, str]] = []
        seen: set[str] = set()
        for path, data, content_type in files:
            rel = _validate_artifact_rel(path)
            if rel in seen:
                raise ValueError(f"duplicate artifact path in mirror: {rel!r}")
            seen.add(rel)
            if not isinstance(data, (bytes, bytearray)):
                raise TypeError("artifact data must be bytes")
            ctype = (content_type or "application/octet-stream").strip() or (
                "application/octet-stream"
            )
            normalized.append((rel, bytes(data), ctype))

        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                raise WorkspaceNotFound(workspace_id)
            meta = self._read_meta_at(prefix)
            if not meta:
                raise WorkspaceNotFound(workspace_id)

            old_by_path: dict[str, int] = {}
            for art in meta.get("artifacts") or []:
                if isinstance(art, dict) and isinstance(art.get("path"), str):
                    old_by_path[str(art["path"])] = int(art.get("bytes") or 0)

            seat_bytes = self._seat_state_bytes(meta)
            new_total = sum(len(payload) for _, payload, _ in normalized)
            mirror_total = new_total + seat_bytes
            if mirror_total > self.max_bytes:
                raise WorkspaceQuotaExceeded(
                    f"mirror {mirror_total} bytes > WORKSPACE_MAX_BYTES={self.max_bytes}",
                    used=mirror_total,
                    limit=self.max_bytes,
                )
            old_artifacts_total = sum(old_by_path.values())
            delta = new_total - old_artifacts_total
            if delta > 0:
                self._check_tenant_quota(meta.get("tenant_id"), extra=delta)

            keep = {rel for rel, _, _ in normalized}
            for old_path in list(old_by_path):
                if old_path not in keep:
                    self.blob.delete_key(self._artifact_key(prefix, old_path))

            new_artifacts: list[dict[str, Any]] = []
            for rel, payload, ctype in normalized:
                self.blob.put(
                    self._artifact_key(prefix, rel),
                    payload,
                    content_type=ctype,
                )
                new_artifacts.append(
                    {
                        "path": rel,
                        "bytes": len(payload),
                        "content_type": ctype,
                    }
                )
            new_artifacts.sort(key=lambda a: str(a.get("path") or ""))
            meta["artifacts"] = new_artifacts
            meta["artifact_count"] = len(new_artifacts)
            # Seat-state manifest entry + blob are preserved by the mirror.
            meta["bytes"] = new_total + seat_bytes
            meta["updated_at"] = _iso(_utcnow())
            self._write_meta_at(prefix, meta)
            return dict(meta)

    def fork(
        self,
        workspace_id: str,
        *,
        label: str | None = None,
        ttl_sec: int | None = None,
    ) -> dict[str, Any]:
        """Eager copy: new id + duplicate all artifact blobs."""
        with self._lock:
            src_prefix = self._resolve_prefix(workspace_id)
            if not src_prefix:
                raise WorkspaceNotFound(workspace_id)
            src_meta = self._read_meta_at(src_prefix)
            if not src_meta:
                raise WorkspaceNotFound(workspace_id)

            tenant_id = src_meta.get("tenant_id")
            src_artifacts_bytes = sum(
                int(a.get("bytes") or 0)
                for a in src_meta.get("artifacts") or []
                if isinstance(a, dict)
            )
            src_seat_bytes = self._seat_state_bytes(src_meta)
            src_bytes = src_artifacts_bytes + src_seat_bytes
            self._check_tenant_quota(tenant_id, extra=src_bytes)
            if src_seat_bytes > self.seat_state_max_bytes:
                raise WorkspaceQuotaExceeded(
                    f"source seat state {src_seat_bytes} bytes > SEAT_STATE_MAX_BYTES={self.seat_state_max_bytes}",
                    used=src_seat_bytes,
                    limit=self.seat_state_max_bytes,
                )
            if src_bytes > self.max_bytes:
                raise WorkspaceQuotaExceeded(
                    f"source workspace {src_bytes} bytes > WORKSPACE_MAX_BYTES={self.max_bytes}",
                    used=src_bytes,
                    limit=self.max_bytes,
                )

            # create without releasing lock — inline
            now = _utcnow()
            ttl = max(60, int(ttl_sec)) if ttl_sec is not None else self.ttl_sec
            new_id = uuid.uuid4().hex
            tenant_seg = _tenant_seg(tenant_id if isinstance(tenant_id, str) else None)
            new_prefix = self._prefix(tenant_seg, new_id)

            new_artifacts: list[dict[str, Any]] = []
            for art in src_meta.get("artifacts") or []:
                if not isinstance(art, dict):
                    continue
                rel = art.get("path")
                if not isinstance(rel, str):
                    continue
                rel = _validate_artifact_rel(rel)
                raw = self.blob.get(self._artifact_key(src_prefix, rel))
                if raw is None:
                    continue
                ctype = str(art.get("content_type") or "application/octet-stream")
                self.blob.put(
                    self._artifact_key(new_prefix, rel),
                    raw,
                    content_type=ctype,
                )
                new_artifacts.append(
                    {
                        "path": rel,
                        "bytes": len(raw),
                        "content_type": ctype,
                    }
                )

            new_artifacts.sort(key=lambda a: str(a.get("path") or ""))

            new_seat_state: dict[str, Any] | None = None
            seat_copy_bytes = 0
            if isinstance(src_meta.get("seat_state"), dict):
                seat_raw = self.blob.get(self._seat_state_key(src_prefix))
                if seat_raw is not None:
                    self.blob.put(
                        self._seat_state_key(new_prefix),
                        seat_raw,
                        content_type="application/gzip",
                    )
                    seat_copy_bytes = len(seat_raw)
                    new_seat_state = dict(src_meta["seat_state"])
                    new_seat_state["bytes"] = seat_copy_bytes

            meta: dict[str, Any] = {
                "id": new_id,
                "tenant_id": tenant_seg,
                "label": (label or "").strip()
                or (f"fork of {src_meta.get('label') or workspace_id}"),
                "created_at": _iso(now),
                "updated_at": _iso(now),
                "expires_at": _iso(now + timedelta(seconds=ttl)),
                "forked_from": _validate_workspace_id(workspace_id),
                "bytes": sum(int(a.get("bytes") or 0) for a in new_artifacts)
                + seat_copy_bytes,
                "artifact_count": len(new_artifacts),
                "artifacts": new_artifacts,
                "seat_state": new_seat_state,
                "max_bytes": self.max_bytes,
            }
            self.blob.put(
                self._index_key(new_id),
                json.dumps(
                    {"tenant_seg": tenant_seg, "workspace_id": new_id}
                ).encode("utf-8"),
                content_type="application/json",
            )
            self._write_meta_at(new_prefix, meta)
            return dict(meta)

    def delete(self, workspace_id: str) -> bool:
        with self._lock:
            prefix = self._resolve_prefix(workspace_id)
            if not prefix:
                return False
            wid = _validate_workspace_id(workspace_id)
            self.blob.delete_prefix(prefix)
            self.blob.delete_key(self._index_key(wid))
            return True

    def sweep_expired(self) -> int:
        """Delete workspaces past expires_at. Returns count removed."""
        now = _utcnow()
        removed = 0
        with self._lock:
            ids: list[str] = []
            for key, _sz in self.blob.list_keys("_workspaces/"):
                if not key.endswith(".json"):
                    continue
                raw = self.blob.get(key)
                if not raw:
                    continue
                try:
                    idx = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                wid = str(idx.get("workspace_id") or "")
                if wid:
                    ids.append(wid)
            for wid in ids:
                prefix = self._resolve_prefix(wid)
                if not prefix:
                    continue
                meta = self._read_meta_at(prefix)
                if not meta:
                    continue
                exp = _parse_iso(meta.get("expires_at") if isinstance(meta.get("expires_at"), str) else None)
                if exp is None or exp > now:
                    continue
                self.blob.delete_prefix(prefix)
                self.blob.delete_key(self._index_key(wid))
                removed += 1
        if removed:
            logger.info("workspace sweep removed %s expired workspace(s)", removed)
        return removed
