# Changelog

## Unreleased

- `@useapron/mcp` **0.3.0**: desktop `computer_open_url` tool (address bar → type → Return, optional `settle_ms`); optional `settle_ms` (0–5000) on desktop action tools; screenshot info includes `screenshot_width`/`screenshot_height` with the 1:1 pixel coordinate contract; clearer input schemas (coordinates, key param/aliases, type-vs-Return). Worker/gateway support for `open_url`, `settle_ms`, key aliases, and screenshot dimensions ships in runtime `v0.6.0`.

- `@useapron/client` **0.1.7**: additive `settle_ms?: number` on `ComputerActionPayload` (matches the `settle_ms` action delay on the gateway/worker).

## [v0.6.0] — Input ergonomics + session video

- **Input ergonomics**: desktop `open_url` action (address bar → type → Return; MCP `computer_open_url`); optional `settle_ms` on every action payload (0–5000 ms, desktop + phone) so the next screenshot sees the settled UI; key alias normalization in the desktop worker (`enter`→`Return`, `esc`→`Escape`, `tab`, `space`, `backspace`, `delete`, arrows, `home`/`end`, `pageup`/`pagedown`, including chords); `/screenshot` returns `width`/`height` (MCP reports `screenshot_width`/`screenshot_height`) with an explicit 1:1 pixel coordinate contract.
- **Gateway reattach fixes**: reattach yields to `seat_id` pin, a different `workspace_id`, or `new_seat: true`; strict tenant match (`slot.tenant_id == tenant_id`).
- `@useapron/mcp` **0.2.0**: `APRON_ON_EXIT=park|recycle|none` (default `park`; phone seats always recycle) applied on signals, stdin EOF, and transport close; default `job_id` is now a random per-process id (`mcp-<16 hex>`) — conversations no longer share a seat or parked state; explicit `APRON_JOB_ID` / `job_id` restores cross-restart resume; prompts/descriptions carry the park-vs-recycle decision model and the workspace golden recipe.
- **Benchmarks**: `scripts/bench-cua.py` plumbing + scripted e2e harness, baseline tracked in `docs/benchmarks.md` (open_url flow: 16 → 13 tool calls).
- **Session video recording** (`record_video: true` on `POST /v1/sessions`; desktop): worker-side `ffmpeg -f x11grab` capture (10 fps default, `RECORD_VIDEO_MAX_SEC` 600, `RECORD_VIDEO_MAX_BYTES` 256 MiB) stored per leased interval under the existing recording id (shared with the journal when both are on). Manifest gains a `video` block; `GET /v1/recordings/{id}/video` serves the MP4 (tenant-scoped, TTL/quota covered). Failures are non-fatal.
- Worker: `ffmpeg` in the desktop image; internal `/session/record/start|stop`, `GET /session/record/{id}`, `/session/record/discard`; temp files wiped on `/session/reset`.
- `@useapron/client` **0.1.6**: additive `record_video?: boolean` lease param; `@useapron/mcp` `apron_lease` gains `record_video` and `apron_status` reports it.
- `@useapron/mcp` **0.1.0**: first published stdio MCP server over `@useapron/client` `^0.1.6` — sticky lease with auto-heartbeat + bounded park-on-exit, lifecycle (`apron_lease`/`heartbeat`/`park`/`acquire`/`recycle`/`reset`/`status`), desktop + phone observe/act (`computer_*`), durable workspace tools + bounded `apron_wait_workspace`, MCP progress notifications for workspace waits, stderr-only logging with read-only/destructive tool annotations.
- Demo (`demos/pi-mcp`): records both agents' seats and downloads `.out/agentA.mp4` / `agentB.mp4`.

## [v0.5.0] — Workspace follow-ons (mirror, async attach, desk size)

- Mirror export-with-`workspace_id`: upsert seat paths + prune durable-only artifacts (`WorkspaceStore.mirror_artifacts`)
- Lease `workspace_id` / `workspace_auto_export` (desktop): async background import; `workspace_status` importing→ready; **409** while importing; fail-closed recycle; auto-export mirrors on park/recycle
- Lease `seat_work_max_bytes`: filter warm capacity from `/health`; burst injects `SEAT_WORK_MAX_BYTES` when warm desks are too small
- Docs: [docs/v1.md](docs/v1.md), BINDING, k3s README; CI: workspace + desk-size unit tests
- npm unchanged (`@useapron/client` **0.1.3** / `@useapron/seat` **0.1.5**) — typed workspace lease surface is a client follow-up

## [v0.4.0] — k3s burst + LeaseState restart survival

- Compose gateway burst overlay (`SEAT_BURST_BACKEND=k3s`, kubeconfig + Job templates); fill warm desks → `desk-burst-*`; recycle tears down Job/Svc ([deploy/k3s/README.md](deploy/k3s/README.md))
- Burst Watch B1: host-per-seat Ingress → noVNC `:6080` only; `GATEWAY_BURST_VNC_BASE` host template; control `:8000` unpublished
- LeaseState snapshot (`POOL_STATE_DIR` / `gateway_pool_state`): persist leased+parked `session_id` for reserved + burst; boot reconcile adopts Ready ∩ state, destroys orphans / over-cap
- Docs: restart pass bar + self-host burst checklist; CI unit tests for lease state + reconcile

## [v0.3.0] — Workspaces + SEAT_WORK_MAX_BYTES

- Desktop worker: `SEAT_WORK_MAX_BYTES` (default 256 MiB) — fail-closed hot seat disk ceiling on utility `run` / seed; `/health` exposes `seat_work` usage
- Gateway: durable `/v1/workspaces` CRUD + eager fork (`WorkspaceStore`) + session `…/workspace/export` / `…/import` ↔ seat work; worker `/work` bundle APIs
- Demo: [`demos/utility_loop.py`](demos/utility_loop.py) export → recycle → import (+ optional quota 413)
- Also on this tree: `@useapron/seat` **0.1.5** (rank/fill ports) and **0.1.4** (`runSeatSession`) — npm already published

## [v0.2.0] — Utilities, packages 0.1.3, release tracks

- Desktop seat utilities: Kimoyo `POST …/utility` (`UTILITY_TOOLS=1`, `SEAT_WORK_DIR`); `@useapron/client` / `@useapron/seat` **0.1.3**; `computer_utility` schema; [`demos/utility_loop.py`](demos/utility_loop.py)
- Release tracks: [docs/release.md](docs/release.md), `docs/releases/`, runtime `v*` GitHub Release (Latest), npm `client-v*` / `seat-v*` non-Latest Releases, `scripts/release-*.sh`
- Phone: wireless pairing, seat/device status; Compose amd64 compatibility where needed
- Branding: Apron / `@useapron/*` docs and package names
- (Also on this tag, for hosted operators) billing / abuse / [docs/hosted-ops.md](docs/hosted-ops.md) — see release notes **Notes**

## [v0.1.0] — OSS launch

First public-oriented tag of **Apron** (formerly Computer Runtime).

- Desktop Compose golden path (gateway + two warm seats)
- Stable `/v1` lease / park / recycle / screenshot / action contract ([docs/v1.md](docs/v1.md))
- Opt-in session recording journals (`record: true` / `RECORD_SESSIONS_DEFAULT`) with `GET /v1/recordings`
- CI: gateway pool, provider, and recording unit tests
- Smoke: [`scripts/oss-smoke.sh`](scripts/oss-smoke.sh) · [docs/oss-smoke.md](docs/oss-smoke.md)

Phone / cloud / k3s burst remain advanced profiles ([docs/profiles.md](docs/profiles.md)).
