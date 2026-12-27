# Binding any agent / model to Apron

Inference stays **outside** this project. Your agent leases a seat, loops (screenshot → model → action), then soft-releases (or recycles when the job is done).

Stable gateway paths, status codes, and compatibility freeze: **[docs/v1.md](docs/v1.md)**.

Bind with **curl** (below), raw HTTP, [`@useapron/client`](packages/client) (§6), the seat facade/loop [`@useapron/seat`](packages/seat) (§7 — prefer `runSeatSession`), or the stdio MCP server [`@useapron/mcp`](packages/mcp) (§8). Curl alone is enough for the OSS golden path.

Default display (desktop): **1280×800**. Gateway: `http://localhost:9000` (Compose).

Seat **kind** (inventory JSON via `WORKER_INVENTORY_PATH`): `desktop` (default) or `phone`. Optional inventory `provider` (e.g. `phone-harness`) marks a cloud phone seat — same `kind: phone` lease for agents; gateway provisions ADB + `watch_url`. `POST /v1/sessions` body field `kind` selects the pool; omit it for desktop. Lease response includes `kind` and `seat_id`.

**Phone selection:** `{"kind":"phone"}` claims **cloud** seats only (inventory `provider` set), then phone **lease-burst** if `PHONE_BURST_MAX>0`. Physical phones are opt-in: register/bind via ops, then pin with `"seat_id"`. `job_id` still reattaches a parked seat of either flavor. Exact pin errors: `404` / `400` / `409` (`seat_not_found` / `seat_kind_mismatch` / `seat_busy`). Full model: [`.cursor/plans/phone_seat_flows_8a1a7577.plan.md`](.cursor/plans/phone_seat_flows_8a1a7577.plan.md).

**Register physical (ops):** `POST /v1/devices/register` with `{"connect":"ip:5555"}` (or `serial`) binds the first free unbound physical seat and returns `{seat_id, bound_serial, vnc_url}` for the agent pin. Optional `"seat_id"` rebinds that seat. If none are free and `PHONE_WARM_SPAWN_MAX>0` with `SEAT_BURST_BACKEND=k3s`, spawns a **warm reserved** phone worker (`warm_spawned`, survives recycle) then binds. Tear down with `POST /v1/devices/unregister` `{"seat_id":"phone-warm-…"}` (inventory seats: `/v1/seats/{id}/unbind` only).

**Relay OS:** can bind with HTTP, `@useapron/client`, or `@useapron/seat` (this repo). Client migration: [`.cursor/plans/ts_client_sdk.plan.md`](.cursor/plans/ts_client_sdk.plan.md); seat loop: [`.cursor/plans/seat_loop_sdk.plan.md`](.cursor/plans/seat_loop_sdk.plan.md). Policy packs / Desk notes: **Relay OS → Downstream bind notes** in [`AGENTS.md`](AGENTS.md).

## Lease vs park vs recycle

| Concept | What it means |
|---------|----------------|
| **Lease** | Exclusive input claim on a worker (`POST /v1/sessions`, optional `kind`). |
| **Park** | Soft `DELETE` — drop the claim, **keep Firefox warm** for the same `session_id` / `job_id`. Worker is not free for other jobs. |
| **Acquire / reattach** | Take the claim again: `POST …/acquire` (by `session_id`) or `POST /v1/sessions` with the same `job_id`. |
| **Recycle** | Wipe Firefox and free the worker: `DELETE …?recycle=true` or `POST …/recycle`. Also happens after parked idle (`PARKED_TTL_SEC`, default 1800s). |

Lease TTL expiry **parks** (does not wipe). Use recycle when the job is truly finished so the next unrelated lease gets a clean browser.

Workers use a dedicated `relay-agent` Firefox profile; hard `/session/reset` (recycle) wipes the whole profile (cookies, history, localStorage) and rewrites the bundled `user.js` so session-restore artifacts and prior-lease data do not leak, and “Restore Session” does not appear (a restored `preserve_state` snapshot reopens tabs via `startup.page=3` instead). Firefox starts **lazily on each fresh desktop lease** (`POST /session/begin`, ~2–4 s cold start): a freshly leased seat's Watch shows the bare desktop until `begin` finishes (free seats have no live Watch token), and `/session/reset` leaves Firefox stopped.

## 1. Auth

```bash
export COMPUTER_API_TOKEN=dev-token
export GW=http://localhost:9000
export AUTH="Authorization: Bearer $COMPUTER_API_TOKEN"
```

## 2. Lease → act → soft release

