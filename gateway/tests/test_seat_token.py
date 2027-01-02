"""Per-seat worker control token: k3s rendering, gateway header, persistence."""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

import physical_phone_seats
from inventory import WorkerSpec
from lease_state import LeaseStateStore
from pool import SessionPool
from seat_auth import (
    SEAT_TOKEN_HEADER,
    mint_seat_token,
    scrub_seat_token,
    seat_token_headers,
)
from workers.base import LiveBurstWorker, SpawnedWorker
from workers.k3s import K3sWorkerFactory


class _Server(ThreadingHTTPServer):
    requests: list[tuple[str, str, str | None]]

    def __init__(self, addr: tuple[str, int], handler: type) -> None:
        super().__init__(addr, handler)
        self.requests = []


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 — stdlib signature
        return

    def _respond(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        server = self.server
        assert isinstance(server, _Server)
        server.requests.append(
            (method, self.path, self.headers.get(SEAT_TOKEN_HEADER))
        )
        body = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self._respond("GET")

    def do_POST(self):  # noqa: N802
        self._respond("POST")


@pytest.fixture
def worker_server():
    server = _Server(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host = str(server.server_address[0])
    port = int(server.server_address[1])
    try:
        yield f"http://{host}:{port}", server.requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class _TokenFactory:
    name = "fake"

    def __init__(self, base_url: str, seat_token: str | None) -> None:
        self.base_url = base_url
        self.seat_token = seat_token
        self.spawned: list[str] = []
        self.destroyed: list[str] = []
        self.live: list[LiveBurstWorker] = []

    def spawn(
        self,
        kind,
        *,
        seat_id: str,
        seat_work_max_bytes: int | None = None,
    ) -> SpawnedWorker:
        self.spawned.append(seat_id)
        return SpawnedWorker(
            seat_id=seat_id,
            kind=kind,
            control_url=self.base_url,
            vnc_url=f"http://vnc/{seat_id}",
            handle=f"job-{seat_id}",
            seat_token=self.seat_token,
        )

    def destroy(self, handle: str) -> None:
        self.destroyed.append(handle)

    def list_live(self) -> list[LiveBurstWorker]:
        return list(self.live)


def _manifest_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "deploy" / "k3s"


def test_seat_token_helpers_redact_and_omit_empty():
    token = mint_seat_token()
    assert len(token) >= 32
    assert seat_token_headers(None) == {}
    assert seat_token_headers(token) == {SEAT_TOKEN_HEADER: token}
    assert scrub_seat_token(f"boom {token}!", token) == "boom REDACTED!"


def test_templates_inject_seat_token_env():
    for name in (
        "desktop-burst-job.yaml.template",
        "phone-burst-job.yaml.template",
    ):
        text = (_manifest_dir() / name).read_text(encoding="utf-8")
        assert "APRON_SEAT_TOKEN" in text
        assert "{{SEAT_TOKEN}}" in text


def test_k3s_spawn_mints_distinct_token_and_renders_env(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    factory = K3sWorkerFactory(
        manifest_dir=str(_manifest_dir()), kubectl="fake-kubectl"
    )
    rendered_inputs: list[str] = []

    def fake_run(cmd, **kwargs):
        if "apply" in cmd:
            rendered_inputs.append(str(kwargs.get("input") or ""))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("workers.k3s.subprocess.run", fake_run)

    with caplog.at_level(logging.INFO, logger="computer.gateway.workers.k3s"):
        desktop = factory.spawn("desktop", seat_id="desk-burst-tok-a")
        phone = factory.spawn("phone", seat_id="phone-burst-tok-b")

    assert desktop.seat_token and phone.seat_token
    assert desktop.seat_token != phone.seat_token
    assert len(desktop.seat_token) >= 32
    assert len(rendered_inputs) == 2
    assert "name: APRON_SEAT_TOKEN" in rendered_inputs[0]
    assert f'value: "{desktop.seat_token}"' in rendered_inputs[0]
    assert f'value: "{phone.seat_token}"' in rendered_inputs[1]
    assert desktop.seat_token not in caplog.text
    assert phone.seat_token not in caplog.text


def test_k3s_apply_error_scrubs_token(monkeypatch: pytest.MonkeyPatch):
    factory = K3sWorkerFactory(
        manifest_dir=str(_manifest_dir()), kubectl="fake-kubectl"
    )
    marker = "- name: APRON_SEAT_TOKEN\n              value: \""
    captured: list[str] = []

    def fake_run(cmd, **kwargs):
        if "apply" in cmd:
            rendered = str(kwargs.get("input") or "")
            idx = rendered.index(marker) + len(marker)
            token = rendered[idx : rendered.index('"', idx)]
            captured.append(token)
            return SimpleNamespace(
                returncode=1, stdout="", stderr=f"invalid manifest:\n{rendered}"
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("workers.k3s.subprocess.run", fake_run)
    with pytest.raises(Exception) as exc:
        factory.spawn("desktop", seat_id="desk-burst-bad")
    assert captured and captured[0] not in str(exc.value)
    assert "APRON_SEAT_TOKEN" in str(exc.value)
    assert "REDACTED" in str(exc.value)


def test_burst_seat_token_sent_on_worker_calls_and_survives_park_acquire(
    worker_server, tmp_path: Path
):
    base, requests = worker_server
    token = mint_seat_token()
    factory = _TokenFactory(base, token)
    store = LeaseStateStore(tmp_path)
    pool = SessionPool(
        [],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=1,
        lease_state_store=store,
    )
    lease = pool.lease(kind="desktop")
    assert lease is not None
    assert lease.seat_token == token
    assert store.load()[lease.seat_id].seat_token == token

    status, _data = pool.proxy_get(lease.session_id, "/screenshot")
    assert status == 200
    assert requests[-1] == ("GET", "/screenshot", token)

    pool.proxy_post(lease.session_id, "/action", {"type": "click"})
    assert requests[-1] == ("POST", "/action", token)

    pool.worker_post(lease.worker_base_url, "/session/vnc-token", {"vnc_token": None})
    assert requests[-1] == ("POST", "/session/vnc-token", token)

    pool.reset_worker(lease.worker_base_url, hard=True)
    assert requests[-1] == ("POST", "/session/reset", token)

    pool.seat_proxy_get(lease.seat_id, "/devices")
    assert requests[-1] == ("GET", "/devices", token)

    pool.release(lease.session_id)
    assert store.load()[lease.seat_id].seat_token == token
    acq = pool.acquire(lease.session_id)
    assert acq.info is not None
    assert acq.info.seat_token == token
    pool.proxy_get(lease.session_id, "/observe")
    assert requests[-1] == ("GET", "/observe", token)


def test_static_inventory_sends_no_seat_token(worker_server):
    base, requests = worker_server
    pool = SessionPool(
        [
            WorkerSpec(
                id="desk1",
                url=base,
                vnc_url="http://vnc/1",
                kind="desktop",
            )
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    lease = pool.lease(kind="desktop")
    assert lease is not None
    assert lease.seat_token is None
    status, _data = pool.proxy_get(lease.session_id, "/screenshot")
    assert status == 200
    assert requests[-1] == ("GET", "/screenshot", None)


def test_warm_floor_seat_token_persisted_and_restored_on_reconcile(
    worker_server, tmp_path: Path
):
    base, requests = worker_server
    token = mint_seat_token()
    factory = _TokenFactory(base, token)
    store = LeaseStateStore(tmp_path)
    pool = SessionPool(
        [],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=2,
        desktop_warm_min=1,
        lease_state_store=store,
    )
    assert pool.ensure_warm_floor("desktop") == 1
    warm_id = factory.spawned[0]
    warm_slot = pool.get_seat(warm_id)
    assert warm_slot is not None and warm_slot.seat_token == token
    assert store.load()[warm_id].seat_token == token

    # Pause async replacement spawns while driving the lifecycle.
    pool._desktop_warm_min = 0  # type: ignore[attr-defined]
    lease = pool.lease(kind="desktop", factory_only=True)
    assert lease is not None
    assert lease.seat_id == warm_id
    assert lease.seat_token == token
    sid = lease.session_id
    pool.release(sid)
    row = store.load()[warm_id]
    assert row.state == "parked"
    assert row.seat_token == token

    factory2 = _TokenFactory(base, "unused")
    factory2.live = [
        LiveBurstWorker(
            seat_id=warm_id,
            kind="desktop",
            handle=f"job-{warm_id}",
            control_url=base,
            vnc_url=f"http://vnc/{warm_id}",
            ready=True,
        )
    ]
    pool2 = SessionPool(
        [],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory2,
        desktop_burst_max=2,
        desktop_warm_min=0,
        lease_state_store=store,
    )
    pool2.apply_lease_state()
    stats = pool2.reconcile_pool()
    assert stats["adopted"] == 1
    restored = pool2.get_seat(warm_id)
    assert restored is not None and restored.seat_token == token
    acq = pool2.acquire(sid)
    assert acq.info is not None
    pool2.proxy_get(sid, "/screenshot")
    assert requests[-1] == ("GET", "/screenshot", token)


def test_phone_burst_seat_token_sent(worker_server):
    base, requests = worker_server
    token = mint_seat_token()
    factory = _TokenFactory(base, token)
    pool = SessionPool(
        [],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        phone_burst_max=1,
    )

    def _provision(seat_id: str, *, lease_ttl_sec: int) -> None:
        with pool._lock:
            slot = pool._find_seat_locked(seat_id)
            assert slot is not None
            slot.provider_session_id = f"sess-{seat_id}"
            slot.cloud_watch_url = f"https://watch.example/{seat_id}"
            slot.vnc_url = slot.cloud_watch_url

    pool._provision_and_bind_cloud = _provision  # type: ignore[method-assign]
    pool._teardown_cloud = lambda payload: None  # type: ignore[method-assign]
    lease = pool.lease(kind="phone")
    assert lease is not None
    assert lease.seat_token == token
    status, _data = pool.seat_proxy_get(lease.seat_id, "/devices")
    assert status == 200
    assert requests[-1] == ("GET", "/devices", token)


def test_phone_device_probe_sends_seat_token(worker_server):
    base, requests = worker_server
    token = mint_seat_token()
    physical_phone_seats.probe_worker_device_status(base, seat_token=token)
    assert requests[-1] == ("GET", "/device", token)

    seats = [
        {
            "id": "phone-burst-1",
            "kind": "phone",
            "worker_base_url": base,
        }
    ]
    physical_phone_seats.enrich_seats_device_status(
        seats, seat_tokens={"phone-burst-1": token}
    )
    assert requests[-1] == ("GET", "/device", token)


def test_deferred_watch_revocation_carries_seat_token(worker_server):
    base, requests = worker_server
    token = mint_seat_token()
    factory = _TokenFactory(base, token)
    pool = SessionPool(
        [],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=1,
    )
    lease = pool.lease(kind="desktop")
    assert lease is not None
    pool.release(lease.session_id)
    items = pool.drain_watch_revocations()
    assert len(items) == 1
    assert items[0].seat_token == token
    assert pool.revoke_watch_token(
        items[0].worker_url,
        token=items[0].token,
        seat_token=items[0].seat_token,
    )
    assert requests[-1] == ("POST", "/session/vnc-token", token)


def test_tokenless_factory_seat_warns_once(worker_server, caplog):
    base, _requests = worker_server
    factory = _TokenFactory(base, None)
    pool = SessionPool(
        [],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        worker_factory=factory,
        desktop_burst_max=1,
    )
    with caplog.at_level(logging.WARNING, logger="computer.gateway.pool"):
        lease = pool.lease(kind="desktop")
        assert lease is not None
        pool.worker_post(lease.worker_base_url, "/session/reset", {})
        pool.worker_post(lease.worker_base_url, "/session/reset", {})
    warnings = [
        record
        for record in caplog.records
        if "has no control token" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_static_seat_does_not_warn_missing_token(worker_server, caplog):
    base, _requests = worker_server
    pool = SessionPool(
        [
            WorkerSpec(
                id="desk1",
                kind="desktop",
                url=base,
                vnc_url="http://vnc/desk1",
            )
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    with caplog.at_level(logging.WARNING, logger="computer.gateway.pool"):
        pool.worker_post(base, "/session/reset", {})
    assert not [
        record
        for record in caplog.records
        if "has no control token" in record.getMessage()
    ]
