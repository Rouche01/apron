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

## Firefox ESR seat baseline + BiDi probe — 2026-12-28 (local Compose, arm64 dev host)

Seat-browser-choice spike (`.pi/plans/seat-browser-choice.md` step 1 + Firefox half of step 4). Host: macOS/Apple Silicon dev host, local Compose stack, gateway `http://localhost:9000`, workers `apron-worker-1-1` / `apron-worker-2-1` (Debian 12 bookworm, arm64), **Mozilla Firefox 153.9.0esr**, Xvfb `:1` 1280×720, worker image **`apron-worker:local` 1.8 GB** (`1,802,274,703` bytes, id `81e623f41a5f`).

Raw JSON:
- [`benchmarks/firefox-esr-baseline-2026-12-28.json`](benchmarks/firefox-esr-baseline-2026-12-28.json) — `python3 scripts/bench-cua.py --iterations 10 --preserve-state --preserve-state-repeats 3`
- [`benchmarks/firefox-esr-seat-profile-2026-12-28.json`](benchmarks/firefox-esr-seat-profile-2026-12-28.json) — process-tree RSS (idle / blank / one tab), cgroup memory, cold-start timing
- [`benchmarks/firefox-esr-bidi-probe-2026-12-28.json`](benchmarks/firefox-esr-bidi-probe-2026-12-28.json) — Firefox Remote Agent / WebDriver BiDi probe

### Plumbing (11 screenshots, 10 iterations)

| Metric | p50 (ms) | p95 (ms) |
|---|---:|---:|
| lease | 70.05 | 70.05 |
| first screenshot | 265.42 | 265.42 |
| screenshot | 45.40 | 61.92 |
| click | 121.14 | 126.13 |
| type | 82.41 | 93.94 |
| key | 37.99 | 41.80 |
| scroll | 336.49 | 344.31 |
| workspace export | 14.89 | 32.97 |
| workspace import | 13.28 | 19.73 |

- Screenshot: 1280×720, **~32.2 KB PNG p50** (range 32,247–37,812 bytes).
- Scripted e2e: `key_type_key` **6.42 s wall / 19 HTTP calls**; `open_url` **6.42 s / 17 calls** (HTTP-call count includes `wait_workspace_ready` heartbeat polls; earlier runs reported 16/13, so compare call counts loosely).

### `preserve_state` round-trip (3 repeats, `desk1` save → `desk2` restore, `https://example.com`)

| Metric | n | p50 (ms) | p95 (ms) |
|---|---:|---:|---:|
| baseline lease → ready (no preserve_state) | 3 | 92.53 | 282.38 |
| baseline first screenshot | 3 | 38.61 | 44.12 |
| baseline recycle | 3 | 21.43 | 22.53 |
| cold lease → ready (preserve_state, fresh workspace) | 3 | 89.70 | 93.66 |
| cold first screenshot | 3 | 37.49 | 41.02 |
| **recycle (export seat state)** | 3 | 554.42 | 566.21 |
| **restore lease → ready (other worker)** | 3 | 165.07 | 351.88 |
| restore first screenshot | 3 | 36.87 | 39.75 |
| restore recycle (re-export) | 3 | 85.34 | 87.51 |

