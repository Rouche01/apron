"""File-based multi-tenant API keys with soft seat allowlists.

When TENANTS_PATH is unset, the gateway stays OSS single-token mode
(COMPUTER_API_TOKEN). When set, Bearer must match a tenant key or the ops token.

The registry can reload and atomically upsert tenants when backed by a path —
in-process lock + flock + write-temp-rename.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from parseutil import env_int, opt_bool, opt_str
from plans import PLANS

logger = logging.getLogger("computer.gateway.tenancy")

_API_KEY_HASH_RE = re.compile(r"[0-9a-f]{64}")
KEY_KIND_AGENT = "agent"
KEY_KIND_SERVER = "server"
KEY_KINDS = frozenset({KEY_KIND_AGENT, KEY_KIND_SERVER})


def hash_api_key(key: str) -> str:
    """SHA-256 hex digest of an API key (stored in ``TenantKey.hash``)."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TenantKey:
    """One hashed tenant API key; revoked entries stay for audit and never auth."""

    id: str
    hash: str
    kind: str  # "agent" | "server"
    created_at: str
    label: str | None = None
    revoked_at: str | None = None


@dataclass(frozen=True)
class Tenant:
    id: str
    seat_ids: frozenset[str]
    keys: tuple[TenantKey, ...] = ()
    # leased+parked held by this tenant; None = inherit (plan → env → unlimited)
    max_concurrent_leases: int | None = None
    max_lease_ttl_sec: int | None = None  # clamp request TTL; None = no extra clamp
    # parked-idle TTL; None = inherit (plan → global PARKED_TTL_SEC); min 30
    parked_ttl_sec: int | None = None
    max_recording_bytes: int | None = None  # recording storage quota; None = unlimited
    # Optional billing / signup fields
    email: str | None = None
    plan: str | None = None
    stripe_customer_id: str | None = None
    disabled: bool = False  # kill switch — auth resolves key then 403
    shared_pool: bool = False  # PAYG: unrestricted seat access (empty seat_ids)
    managed_by: str | None = None  # "provisioner" for created tenants; None = manual


@dataclass(frozen=True)
class TenantContext:
    """Resolved caller after Bearer auth."""

    id: str | None
    seat_ids: frozenset[str] | None  # None = all seats (ops / OSS)
    is_ops: bool = False
    max_concurrent_leases: int | None = None
    max_lease_ttl_sec: int | None = None
    parked_ttl_sec: int | None = None  # None = inherit global PARKED_TTL_SEC
    disabled: bool = False
    shared_pool: bool = False  # PAYG tenant: unrestricted seat access + wallet-gated
    key_kind: str | None = None  # "agent" | "server" for tenant keys; None for ops/OSS
    key_id: str | None = None

    def may_use_seat(self, seat_id: str) -> bool:
        if self.is_ops or self.seat_ids is None:
            return True
        return (seat_id or "") in self.seat_ids

    def allowed_seat_ids(self) -> set[str] | None:
        """None = no filter; empty set = deny all claims; else allowlist."""
        if self.is_ops or self.seat_ids is None:
            return None
        return set(self.seat_ids)

    def clamp_ttl_sec(self, ttl_sec: int | None) -> int | None:
        """Apply plan max_lease_ttl_sec when set; None input stays None (pool default)."""
        if self.is_ops or self.max_lease_ttl_sec is None:
            return ttl_sec
        cap = max(30, int(self.max_lease_ttl_sec))
        if ttl_sec is None:
            return cap
        return min(max(30, int(ttl_sec)), cap)


