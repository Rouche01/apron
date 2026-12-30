"""Session video recording: lease start, park/recycle/sweep pull, tenant 404.

Gateway app tests use a fake SessionPool + monkeypatched seat_video I/O (no
Docker / ffmpeg needed). seat_video HTTP helpers are exercised against a tiny
local HTTP server.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

# Import app only after inventory + recording paths are set (module loads at import).
_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")
os.environ.setdefault(
    "RECORDING_DIR", str(_GATEWAY_DIR / ".pytest_recordings_video")
)

from fastapi.testclient import TestClient  # noqa: E402

import app as app_mod  # noqa: E402
import seat_video  # noqa: E402
from inventory import WorkerSpec  # noqa: E402
from pool import SessionPool  # noqa: E402
from recording import RecordingStore  # noqa: E402
from tenancy import TenantRegistry  # noqa: E402

MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\xab" * 4096


class FakeSeatVideo:
    """In-memory worker capture stub wired into seat_video's HTTP helpers."""

    def __init__(self) -> None:
        self.start_calls: list[dict[str, Any]] = []
        self.stop_calls: list[dict[str, Any]] = []
        self.discard_calls: list[str] = []
        self.events: list[str] = []
        self.next_id = 1
        self.mp4 = MP4
        self.duration_ms = 1234
        self.start_error: str | None = None
        self.stop_error: str | None = None

    def start_on_worker(
        self,
        worker_base_url: str,
        *,
        fps: int | None = None,
        max_sec: int | None = None,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        if self.start_error:
            raise seat_video.SeatVideoError(
                self.start_error, code="ffmpeg_unavailable"
            )
        rid = f"rec-v{self.next_id}"
        self.next_id += 1
        self.start_calls.append(
            {
                "url": worker_base_url,
                "fps": fps,
                "max_sec": max_sec,
                "max_bytes": max_bytes,
                "recording_id": rid,
            }
        )
        self.events.append("start")
        return {"recording_id": rid, "fps": fps or 10}

    def stop_and_pull(
        self, worker_base_url: str, *, recording_id: str | None = None
    ) -> dict[str, Any]:
        self.stop_calls.append(
            {"url": worker_base_url, "recording_id": recording_id}
        )
        self.events.append("pull")
        if self.stop_error:
            raise seat_video.SeatVideoError(self.stop_error, code="empty_recording")
        data = self.mp4
        return {
            "recording_id": recording_id or "rec-v0",
            "data": data,
            "bytes": len(data),
            "duration_ms": self.duration_ms,
        }

    def discard_on_worker(self, worker_base_url: str) -> bool:
        self.discard_calls.append(worker_base_url)
        self.events.append("discard")
        return True


def _install_fake_video(
    monkeypatch: pytest.MonkeyPatch,
) -> FakeSeatVideo:
    fake = FakeSeatVideo()
    monkeypatch.setattr(seat_video, "start_on_worker", fake.start_on_worker)
    monkeypatch.setattr(seat_video, "stop_and_pull", fake.stop_and_pull)
    monkeypatch.setattr(seat_video, "discard_on_worker", fake.discard_on_worker)
    return fake


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = RecordingStore(tmp_path / "rec", ttl_sec=3600)
    monkeypatch.setattr(app_mod, "recordings", store)
    monkeypatch.setattr(app_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "tenants", None)

    pool = SessionPool(
        [
            WorkerSpec(
                id="desk1",
                kind="desktop",
                url="http://worker-1:8000",
                vnc_url="http://localhost:6081/vnc.html",
            )
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    monkeypatch.setattr(app_mod, "pool", pool)
    monkeypatch.setattr(pool, "proxy_get", lambda *a, **k: (200, {"image": "YQ=="}))
    monkeypatch.setattr(pool, "proxy_post", lambda *a, **k: (200, {"ok": True}))
    monkeypatch.setattr(
        pool,
        "worker_post",
        lambda url, path, body=None, *, timeout=None: (200, {"ok": True}),
    )

    fake = _install_fake_video(monkeypatch)
    reset_calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        pool,
        "reset_worker",
        lambda url, hard=True: (
            fake.events.append("reset"),
            reset_calls.append((url, hard)),
        ),
    )
    tc = TestClient(app_mod.app)
    yield tc, store, pool, fake, reset_calls


def test_lease_record_video_park_pulls_and_serves(client):
    tc, store, _pool, fake, _reset = client
    r = tc.post(
        "/v1/sessions",
        json={
            "agent_id": "t",
            "job_id": "job-video",
            "record": True,
            "record_video": True,
        },
    )
    assert r.status_code == 200, r.text
    lease = r.json()
    sid = lease["session_id"]
    assert lease["recording"] is True
    assert lease["record_video"] is True
    assert len(fake.start_calls) == 1
    call = fake.start_calls[0]
    assert call["url"] == "http://worker-1:8000"
    assert call["fps"] == 10
    assert call["max_sec"] == 600
    assert call["max_bytes"] == 268435456
    assert call["recording_id"] == "rec-v1"

    # Journal + video share one recording id.
    shot = tc.get(f"/v1/sessions/{sid}/screenshot")
    assert shot.status_code == 200
    assert fake.stop_calls == []

    parked = tc.delete(f"/v1/sessions/{sid}")
    assert parked.status_code == 200, parked.text
    assert parked.json()["parked"] is True
    assert len(fake.stop_calls) == 1
    assert fake.stop_calls[0] == {
        "url": "http://worker-1:8000",
        "recording_id": "rec-v1",
    }
    assert fake.discard_calls == ["http://worker-1:8000"]

    manifest = tc.get(f"/v1/recordings/{sid}")
    assert manifest.status_code == 200, manifest.text
    body = manifest.json()
    video = body["video"]
    assert video["available"] is True
    assert video["bytes"] == len(MP4)
    assert video["duration_ms"] == 1234
    assert video["fps"] == 10
    assert video["segment"] == 1
    assert len(video["segments"]) == 1
    # Journal events still attached to the same recording id.
    kinds = [e["kind"] for e in body["events"]]
    assert "screenshot" in kinds
    assert body["meta"]["ended_at"]

    served = tc.get(f"/v1/recordings/{sid}/video")
    assert served.status_code == 200
    assert served.headers["content-type"].startswith("video/mp4")
    assert served.content == MP4

    listed = tc.get("/v1/recordings", params={"job_id": "job-video"})
    rows = listed.json()["recordings"]
    assert len(rows) == 1
    assert rows[0]["has_video"] is True
    assert store.get(sid) is not None


def test_record_video_only_creates_entry(client):
    tc, store, _pool, fake, _reset = client
    r = tc.post(
        "/v1/sessions",
        json={"agent_id": "t", "job_id": "job-v", "record_video": True},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    assert r.json()["recording"] is False
    assert r.json()["record_video"] is True
    # Video-only manifest exists even without the journal (shared id when both on).
    manifest = tc.get(f"/v1/recordings/{sid}")
    assert manifest.status_code == 200
    assert manifest.json()["events"] == []
    assert manifest.json()["video"] is None

    parked = tc.delete(f"/v1/sessions/{sid}")
    assert parked.status_code == 200
    assert len(fake.stop_calls) == 1
    manifest = tc.get(f"/v1/recordings/{sid}").json()
    assert manifest["video"]["available"] is True
    assert manifest["video"]["bytes"] == len(MP4)
    assert tc.get(f"/v1/recordings/{sid}/video").status_code == 200
    assert store.get(sid)["meta"]["ended_at"]


def test_acquire_starts_new_segment(client):
    tc, _store, _pool, fake, _reset = client
    first_mp4 = MP4
    r = tc.post(
        "/v1/sessions",
        json={"agent_id": "t", "job_id": "job-seg", "record_video": True},
    )
    assert r.status_code == 200
    sid = r.json()["session_id"]
    assert len(fake.start_calls) == 1
    tc.delete(f"/v1/sessions/{sid}")
    assert len(fake.stop_calls) == 1

    # Acquire starts a new leased-interval segment even without record_video again.
    acq = tc.post(f"/v1/sessions/{sid}/acquire", json={})
    assert acq.status_code == 200, acq.text
    assert acq.json()["record_video"] is True
    assert len(fake.start_calls) == 2
    fake.mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\xcd" * 2048
    parked = tc.delete(f"/v1/sessions/{sid}")
    assert parked.status_code == 200
    assert len(fake.stop_calls) == 2

    manifest = tc.get(f"/v1/recordings/{sid}").json()
    video = manifest["video"]
    assert video["segment"] == 2
    assert video["bytes"] == len(fake.mp4)
    assert len(video["segments"]) == 2
    assert video["segments"][0]["bytes"] == len(first_mp4)

    latest = tc.get(f"/v1/recordings/{sid}/video")
    assert latest.content == fake.mp4
    seg1 = tc.get(f"/v1/recordings/{sid}/video", params={"segment": 1})
    assert seg1.status_code == 200
    assert seg1.content == first_mp4
    assert (
        tc.get(f"/v1/recordings/{sid}/video", params={"segment": 9}).status_code
        == 404
    )


def test_recycle_pulls_before_reset(client):
    tc, store, _pool, fake, reset_calls = client
    r = tc.post(
        "/v1/sessions",
        json={"agent_id": "t", "job_id": "job-rec", "record_video": True},
    )
    sid = r.json()["session_id"]
    fake.events.clear()

    rec = tc.post(f"/v1/sessions/{sid}/recycle")
    assert rec.status_code == 200, rec.text
    assert rec.json()["recycled"] is True
    assert len(fake.stop_calls) == 1
    assert reset_calls == [("http://worker-1:8000", True)]
    assert fake.events.index("pull") < fake.events.index("reset")
    assert store.get(sid)["video"]["available"] is True
    assert tc.get(f"/v1/recordings/{sid}/video").content == MP4


def test_no_record_video_skips_worker(client):
    tc, store, _pool, fake, _reset = client
    r = tc.post("/v1/sessions", json={"agent_id": "t", "job_id": "job-plain"})
    assert r.status_code == 200
    lease = r.json()
    assert lease["record_video"] is False
    assert lease["recording"] is False
    assert fake.start_calls == []
    sid = lease["session_id"]
    assert store.get(sid) is None
    assert tc.delete(f"/v1/sessions/{sid}").status_code == 200
    assert fake.stop_calls == []
    assert tc.get(f"/v1/recordings/{sid}").status_code == 404


def test_worker_start_failure_is_non_fatal(client):
    tc, store, _pool, fake, _reset = client
    fake.start_error = "ffmpeg not found on PATH"
    r = tc.post(
        "/v1/sessions",
        json={"agent_id": "t", "record": True, "record_video": True},
    )
    assert r.status_code == 200, r.text
    lease = r.json()
    assert lease["recording"] is True
    assert lease["record_video"] is False
    sid = lease["session_id"]
    manifest = tc.get(f"/v1/recordings/{sid}").json()
    assert manifest["video"]["available"] is False
    assert "ffmpeg" in manifest["video"]["error"]
    assert fake.stop_calls == []

    parked = tc.delete(f"/v1/sessions/{sid}")
    assert parked.status_code == 200
    assert fake.stop_calls == []
    assert store.get(sid)["video"]["available"] is False


def test_worker_stop_failure_is_non_fatal(client):
    tc, _store, _pool, fake, _reset = client
    r = tc.post(
        "/v1/sessions",
        json={"agent_id": "t", "record_video": True},
    )
    sid = r.json()["session_id"]
    fake.stop_error = "worker recording produced no bytes"
    parked = tc.delete(f"/v1/sessions/{sid}")
    assert parked.status_code == 200
    assert parked.json()["parked"] is True
    manifest = tc.get(f"/v1/recordings/{sid}").json()
    assert manifest["video"]["available"] is False
    assert "no bytes" in manifest["video"]["error"]
    assert fake.discard_calls == ["http://worker-1:8000"]
    assert tc.get(f"/v1/recordings/{sid}/video").status_code == 404


def test_sweep_expire_stops_and_pulls_before_reset(client):
    tc, store, pool, fake, reset_calls = client
    r = tc.post(
        "/v1/sessions",
        json={"agent_id": "t", "job_id": "job-sweep", "record_video": True},
    )
    sid = r.json()["session_id"]
    slot = pool.worker_for(sid)
    assert slot is not None and slot.video_recording_id == "rec-v1"

    # Parked idle past TTL: sweep frees the slot and resets the worker.
    slot.state = "parked"
    slot.expires_at = None
    slot.parked_at = datetime.now(timezone.utc) - timedelta(seconds=9999)
    pool._parked_ttl = 1  # type: ignore[attr-defined]
    fake.events.clear()

    app_mod._reap_cycle()

    assert len(fake.stop_calls) == 1
    assert fake.stop_calls[0]["recording_id"] == "rec-v1"
    assert reset_calls == [("http://worker-1:8000", True)]
    assert fake.events.index("pull") < fake.events.index("reset")
    assert store.get(sid)["video"]["available"] is True
    assert tc.get(f"/v1/recordings/{sid}/video").content == MP4


def test_lease_ttl_expire_parks_and_pulls(client):
    tc, store, pool, fake, reset_calls = client
    r = tc.post(
        "/v1/sessions",
        json={"agent_id": "t", "job_id": "job-ttl", "record_video": True},
    )
    sid = r.json()["session_id"]
    slot = pool.worker_for(sid)
    assert slot is not None
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)

    app_mod._reap_cycle()

    assert len(fake.stop_calls) == 1
    assert reset_calls == []
    assert store.get(sid)["video"]["available"] is True
    assert tc.get(f"/v1/recordings/{sid}/video").status_code == 200


def test_phone_record_video_non_fatal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    store = RecordingStore(tmp_path / "rec", ttl_sec=3600)
    monkeypatch.setattr(app_mod, "recordings", store)
    monkeypatch.setattr(app_mod, "API_TOKEN", "")
    monkeypatch.setattr(app_mod, "tenants", None)
    pool = SessionPool(
        [
            WorkerSpec(
                id="phone1",
                kind="phone",
                url="http://phone-1:8003",
                vnc_url="http://localhost:6083/watch.html",
            )
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    monkeypatch.setattr(app_mod, "pool", pool)
    monkeypatch.setattr(pool, "proxy_post", lambda *a, **k: (200, {"ok": True}))
    fake = _install_fake_video(monkeypatch)
    tc = TestClient(app_mod.app)
    r = tc.post(
        "/v1/sessions",
        json={"kind": "phone", "seat_id": "phone1", "record_video": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["record_video"] is False
    assert fake.start_calls == []


@pytest.fixture
def tenant_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "acme",
                        "api_keys": ["key-acme"],
                        "seat_ids": ["desk1"],
                    },
                    {
                        "id": "beta",
                        "api_keys": ["key-beta"],
                        "seat_ids": ["desk2"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    reg = TenantRegistry.from_path(tenants_path)
    monkeypatch.setattr(app_mod, "tenants", reg)
    monkeypatch.setattr(app_mod, "API_TOKEN", "ops-token")
    store = RecordingStore(tmp_path / "rec", ttl_sec=3600)
    monkeypatch.setattr(app_mod, "recordings", store)

    pool = SessionPool(
        [
            WorkerSpec(
                id="desk1",
                kind="desktop",
                url="http://worker-1:8000",
                vnc_url="http://localhost:6081/vnc.html",
            ),
            WorkerSpec(
                id="desk2",
                kind="desktop",
                url="http://worker-2:8000",
                vnc_url="http://localhost:6082/vnc.html",
            ),
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    monkeypatch.setattr(app_mod, "pool", pool)
    monkeypatch.setattr(pool, "reset_worker", lambda url, hard=True: None)
    monkeypatch.setattr(
        pool,
        "worker_post",
        lambda url, path, body=None, *, timeout=None: (200, {"ok": True}),
    )
    fake = _install_fake_video(monkeypatch)
    tc = TestClient(app_mod.app)
    return tc, fake


def test_video_tenant_scoped(tenant_client):
    tc, fake = tenant_client
    acme = {"Authorization": "Bearer key-acme"}
    beta = {"Authorization": "Bearer key-beta"}
    ops = {"Authorization": "Bearer ops-token"}

    lease = tc.post(
        "/v1/sessions",
        json={"agent_id": "a", "job_id": "job-acme", "record": True, "record_video": True},
        headers=acme,
    )
    assert lease.status_code == 200, lease.text
    sid = lease.json()["session_id"]
    assert tc.delete(f"/v1/sessions/{sid}", headers=acme).status_code == 200
    assert len(fake.stop_calls) == 1

    assert tc.get(f"/v1/recordings/{sid}/video", headers=acme).status_code == 200
    assert tc.get(f"/v1/recordings/{sid}/video", headers=acme).content == MP4
    assert tc.get(f"/v1/recordings/{sid}/video", headers=beta).status_code == 404
    assert tc.get(f"/v1/recordings/{sid}", headers=beta).status_code == 404
    assert tc.get(f"/v1/recordings/{sid}/video", headers=ops).status_code == 200
    # Beta's list never includes acme's recording.
    listed = tc.get("/v1/recordings", headers=beta)
    assert listed.status_code == 200
    assert listed.json()["recordings"] == []


def test_quota_blocks_video_and_notes_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(
        json.dumps(
            {
                "tenants": [
                    {
                        "id": "acme",
                        "api_keys": ["key-acme"],
                        "seat_ids": ["desk1"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(app_mod, "tenants", TenantRegistry.from_path(tenants_path))
    monkeypatch.setattr(app_mod, "API_TOKEN", "ops-token")
    store = RecordingStore(
        tmp_path / "rec", ttl_sec=3600, quota_bytes_by_tenant={"acme": 512}
    )
    monkeypatch.setattr(app_mod, "recordings", store)
    pool = SessionPool(
        [
            WorkerSpec(
                id="desk1",
                kind="desktop",
                url="http://worker-1:8000",
                vnc_url="http://localhost:6081/vnc.html",
            )
        ],
        default_ttl_sec=600,
        parked_ttl_sec=1800,
    )
    monkeypatch.setattr(app_mod, "pool", pool)
    monkeypatch.setattr(pool, "reset_worker", lambda url, hard=True: None)
    monkeypatch.setattr(
        pool,
        "worker_post",
        lambda url, path, body=None, *, timeout=None: (200, {"ok": True}),
    )
    fake = _install_fake_video(monkeypatch)
    tc = TestClient(app_mod.app)
    acme = {"Authorization": "Bearer key-acme"}

    lease = tc.post(
        "/v1/sessions",
        json={"agent_id": "a", "record_video": True},
        headers=acme,
    )
    assert lease.status_code == 200, lease.text
    sid = lease.json()["session_id"]
    parked = tc.delete(f"/v1/sessions/{sid}", headers=acme)
    assert parked.status_code == 200
    manifest = tc.get(f"/v1/recordings/{sid}", headers=acme).json()
    assert manifest["video"]["available"] is False
    assert "quota" in manifest["video"]["error"].lower()
    assert (
        tc.get(f"/v1/recordings/{sid}/video", headers=acme).status_code == 404
    )
    assert fake.discard_calls  # temp file freed after failed store


# --- seat_video module (env defaults + real HTTP helper wiring) ---------------


def test_seat_video_env_defaults(monkeypatch: pytest.MonkeyPatch):
    for name in ("RECORD_VIDEO_FPS", "RECORD_VIDEO_MAX_SEC", "RECORD_VIDEO_MAX_BYTES"):
        monkeypatch.delenv(name, raising=False)
    assert seat_video.record_video_fps() == 10
    assert seat_video.record_video_max_sec() == 600
    assert seat_video.record_video_max_bytes() == 268435456

    monkeypatch.setenv("RECORD_VIDEO_FPS", "99")
    monkeypatch.setenv("RECORD_VIDEO_MAX_SEC", "120")
    monkeypatch.setenv("RECORD_VIDEO_MAX_BYTES", "1048576")
    assert seat_video.record_video_fps() == 30
    assert seat_video.record_video_max_sec() == 120
    assert seat_video.record_video_max_bytes() == 1048576
    monkeypatch.setenv("RECORD_VIDEO_FPS", "junk")
    assert seat_video.record_video_fps() == 10


def test_seat_video_http_helpers_round_trip():
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002 — stdlib signature
            return

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            seen.append({"method": "POST", "path": self.path, "body": body})
            if self.path == "/session/record/start":
                if body.get("fps") == 409:
                    self.send_response(409)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(
                        json.dumps(
                            {"detail": {"error": "busy", "code": "recording_busy"}}
                        ).encode()
                    )
                    return
                payload = {"recording_id": "rec-http1", "fps": body.get("fps")}
            elif self.path == "/session/record/stop":
                payload = {
                    "recording_id": "rec-http1",
                    "bytes": len(MP4),
                    "duration_ms": 777,
                }
            elif self.path == "/session/record/discard":
                payload = {"ok": True, "discarded": ["rec-http1"]}
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_GET(self):  # noqa: N802
            seen.append({"method": "GET", "path": self.path})
            if self.path == "/session/record/rec-http1":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                self.wfile.write(MP4)
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        started = seat_video.start_on_worker(
            base, fps=5, max_sec=30, max_bytes=9999
        )
        assert started == {"recording_id": "rec-http1", "fps": 5}
        assert seen[0]["body"] == {"fps": 5, "max_sec": 30, "max_bytes": 9999}

        pulled = seat_video.stop_and_pull(base, recording_id="rec-http1")
        assert pulled["recording_id"] == "rec-http1"
        assert pulled["data"] == MP4
        assert pulled["bytes"] == len(MP4)
        assert pulled["duration_ms"] == 777

        assert seat_video.discard_on_worker(base) is True

        with pytest.raises(seat_video.SeatVideoError) as busy:
            seat_video.start_on_worker(base, fps=409)
        assert busy.value.code == "recording_busy"
    finally:
        server.shutdown()
        server.server_close()


def test_seat_video_unreachable_raises():
    with pytest.raises(seat_video.SeatVideoError) as exc:
        seat_video.start_on_worker("http://127.0.0.1:1")
    assert exc.value.code == "worker_unreachable"
    assert seat_video.discard_on_worker("http://127.0.0.1:1") is False
