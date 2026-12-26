#!/usr/bin/env python3
"""Apron CUA plumbing + end-to-end benchmark (no LLM in the loop).

Usage:
    python3 scripts/bench-cua.py
    python3 scripts/bench-cua.py --iterations 20 --json /tmp/bench.json
    python3 scripts/bench-cua.py --skip-e2e

Env:
    GW / COMPUTER_GATEWAY_URL   gateway base (default http://localhost:9000)
    COMPUTER_API_TOKEN          bearer token (default: .env or dev-token)

Reports p50/p95 latency for lease, screenshot, actions, and workspace
import/export, plus a scripted HN-style end-to-end task (wall time + tool
call count). Run against a warm pool; the seat is recycled on exit.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import statistics
import struct
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _load_token() -> str:
    token = os.environ.get("COMPUTER_API_TOKEN", "").strip()
    if token:
        return token
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("COMPUTER_API_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "dev-token"


class Gateway:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token
        self.calls = 0

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[dict, float]:
        url = f"{self.base}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                payload = json.loads(resp.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{method} {path} -> {exc.code}: {detail}") from exc
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        self.calls += 1
        return payload, elapsed_ms

    def lease(self, job_id: str, workspace_id: str | None = None, auto_export: bool = False) -> tuple[dict, float]:
        body: dict = {"agent_id": "bench-cua", "job_id": job_id, "ttl_sec": 600}
        if workspace_id:
            body["workspace_id"] = workspace_id
            body["workspace_auto_export"] = auto_export
        return self.request("POST", "/v1/sessions", body)

    def recycle(self, session_id: str) -> None:
        self.request("DELETE", f"/v1/sessions/{session_id}?recycle=true")

    def wait_workspace_ready(self, session_id: str, timeout_ms: int = 15000) -> None:
        deadline = time.perf_counter() + timeout_ms / 1000.0
        while time.perf_counter() < deadline:
            payload, _ = self.request("POST", f"/v1/sessions/{session_id}/heartbeat", {"ttl_sec": 600})
            if payload.get("workspace_status") != "importing":
                return
            time.sleep(0.1)
        raise RuntimeError("workspace import did not become ready in time")

    def create_workspace(self, label: str) -> str:
        payload, _ = self.request("POST", "/v1/workspaces", {"label": label})
        return str(payload["id"])

    def delete_workspace(self, workspace_id: str) -> None:
        try:
            self.request("DELETE", f"/v1/workspaces/{workspace_id}")
        except RuntimeError:
            pass


def png_size(b64: str) -> tuple[int, int, int]:
    raw = base64.b64decode(b64)
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        return 0, 0, len(raw)
    width, height = struct.unpack(">II", raw[16:24])
    return width, height, len(raw)


def stats(values: list[float], unit: str = "ms") -> dict:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    def pct(p: float) -> float:
        idx = min(len(ordered) - 1, max(0, round((p / 100.0) * (len(ordered) - 1))))
        return ordered[idx]
    return {
        "n": len(values),
        f"min_{unit}": round(ordered[0], 2),
        f"p50_{unit}": round(statistics.median(ordered), 2),
        f"p95_{unit}": round(pct(95), 2),
        f"max_{unit}": round(ordered[-1], 2),
    }


def run_plumbing(gw: Gateway, iterations: int) -> dict:
    samples: dict[str, list[float]] = {
        "lease": [],
        "first_screenshot": [],
        "screenshot": [],
        "click": [],
        "type": [],
        "key": [],
        "scroll": [],
        "workspace_export": [],
        "workspace_import": [],
    }
    shot_bytes: list[int] = []
    shot_dims: set[tuple[int, int]] = set()

    workspace_id = gw.create_workspace("bench-plumbing")
    lease, lease_ms = gw.lease("bench-plumbing-job", workspace_id, True)
    session_id = lease["session_id"]
    samples["lease"].append(lease_ms)
    try:
        # First screenshot after lease (includes any workspace-ready/import settle).
        shot, first_ms = gw.request("GET", f"/v1/sessions/{session_id}/screenshot")
        samples["first_screenshot"].append(first_ms)
        w, h, size = png_size(shot.get("image", ""))
        shot_dims.add((w, h))
        shot_bytes.append(size)

        for _ in range(iterations):
            shot, ms = gw.request("GET", f"/v1/sessions/{session_id}/screenshot")
            samples["screenshot"].append(ms)
            w, h, size = png_size(shot.get("image", ""))
            shot_dims.add((w, h))
            shot_bytes.append(size)

            _, ms = gw.request("POST", f"/v1/sessions/{session_id}/action",
                               {"type": "click", "x": 640, "y": 400})
            samples["click"].append(ms)
            _, ms = gw.request("POST", f"/v1/sessions/{session_id}/action",
                               {"type": "type", "text": "bench"})
            samples["type"].append(ms)
            _, ms = gw.request("POST", f"/v1/sessions/{session_id}/action",
                               {"type": "key", "text": "Return"})
            samples["key"].append(ms)
            _, ms = gw.request("POST", f"/v1/sessions/{session_id}/action",
                               {"type": "scroll", "direction": "down", "amount": 3})
            samples["scroll"].append(ms)
            gw.request("POST", f"/v1/sessions/{session_id}/action",
                       {"type": "scroll", "direction": "up", "amount": 3})

            _, ms = gw.request("POST", f"/v1/sessions/{session_id}/workspace/export",
                               {"workspace_id": workspace_id})
            samples["workspace_export"].append(ms)
            _, ms = gw.request("POST", f"/v1/sessions/{session_id}/workspace/import",
                               {"workspace_id": workspace_id})
            samples["workspace_import"].append(ms)
    finally:
        gw.recycle(session_id)
        gw.delete_workspace(workspace_id)

    return {
        "iterations": iterations,
        "latency_ms": {name: stats(vals) for name, vals in samples.items()},
        "screenshot": {
            "dimensions": sorted(shot_dims),
            "bytes": stats([float(b) for b in shot_bytes], unit="bytes"),
        },
        "workspace_id": workspace_id,
    }


def run_e2e(gw: Gateway, settle_ms: int, url: str, *, use_open_url: bool = False) -> dict:
    """Scripted HN-style task: open URL, screenshot, scroll, write file, recycle."""
    start = time.perf_counter()
    calls_before = gw.calls
    workspace_id = gw.create_workspace("bench-e2e")
    lease, _ = gw.lease("bench-e2e-job", workspace_id, True)
    session_id = lease["session_id"]
    try:
        gw.wait_workspace_ready(session_id)

        def act(payload: dict) -> None:
            gw.request("POST", f"/v1/sessions/{session_id}/action", payload)

        if use_open_url:
            act({"type": "open_url", "text": url, "settle_ms": settle_ms})
        else:
            act({"type": "key", "text": "ctrl+l"})
            act({"type": "type", "text": url})
            act({"type": "key", "text": "Return"})
            time.sleep(settle_ms / 1000.0)
        gw.request("GET", f"/v1/sessions/{session_id}/screenshot")
        act({"type": "scroll", "direction": "down", "amount": 5})
        act({"type": "scroll", "direction": "up", "amount": 5})
        # Open terminal and write a note (mirrors the HN run).
        act({"type": "key", "text": "ctrl+alt+t"})
        time.sleep(min(settle_ms, 1000) / 1000.0)
        act({"type": "type", "text": "printf 'bench note\\n' > /home/agent/work/bench-note.md"})
        act({"type": "key", "text": "Return"})
        time.sleep(min(settle_ms, 500) / 1000.0)
        gw.request("POST", f"/v1/sessions/{session_id}/workspace/export",
                   {"workspace_id": workspace_id})
    finally:
        try:
            gw.recycle(session_id)
        finally:
            gw.delete_workspace(workspace_id)
    wall_ms = (time.perf_counter() - start) * 1000.0
    return {
        "wall_ms": round(wall_ms, 2),
        "tool_calls": gw.calls - calls_before,
        "settle_ms": settle_ms,
        "url": url,
        "mode": "open_url" if use_open_url else "key_type_key",
        "workspace_id": workspace_id,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gw", default=os.environ.get("GW") or os.environ.get("COMPUTER_GATEWAY_URL") or "http://localhost:9000")
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--skip-e2e", action="store_true")
    parser.add_argument("--settle-ms", type=int, default=2000)
    parser.add_argument("--url", default="https://news.ycombinator.com")
    parser.add_argument("--json", dest="json_path", default="")
    args = parser.parse_args()

    token = _load_token()
    gw = Gateway(args.gw, token)
    print(f"[bench] gateway={gw.base} iterations={args.iterations}")

    result: dict = {"gateway": gw.base, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    result["plumbing"] = run_plumbing(gw, max(1, args.iterations))
    print("\n== plumbing latency (ms) ==")
    for name, s in result["plumbing"]["latency_ms"].items():
        if s.get("n"):
            print(f"  {name:20s} n={s['n']:<3d} p50={s['p50_ms']:<8} p95={s['p95_ms']:<8} min={s['min_ms']:<8} max={s['max_ms']}")
    scr = result["plumbing"]["screenshot"]
    print(f"  screenshot dims={scr['dimensions']} bytes p50={scr['bytes'].get('p50_bytes')}")

    if not args.skip_e2e:
        result["e2e"] = run_e2e(gw, args.settle_ms, args.url)
        result["e2e_open_url"] = run_e2e(gw, args.settle_ms, args.url, use_open_url=True)
        print("\n== end-to-end scripted task ==")
        for key in ("e2e", "e2e_open_url"):
            row = result[key]
            print(
                f"  {row['mode']:12s} wall_ms={row['wall_ms']} "
                f"tool_calls={row['tool_calls']}"
            )

    if args.json_path:
        Path(args.json_path).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"\n[bench] wrote {args.json_path}")
    else:
        print("\n[bench] JSON:")
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
