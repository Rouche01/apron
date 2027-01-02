"""Watch (noVNC) auth Phase A: per-lease view tokens, revocation, control codes."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

from fastapi.testclient import TestClient  # noqa: E402
from key_helpers import tenant_row  # noqa: E402

import app as app_mod  # noqa: E402
import runtime  # noqa: E402
from inventory import WorkerSpec, with_vnc_view_defaults  # noqa: E402
from lease_state import LeaseStateRow, LeaseStateStore  # noqa: E402
from pool import SessionPool  # noqa: E402
from recording import RecordingStore  # noqa: E402
from tenancy import TenantRegistry  # noqa: E402
from watch_auth import (  # noqa: E402
    CONTROL_CODE_ALPHABET,
    CONTROL_CODE_LENGTH,
    format_utc,
    hash_control_code,
    normalize_control_code,
    parse_utc,
    scrub_vnc_url,
    watch_url_with_token,
)
from workers.base import LiveBurstWorker, SpawnedWorker  # noqa: E402

DESK1_VNC = with_vnc_view_defaults("https://desk1.hsv/vnc.html")
DESK2_VNC = with_vnc_view_defaults("http://localhost:6082/vnc.html")


class FakeWorkerFactory:
    name = "fake"

    def __init__(self) -> None:
        self.spawned: list[str] = []
        self.destroyed: list[str] = []

    def spawn(
        self, kind, *, seat_id: str, seat_work_max_bytes: int | None = None
    ) -> SpawnedWorker:
        self.spawned.append(seat_id)
        return SpawnedWorker(
            seat_id=seat_id,
            kind=kind,
            control_url=f"http://{seat_id}:8000",
            vnc_url=(
                f"http://{seat_id}.localhost/vnc.html?autoconnect=1&resize=scale"
            ),
            handle=f"job-{seat_id}",
        )

    def destroy(self, handle: str) -> None:
        self.destroyed.append(handle)

    def list_live(self) -> list[LiveBurstWorker]:
        return []


class FakeWorker:
    """Stubs worker HTTP; records token/control pushes and begin bodies."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, str, dict]] = []
        self.token_calls: list[tuple[str, dict]] = []
        self.control_calls: list[tuple[str, dict]] = []
        self.begin_bodies: dict[str, dict] = {}
        self.begin_event = threading.Event()
        self.token_status = 200
        self.control_status = 200
        self.health: dict | None = {"ok": True, "watch_token_present": True}

    def proxy_post(
        self,
        session_id: str,
        path: str,
        body=None,
        *,
        timeout=None,
        allow_parked=False,
    ):
        if path in ("/session/begin", "/session/state/import", "/work/import"):
            if path == "/session/begin":
                self.begin_bodies[session_id] = dict(body or {})
                self.begin_event.set()
            return 200, {"ok": True}
        return 404, {"detail": "nope"}

    def proxy_get(
        self, session_id: str, path: str, *, timeout=None, allow_parked=False
    ):
        if path == "/work/export":
            return 200, {"files": []}
        return 404, {"detail": "nope"}

    def worker_post(
        self, worker_url: str, path: str, body=None, *, timeout=None
    ):
        payload = dict(body or {})
        self.posts.append((worker_url, path, payload))
        if path == "/session/vnc-token":
            self.token_calls.append((worker_url, payload))
            if self.token_status >= 400:
                return self.token_status, {"detail": "token push failed"}
            return 200, {"ok": True}
        if path == "/session/vnc-control":
            self.control_calls.append((worker_url, payload))
            if self.control_status >= 400:
                return self.control_status, {"detail": "control push failed"}
            return 200, {"ok": True}
        return 404, {"detail": "nope"}


def _workers() -> list[WorkerSpec]:
    return [
        WorkerSpec(id="desk1", kind="desktop", url="http://worker-1:8000", vnc_url=DESK1_VNC),
        WorkerSpec(id="desk2", kind="desktop", url="http://worker-2:8000", vnc_url=DESK2_VNC),
        WorkerSpec(
            id="phone1",
            kind="phone",
            url="http://phone-1:8003",
            vnc_url="http://localhost:6083/watch.html",
        ),
        WorkerSpec(
            id="phone-cloud1",
            kind="phone",
            url="http://phone-cloud-1:8003",
            vnc_url="https://watch.example/placeholder",
            provider="phone-harness",
        ),
    ]


