# Demo: pi + MCP — resume after park / shift handoff

Two agents, two MCP processes, one durable workspace. **Agent A** leases `desk1`, does real GUI work (types a note into the seat work dir through `xfce4-terminal`), **parks** so the workspace is mirrored, and its process ends. **Agent B** is a *fresh* `@useapron/mcp` process with clean sticky state: it leases `desk2`, attaches the same workspace, sees Agent A's `note.txt` in the manifest, **appends** to it from the GUI, forks the workspace, and recycles the seat.

The demo drives the exact MCP surface pi exposes to its model (`tools/list` + `tools/call`) — the only direct gateway HTTP calls are the optional seat lookup and the post-run recording video downloads (`GET /v1/recordings?job_id=…` → `GET /v1/recordings/{id}/video`).

Both agents lease with `record_video: true`, so each seat's screen is captured at the source by the worker (`ffmpeg -f x11grab`, 10 fps) and saved as a real MP4 (`demos/pi-mcp/.out/agentA.mp4`, `agentB.mp4`) alongside the PNG evidence.

## The pi walkthrough (agent host, no demo script)

Inference stays in the pi host; the Apron MCP server only relays tool calls to the gateway.

```bash
# 1. Build the MCP server (once)
cd packages/client && npm install && npm run build
cd ../mcp && npm install && npm run build        # → packages/mcp/dist/index.js

# 2. Register it with pi (absolute path to the built checkout)
pi mcp add apron -- node /abs/path/to/apron/packages/mcp/dist/index.js
#   or edit ~/.pi/agent/mcp.json:
#   "apron": { "command": "node", "args": ["/abs/path/.../packages/mcp/dist/index.js"],
#              "env": { "COMPUTER_GATEWAY_URL": "http://localhost:9000",
#                       "COMPUTER_API_TOKEN": "dev-token" } }

# 3. Confirm the stack is up
curl -sf http://localhost:9000/health
```

Then ask pi to run these steps (the tool names/args are the contract; the host decides when to act):

