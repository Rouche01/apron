#!/usr/bin/env python3
"""Demo agent loop: desktop lease + screenshot + seat utility (Kimoyo).

Shows how a host binds Apron computer tools *and* the opt-in utility toolbox
without putting an LLM in the gateway. Decisions are scripted (deterministic
“agent”); swap `decide()` for a model later.

Stronger evidence (this script fails closed):
  - lease with record=true
  - assert kebab-case output
  - GET /v1/recordings/{id} must include screenshot + utility events

Usage (repo root, stack up, UTILITY_TOOLS=1 on workers):

  python3 demos/utility_loop.py
  GW=http://localhost:9000 COMPUTER_API_TOKEN=dev-token python3 demos/utility_loop.py
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_KEBAB = "hello-apron-utility"
JOB_ID = "utility-demo"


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


class Gateway:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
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
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode()
            raise SystemExit(f"{method} {path} → HTTP {e.code}: {detail}") from e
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
        return {"tool": "recycle", "args": {}}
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
        if not lease.get("recording"):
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


def main() -> int:
    print(f"demo utility loop  gw={GW}")
    print("evidence: record=true + kebab assert + recording journal")
    gw = Gateway(GW, TOKEN)

    health = gw.request("GET", "/health")
    log("health", status=health.get("status") or health.get("ok"))

    sid: str | None = None
    evidence_sid: str | None = None
    ctx: dict[str, Any] = {}
    for step in range(8):
        decision = decide(step, ctx)
        tool = decision["tool"]
        if tool == "done":
            break
        log("decide", step=step, tool=tool, args=decision.get("args"))
        try:
            sid, result = run_tool(gw, sid, decision)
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
        if sid:
            evidence_sid = sid
        ctx[f"step_{step}"] = result

        if tool == "utility" and isinstance(result, dict):
            summary = {
                "ok": result.get("ok"),
                "op": result.get("op"),
                "tool": result.get("tool"),
                "duration_ms": result.get("duration_ms"),
                "seat_work_dir": result.get("seat_work_dir"),
            }
            if result.get("op") == "search" and isinstance(result.get("result"), dict):
                tools = result["result"].get("tools") or []
                summary["hits"] = [t.get("name") for t in tools[:5] if isinstance(t, dict)]
            elif result.get("op") == "run":
                text = assert_kebab_run(result)
                summary["asserted_kebab"] = text
                summary["result"] = result.get("result")
            elif result.get("op") == "describe":
                r = result.get("result") if isinstance(result.get("result"), dict) else {}
                summary["name"] = r.get("name")
                summary["summary"] = (r.get("summary") or "")[:120]
            print(json.dumps(summary, indent=2))
        else:
            print(json.dumps(result, indent=2, default=str))

    if not evidence_sid:
        fail("no session_id to verify recording")

    log("evidence", check="recording journal")
    evidence = assert_recording(gw, evidence_sid)
    print(json.dumps(evidence, indent=2, default=str))
    print(
        f"OK  session={evidence_sid}  "
        f"recording={GW}/v1/recordings/{evidence_sid}  "
        f"utility_ops={evidence['utility_ops']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