def _wait_begin(fake: FakeWorker, session_id: str, timeout: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if session_id in fake.begin_bodies:
            return fake.begin_bodies[session_id]
        time.sleep(0.01)
    raise AssertionError("begin body not captured")


def _token_from_url(url: str) -> tuple[str | None, str | None, dict[str, list[str]]]:
    parsed = urlparse(url)
    q = parse_qs(parsed.query, keep_blank_values=True)
    token = q.get("token", [None])[-1]
    expires = q.get("expires_at", [None])[-1]
    return token, expires, q


@pytest.fixture
def watch_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        runtime, "recordings", RecordingStore(tmp_path / "rec", ttl_sec=3600)
    )
    monkeypatch.setattr(runtime, "API_TOKEN", "")
    monkeypatch.setattr(runtime, "tenants", None)
    pool = SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)
    monkeypatch.setattr(runtime, "pool", pool)
    fake = FakeWorker()
    monkeypatch.setattr(pool, "proxy_post", fake.proxy_post)
    monkeypatch.setattr(pool, "proxy_get", fake.proxy_get)
    monkeypatch.setattr(pool, "worker_post", fake.worker_post)
    monkeypatch.setattr(
        pool, "worker_health", lambda url, *, timeout=1.0: fake.health
    )
    monkeypatch.setattr(pool, "_teardown_cloud", lambda payload: None)
    resets: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        pool,
        "reset_worker",
        lambda url, hard=True, seat_token=None: resets.append((url, hard)),
    )

    def _provision(seat_id: str, *, lease_ttl_sec: int) -> None:
        with pool._lock:
            slot = pool._find_seat_locked(seat_id)
            assert slot is not None and slot.provider
            slot.provider_session_id = f"sess-{seat_id}"
            slot.cloud_watch_url = f"https://watch.example/{seat_id}"
            slot.vnc_url = slot.cloud_watch_url
            slot.bound_serial = "10.0.0.1:5555"

    monkeypatch.setattr(pool, "_provision_and_bind_cloud", _provision)
    monkeypatch.setattr(pool, "_reconnect_cloud_adb", lambda *a, **k: None)
    monkeypatch.setattr(app_mod, "_watch_repush_cursor", 0)
    with TestClient(app_mod.app) as c:
        yield c, pool, fake, resets


# --- view tokens -------------------------------------------------------------


def test_lease_mints_token_in_url_response_and_pushes_sync(watch_client):
    c, _pool, fake, _resets = watch_client
    # Static inventory defaults must not bake a token.
    assert "token=" not in with_vnc_view_defaults("https://x/vnc.html")

    r = c.post("/v1/sessions", json={"agent_id": "a", "job_id": "job-1"})
    assert r.status_code == 200, r.text
    lease = r.json()
    token, expires_q, q = _token_from_url(lease["vnc_url"])
    assert token and len(token) >= 32
    assert token == lease["vnc_token"]
    assert expires_q is not None
    lease_exp = parse_utc(lease["expires_at"])
    assert parse_utc(expires_q) == lease_exp
    assert parse_utc(lease["vnc_token_expires_at"]) == lease_exp
    # Preserve existing query (Caddy port=443, autoconnect, resize, path).
    assert q["autoconnect"] == ["1"]
    assert q["resize"] == ["scale"]
    assert q["path"] == [""]
    assert q["port"] == ["443"]

    # Synchronous push happened before the response returned.
    assert fake.token_calls, "token push must be synchronous"
    url, body = fake.token_calls[-1]
    assert url == "http://worker-1:8000"
    assert body["vnc_token"] == token
    assert parse_utc(body["vnc_token_expires_at"]) == lease_exp

    # Async begin also carries token + absolute expiry (extends contract).
    begin = _wait_begin(fake, lease["session_id"])
    assert begin["vnc_token"] == token
    assert parse_utc(begin["vnc_token_expires_at"]) == lease_exp