```bash
# Lease (kind defaults to desktop; use "phone" when a phone seat exists)
SESSION=$(curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"agent_id":"demo","job_id":"demo-job","ttl_sec":600,"kind":"desktop"}' \
  "$GW/v1/sessions")
echo "$SESSION" | jq .
SID=$(echo "$SESSION" | jq -r .session_id)
VNC=$(echo "$SESSION" | jq -r .vnc_url)
echo "Watch: $VNC kind=$(echo "$SESSION" | jq -r .kind) seat=$(echo "$SESSION" | jq -r .seat_id)"

# Screenshot (base64 PNG in .image)
curl -s -H "$AUTH" "$GW/v1/sessions/$SID/screenshot" | jq -r .image | head -c 64
echo …

# Focus Firefox address bar and open a URL
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"type":"key","text":"ctrl+l"}' \
  "$GW/v1/sessions/$SID/action"
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"type":"type","text":"https://example.com"}' \
  "$GW/v1/sessions/$SID/action"
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"type":"key","text":"Return"}' \
  "$GW/v1/sessions/$SID/action"

# Heartbeat if the job is long
curl -s -H "$AUTH" -X POST "$GW/v1/sessions/$SID/heartbeat"

# Soft release — parks the warm desktop (tabs/cookies kept)
curl -s -H "$AUTH" -X DELETE "$GW/v1/sessions/$SID"
# → { "ok": true, "session_id": "...", "parked": true }
```

### Seat utilities (desktop only)

Kimoyo toolbox on the leased desktop (`UTILITY_TOOLS=1` on the worker). Files stay under `SEAT_WORK_DIR` (default `/home/agent/work`) — the **seat work dir** (hot, wiped on recycle). Hard ceiling: `SEAT_WORK_MAX_BYTES` (default 256 MiB); `utility run` and seed refuse with **413** when over. Durable **workspaces** live on the gateway (`/v1/workspaces`); move materials with `POST /v1/sessions/{id}/workspace/export` and `…/import`. Export with `workspace_id` **mirrors** the seat (prunes durable files deleted on the desk); fork to keep a prior tree. Lease with `workspace_id` (desktop) starts a **background** import on a fresh free claim (`workspace_status=importing` on the lease response; wait for `ready` via heartbeat before utility/act). `workspace_auto_export: true` mirrors back into that same id on park/recycle. Optional `seat_work_max_bytes` picks a desk large enough for the backpack (or burst-injects `SEAT_WORK_MAX_BYTES` when warm seats are too small). Phone seats return **404** for utilities (and **400** if `workspace_id` is set on lease). Worker `/health` includes `seat_work: { used_bytes, max_bytes, ok }`; worker also exposes `/work`, `/work/export`, `/work/import`.

Also via [`@useapron/client`](packages/client) `execute({ type: "utility", … })` and [`@useapron/seat`](packages/seat) `decide` → `{ kind: "utility", utility: {…} }` (§6–7). Scripted HTTP demo: [`demos/utility_loop.py`](demos/utility_loop.py).

```bash
# Enable in .env then rebuild/restart workers: UTILITY_TOOLS=1

# Discover tools
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"op":"search","query":"resize image"}' \
  "$GW/v1/sessions/$SID/utility" | jq .

# Schema for one tool
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"op":"describe","tool":"image-resize"}' \
  "$GW/v1/sessions/$SID/utility" | jq '.result.name, .result.input_schema'

# Run (no input file needed)
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"op":"run","tool":"kebab-case","argv":["Hello World"]}' \
  "$GW/v1/sessions/$SID/utility" | jq .

# Run with seat-work-relative paths (drop files into SEAT_WORK_DIR first)
# curl … -d '{"op":"run","tool":"image-resize","args":{"input":"photo.jpg","width":800}}'
```

### Session recording (optional journal) + video

The `record: true` **journal** is screenshot / observe / action / utility events + PNG frames on the gateway volume. The `record_video: true` **video** is a worker-side `ffmpeg -f x11grab` capture of the seat screen (desktop only; `RECORD_VIDEO_FPS` default 10, hard caps `RECORD_VIDEO_MAX_SEC` 600 / `RECORD_VIDEO_MAX_BYTES` 256 MiB). Both survive park/recycle; expire via `RECORDING_TTL_SEC` (default 7d), **not** `PARKED_TTL_SEC`. When both are on they share one recording id; video-only leases create a video-only entry. One MP4 per leased interval (park ends the segment; `acquire` starts a new one).

```bash
# Lease with journal + seat video on (or set RECORD_SESSIONS_DEFAULT=1 for the journal)
SESSION=$(curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"agent_id":"demo","job_id":"demo-job","record":true,"record_video":true}' \
  "$GW/v1/sessions")
SID=$(echo "$SESSION" | jq -r .session_id)
echo "$SESSION" | jq -r '.recording, .record_video'   # true, true

curl -s -H "$AUTH" "$GW/v1/sessions/$SID/screenshot" >/dev/null
curl -s -H "$AUTH" -X DELETE "$GW/v1/sessions/$SID"

# Past sessions (after park/recycle)
curl -s -H "$AUTH" "$GW/v1/recordings?job_id=demo-job" | jq .
curl -s -H "$AUTH" "$GW/v1/recordings/$SID" | jq '.meta, (.events|length), .video'
# Frame file (name from events[].frame, e.g. 000001.png):
# curl -s -H "$AUTH" -o frame.png "$GW/v1/recordings/$SID/frames/000001.png"
# Screen video (latest leased interval; ?segment=N for earlier ones):
# curl -s -H "$AUTH" -o seat.mp4 "$GW/v1/recordings/$SID/video"
```

