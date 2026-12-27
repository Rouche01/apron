"""Reattach bypass tests: pin/new_seat/workspace win, tenants stay scoped."""

from __future__ import annotations

from inventory import WorkerSpec
from pool import SessionPool


def _workers() -> list[WorkerSpec]:
    return [
        WorkerSpec(id="desk1", url="http://w1:8000", vnc_url="http://vnc/1", kind="desktop"),
        WorkerSpec(id="desk2", url="http://w2:8000", vnc_url="http://vnc/2", kind="desktop"),
    ]


def _pool() -> SessionPool:
    return SessionPool(_workers(), default_ttl_sec=600, parked_ttl_sec=1800)


def test_job_id_reattaches_a_parked_seat_by_default():
    pool = _pool()
    first = pool.lease(kind="desktop", agent_id="a1", job_id="job-1")
    assert first is not None and first.seat_id == "desk1"
    pool.release(first.session_id)

    again = pool.lease(kind="desktop", agent_id="a1", job_id="job-1")
    assert again is not None
    assert again.seat_id == "desk1"
    assert again.session_id == first.session_id
    assert again.reattached is True


def test_pin_wins_over_a_matching_parked_job_id():
    pool = _pool()
    first = pool.lease(kind="desktop", agent_id="a1", job_id="job-1")
    assert first is not None and first.seat_id == "desk1"
    pool.release(first.session_id)

    pinned = pool.lease(kind="desktop", agent_id="a1", job_id="job-1", seat_id="desk2")
    assert pinned is not None
    assert pinned.seat_id == "desk2"
    assert pinned.reattached is False


def test_new_seat_skips_reattach():
    pool = _pool()
    first = pool.lease(kind="desktop", agent_id="a1", job_id="job-1")
    assert first is not None and first.seat_id == "desk1"
    pool.release(first.session_id)

    fresh = pool.lease(kind="desktop", agent_id="a1", job_id="job-1", new_seat=True)
    assert fresh is not None
    assert fresh.seat_id == "desk2"
    assert fresh.reattached is False


def test_different_workspace_skips_reattach_but_same_workspace_reattaches():
    pool = _pool()
    first = pool.lease(kind="desktop", agent_id="a1", job_id="job-1")
    assert first is not None and first.seat_id == "desk1"
    pool.set_workspace_attach(first.session_id, "ws-a", auto_export=True, status="ready")
    pool.release(first.session_id)

    same = pool.lease(
        kind="desktop", agent_id="a1", job_id="job-1", workspace_id="ws-a"
    )
    assert same is not None
    assert same.seat_id == "desk1"
    assert same.reattached is True

    pool.release(same.session_id)
    other = pool.lease(
        kind="desktop", agent_id="a1", job_id="job-1", workspace_id="ws-b"
    )
    assert other is not None
    assert other.seat_id == "desk2"
    assert other.reattached is False


def test_preserve_state_survives_park_and_reattach():
    pool = _pool()
    first = pool.lease(kind="desktop", job_id="job-ps", preserve_state=True)
    assert first is not None and first.seat_id == "desk1"
    assert first.preserve_state is True
    pool.set_workspace_attach(first.session_id, "ws-ps", status="ready")
    pool.set_seat_state_status(first.session_id, "ready")
    pool.release(first.session_id)

    again = pool.lease(
        kind="desktop", job_id="job-ps", workspace_id="ws-ps"
    )
    assert again is not None
    assert again.seat_id == "desk1"
    assert again.reattached is True
    assert again.preserve_state is True
    assert again.seat_state_status == "ready"

    pool.release(again.session_id)
    acq = pool.acquire(again.session_id)
    assert acq.info is not None
    assert acq.info.preserve_state is True
    assert acq.info.seat_state_status == "ready"


def test_reattach_rotates_view_token():
    pool = _pool()
    first = pool.lease(kind="desktop", agent_id="a1", job_id="job-tok")
    assert first is not None and first.vnc_token
    assert "token=" in first.vnc_url
    pool.release(first.session_id)
    assert pool.get_seat("desk1").vnc_token is None  # type: ignore[union-attr]

    again = pool.lease(kind="desktop", agent_id="a1", job_id="job-tok")
    assert again is not None and again.reattached is True
    assert again.vnc_token and again.vnc_token != first.vnc_token
    assert again.vnc_token in again.vnc_url


def test_tenant_cannot_reattach_an_unstamped_parked_slot():
    pool = _pool()
    anonymous = pool.lease(kind="desktop", agent_id="a1", job_id="job-1")
    assert anonymous is not None and anonymous.seat_id == "desk1"
    pool.release(anonymous.session_id)

    tenant = pool.lease(
        kind="desktop", agent_id="a1", job_id="job-1", tenant_id="tenant-a"
    )
    assert tenant is not None
    assert tenant.seat_id == "desk2"
    assert tenant.reattached is False
