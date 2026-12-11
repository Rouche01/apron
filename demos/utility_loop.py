#!/usr/bin/env python3
"""Demo agent loop: desktop lease + screenshot + seat utility (Kimoyo).

Shows how a host binds Apron computer tools *and* the opt-in utility toolbox
without putting an LLM in the gateway. Decisions are scripted (deterministic
“agent”); swap `decide()` for a model later.

Stronger evidence (this script fails closed):
  - lease with record=true
  - assert kebab-case output
  - GET /v1/recordings/{id} must include screenshot + utility events
  - workspace export → recycle → import restores a non-seed marker file
  - quota refuse (413) when SEAT_WORK_MAX_BYTES is small enough to dogfood,
    or when DEMO_QUOTA_FILL=1 and docker compose can overflow the hot dir

Usage (repo root, stack up, UTILITY_TOOLS=1 on workers):

  python3 demos/utility_loop.py
  GW=http://localhost:9000 COMPUTER_API_TOKEN=dev-token python3 demos/utility_loop.py

Fast quota dogfood (optional rebuild):

  SEAT_WORK_MAX_BYTES=8192 WORKSPACE_MAX_BYTES=1048576 docker compose up --build -d
  python3 demos/utility_loop.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_KEBAB = "hello-apron-utility"
JOB_ID = "utility-demo"
MARKER = "resized.png"
MARKER_WIDTH = 32
# Dogfood 413 without writing hundreds of MiB unless DEMO_QUOTA_FILL=1.
_QUOTA_DOGFOOD_MAX = 1_048_576  # 1 MiB


def _load_dotenv_token() -> str | None:
    env_path = ROOT / ".env"
    if not env_path.is_file():
        return None
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        if key.strip() != "COMPUTER_API_TOKEN":
            continue
        return val.strip().strip("'").strip('"')
    return None


GW = os.environ.get("GW") or os.environ.get("GATEWAY_PUBLIC_BASE") or "http://localhost:9000"
TOKEN = os.environ.get("COMPUTER_API_TOKEN") or _load_dotenv_token() or "dev-token"


class GatewayError(Exception):
    def __init__(self, method: str, path: str, status: int, detail: str) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.detail = detail
        super().__init__(f"{method} {path} → HTTP {status}: {detail}")


class Gateway:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        expect_error: int | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base}{path}"
        data = None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read().decode()
                if expect_error is not None:
                    fail(f"expected HTTP {expect_error} for {method} {path}, got {resp.status}")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode()
            if expect_error is not None and e.code == expect_error:
                try:
                    parsed = json.loads(detail) if detail else {}
                except json.JSONDecodeError:
                    parsed = {"detail": detail}
                if not isinstance(parsed, dict):
                    parsed = {"detail": parsed}
                parsed["_http_status"] = e.code
                return parsed
            raise GatewayError(method, path, e.code, detail) from e
        except urllib.error.URLError as e:
            raise SystemExit(
                f"Cannot reach gateway at {self.base} ({e.reason}). "
                "Is `docker compose up` running?"
            ) from e


def log(label: str, **kwargs: Any) -> None:
    extra = " ".join(f"{k}={v!r}" for k, v in kwargs.items())
    print(f"→ {label}" + (f"  {extra}" if extra else ""))


def fail(msg: str) -> None:
    raise SystemExit(f"FAIL: {msg}")


def decide(step: int, ctx: dict[str, Any]) -> dict[str, Any]:
    """Scripted policy — stand-in for an LLM tool-calling loop."""
    if step == 0:
        return {
            "tool": "lease",
            "args": {"agent_id": "utility-demo", "job_id": JOB_ID, "record": True},
        }
    if step == 1:
        return {"tool": "screenshot", "args": {}}
    if step == 2:
        return {"tool": "utility", "args": {"op": "search", "query": "case convert"}}
    if step == 3:
        return {
            "tool": "utility",
            "args": {"op": "describe", "tool": "kebab-case"},
        }
    if step == 4:
        return {
            "tool": "utility",
            "args": {
                "op": "run",
                "tool": "kebab-case",
                "argv": ["Hello Apron Utility"],
            },
        }
    if step == 5:
        return {
            "tool": "utility",
            "args": {
                "op": "run",
                "tool": "image-resize",
                "args": {
                    "input": "seeded.png",
                    "width": MARKER_WIDTH,
                    "output": MARKER,
                    "overwrite": True,
                },
            },
        }
    if step == 6:
        return {"tool": "export", "args": {"label": "utility-demo-ws"}}
    if step == 7:
        return {"tool": "recycle", "args": {}}
    if step == 8:
        return {
            "tool": "lease",
            "args": {"agent_id": "utility-demo-import", "job_id": JOB_ID, "record": False},
        }
    if step == 9:
        return {
            "tool": "import",
            "args": {"workspace_id": ctx.get("workspace_id"), "replace": True},
        }
    return {"tool": "done", "args": {}}


def run_tool(gw: Gateway, sid: str | None, decision: dict[str, Any]) -> tuple[str | None, Any]:
    tool = decision["tool"]
    args = decision.get("args") or {}

    if tool == "lease":
        lease = gw.request(
            "POST",
            "/v1/sessions",
            {
                "agent_id": args.get("agent_id", "utility-demo"),
                "job_id": args.get("job_id", JOB_ID),
                "kind": "desktop",
                "ttl_sec": 600,
                "record": bool(args.get("record", True)),
            },
        )
        if args.get("record", True) and not lease.get("recording"):
            fail(f"expected lease.recording=true, got {lease.get('recording')!r}")
        return lease["session_id"], lease

    if not sid:
        raise SystemExit(f"tool {tool!r} needs an active session")

    if tool == "screenshot":
        shot = gw.request("GET", f"/v1/sessions/{sid}/screenshot")
        n = len(shot.get("image") or "")
        if n < 100:
            fail(f"screenshot image too small ({n})")
        return sid, {"image_b64_len": n}

    if tool == "utility":
        body = {k: v for k, v in args.items() if v is not None}
        return sid, gw.request("POST", f"/v1/sessions/{sid}/utility", body)

    if tool == "export":
        return sid, gw.request(
            "POST",
            f"/v1/sessions/{sid}/workspace/export",
            {"label": args.get("label") or "utility-demo-ws"},
        )

    if tool == "import":
        wid = args.get("workspace_id")
        if not wid:
            fail("import needs workspace_id from prior export")
        return sid, gw.request(
            "POST",
            f"/v1/sessions/{sid}/workspace/import",
            {"workspace_id": wid, "replace": bool(args.get("replace", True))},
        )

    if tool == "recycle":
        return None, gw.request("DELETE", f"/v1/sessions/{sid}?recycle=true")

    if tool == "done":
        return sid, None

    raise SystemExit(f"unknown tool: {tool}")


def _kebab_text(result: dict[str, Any]) -> str:
    """Pull kebab-case output from kimoyo JSON or stdout."""
    parsed = result.get("result")
    if isinstance(parsed, dict):
        for key in ("text", "output", "result", "value"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    stdout = (result.get("stdout") or "").strip()
    if stdout:
        try:
            obj = json.loads(stdout)
            if isinstance(obj, dict):
                for key in ("text", "output", "result", "value"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
            if isinstance(obj, str):
                return obj.strip()
        except json.JSONDecodeError:
            # plain text line before "done in …"
            first = stdout.splitlines()[0].strip()
            if first and not first.startswith("{"):
                return first
    return stdout


def assert_kebab_run(result: dict[str, Any]) -> str:
    if not result.get("ok"):
        fail(f"utility run not ok: {result!r}")
    text = _kebab_text(result)
    normalized = text.strip().lower().replace("_", "-")
    if EXPECTED_KEBAB not in normalized:
        fail(f"expected kebab output {EXPECTED_KEBAB!r}, got {text!r}")
    return text


def assert_resize_run(result: dict[str, Any]) -> None:
    if not result.get("ok"):
        fail(f"image-resize not ok: {result!r}")
    files = result.get("files") or []
    if MARKER not in files:
        fail(f"expected files to include {MARKER!r}, got {files!r}")


def assert_recording(gw: Gateway, session_id: str) -> dict[str, Any]:
    """Journal must survive recycle and include screenshot + utility events."""
    listed = gw.request("GET", f"/v1/recordings?job_id={JOB_ID}&limit=50")
    rows = listed.get("recordings") or []
    if not any(r.get("session_id") == session_id for r in rows):
        fail(f"session {session_id} missing from GET /v1/recordings?job_id={JOB_ID}")

    manifest = gw.request("GET", f"/v1/recordings/{session_id}")
    events = manifest.get("events") or []
    kinds = [e.get("kind") for e in events if isinstance(e, dict)]
    if "screenshot" not in kinds:
        fail(f"recording missing screenshot event; kinds={kinds}")
    utility_events = [e for e in events if e.get("kind") == "utility"]
    if len(utility_events) < 3:
        fail(
            f"expected ≥3 utility journal events (search/describe/run), "
            f"got {len(utility_events)}; kinds={kinds}"
        )
    ops = []
    for e in utility_events:
        body = e.get("body") if isinstance(e.get("body"), dict) else {}
        ops.append(body.get("op"))
    for need in ("search", "describe", "run"):
        if need not in ops:
            fail(f"recording utility events missing op={need!r}; ops={ops}")
    return {
        "session_id": session_id,
        "event_count": len(events),
        "kinds": kinds,
        "utility_ops": ops,
        "meta": manifest.get("meta"),
    }


def assert_workspace_export(result: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not result.get("ok"):
        fail(f"workspace export not ok: {result!r}")
    ws = result.get("workspace") if isinstance(result.get("workspace"), dict) else {}
    wid = ws.get("id")
    if not isinstance(wid, str) or not wid:
        fail(f"export missing workspace.id: {result!r}")
    arts = ws.get("artifacts") or []
    paths = {a.get("path") for a in arts if isinstance(a, dict)}
    if MARKER not in paths:
        fail(f"exported workspace missing {MARKER!r}; paths={sorted(paths)}")
    seat = result.get("seat_work") if isinstance(result.get("seat_work"), dict) else {}
    return wid, seat


def assert_workspace_import(gw: Gateway, sid: str, wid: str, result: dict[str, Any]) -> None:
    if not result.get("ok"):
        fail(f"workspace import not ok: {result!r}")
    meta = gw.request("GET", f"/v1/workspaces/{wid}")
    paths = {
        a.get("path")
        for a in (meta.get("artifacts") or [])
        if isinstance(a, dict)
    }
    if MARKER not in paths:
        fail(f"workspace {wid} missing {MARKER!r} after import; paths={sorted(paths)}")

    # Hot seat: re-export must still carry the non-seed marker (seed alone is not enough).
    again = gw.request(
        "POST",
        f"/v1/sessions/{sid}/workspace/export",
        {"label": "utility-demo-ws-verify"},
    )
    verify_id, _ = assert_workspace_export(again)
    # Artifact GET is raw PNG (not JSON).
    url = f"{gw.base}/v1/workspaces/{verify_id}/artifacts/{MARKER}"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {gw.token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        blob = resp.read()
    if len(blob) < 20:
        fail(f"imported marker too small ({len(blob)} bytes)")
    try:
        gw.request("DELETE", f"/v1/workspaces/{verify_id}")
    except GatewayError:
        pass
    log("workspace", check="import restored marker", bytes=len(blob), verify_ws=verify_id)


def _seat_to_compose_service(seat_id: str | None) -> str | None:
    if not seat_id:
        return None
    mapping = {
        "desk1": "worker-1",
        "desk2": "worker-2",
        "worker-1": "worker-1",
        "worker-2": "worker-2",
    }
    return mapping.get(seat_id)


def assert_quota_refuse(
    gw: Gateway,
    sid: str,
    *,
    seat_id: str | None,
    seat_work: dict[str, Any],
) -> dict[str, Any] | None:
    """Fail closed on utility when hot dir is over SEAT_WORK_MAX_BYTES."""
    max_bytes = int(seat_work.get("max_bytes") or 0)
    used = int(seat_work.get("used_bytes") or 0)
    force = (os.environ.get("DEMO_QUOTA_FILL") or "").strip() in ("1", "true", "yes")
    if max_bytes <= 0:
        print("skip quota refuse (seat_work.max_bytes missing from export)")
        return None
    if max_bytes > _QUOTA_DOGFOOD_MAX and not force:
        print(
            f"skip quota refuse (SEAT_WORK_MAX_BYTES={max_bytes} > {_QUOTA_DOGFOOD_MAX}; "
            "set SEAT_WORK_MAX_BYTES=8192 for fast dogfood, or DEMO_QUOTA_FILL=1)"
        )
        return None

    service = _seat_to_compose_service(seat_id)
    if not service or not shutil.which("docker"):
        print("skip quota refuse (docker / seat mapping unavailable)")
        return None

    need = max_bytes - used + 1
    if need < 1:
        need = 1
    # Cap force-fill so a mistaken DEMO_QUOTA_FILL against 256MiB still finishes.
    if force and need > 8_388_608:
        need = 8_388_608
        # Still may not exceed 256MiB — only valid when max is already low or near-full.
        if used + need <= max_bytes:
            print(
                f"skip quota refuse (need >8MiB fill to exceed max={max_bytes}; "
                "lower SEAT_WORK_MAX_BYTES)"
            )
            return None

    log("quota", fill_bytes=need, max_bytes=max_bytes, used=used, service=service)
    script = (
        f"python3 -c \"from pathlib import Path; "
        f"p=Path('/home/agent/work')/'quota-overflow.bin'; "
        f"p.write_bytes(b'x'*{need})\""
    )
    try:
        subprocess.run(
            ["docker", "compose", "exec", "-T", service, "sh", "-c", script],
            cwd=str(ROOT),
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
        print(f"skip quota refuse (compose exec failed: {e})")
        return None

    detail = gw.request(
        "POST",
        f"/v1/sessions/{sid}/utility",
        {"op": "run", "tool": "kebab-case", "argv": ["overflow"]},
        expect_error=413,
    )
    err = detail.get("detail") if isinstance(detail.get("detail"), dict) else detail
    if isinstance(err, dict):
        code = err.get("error")
    else:
        code = None
        # FastAPI may nest detail
        if isinstance(detail.get("detail"), dict):
            code = detail["detail"].get("error")
    if code != "seat_work_quota_exceeded":
        # Accept string detail that names the error.
        blob = json.dumps(detail)
        if "seat_work_quota_exceeded" not in blob:
            fail(f"expected seat_work_quota_exceeded in 413 body, got {detail!r}")
    log("quota", refused=True, error="seat_work_quota_exceeded")
    return detail


def _print_utility_summary(result: dict[str, Any]) -> None:
    summary: dict[str, Any] = {
        "ok": result.get("ok"),
        "op": result.get("op"),
        "tool": result.get("tool"),
        "duration_ms": result.get("duration_ms"),
        "seat_work_dir": result.get("seat_work_dir"),
    }
    if result.get("op") == "search" and isinstance(result.get("result"), dict):
        tools = result["result"].get("tools") or []
        summary["hits"] = [t.get("name") for t in tools[:5] if isinstance(t, dict)]
    elif result.get("op") == "run" and result.get("tool") in ("kebab-case", "case"):
        text = assert_kebab_run(result)
        summary["asserted_kebab"] = text
        summary["result"] = result.get("result")
    elif result.get("op") == "run" and result.get("tool") == "image-resize":
        assert_resize_run(result)
        summary["asserted_marker"] = MARKER
        summary["files"] = result.get("files")
    elif result.get("op") == "describe":
        r = result.get("result") if isinstance(result.get("result"), dict) else {}
        summary["name"] = r.get("name")
        summary["summary"] = (r.get("summary") or "")[:120]
    print(json.dumps(summary, indent=2))


def main() -> int:
    print(f"demo utility loop  gw={GW}")
    print(
        "evidence: record + kebab + journal + workspace export/import"
        " + optional quota 413"
    )
    gw = Gateway(GW, TOKEN)

    health = gw.request("GET", "/health")
    log("health", status=health.get("status") or health.get("ok"))

    # Probe workspace API (rebuild required if missing).
    try:
        gw.request("GET", "/v1/workspaces?limit=1")
    except GatewayError as e:
        if e.status == 404:
            raise SystemExit(
                "Gateway has no /v1/workspaces (404). Rebuild the stack:\n"
                "  docker compose up --build -d\n"
                "Then re-run this demo."
            ) from e
        raise SystemExit(str(e)) from e

    sid: str | None = None
    evidence_sid: str | None = None
    import_sid: str | None = None
    import_seat_id: str | None = None
    workspace_id: str | None = None
    seat_work: dict[str, Any] = {}
    ctx: dict[str, Any] = {}

    for step in range(16):
        decision = decide(step, ctx)
        tool = decision["tool"]
        if tool == "done":
            break
        log("decide", step=step, tool=tool, args=decision.get("args"))
        try:
            sid, result = run_tool(gw, sid, decision)
        except GatewayError as e:
            msg = str(e)
            if tool == "utility" and (e.status == 404 or "utilities disabled" in msg):
                print(
                    "\nUtility returned 404. Enable on workers and rebuild:\n"
                    "  UTILITY_TOOLS=1   # in .env\n"
                    "  docker compose up --build -d\n",
                    file=sys.stderr,
                )
            raise SystemExit(msg) from e
        except SystemExit as e:
            msg = str(e)
            if tool == "utility" and ("404" in msg or "utilities disabled" in msg):
                print(
                    "\nUtility returned 404. Enable on workers and rebuild:\n"
                    "  UTILITY_TOOLS=1   # in .env\n"
                    "  docker compose up --build -d\n",
                    file=sys.stderr,
                )
            raise

        if tool == "lease" and isinstance(result, dict):
            if evidence_sid is None:
                evidence_sid = sid
            else:
                import_sid = sid
                import_seat_id = result.get("seat_id")
            print(json.dumps(result, indent=2, default=str))
        elif tool == "utility" and isinstance(result, dict):
            _print_utility_summary(result)
        elif tool == "export" and isinstance(result, dict):
            workspace_id, seat_work = assert_workspace_export(result)
            ctx["workspace_id"] = workspace_id
            print(
                json.dumps(
                    {
                        "ok": True,
                        "workspace_id": workspace_id,
                        "exported_files": result.get("exported_files"),
                        "seat_work": seat_work,
                        "marker": MARKER,
                    },
                    indent=2,
                )
            )
        elif tool == "import" and isinstance(result, dict):
            if not workspace_id or not sid:
                fail("import missing workspace_id or session")
            assert_workspace_import(gw, sid, workspace_id, result)
            print(json.dumps(result, indent=2, default=str))
        else:
            print(json.dumps(result, indent=2, default=str))

        ctx[f"step_{step}"] = result

    if not evidence_sid:
        fail("no session_id to verify recording")
    if not workspace_id:
        fail("workspace export did not run")
    if not import_sid:
        fail("second lease (import) did not run")

    log("evidence", check="recording journal")
    evidence = assert_recording(gw, evidence_sid)
    print(json.dumps(evidence, indent=2, default=str))

    # Quota refuse on the post-import lease (hot dir currently holds imported marker).
    if import_sid:
        # Refresh seat_work from a no-op export into a throwaway label path —
        # use last export snapshot; re-query via import response if present.
        snap = seat_work
        if isinstance(ctx.get("step_9"), dict):
            imp = ctx["step_9"].get("import") if isinstance(ctx["step_9"].get("import"), dict) else {}
            if isinstance(imp.get("seat_work"), dict):
                snap = imp["seat_work"]
        assert_quota_refuse(
            gw,
            import_sid,
            seat_id=import_seat_id,
            seat_work=snap or {},
        )
        try:
            gw.request("DELETE", f"/v1/sessions/{import_sid}?recycle=true")
        except GatewayError as e:
            print(f"warn: recycle import session failed: {e}")

    # Cleanup durable backpack (best-effort).
    try:
        gw.request("DELETE", f"/v1/workspaces/{workspace_id}")
    except GatewayError:
        pass

    print(
        f"OK  session={evidence_sid}  workspace_roundtrip={workspace_id}  "
        f"recording={GW}/v1/recordings/{evidence_sid}  "
        f"utility_ops={evidence['utility_ops']}  marker={MARKER}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