- Seat-state snapshot p50: **60,890 bytes** (~59.5 KiB), `seat_state_exported: true`, `partial: false`, restore `restoring → ready` all 3 iterations. (Much smaller than the 3.1 MiB in the 2026-12-26 run; this run's profile was freshly reset and only visited `example.com` briefly.)

### Cold start and seat memory

Single sample on a fresh lease (`desk2`, fresh workspace): lease HTTP 11.88 ms; **lease → ready 279.57 ms**; **lease → Firefox window mapped 837.99 ms** (`xdotool search --onlyvisible --name "Mozilla Firefox"`); first screenshot 38.47 ms / 43,882 bytes. (Ready still means `/session/begin` returned, not first paint; usable UI takes ~2–4 s as noted above.)

Process-tree RSS via `docker exec apron-worker-2-1 ps -eo pid,ppid,rss=,stat=,comm=,args=` (sum of RSS column; zombies are 0):

| Seat state | Summed RSS | Firefox share | Process count | `docker stats` mem | cgroup `memory.current` |
|---|---:|---:|---:|---:|---:|
| idle (free, no Firefox) | 253.1 MiB (259,196 KB) | 0 | 35 | 199.1 MiB | 353.2 MiB (370,319,360 B) |
| Firefox started, blank (+2 s) | 1,539.1 MiB (1,576,044 KB) | 1,266.8 MiB | 47 | 657.3 MiB | 836.0 MiB (876,617,728 B) |
| Firefox + one tab (`https://example.com`) | 1,494.3 MiB (1,530,192 KB) | 1,199.9 MiB | 47 | 627.5 MiB | 838.0 MiB (878,678,016 B) |
| idle after recycle | 290.2 MiB (297,148 KB) | 0 | 47 | 198.8 MiB | 355.5 MiB (372,793,344 B) |

- `worker-1` idle measured 327.7 MiB summed RSS because an `xfce4-terminal` (from the scripted e2e) stays running on the desktop after recycle; excluded from the idle figure above.
- **Caveat:** summed RSS double-counts shared pages across Firefox's ~11 processes (parent + content/utility/socket/RDD/forkserver/WebExtensions). For capacity planning use the container memory: **~199 MiB idle → ~630–660 MiB with Firefox running** (~+430–460 MiB actual), while naive summed RSS reads ~1.5 GiB. One tab (`example.com`, 84,825-byte screenshot at 83.22 ms) adds ~0–30 MiB actual over blank.

### Firefox Remote Agent / WebDriver BiDi probe

Scratch profile `/tmp/bidi-probe-profile`, launched in the free `desk2` worker (deleted after; live seat state untouched):

```bash
DISPLAY=:1 HOME=/home/agent firefox-esr -profile /tmp/bidi-probe-profile --no-remote --remote-debugging-port 9222
```

- **Minimal enablement:** just `--remote-debugging-port 9222`. **No prefs required** (worked with an empty scratch profile and with a copy of `profile/user.js`, which has no remote prefs). Log line: `WebDriver BiDi listening on ws://127.0.0.1:9222`; connect to **`ws://127.0.0.1:9222/session`** (`GET /status` and `/json/version` return 404; `/` returns 200 non-WebSocket).
- `session.new` works (10.5 ms; handshake 2.9 ms). Client must not send an `Origin` header: no Origin → `101 Switching Protocols`; `Origin: http://example.com` → **`400 Bad Request`** (remote system-access check, default-on, fine for worker-side connections).
- **No CDP:** even with `user_pref("remote.active-protocols", 3)`, `/json/version`, `/json/list`, `/json/protocol` all 404 — this `firefox-esr` build exposes BiDi only.
- **No BiDi AX/DOM-tree command:** `browsingContext.getAccessibilityTree`, `browsingContext.getDOMTree`, `script.getAccessibilityTree` all return `unknown command`. Structured observation must be `script.evaluate` over the DOM.

`script.evaluate` snapshots (5 repeats each; p50 latency / value bytes / wire response bytes):

| Page | Command | p50 (ms) | Value bytes | Wire bytes |
|---|---|---:|---:|---:|
| data: fixture | `outerHTML` | 1.72 | 1,064 | 1,229 |
| data: fixture | `innerText` | 0.70 | 794 | 955 |
| data: fixture | JSON DOM summary | 0.95 | 7,411 | 7,676 |
| `https://example.com` | `outerHTML` | 2.69 | 2,358 | 3,892 |
| `https://example.com` | `innerText` | 1.55 | 1,301 | 2,786 |
| `https://example.com` | JSON DOM summary | 1.23 | 1,499 | 3,014 |
| `https://news.ycombinator.com` | `outerHTML` | 43.09 | 32,338 | 34,537 |
| `https://news.ycombinator.com` | `innerText` | 1.74 | 3,832 | 4,349 |
| `https://news.ycombinator.com` | JSON DOM summary | 3.22 | 12,179 | 13,748 |

- Navigation: fixture 22.26 ms, `example.com` 116.12 ms, HN 904.34 ms; `browsingContext.create` 48.48 ms; `browsingContext.captureScreenshot` via BiDi on the same pages: 69,047 B / 20.34 ms (fixture), 72,037 B / 63.72 ms (example), 143,697 B / 15.79 ms (HN).
- **vs screenshot baseline** (~35.5 KB PNG, ~40–45 ms via gateway): a structured DOM summary is **~1–3 ms and 1–14 KB** on these pages (HN `innerText` 4.3 KB wire, `dom_summary` 13.7 KB wire) — ~10–30× faster and ~2.5–8× smaller than the PNG, with no image-token cost. **Feasible with no image change and no app/worker code change in this probe**, but requires wiring the launch flag and a worker observe path in a follow-up (not done here).


## Observe-vs-screenshot A/B — 2026-12-29 (desktop Firefox, spike prototype)

Follow-up to the Firefox baseline + BiDi probe (`.pi/plans/observe-vs-screenshot-ab.md`): does giving the model structured page text (desktop `GET /v1/sessions/{id}/observe` → Firefox BiDi `script.evaluate` innerText, capped 12,000 chars) reduce turns/tokens/wall vs screenshots only? Raw JSON: [`benchmarks/observe-ab-2026-12-29.json`](benchmarks/observe-ab-2026-12-29.json). Harness: `scripts/bench-observe-ab.py` (headless `pi --mode json`, local `@useapron/mcp` build, temp agent dir, local fixture HTTP server, per-run random facts below the fold in a ~24 KB page) — prototype code + harness were evaluated on the spike branch and reverted (archived in a git stash), not merged.

- Task (same prompt both arms): lease desktop + workspace, open fixture URL, read codename/budget/deadline, write `/home/agent/work/finding.txt` via GUI terminal, export, recycle, report facts. Artifact + final answer verified per run; fresh workspace/lease each run; arm order alternating; model `openrouter/deepseek/deepseek-v4.1-flash-1214`; 3 repeats per arm; 240s timeout, 60s stall watchdog (no run needed an infra retry; attempt=1 for all).
- **Arm A:** screenshot-only (Apron MCP desktop tools; `computer_observe` excluded).
- **Arm B:** same tools + `computer_observe` (desktop text observe; screenshots still allowed).
- Spike prototype (evaluated on `spike/firefox-baseline-bidi-probe`, then reverted; archived in git stash): Firefox launched with `--remote-debugging-port 9222`; worker `GET /observe` desktop via stdlib BiDi WebSocket client (`server/bidi_observe.py`); gateway `max_chars` passthrough; client/MCP desktop observe text result.

| Arm | Run | OK | Turns | Tools | Shots | Observe | Total tokens | Wall (s) |
|---|---|---|---:|---:|---:|---:|---:|---:|
| A | r1 | yes | 13 | 12 | 4 | 0 | 114,603 | 29.7 |
| A | r2 | yes | 13 | 12 | 4 | 0 | 121,571 | 30.4 |
| A | r3 | yes | 16 | 15 | 5 | 0 | 162,086 | 44.0 |
| B | r1 | yes | 10 | 9 | 1 | 1 | 104,892 | 25.9 |
| B | r2 | **no** | 12 | 11 | 4 | 1 | 125,622 | 28.6 |
| B | r3 | yes | 11 | 10 | 1 | 2 | 140,506 | 24.7 |

| Arm | Success | Turns (median [min..max]) | Tools (median) | Shots (median) | Observe (median) | Total tokens (median [min..max]) | Wall s (median [min..max]) |
|---|---|---:|---:|---:|---:|---:|---:|
| **A** screenshot-only | 3/3 | 13 [13..16] | 12 | 4 | 0 | 121,571 [114,603..162,086] | 30.4 [29.7..44.0] |
| **B** + text observe | 2/3 | 11 [10..12] | 10 | 1 | 1 | 125,622 [104,892..140,506] | 25.9 [24.7..28.6] |

- **B median turns −15%, wall −15%, tokens +3%** (vs A). Per-run B tokens were lower in 2/3 runs (104,892 / 140,506 vs A 114,603–162,086) but the median was slightly higher; B used fewer screenshots (1 vs 4 median) and 1–2 observe calls.
- **B r2 failure:** the model ended its turn early with final text “Confirmed visually. Now opening a terminal to write the file.” after 11 tools — no `finding.txt`, no export/recycle (harness cleaned up). Not an infra error; a model control failure on the text-heavy task.
- **Decision (pre-registered rule): do NOT add desktop observe to the seat default and do NOT switch browsers for observation.** The bar was: success not worse AND median tokens or turns down ≥25% with wall not worse >25%. Success was worse (2/3 vs 3/3), tokens +3%, turns only −15%. Kill criterion #2 applies: observation alone does not justify switching to Chromium. Keep screenshot-only; the desktop observe prototype stays on the spike branch (not promoted).
- Caveats: n=3 per arm (small; single fixture task; one model); B still took screenshots (1–4) — it didn’t fully rely on text; fixture page is plain HTML text (no canvas/dynamic UI); provider stream stalls were handled by the harness timeout/retry but none of the recorded runs used a retry. Chromium measurements (steps 2–3) remain unbuilt — revisit only for site compatibility/RSS reasons, not observation.