When the pool has no **free** workers of the requested `kind` (parked seats do not count as free), `POST /v1/sessions` returns **503** — retry, acquire an existing park, or wait for recycle / parked TTL.

### Watch (human HITL — desktop vs phone)

`vnc_url` from a lease response is the human Watch link. **Treat it as a secret capability and never log it** (gateway/watch-server logs redact the token; proxy access logs may still record the query).

- **Desktop — token-auth, view-only by default.** The leased `vnc_url` carries a short-lived per-lease view token (`token=…&expires_at=…` appended to the inventory URL, preserving existing query params; also returned as `vnc_token` / `vnc_token_expires_at` on `LeaseResponse`). It rotates on `acquire` / reattach and is revoked on park, recycle, lease-TTL expiry, and the parked-idle sweep — the open page switches to `Lease ended` and active viewer sockets drop. `GET /v1/seats` shows tokenless `vnc_url`s for free/parked seats (leased desktops add `vnc_token_expires_at`, `vnc_control_code_expires_at`, `vnc_control_until`).
- **Control is arm → code, entered in the overlay.** The view token can never enable control. Arm a one-time code with the authenticated API, show it to the human, and have them enter it under **Take control** in the Watch overlay (interactive for `ttl_sec`, default 300, 30–3600; auto-reverts to view-only on timeout, release, or lease end):

```bash
# Arm a control code (shown ONCE in the response — never log or persist it)
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"enabled":true,"ttl_sec":300}' \
  "$GW/v1/sessions/$SID/watch-control" | jq '{control_code, expires_at, code_expires_at}'

# Revoke armed or active control now
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"enabled":false}' "$GW/v1/sessions/$SID/watch-control"
```

  Arm errors: **404** unknown/expired or cross-tenant session; **400** `watch_control_desktop_only`; **502** `watch_control_push_failed` (fail-closed). Single-use activation, code TTL, and failed-attempt rate limiting are enforced worker-side.
- **Phone — unchanged.** Physical scrcpy-web (`/watch.html?udid=`) and cloud provider `watch_url` are static-URL, read-only HITL with no per-lease token (documented follow-up); drive the phone via `POST …/action` or the physical device.
- **MCP / client helpers:** `@useapron/mcp` ≥0.4.1 strips `token` / `expires_at` from parked `vnc_url` values (`apron_park` / `apron_status`); leased URLs pass through as-is. There is no MCP tool for `watch-control` yet — call the gateway API. Full contract: [`docs/v1.md`](docs/v1.md) **Desktop Watch (noVNC) auth**.

## 3. Serial leases (same job)

Keep the desktop across claim gaps (HITL pause, staged steps):

```bash
# … after soft DELETE above …

# Option A — same session_id
SESSION=$(curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"ttl_sec":600}' \
  -X POST "$GW/v1/sessions/$SID/acquire")
echo "$SESSION" | jq .

# Option B — same job_id (reattaches the parked desktop)
SESSION=$(curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"agent_id":"demo","job_id":"demo-job","ttl_sec":600}' \
  "$GW/v1/sessions")
SID=$(echo "$SESSION" | jq -r .session_id)

# … more act/screenshot …

# Job finished — wipe Firefox and free the worker
curl -s -H "$AUTH" -X DELETE "$GW/v1/sessions/$SID?recycle=true"
# or: curl -s -H "$AUTH" -X POST "$GW/v1/sessions/$SID/recycle"
```

Mid-lease wipe without releasing: `POST /v1/sessions/$SID/reset`.

## 4. Agent loop (pseudocode)

```
session = POST /v1/sessions   # optional job_id for reattach
try:
  while not done:
    if need_to_yield_claim:          # HITL / pause
      DELETE /v1/sessions/{id}       # park
      # later: POST …/acquire  or  POST /v1/sessions { job_id }
    shot = GET  .../screenshot
    decision = your_model(shot, tools)
    if decision is tool call:
      map tool → POST .../action
    POST .../heartbeat periodically
finally:
  DELETE /v1/sessions/{id}?recycle=true   # job done
```

OpenAPI live docs: `$GW/docs` · schema: `$GW/openapi.json`

## 5. Tool schemas (drop into your host)

| File | Use when |
|------|----------|
| [`schemas/openai-tools.json`](schemas/openai-tools.json) | OpenAI / compatible `tools` function calling |
| [`schemas/anthropic-computer-use.json`](schemas/anthropic-computer-use.json) | Map Anthropic-style `action` names → gateway bodies |

OpenAI-shaped tools expose only the `function` objects to the model; use each tool’s `http` hint in your executor.

Example executor mapping (desktop + shared):

| Tool / Anthropic action | Gateway |
|-------------------------|---------|
| `computer_screenshot` / `screenshot` | `GET .../screenshot` |
| `computer_click` / `left_click` | `{ "type":"click", "x", "y" }` |
| `computer_type` / `type` | `{ "type":"type", "text" }` |
| `computer_key` / `key` | `{ "type":"key", "text" }` |
| `computer_scroll` / `scroll` | `{ "type":"scroll", "direction", "amount" }` |
| `computer_open_url` / `open_url` | `{ "type":"open_url", "text":"https://…" }` (desktop: ctrl+l → type → Return; optional `settle_ms`) |