def filter_seats(ctx: TenantContext, seats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if ctx.is_ops or ctx.seat_ids is None:
        return seats
    return [s for s in seats if (s.get("id") or s.get("seat_id") or "") in ctx.seat_ids]


def default_max_concurrent_leases_from_env() -> int | None:
    """TENANT_DEFAULT_MAX_CONCURRENT_LEASES: >= 1; unset/empty/0 = unlimited."""
    raw = os.environ.get("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", "").strip()
    if not raw:
        return None
    n = env_int("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", 0)
    return n if n >= 1 else None


def effective_max_concurrent_leases(tenant: Tenant) -> int | None:
    """Resolve concurrency: tenant explicit → plan → env default → unlimited."""
    if tenant.max_concurrent_leases is not None:
        return tenant.max_concurrent_leases
    plan = (tenant.plan or "").strip().lower()
    if plan:
        spec = PLANS.get(plan)
        if spec is not None:
            return spec.max_concurrent_leases
    return default_max_concurrent_leases_from_env()


def effective_parked_ttl_sec(tenant: Tenant) -> int | None:
    """Resolve parked TTL: tenant explicit → plan → None (inherit PARKED_TTL_SEC)."""
    if tenant.parked_ttl_sec is not None:
        return tenant.parked_ttl_sec
    plan = (tenant.plan or "").strip().lower()
    if plan:
        spec = PLANS.get(plan)
        if spec is not None:
            return spec.parked_ttl_sec
    return None


def _validate_timestamp(raw: Any, prefix: str, field: str) -> str:
    """Require a non-empty ISO-8601 timestamp string (e.g. ``...Z``)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{prefix}.{field} is required")
    text = raw.strip()
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        datetime.fromisoformat(candidate)
    except ValueError as e:
        raise ValueError(
            f"{prefix}.{field} must be an ISO-8601 timestamp"
        ) from e
    return text


def _parse_tenant_key(
    raw: Any, index: int, position: int
) -> TenantKey:
    prefix = f"tenants[{index}].keys[{position}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{prefix} must be an object")
    kid = str(raw.get("id") or "").strip()
    if not kid:
        raise ValueError(f"{prefix}.id is required")
    digest_raw = raw.get("hash")
    if not isinstance(digest_raw, str) or not _API_KEY_HASH_RE.fullmatch(
        digest_raw.strip()
    ):
        raise ValueError(f"{prefix}.hash must be 64-char lowercase hex")
    kind = str(raw.get("kind") or "").strip()
    if kind not in KEY_KINDS:
        raise ValueError(
            f"{prefix}.kind must be one of {sorted(KEY_KINDS)}"
        )
    created_at = _validate_timestamp(
        raw.get("created_at"), prefix, "created_at"
    )
    label_raw = raw.get("label")
    label: str | None
    if label_raw is None:
        label = None
    elif isinstance(label_raw, str):
        label = label_raw.strip() or None
    else:
        raise ValueError(f"{prefix}.label must be a string")
    revoked_raw = raw.get("revoked_at")
    revoked: str | None
    if revoked_raw is None:
        revoked = None
    else:
        revoked = _validate_timestamp(revoked_raw, prefix, "revoked_at")
    return TenantKey(
        id=kid,
        hash=digest_raw.strip(),
        kind=kind,
        created_at=created_at,
        label=label,
        revoked_at=revoked,
    )


def _parse_tenant_row(row: dict[str, Any], index: int) -> Tenant:
    if not isinstance(row, dict):
        raise ValueError(f"tenants[{index}] must be an object")
    for legacy in ("api_keys", "api_key_hashes"):
        if legacy in row:
            raise ValueError(
                f"tenants[{index}].{legacy} is no longer supported: legacy "
                "plaintext/hashed key fields were removed; rows must use the "
                'structured "keys" list (see docs/hosted.md)'
            )
    tid = str(row.get("id") or "").strip()
    if not tid:
        raise ValueError(f"tenants[{index}].id is required")
    keys_raw = row.get("keys")
    if keys_raw is None:
        keys_raw = []
    if not isinstance(keys_raw, list):
        raise ValueError(f"tenants[{index}].keys must be a list")
    parsed_keys = [
        _parse_tenant_key(raw_key, index, j)
        for j, raw_key in enumerate(keys_raw)
    ]
    seats_raw = row.get("seat_ids")
    if seats_raw is None:
        seats_raw = []
    if not isinstance(seats_raw, list):
        raise ValueError(f"tenants[{index}].seat_ids must be a list")
    seats = frozenset(str(s).strip() for s in seats_raw if str(s).strip())
    shared_pool = opt_bool(row, "shared_pool", default=False)
    if shared_pool and seats:
        raise ValueError(
            f"tenants[{index}].shared_pool requires empty seat_ids"
        )
    max_conc = row.get("max_concurrent_leases")
    if max_conc is None or max_conc == "":
        concurrent: int | None = None
    else:
        try:
            concurrent = int(max_conc)
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"tenants[{index}].max_concurrent_leases must be an int"
            ) from e
        if concurrent < 1:
            raise ValueError(
                f"tenants[{index}].max_concurrent_leases must be >= 1"
            )
    max_ttl_raw = row.get("max_lease_ttl_sec")
    max_ttl: int | None
    if max_ttl_raw is None or max_ttl_raw == "":
        max_ttl = None
    else:
        try:
            max_ttl = int(max_ttl_raw)
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"tenants[{index}].max_lease_ttl_sec must be an int"
            ) from e
        if max_ttl < 30:
            raise ValueError(
                f"tenants[{index}].max_lease_ttl_sec must be >= 30"
            )
    parked_raw = row.get("parked_ttl_sec")
    parked_ttl: int | None
    if parked_raw is None or parked_raw == "":
        parked_ttl = None
    else:
        try:
            parked_ttl = int(parked_raw)
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"tenants[{index}].parked_ttl_sec must be an int"
            ) from e
        if parked_ttl < 30:
            raise ValueError(
                f"tenants[{index}].parked_ttl_sec must be >= 30"
            )
    max_rec_raw = row.get("max_recording_bytes")
    max_rec: int | None
    if max_rec_raw is None or max_rec_raw == "":
        max_rec = None
    else:
        try:
            max_rec = int(max_rec_raw)
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"tenants[{index}].max_recording_bytes must be an int"
            ) from e
        if max_rec < 1:
            raise ValueError(
                f"tenants[{index}].max_recording_bytes must be >= 1"
            )
    return Tenant(
        id=tid,
        seat_ids=seats,
        keys=tuple(sorted(parsed_keys, key=lambda k: k.id)),
        max_concurrent_leases=concurrent,
        max_lease_ttl_sec=max_ttl,
        parked_ttl_sec=parked_ttl,
        max_recording_bytes=max_rec,
        email=opt_str(row, "email"),
        plan=opt_str(row, "plan"),
        stripe_customer_id=opt_str(row, "stripe_customer_id"),
        disabled=opt_bool(row, "disabled", default=False),
        shared_pool=shared_pool,
        managed_by=opt_str(row, "managed_by"),
    )


def _parse_tenants_document(raw: Any) -> list[Tenant]:
    if not isinstance(raw, dict) or not isinstance(raw.get("tenants"), list):
        raise ValueError('tenants file must be {"tenants": [...]}')
    tenants: list[Tenant] = []
    for i, row in enumerate(raw["tenants"]):
        tenants.append(_parse_tenant_row(row, i))
    return tenants


def validate_tenants_document(raw: Any) -> list[str]:
    """Return validation messages for a tenants document (empty list = valid).

    Boot stops on the first bad row; ``scripts/check-tenants.py`` uses this
    validate-only path so ops see **all** per-row errors (index + reason)
    before recreating the gateway. If any row fails, cross-row checks are
    skipped; otherwise cross-row checks report the first duplicate tenant id
    or duplicate key hash/id. Row parsing and cross-row checks reuse the same
    helpers as ``TenantRegistry.from_path`` so the two cannot drift.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("tenants"), list):
        return ['tenants file must be {"tenants": [...]}']
    errors: list[str] = []
    tenants: list[Tenant] = []
    for i, row in enumerate(raw["tenants"]):
        try:
            tenants.append(_parse_tenant_row(row, i))
        except ValueError as e:
            errors.append(str(e))
    if errors:
        # Cross-row checks need every row parsed; row errors are the cause.
        return errors
    seen_ids: set[str] = set()
    for t in tenants:
        if t.id in seen_ids:
            errors.append(f"duplicate tenant id {t.id!r}")
        seen_ids.add(t.id)
    try:
        _index_tenants(tenants)
    except ValueError as e:
        errors.append(str(e))
    return errors


