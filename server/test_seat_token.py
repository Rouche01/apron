"""Per-seat worker control token middleware tests (desktop worker)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as worker_app


@pytest.fixture(autouse=True)
def _seat_work_dir(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SEAT_WORK_DIR", str(tmp_path / "work"))


def _client() -> TestClient:
    return TestClient(worker_app.app)


def _patch_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_app, "_port_open", lambda *a, **k: True)
    monkeypatch.setattr(worker_app.os.path, "exists", lambda path: True)
    monkeypatch.setattr(
        worker_app,
        "_run",
        lambda *a, **k: SimpleNamespace(
            returncode=0, stdout="1280 800", stderr=""
        ),
    )


def test_unset_token_behaves_as_before(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("APRON_SEAT_TOKEN", raising=False)
    resp = _client().get("/work")
    assert resp.status_code == 200


def test_health_is_tokenless_with_token_configured(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("APRON_SEAT_TOKEN", "seat-token-1")
    _patch_healthy(monkeypatch)
    resp = _client().get("/health")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_missing_token_rejected_on_internal_routes(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("APRON_SEAT_TOKEN", "seat-token-1")
    client = _client()
    for method, path in (("GET", "/work"), ("POST", "/session/reset")):
        resp = client.request(method, path)
        assert resp.status_code == 401
        assert resp.json()["detail"]["error"] == "seat_token_missing"


def test_wrong_token_rejected(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APRON_SEAT_TOKEN", "seat-token-1")
    resp = _client().get(
        "/work", headers={"X-Apron-Seat-Token": "wrong-token"}
    )
    assert resp.status_code == 403
    assert resp.json()["detail"]["error"] == "seat_token_invalid"


def test_correct_token_accepted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APRON_SEAT_TOKEN", "seat-token-1")
    resp = _client().get(
        "/work", headers={"X-Apron-Seat-Token": "seat-token-1"}
    )
    assert resp.status_code == 200
