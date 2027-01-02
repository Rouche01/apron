"""k3s seat hardening: NetworkPolicy manifest + Job template securityContext.

PyYAML comes in via `uvicorn[standard]` (gateway/requirements.txt) — no new
dependency. These are static manifest checks; live CNI enforcement is a host
go/no-go item (docs/hosted-ops.md) and is not proven here.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any

import yaml

_RENDER = {
    "{{JOB_NAME}}": "desk-burst-test",
    "{{NAMESPACE}}": "computer-burst",
    "{{IMAGE}}": "apron-worker:test",
    "{{SEAT_ID}}": "desk-burst-test",
    "{{VNC_HOST}}": "desk-burst-test.example.test",
    "{{INGRESS_CLASS}}": "nginx",
    "{{SEAT_WORK_MAX_BYTES}}": "268435456",
    "{{SEAT_TOKEN}}": "seat-token-test-value",
}


def _k3s_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "deploy" / "k3s"


def _load_docs(raw: str) -> list[dict[str, Any]]:
    docs = [d for d in yaml.safe_load_all(raw) if d]
    assert docs, "expected at least one YAML document"
    return docs


def _network_policies() -> dict[str, dict[str, Any]]:
    raw = (_k3s_dir() / "network-policy.yaml").read_text(encoding="utf-8")
    assert "{{" not in raw, "network-policy.yaml must not contain template placeholders"
    docs = _load_docs(raw)
    by_name: dict[str, dict[str, Any]] = {}
    for doc in docs:
        assert doc["apiVersion"] == "networking.k8s.io/v1"
        assert doc["kind"] == "NetworkPolicy"
        assert doc["metadata"]["namespace"] == "computer-burst"
        by_name[doc["metadata"]["name"]] = doc
    return by_name


def _render_template(name: str) -> list[dict[str, Any]]:
    raw = (_k3s_dir() / name).read_text(encoding="utf-8")
    rendered = raw
    for placeholder, value in _RENDER.items():
        rendered = rendered.replace(placeholder, value)
    assert "{{" not in rendered, f"unreplaced placeholder in {name}"
    return _load_docs(rendered)


def _job(template: str) -> dict[str, Any]:
    for doc in _render_template(template):
        if doc.get("kind") == "Job":
            return doc
    raise AssertionError(f"no Job document in {template}")


def _pod_spec(job: dict[str, Any]) -> dict[str, Any]:
    return job["spec"]["template"]["spec"]


def _container(job: dict[str, Any]) -> dict[str, Any]:
    containers = _pod_spec(job)["containers"]
    assert len(containers) == 1
    return containers[0]


def _env_value(container: dict[str, Any], name: str) -> str:
    for entry in container.get("env") or []:
        if entry.get("name") == name:
            return str(entry.get("value", ""))
    raise AssertionError(f"env {name} missing")


def _assert_seat_selector(policy: dict[str, Any]) -> None:
    exprs = policy["spec"]["podSelector"].get("matchExpressions") or []
    assert {
        "key": "computer.burst/seat",
        "operator": "Exists",
    } in exprs


def test_default_deny_selects_seat_pods_and_denies_both_directions():
    policies = _network_policies()
    deny = policies["apron-seat-default-deny"]
    _assert_seat_selector(deny)
    assert sorted(deny["spec"]["policyTypes"]) == ["Egress", "Ingress"]
    assert deny["spec"]["ingress"] == []
    assert deny["spec"]["egress"] == []


def test_gateway_ingress_only_control_port_from_node_placeholder():
    policy = _network_policies()["apron-seat-allow-gateway-control"]
    _assert_seat_selector(policy)
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    rules = policy["spec"]["ingress"]
    assert len(rules) == 1
    rule = rules[0]
    assert rule["from"] == [{"ipBlock": {"cidr": "192.0.2.10/32"}}]
    assert rule["ports"] == [{"protocol": "TCP", "port": 8000}]


def test_watch_ingress_only_from_ingress_controller_to_desktop_6080():
    policy = _network_policies()["apron-seat-allow-ingress-watch"]
    assert policy["spec"]["podSelector"] == {
        "matchLabels": {"computer.burst/kind": "desktop"}
    }
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    rule = policy["spec"]["ingress"][0]
    assert rule["from"] == [
        {
            "namespaceSelector": {
                "matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}
            }
        }
    ]
    assert rule["ports"] == [{"protocol": "TCP", "port": 6080}]


def test_dns_egress_allows_kube_dns_and_node_ip_53():
    policy = _network_policies()["apron-seat-allow-dns"]
    _assert_seat_selector(policy)
    assert policy["spec"]["policyTypes"] == ["Egress"]
    rules = policy["spec"]["egress"]
    assert len(rules) == 1
    rule = rules[0]
    assert {
        "namespaceSelector": {
            "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
        },
        "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
    } in rule["to"]
    assert {"ipBlock": {"cidr": "192.0.2.10/32"}} in rule["to"]
    assert {(p["protocol"], p["port"]) for p in rule["ports"]} == {
        ("UDP", 53),
        ("TCP", 53),
    }


def test_public_egress_denies_private_and_metadata_v4_v6():
    policy = _network_policies()["apron-seat-allow-public-egress"]
    _assert_seat_selector(policy)
    assert policy["spec"]["policyTypes"] == ["Egress"]
    rules = policy["spec"]["egress"]
    assert len(rules) == 1
    peers = [p["ipBlock"] for p in rules[0]["to"]]
    v4 = next(p for p in peers if p["cidr"] == "0.0.0.0/0")
    v6 = next(p for p in peers if p["cidr"] == "::/0")

    assert {
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "169.254.0.0/16",
        "127.0.0.0/8",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "10.42.0.0/16",
        "10.43.0.0/16",
        "192.0.2.0/24",
    } <= set(v4["except"])
    assert {"fc00::/7", "fe80::/10", "::1/128", "2001:db8::/32"} <= set(v6["except"])

    # Every except entry must be a strict same-family subnet of its root —
    # a typo'd but API-valid CIDR (e.g. 10.0.0.0/9) would silently leave part
    # of the private range reachable.
    assert len(peers) == 2
    for cidr, excepts in (("0.0.0.0/0", v4["except"]), ("::/0", v6["except"])):
        root = ipaddress.ip_network(cidr)
        for entry in excepts:
            net = ipaddress.ip_network(entry)
            assert net.version == root.version, entry
            assert net.subnet_of(root) and net != root, entry  # type: ignore[arg-type]


def test_public_egress_ports_exclude_dns_53_and_mdns_5353():
    policy = _network_policies()["apron-seat-allow-public-egress"]
    ports = policy["spec"]["egress"][0]["ports"]
    for proto in ("TCP", "UDP"):
        ranges = {
            (p["port"], p.get("endPort", p["port"]))
            for p in ports
            if p.get("protocol") == proto
        }
        assert ranges == {(1, 52), (54, 5352), (5354, 65535)}
        for lo, hi in ranges:
            assert not (lo <= 53 <= hi)
            assert not (lo <= 5353 <= hi)


def test_desktop_job_hardened_security_context_and_limits():
    job = _job("desktop-burst-job.yaml.template")
    pod = _pod_spec(job)
    assert pod["automountServiceAccountToken"] is False
    pod_sc = pod["securityContext"]
    assert pod_sc["runAsNonRoot"] is True
    assert pod_sc["runAsUser"] == 1000
    assert pod_sc["runAsGroup"] == 1000
    assert pod_sc["fsGroup"] == 1000
    assert pod_sc["seccompProfile"] == {"type": "RuntimeDefault"}
    # Labels the NetworkPolicy selects on — drift here makes the policy a no-op.
    labels = job["spec"]["template"]["metadata"]["labels"]
    assert labels["computer.burst/seat"] == _RENDER["{{SEAT_ID}}"]
    assert labels["computer.burst/kind"] == "desktop"
    container = _container(job)
    csc = container["securityContext"]
    assert csc["allowPrivilegeEscalation"] is False
    assert csc["privileged"] is False
    assert csc["capabilities"]["drop"] == ["ALL"]
    assert csc["readOnlyRootFilesystem"] is False
    for section in ("requests", "limits"):
        keys = set(container["resources"][section])
        assert {"cpu", "memory", "ephemeral-storage"} <= keys
    assert container["resources"]["requests"] == {
        "cpu": "250m",
        "memory": "512Mi",
        "ephemeral-storage": "1Gi",
    }
    assert container["resources"]["limits"] == {
        "cpu": "2",
        "memory": "2Gi",
        "ephemeral-storage": "4Gi",
    }
    assert _env_value(container, "APRON_SEAT_TOKEN") == _RENDER["{{SEAT_TOKEN}}"]
    named_ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert named_ports == {"control": 8000, "novnc": 6080}


def test_phone_job_hardened_security_context_and_limits():
    job = _job("phone-burst-job.yaml.template")
    pod = _pod_spec(job)
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    labels = job["spec"]["template"]["metadata"]["labels"]
    assert labels["computer.burst/seat"] == _RENDER["{{SEAT_ID}}"]
    assert labels["computer.burst/kind"] == "phone"
    container = _container(job)
    csc = container["securityContext"]
    assert csc["allowPrivilegeEscalation"] is False
    assert csc["privileged"] is False
    assert csc["capabilities"]["drop"] == ["ALL"]
    # Phone image runs as root (HOME=/root, adb keys): runAsNonRoot would break
    # startup until the image gains a non-root user.
    assert "runAsNonRoot" not in pod["securityContext"]
    assert "runAsNonRoot" not in csc
    for section in ("requests", "limits"):
        keys = set(container["resources"][section])
        assert {"cpu", "memory", "ephemeral-storage"} <= keys
    assert container["resources"]["requests"] == {
        "cpu": "100m",
        "memory": "256Mi",
        "ephemeral-storage": "256Mi",
    }
    assert container["resources"]["limits"] == {
        "cpu": "1",
        "memory": "1Gi",
        "ephemeral-storage": "1Gi",
    }
    assert _env_value(container, "APRON_SEAT_TOKEN") == _RENDER["{{SEAT_TOKEN}}"]
    named_ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert named_ports == {"control": 8000}


def test_templates_still_render_services_and_desktop_ingress():
    desktop_docs = _render_template("desktop-burst-job.yaml.template")
    kinds = sorted(d["kind"] for d in desktop_docs)
    assert kinds == ["Ingress", "Job", "Service"]
    phone_docs = _render_template("phone-burst-job.yaml.template")
    assert sorted(d["kind"] for d in phone_docs) == ["Job", "Service"]
