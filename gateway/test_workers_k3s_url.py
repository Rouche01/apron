"""Unit tests for burst control URL templating (no cluster required)."""

from __future__ import annotations

from workers.k3s import K3sWorkerFactory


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