Desktop `key` `text` is an xdotool key/chord (`ctrl+l`, `alt+Left`); the worker normalizes common aliases (`enter`→`Return`, `esc`→`Escape`, `tab`, `space`, `backspace`, `delete`, arrows, `home`/`end`, `pageup`/`pagedown`), including inside chords (`ctrl+enter` → `ctrl+Return`). All action payloads accept an optional `settle_ms` (0–5000) — the worker waits that long before returning so the next screenshot sees the settled UI.

### Phone actions (lease `kind: "phone"`)

Coordinates are **screenshot pixels** (device-reported size, e.g. 1080×2340). Prefer phone tools when the seat is a phone; desktop chords like `ctrl+l` do not apply.

| Tool / action | Gateway body |
|---------------|--------------|
| `computer_click` / `tap` | `{ "type":"tap", "x", "y" }` (alias: `click`) |
| `computer_long_press` | `{ "type":"long_press", "x", "y", "duration_ms"? }` |
| `computer_swipe` | `{ "type":"swipe", "x1", "y1", "x2", "y2", "duration_ms"? }` |
| `computer_scroll` | `{ "type":"scroll", "direction", "amount"? }` (mid-screen swipe) |
| `computer_type` | `{ "type":"type", "text" }` (ADB `input text`; limited special chars) |
| `computer_key` | `{ "type":"key", "text":"back"\|"home"\|"recents"\|… }` |
| `computer_launch` | `{ "type":"launch", "package"? , "uri"? }` |
| observe (HTTP) | `GET .../observe` → `{ image, elements[{ref,text,content_desc,bounds,center,clickable,…}] }` |
| tap by ref | `{ "type":"tap", "ref":"e3" }` (re-dumps tree; prefers `resource-id` refs when unique) |

### Bind your own phone to a seat (physical)

Compose mounts host `~/.android` into `phone-1` and `scrcpy-web`. The human taps **Allow** / **Authorize this computer** once when that adb key first appears (USB or Wireless debugging). After that, Desk or curl can rebind without recreating containers. Bind is refused while the seat is **leased**, and refused entirely on **cloud** seats (`provider` set).

```bash
SEAT=phone1   # id from GET /v1/seats
# Fleet glance: which physical seats have a live handset?
curl -s -H "$AUTH" "$GW/v1/seats" | jq '{physical_phones, seats: [.seats[] | select(.kind=="phone") | {id, device_ready, device_state, bound_serial}]}'
# Single-seat preflight before lease pin:
curl -s -H "$AUTH" "$GW/v1/seats/$SEAT/device" | jq '{bound_serial, selected}'
curl -s -H "$AUTH" "$GW/v1/seats/$SEAT/devices" | jq .

# Wireless debugging (first time on this host's keys):
# Phone → Pair device with pairing code → use that host:port + 6-digit code
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"connect":"192.168.1.20:37123","code":"123456"}' \
  "$GW/v1/seats/$SEAT/pair" | jq .

# Then bind with the main Wireless debugging IP & port (not the pairing port)
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"connect":"192.168.1.20:5555"}' \
  "$GW/v1/seats/$SEAT/bind" | jq '{ok, bound_serial, vnc_url, hint}'

# Or USB serial already visible to adb
# curl -s -H "$AUTH" -H 'Content-Type: application/json' \
#   -d '{"serial":"R5CY53CAB6N"}' "$GW/v1/seats/$SEAT/bind" | jq .

# If ok=false / unauthorized: pair again or tap Allow, then retry bind.
# Lease vnc_url includes ?udid=… so Watch opens that device.
```

### Cloud phone (Phone Harness) dogfood

Inventory seat with `"provider": "phone-harness"` (see `gateway/workers.with-phone-cloud.json`). Agents still lease `kind: "phone"` — no agent API change. Soft park keeps billing; recycle tears down the harness session.

```bash
# .env: COMPOSE_PROFILES=phone-cloud
#       WORKER_INVENTORY_FILE=./gateway/workers.with-phone-cloud.json
#       PHONE_HARNESS_API_KEY=pck_…
# docker compose up --build -d

curl -s -H "$AUTH" "$GW/v1/seats" | jq '.seats[] | {id, kind, provider, state, vnc_url, ephemeral, warm_spawned, bound_serial}'

# kind=phone without seat_id → cloud only (skips free physical seats).
SESSION=$(curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"kind":"phone","agent_id":"cloud-demo","ttl_sec":600}' \
  "$GW/v1/sessions")
echo "$SESSION" | jq '{session_id, seat_id, kind, vnc_url}'
SID=$(echo "$SESSION" | jq -r .session_id)
# expect seat_id=phone-cloud1 (or phone-burst-* when PHONE_BURST_MAX>0 and reserved cloud is full)
# Open .vnc_url in a browser — provider watch_url (view-only). No Allow prompt.

curl -s -H "$AUTH" "$GW/v1/sessions/$SID/observe" | jq '{geometry, element_count}'
curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"type":"key","text":"home"}' \
  "$GW/v1/sessions/$SID/action"

# Soft park (cloud session kept):
# curl -s -H "$AUTH" -X DELETE "$GW/v1/sessions/$SID"
# Job done — teardown cloud + free seat (stops billing):
curl -s -H "$AUTH" -X DELETE "$GW/v1/sessions/$SID?recycle=true"
```