def test_parked_free_tokenless_and_acquire_rotates(watch_client):
    c, pool, fake, _resets = watch_client
    r = c.post("/v1/sessions", json={"job_id": "job-park"})
    assert r.status_code == 200, r.text
    lease = r.json()
    sid = lease["session_id"]
    token1 = lease["vnc_token"]
    assert token1

    seats = {s["id"]: s for s in c.get("/v1/seats").json()["seats"]}
    leased_seat = seats["desk1"]
    assert leased_seat["state"] == "leased"
    t_url, _, _ = _token_from_url(leased_seat["vnc_url"])
    assert t_url == token1
    assert leased_seat["vnc_token_expires_at"]

    # Soft park: response tokenless on /v1/seats + one explicit worker revoke.
    assert c.delete(f"/v1/sessions/{sid}").status_code == 200
    seats = {s["id"]: s for s in c.get("/v1/seats").json()["seats"]}
    parked = seats["desk1"]
    assert parked["state"] == "parked"
    assert "token=" not in parked["vnc_url"]
    assert "expires_at" not in parked["vnc_url"]
    assert parked["vnc_token_expires_at"] is None
    revokes = [
        body for _url, body in fake.token_calls if body.get("vnc_token") is None
    ]
    assert len(revokes) == 1
    assert revokes[0]["revoke_token"] == token1
    assert pool.drain_watch_revocations() == []

    # Acquire rotates the token (old one is no longer surfaced).
    acq = c.post(f"/v1/sessions/{sid}/acquire", json={})
    assert acq.status_code == 200, acq.text
    token2 = acq.json()["vnc_token"]
    assert token2 and token2 != token1
    t2, _, _ = _token_from_url(acq.json()["vnc_url"])
    assert t2 == token2
    assert fake.token_calls[-1][1]["vnc_token"] == token2

    # Recycle clears the token and frees the seat tokenless.
    assert c.post(f"/v1/sessions/{sid}/recycle", json={}).status_code == 200
    seats = {s["id"]: s for s in c.get("/v1/seats").json()["seats"]}
    free = seats["desk1"]
    assert free["state"] == "free"
    assert "token=" not in free["vnc_url"]
    assert free["vnc_token_expires_at"] is None
    slot = pool.get_seat("desk1")
    assert slot is not None and slot.vnc_token is None


def test_reattach_rotates_and_pushes_new_token(watch_client):
    c, _pool, fake, _resets = watch_client
    r = c.post("/v1/sessions", json={"job_id": "job-re"})
    assert r.status_code == 200, r.text
    first = r.json()
    token1 = first["vnc_token"]
    assert c.delete(f"/v1/sessions/{first['session_id']}").status_code == 200

    again = c.post("/v1/sessions", json={"job_id": "job-re"})
    assert again.status_code == 200, again.text
    second = again.json()
    assert second["session_id"] == first["session_id"]
    assert second["seat_id"] == "desk1"
    token2 = second["vnc_token"]
    assert token2 and token2 != token1
    assert _token_from_url(second["vnc_url"])[0] == token2
    assert fake.token_calls[-1][1]["vnc_token"] == token2
    # Reattach does not restart Firefox (no second begin).
    assert len([b for s, b in fake.begin_bodies.items() if s == first["session_id"]]) == 1


def test_phone_and_cloud_skip_view_token(watch_client):
    c, _pool, fake, _resets = watch_client
    r = c.post("/v1/sessions", json={"kind": "phone", "seat_id": "phone1"})
    assert r.status_code == 200, r.text
    phone = r.json()
    assert phone["vnc_url"] == "http://localhost:6083/watch.html"
    assert phone["vnc_token"] is None
    assert phone["vnc_token_expires_at"] is None
    assert fake.token_calls == []

    cloud = c.post("/v1/sessions", json={"kind": "phone"})
    assert cloud.status_code == 200, cloud.text
    body = cloud.json()
    assert body["vnc_url"] == "https://watch.example/phone-cloud1"
    assert body["vnc_token"] is None
    assert fake.token_calls == []


