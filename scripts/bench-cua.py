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
import zlib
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

    def lease(
        self,
        job_id: str,
        workspace_id: str | None = None,
        auto_export: bool = False,
        *,
        preserve_state: bool = False,
        seat_id: str | None = None,
    ) -> tuple[dict, float]:
        body: dict = {"agent_id": "bench-cua", "job_id": job_id, "ttl_sec": 600}
        if workspace_id:
            body["workspace_id"] = workspace_id
            body["workspace_auto_export"] = auto_export
        if preserve_state:
            body["preserve_state"] = True
        if seat_id:
            body["seat_id"] = seat_id
        return self.request("POST", "/v1/sessions", body)

    def recycle(self, session_id: str) -> None:
        self.request("DELETE", f"/v1/sessions/{session_id}?recycle=true")

    def recycle_timed(self, session_id: str) -> tuple[dict, float]:
        return self.request("DELETE", f"/v1/sessions/{session_id}?recycle=true")

    def wait_workspace_ready(self, session_id: str, timeout_ms: int = 20000) -> dict:
        deadline = time.perf_counter() + timeout_ms / 1000.0
        while time.perf_counter() < deadline:
            payload, _ = self.request("POST", f"/v1/sessions/{session_id}/heartbeat", {"ttl_sec": 600})
            if payload.get("workspace_status") != "importing":
                return payload
            time.sleep(0.05)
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