Adding another ADB+watch cloud vendor: implement `CloudPhoneProvider` in `gateway/providers/`, register it, extend `KNOWN_CLOUD_PROVIDERS`, set inventory `provider`.

### Physical phone — register then pin

```bash
# Compose profile phone (+ optional phone-cloud). Allow once on the device first.
REG=$(curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"connect":"192.168.178.65:5555"}' \
  "$GW/v1/devices/register")
echo "$REG" | jq '{seat_id, bound_serial, vnc_url, warm_spawned}'
SEAT=$(echo "$REG" | jq -r .seat_id)

# Agent / pipeline: pin the prepared physical phone (cloud default will not pick it otherwise)
SESSION=$(curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d "{\"kind\":\"phone\",\"seat_id\":\"$SEAT\",\"agent_id\":\"demo\",\"ttl_sec\":600}" \
  "$GW/v1/sessions")
SID=$(echo "$SESSION" | jq -r .session_id)
# Watch: open .vnc_url (scrcpy-web /watch.html?udid=… on :6083) — read-only HITL
echo "$SESSION" | jq '{session_id, kind, seat_id, vnc_url}'

# Warm-spawned seats only — destroy worker when the physical phone leaves the fleet:
# curl -s -H "$AUTH" -H 'Content-Type: application/json' \
#   -d "{\"seat_id\":\"$SEAT\"}" "$GW/v1/devices/unregister"
```

```bash
# Legacy: bind a known seat id, then lease with the same seat_id
# POST /v1/seats/phone1/bind  {"connect":"…"}
SESSION=$(curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"kind":"phone","seat_id":"phone1","agent_id":"demo","ttl_sec":600}' \
  "$GW/v1/sessions")
SID=$(echo "$SESSION" | jq -r .session_id)
echo "$SESSION" | jq '{session_id, kind, seat_id, vnc_url}'

# Vision + tree
OBS=$(curl -s -H "$AUTH" "$GW/v1/sessions/$SID/observe")
echo "$OBS" | jq '{geometry, element_count, sample: .elements[:3]}'

curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"type":"swipe","x1":540,"y1":1800,"x2":540,"y2":600,"duration_ms":350}' \
  "$GW/v1/sessions/$SID/action"

curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"type":"key","text":"home"}' \
  "$GW/v1/sessions/$SID/action"

curl -s -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"type":"launch","package":"com.android.settings"}' \
  "$GW/v1/sessions/$SID/action"
```

## 6. TypeScript client (`@useapron/client`)

Typed wrapper around the same `/v1` routes. **No LLM inside** — pass screenshots to your model, then `execute({ type: "action" | "utility", … })`.

Compatibility: client **0.1.x** (utility + lease `record` from **0.1.3**; lease `record_video` from **0.1.6**; lease `preserve_state` + `seat_state_status` from **0.1.8**) targets gateway OpenAPI **0.3.x+** / [`docs/v1.md`](docs/v1.md). Breaking `/v1` changes need a new API prefix or a client major bump.

```bash
npm install @useapron/client
# or from a sibling checkout: npm install ../apron/packages/client
```

```ts
import { ComputerEngine } from "@useapron/client";

const engine = new ComputerEngine({
  baseUrl: process.env.COMPUTER_GATEWAY_URL ?? "http://localhost:9000",
  token: process.env.COMPUTER_API_TOKEN,
  agentId: "demo",
});

const lease = await engine.execute({
  type: "lease",
  params: { job_id: "demo-job", ttl_sec: 600, record: true }, // + record_video: true for MP4
});
if (!lease.success) throw new Error(lease.error);

console.log("Watch:", engine.getVncUrl(), engine.getKind(), engine.getSeatId());

try {
  const shot = await engine.execute({ type: "screenshot", params: {} });
  // … pass shot.data?.image to your model …
  await engine.execute({
    type: "action",
    params: { action: { type: "key", text: "ctrl+l" } },
  });
  // Desktop only — worker UTILITY_TOOLS=1
  await engine.execute({
    type: "utility",
    params: {
      utility: { op: "run", tool: "kebab-case", argv: ["Hello Apron"] },
    },
  });
} finally {
  // Soft park: await engine.execute({ type: "release", params: {} });
  await engine.execute({ type: "recycle", params: {} });
}
```

Phone: `params: { kind: "phone" }` on lease, or `claimPhoneSeat(engine)`. Desktop helpers: `ComputerTaskRunner` + `navigateToUrl` / builtins. Package README: [`packages/client/README.md`](packages/client/README.md).

## 7. Seat loop (`@useapron/seat`)

Higher-level **observe → decide → act|utility** chassis on top of `@useapron/client`. Still **no LLM inside the loop** — you inject `decide` (vision model, heuristics, or a stub). Tool pick / arg fill after Kimoyo search are also host-side ports (see below).

