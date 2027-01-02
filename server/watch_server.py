"""Custom Watch server on :6080 (token-auth noVNC + overlay + WS proxy).

Replaces the stock ``websockify --web /usr/share/novnc 6080 localhost:5900``
invocation with a small server built on websockify's ``LibProxyServer`` /
``ProxyRequestHandler``:

- ``GET /watch.html`` (and ``/vnc.html``, ``/``) serves the overlay wrapper
  rendered for the presented ``?token=`` (live wrapper or friendly ended page).
- ``GET /session/watch/status?token=...`` returns the token-scoped status.
- ``POST /session/watch/control`` activates (one-time code) or releases control.
- WebSocket upgrades validate ``?token=`` and proxy bytes to ``127.0.0.1:5900``.
- Static noVNC assets under ``/usr/share/novnc`` stay served as before.
- A background reaper drops active WS connections on token revoke/rotate/expiry
  and auto-reverts x11vnc to view-only when control TTL elapses.

HTTP routing (``route_get`` / ``route_post``) and ``watch_state`` have no
websockify dependency so they are unit-testable off-image. websockify is
imported lazily in ``build_server`` / ``main``.
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import re
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

import watch_state

logger = logging.getLogger("apron.watch")

WATCH_HTML_PATH = Path(__file__).resolve().parent / "watch.html"
DEFAULT_NOVNC_WEB_ROOT = "/usr/share/novnc"
DEFAULT_LISTEN_HOST = "0.0.0.0"
DEFAULT_LISTEN_PORT = 6080
DEFAULT_TARGET_HOST = "127.0.0.1"
DEFAULT_TARGET_PORT = 5900
DEFAULT_POLL_INTERVAL_SEC = 0.2
MAX_POST_BYTES = 8192
ENDED_MESSAGE = "Lease ended — this watch link expired. Ask for a new watch link."
WATCH_STATE_PLACEHOLDER = "__WATCH_STATE__"

_TOKEN_QUERY_RE = re.compile(r"(?i)(token=)[^&\s'\"#]+")
_BASE_HEADERS = {
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


@dataclass
class HttpResponse:
    status: int
    body: bytes = b""
    content_type: str = "application/json"
    headers: dict[str, str] = field(default_factory=dict)


def default_web_root() -> Path:
    return Path(os.environ.get("NOVNC_WEB_ROOT") or DEFAULT_NOVNC_WEB_ROOT)


def redact_tokens(text: str) -> str:
    """Strip token query values before anything reaches a log line."""
    return _TOKEN_QUERY_RE.sub(r"\1REDACTED", str(text))


def _json_response(
    status: int,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> HttpResponse:
    merged = {**_BASE_HEADERS, "Cache-Control": "no-store"}
    if headers:
        merged.update(headers)
    return HttpResponse(
        status=status,
        body=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        content_type="application/json",
        headers=merged,
    )


def _html_response(status: int, html: str) -> HttpResponse:
    return HttpResponse(
        status=status,
        body=html.encode("utf-8"),
        content_type="text/html; charset=utf-8",
        headers={**_BASE_HEADERS, "Cache-Control": "no-store"},
    )


def query_token(raw_path: str) -> str | None:
    query = parse_qs(urlparse(raw_path).query, keep_blank_values=True)
    values = query.get("token")
    if not values:
        return None
    token = values[0]
    return token if token else None


def render_watch_html(state: str) -> str:
    """Render server/watch.html for ``live`` or ``ended`` initial state."""
    try:
        template = WATCH_HTML_PATH.read_text(encoding="utf-8")
    except OSError:
        logger.error("watch.html missing at %s", WATCH_HTML_PATH)
        return (
            "<!doctype html><html><body><p>"
            + ENDED_MESSAGE
            + "</p></body></html>"
        )
    normalized = "live" if state == "live" else "ended"
    return template.replace(WATCH_STATE_PLACEHOLDER, normalized)


def _static_response(web_root: Path, rel_path: str) -> HttpResponse:
    if not rel_path or "\x00" in rel_path:
        return _text_response(404, "Not found")
    rel = Path(rel_path)
    if rel.is_absolute() or any(part in ("..", "") for part in rel.parts):
        return _text_response(404, "Not found")
    try:
        root = web_root.resolve()
        candidate = (root / rel).resolve()
    except OSError:
        return _text_response(404, "Not found")
    if candidate == root or root not in candidate.parents or not candidate.is_file():
        return _text_response(404, "Not found")
    try:
        data = candidate.read_bytes()
    except OSError:
        return _text_response(404, "Not found")
    ctype = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
    if ctype.startswith("text/") or ctype in (
        "application/javascript",
        "application/json",
        "image/svg+xml",
    ):
        ctype = f"{ctype}; charset=utf-8"
    return HttpResponse(
        status=200,
        body=data,
        content_type=ctype,
        headers={**_BASE_HEADERS, "Cache-Control": "no-cache"},
    )


def _text_response(status: int, message: str) -> HttpResponse:
    return HttpResponse(
        status=status,
        body=(message + "\n").encode("utf-8"),
        content_type="text/plain; charset=utf-8",
        headers={**_BASE_HEADERS, "Cache-Control": "no-store"},
    )


def route_get(
    raw_path: str,
    *,
    web_root: Path | str | None = None,
    now: Any = None,
) -> HttpResponse:
    """Handle one non-WS GET path. Pure HTTP logic (no websockify)."""
    parsed = urlparse(raw_path)
    path = unquote(parsed.path or "/")
    token = query_token(raw_path)

    if path == "/session/watch/status":
        payload = watch_state.watch_status(token, now=now)
        return _json_response(200, payload)

    if path in ("/watch.html", "/vnc.html"):
        live = watch_state.validate_token(token, now)
        return _html_response(200, render_watch_html("live" if live else "ended"))

    if path in ("/", "/index.html"):
        location = "/watch.html"
        if parsed.query:
            location = f"{location}?{parsed.query}"
        return HttpResponse(
            status=302,
            body=b"",
            content_type="text/plain; charset=utf-8",
            headers={**_BASE_HEADERS, "Location": location, "Cache-Control": "no-store"},
        )

    if path == "/session/watch/control":
        return _json_response(
            405, {"ok": False, "error": "method_not_allowed"}
        )

    root = Path(web_root) if web_root is not None else default_web_root()
    return _static_response(root, path.lstrip("/"))


def route_post(
    raw_path: str,
    body: bytes,
    *,
    now: Any = None,
    sync: Callable[..., Any] | None = None,
) -> HttpResponse:
    """Handle POST /session/watch/control {token, code|release}."""
    parsed = urlparse(raw_path)
    path = unquote(parsed.path or "/")
    if path != "/session/watch/control":
        return _json_response(404, {"ok": False, "error": "not_found"})
    if len(body) > MAX_POST_BYTES:
        return _json_response(413, {"ok": False, "error": "payload_too_large"})
    try:
        data = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError):
        return _json_response(400, {"ok": False, "error": "invalid_json"})
    if not isinstance(data, dict):
        return _json_response(400, {"ok": False, "error": "invalid_json"})

    token = data.get("token")
    if not isinstance(token, str) or not token:
        token = None
    sync_fn = sync or watch_state.sync_x11vnc

    release = data.get("release") is True or data.get("action") == "release"
    if release:
        result = watch_state.release_control(token, now=now)
        if result.get("ok"):
            try:
                sync_fn(now=now)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("x11vnc sync after release failed: %s", exc)
        payload = {k: v for k, v in result.items() if k != "status"}
        return _json_response(int(result.get("status", 200)), payload)

    code = data.get("code")
    if not isinstance(code, str) or not code.strip():
        return _json_response(400, {"ok": False, "error": "code_required"})

    result = watch_state.activate_control(token, code, now=now)
    if result.get("ok"):
        try:
            sync_fn(now=now)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("x11vnc sync after activation failed: %s", exc)
    payload = {k: v for k, v in result.items() if k != "status"}
    return _json_response(int(result.get("status", 200)), payload)


# --- websockify adapter (lazy import) ---------------------------------------


def build_request_handler(proxy_request_handler_cls: type) -> type:
    """Build the WatchRequestHandler subclass around websockify's handler."""

    class WatchRequestHandler(proxy_request_handler_cls):
        def _web_root(self) -> Path:
            root = getattr(self.server, "watch_web_root", None)
            return Path(root) if root else default_web_root()

        def _send(self, resp: HttpResponse, *, head_only: bool = False) -> None:
            self.send_response(resp.status)
            for key, value in resp.headers.items():
                self.send_header(key, value)
            self.send_header("Content-Type", resp.content_type)
            self.send_header("Content-Length", str(len(resp.body)))
            self.end_headers()
            if not head_only and resp.body:
                try:
                    self.wfile.write(resp.body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def do_GET(self):
            resp = route_get(self.path, web_root=self._web_root())
            self._send(resp)

        def do_HEAD(self):
            resp = route_get(self.path, web_root=self._web_root())
            self._send(resp, head_only=True)

        def do_POST(self):
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len is not None else 0
            except ValueError:
                length = -1
            if length < 0 or length > MAX_POST_BYTES:
                status = 413 if length > MAX_POST_BYTES else 400
                self._send(
                    _json_response(
                        status, {"ok": False, "error": "invalid_content_length"}
                    )
                )
                self.close_connection = True
                return
            body = self.rfile.read(length) if length else b""
            resp = route_post(self.path, body)
            self._send(resp)

        def handle_upgrade(self):
            token = query_token(self.path)
            if not watch_state.validate_token(token):
                self._send(
                    _json_response(
                        403,
                        {"ok": False, "error": "watch_ended", "state": "ended"},
                    )
                )
                self.close_connection = True
                return
            self._watch_token = token or ""
            super().handle_upgrade()

        def handle_websocket(self):
            try:
                super().handle_websocket()
            except Exception as exc:
                logger.warning("watch websocket closed: %s", redact_tokens(str(exc)))

        def new_websocket_client(self):
            tracker = getattr(self.server, "watch_tracker", None)
            conn = None
            if tracker is not None:
                conn = tracker.add(self._watch_token, self._close_watch_socket)
            try:
                super().new_websocket_client()
            except Exception as exc:
                logger.warning("watch proxy ended: %s", redact_tokens(str(exc)))
            finally:
                if tracker is not None and conn is not None:
                    tracker.discard(conn)

        def _close_watch_socket(self) -> None:
            req = getattr(self, "request", None)
            if req is None:
                return
            try:
                req.close(1000, "watch ended")
                return
            except Exception:
                pass
            try:
                sock = getattr(req, "socket", None)
                if sock is not None:
                    sock.close()
            except Exception:
                pass

        def log_message(self, fmt, *args):
            # Never write ?token=... into worker logs.
            redacted = [redact_tokens(str(arg)) for arg in args]
            try:
                super().log_message(fmt, *redacted)
            except Exception:
                pass

    return WatchRequestHandler


def _import_websockify() -> tuple[type, type]:
    """Import websockify's threaded server + proxy handler (lazy).

    In the worker image websockify comes from apt's python3-websockify
    (/usr/lib/python3/dist-packages); the fallback path keeps the venv import
    working even if the venv was created without --system-site-packages.
    """
    try:
        from websockify.websocketproxy import (  # type: ignore[reportMissingImports]
            LibProxyServer,
            ProxyRequestHandler,
        )

        return LibProxyServer, ProxyRequestHandler
    except ImportError:
        dist = "/usr/lib/python3/dist-packages"
        if os.path.isdir(dist) and dist not in sys.path:
            sys.path.append(dist)
            from websockify.websocketproxy import (  # type: ignore[reportMissingImports]
                LibProxyServer,
                ProxyRequestHandler,
            )

            return LibProxyServer, ProxyRequestHandler
        raise


def build_server(
    *,
    listen_host: str = DEFAULT_LISTEN_HOST,
    listen_port: int = DEFAULT_LISTEN_PORT,
    target_host: str = DEFAULT_TARGET_HOST,
    target_port: int = DEFAULT_TARGET_PORT,
    web_root: Path | str | None = None,
    tracker: watch_state.ConnectionTracker | None = None,
    verbose: bool = False,
) -> Any:
    """Create the threaded websockify-backed server (requires websockify)."""
    LibProxyServer, ProxyRequestHandler = _import_websockify()

    root = Path(web_root) if web_root is not None else default_web_root()
    handler_cls = build_request_handler(ProxyRequestHandler)

    class WatchServer(LibProxyServer):
        daemon_threads = True
        allow_reuse_address = True

    server = WatchServer(
        RequestHandlerClass=handler_cls,
        listen_host=listen_host,
        listen_port=int(listen_port),
        target_host=target_host,
        target_port=int(target_port),
        web=str(root),
        verbose=verbose,
    )
    server.watch_tracker = (
        tracker if tracker is not None else watch_state.ConnectionTracker()
    )
    server.watch_web_root = str(root)
    # websockify 0.13's ProxyRequestHandler reads this from the server; the
    # stock LibProxyServer does not initialize it.
    if not hasattr(server, "unix_listen"):
        server.unix_listen = None
    return server


def reaper_loop(
    stop_event: threading.Event,
    tracker: watch_state.ConnectionTracker,
    interval: float = DEFAULT_POLL_INTERVAL_SEC,
) -> None:
    """Drop connections for dead tokens + auto-revert expired control."""
    while not stop_event.is_set():
        try:
            reaped = watch_state.reap_expired()
            if reaped.get("control_expired") or reaped.get("token_expired"):
                watch_state.sync_x11vnc()
            tracker.close_invalid()
        except Exception as exc:  # pragma: no cover - defensive in daemon thread
            logger.warning("watch reaper error: %s", exc)
        if stop_event.wait(max(0.01, interval)):
            break


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Apron Watch server (:6080)")
    parser.add_argument(
        "--listen-host",
        default=os.environ.get("WATCH_LISTEN_HOST") or DEFAULT_LISTEN_HOST,
    )
    parser.add_argument(
        "--listen-port",
        type=int,
        default=_env_int("WATCH_LISTEN_PORT", DEFAULT_LISTEN_PORT),
    )
    parser.add_argument(
        "--target-host",
        default=os.environ.get("VNC_TARGET_HOST") or DEFAULT_TARGET_HOST,
    )
    parser.add_argument(
        "--target-port",
        type=int,
        default=_env_int("VNC_TARGET_PORT", DEFAULT_TARGET_PORT),
    )
    parser.add_argument(
        "--web-root",
        default=os.environ.get("NOVNC_WEB_ROOT") or DEFAULT_NOVNC_WEB_ROOT,
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=_env_float("WATCH_POLL_INTERVAL_SEC", DEFAULT_POLL_INTERVAL_SEC),
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="watch_server: %(levelname)s %(message)s",
    )
    web_root = Path(args.web_root)
    if not web_root.is_dir():
        logger.warning("noVNC web root missing: %s", web_root)
    tracker = watch_state.ConnectionTracker()
    try:
        server = build_server(
            listen_host=args.listen_host,
            listen_port=args.listen_port,
            target_host=args.target_host,
            target_port=args.target_port,
            web_root=web_root,
            tracker=tracker,
            verbose=args.verbose,
        )
    except ImportError as exc:
        logger.error(
            "websockify is required for the Watch server (apt install websockify): %s",
            exc,
        )
        return 1

    stop_event = threading.Event()
    reaper = threading.Thread(
        target=reaper_loop,
        args=(stop_event, tracker, args.poll_interval),
        name="watch-reaper",
        daemon=True,
    )
    reaper.start()
    logger.info(
        "listening on %s:%s → %s:%s (web=%s viewonly_default=%s)",
        args.listen_host,
        args.listen_port,
        args.target_host,
        args.target_port,
        web_root,
        watch_state.viewonly_default(),
    )
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        try:
            server.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