def _tenant_key_to_row(key: TenantKey) -> dict[str, Any]:
    row: dict[str, Any] = {"id": key.id, "hash": key.hash, "kind": key.kind}
    if key.label:
        row["label"] = key.label
    row["created_at"] = key.created_at
    if key.revoked_at:
        row["revoked_at"] = key.revoked_at
    return row


def _tenant_to_row(t: Tenant) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": t.id,
        "keys": [
            _tenant_key_to_row(k) for k in sorted(t.keys, key=lambda k: k.id)
        ],
        "seat_ids": sorted(t.seat_ids),
    }
    if t.max_concurrent_leases is not None:
        row["max_concurrent_leases"] = t.max_concurrent_leases
    if t.max_lease_ttl_sec is not None:
        row["max_lease_ttl_sec"] = t.max_lease_ttl_sec
    if t.parked_ttl_sec is not None:
        row["parked_ttl_sec"] = t.parked_ttl_sec
    if t.max_recording_bytes is not None:
        row["max_recording_bytes"] = t.max_recording_bytes
    if t.email:
        row["email"] = t.email
    if t.plan:
        row["plan"] = t.plan
    if t.stripe_customer_id:
        row["stripe_customer_id"] = t.stripe_customer_id
    if t.disabled:
        row["disabled"] = True
    if t.shared_pool:
        row["shared_pool"] = True
    if t.managed_by:
        row["managed_by"] = t.managed_by
    return row