def png_pixel(b64: str, x: int, y: int) -> tuple[int, int, int]:
    """Decode one RGB pixel from an 8-bit PNG (color type 2 or 6)."""
    raw = base64.b64decode(b64)
    pos = 8
    width = height = color_type = bit_depth = 0
    idat = bytearray()
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        data = raw[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", data[:10])
        elif ctype == b"IDAT":
            idat.extend(data)
        elif ctype == b"IEND":
            break
    if bit_depth != 8 or color_type not in (2, 6):
        raise ValueError(f"unsupported PNG color type {color_type} bit depth {bit_depth}")
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    data = zlib.decompress(bytes(idat))
    prev = bytearray(stride)
    out = bytearray()
    i = 0
    for _ in range(height):
        ftype = data[i]
        i += 1
        line = bytearray(data[i : i + stride])
        i += stride
        if ftype == 1:
            for j in range(bpp, stride):
                line[j] = (line[j] + line[j - bpp]) & 255
        elif ftype == 2:
            for j in range(stride):
                line[j] = (line[j] + prev[j]) & 255
        elif ftype == 3:
            for j in range(stride):
                a = line[j - bpp] if j >= bpp else 0
                line[j] = (line[j] + ((a + prev[j]) >> 1)) & 255
        elif ftype == 4:
            for j in range(stride):
                a = line[j - bpp] if j >= bpp else 0
                b = prev[j]
                c = prev[j - bpp] if j >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[j] = (line[j] + pr) & 255
        out.extend(line)
        prev = line
    idx = y * stride + x * bpp
    return out[idx], out[idx + 1], out[idx + 2]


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


def _fixture_url() -> str:
    from urllib.parse import quote

    html = (
        '<body style="margin:0;height:100vh;background:#ffffff">'
        '<div onclick="this.style.background=\'#00ff00\'" '
        'style="position:fixed;left:50%;top:0;width:50%;height:100%;background:#0000ff"></div>'
        "</body>"
    )
    return "data:text/html," + quote(html)


def _open_fixture(gw: Gateway, session_id: str, url: str, settle_ms: int) -> None:
    gw.request("POST", f"/v1/sessions/{session_id}/action",
               {"type": "open_url", "text": url, "settle_ms": min(settle_ms, 1200)})


def run_screenshot_sweep(gw: Gateway, settle_ms: int, scales: list[float], repeats: int = 3) -> list[dict]:
    workspace_id = gw.create_workspace("bench-sweep")
    lease, _ = gw.lease("bench-sweep-job", workspace_id, True)
    session_id = lease["session_id"]
    results: list[dict] = []
    try:
        gw.wait_workspace_ready(session_id)
        fixture_url = _fixture_url()
        _open_fixture(gw, session_id, fixture_url, settle_ms)
        for scale in scales:
            latencies: list[float] = []
            sizes: list[int] = []
            dims: tuple[int, int] | None = None
            display_dims: tuple[int, int] | None = None
            shot = None
            for _ in range(max(1, repeats)):
                path = f"/v1/sessions/{session_id}/screenshot" + (f"?scale={scale}" if scale < 1 else "")
                shot, ms = gw.request("GET", path)
                latencies.append(ms)
                w, h, size = png_size(shot.get("image", ""))
                dims = (w, h)
                display_dims = (int(shot.get("display_width", w)), int(shot.get("display_height", h)))
                sizes.append(size)
            # Coordinate accuracy: target display point (900, 450) is in the right half.
            assert dims and display_dims
            img_x = round(900 * dims[0] / display_dims[0])
            img_y = round(450 * dims[1] / display_dims[1])
            # Reset page (reload fixture) before clicking.
            _open_fixture(gw, session_id, fixture_url, 800)
            gw.request("POST", f"/v1/sessions/{session_id}/action",
                       {"type": "click", "x": img_x, "y": img_y, "settle_ms": 250})
            verify_path = f"/v1/sessions/{session_id}/screenshot" + (f"?scale={scale}" if scale < 1 else "")
            verify, _ = gw.request("GET", verify_path)
            vr, vg, vb = png_pixel(verify["image"], img_x, img_y)
            accuracy = vg > 150 and vr < 100 and vb < 100
            results.append({
                "scale": scale,
                "dimensions": list(dims),
                "display_dimensions": list(display_dims),
                "latency_ms": stats(latencies),
                "bytes_p50": stats([float(b) for b in sizes], unit="bytes").get("p50_bytes"),
                "click_image_coords": [img_x, img_y],
                "click_landed": accuracy,
                "verification_pixel": [vr, vg, vb],
            })
    finally:
        try:
            gw.recycle(session_id)
        finally:
            gw.delete_workspace(workspace_id)
    return results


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


def run_preserve_state(gw: Gateway, repeats: int, settle_ms: int, url: str) -> dict:
    """Measure lazy Firefox start, seat-state export on recycle, and restore on fresh lease."""
    seats_payload, _ = gw.request("GET", "/v1/seats")
    free_desks = [
        s["id"]
        for s in seats_payload.get("seats", [])
        if s.get("kind") == "desktop" and s.get("state") == "free"
    ]
    if not free_desks:
        raise RuntimeError("preserve-state bench needs at least one free desktop seat")
    save_seat = free_desks[0]
    restore_seat = free_desks[1] if len(free_desks) > 1 else free_desks[0]

    samples: dict[str, list[float]] = {
        "baseline_ready": [],
        "baseline_first_screenshot": [],
        "baseline_recycle": [],
        "cold_ready": [],
        "cold_first_screenshot": [],
        "export_recycle": [],
        "restore_ready": [],
        "restore_first_screenshot": [],
        "restore_recycle": [],
    }
    seat_state_bytes: list[float] = []
    iterations: list[dict] = []
    baseline_ws = gw.create_workspace("bench-preserve-baseline")
    try:
        for i in range(repeats):
            # Baseline: fresh lease, empty workspace (no restore), no preserve_state.
            t0 = time.perf_counter()
            lease, lease_ms = gw.lease(
                f"bench-ps-base-{i}", baseline_ws, seat_id=save_seat
            )
            sid = lease["session_id"]
            freed = False
            try:
                payload = gw.wait_workspace_ready(sid)
                ready_ms = (time.perf_counter() - t0) * 1000.0
                _, first_ms = gw.request("GET", f"/v1/sessions/{sid}/screenshot")
                _, recycle_ms = gw.recycle_timed(sid)
                freed = True
            finally:
                if not freed:
                    try:
                        gw.recycle(sid)
                    except RuntimeError:
                        pass
            samples["baseline_ready"].append(ready_ms)
            samples["baseline_first_screenshot"].append(first_ms)
            samples["baseline_recycle"].append(recycle_ms)

            # Preserve flow: fresh workspace, preserve_state lease, open a page, recycle (export).
            workspace_id = gw.create_workspace("bench-preserve-state")
            try:
                t0 = time.perf_counter()
                lease, lease_ms = gw.lease(
                    f"bench-ps-save-{i}",
                    workspace_id,
                    preserve_state=True,
                    seat_id=save_seat,
                )
                sid = lease["session_id"]
                freed = False
                try:
                    payload = gw.wait_workspace_ready(sid)
                    cold_ready_ms = (time.perf_counter() - t0) * 1000.0
                    cold_status = payload.get("seat_state_status")
                    _, cold_first_ms = gw.request(
                        "GET", f"/v1/sessions/{sid}/screenshot"
                    )
                    gw.request(
                        "POST",
                        f"/v1/sessions/{sid}/action",
                        {
                            "type": "open_url",
                            "text": url,
                            "settle_ms": min(settle_ms, 1200),
                        },
                    )
                    time.sleep(1.0)
                    export_resp, export_ms = gw.recycle_timed(sid)
                    freed = True
                finally:
                    if not freed:
                        try:
                            gw.recycle(sid)
                        except RuntimeError:
                            pass
                meta, _ = gw.request("GET", f"/v1/workspaces/{workspace_id}")
                state = meta.get("seat_state") or {}
                exported = bool(export_resp.get("seat_state_exported"))
                partial = state.get("partial")
                if state.get("bytes"):
                    seat_state_bytes.append(float(state["bytes"]))

                # Restore: same workspace on the other seat.
                t0 = time.perf_counter()
                lease2, _ = gw.lease(
                    f"bench-ps-restore-{i}",
                    workspace_id,
                    preserve_state=True,
                    seat_id=restore_seat,
                )
                sid2 = lease2["session_id"]
                initial_status = lease2.get("seat_state_status")
                freed2 = False
                try:
                    payload2 = gw.wait_workspace_ready(sid2)
                    restore_ready_ms = (time.perf_counter() - t0) * 1000.0
                    restored_status = payload2.get("seat_state_status")
                    _, restore_first_ms = gw.request(
                        "GET", f"/v1/sessions/{sid2}/screenshot"
                    )
                    _, restore_recycle_ms = gw.recycle_timed(sid2)
                    freed2 = True
                finally:
                    if not freed2:
                        try:
                            gw.recycle(sid2)
                        except RuntimeError:
                            pass

                samples["cold_ready"].append(cold_ready_ms)
                samples["cold_first_screenshot"].append(cold_first_ms)
                samples["export_recycle"].append(export_ms)
                samples["restore_ready"].append(restore_ready_ms)
                samples["restore_first_screenshot"].append(restore_first_ms)
                samples["restore_recycle"].append(restore_recycle_ms)
                iterations.append(
                    {
                        "iteration": i,
                        "cold_lease_http_ms": round(lease_ms, 2),
                        "cold_ready_ms": round(cold_ready_ms, 2),
                        "cold_seat_state_status": cold_status,
                        "export_recycle_ms": round(export_ms, 2),
                        "seat_state_exported": exported,
                        "seat_state_partial": partial,
                        "restore_initial_seat_state_status": initial_status,
                        "restore_ready_ms": round(restore_ready_ms, 2),
                        "restore_seat_state_status": restored_status,
                        "restore_recycle_ms": round(restore_recycle_ms, 2),
                    }
                )
            finally:
                gw.delete_workspace(workspace_id)
    finally:
        gw.delete_workspace(baseline_ws)

    return {
        "repeats": repeats,
        "save_seat": save_seat,
        "restore_seat": restore_seat,
        "url": url,
        "latency_ms": {name: stats(vals) for name, vals in samples.items()},
        "seat_state_bytes": stats(seat_state_bytes, unit="bytes"),
        "iterations": iterations,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gw", default=os.environ.get("GW") or os.environ.get("COMPUTER_GATEWAY_URL") or "http://localhost:9000")
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--skip-e2e", action="store_true")
    parser.add_argument("--settle-ms", type=int, default=2000)
    parser.add_argument("--url", default="https://news.ycombinator.com")
    parser.add_argument("--screenshot-scales", default="", help="Comma list e.g. 1,0.75,0.5 (enables sweep)")
    parser.add_argument("--screenshot-repeats", type=int, default=3)
    parser.add_argument(
        "--preserve-state",
        action="store_true",
        help="Measure lazy start + seat-state export/recycle/restore timings",
    )
    parser.add_argument("--preserve-state-repeats", type=int, default=3)
    parser.add_argument("--preserve-state-url", default="https://example.com")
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

    if args.screenshot_scales.strip():
        scales = [float(x) for x in args.screenshot_scales.split(",") if x.strip()]
        result["screenshot_sweep"] = run_screenshot_sweep(gw, args.settle_ms, scales, args.screenshot_repeats)
        print("\n== screenshot downscale sweep ==")
        for row in result["screenshot_sweep"]:
            print(
                f"  scale={row['scale']:<4} dims={row['dimensions']} bytes={row['bytes_p50']} "
                f"p50_ms={row['latency_ms'].get('p50_ms')} accuracy={row['click_landed']} pixel={row['verification_pixel']}"
            )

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

    if args.preserve_state:
        result["preserve_state"] = run_preserve_state(
            gw,
            max(1, args.preserve_state_repeats),
            args.settle_ms,
            args.preserve_state_url,
        )
        print("\n== preserve_state (seat-state export / restore) ==")
        for name, s in result["preserve_state"]["latency_ms"].items():
            if s.get("n"):
                print(
                    f"  {name:24s} n={s['n']:<3d} p50={s['p50_ms']:<8} p95={s['p95_ms']:<8} min={s['min_ms']:<8} max={s['max_ms']}"
                )
        print(
            "  seat_state bytes p50="
            f"{result['preserve_state']['seat_state_bytes'].get('p50_bytes')}"
        )
        for row in result["preserve_state"]["iterations"]:
            print(f"  {row}")

    if args.json_path:
        Path(args.json_path).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"\n[bench] wrote {args.json_path}")
    else:
        print("\n[bench] JSON:")
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
