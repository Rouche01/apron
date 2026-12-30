"""Unit tests for burst control / VNC URL templating (no cluster required)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from watch_auth import watch_url_with_token
from workers.base import WorkerFactoryError
from workers.k3s import DEFAULT_VNC_BASE, K3sWorkerFactory


def test_control_url_default_cluster_local(monkeypatch):
    monkeypatch.delenv("SEAT_BURST_CONTROL_URL_TEMPLATE", raising=False)
    factory = K3sWorkerFactory(namespace="computer-burst")
    assert (
        factory._control_url("desk-burst-abc")
        == "http://desk-burst-abc.computer-burst.svc.cluster.local:8000"
    )


def test_control_url_template_placeholders(monkeypatch):
    monkeypatch.setenv(
        "SEAT_BURST_CONTROL_URL_TEMPLATE",
        "http://{service}.{namespace}.svc:8000",
    )
    factory = K3sWorkerFactory(namespace="ns1")
    assert factory._control_url("desk-burst-x") == "http://desk-burst-x.ns1.svc:8000"


def test_default_vnc_base_is_host_per_seat(monkeypatch):
    monkeypatch.delenv("GATEWAY_BURST_VNC_BASE", raising=False)
    factory = K3sWorkerFactory()
    assert factory._vnc_base == DEFAULT_VNC_BASE
    assert "{job}" in factory._vnc_base


def test_vnc_host_and_url_expand_job(monkeypatch):
    monkeypatch.delenv("GATEWAY_BURST_VNC_BASE", raising=False)
    factory = K3sWorkerFactory()
    assert (
        factory._vnc_host(seat_id="desk-burst-1", job_name="desk-burst-1")
        == "desk-burst-1.localhost"
    )
    assert factory._desktop_vnc_url(
        seat_id="desk-burst-1", job_name="desk-burst-1"
    ) == ("http://desk-burst-1.localhost/vnc.html?autoconnect=1&resize=scale")


def test_vnc_base_seat_placeholder(monkeypatch):
    factory = K3sWorkerFactory(
        vnc_base="https://{seat}.cu-burst.hsv",
    )
    assert (
        factory._vnc_host(seat_id="desk-burst-9", job_name="desk-burst-9")
        == "desk-burst-9.cu-burst.hsv"
    )
    assert factory._desktop_vnc_url(
        seat_id="desk-burst-9", job_name="desk-burst-9"
    ) == ("https://desk-burst-9.cu-burst.hsv/vnc.html?autoconnect=1&resize=scale")


def test_vnc_host_invalid_raises():
    # Explicit origin with empty host ("" is falsy and would fall back to default).
    factory = K3sWorkerFactory(vnc_base="http:///")
    with pytest.raises(WorkerFactoryError) as ei:
        factory._vnc_host(seat_id="x", job_name="x")
    assert ei.value.code == "vnc_host_invalid"


def test_k3s_desktop_url_accepts_watch_token_preserving_query(monkeypatch):
    monkeypatch.delenv("GATEWAY_BURST_VNC_BASE", raising=False)
    factory = K3sWorkerFactory()
    base = factory._desktop_vnc_url(seat_id="desk-burst-1", job_name="desk-burst-1")
    url = watch_url_with_token(
        base,
        token="tok-abc",
        expires_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    q = parse_qs(urlparse(url).query, keep_blank_values=True)
    assert q["autoconnect"] == ["1"]
    assert q["resize"] == ["scale"]
    assert q["token"] == ["tok-abc"]
    assert q["expires_at"] == ["2026-01-01T00:00:00Z"]


def test_desktop_template_has_ingress_novnc_only():
    root = Path(__file__).resolve().parents[2]
    raw = (root / "deploy" / "k3s" / "desktop-burst-job.yaml.template").read_text(
        encoding="utf-8"
    )
    assert "kind: Ingress" in raw
    assert "host: {{VNC_HOST}}" in raw
    assert "ingressClassName: {{INGRESS_CLASS}}" in raw
    assert "name: novnc" in raw
    # Ingress must not expose control
    ingress_block = raw.split("kind: Ingress", 1)[1]
    assert "port:\n                  name: novnc" in ingress_block
    assert "name: control" not in ingress_block
