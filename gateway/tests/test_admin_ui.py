"""HTTP tests for the embedded admin UI shell + assets (/admin)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

_GATEWAY_DIR = Path(__file__).resolve().parent.parent
os.environ.setdefault("WORKER_INVENTORY_PATH", str(_GATEWAY_DIR / "workers.json"))
os.environ.setdefault("REQUIRE_WORKER_INVENTORY", "1")
os.environ.setdefault("COMPUTER_API_TOKEN", "")
os.environ.setdefault(
    "RECORDING_DIR", str(_GATEWAY_DIR / ".pytest_recordings_admin_ui")
)
os.environ.setdefault(
    "WORKSPACE_DIR", str(_GATEWAY_DIR / ".pytest_workspaces_admin_ui")
)

from fastapi.testclient import TestClient  # noqa: E402

import app as app_mod  # noqa: E402

ADMIN_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ADMIN_UI", raising=False)
    monkeypatch.setattr(app_mod, "API_TOKEN", "")
    with TestClient(app_mod.app) as c:
        yield c


def _assert_admin_headers(resp):
    csp = resp.headers["content-security-policy"]
    assert csp == ADMIN_CSP
    assert "media-src 'self' blob:" in csp
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("path", ["/admin", "/admin/"])
def test_admin_shell_served_with_security_headers(client: TestClient, path: str):
    r = client.get(path)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/html")
    _assert_admin_headers(r)
    assert "<title>Apron Admin</title>" in r.text
    assert "/admin/app.js" in r.text
    assert "/admin/styles.css" in r.text


@pytest.mark.parametrize(
    ("path", "content_type", "marker"),
    [
        (
            "/admin/app.js",
            "application/javascript",
            "gateway dashboard with guarded actions",
        ),
        ("/admin/styles.css", "text/css", "prefers-color-scheme"),
    ],
)
def test_admin_assets_served_with_security_headers(
    client: TestClient, path: str, content_type: str, marker: str
):
    r = client.get(path)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith(content_type)
    _assert_admin_headers(r)
    assert marker in r.text


@pytest.mark.parametrize(
    "path",
    [
        "/admin/..%2f..%2fetc/passwd",
        "/admin/%2e%2e/%2e%2e/etc/passwd",
        "/admin/..%2fapp.js",
        "/admin/..%5c..%5cetc%5cpasswd",
        "/admin/%2e%2e%2fapp.js",
        "/admin/app.js/../../etc/passwd",
        "/admin/app.js/..%2f..%2fetc%2fpasswd",
        "/admin/subdir/app.js",
        "/admin/nope.js",
        "/admin/app.js/",
    ],
)
def test_admin_rejects_traversal_and_unknown_assets(client: TestClient, path: str):
    r = client.get(path)
    assert r.status_code == 404, (path, r.status_code, r.text)


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "off", "Off"])
def test_admin_ui_disabled_returns_404(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, value: str
):
    monkeypatch.setenv("ADMIN_UI", value)
    for path in ("/admin", "/admin/", "/admin/app.js", "/admin/styles.css"):
        r = client.get(path)
        assert r.status_code == 404, (path, r.status_code, r.text)


def test_admin_shell_contains_no_secrets_or_inventory_data(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    secret = "ops-secret-token-xyz"
    monkeypatch.setattr(app_mod, "API_TOKEN", secret)
    r = client.get("/admin")
    assert r.status_code == 200
    html = r.text
    assert secret not in html
    js = client.get("/admin/app.js")
    assert js.status_code == 200
    assert secret not in js.text
    for needle in (
        "worker-1",
        "worker-2",
        "cwa_",
        "tenants.json",
        "TENANTS_PATH",
        "WORKER_INVENTORY",
        "/etc/computer/",
    ):
        assert needle not in html, needle
        assert needle not in js.text, needle


def test_admin_shell_is_dom_only_and_csp_safe(client: TestClient):
    html = client.get("/admin").text
    js = client.get("/admin/app.js").text
    css = client.get("/admin/styles.css").text

    # Modal host for guarded actions is present, and the shell has no inline
    # scripts/styles or inline event handlers (CSP script-src/style-src 'self').
    assert 'id="modal"' in html
    assert "<dialog" in html
    for text in (html, js, css):
        assert "style=" not in text
        assert "javascript:" not in text.lower()
        assert "http://" not in text
        assert "https://" not in text
    assert "onclick=" not in html.lower()
    assert "onload=" not in html.lower()
    assert "onsubmit=" not in html.lower()
    assert "url(" not in css
    assert "@import" not in css

    # No HTML-string sinks / unsafe globals / console logging in the UI JS.
    for needle in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "localStorage",
        "console.log",
        "console.debug",
        "console.info",
        "console.warn",
        "console.error",
    ):
        assert needle not in js, needle
    assert "textContent" in js


def test_admin_app_js_declares_action_requests(client: TestClient):
    js = client.get("/admin/app.js").text
    for needle in (
        "/v1/workspaces/${encodeURIComponent(workspaceId)}/fork",
        "sendJson(\"/v1/workspaces\"",
        "Create workspace",
        "openCreateWorkspaceModal",
        "method: \"DELETE\"",
        "/v1/sessions/${encodeURIComponent(sessionId)}/recycle",
        "/v1/sessions/${encodeURIComponent(sessionId)}/watch-control",
        "body: {}",
        "body: { enabled: true, ttl_sec: ttlSec }",
        "body: { enabled: false }",
        "control_code",
        "disableBtn.disabled = true",
        "delete-confirm-id",
    ):
        assert needle in js, needle
    # Confirm gates: delete compares the typed input to the workspace id and
    # destructive actions default focus to Cancel.
    assert 'confirmInput.value.trim() !== workspaceId' in js
    assert "shown once" in js.lower()


def test_admin_js_contains_no_storage_of_control_code(client: TestClient):
    js = client.get("/admin/app.js").text
    assert "sessionStorage" in js
    # Only the token key is stored; the one-time control code is never stored.
    assert "apron.admin.token" in js
    for forbidden in (
        "setItem(\"apron.admin.code",
        "setItem(\"control",
        "localStorage",
        "location.hash = code",
    ):
        assert forbidden not in js
    # Copy code is clipboard-only; code lives in a DOM node cleared on close.
    assert "codeEl.textContent = \"\"" in js


def test_admin_redesign_shell_markers(client: TestClient):
    html = client.get("/admin").text
    css = client.get("/admin/styles.css").text
    js = client.get("/admin/app.js").text

    # Sidebar app shell with hash routes, docs links, origin + token block.
    assert 'id="app-shell"' in html
    assert 'class="sidebar"' in html
    for route in ("#/overview", "#/seats", "#/workspaces", "#/recordings", "#/system"):
        assert f'href="{route}"' in html, route
    assert 'data-nav="system"' in html
    assert 'href="#/system" data-nav="system">System<' in html
    assert 'href="/docs"' in html
    assert 'href="/openapi.json"' in html
    assert "This origin" in html
    assert "Token active" in html
    assert "Sign out" in html
    assert "Sign in to Apron Admin" in html

    # Computer Blue tokens, dark mode, and the narrow-width responsive rules.
    assert "prefers-color-scheme: dark" in css
    assert 'data-theme="dark"' in css
    assert 'id="theme-toggle"' in html
    assert "oklch(" in css
    assert "max-width: 900px" in css

    # Redesigned labels and states kept in the vanilla JS.
    for label in (
        "Arm watch-control",
        "Disable watch-control",
        "Recycle session",
        "Probe phone devices",
        "Fork workspace",
        "Delete workspace",
        "This origin",
        "Gateway healthy (global)",
        "Ready (global)",
        "Visible seats",
        "No workspaces yet — create one via ",
        "apron_workspace_create",
        "id matches",
        "System & settings",
        "system: \"System\"",
        "case \"system\":",
        "renderSystem",
        "system-filter",
        "Filter settings…",
        "No settings match.",
        "System settings require an ops token.",
        "Restart required",
        "/v1/system-info",
    ):
        assert label in js, label

    # System tab layout markers (API-driven; no hardcoded setting keys/values).
    for marker in (
        ".system-layout",
        ".system-index",
        ".system-toolbar",
        ".system-group",
        ".system-chevron",
        ".system-row",
        ".system-value",
        ".system-notes-list",
    ):
        assert marker in css, marker


def test_admin_routes_do_not_shadow_existing_endpoints(client: TestClient):
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["service"] == "computer-gateway"

    workspaces = client.get("/v1/workspaces")
    assert workspaces.status_code == 200
    assert "workspaces" in workspaces.json()

    spec = client.get("/openapi.json")
    assert spec.status_code == 200
    assert not any(p.startswith("/admin") for p in spec.json()["paths"])

    docs = client.get("/docs")
    assert docs.status_code == 200
