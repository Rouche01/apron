# CUA plumbing benchmarks

Baseline runs from [`scripts/bench-cua.py`](../scripts/bench-cua.py). The script measures the plumbing (gateway + worker) with **no model in the loop**, plus a scripted HN-style end-to-end task.

Run:

```bash
python3 scripts/bench-cua.py --iterations 10 --json docs/benchmarks/baseline-YYYY-MM-DD.json
```

## Baseline — 2026-12-26 (`@useapron/mcp` 0.2.0, local Compose)

Environment: local Compose stack on macOS dev host, warm desktop seat (`desk1`, 1280×720), gateway `http://localhost:9000`, 10 iterations. Full JSON: [`benchmarks/baseline-2026-12-26.json`](benchmarks/baseline-2026-12-26.json).

| Metric | p50 (ms) | p95 (ms) |
|---|---:|---:|
| lease | 5.30 | 5.30 |
| first screenshot | 64.56 | 64.56 |
| screenshot | 39.99 | 46.88 |
| click | 115.80 | 119.60 |
| type | 77.87 | 83.98 |
| key | 28.92 | 40.91 |
| scroll | 332.22 | 337.29 |
| workspace export | 25.40 | 40.46 |
| workspace import | 12.87 | 32.59 |

- Screenshot: 1280×720, ~35.5 KB PNG (p50)
- Scripted end-to-end task (open URL → screenshot → scroll → terminal note → export → recycle): **9.59 s wall, 16 tool calls**

Notes: `lease`, `first_screenshot`, and the end-to-end task are single-shot (`n=1`) per run. Timings include local Docker/loopback overhead. Compare runs on the same host/seat shape.

## After input ergonomics — 2026-12-26 (same host/settings)

Full JSON: [`benchmarks/after-input-ergonomics-2026-12-26.json`](benchmarks/after-input-ergonomics-2026-12-26.json).

| Metric | p50 (ms) | p95 (ms) |
|---|---:|---:|
| lease | 7.87 | 7.87 |
| first screenshot | 52.15 | 52.15 |
| screenshot | 38.36 | 77.19 |
| click | 116.28 | 125.82 |
| type | 76.77 | 119.91 |
| key | 29.86 | 51.06 |
| scroll | 328.90 | 340.03 |
| workspace export | 25.41 | 38.69 |
| workspace import | 14.34 | 18.05 |

- Screenshot: 1280×720, ~35.5 KB PNG (p50)
- Scripted e2e `key_type_key`: **9.71 s, 16 tool calls** (baseline 9.59 s, 16 calls — unchanged as expected)
- Scripted e2e `open_url`: **9.50 s, 13 tool calls** (saves the address-bar dance)

Takeaway: plumbing latency is unchanged; the `open_url` action cuts the scripted flow from 16 to 13 tool calls with no wall-time regression.

## Screenshot downscale sweep — 2026-12-26

Run: `python3 scripts/bench-cua.py --iterations 1 --skip-e2e --screenshot-scales 1,0.75,0.5 --screenshot-repeats 3 --json ...` on the same local stack. Full JSON: [`benchmarks/screenshot-sweep-2026-12-26.json`](benchmarks/screenshot-sweep-2026-12-26.json).

| Scale | Image dims | PNG bytes (p50) | Screenshot p50 (ms) | Click accuracy |
|---|---|---:|---:|---|
| 1.0 | 1280×720 | 46,396 | 44.6 | pass |
| 0.75 | 960×540 | 39,616 | 135.5 | pass |
| 0.5 | 640×360 | 22,336 | 125.9 | pass |

- Accuracy check: fixture page with a right-half click target; clicking using downscaled-image coordinates landed correctly at every scale (`click_landed: true`), confirming the worker maps back to display pixels.
- Bytes drop to ~50% at 0.5×; the current ffmpeg subprocess downscale costs ~+80–90 ms per screenshot. Keep downscaling **opt-in** (no default change) until/unless encode cost is optimized (e.g. Pillow/ffmpeg tuning).

## Loop-level A/B — 2026-12-26 (inconclusive)

Same model (`openrouter/deepseek/deepseek-v4.1-flash-1214`), same single-screenshot task (workspace → lease → open HN → screenshot → scroll → terminal note → recycle), via pi with a local build of `@useapron/mcp` (downscale param available).

| Variant | Wall | Turns | Total tokens | Cost |
|---|---:|---:|---:|---:|
| full-res screenshot | 28 s | 18 | 331,695 | $0.00362 |
| `scale=0.5` screenshot | 40 s | 19 | 357,974 | $0.00263 |

- Only **one screenshot per run** and one run each; model/agent variance dominates the measurement (the half-scale run took a different tool path/turn count).
- Not enough evidence yet to default downscaling on or off. Need a multi-screenshot task and several repeats per variant, or an actual image-token estimate from the provider.
- Plumbing delta measured separately: downscale adds ~80–90 ms per screenshot.

## Seat state preservation — 2026-12-26 (same host/settings)

Run: `python3 scripts/bench-cua.py --iterations 1 --skip-e2e --preserve-state --preserve-state-repeats 3 --json docs/benchmarks/after-seat-state-2026-12-26.json` on the local Compose stack (`desk1` save → `desk2` restore, 3 repeats, `https://example.com`). Full JSON: [`benchmarks/after-seat-state-2026-12-26.json`](benchmarks/after-seat-state-2026-12-26.json).

| Metric | n | p50 (ms) | p95 (ms) |
|---|---:|---:|---:|
| baseline lease → ready (no preserve_state) | 3 | 242.33 | 245.97 |
| baseline first screenshot | 3 | 40.55 | 41.57 |
| baseline recycle | 3 | 20.81 | 25.81 |
| cold lease → ready (preserve_state, fresh workspace) | 3 | 243.78 | 246.00 |
| cold first screenshot | 3 | 38.83 | 39.74 |
| **recycle (export seat state)** | 3 | 921.23 | 962.52 |
| **restore lease → ready (other worker)** | 3 | 270.11 | 311.38 |
| restore first screenshot | 3 | 36.52 | 38.94 |
| restore recycle (re-export) | 3 | 507.83 | 514.56 |

- Seat-state snapshot p50: **3,268,028 bytes** (~3.1 MiB); every iteration `seat_state_exported: true`, `partial: false`, restore `seat_state_status` `restoring → ready`.
- **Ready** = gateway `workspace_status` leaves `importing` after the prepare step (state import + worker `/session/begin` returns once the Firefox process is up). It does **not** wait for first paint: a usable window/tab UI still takes roughly the previously observed ~2–4 s (screenshots immediately after ready are cheap but may not show a loaded page yet).
- Cost of `preserve_state`: export adds ~0.5–0.9 s to recycle (Firefox window close + tar ~3.1 MiB + workspace blob put); restore adds ~30 ms to ready vs a cold fresh lease; re-export from a just-restored seat is ~0.5 s.
- Cookie round-trip sanity check (local workers, cookies cleared on both first): after visiting a site on `desk1`, `desk2` had no cookies; after recycle + restore lease on `desk2`, the site's cookies were present in its `cookies.sqlite` (WAL replayed from the snapshot).
- Caveat found while testing (fixed in the follow-up): worker `/session/reset` used to clear only sessionstore/work dir, so cookies/history could linger on the same worker across ordinary recycles (no `preserve_state`). Hard `/session/reset` now wipes the whole Firefox profile (cookies, history, localStorage, ...) and rewrites the bundled `user.js`; `preserve_state` remains the only way browser state survives or moves between workers.