| Layer | Package | Role |
|-------|---------|------|
| HTTP | `@useapron/client` | lease / screenshot / observe / action / utility / park |
| Loop | `@useapron/seat` | `runSeatSession` (happy path), `runSeatPolicyLoop` (injectable engine), timing, stuck guards |
| Brain | your code | `SeatDecider` + prompts (BYO) |
| Utility pick | `@useapron/seat` helpers | `rankUtilityTools` + `fillUtilityArgs` — inject ranker/filler (Jev factories or BYO) |

Seat depends on `@useapron/client` (`^0.1.3`) and re-exports `ComputerEngine` / `navigateToUrl` (+ useful payload types). Happy-path apps may `npm install @useapron/seat` alone; advanced hosts that already hold an engine keep importing client directly.

```bash
npm install @useapron/seat
# or: npm install @useapron/client @useapron/seat
```

```ts
import {
  defaultSeatTiming,
  runSeatSession,
  type SeatDecideInput,
  type SeatDecision,
} from "@useapron/seat";

async function decide(input: SeatDecideInput): Promise<SeatDecision> {
  // … send input.observation.imageBase64 to your vision model …
  // return { kind: "act", action: { type: "click", x: 100, y: 200 } };
  // return { kind: "utility", utility: { op: "run", tool: "kebab-case", argv: ["Hi"] } };
  if (input.iteration >= input.maxIterations) {
    return { kind: "done", reason: "max steps" };
  }
  return { kind: "done", reason: "stub" };
}

const result = await runSeatSession({
  baseUrl: process.env.COMPUTER_GATEWAY_URL ?? "http://localhost:9000",
  token: process.env.COMPUTER_API_TOKEN,
  goal: {
    text: "Find the pricing page",
    // optional: allowedUtilityOps: ["search", "describe", "run"],
  },
  decide: { decide },
  timing: defaultSeatTiming({ exitRateMu: 0 }),
  startUrl: "https://example.com", // optional → navigateToUrl after lease
  record: true, // optional journal on lease
  recycle: true, // wipe when finished (default soft-parks)
  maxIterations: 12,
});
console.log(result.stoppedReason, result.steps.length, result.vncUrl);
```

Phone: `leaseKind: "phone"` (default capture becomes observe). Optional stuck guards: `maxSameActionStreak`, `maxSameScreenStreak` (utility uses `utilityFingerprint`).

Injectable engine / custom lease: `runSeatPolicyLoop(engine, { …, captureObservation, reuseSession? })`. Package README: [`packages/seat/README.md`](packages/seat/README.md).

### 7a. Host-side utility rank + fill (0.1.5+)

After `utility.search` / `utility.describe`, pick a tool name and fill run args **outside** the gateway. Tool pick needs a ranker (Jev convenience or BYO). Apron does not embed a model.

```text
utility.search → candidates[]
        ↓
rankUtilityTools({ goal, tools, ranker })   ← UtilityToolRanker
        ↓
utility.describe → input_schema
        ↓
fillUtilityArgs({ goal, tool, schema, filler }) ← UtilityArgsFiller
        ↓
utility.run({ tool, args }) | need_human
```

| Port / factory | Role |
|----------------|------|
| `UtilityToolRanker` | `{ name, rank({ goal, tools }) }` → `{ tool, confidence, rationale? }` |
| `UtilityArgsFiller` | `{ name, fill({ goal, tool, schema }) }` → `{ args, confidence, missing[] }` |
| `createJevUtilityRanker` / `createJevUtilityArgsFiller` | TypeSafe SystemOne Choice (`JEV_API_KEY`) |
| `createHeuristicUtilityRanker` / `createHeuristicUtilityArgsFiller` | Degraded / tests only — not a product default |
| BYO | Implement the port; pass into `rankUtilityTools` / `fillUtilityArgs` (callback stub in [`packages/seat/README.md`](packages/seat/README.md) — no second vendor SDK in seat) |

Fail closed on low confidence or missing required args (`need_human`). Live demo: [`demos/utility-agent`](demos/utility-agent/) wires Jev factories (`npm run stress` for the golden matrix).

## 8. MCP server (`@useapron/mcp`)

Optional **stdio MCP adapter** over the same `/v1` routes, for MCP-native hosts (pi, Cursor, Claude Desktop). **Inference stays in the host** — the server never calls an LLM. One MCP process holds **one sticky lease** (matches the exclusive-lease model) with auto-heartbeat on by default, and remembers the parked `session_id` so a restarted host can `apron_acquire` it.

Computer tools keep the [`schemas/openai-tools.json`](schemas/openai-tools.json) names (`computer_*`); lifecycle and workspace ops use an `apron_` prefix. `computer_observe` is an MCP addition mirroring the client's phone observe (it is not in the OpenAI tool map). Full install / env / tool reference: [`packages/mcp/README.md`](packages/mcp/README.md).

### Install

pi:

```bash
pi mcp add apron -- npx -y @useapron/mcp
# or edit ~/.pi/agent/mcp.json
```

Cursor / Claude Desktop (`mcpServers`):