def _index_tenants(
    tenants: list[Tenant],
) -> dict[str, tuple[Tenant, TenantKey]]:
    """Build key-hash → (tenant, key) lookup, rejecting duplicate ids/hashes."""
    by_hash: dict[str, tuple[Tenant, TenantKey]] = {}
    by_key_id: dict[str, str] = {}
    for t in tenants:
        for key in t.keys:
            if not key.id:
                raise ValueError(f"tenant {t.id!r} has a key with an empty id")
            if not _API_KEY_HASH_RE.fullmatch(key.hash):
                raise ValueError(
                    f"tenant {t.id!r} key {key.id!r} hash must be 64-char "
                    "lowercase hex"
                )
            if key.kind not in KEY_KINDS:
                raise ValueError(
                    f"tenant {t.id!r} key {key.id!r} kind must be one of "
                    f"{sorted(KEY_KINDS)}"
                )
            if not key.created_at:
                raise ValueError(
                    f"tenant {t.id!r} key {key.id!r} created_at is required"
                )
            owner_hash = by_hash.get(key.hash)
            if owner_hash is not None:
                raise ValueError(
                    f"duplicate key hash for tenants {owner_hash[0].id!r} "
                    f"and {t.id!r}"
                )
            owner_id = by_key_id.get(key.id)
            if owner_id is not None:
                raise ValueError(
                    f"duplicate key id {key.id!r} for tenants "
                    f"{owner_id!r} and {t.id!r}"
                )
            by_hash[key.hash] = (t, key)
            by_key_id[key.id] = t.id
    return by_hash


