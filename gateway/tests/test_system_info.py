"""GET /v1/system-info: curated allowlist, ops-only auth, secret redaction, flags."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")

from fastapi.testclient import TestClient  # noqa: E402
from key_helpers import tenant_row  # noqa: E402

import app as app_mod  # noqa: E402
import runtime  # noqa: E402
from abuse import RateLimitConfig, SlidingWindowLimiter  # noqa: E402
from inventory import WorkerSpec  # noqa: E402
from pool import SessionPool  # noqa: E402
from recording import RecordingStore  # noqa: E402
from tenancy import TenantRegistry  # noqa: E402
from workspace import WorkspaceStore  # noqa: E402

EXPECTED_GROUPS = [
    "gateway",
    "workspaces",
    "recordings",
    "usage",
    "abuse",
    "tenancy",
    "burst",
    "admin",
    "billing",
    "wallet",
]

EXPECTED_KEYS = {
    # gateway
    "GATEWAY_PUBLIC_BASE",
    "SESSION_TTL_SEC",
    "PARKED_TTL_SEC",
    "COMPUTER_API_TOKEN",
    "WORKER_INVENTORY_PATH",
    "REQUIRE_WORKER_INVENTORY",
    "WORKER_URLS",
    "WORKER_VNC_URLS",
    "INVENTORY_SOURCE",
    "POOL_STATE_DIR",
    # workspaces
    "WORKSPACE_DIR",
    "WORKSPACE_TTL_SEC",
    "WORKSPACE_MAX_BYTES",
    "SEAT_STATE_MAX_BYTES",
    # recordings
    "RECORDING_BACKEND",
    "RECORDING_DIR",
    "RECORDING_TTL_SEC",
    "RECORDING_MAX_FRAME_BYTES",
    "RECORDING_S3_BUCKET",
    "RECORDING_S3_PREFIX",
    "RECORDING_S3_REGION",
    "RECORDING_S3_ENDPOINT",
    "RECORDING_S3_ACCESS_KEY",
    "RECORDING_S3_SECRET_KEY",
    "RECORD_SESSIONS_DEFAULT",
    "RECORD_VIDEO_FPS",
    "RECORD_VIDEO_MAX_SEC",
    "RECORD_VIDEO_MAX_BYTES",
    # usage / metering
    "USAGE_ENABLED",
    "USAGE_DIR",
    "METER_MIN_ACTIVE_SEC",
    "PARKED_FREE_GRACE_SEC",
    "PARKED_RATE_FACTOR",
    # abuse
    "ABUSE_RATE_LIMIT_RPM",
    "ABUSE_RATE_LIMIT_OBSERVE_RPM",
    "ABUSE_RATE_LIMIT_BILLING_RPM",
    "ABUSE_DISABLED_TENANT_IDS",
    # tenancy / cloud
    "TENANTS_PATH",
    "PHONE_HARNESS_API_KEY",
    "PHONE_HARNESS_API_BASE",
    "PHONE_HARNESS_PROFILE_ID",
    "SCRCPY_ADB_API_URL",
    "PHONE_HITL_URL",
    "PHONE_BURST_PROVIDER",
    "TENANT_DEFAULT_MAX_CONCURRENT_LEASES",
    "PHONE_HARNESS_TIMEOUT_SEC",
    # burst
    "SEAT_BURST_BACKEND",
    "DESKTOP_BURST_MAX",
    "PHONE_BURST_MAX",
    "PHONE_WARM_SPAWN_MAX",
    "DESKTOP_WARM_MIN",
    "PHONE_WARM_MIN",
    "SEAT_BURST_NAMESPACE",
    "SEAT_BURST_MANIFEST_DIR",
    "GATEWAY_BURST_VNC_BASE",
    "SEAT_BURST_INGRESS_CLASS",
    "SEAT_BURST_DESKTOP_IMAGE",
    "SEAT_BURST_PHONE_IMAGE",
    "KUBECTL",
    "SEAT_BURST_LIST_TIMEOUT_SEC",
    "KUBECONFIG",
    "SEAT_BURST_CONTROL_URL_TEMPLATE",
    # admin
    "ADMIN_UI",
    # billing
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "BILLING_SUCCESS_URL",
    "BILLING_CANCEL_URL",
    "BILLING_TOPUP_SUCCESS_URL",
    "BILLING_TOPUP_CANCEL_URL",
    "billing_complete",
    # wallet
    "WALLET_ENABLED",
    "WALLET_RATE_DESKTOP_USD_PER_HOUR",
    "WALLET_RATE_PHONE_USD_PER_HOUR",
    "WALLET_RATE_STORAGE_USD_PER_GB_MONTH",
    "WALLET_LOW_BALANCE_USD",
    "WALLET_MIN_LEASE_RESERVE_USD",
    "WALLET_CHARGE_INTERVAL_SEC",
}

SECRET_KEYS = {
    "COMPUTER_API_TOKEN",
    "RECORDING_S3_ACCESS_KEY",
    "RECORDING_S3_SECRET_KEY",
    "PHONE_HARNESS_API_KEY",
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
}

DYNAMIC_KEYS = {
    "ADMIN_UI",
    "RECORD_SESSIONS_DEFAULT",
    "RECORD_VIDEO_FPS",
    "RECORD_VIDEO_MAX_SEC",
    "RECORD_VIDEO_MAX_BYTES",
    "ABUSE_DISABLED_TENANT_IDS",
    "PHONE_HITL_URL",
    "PHONE_BURST_PROVIDER",
    "PHONE_HARNESS_TIMEOUT_SEC",
    "TENANT_DEFAULT_MAX_CONCURRENT_LEASES",
    "METER_MIN_ACTIVE_SEC",
    "PARKED_FREE_GRACE_SEC",
    "PARKED_RATE_FACTOR",
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "BILLING_SUCCESS_URL",
    "BILLING_CANCEL_URL",
    "BILLING_TOPUP_SUCCESS_URL",
    "BILLING_TOPUP_CANCEL_URL",
    "billing_complete",
}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    # /v1/system-info is ops-only: OSS mode needs the single ops token to be
    # configured and presented (tokenless OSS is not privileged).
    monkeypatch.setattr(runtime, "tenants", None)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token-test")
    monkeypatch.setattr(
        runtime, "rate_limiter", SlidingWindowLimiter(RateLimitConfig())
    )
    return TestClient(
        app_mod.app,
        headers={"Authorization": "Bearer ops-token-test"},
    )


def _settings(payload: dict) -> dict[str, dict]:
    return {s["key"]: s for g in payload["groups"] for s in g["settings"]}


def test_system_info_shape_with_ops_token(client: TestClient):
    r = client.get("/v1/system-info")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert data["service"] == "apron-gateway"
    assert isinstance(data["generated_at"], str) and data["generated_at"].endswith("Z")
    datetime.fromisoformat(data["generated_at"].replace("Z", "+00:00"))
    assert [g["id"] for g in data["groups"]] == EXPECTED_GROUPS
    assert len({g["id"] for g in data["groups"]}) == len(EXPECTED_GROUPS)
    assert isinstance(data["notes"], list) and data["notes"]
    assert all(isinstance(n, str) and n for n in data["notes"])

    settings = _settings(data)
    assert set(settings) == EXPECTED_KEYS
    assert {k for k, e in settings.items() if e["value_kind"] == "secret"} == SECRET_KEYS
    assert {k for k, e in settings.items() if e["restart_required"] is False} == DYNAMIC_KEYS
    for key, entry in settings.items():
        assert entry["key"] == key
        assert isinstance(entry["label"], str) and entry["label"]
        assert isinstance(entry["description"], str) and entry["description"]
        assert entry["source"] in ("env", "default")
        assert isinstance(entry["restart_required"], bool)
        kind = entry["value_kind"]
        assert kind in ("value", "secret", "configured")
        if kind == "secret":
            assert entry.get("secret") is True
            assert isinstance(entry["configured"], bool)
            assert entry["value"] is None
            assert "default" not in entry
        elif kind == "configured":
            assert isinstance(entry["configured"], bool)
            assert entry["value"] is None
            assert "secret" not in entry
            assert "default" not in entry
        else:
            assert "secret" not in entry
            assert "default" in entry
            assert entry["value"] is None or isinstance(
                entry["value"], (str, int, float, bool)
            )

    # Worker-side and entrypoint-only env is not part of the gateway allowlist.
    assert "SEAT_WORK_MAX_BYTES" not in settings
    assert "SEAT_BURST_KUBE_SERVER_HOST" not in settings


def test_system_info_ops_token_without_tenancy(client: TestClient, monkeypatch):
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token-test")
    anon = TestClient(app_mod.app)
    assert anon.get("/v1/system-info").status_code == 401
    assert (
        anon.get(
            "/v1/system-info", headers={"Authorization": "Bearer wrong-token"}
        ).status_code
        == 401
    )
    r = client.get(
        "/v1/system-info", headers={"Authorization": "Bearer ops-token-test"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


def test_system_info_tokenless_oss_is_forbidden(monkeypatch: pytest.MonkeyPatch):
    """OSS with no API token configured: is_ops is not an authorization check."""
    monkeypatch.setattr(runtime, "tenants", None)
    monkeypatch.setattr(runtime, "API_TOKEN", "")
    anon = TestClient(app_mod.app)
    r = anon.get("/v1/system-info")
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {
        "ok": False,
        "error": "ops token required",
        "code": "ops_required",
    }
    assert "groups" not in r.text


def _tenant_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[TestClient, TenantRegistry]:
    path = tmp_path / "tenants.json"
    path.write_text(
        json.dumps(
            {
                "tenants": [
                    tenant_row("acme", "key-acme", seat_ids=["desk1"])
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TENANTS_PATH", str(path))
    reg = TenantRegistry.from_path(path)
    monkeypatch.setattr(runtime, "tenants", reg)
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token-test")
    monkeypatch.setattr(
        runtime,
        "rate_limiter",
        SlidingWindowLimiter(
            RateLimitConfig(general_rpm=1000, observe_rpm=1000, billing_rpm=1000)
        ),
    )
    return TestClient(app_mod.app), reg


def test_system_info_tenant_key_403(tmp_path: Path, monkeypatch):
    tc, _reg = _tenant_client(tmp_path, monkeypatch)
    r = tc.get("/v1/system-info", headers={"Authorization": "Bearer key-acme"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {
        "ok": False,
        "error": "ops token required",
        "code": "ops_required",
    }
    assert "groups" not in r.text
    assert "key-acme" not in r.text

    # Missing token is unauthenticated.
    assert tc.get("/v1/system-info").status_code == 401

    # Ops token works with tenancy enabled.
    ops = {"Authorization": "Bearer ops-token-test"}
    ok = tc.get("/v1/system-info", headers=ops)
    assert ok.status_code == 200, ok.text
    assert ok.json()["ok"] is True


def test_system_info_secret_redaction_and_canary(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    secrets = {
        "COMPUTER_API_TOKEN": "tok-zqcanaryalpha",
        "STRIPE_SECRET_KEY": "sk-zqcanarybeta",
        "STRIPE_WEBHOOK_SECRET": "whsec-zqcanarygamma",
        "RECORDING_S3_ACCESS_KEY": "AKIA-zqcanarydelta",
        "RECORDING_S3_SECRET_KEY": "s3-zqcanaryepsilon",
        "PHONE_HARNESS_API_KEY": "pck_zqcanaryzeta",
    }
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(runtime, "API_TOKEN", secrets["COMPUTER_API_TOKEN"])
    monkeypatch.setenv("SECRET_CANARY", "unlisted-zqcanaryeta")
    ops = {"Authorization": f"Bearer {secrets['COMPUTER_API_TOKEN']}"}

    r = client.get("/v1/system-info", headers=ops)
    assert r.status_code == 200, r.text
    settings = _settings(r.json())
    for key, value in secrets.items():
        entry = settings[key]
        assert entry["secret"] is True
        assert entry["configured"] is True
        assert entry["value"] is None
        assert "default" not in entry
        assert entry["source"] == "env"
        # Never raw value, suffix, or default.
        assert value not in r.text, key
        marker = value.split("-")[-1].split("_")[-1]
        assert marker not in r.text, (key, marker)
    assert "unlisted-zqcanaryeta" not in r.text
    assert "SECRET_CANARY" not in r.text

    # Unset secrets report configured=false / source default, still no value.
    for key in secrets:
        monkeypatch.delenv(key, raising=False)
    # The ops token stays configured (the request must authenticate); only the
    # env secrets are unset.
    settings = _settings(client.get("/v1/system-info", headers=ops).json())
    for key in secrets:
        entry = settings[key]
        assert entry["configured"] is (key == "COMPUTER_API_TOKEN")
        assert entry["value"] is None
        assert entry["source"] == "default"


def test_system_info_env_vs_default_and_booleans(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("SESSION_TTL_SEC", raising=False)
    entry = _settings(client.get("/v1/system-info").json())["SESSION_TTL_SEC"]
    assert entry["value"] == 600
    assert entry["default"] == 600
    assert entry["source"] == "default"
    assert entry["unit"] == "sec"
    assert entry["restart_required"] is True

    monkeypatch.setenv("SESSION_TTL_SEC", "900")
    entry = _settings(client.get("/v1/system-info").json())["SESSION_TTL_SEC"]
    assert entry["value"] == 900
    assert entry["default"] == 600
    assert entry["source"] == "env"

    for raw, expected in (
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("off", False),
        ("1", True),
        ("on", True),
    ):
        monkeypatch.setenv("ADMIN_UI", raw)
        entry = _settings(client.get("/v1/system-info").json())["ADMIN_UI"]
        assert entry["value"] is expected, raw
        assert entry["source"] == "env"
        assert entry["restart_required"] is False
    monkeypatch.delenv("ADMIN_UI", raising=False)
    entry = _settings(client.get("/v1/system-info").json())["ADMIN_UI"]
    assert entry["value"] is True
    assert entry["source"] == "default"

    monkeypatch.delenv("RECORD_SESSIONS_DEFAULT", raising=False)
    entry = _settings(client.get("/v1/system-info").json())[
        "RECORD_SESSIONS_DEFAULT"
    ]
    assert entry["value"] is False
    assert entry["source"] == "default"
    for raw in ("1", "true", "yes", "on"):
        monkeypatch.setenv("RECORD_SESSIONS_DEFAULT", raw)
        entry = _settings(client.get("/v1/system-info").json())[
            "RECORD_SESSIONS_DEFAULT"
        ]
        assert entry["value"] is True, raw
        assert entry["source"] == "env"
    monkeypatch.setenv("RECORD_SESSIONS_DEFAULT", "false")
    entry = _settings(client.get("/v1/system-info").json())[
        "RECORD_SESSIONS_DEFAULT"
    ]
    assert entry["value"] is False

    for raw in ("0", "false", "off"):
        monkeypatch.setenv("REQUIRE_WORKER_INVENTORY", raw)
        entry = _settings(client.get("/v1/system-info").json())[
            "REQUIRE_WORKER_INVENTORY"
        ]
        assert entry["value"] is False, raw
        assert entry["source"] == "env"
    monkeypatch.setenv("REQUIRE_WORKER_INVENTORY", "1")
    entry = _settings(client.get("/v1/system-info").json())[
        "REQUIRE_WORKER_INVENTORY"
    ]
    assert entry["value"] is True

    monkeypatch.setenv("RECORD_VIDEO_FPS", "999")
    entry = _settings(client.get("/v1/system-info").json())["RECORD_VIDEO_FPS"]
    assert entry["value"] == 30
    assert entry["source"] == "env"
    monkeypatch.setenv("RECORD_VIDEO_FPS", "0")
    assert (
        _settings(client.get("/v1/system-info").json())["RECORD_VIDEO_FPS"]["value"]
        == 1
    )
    monkeypatch.delenv("RECORD_VIDEO_FPS", raising=False)
    entry = _settings(client.get("/v1/system-info").json())["RECORD_VIDEO_FPS"]
    assert entry["value"] == 10
    assert entry["source"] == "default"

    # Path-like settings are configured booleans; values are never returned.
    monkeypatch.delenv("WORKSPACE_DIR", raising=False)
    entry = _settings(client.get("/v1/system-info").json())["WORKSPACE_DIR"]
    assert entry["value_kind"] == "configured"
    assert entry["configured"] is False
    assert entry["value"] is None
    assert entry["source"] == "default"
    monkeypatch.setenv("WORKSPACE_DIR", "/srv/zqcanarypath")
    r = client.get("/v1/system-info")
    entry = _settings(r.json())["WORKSPACE_DIR"]
    assert entry["configured"] is True
    assert entry["value"] is None
    assert entry["source"] == "env"
    assert "/srv/zqcanarypath" not in r.text

    # PHONE_HITL_URL is a dynamic configured-only internal URL.
    monkeypatch.setenv("PHONE_HITL_URL", "http://zqcanary-hitl.internal/watch.html")
    r = client.get("/v1/system-info")
    entry = _settings(r.json())["PHONE_HITL_URL"]
    assert entry["value_kind"] == "configured"
    assert entry["configured"] is True
    assert entry["value"] is None
    assert entry["restart_required"] is False
    assert "zqcanary-hitl.internal" not in r.text


def test_system_info_effective_values(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Effective API token (runtime.API_TOKEN) drives configured; source follows env.
    monkeypatch.delenv("COMPUTER_API_TOKEN", raising=False)
    monkeypatch.setattr(runtime, "API_TOKEN", "effective-zqcanarytoken")
    ops = {"Authorization": "Bearer effective-zqcanarytoken"}
    r = client.get("/v1/system-info", headers=ops)
    entry = _settings(r.json())["COMPUTER_API_TOKEN"]
    assert entry["configured"] is True
    assert entry["source"] == "default"
    assert "effective-zqcanarytoken" not in r.text

    monkeypatch.setenv("COMPUTER_API_TOKEN", "env-zqcanarytoken")
    r = client.get("/v1/system-info", headers=ops)
    entry = _settings(r.json())["COMPUTER_API_TOKEN"]
    assert entry["configured"] is True
    assert entry["source"] == "env"
    assert "effective-zqcanarytoken" not in r.text
    assert "env-zqcanarytoken" not in r.text

    monkeypatch.setenv("WORKSPACE_TTL_SEC", "9999")
    ws_store = WorkspaceStore(
        tmp_path / "ws",
        ttl_sec=1234,
        max_bytes=5555,
        seat_state_max_bytes=777,
    )
    monkeypatch.setattr(runtime, "workspaces", ws_store)
    rec_store = RecordingStore(tmp_path / "rec", ttl_sec=4321, max_frame_bytes=2222)
    monkeypatch.setattr(runtime, "recordings", rec_store)
    monkeypatch.setattr(
        runtime,
        "rate_limiter",
        SlidingWindowLimiter(
            RateLimitConfig(general_rpm=11, observe_rpm=22, billing_rpm=33)
        ),
    )
    pool = SessionPool(
        [WorkerSpec(id="desk1", kind="desktop", url="http://w1:8000", vnc_url="http://v1")],
        desktop_burst_max=3,
        phone_burst_max=4,
        phone_warm_spawn_max=5,
    )
    monkeypatch.setattr(runtime, "pool", pool)

    settings = _settings(client.get("/v1/system-info", headers=ops).json())
    assert settings["WORKSPACE_TTL_SEC"]["value"] == 1234
    assert settings["WORKSPACE_TTL_SEC"]["source"] == "env"
    assert settings["WORKSPACE_MAX_BYTES"]["value"] == 5555
    assert settings["SEAT_STATE_MAX_BYTES"]["value"] == 777
    assert settings["RECORDING_TTL_SEC"]["value"] == 4321
    assert settings["RECORDING_MAX_FRAME_BYTES"]["value"] == 2222
    assert settings["ABUSE_RATE_LIMIT_RPM"]["value"] == 11
    assert settings["ABUSE_RATE_LIMIT_OBSERVE_RPM"]["value"] == 22
    assert settings["ABUSE_RATE_LIMIT_BILLING_RPM"]["value"] == 33
    assert settings["DESKTOP_BURST_MAX"]["value"] == 3
    assert settings["PHONE_BURST_MAX"]["value"] == 4
    assert settings["PHONE_WARM_SPAWN_MAX"]["value"] == 5


def test_system_info_abuse_disabled_count_only(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(
        "ABUSE_DISABLED_TENANT_IDS", "zqcanarytenantone,zqcanarytenanttwo"
    )
    r = client.get("/v1/system-info")
    entry = _settings(r.json())["ABUSE_DISABLED_TENANT_IDS"]
    assert entry["value"] == 2
    assert entry["default"] == 0
    assert entry["source"] == "env"
    assert entry["restart_required"] is False
    assert "zqcanarytenantone" not in r.text
    assert "zqcanarytenanttwo" not in r.text

    monkeypatch.delenv("ABUSE_DISABLED_TENANT_IDS", raising=False)
    entry = _settings(client.get("/v1/system-info").json())[
        "ABUSE_DISABLED_TENANT_IDS"
    ]
    assert entry["value"] == 0
    assert entry["default"] == 0
    assert entry["source"] == "default"


def test_system_info_safe_values_and_billing_dynamic(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    for name in (
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "BILLING_SUCCESS_URL",
        "BILLING_CANCEL_URL",
        "BILLING_TOPUP_SUCCESS_URL",
        "BILLING_TOPUP_CANCEL_URL",
        "GATEWAY_PUBLIC_BASE",
        "PHONE_HARNESS_API_BASE",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = _settings(client.get("/v1/system-info").json())
    assert settings["BILLING_SUCCESS_URL"]["value"] is None
    assert settings["BILLING_SUCCESS_URL"]["configured"] is False
    assert settings["BILLING_SUCCESS_URL"]["source"] == "default"
    assert settings["BILLING_CANCEL_URL"]["value"] is None
    assert settings["BILLING_TOPUP_SUCCESS_URL"]["value"] is None
    assert settings["BILLING_TOPUP_SUCCESS_URL"]["configured"] is False
    assert settings["BILLING_TOPUP_SUCCESS_URL"]["source"] == "default"
    assert settings["BILLING_TOPUP_CANCEL_URL"]["value"] is None
    assert settings["billing_complete"]["value"] is False
    assert settings["billing_complete"]["source"] == "default"
    assert settings["GATEWAY_PUBLIC_BASE"]["value"] == "http://localhost:9000"
    assert settings["GATEWAY_PUBLIC_BASE"]["source"] == "default"
    assert (
        settings["PHONE_HARNESS_API_BASE"]["value"]
        == "https://api.phone-harness.com"
    )
    assert settings["RECORD_SESSIONS_DEFAULT"]["restart_required"] is False

    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk-zqcanarybeta")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec-zqcanarygamma")
    monkeypatch.setenv("BILLING_SUCCESS_URL", "https://pay.example/success")
    monkeypatch.setenv("BILLING_CANCEL_URL", "https://pay.example/cancel")
    monkeypatch.setenv("BILLING_TOPUP_SUCCESS_URL", "https://pay.example/wallet/ok")
    monkeypatch.setenv("BILLING_TOPUP_CANCEL_URL", "https://pay.example/wallet/cancel")
    monkeypatch.setenv("GATEWAY_PUBLIC_BASE", "https://desk.example/")
    monkeypatch.setenv("PHONE_HARNESS_API_BASE", "https://ph.example/")

    r = client.get("/v1/system-info")
    settings = _settings(r.json())
    assert settings["BILLING_SUCCESS_URL"]["value"] == "https://pay.example/success"
    assert settings["BILLING_SUCCESS_URL"]["configured"] is True
    assert settings["BILLING_SUCCESS_URL"]["source"] == "env"
    assert settings["BILLING_SUCCESS_URL"]["restart_required"] is False
    assert settings["BILLING_CANCEL_URL"]["value"] == "https://pay.example/cancel"
    assert settings["BILLING_TOPUP_SUCCESS_URL"]["value"] == "https://pay.example/wallet/ok"
    assert settings["BILLING_TOPUP_SUCCESS_URL"]["configured"] is True
    assert settings["BILLING_TOPUP_SUCCESS_URL"]["source"] == "env"
    assert settings["BILLING_TOPUP_CANCEL_URL"]["value"] == "https://pay.example/wallet/cancel"
    assert settings["BILLING_TOPUP_CANCEL_URL"]["configured"] is True
    assert settings["BILLING_TOPUP_CANCEL_URL"]["source"] == "env"
    assert settings["billing_complete"]["value"] is True
    assert settings["billing_complete"]["source"] == "env"
    assert settings["GATEWAY_PUBLIC_BASE"]["value"] == "https://desk.example"
    assert settings["PHONE_HARNESS_API_BASE"]["value"] == "https://ph.example"
    assert "sk-zqcanarybeta" not in r.text
    assert "whsec-zqcanarygamma" not in r.text


def test_system_info_available_when_admin_ui_disabled(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ADMIN_UI", "0")
    monkeypatch.setattr(runtime, "API_TOKEN", "ops-token-test")
    ops = {"Authorization": "Bearer ops-token-test"}
    assert client.get("/admin").status_code == 404
    assert client.get("/admin/app.js").status_code == 404
    r = client.get("/v1/system-info", headers=ops)
    assert r.status_code == 200, r.text
    assert _settings(r.json())["ADMIN_UI"]["value"] is False


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_system_info_write_methods_not_allowed(client: TestClient, method: str):
    r = getattr(client, method)("/v1/system-info")
    assert r.status_code == 405


def test_system_info_route_in_openapi_is_read_only(client: TestClient):
    spec = client.get("/openapi.json").json()
    item = spec["paths"]["/v1/system-info"]
    assert set(item) == {"get"}
    assert "ops" in item["get"]["tags"]


def test_system_info_excludes_unlisted_and_worker_env(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SECRET_CANARY", "zqcanaryvalue")
    monkeypatch.setenv("SEAT_WORK_MAX_BYTES", "123456789")
    monkeypatch.setenv("SEAT_BURST_KUBE_SERVER_HOST", "k8s.zqcanary.internal")
    r = client.get("/v1/system-info")
    assert r.status_code == 200
    settings = _settings(r.json())
    assert "SECRET_CANARY" not in settings
    assert "SEAT_WORK_MAX_BYTES" not in settings
    assert "SEAT_BURST_KUBE_SERVER_HOST" not in settings
    assert "SECRET_CANARY" not in r.text
    assert "zqcanaryvalue" not in r.text
    assert "123456789" not in r.text
    assert "k8s.zqcanary.internal" not in r.text


def test_system_info_copyable_only_for_urls(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("BILLING_SUCCESS_URL", "https://example.com/success")
    resp = client.get("/v1/system-info")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    entries = {e["key"]: e for g in data["groups"] for e in g["settings"]}
    expected = {
        "GATEWAY_PUBLIC_BASE",
        "PHONE_HARNESS_API_BASE",
        "BILLING_SUCCESS_URL",
        "BILLING_CANCEL_URL",
        "BILLING_TOPUP_SUCCESS_URL",
        "BILLING_TOPUP_CANCEL_URL",
    }
    copyable = {k for k, e in entries.items() if e.get("copyable") is True}
    assert copyable == expected
    for key in ("SESSION_TTL_SEC", "PARKED_TTL_SEC", "ADMIN_UI", "COMPUTER_API_TOKEN", "TENANTS_PATH"):
        assert "copyable" not in entries[key], key


def test_system_info_wallet_settings(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    wallet_env = (
        "WALLET_ENABLED",
        "WALLET_RATE_DESKTOP_USD_PER_HOUR",
        "WALLET_RATE_PHONE_USD_PER_HOUR",
        "WALLET_RATE_STORAGE_USD_PER_GB_MONTH",
        "WALLET_LOW_BALANCE_USD",
        "WALLET_MIN_LEASE_RESERVE_USD",
        "WALLET_CHARGE_INTERVAL_SEC",
    )
    for name in wallet_env:
        monkeypatch.delenv(name, raising=False)

    data = client.get("/v1/system-info").json()
    group = next(g for g in data["groups"] if g["id"] == "wallet")
    assert group["label"] == "Prepaid wallet"
    assert [s["key"] for s in group["settings"]] == list(wallet_env)

    settings = _settings(data)
    assert settings["WALLET_ENABLED"]["value"] is False
    assert settings["WALLET_ENABLED"]["default"] is False
    assert settings["WALLET_RATE_DESKTOP_USD_PER_HOUR"]["value"] == 0
    assert settings["WALLET_RATE_DESKTOP_USD_PER_HOUR"]["default"] == 0
    assert settings["WALLET_RATE_PHONE_USD_PER_HOUR"]["value"] == 0
    assert settings["WALLET_RATE_STORAGE_USD_PER_GB_MONTH"]["value"] == 0
    assert settings["WALLET_LOW_BALANCE_USD"]["value"] == 1
    assert settings["WALLET_LOW_BALANCE_USD"]["default"] == 1
    assert settings["WALLET_LOW_BALANCE_USD"]["unit"] == "USD"
    assert settings["WALLET_MIN_LEASE_RESERVE_USD"]["value"] == 0
    assert settings["WALLET_CHARGE_INTERVAL_SEC"]["value"] == 60
    assert settings["WALLET_CHARGE_INTERVAL_SEC"]["default"] == 60
    assert settings["WALLET_CHARGE_INTERVAL_SEC"]["unit"] == "sec"
    for name in wallet_env:
        entry = settings[name]
        assert entry["value_kind"] == "value"
        assert entry["source"] == "default"
        assert entry["restart_required"] is True
        assert "secret" not in entry

    monkeypatch.setenv("WALLET_ENABLED", "true")
    monkeypatch.setenv("WALLET_RATE_DESKTOP_USD_PER_HOUR", "0.05")
    monkeypatch.setenv("WALLET_RATE_PHONE_USD_PER_HOUR", "0.02")
    monkeypatch.setenv("WALLET_RATE_STORAGE_USD_PER_GB_MONTH", "0.10")
    monkeypatch.setenv("WALLET_LOW_BALANCE_USD", "2.50")
    monkeypatch.setenv("WALLET_MIN_LEASE_RESERVE_USD", "5")
    monkeypatch.setenv("WALLET_CHARGE_INTERVAL_SEC", "30")
    settings = _settings(client.get("/v1/system-info").json())
    assert settings["WALLET_ENABLED"]["value"] is True
    assert settings["WALLET_ENABLED"]["source"] == "env"
    assert settings["WALLET_RATE_DESKTOP_USD_PER_HOUR"]["value"] == 0.05
    assert settings["WALLET_RATE_PHONE_USD_PER_HOUR"]["value"] == 0.02
    assert settings["WALLET_RATE_STORAGE_USD_PER_GB_MONTH"]["value"] == 0.1
    assert settings["WALLET_LOW_BALANCE_USD"]["value"] == 2.5
    assert settings["WALLET_MIN_LEASE_RESERVE_USD"]["value"] == 5
    assert settings["WALLET_CHARGE_INTERVAL_SEC"]["value"] == 30
    for name in wallet_env:
        entry = settings[name]
        assert entry["source"] == "env"
        assert entry["restart_required"] is True
    # Defaults stay pinned to the rating module defaults under env overrides.
    assert settings["WALLET_RATE_DESKTOP_USD_PER_HOUR"]["default"] == 0
    assert settings["WALLET_LOW_BALANCE_USD"]["default"] == 1
    assert settings["WALLET_CHARGE_INTERVAL_SEC"]["default"] == 60

    for raw, expected in (("0", False), ("off", False), ("on", True)):
        monkeypatch.setenv("WALLET_ENABLED", raw)
        entry = _settings(client.get("/v1/system-info").json())["WALLET_ENABLED"]
        assert entry["value"] is expected, raw
        assert entry["source"] == "env"

    monkeypatch.setenv("WALLET_CHARGE_INTERVAL_SEC", "0")
    assert (
        _settings(client.get("/v1/system-info").json())["WALLET_CHARGE_INTERVAL_SEC"][
            "value"
        ]
        == 1
    )


def test_system_info_usage_warm_and_concurrency_settings(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    for name in (
        "USAGE_ENABLED",
        "USAGE_DIR",
        "METER_MIN_ACTIVE_SEC",
        "PARKED_FREE_GRACE_SEC",
        "PARKED_RATE_FACTOR",
        "TENANT_DEFAULT_MAX_CONCURRENT_LEASES",
        "DESKTOP_WARM_MIN",
        "PHONE_WARM_MIN",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = _settings(client.get("/v1/system-info").json())
    assert settings["USAGE_ENABLED"]["value"] is False
    assert settings["USAGE_ENABLED"]["default"] is False
    assert settings["USAGE_ENABLED"]["source"] == "default"
    assert settings["USAGE_ENABLED"]["restart_required"] is True
    assert settings["USAGE_DIR"]["value_kind"] == "configured"
    assert settings["USAGE_DIR"]["configured"] is False
    assert settings["USAGE_DIR"]["value"] is None
    assert settings["METER_MIN_ACTIVE_SEC"]["value"] == 30
    assert settings["PARKED_FREE_GRACE_SEC"]["value"] == 300
    assert settings["PARKED_RATE_FACTOR"]["value"] == 0.25
    assert settings["TENANT_DEFAULT_MAX_CONCURRENT_LEASES"]["value"] == 0
    assert settings["DESKTOP_WARM_MIN"]["value"] == 0
    assert settings["PHONE_WARM_MIN"]["value"] == 0
    for key in (
        "METER_MIN_ACTIVE_SEC",
        "PARKED_FREE_GRACE_SEC",
        "PARKED_RATE_FACTOR",
        "TENANT_DEFAULT_MAX_CONCURRENT_LEASES",
    ):
        assert settings[key]["restart_required"] is False
        assert settings[key]["source"] == "default"

    monkeypatch.setenv("USAGE_ENABLED", "1")
    monkeypatch.setenv("USAGE_DIR", "/tmp/zqcanary-usage-dir")
    monkeypatch.setenv("METER_MIN_ACTIVE_SEC", "45")
    monkeypatch.setenv("PARKED_FREE_GRACE_SEC", "120")
    monkeypatch.setenv("PARKED_RATE_FACTOR", "0.5")
    monkeypatch.setenv("TENANT_DEFAULT_MAX_CONCURRENT_LEASES", "4")
    monkeypatch.setenv("DESKTOP_WARM_MIN", "2")
    monkeypatch.setenv("PHONE_WARM_MIN", "1")
    r = client.get("/v1/system-info")
    settings = _settings(r.json())
    assert settings["USAGE_ENABLED"]["value"] is True
    assert settings["USAGE_ENABLED"]["source"] == "env"
    assert settings["USAGE_DIR"]["configured"] is True
    assert settings["USAGE_DIR"]["value"] is None
    assert "zqcanary-usage-dir" not in r.text
    assert settings["METER_MIN_ACTIVE_SEC"]["value"] == 45
    assert settings["PARKED_FREE_GRACE_SEC"]["value"] == 120
    assert settings["PARKED_RATE_FACTOR"]["value"] == 0.5
    assert settings["TENANT_DEFAULT_MAX_CONCURRENT_LEASES"]["value"] == 4
    assert settings["TENANT_DEFAULT_MAX_CONCURRENT_LEASES"]["source"] == "env"
    for key in ("METER_MIN_ACTIVE_SEC", "PARKED_FREE_GRACE_SEC", "PARKED_RATE_FACTOR"):
        assert settings[key]["source"] == "env"

    pool = SessionPool(
        [WorkerSpec(id="desk1", kind="desktop", url="http://w1:8000", vnc_url="http://v1")],
        desktop_warm_min=2,
        phone_warm_min=1,
    )
    monkeypatch.setattr(runtime, "pool", pool)
    settings = _settings(client.get("/v1/system-info").json())
    assert settings["DESKTOP_WARM_MIN"]["value"] == 2
    assert settings["PHONE_WARM_MIN"]["value"] == 1
    assert settings["DESKTOP_WARM_MIN"]["source"] == "env"
    assert settings["PHONE_WARM_MIN"]["source"] == "env"

    pool = SessionPool(
        [WorkerSpec(id="desk1", kind="desktop", url="http://w1:8000", vnc_url="http://v1")],
        desktop_warm_min=5,
        phone_warm_min=6,
    )
    monkeypatch.setattr(runtime, "pool", pool)
    settings = _settings(client.get("/v1/system-info").json())
    assert settings["DESKTOP_WARM_MIN"]["value"] == 5
    assert settings["PHONE_WARM_MIN"]["value"] == 6
