#!/usr/bin/env python3
"""Demo agent loop: desktop lease + screenshot + seat utility (Kimoyo).

Shows how a host binds Apron computer tools *and* the opt-in utility toolbox
without putting an LLM in the gateway. Decisions are scripted (deterministic
“agent”); swap `decide()` for a model later.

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


def log(step: str, **kwargs: Any) -> None:
    extra = " ".join(f"{k}={v!r}" for k, v in kwargs.items())
    print(f"→ {step}" + (f"  {extra}" if extra else ""))


def decide(step: int, ctx: dict[str, Any]) -> dict[str, Any]:
    """Scripted policy — stand-in for an LLM tool-calling loop."""
    if step == 0:
        return {"tool": "lease", "args": {"agent_id": "utility-demo", "job_id": "utility-demo"}}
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
                "job_id": args.get("job_id", "utility-demo"),
                "kind": "desktop",
                "ttl_sec": 600,
            },
        )
        return lease["session_id"], lease

    if not sid:
        raise SystemExit(f"tool {tool!r} needs an active session")

    if tool == "screenshot":
        shot = gw.request("GET", f"/v1/sessions/{sid}/screenshot")
        return sid, {"image_b64_len": len(shot.get("image") or "")}

    if tool == "utility":
        body = {k: v for k, v in args.items() if v is not None}
        return sid, gw.request("POST", f"/v1/sessions/{sid}/utility", body)

    if tool == "recycle":
        return None, gw.request("DELETE", f"/v1/sessions/{sid}?recycle=true")

    if tool == "done":
        return sid, None

    raise SystemExit(f"unknown tool: {tool}")


def main() -> int:
    print(f"demo utility loop  gw={GW}")
    gw = Gateway(GW, TOKEN)

    health = gw.request("GET", "/health")
    log("health", status=health.get("status") or health.get("ok"))

    sid: str | None = None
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
        ctx[f"step_{step}"] = result
        # Keep prints small (screenshots are huge).
        if tool == "utility" and isinstance(result, dict):
            summary = {
                "ok": result.get("ok"),
                "op": result.get("op"),
                "tool": result.get("tool"),
                "duration_ms": result.get("duration_ms"),
            }
            if result.get("op") == "search" and isinstance(result.get("result"), dict):
                tools = result["result"].get("tools") or []
                summary["hits"] = [t.get("name") for t in tools[:5] if isinstance(t, dict)]
            elif result.get("op") == "run":
                summary["result"] = result.get("result")
                summary["stdout_head"] = (result.get("stdout") or "")[:200]
            elif result.get("op") == "describe":
                r = result.get("result") if isinstance(result.get("result"), dict) else {}
                summary["name"] = r.get("name")
                summary["summary"] = (r.get("summary") or "")[:120]
            print(json.dumps(summary, indent=2))
        else:
            print(json.dumps(result, indent=2, default=str))

    print("done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