```json
{
  "mcpServers": {
    "apron": {
      "command": "npx",
      "args": ["-y", "@useapron/mcp"],
      "env": {
        "COMPUTER_GATEWAY_URL": "http://localhost:9000",
        "COMPUTER_API_TOKEN": "dev-token"
      }
    }
  }
}
```

### Environment

| Variable | Notes |
|----------|-------|
| `COMPUTER_GATEWAY_URL` | Required — gateway base URL (e.g. `http://localhost:9000`) |
| `COMPUTER_API_TOKEN` | Bearer token — **env only**, never a CLI flag (visible in `ps`); never logged |
| `APRON_AUTO_HEARTBEAT` | Auto-heartbeat while leased (default on); set `0` to disable |
| `APRON_ON_EXIT` | `park` (default) \| `recycle` \| `none` — exit policy on signals / stdin EOF / transport close (bounded ≤ 2s). Hosted templates set `recycle`; phone seats always recycle |
| `APRON_JOB_ID` | Optional stable `job_id` for cross-restart reattach. Default is a random per-process id — two host processes never share a seat or parked state |
| `APRON_STATE_DIR` | Persisted parked-session state with an explicit stable `job_id` (default `~/.apron/mcp`) |

`kind` and `agent_id` are **per-lease tool parameters** on `apron_lease`, not env vars — defaults are `desktop` and `apron-mcp`.

### Tools

| Group | Tools |
|-------|-------|
| Lifecycle | `apron_version`, `apron_lease`, `apron_heartbeat`, `apron_park`, `apron_acquire`, `apron_recycle`, `apron_reset`, `apron_status` |
| Desktop observe / act | `computer_screenshot`, `computer_click`, `computer_double_click`, `computer_right_click`, `computer_move`, `computer_type`, `computer_key`, `computer_scroll`, `computer_utility` |
| Phone observe / act | `computer_observe`, `computer_long_press`, `computer_swipe`, `computer_launch` (plus the shared `computer_*` tools above) |
| Workspaces | `apron_wait_workspace`, `apron_workspace_create`, `apron_workspace_list`, `apron_workspace_get`, `apron_workspace_fork`, `apron_workspace_export`, `apron_workspace_import` |

- `apron_lease` accepts `kind?`, `seat_id?`, `job_id?`, `agent_id?`, `ttl_sec?`, `record?`, `record_video?`, `workspace_id?`, `workspace_auto_export?`, `preserve_state?`, `seat_work_max_bytes?`, `workspace_timeout_ms?`. `record_video: true` (desktop) records the seat screen (worker ffmpeg) for each leased interval; fetch it from the gateway at `GET /v1/recordings/{id}/video` after park/recycle (`apron_status` reports `recording` / `record_video`). With `workspace_id` it waits **bounded** (default 30s, max 120s) for the async import and returns the resulting `workspace_status`; on timeout it returns `importing` plus a hint to call `apron_wait_workspace`. `preserve_state: true` is opt-in, desktop only, requires `workspace_id`: the gateway snapshots the Firefox profile (cookies, logins, open tabs) into the workspace's reserved `seat-state/` blob (artifact paths under `.seat-state/…` are reserved and never served) on recycle and on the parked-idle sweep (not on park), restoring it on the next fresh lease of that workspace; `apron_status` reports `preserve_state` and `seat_state_status` (`none|restoring|ready|error`). **Browser credentials are persisted (unencrypted at rest) for the workspace TTL** — only opt in deliberately. Fresh desktop claims start Firefox lazily after the gateway decides whether to restore (no boot-time Firefox on a free seat).
- `apron_recycle` passes the gateway recycle result through: `ok`, `recycled: true`, `session_id`, plus `seat_state_exported` and (on failure) `seat_state_error` when a `preserve_state` snapshot export was attempted. Parked `vnc_url` values returned by `apron_park` / `apron_status` omit per-lease `token` / `expires_at` query params; leased URLs are passed through unchanged.
- `apron_reset` resets the active lease's browser/session state (`POST /v1/sessions/{id}/reset`) without releasing the lease; it requires an active lease and is annotated destructive.
- `computer_screenshot` returns an **image content block** plus a short text block (session, kind, expires, workspace, and `screenshot_width` / `screenshot_height` plus `display_width` / `display_height` when the worker reports them). Optional `max_width` or `scale` (0–1) downscales the screenshot; click/type coordinates are always in the returned screenshot's pixel space and the worker maps them back to display pixels (1:1 when not downscaled). Screenshot **sparingly** — 1280×800 PNGs are token-heavy; text-only hosts use `computer_utility`. `computer_observe` returns an image block plus the trimmed UIAutomator `elements` JSON (desktop → clear phone-only error).
- Desktop-only (`computer_utility`) and phone-only (`computer_observe`, `computer_long_press`, `computer_swipe`, `computer_launch`) tools return a clear kind error on the wrong seat. Phone + `workspace_id` → **400**.
- stdout is JSON-RPC only; the server logs to **stderr**. On exit — SIGTERM/SIGINT, stdin EOF, or transport close — `APRON_ON_EXIT` applies (bounded ≤ 2s): `park` by default (seat stays warm), `recycle` in hosted templates, `none` for debugging; phone seats always recycle. Seat stickiness is per host process (random `job_id`); pin `seat_id` or pass a stable `job_id`/`APRON_JOB_ID` to resume across restarts. Call `apron_park` / `apron_recycle` explicitly when the job is done.
- Host timeout: pi's default per-request timeout is 60s. Cloud provisioning, lease-burst spawn, and workspace import can exceed it — prefer `apron_wait_workspace` / `workspace_timeout_ms` rather than assuming a hang. `apron_wait_workspace` and `apron_lease` (while waiting on a workspace import) send MCP `notifications/progress` updates when the host supplies a `progressToken`; hosts without one simply see the final result.