def test_token_persists_across_restart_and_control_fields(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    pool1 = SessionPool(
        _workers()[:2],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    info = pool1.lease(kind="desktop")
    assert info is not None and info.vnc_token
    token = info.vnc_token
    row = store.load()["desk1"]
    assert row.vnc_token == token
    assert row.vnc_token_expires_at == info.vnc_token_expires_at

    # Restart: token + expiry survive while leased; effective URL keeps it.
    pool2 = SessionPool(
        _workers()[:2],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    pool2.apply_lease_state()
    slot = pool2.get_seat("desk1")
    assert slot is not None
    assert slot.state == "leased"
    assert slot.vnc_token == token
    assert slot.vnc_token_expires_at == info.vnc_token_expires_at
    assert _token_from_url(pool2.effective_vnc(slot))[0] == token
    assert [e.token for e in pool2.leased_watch_tokens()] == [token]

    # Arm control code hash → persisted across restart; plain code never stored.
    arm_res = pool2.arm_watch_control(
        info.session_id,
        code_hash="a" * 64,
        ttl_sec=120,
        code_ttl_sec=600,
    )
    assert arm_res.error is None and arm_res.arm is not None
    loaded = store.load()["desk1"]
    assert loaded.vnc_control_code_hash == "a" * 64
    assert loaded.vnc_control_code_expires_at is not None
    assert loaded.vnc_control_until == info.expires_at

    pool3 = SessionPool(
        _workers()[:2],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    pool3.apply_lease_state()
    slot3 = pool3.get_seat("desk1")
    assert slot3 is not None
    assert slot3.vnc_control_code_hash == "a" * 64
    assert slot3.vnc_control_until == info.expires_at

    # Park clears token + control in slot and persisted row; acquire rotates.
    pool3.release(info.session_id)
    parked_row = store.load()["desk1"]
    assert parked_row.state == "parked"
    assert parked_row.vnc_token is None
    assert parked_row.vnc_control_code_hash is None
    acq = pool3.acquire(info.session_id)
    assert acq.info is not None and acq.info.vnc_token
    assert acq.info.vnc_token != token
    assert store.load()["desk1"].vnc_token == acq.info.vnc_token


def test_apply_row_clears_watch_fields_on_parked_row(tmp_path: Path):
    store = LeaseStateStore(tmp_path)
    now = datetime.now(timezone.utc)
    store.write_rows(
        [
            LeaseStateRow(
                seat_id="desk1",
                state="parked",
                session_id="sid-p",
                kind="desktop",
                parked_at=now,
                vnc_token="stale-token",
                vnc_token_expires_at=now + timedelta(seconds=100),
                vnc_control_code_hash="b" * 64,
                vnc_control_code_expires_at=now + timedelta(seconds=100),
                vnc_control_until=now + timedelta(seconds=100),
            )
        ]
    )
    pool = SessionPool(
        _workers()[:2],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        lease_state_store=store,
    )
    pool.apply_lease_state()
    slot = pool.get_seat("desk1")
    assert slot is not None and slot.state == "parked"
    assert slot.vnc_token is None
    assert slot.vnc_control_code_hash is None
    assert "token=" not in pool.effective_vnc(slot)


def test_burst_desktop_url_gets_token(tmp_path: Path):
    factory = FakeWorkerFactory()
    pool = SessionPool(
        _workers()[:2],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=1,
    )
    pool.lease(kind="desktop")
    pool.lease(kind="desktop")
    third = pool.lease(kind="desktop")
    assert third is not None and third.seat_id.startswith("desk-burst-")
    token, expires_q, q = _token_from_url(third.vnc_url)
    assert token == third.vnc_token and token
    assert expires_q is not None
    assert q["autoconnect"] == ["1"]
    assert q["resize"] == ["scale"]
    seats = {s["id"]: s for s in pool.list_seats()}
    assert _token_from_url(seats[third.seat_id]["vnc_url"])[0] == token


# --- revocation queue / reaper ----------------------------------------------


def test_pool_park_and_ttl_ttl_queue_one_revocation():
    pool = SessionPool(_workers()[:2], default_ttl_sec=600, parked_ttl_sec=1800)
    info = pool.lease(kind="desktop")
    assert info is not None and info.vnc_token
    token1 = info.vnc_token
    pool.release(info.session_id)
    items = pool.drain_watch_revocations()
    assert len(items) == 1
    assert items[0].session_id == info.session_id
    assert items[0].worker_url == "http://worker-1:8000"
    assert items[0].token == token1
    assert pool.drain_watch_revocations() == []  # drained once only

    acq = pool.acquire(info.session_id)
    assert acq.info is not None and acq.info.vnc_token
    token2 = acq.info.vnc_token
    assert token2 != token1
    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    pool.sweep_expired()
    items = pool.drain_watch_revocations()
    assert len(items) == 1
    assert items[0].token == token2
    assert pool.drain_watch_revocations() == []
    slot = pool.get_seat("desk1")
    assert slot is not None and slot.state == "parked"
    assert slot.vnc_token is None


def test_reap_cycle_drains_park_revocation_once_and_sweep_resets(
    watch_client, monkeypatch
):
    c, pool, fake, resets = watch_client
    r = c.post("/v1/sessions", json={})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    token = r.json()["vnc_token"]

    # Lease-TTL expiry on the reaper: park + one worker revoke.
    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
    before = len([b for _u, b in fake.token_calls if b.get("vnc_token") is None])
    app_mod._reap_cycle()
    revokes = [b for _u, b in fake.token_calls if b.get("vnc_token") is None]
    assert len(revokes) == before + 1
    assert revokes[-1]["revoke_token"] == token
    app_mod._reap_cycle()
    assert (
        len([b for _u, b in fake.token_calls if b.get("vnc_token") is None])
        == before + 1
    )
    assert pool.get_seat("desk1").state == "parked"  # type: ignore[union-attr]

    # Parked idle TTL sweep resets the worker (worker reset clears watch state).
    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.parked_at = datetime.now(timezone.utc) - timedelta(seconds=9999)
    monkeypatch.setattr(pool, "_parked_ttl", 1)
    app_mod._reap_cycle()
    assert resets == [("http://worker-1:8000", True)]
    assert pool.get_seat("desk1").state == "free"  # type: ignore[union-attr]


def test_http_soft_park_revokes_exactly_once(watch_client):
    c, _pool, fake, _resets = watch_client
    r = c.post("/v1/sessions", json={})
    token = r.json()["vnc_token"]
    sid = r.json()["session_id"]
    assert c.delete(f"/v1/sessions/{sid}").status_code == 200
    revokes = [b for _u, b in fake.token_calls if b.get("vnc_token") is None]
    assert len(revokes) == 1 and revokes[0]["revoke_token"] == token
    # Reaper tick does not duplicate the revoke.
    app_mod._reap_cycle()
    revokes = [b for _u, b in fake.token_calls if b.get("vnc_token") is None]
    assert len(revokes) == 1


# --- worker restart re-push --------------------------------------------------


def test_reaper_repushes_token_when_worker_reports_missing(watch_client):
    c, pool, fake, _resets = watch_client
    r = c.post("/v1/sessions", json={})
    assert r.status_code == 200, r.text
    lease = r.json()
    token = lease["vnc_token"]
    expiry = parse_utc(lease["vnc_token_expires_at"])
    fake.token_calls.clear()

    # Worker says present → no re-push.
    fake.health = {"ok": True, "watch_token_present": True}
    app_mod._reap_cycle()
    assert fake.token_calls == []

    # Old worker missing field → unknown/ignore.
    fake.health = {"ok": True}
    assert pool.worker_watch_token_present("http://worker-1:8000") is None
    app_mod._reap_cycle()
    assert fake.token_calls == []

    # Unreachable health → ignore.
    fake.health = None
    app_mod._reap_cycle()
    assert fake.token_calls == []

    # Worker restarted → missing token → re-push once.
    fake.health = {"ok": True, "watch_token_present": False}
    assert pool.worker_watch_token_present("http://worker-1:8000") is False
    app_mod._reap_cycle()
    assert len(fake.token_calls) == 1
    assert fake.token_calls[0][1]["vnc_token"] == token
    assert parse_utc(fake.token_calls[0][1]["vnc_token_expires_at"]) == expiry

    # Parked/free seats are not re-pushed.
    assert c.delete(f"/v1/sessions/{lease['session_id']}").status_code == 200
    fake.token_calls.clear()
    fake.health = {"ok": True, "watch_token_present": False}
    app_mod._reap_cycle()
    assert fake.token_calls == []


# --- watch-control arm/disable ----------------------------------------------


def test_watch_control_arm_disable_hash_expiry_and_audit(watch_client, caplog):
    c, pool, fake, _resets = watch_client
    caplog.set_level(logging.INFO, logger="computer.gateway")
    r = c.post("/v1/sessions", json={"job_id": "job-wc"})
    assert r.status_code == 200, r.text
    lease = r.json()
    sid = lease["session_id"]
    lease_exp = parse_utc(lease["expires_at"])
    assert lease_exp is not None

    arm = c.post(
        f"/v1/sessions/{sid}/watch-control",
        json={"enabled": True, "ttl_sec": 120},
    )
    assert arm.status_code == 200, arm.text
    body = arm.json()
    code = body["control_code"]
    assert body["ok"] is True and body["enabled"] is True
    assert len(code) == CONTROL_CODE_LENGTH
    assert all(ch in CONTROL_CODE_ALPHABET for ch in code)
    assert parse_utc(body["expires_at"]) == lease_exp
    assert body["ttl_sec"] == 120
    code_exp = parse_utc(body["code_expires_at"])
    assert code_exp is not None and code_exp <= lease_exp
    assert code_exp > datetime.now(timezone.utc)

    expected_hash = hashlib.sha256(
        normalize_control_code(code).encode("utf-8")
    ).hexdigest()
    assert expected_hash == hash_control_code(code)
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert slot.vnc_control_code_hash == expected_hash
    assert slot.vnc_control_code_expires_at == code_exp
    assert slot.vnc_control_until == lease_exp
    assert code not in json.dumps(slot.__dict__, default=str)

    assert len(fake.control_calls) == 1
    _url, pushed = fake.control_calls[0]
    assert pushed["enabled"] is True
    assert pushed["vnc_control_code_hash"] == expected_hash
    assert parse_utc(pushed["vnc_control_code_expires_at"]) == code_exp
    assert parse_utc(pushed["vnc_control_until"]) == lease_exp
    assert pushed["ttl_sec"] == 120
    assert code not in json.dumps(pushed)

    assert "watch control armed" in caplog.text
    assert code not in caplog.text, "plain control code must never be logged"

    # Unused code auto-expires on the gateway slot too.
    slot = pool.get_seat("desk1")
    assert slot is not None
    slot.vnc_control_code_expires_at = datetime.now(timezone.utc) - timedelta(
        seconds=1
    )
    hb = c.post(f"/v1/sessions/{sid}/heartbeat", json={})
    assert hb.status_code == 200, hb.text
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert slot.vnc_control_code_hash is None
    assert slot.vnc_control_until is None
    seats = {s["id"]: s for s in c.get("/v1/seats").json()["seats"]}
    assert seats["desk1"]["vnc_control_code_expires_at"] is None

    # Re-arm then disable: clears slot + pushes enabled=false, idempotent.
    arm2 = c.post(
        f"/v1/sessions/{sid}/watch-control", json={"enabled": True}
    )
    assert arm2.status_code == 200, arm2.text
    code2 = arm2.json()["control_code"]
    off = c.post(
        f"/v1/sessions/{sid}/watch-control", json={"enabled": False}
    )
    assert off.status_code == 200, off.text
    assert off.json()["ok"] is True
    assert off.json()["enabled"] is False
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert slot.vnc_control_code_hash is None
    assert slot.vnc_control_code_expires_at is None
    assert slot.vnc_control_until is None
    assert fake.control_calls[-1][1] == {"enabled": False}
    assert "watch control disabled" in caplog.text
    assert code2 not in caplog.text

    off_again = c.post(
        f"/v1/sessions/{sid}/watch-control", json={"enabled": False}
    )
    assert off_again.status_code == 200
    assert off_again.json()["enabled"] is False


def test_watch_control_rearm_replaces_previous_code(watch_client):
    c, pool, fake, _resets = watch_client
    r = c.post("/v1/sessions", json={})
    sid = r.json()["session_id"]
    first = c.post(f"/v1/sessions/{sid}/watch-control", json={"enabled": True})
    second = c.post(f"/v1/sessions/{sid}/watch-control", json={"enabled": True})
    assert first.status_code == 200 and second.status_code == 200
    code1 = first.json()["control_code"]
    code2 = second.json()["control_code"]
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert slot.vnc_control_code_hash == hash_control_code(code2)
    if code1 != code2:
        assert slot.vnc_control_code_hash != hash_control_code(code1)
    assert len(fake.control_calls) == 2
    assert fake.control_calls[-1][1]["vnc_control_code_hash"] == hash_control_code(
        code2
    )


def test_watch_control_code_expiry_capped_by_lease_ttl(watch_client):
    c, _pool, _fake, _resets = watch_client
    r = c.post("/v1/sessions", json={"ttl_sec": 30})
    assert r.status_code == 200, r.text
    lease = r.json()
    arm = c.post(
        f"/v1/sessions/{lease['session_id']}/watch-control",
        json={"enabled": True},
    )
    assert arm.status_code == 200, arm.text
    assert parse_utc(arm.json()["expires_at"]) == parse_utc(lease["expires_at"])
    assert parse_utc(arm.json()["code_expires_at"]) == parse_utc(
        lease["expires_at"]
    )
    assert arm.json()["ttl_sec"] == 300


def test_watch_control_push_failure_fails_closed_and_disable_still_clears(
    watch_client, caplog
):
    c, pool, fake, _resets = watch_client
    caplog.set_level(logging.INFO, logger="computer.gateway")
    r = c.post("/v1/sessions", json={})
    sid = r.json()["session_id"]
    fake.control_status = 500
    arm = c.post(
        f"/v1/sessions/{sid}/watch-control", json={"enabled": True}
    )
    assert arm.status_code == 502, arm.text
    assert arm.json()["detail"]["code"] == "watch_control_push_failed"
    assert "control_code" not in arm.json()
    slot = pool.get_seat("desk1")
    assert slot is not None
    assert slot.vnc_control_code_hash is None
    assert slot.vnc_control_code_expires_at is None

    fake.control_status = 200
    assert (
        c.post(f"/v1/sessions/{sid}/watch-control", json={"enabled": True}).status_code
        == 200
    )
    fake.control_status = 500
    off = c.post(f"/v1/sessions/{sid}/watch-control", json={"enabled": False})
    assert off.status_code == 200
    assert off.json()["enabled"] is False
    slot = pool.get_seat("desk1")
    assert slot is not None and slot.vnc_control_code_hash is None


def test_watch_control_tenant_session_and_kind_checks(
    watch_client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    c, _pool, fake, _resets = watch_client
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(
        json.dumps(
            {
                "tenants": [
                    tenant_row("acme", "key-acme", seat_ids=["desk1"]),
                    tenant_row("beta", "key-beta", seat_ids=["desk2"]),
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime, "tenants", TenantRegistry.from_path(tenants_path))
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token")
    acme = {"Authorization": "Bearer key-acme"}
    beta = {"Authorization": "Bearer key-beta"}
    ops = {"Authorization": "Bearer ops-token"}

    # Bearer required when tenancy/auth enabled.
    assert (
        c.post("/v1/sessions", json={}).status_code in (401, 403)
    )

    lease_acme = c.post("/v1/sessions", headers=acme, json={"job_id": "j-a"})
    assert lease_acme.status_code == 200, lease_acme.text
    lease_beta = c.post("/v1/sessions", headers=beta, json={"job_id": "j-b"})
    assert lease_beta.status_code == 200, lease_beta.text
    assert lease_acme.json()["seat_id"] == "desk1"
    assert lease_beta.json()["seat_id"] == "desk2"
    acme_sid = lease_acme.json()["session_id"]
    beta_sid = lease_beta.json()["session_id"]
    acme_token = lease_acme.json()["vnc_token"]
    beta_token = lease_beta.json()["vnc_token"]
    assert acme_token != beta_token

    before_controls = len(fake.control_calls)
    foreign = c.post(
        f"/v1/sessions/{acme_sid}/watch-control",
        headers=beta,
        json={"enabled": True},
    )
    assert foreign.status_code == 404
    assert len(fake.control_calls) == before_controls
    assert (
        c.post(
            f"/v1/sessions/{acme_sid}/watch-control",
            headers=beta,
            json={"enabled": False},
        ).status_code
        == 404
    )
    assert len(fake.control_calls) == before_controls

    own = c.post(
        f"/v1/sessions/{acme_sid}/watch-control",
        headers=acme,
        json={"enabled": True},
    )
    assert own.status_code == 200, own.text
    assert own.json()["control_code"]

    # Seat listing is tenant-scoped; foreign lease token never leaks.
    acme_seats = c.get("/v1/seats", headers=acme).json()["seats"]
    beta_seats = c.get("/v1/seats", headers=beta).json()["seats"]
    assert [s["id"] for s in acme_seats] == ["desk1"]
    assert [s["id"] for s in beta_seats] == ["desk2"]
    assert beta_token not in json.dumps(acme_seats)
    assert acme_token not in json.dumps(beta_seats)

    # Ops can arm/disable any tenant's session.
    ops_arm = c.post(
        f"/v1/sessions/{acme_sid}/watch-control",
        headers=ops,
        json={"enabled": True},
    )
    assert ops_arm.status_code == 200, ops_arm.text
    assert (
        c.post(
            f"/v1/sessions/{acme_sid}/watch-control",
            headers=ops,
            json={"enabled": False},
        ).status_code
        == 200
    )

    # Parked session is no longer active for watch-control.
    assert c.delete(f"/v1/sessions/{acme_sid}", headers=acme).status_code == 200
    assert (
        c.post(
            f"/v1/sessions/{acme_sid}/watch-control",
            headers=acme,
            json={"enabled": True},
        ).status_code
        == 404
    )

    # Phone seats are desktop-only for watch-control.
    phone = c.post(
        "/v1/sessions",
        headers=ops,
        json={"kind": "phone", "seat_id": "phone1"},
    )
    assert phone.status_code == 200, phone.text
    phone_arm = c.post(
        f"/v1/sessions/{phone.json()['session_id']}/watch-control",
        headers=ops,
        json={"enabled": True},
    )
    assert phone_arm.status_code == 400
    assert phone_arm.json()["detail"]["code"] == "watch_control_desktop_only"

    # Validation.
    assert (
        c.post(
            f"/v1/sessions/{beta_sid}/watch-control",
            headers=beta,
            json={},
        ).status_code
        == 422
    )
    assert (
        c.post(
            f"/v1/sessions/{beta_sid}/watch-control",
            headers=beta,
            json={"enabled": True, "ttl_sec": 5},
        ).status_code
        == 422
    )


# --- logging / scrubbing -----------------------------------------------------


def test_scrub_vnc_url_redacts_auth_query():
    url = watch_url_with_token(
        DESK1_VNC,
        token="secret-token-value",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    scrubbed = scrub_vnc_url(url)
    assert "secret-token-value" not in scrubbed
    assert "token=REDACTED" in scrubbed
    assert "expires_at=REDACTED" in scrubbed
    assert "autoconnect=1" in scrubbed
    assert "port=443" in scrubbed
    plain = scrub_vnc_url(DESK1_VNC)
    assert plain == DESK1_VNC


def test_gateway_logs_never_contain_token_or_code(watch_client, caplog):
    c, _pool, _fake, _resets = watch_client
    caplog.set_level(logging.INFO, logger="computer.gateway")
    r = c.post("/v1/sessions", json={"agent_id": "log-test", "job_id": "job-log"})
    assert r.status_code == 200, r.text
    lease = r.json()
    sid = lease["session_id"]
    token1 = lease["vnc_token"]
    url1 = lease["vnc_url"]
    assert c.post(f"/v1/sessions/{sid}/heartbeat", json={}).status_code == 200
    arm = c.post(
        f"/v1/sessions/{sid}/watch-control", json={"enabled": True, "ttl_sec": 60}
    )
    assert arm.status_code == 200, arm.text
    code = arm.json()["control_code"]
    assert c.delete(f"/v1/sessions/{sid}").status_code == 200
    acq = c.post(f"/v1/sessions/{sid}/acquire", json={})
    assert acq.status_code == 200, acq.text
    token2 = acq.json()["vnc_token"]
    assert c.post(f"/v1/sessions/{sid}/recycle", json={}).status_code == 200

    text = caplog.text
    assert token1 not in text
    assert token2 not in text
    assert code not in text
    assert url1 not in text
    assert "leased session=" in text
    assert "watch token pushed" in text
    assert "watch control armed" in text
