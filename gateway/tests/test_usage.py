"""Usage ledger + GET /v1/usage tests (docs/metering-plan.md §1–§3)."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")
os.environ.setdefault(
    "RECORDING_DIR", str(_GATEWAY_DIR / ".pytest_recordings_usage")
)
os.environ.setdefault(
    "WORKSPACE_DIR", str(_GATEWAY_DIR / ".pytest_workspaces_usage")
)

from fastapi.testclient import TestClient  # noqa: E402

from inventory import WorkerSpec  # noqa: E402
from pool import SessionPool  # noqa: E402
from recording import RecordingStore  # noqa: E402
from usage import (  # noqa: E402
    MeterRules,
    UsageEvent,
    UsageLedger,
    billable_active_seconds,
    billable_parked_seconds,
    build_usage_report,
    snapshot_storage,
)
from workspace import WorkspaceStore  # noqa: E402

T0 = datetime(2024, 1, 15, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _workers() -> list[WorkerSpec]:
    return [
        WorkerSpec(
            id="desk1", kind="desktop", url="http://w1:8000", vnc_url="http://vnc/1"
        ),
        WorkerSpec(
            id="desk2", kind="desktop", url="http://w2:8000", vnc_url="http://vnc/2"
        ),
    ]


def _ev(
    event: str,
    ts: datetime,
    *,
    sid: str = "s1",
    seat: str = "desk1",
    tenant: str | None = "t_123",
    kind: str = "desktop",
    ephemeral: bool = False,
    provider: str | None = None,
) -> UsageEvent:
    return UsageEvent(
        ts=ts,
        event=event,
        tenant_id=tenant,
        seat_id=seat,
        seat_kind=kind,
        session_id=sid,
        ephemeral=ephemeral,
        provider=provider,
    )


# --- Rules + ledger ---------------------------------------------------------


def test_meter_rules_env_and_pure_functions(monkeypatch: pytest.MonkeyPatch):
    for name in ("METER_MIN_ACTIVE_SEC", "PARKED_FREE_GRACE_SEC", "PARKED_RATE_FACTOR"):
        monkeypatch.delenv(name, raising=False)
    rules = MeterRules.from_env()
    assert rules == MeterRules(
        min_active_sec=30,
        parked_free_grace_sec=300,
        parked_rate_factor=0.25,
    )
    assert billable_active_seconds(3, rules) == 30
    assert billable_active_seconds(0, rules) == 30
    assert billable_active_seconds(120, rules) == 120
    assert billable_parked_seconds(100, rules=rules) == 0
    assert billable_parked_seconds(400, rules=rules) == pytest.approx(25.0)
    # Cloud phone parked time is never free-graced.
    assert billable_parked_seconds(100, rules=rules, cloud_phone=True) == pytest.approx(
        25.0
    )
    assert billable_parked_seconds(400, rules=rules, cloud_phone=True) == pytest.approx(
        100.0
    )

    monkeypatch.setenv("METER_MIN_ACTIVE_SEC", "60")
    monkeypatch.setenv("PARKED_FREE_GRACE_SEC", "0")
    monkeypatch.setenv("PARKED_RATE_FACTOR", "0.5")
    tuned = MeterRules.from_env()
    assert tuned.min_active_sec == 60
    assert tuned.parked_free_grace_sec == 0
    assert tuned.parked_rate_factor == 0.5
    assert billable_active_seconds(3, tuned) == 60
    assert billable_parked_seconds(100, rules=tuned) == pytest.approx(50.0)


def test_ledger_append_and_load_round_trip(tmp_path: Path):
    ledger = UsageLedger(tmp_path)
    ledger.record(
        "lease",
        ts=T0,
        tenant_id="t_123",
        seat_id="worker-1",
        seat_kind="desktop",
        session_id="s_abc",
        ephemeral=False,
        provider=None,
    )
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row == {
        "ts": "2024-01-15T12:00:00Z",
        "event": "lease",
        "tenant_id": "t_123",
        "seat_id": "worker-1",
        "seat_kind": "desktop",
        "session_id": "s_abc",
        "ephemeral": False,
        "provider": None,
    }
    events = ledger.load()
    assert len(events) == 1
    assert events[0].event == "lease"
    assert events[0].ts == T0

    # Corrupt lines are skipped on read.
    with open(ledger.path, "a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    assert len(ledger.load()) == 1


def test_usage_disabled_by_default_and_env_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    for name in ("USAGE_ENABLED", "USAGE_DIR", "POOL_STATE_DIR"):
        monkeypatch.delenv(name, raising=False)
    assert UsageLedger.from_env() is None

    monkeypatch.setenv("USAGE_ENABLED", "0")
    monkeypatch.setenv("POOL_STATE_DIR", str(tmp_path / "pool"))
    assert UsageLedger.from_env() is None

    # Disabled ledger = no sink; pool transitions still work and write nothing.
    pool = SessionPool(_workers(), usage_sink=None)
    info = pool.lease(kind="desktop")
    assert info is not None
    pool.release(info.session_id)
    pool.recycle(info.session_id)
    assert not list((tmp_path / "pool").rglob("usage.jsonl"))

    # Enabled with only POOL_STATE_DIR → default alongside it.
    monkeypatch.setenv("USAGE_ENABLED", "1")
    derived = UsageLedger.from_env()
    assert derived is not None
    assert derived.path == tmp_path / "pool" / "usage" / "usage.jsonl"

    monkeypatch.setenv("USAGE_DIR", str(tmp_path / "explicit"))
    explicit = UsageLedger.from_env()
    assert explicit is not None
    assert explicit.path == tmp_path / "explicit" / "usage.jsonl"


def test_ledger_thread_safe_appends(tmp_path: Path):
    ledger = UsageLedger(tmp_path)
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            for n in range(25):
                ledger.record(
                    "lease",
                    ts=T0 + timedelta(seconds=idx * 100 + n),
                    tenant_id=f"t_{idx}",
                    seat_id=f"desk{idx}",
                    seat_kind="desktop",
                    session_id=f"s_{idx}_{n}",
                )
        except BaseException as e:  # pragma: no cover - surfaced by assert
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 200
    rows = [json.loads(line) for line in lines]
    assert {r["event"] for r in rows} == {"lease"}
    assert len({r["session_id"] for r in rows}) == 200


# --- Interval math + report -------------------------------------------------


def test_interval_math_lease_park_acquire_recycle():
    events = [
        _ev("lease", T0),
        _ev("park", T0 + timedelta(seconds=400)),
        _ev("acquire", T0 + timedelta(seconds=500)),
        _ev("recycle", T0 + timedelta(seconds=800)),
    ]
    rep = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=T0,
        to_dt=T0 + timedelta(seconds=1000),
    )
    assert rep["tenant_id"] == "t_123"
    assert rep["active_seat_seconds"] == pytest.approx(700)
    assert rep["parked_seat_seconds"] == pytest.approx(100)
    assert rep["billable_active_seconds"] == pytest.approx(700)
    assert rep["by_kind"] == {
        "desktop": {
            "active": 700.0,
            "parked": 100.0,
            "billable_active": 700.0,
            "billable_parked": 0.0,
        }
    }
    assert rep["sessions"] == [
        {
            "session_id": "s1",
            "seat_id": "desk1",
            "active_sec": 700.0,
            "parked_sec": 100.0,
            "billable_parked_sec": 0.0,
        }
    ]


def test_min_active_billing_floor():
    events = [
        _ev("lease", T0, sid="short"),
        _ev("recycle", T0 + timedelta(seconds=3), sid="short"),
        _ev("lease", T0 + timedelta(seconds=10), sid="long"),
        _ev("recycle", T0 + timedelta(seconds=130), sid="long"),
    ]
    rep = build_usage_report(
        events,
        tenant_id=None,
        from_dt=T0,
        to_dt=T0 + timedelta(seconds=200),
    )
    assert rep["active_seat_seconds"] == pytest.approx(123)
    # 3s lease billed at the 30s floor; 120s lease billed as-is.
    assert rep["billable_active_seconds"] == pytest.approx(150)


def test_min_active_floor_not_double_billed_across_tiled_windows():
    events = [
        _ev("lease", T0 + timedelta(seconds=295)),
        _ev("recycle", T0 + timedelta(seconds=400)),
    ]
    first = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=T0,
        to_dt=T0 + timedelta(seconds=300),
    )
    second = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=T0 + timedelta(seconds=300),
        to_dt=T0 + timedelta(seconds=400),
    )
    whole = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=T0,
        to_dt=T0 + timedelta(seconds=400),
    )
    assert first["billable_active_seconds"] == pytest.approx(30)
    assert second["billable_active_seconds"] == pytest.approx(75)
    assert whole["billable_active_seconds"] == pytest.approx(105)


def test_report_window_clips_intervals():
    events = [
        _ev("lease", T0),
        _ev("recycle", T0 + timedelta(seconds=100)),
    ]
    rep = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=T0 + timedelta(seconds=40),
        to_dt=T0 + timedelta(seconds=60),
    )
    assert rep["active_seat_seconds"] == pytest.approx(20)
    assert rep["billable_active_seconds"] == pytest.approx(20)


def test_billable_parked_seconds_grace_factor_and_per_session():
    events = [
        _ev("lease", T0, sid="s_grace"),
        _ev("park", T0 + timedelta(seconds=10), sid="s_grace"),
        _ev("recycle", T0 + timedelta(seconds=310), sid="s_grace"),
        _ev("lease", T0, sid="s_bill", seat="desk2"),
        _ev("park", T0 + timedelta(seconds=10), sid="s_bill", seat="desk2"),
        _ev("recycle", T0 + timedelta(seconds=710), sid="s_bill", seat="desk2"),
    ]
    rep = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=T0,
        to_dt=T0 + timedelta(seconds=1000),
    )
    assert rep["parked_seat_seconds"] == pytest.approx(1000)
    # 300s parked → entirely free grace; 700s → (700 - 300) * 0.25 = 100.
    assert rep["billable_parked_seconds"] == pytest.approx(100)
    by_sid = {s["session_id"]: s for s in rep["sessions"]}
    assert by_sid["s_grace"]["billable_parked_sec"] == pytest.approx(0)
    assert by_sid["s_bill"]["billable_parked_sec"] == pytest.approx(100)


def test_by_kind_reports_billable_fields_per_kind():
    events = [
        _ev("lease", T0, sid="s_desk", seat="desk1", kind="desktop"),
        _ev(
            "park",
            T0 + timedelta(seconds=3),
            sid="s_desk",
            seat="desk1",
            kind="desktop",
        ),
        _ev(
            "recycle",
            T0 + timedelta(seconds=403),
            sid="s_desk",
            seat="desk1",
            kind="desktop",
        ),
        _ev(
            "lease",
            T0,
            sid="s_phone",
            seat="phone1",
            kind="phone",
            provider="phone-harness",
        ),
        _ev(
            "park",
            T0 + timedelta(seconds=60),
            sid="s_phone",
            seat="phone1",
            kind="phone",
            provider="phone-harness",
        ),
        _ev(
            "recycle",
            T0 + timedelta(seconds=160),
            sid="s_phone",
            seat="phone1",
            kind="phone",
            provider="phone-harness",
        ),
    ]
    rep = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=T0,
        to_dt=T0 + timedelta(seconds=1000),
    )
    desktop = rep["by_kind"]["desktop"]
    phone = rep["by_kind"]["phone"]
    # Desktop: 3s active → 30s floor; 400s parked → (400 - 300) * 0.25 = 25.
    assert desktop == {
        "active": 3.0,
        "parked": 400.0,
        "billable_active": 30.0,
        "billable_parked": 25.0,
    }
    # Cloud phone: 60s active; 100s parked with no free grace → 25.
    assert phone == {
        "active": 60.0,
        "parked": 100.0,
        "billable_active": 60.0,
        "billable_parked": 25.0,
    }
    assert rep["billable_active_seconds"] == pytest.approx(90)
    assert rep["billable_parked_seconds"] == pytest.approx(50)


def test_billable_parked_seconds_cloud_phone_never_graced():
    cloud = [
        _ev("lease", T0, sid="s_cloud", kind="phone", provider="phone-harness"),
        _ev("park", T0 + timedelta(seconds=10), sid="s_cloud", kind="phone", provider="phone-harness"),
        _ev("recycle", T0 + timedelta(seconds=110), sid="s_cloud", kind="phone", provider="phone-harness"),
    ]
    rep = build_usage_report(
        cloud,
        tenant_id="t_123",
        from_dt=T0,
        to_dt=T0 + timedelta(seconds=200),
    )
    assert rep["parked_seat_seconds"] == pytest.approx(100)
    assert rep["billable_parked_seconds"] == pytest.approx(25)

    # Physical phone gets the same free grace as desktop.
    phys = [
        _ev("lease", T0, sid="s_phys", kind="phone"),
        _ev("park", T0 + timedelta(seconds=10), sid="s_phys", kind="phone"),
        _ev("recycle", T0 + timedelta(seconds=110), sid="s_phys", kind="phone"),
    ]
    rep2 = build_usage_report(
        phys,
        tenant_id="t_123",
        from_dt=T0,
        to_dt=T0 + timedelta(seconds=200),
    )
    assert rep2["parked_seat_seconds"] == pytest.approx(100)
    assert rep2["billable_parked_seconds"] == pytest.approx(0)


def test_billable_parked_seconds_window_clips_overlap():
    events = [
        _ev("lease", T0),
        _ev("park", T0 + timedelta(seconds=10)),
        _ev("recycle", T0 + timedelta(seconds=1010)),
    ]
    rep = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=T0 + timedelta(seconds=400),
        to_dt=T0 + timedelta(seconds=900),
    )
    assert rep["parked_seat_seconds"] == pytest.approx(500)
    # Grace is granted once per parked interval: 390s of parked time elapsed
    # before the window opens (park at T0+10), so the 300s grace is already
    # spent and all 500s of in-window parked time is billable → 500 * 0.25.
    assert rep["billable_parked_seconds"] == pytest.approx(125)
    by_sid = {s["session_id"]: s for s in rep["sessions"]}
    assert by_sid["s1"]["billable_parked_sec"] == pytest.approx(125)


def test_restart_unclosed_interval_closes_at_last_seen_and_flags(tmp_path: Path):
    ledger = UsageLedger(tmp_path)
    ledger.record(
        "lease",
        ts=T0,
        tenant_id="t_123",
        seat_id="desk1",
        seat_kind="desktop",
        session_id="s_open",
    )
    # After a restart, another session closes normally (last-seen ledger activity).
    ledger.record(
        "lease",
        ts=T0 + timedelta(seconds=60),
        tenant_id="t_123",
        seat_id="desk2",
        seat_kind="desktop",
        session_id="s_closed",
    )
    ledger.record(
        "recycle",
        ts=T0 + timedelta(seconds=120),
        tenant_id="t_123",
        seat_id="desk2",
        seat_kind="desktop",
        session_id="s_closed",
    )

    restarted = UsageLedger(tmp_path)  # fresh instance reads the same file
    rep = build_usage_report(
        restarted.load(),
        tenant_id="t_123",
        from_dt=T0 - timedelta(seconds=1),
        to_dt=T0 + timedelta(seconds=1000),
    )
    by_session = {s["session_id"]: s for s in rep["sessions"]}
    assert by_session["s_open"]["active_sec"] == pytest.approx(120)
    assert by_session["s_open"]["flagged"] is True
    assert by_session["s_open"]["unclosed"] is True
    assert by_session["s_closed"]["active_sec"] == pytest.approx(60)
    assert "flagged" not in by_session["s_closed"]
    assert rep["active_seat_seconds"] == pytest.approx(180)
    assert rep["billable_active_seconds"] == pytest.approx(180)


# --- Storage snapshot -------------------------------------------------------


def test_storage_snapshot_helper_and_report(tmp_path: Path):
    ledger = UsageLedger(tmp_path / "usage")
    recordings = RecordingStore(tmp_path / "rec", ttl_sec=3600, max_frame_bytes=1000)
    workspaces = WorkspaceStore(tmp_path / "ws", ttl_sec=3600, max_bytes=10_000)
    recordings.start("s1", kind="desktop", tenant_id="t_123")
    recordings.append("s1", kind="screenshot", frame_png=b"\x89PNG" + b"x" * 10)
    ws = workspaces.create(tenant_id="t_123", label="demo")
    workspaces.put_artifact(ws["id"], "a.txt", b"hello")

    appended = snapshot_storage(
        ledger,
        recording_store=recordings,
        workspace_store=workspaces,
        tenant_ids=["t_123", "t_123"],
        ts=T0,
    )
    assert appended == 1
    events = ledger.load()
    assert len(events) == 1
    assert events[0].event == "storage_snapshot"
    rec_bytes = recordings._usage_bytes("t_123")
    ws_bytes = workspaces._usage_bytes_tenant("t_123")
    assert rec_bytes > 0 and ws_bytes > 0
    assert events[0].recordings_bytes == rec_bytes
    assert events[0].workspaces_bytes == ws_bytes

    rep = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=T0,
        to_dt=T0 + timedelta(days=1),
    )
    assert rep["storage"] == {
        "recordings_bytes": rec_bytes,
        "workspaces_bytes": ws_bytes,
    }

    # Ops (all tenants) sums the latest snapshot per tenant.
    beta_ws = workspaces.create(tenant_id="beta", label="beta")
    workspaces.put_artifact(beta_ws["id"], "b.txt", b"abc")
    snapshot_storage(
        ledger,
        recording_store=recordings,
        workspace_store=workspaces,
        tenant_ids=["t_123", "beta"],
        ts=T0 + timedelta(seconds=60),
    )
    all_rep = build_usage_report(
        ledger.load(),
        tenant_id=None,
        from_dt=T0,
        to_dt=T0 + timedelta(days=1),
    )
    assert all_rep["storage"]["recordings_bytes"] == rec_bytes
    assert all_rep["storage"]["workspaces_bytes"] == (
        ws_bytes + workspaces._usage_bytes_tenant("beta")
    )


# --- SessionPool wiring -----------------------------------------------------


def test_pool_wires_usage_sink_transitions(tmp_path: Path):
    ledger = UsageLedger(tmp_path)
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=1800,
        usage_sink=ledger.record,
    )
    info = pool.lease(kind="desktop", tenant_id="t_123", agent_id="a1")
    assert info is not None
    pool.release(info.session_id)
    acq = pool.acquire(info.session_id)
    assert acq.info is not None
    pool.recycle(info.session_id)

    events = ledger.load()
    assert [e.event for e in events] == ["lease", "park", "acquire", "recycle"]
    assert all(e.session_id == info.session_id for e in events)
    assert all(e.tenant_id == "t_123" for e in events)
    assert all(e.seat_id == info.seat_id and e.seat_kind == "desktop" for e in events)
    assert all(e.ephemeral is False and e.provider is None for e in events)


def test_pool_reattach_parked_emits_acquire(tmp_path: Path):
    ledger = UsageLedger(tmp_path)
    pool = SessionPool(_workers(), usage_sink=ledger.record)
    first = pool.lease(kind="desktop", job_id="job-reattach")
    assert first is not None
    pool.release(first.session_id)
    again = pool.lease(kind="desktop", job_id="job-reattach")
    assert again is not None and again.reattached is True
    assert [e.event for e in ledger.load()] == ["lease", "park", "acquire"]


def test_pool_lease_ttl_and_parked_idle_expire(tmp_path: Path):
    ledger = UsageLedger(tmp_path)
    pool = SessionPool(
        _workers(),
        default_ttl_sec=600,
        parked_ttl_sec=60,
        usage_sink=ledger.record,
    )
    info = pool.lease(kind="desktop", tenant_id="t_123")
    assert info is not None
    slot = pool.get_seat(info.seat_id)
    assert slot is not None
    slot.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    pool.sweep_expired()
    assert pool.get_seat(info.seat_id).state == "parked"  # type: ignore[union-attr]

    slot = pool.get_seat(info.seat_id)
    assert slot is not None
    slot.parked_at = datetime.now(timezone.utc) - timedelta(seconds=120)
    pool.sweep_expired()
    assert pool.get_seat(info.seat_id).state == "free"  # type: ignore[union-attr]

    events = ledger.load()
    assert [e.event for e in events] == ["lease", "expire", "expire"]
    rep = build_usage_report(
        events,
        tenant_id="t_123",
        from_dt=events[0].ts,
        to_dt=datetime.now(timezone.utc) + timedelta(seconds=1),
    )
    assert rep["sessions"][0].get("unclosed") is None
    assert rep["billable_active_seconds"] == pytest.approx(30)


# --- GET /v1/usage ----------------------------------------------------------


@pytest.fixture
def api_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(
        json.dumps(
            {
                "tenants": [
                    {"id": "acme", "api_keys": ["key-acme"], "seat_ids": ["desk1"]},
                    {"id": "beta", "api_keys": ["key-beta"], "seat_ids": ["desk2"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    import app as app_mod
    import tenancy as tenancy_mod

    reg = tenancy_mod.TenantRegistry.from_path(tenants_path)
    monkeypatch.setattr(app_mod, "tenants", reg)
    monkeypatch.setattr(app_mod, "API_TOKEN", "ops-token")

    ledger = UsageLedger(tmp_path / "usage")
    # acme: 400s active + 100s parked; beta: 60s active.
    ledger.record(
        "lease",
        ts=T0,
        tenant_id="acme",
        seat_id="desk1",
        seat_kind="desktop",
        session_id="s_acme",
    )
    ledger.record(
        "park",
        ts=T0 + timedelta(seconds=400),
        tenant_id="acme",
        seat_id="desk1",
        seat_kind="desktop",
        session_id="s_acme",
    )
    ledger.record(
        "recycle",
        ts=T0 + timedelta(seconds=500),
        tenant_id="acme",
        seat_id="desk1",
        seat_kind="desktop",
        session_id="s_acme",
    )
    ledger.record(
        "lease",
        ts=T0,
        tenant_id="beta",
        seat_id="desk2",
        seat_kind="desktop",
        session_id="s_beta",
    )
    ledger.record(
        "recycle",
        ts=T0 + timedelta(seconds=60),
        tenant_id="beta",
        seat_id="desk2",
        seat_kind="desktop",
        session_id="s_beta",
    )
    ledger.append(
        UsageEvent(
            ts=T0 + timedelta(seconds=200),
            event="storage_snapshot",
            tenant_id="acme",
            recordings_bytes=100,
            workspaces_bytes=200,
        )
    )
    ledger.append(
        UsageEvent(
            ts=T0 + timedelta(seconds=200),
            event="storage_snapshot",
            tenant_id="beta",
            recordings_bytes=50,
            workspaces_bytes=0,
        )
    )
    monkeypatch.setattr(app_mod, "usage_ledger", ledger)
    return TestClient(app_mod.app), ledger


def test_usage_api_tenant_scoping_and_ops_filter(api_usage):
    tc, _ledger = api_usage
    acme = {"Authorization": "Bearer key-acme"}
    beta = {"Authorization": "Bearer key-beta"}
    ops = {"Authorization": "Bearer ops-token"}
    window = {
        "from": _iso(T0),
        "to": _iso(T0 + timedelta(seconds=1000)),
    }

    r = tc.get("/v1/usage", headers=acme, params=window)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tenant_id"] == "acme"
    assert body["active_seat_seconds"] == pytest.approx(400)
    assert body["parked_seat_seconds"] == pytest.approx(100)
    assert body["billable_active_seconds"] == pytest.approx(400)
    assert body["by_kind"] == {
        "desktop": {
            "active": 400.0,
            "parked": 100.0,
            "billable_active": 400.0,
            "billable_parked": 0.0,
        }
    }
    assert [s["session_id"] for s in body["sessions"]] == ["s_acme"]
    assert body["storage"] == {"recordings_bytes": 100, "workspaces_bytes": 200}

    # Tenant sees only itself; asking for another tenant is 404.
    cross = tc.get("/v1/usage", headers=acme, params={**window, "tenant_id": "beta"})
    assert cross.status_code == 404
    own = tc.get("/v1/usage", headers=acme, params={**window, "tenant_id": "acme"})
    assert own.status_code == 200
    assert own.json()["tenant_id"] == "acme"

    rb = tc.get("/v1/usage", headers=beta, params=window)
    assert rb.status_code == 200
    assert rb.json()["tenant_id"] == "beta"
    assert rb.json()["active_seat_seconds"] == pytest.approx(60)

    # Ops sees all tenants by default; tenant_id narrows.
    all_res = tc.get("/v1/usage", headers=ops, params=window)
    assert all_res.status_code == 200
    all_body = all_res.json()
    assert all_body["tenant_id"] is None
    assert all_body["active_seat_seconds"] == pytest.approx(460)
    assert all_body["parked_seat_seconds"] == pytest.approx(100)
    assert {s["session_id"] for s in all_body["sessions"]} == {"s_acme", "s_beta"}
    assert all_body["storage"] == {"recordings_bytes": 150, "workspaces_bytes": 200}

    only_acme = tc.get("/v1/usage", headers=ops, params={**window, "tenant_id": "acme"})
    assert only_acme.status_code == 200
    assert only_acme.json()["tenant_id"] == "acme"
    assert only_acme.json()["active_seat_seconds"] == pytest.approx(400)

    # Default from/to: earliest event → now.
    default_res = tc.get("/v1/usage", headers=acme)
    assert default_res.status_code == 200
    assert default_res.json()["active_seat_seconds"] == pytest.approx(400)

    # Unauthenticated + malformed bounds.
    assert tc.get("/v1/usage", params=window).status_code == 401
    bad = tc.get("/v1/usage", headers=acme, params={"from": "not-a-date"})
    assert bad.status_code == 400
    inverted = tc.get(
        "/v1/usage",
        headers=acme,
        params={
            "from": _iso(T0 + timedelta(seconds=10)),
            "to": _iso(T0),
        },
    )
    assert inverted.status_code == 400


def test_usage_api_empty_when_ledger_disabled(api_usage, monkeypatch):
    tc, _ledger = api_usage
    import app as app_mod

    monkeypatch.setattr(app_mod, "usage_ledger", None)
    r = tc.get(
        "/v1/usage",
        headers={"Authorization": "Bearer key-acme"},
        params={"from": _iso(T0), "to": _iso(T0 + timedelta(seconds=10))},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["tenant_id"] == "acme"
    assert body["active_seat_seconds"] == 0
    assert body["parked_seat_seconds"] == 0
    assert body["billable_active_seconds"] == 0
    assert body["sessions"] == []
    assert body["storage"] == {"recordings_bytes": 0, "workspaces_bytes": 0}