### Resume after park (workspace round-trip)

A durable workspace lets work outlive a lease: create one, lease with it attached, mirror it on park, then re-acquire the warm seat.

**Releasing:** `apron_park` = pause (warm; still holds a seat slot until `PARKED_TTL_SEC`; does not export or wipe the profile); `apron_recycle` = done (wipes state, frees the seat now; exports the Firefox profile when `preserve_state` is on). Announce which one you did; when in doubt, park and ask.

```text
apron_workspace_create { "label": "research" }           → workspace_id
apron_lease { "workspace_id": "ws_…", "workspace_auto_export": true }
  → waits for the import; act once workspace_status=ready
computer_screenshot → computer_click → computer_utility { "op": "run", … }
apron_park                                   # warm park; mirrors seat → workspace
apron_acquire                                # same warm seat, workspace still attached
  … continue work …
apron_recycle                                # mirrors once more, wipes + frees the seat
```

If the park expired past `PARKED_TTL_SEC`, `apron_acquire` returns `session not found or expired` — `apron_lease` again with the same `workspace_id` to import it into a fresh seat (call `apron_wait_workspace` while `workspace_status=importing`). The durable workspace survives recycle; inspect it with `apron_workspace_get` / `apron_status`.

## 9. Minimal Python bind

```python
import os, httpx

GW = os.environ.get("GW", "http://localhost:9000")
TOKEN = os.environ["COMPUTER_API_TOKEN"]
H = {"Authorization": f"Bearer {TOKEN}"}

with httpx.Client(base_url=GW, headers=H, timeout=60) as c:
    lease = c.post(
        "/v1/sessions",
        json={"agent_id": "py", "job_id": "py-job"},
    ).raise_for_status().json()
    sid = lease["session_id"]
    try:
        img = c.get(f"/v1/sessions/{sid}/screenshot").json()["image"]
        # … pass img to your model …
        c.post(
            f"/v1/sessions/{sid}/action",
            json={"type": "key", "text": "ctrl+l"},
        ).raise_for_status()
    finally:
        # Soft park: c.delete(f"/v1/sessions/{sid}")
        # Job done — wipe:
        c.delete(f"/v1/sessions/{sid}", params={"recycle": "true"})
```

## 10. Minimal fetch bind

```js
const GW = process.env.GW ?? "http://localhost:9000";
const auth = { Authorization: `Bearer ${process.env.COMPUTER_API_TOKEN}` };

const lease = await fetch(`${GW}/v1/sessions`, {
  method: "POST",
  headers: { ...auth, "Content-Type": "application/json" },
  body: JSON.stringify({ agent_id: "js", job_id: "js-job" }),
}).then((r) => r.json());

const sid = lease.session_id;
try {
  const { image } = await fetch(`${GW}/v1/sessions/${sid}/screenshot`, {
    headers: auth,
  }).then((r) => r.json());
  // … model …
  await fetch(`${GW}/v1/sessions/${sid}/action`, {
    method: "POST",
    headers: { ...auth, "Content-Type": "application/json" },
    body: JSON.stringify({ type: "click", x: 100, y: 200 }),
  });
} finally {
  await fetch(`${GW}/v1/sessions/${sid}?recycle=true`, {
    method: "DELETE",
    headers: auth,
  });
}
```

## 11. Ops tips

- Prefer `lease.api_base` from the lease response as the session prefix.
- Send `X-Job-Id` (or body `job_id`) so serial steps can reattach and logs correlate.
- Open `vnc_url` for human watch / HITL; do not expose worker `:8000` publicly. Desktop Watch is token-auth and view-only by default (control via `watch-control` code + overlay); never log `vnc_url` / `vnc_token` / control codes.
- `/health` and `/ready` report `free` / `leased` / `parked` — only **free** seats accept unrelated new leases.
- `GET /v1/seats` (auth) lists each worker with `id`, `kind`, `state`, `session_id`, `vnc_url`, `job_id` so operators can Watch / Acquire / Recycle abandoned parks without guessing ids. A leased desktop's `vnc_url` includes the per-lease `token`/`expires_at`; free and parked seats show tokenless URLs. After deploy, check `vnc_url`s match this environment (localhost vs `.hsv`).
- Inventory is selected by `WORKER_INVENTORY_FILE` in `.env`; gateway logs every seat at startup and refuses to start if the file mount is missing.
- Compose: `docker compose up --build` then bind against port **9000**.