@contextmanager
def _flock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class TenantRegistry:
    def __init__(
        self, tenants: list[Tenant], *, path: Path | None = None
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._tenants = list(tenants)
        self._by_hash = _index_tenants(self._tenants)
        self._by_id: dict[str, Tenant] = {}
        for t in self._tenants:
            if t.id in self._by_id:
                raise ValueError(f"duplicate tenant id {t.id!r}")
            self._by_id[t.id] = t
        self._change_listeners: list[Callable[[], None]] = []

    def add_change_listener(self, fn: Callable[[], None]) -> None:
        """Register a callback fired after every successful tenant write.

        Used by the quota sync (``tenant_quotas.attach_quota_sync``) so
        callers cannot forget to re-apply derived state after upsert/mutate/
        reload. Callbacks must not mutate the registry (deadlock-free: the
        registry lock is an ``RLock``, reads are fine).
        """
        with self._lock:
            self._change_listeners.append(fn)

    def _notify_change(self) -> None:
        for fn in list(self._change_listeners):
            fn()

    @classmethod
    def from_path(cls, path: str | Path) -> TenantRegistry:
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"TENANTS_PATH not found: {p}")
        raw = json.loads(p.read_text(encoding="utf-8"))
        tenants = _parse_tenants_document(raw)
        reg = cls(tenants, path=p)
        logger.info(
            "tenancy loaded: %d tenants, %d keys path=%s",
            len(tenants),
            len(reg._by_hash),
            p,
        )
        return reg

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def enabled(self) -> bool:
        return True

    def _replace_tenants_unlocked(self, tenants: list[Tenant]) -> None:
        by_hash = _index_tenants(tenants)
        by_id: dict[str, Tenant] = {}
        for t in tenants:
            if t.id in by_id:
                raise ValueError(f"duplicate tenant id {t.id!r}")
            by_id[t.id] = t
        self._tenants = list(tenants)
        self._by_hash = by_hash
        self._by_id = by_id

    def _lock_path(self) -> Path:
        if self._path is None:
            raise RuntimeError("TenantRegistry has no path; cannot lock/write")
        return self._path.with_name(self._path.name + ".lock")

    def _atomic_write_unlocked(self, tenants: list[Tenant]) -> None:
        if self._path is None:
            raise RuntimeError("TenantRegistry has no path; cannot write")
        doc = {"tenants": [_tenant_to_row(t) for t in tenants]}
        text = json.dumps(doc, indent=2, sort_keys=False) + "\n"
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._path)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def reload(self) -> None:
        """Re-read tenants from disk into this registry (live without process restart)."""
        if self._path is None:
            raise RuntimeError("TenantRegistry has no path; cannot reload")
        with self._lock:
            with _flock(self._lock_path()):
                if not self._path.is_file():
                    raise FileNotFoundError(f"TENANTS_PATH not found: {self._path}")
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                tenants = _parse_tenants_document(raw)
                self._replace_tenants_unlocked(tenants)
                logger.info(
                    "tenancy reloaded: %d tenants, %d keys path=%s",
                    len(tenants),
                    len(self._by_hash),
                    self._path,
                )
                self._notify_change()

    def get(self, tenant_id: str) -> Tenant | None:
        with self._lock:
            return self._by_id.get(tenant_id)

    def upsert_tenant(self, tenant: Tenant, *, allow_seat_steal: bool = False) -> Tenant:
        """Insert or replace a **whole** tenant row by id; persist atomically when path is set.

        The row replaces the stored ``Tenant`` wholesale, so any field the
        caller leaves at its default (``shared_pool``, ``email``,
        ``max_recording_bytes``, ``managed_by``, …) is silently reset. Partial
        updates must read the current row and ``dataclasses.replace`` it (or
        use ``mutate_tenant``, which applies a callback under lock).

        Raises ValueError if another tenant already claims one of tenant.seat_ids
        (unless allow_seat_steal). In-memory-only registries (no path) update RAM only.
        """
        with self._lock:
            if self._path is not None:
                with _flock(self._lock_path()):
                    # Re-read so we merge against the latest file
                    if self._path.is_file():
                        raw = json.loads(self._path.read_text(encoding="utf-8"))
                        current = _parse_tenants_document(raw)
                    else:
                        current = list(self._tenants)
                    return self._upsert_into(current, tenant, allow_seat_steal=allow_seat_steal)
            return self._upsert_into(
                list(self._tenants), tenant, allow_seat_steal=allow_seat_steal
            )

    def _upsert_into(
        self,
        current: list[Tenant],
        tenant: Tenant,
        *,
        allow_seat_steal: bool,
    ) -> Tenant:
        tid = (tenant.id or "").strip()
        if not tid:
            raise ValueError("tenant.id is required")
        if tenant.shared_pool and tenant.seat_ids:
            raise ValueError("shared_pool requires empty seat_ids")
        tenant = replace(tenant, id=tid)

        by_id = {t.id: t for t in current}
        for other in current:
            if other.id == tid:
                continue
            overlap = other.seat_ids & tenant.seat_ids
            if overlap and not allow_seat_steal:
                raise ValueError(
                    f"seats already claimed by tenant {other.id!r}: {sorted(overlap)}"
                )

        by_id[tid] = tenant
        updated = list(by_id.values())
        # Stable-ish order: existing order, new ids appended
        ordered: list[Tenant] = []
        seen: set[str] = set()
        for t in current:
            if t.id in by_id and t.id not in seen:
                ordered.append(by_id[t.id])
                seen.add(t.id)
        if tid not in seen:
            ordered.append(tenant)
        # Persist before publishing in memory: a failed write must not
        # leave the live registry divergent from disk.
        _index_tenants(ordered)
        if len({t.id for t in ordered}) != len(ordered):
            raise ValueError("duplicate tenant id")
        if self._path is not None:
            self._atomic_write_unlocked(ordered)
        self._replace_tenants_unlocked(ordered)
        if self._path is not None:
            logger.info(
                "tenancy upsert tenant=%s plan=%s seats=%s path=%s",
                tid,
                tenant.plan or "-",
                sorted(tenant.seat_ids),
                self._path,
            )
        self._notify_change()
        return tenant

    def mutate_tenant(
        self, tenant_id: str, fn: Callable[[Tenant], Tenant]
    ) -> Tenant:
        """Apply ``fn`` to one tenant under lock + flock; persist before publishing.

        Re-reads the file inside the flock so concurrent key/tenant mutations
        cannot lose one another. In-memory-only registries (no path) mutate RAM.
        """
        tid = (tenant_id or "").strip()
        if not tid:
            raise ValueError("tenant.id is required")
        with self._lock:
            if self._path is not None:
                with _flock(self._lock_path()):
                    if self._path.is_file():
                        raw = json.loads(self._path.read_text(encoding="utf-8"))
                        current = _parse_tenants_document(raw)
                    else:
                        current = list(self._tenants)
                    return self._mutate_into(current, tid, fn)
            return self._mutate_into(list(self._tenants), tid, fn)

    def _mutate_into(
        self,
        current: list[Tenant],
        tid: str,
        fn: Callable[[Tenant], Tenant],
    ) -> Tenant:
        by_id = {t.id: t for t in current}
        existing = by_id.get(tid)
        if existing is None:
            raise KeyError(f"tenant {tid!r} not found")
        updated = fn(existing)
        if not isinstance(updated, Tenant):
            raise ValueError("mutate_tenant callback must return a Tenant")
        if (updated.id or "").strip() != tid:
            raise ValueError(
                f"mutate_tenant cannot change tenant id {tid!r}"
            )
        if updated.id != tid:
            updated = replace(updated, id=tid)
        if updated.shared_pool and updated.seat_ids:
            raise ValueError("shared_pool requires empty seat_ids")
        for other in current:
            if other.id == tid:
                continue
            overlap = other.seat_ids & updated.seat_ids
            if overlap:
                raise ValueError(
                    f"seats already claimed by tenant {other.id!r}: "
                    f"{sorted(overlap)}"
                )
        ordered = [updated if t.id == tid else t for t in current]
        # Full validation (duplicate tenant ids, key ids, key hashes) before write.
        _index_tenants(ordered)
        if len({t.id for t in ordered}) != len(ordered):
            raise ValueError("duplicate tenant id")
        if self._path is not None:
            self._atomic_write_unlocked(ordered)
        self._replace_tenants_unlocked(ordered)
        logger.info(
            "tenancy mutate tenant=%s plan=%s seats=%s path=%s",
            tid,
            updated.plan or "-",
            sorted(updated.seat_ids),
            self._path,
        )
        self._notify_change()
        return updated

    def authenticate_key(self, token: str) -> TenantContext | None:
        if not token:
            return None
        digest = hash_api_key(token)
        with self._lock:
            found = self._by_hash.get(digest)
            if found is None:
                return None
            t, key = found
            if key.revoked_at is not None:
                return None
            return TenantContext(
                id=t.id,
                # Shared-pool PAYG tenants are unrestricted for seat access like ops;
                # auth stays tenant-scoped (ctx.id is the billing tenant).
                seat_ids=None if t.shared_pool else t.seat_ids,
                is_ops=False,
                max_concurrent_leases=effective_max_concurrent_leases(t),
                max_lease_ttl_sec=t.max_lease_ttl_sec,
                parked_ttl_sec=effective_parked_ttl_sec(t),
                disabled=bool(t.disabled),
                shared_pool=bool(t.shared_pool),
                key_kind=key.kind,
                key_id=key.id,
            )

    def tenant_ids(self) -> list[str]:
        with self._lock:
            return [t.id for t in self._tenants]

    def iter_tenants(self) -> list[Tenant]:
        with self._lock:
            return list(self._tenants)


def load_registry_from_env() -> TenantRegistry | None:
    path = os.environ.get("TENANTS_PATH", "").strip()
    if not path:
        return None
    return TenantRegistry.from_path(path)


def oss_context() -> TenantContext:
    """Full-access context when tenancy is off (or ops)."""
    return TenantContext(id=None, seat_ids=None, is_ops=True)


def ops_context() -> TenantContext:
    return TenantContext(id="ops", seat_ids=None, is_ops=True)