| # | Tool call | What to expect |
|---|-----------|----------------|
| 1 | `apron_workspace_create { "label": "demo-shift" }` | `id` → keep as `workspace_id` |
| 2 | `apron_lease { "kind": "desktop", "seat_id": "desk1", "workspace_id": "…", "workspace_auto_export": true, "record": true, "record_video": true }` | `session_id`, `seat_id=desk1`, `workspace_status=ready` (else `apron_wait_workspace`), `record_video=true` when worker ffmpeg is present |
| 3 | `computer_screenshot` | image block + session text block (screenshots are token-heavy — take one, not ten) |
| 4 | `computer_key { "key": "ctrl+alt+t" }` → `computer_type { "text": "echo part1-from-agent-A > /home/agent/work/note.txt" }` → `computer_key { "key": "Return" }` | xfce4-terminal opens, the note lands in `SEAT_WORK_DIR` |
| 5 | `apron_park` | `parked: true`; the workspace is mirrored on park (`workspace_auto_export`) |
| 6 | `apron_workspace_get { "workspace_id": "…" }` | manifest lists `note.txt` |
| 7 | **fresh pi session / new MCP process**: `apron_lease { "kind": "desktop", "seat_id": "desk2", "workspace_id": "…", "record_video": true, "workspace_timeout_ms": 60000 }` | `seat_id=desk2`, `workspace_status=ready` (else `apron_wait_workspace`), `record_video=true` |
| 8 | `apron_workspace_get { "workspace_id": "…" }` | the handoff: `note.txt` from Agent A is in the manifest (and imported into this seat's work dir) |
| 9 | `computer_key { "key": "ctrl+alt+t" }` → `computer_type { "text": "echo part2-from-agent-B >> /home/agent/work/note.txt" }` → `computer_key { "key": "Return" }` | appends the second line |
| 10 | `apron_workspace_export { "workspace_id": "…" }` | `note.txt` grew from 19 B to 38 B |
| 11 | `apron_workspace_fork { "workspace_id": "…", "label": "demo-shift-fork" }` | new workspace id, `forked_from` = the source, `note.txt` copied |
| 12 | `apron_recycle` | seat wiped + freed; both workspaces survive |
| 13 | (outside pi) `GET /v1/recordings?job_id=…` → `GET /v1/recordings/{id}/video` | download each agent's MP4; the manifest `video` block carries `bytes`, `duration_ms`, `fps` |

Between steps 4 and 5 (and 9 and 10) give the terminal a couple of seconds — the demo script uses 3 s to open the terminal and 1.5 s after `Return`.

## What the scripted driver does (`npm run demo`)

`src/run-demo.ts` spawns **two** `@useapron/mcp` child processes over the MCP SDK's `StdioClientTransport` (`node <repo>/packages/mcp/dist/index.js`), each with its own `APRON_STATE_DIR` under `.out/state/`, and asserts:

| Phase | Assertion |
|-------|-----------|
| A | `tools/list` exposes the lifecycle, desktop, and workspace tools (27 tools) |
| A1 | `apron_workspace_create` returns a durable workspace id (`demo-shift`) |
| A2 | `apron_lease` pinned `desk1`, attached the workspace, started a journal + `record_video`, import `ready` |
| A3 | `computer_screenshot` returns an `image/png` content block → saved to `demos/pi-mcp/.out/agentA.png` |
| A4 | GUI writes `note.txt` (19 B) via `xfce4-terminal` → `computer_screenshot` → `demos/pi-mcp/.out/agentA-terminal.png` (shows the typed command) |
| A5 | `apron_park` → `apron_workspace_get` manifest shows `note.txt` (auto-export mirror); `apron_status` says `parked` |
| A6 | `apron_recycle` frees the parked seat; the durable workspace still holds `note.txt` |
| B | fresh process: `tools/list` works and `apron_status` is `idle` (clean sticky state) |
| B1 | `apron_lease` on `desk2` with the same workspace + `record_video: true` → `ready` |
| B2 | `apron_workspace_get` manifest contains `note.txt` at 19 B — the handoff |
| B3 | `computer_screenshot` → `demos/pi-mcp/.out/agentB-before.png` |
| B4 | GUI appends `part2-from-agent-B` → `apron_workspace_export` shows `note.txt` at 38 B (both lines) |
| B4.5 | `cat note.txt` in the terminal → `computer_screenshot` → `demos/pi-mcp/.out/agentB-terminal.png` (shows both lines) |
| B5 | `apron_workspace_fork` → new id, `forked_from` = source, fork has `note.txt` at 38 B |
| B6 | `apron_recycle` → source and fork both survive recycle with the 38 B `note.txt` |
| Video | downloads `agentA.mp4` / `agentB.mp4` from the gateway; each recorded video is asserted to be a non-trivial MP4 (`ftyp` + > 10 KB). Absence is tolerated gracefully (worker without ffmpeg / `record_video` off → info note, no failure) |

The GUI steps have a small retry loop (up to 3 attempts, re-sending the terminal command if the workspace does not show the expected byte count) so a slow terminal spawn does not fail the run. Any failed check prints `[FAIL] <check> — <detail>`, the last stderr lines of the MCP server processes, recycles whatever lease is left, and exits non-zero. One `APRON_DEMO_SEAT_A=desk-nope` run is enough to see the failure shape.

Seat selection: `GET /v1/seats` → the first two `kind=desktop` seats, so `desk1` → Agent A and `desk2` → Agent B on the default inventory. Override with `APRON_DEMO_SEAT_A` / `APRON_DEMO_SEAT_B`. After the run the script lists each job's recordings and downloads the MP4 (`GET /v1/recordings/{id}/video`) into `.out/`.

## Prerequisites

```bash
# Repo root
cp -n .env.example .env          # COMPUTER_API_TOKEN=dev-token
docker compose up --build -d     # desktop image now includes ffmpeg (video capture)
curl -sf http://localhost:9000/health

# MCP server built (the demo spawns this file)
cd packages/client && npm install && npm run build
cd ../mcp && npm install && npm run build
```

`UTILITY_TOOLS` is not required. Two free desktop seats (`desk1`, `desk2` in `gateway/workers.json`) are.

## Setup

```bash
cd demos/pi-mcp
cp -n .env.example .env          # optional: repo-root .env is loaded as a fallback
npm install
npm run typecheck
```

## Run

```bash
npm run demo                     # build + run the scripted driver
# or: node dist/run-demo.js
```

A passing run prints `RESULT: PASS — 42 checks`, the workspace ids, the artifact list, the screenshot paths, and the downloaded video paths; it exits `0`. Failures exit `1`.

## Acceptance evidence

- `apron_workspace_get` manifest before Agent B acts: `note.txt` (19 B) — Agent A's GUI-written file, mirrored by `workspace_auto_export` on park.
- `apron_workspace_export` after Agent B's GUI append: `note.txt` (38 B) = `part1-from-agent-A\npart2-from-agent-B\n` (the manifest carries sizes, not bytes; the byte count is the content assertion).
- Fork manifest: new workspace id, `forked_from` = source id, `note.txt` (38 B) — both survive `apron_recycle`.
- Screenshots for a human: `demos/pi-mcp/.out/agentA.png` (before), `agentA-terminal.png` (the note written), `agentB-before.png` (resumed on desk2), `agentB-terminal.png` (`cat note.txt` showing both lines).
- **Screen video evidence:** `demos/pi-mcp/.out/agentA.mp4` (the whole Agent A leased interval: terminal opens, note is typed) and `agentB.mp4` (Agent B's interval: handoff note typed, `cat note.txt`). Play with `open demos/pi-mcp/.out/agentA.mp4` (macOS) / `mpv` / VLC. Each is a real H.264 MP4 captured inside the worker (10 fps, `RECORD_VIDEO_FPS`), not a screenshot slideshow; the recording manifest at `GET /v1/recordings/{session_id}` shows the `video` block (`bytes`, `duration_ms`, `fps`, `segment`).
- **Live watch:** every desktop lease carries a noVNC `vnc_url` with a per-lease view token (printed as `live watch (noVNC): …` during the run — treat it as a secret and never paste it into shared logs). Open it in a browser while the demo runs to stream the seat in real time; it is **view-only by default**, so drive the seat through the gateway action API. To interact via HITL, arm a one-time code with `POST /v1/sessions/{id}/watch-control` and enter it in the Watch overlay.
- Recording journal for Agent A's lease (`record: true`) survives park/recycle: `GET /v1/recordings/{session_id}`.

## Env

| Variable | Default | Notes |
|----------|---------|-------|
| `COMPUTER_GATEWAY_URL` | `http://localhost:9000` | Passed to both MCP child processes |
| `COMPUTER_API_TOKEN` | — | Required; `demos/pi-mcp/.env` or repo-root `.env` |
| `APRON_MCP_SERVER_ENTRY` | `<repo>/packages/mcp/dist/index.js` | Built MCP server both agents spawn |
| `APRON_DEMO_SEAT_A` / `APRON_DEMO_SEAT_B` | first two desktop seats | Pin seats explicitly |
| `SEAT_WORK_DIR` | `/home/agent/work` | Must match the worker's `SEAT_WORK_DIR` |

See [`.env.example`](.env.example).

## Notes and limits

- **Parked seats keep their workspace attach.** Re-leasing a seat that was left *parked* reattaches its old session (and ignores the new `workspace_id`) until `PARKED_TTL_SEC`. That is why Agent A recycles its parked seat after the handoff assertions: the demo's state lives in the durable workspace, not in the warm seat.
- **GUI route.** XFCE binds `<Primary><Alt>t` to `exo-open --launch TerminalEmulator`, so `computer_key { key: "ctrl+alt+t" }` + `computer_type` + `Return` is deterministic on the Compose worker image. A fresh worker opens one terminal; a retry opens another and focus follows it.
- **No artifact-read MCP tool.** `apron_workspace_get` lists paths and byte sizes, so the content assertion is the exact expected byte count of both `echo` lines (`19` → `38`).
- **Video is one MP4 per leased interval.** Park ends the segment and the downloaded file is the latest interval (if Agent A's GUI retry re-acquired the seat, the segment for the successful attempt is the newest). `GET /v1/recordings/{id}/video?segment=N` fetches earlier segments if present. Video capture is desktop-only and non-fatal: a worker image without `ffmpeg` still passes every check, just without `.mp4` files.

## Stretch goals

- **Parallel halves.** Run two MCP processes with different `job_id`s and fork the workspace before branching so both keep the 19 B handoff note; compare manifests afterwards.
- **HITL.** Open the lease `vnc_url` (`http://localhost:6081/vnc.html?…`) while Agent A is leased or parked and watch the terminal step live; intervene through `POST /v1/sessions/{id}/action` (same path as the agent), not into the VNC canvas.
- **Phone seat.** `apron_lease { "kind": "phone" }` (+ `computer_observe`) for the same handoff shape. Durable workspaces are desktop-only (`workspace_id` + `kind: "phone"` → HTTP 400), so a phone seat carries state in app storage, not in a workspace.
