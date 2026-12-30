# Changelog

## [v0.11.0] — Usage metering, shared PAYG allocation & warm floor

- **Usage ledger + `GET /v1/usage`**: append-only JSONL ledger (`USAGE_ENABLED=1`, `USAGE_DIR` default `$POOL_STATE_DIR/usage`), single-writer lock, fed by pool `usage_sink` (`lease` / `park` / `acquire` / `recycle` / `expire` + storage snapshots). Seconds derived from event gaps; unclosed intervals after restart close at last-seen and are flagged. Additive tenant-scoped `GET /v1/usage?from=&to=&tenant_id=` (ops sees all + filter; cross-tenant 404). Billable active uses `METER_MIN_ACTIVE_SEC` (30 s); parked rules `PARKED_FREE_GRACE_SEC=300` / `PARKED_RATE_FACTOR=0.25`, cloud phone parked never free-graced. Docs: `docs/v1.md`, `docs/metering-plan.md`, `AGENTS.md`; `gateway/test_usage.py` added to CI.
- **Shared-pool PAYG entitlement**: optional `Tenant.shared_pool: true` (requires empty `seat_ids`) → unrestricted seat claims + burst within `*_BURST_MAX` while `ctx.id` stays the tenant; allowlist/ops unchanged. Burst `tenant_id` attribution threaded through `lease()` → `_lease_burst()` → `burst_seats.lease_burst()` into the burst `WorkerSlot` (ledger + `/v1/usage` now attribute burst seconds; park/acquire/recycle/expire keep it). `Tenant.max_concurrent_leases` optional (`None` = inherit) with layered resolution: explicit tenant → plan → `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` → unlimited (leased + parked; reattach exemption kept). `billing.py` preserves `shared_pool` / tolerates `None`. Tests in `gateway/test_payg_allocation.py`.
- **Global warm-floor manager**: `DESKTOP_WARM_MIN` / `PHONE_WARM_MIN` (default 0 = off) keep free spare warm seats at the floor by spawning `desk-warm-*` / `phone-warm-*` replacements into `state="free"` (`spawned_warm=True`, non-ephemeral; recycle returns them to `free`; retired only above the floor). Spawns run off the request path, count against `*_BURST_MAX`, persist in lease state + reconcile against `factory.list_live()` on restart, failure-tolerant (disabled burst backend logs/no crash). Phone floor counts free cloud-provider seats only. Tests in `gateway/test_warm_floor.py`; `gateway/workers/k3s.py` preserves `desk-warm-` job names.
- **System settings tab additions**: `GET /v1/system-info` / `/admin` System adds **Usage & metering** group (`USAGE_ENABLED`, `USAGE_DIR`, `METER_MIN_ACTIVE_SEC`, `PARKED_FREE_GRACE_SEC`, `PARKED_RATE_FACTOR`), `DESKTOP_WARM_MIN` / `PHONE_WARM_MIN` under Burst, `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` under Tenancy; `gateway/test_system_info.py` updated.
- **Docs/decisions**: repo boundary + sales model docs updated (`docs/boundaries.md`, `docs/goal.md`, `docs/hosted.md`); locked **prepaid wallet + Stripe one-off top-ups**, **park grace 300 s + per-tenant `parked_ttl_sec` (default 1800 s, opt-in grace recycle via 300)**, **rate structure**, gateway-vs-`apron-web` split, and observation decision (stay Firefox screenshot-only; no Chromium switch for observation). Benchmark evidence: Firefox ESR baseline + BiDi probe + observe-vs-screenshot A/B in `docs/benchmarks.md` + `docs/benchmarks/observe-ab-2026-12-29.json`.

## [v0.10.0] — System settings tab + redesigned Admin UI

- **Read-only System / settings tab (`#/system`)** in `/admin` backed by a new ops-only **`GET /v1/system-info`**: curated allowlist of 8 groups / 64 gateway settings (`gateway`, `workspaces`, `recordings`, `abuse`, `tenancy`, `burst`, `admin`, `billing`) with values, units, descriptions, `restart_required` vs live flags, and `value_kind` (`value` / `secret` / `configured`). Secrets are never returned — only `configured`/`unset` (API token, Stripe secret/webhook, S3 keys, phone-harness key); internal paths/URLs are configured-only; abuse-disabled tenant IDs show count only. Effective runtime values used where cheap; `source` reports env vs default. `copyable: true` only on likely-to-copy values (public URLs, Stripe price ids).
- **System UI (Option A):** intro note; collapsed **Configuration notes** disclosure (`data.notes`); toolbar with icon search **Filter settings…** (global across all groups), summary chip (`N groups · N settings · N live · N restart required` / `N of M settings match`), **Expand all / Collapse all**; sticky **group index** with counts (chips at `<=900px`); single-column **collapsible group cards** (`<details>`/`<summary>`, chevron, open by default, user open state preserved across filtering; matching groups auto-open). Rows: label + env key + description, value/unit (tooltip), **Copy** only when API marks `copyable`, `Restart required`/`Live` badges, secret `configured`/`unset` pills, configured-only `configured`/`not configured`. Friendly tenant-token 403 panel (`System settings require an ops token.`), loading skeleton, error + Retry, empty results. All labels/keys/notes/values API-driven; links only relative `/docs` + `/openapi.json`; DOM-only/CSP unchanged; dark + responsive.
- **Admin UI redesign:** sidebar app shell (232px, hash routes, API docs/OpenAPI, live **This origin** + Token active/Sign out), Computer Blue light/dark tokens with an icon **theme toggle** (per-tab `sessionStorage`, defaults to system), icon-only Refresh, responsive `<=900px` (sidebar collapse, stacked cards, modal fit), polished modals/rows/empty/error states.
- **Create workspace** action in Workspaces header + empty state: modal with optional label → `POST /v1/workspaces` `{label}`/`{}` → navigates to new workspace detail with banner.
- **Repo boundary docs:** new [`docs/boundaries.md`](docs/boundaries.md) (this repo = self-hostable infra + `/v1` API + internal operator `/admin` console; hosted customer web app lives in separate `apron-web`; metering/billing deferred) with pointers in `AGENTS.md`, `README.md`, `docs/admin-ui.md`, `docs/hosted.md`, `docs/metering-plan.md`, `docs/goal.md`.
- **Docs/tests:** `docs/v1.md` (`GET /v1/system-info`), `docs/admin-ui.md`, `AGENTS.md`; `gateway/system_info.py` + `gateway/test_system_info.py` (registered in CI), `test_admin_ui.py` static markers; full gateway CI 244 passed.

## [v0.9.0] — Admin UI dashboard + guarded actions

- **Gateway-embedded Admin UI at `/admin`**: static vanilla HTML/CSS/JS shell served by the gateway (no build toolchain, no new deps) — same-origin only, user pastes the gateway Bearer token (`sessionStorage`, Sign out clears it); token never in URLs; CSP (`default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'`), `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, `nosniff`. `ADMIN_UI=0`/`false`/`off` disables `/admin*` (404); default on. `Dockerfile.gateway` already copies `gateway/`.
- **Read views**: Overview (global `/health` + `/ready`, seat counts computed from the token-filtered `/v1/seats` array, active leases with expiry), Seats (`?device_status=0` on load; explicit Probe phone devices; masked `vnc_url` with reveal/copy/open validated http(s); lease/expiry/phone fields; no workspace column), Workspaces (list + detail, `seat_state` metadata only — blob never fetched, artifact list with Bearer fetch→Blob downloads, nested path encoding, JS filename), Recordings (list + detail manifest, frame thumbnails/download, video segment selector `video.segments[]` → `?segment=N` Blob playback, duration/size/fps), links to `/docs` + `/openapi.json`. All rendering DOM-only/`textContent` (no `innerHTML`/inline styles/handlers).
- **Guarded actions (existing `/v1` endpoints, no API changes)**: workspace **Fork** (optional label; copies artifacts + `seat-state` blob) and **Delete** (confirm requires typing the exact workspace id; warns artifacts/snapshot/TTL gone); session **Recycle** (`POST /v1/sessions/{id}/recycle {}`; result shows `recycled` + `seat_state_exported` / `seat_state_error` when export attempted); desktop leased **Arm watch-control** (TTL 30–3600 default 300 → one-time `control_code` dialog with expiry/copy/shown-once warning; never stored in sessionStorage/localStorage/URL/logs, cleared from DOM on close) and **Disable watch-control**. Pending disables buttons; errors show gateway `detail`; destructive dialogs default focus to Cancel.
- **Serving/security/tests**: `/admin`, `/admin/`, whitelisted `/admin/<asset>` routes with traversal guard; `gateway/test_admin_ui.py` (serving, headers/CSP incl `media-src blob:`, traversal/unknown 404s, `ADMIN_UI` disable, no-secret/no-inventory shell, `/v1` unchanged, static action/safety assertions) added to CI; `ADMIN_UI` in `docker-compose.yml` gateway env + `.env.example`.
- **Docs**: new [`docs/admin-ui.md`](docs/admin-ui.md) (usage, token model, views/actions, safety, `ADMIN_UI=0`), `docs/hosted-security.md` admin shell/actions notes, `AGENTS.md` layout + env rows, `README.md` pointer.

## [v0.8.0] — Watch auth, control overlay + snapshot prune

- **Desktop Watch token auth (view-only default)**: per-lease view token minted by the gateway, appended to the leased desktop `vnc_url` (`token=…&expires_at=…`) and pushed synchronously to the worker on lease / acquire / reattach; token rotates on acquire/reattach, is revoked on park/recycle/lease-TTL expiry/parked-idle sweep, and is re-pushed by the reaper if a worker restarts (`/health.watch_token_present`). Free/parked `/v1/seats` expose no live token; phone/cloud watch URLs unchanged. `LeaseResponse` adds `vnc_token`/`vnc_token_expires_at`; `/v1/seats` desktop adds `vnc_token_expires_at`/`vnc_control_code_expires_at`/`vnc_control_until`.
- **Control code overlay (HITL)**: desktop Watch is view-only by default (`x11vnc -viewonly`; `VNC_VIEWONLY=0` dev opt-out). `POST /v1/sessions/{id}/watch-control` arms a short-lived 8-char control code (hashed, audited, single-use, never enables x11vnc directly); the watch overlay's **Take control** input POSTs the code to the worker, which toggles `x11vnc -remote noviewonly` for a TTL (default 300 s, auto-revert) with **Release control**. A view token can never enable control.
- **Lease-end UX**: worker runs a custom `:6080` watch server (subclasses websockify, replaces stock `websockify --web`) with `/watch.html` wrapper + `/vnc.html` alias, token-scoped `/session/watch/status`, `/session/watch/control`, and WS `?token=` validation. Invalid/missing/expired tokens get a friendly `Lease ended` page (no raw 403); revoke/rotate/expiry closes active WS connections; `Referrer-Policy: no-referrer`; token-redacted logs. Worker internal endpoints `/session/vnc-token`, `/session/vnc-control`, extended `/session/begin` body, `/session/reset` clears watch state.
- **Snapshot prune**: seat-state export excludes cache-like Firefox profile data — `security_state/` (cert revocation cache), `gmp-gmpopenh264/`, `favicons.sqlite*`, `suggest.sqlite*`, and the Remote Settings IDB cache `storage/permanent/chrome/idb/3870112724rsegmnoittet-es.sqlite` (verified: origin `chrome`, database `remote-settings`). Cookies, logins, `places.sqlite` history, sessionstore and `storage/default` site storage are kept. Measured on a reproduced profile: snapshot gz **3.1 MiB → ~64 KiB**.
- `@useapron/mcp` **0.4.1** (already on npm): `apron_recycle` passes through `ok` / `seat_state_exported` / `seat_state_error`; parked `vnc_url` strips `token`/`expires_at`.
- Docs: `docs/v1.md`, `docs/hosted-security.md`, `docs/hosted-ops.md`, `docs/hosted.md`, `docs/architecture.md`, `BINDING.md`, `AGENTS.md`, `packages/mcp/README.md`, Caddy example, `.env.example` (`VNC_VIEWONLY`).

## [v0.7.1] — Worker hard reset wipes Firefox profile

- **Worker hard reset / recycle now clears the whole Firefox profile**: `POST /session/reset` (`hard: true`, the default used by recycle and the parked-idle sweep) wipes cookies, history, localStorage, prefs and the rest of the profile, then rewrites the bundled `user.js` (restore prefs stripped). Previously only sessionstore + seat work dir were cleared, so cookies/history could linger on the same worker across ordinary recycles without `preserve_state`. Soft reset (`hard: false`) keeps the sessionstore-only behavior.
- `preserve_state` export/restore is unchanged: snapshots still capture the profile before the wipe and restore it on a fresh lease of the workspace.
- npm unchanged: `@useapron/client` **0.1.8**, `@useapron/mcp` **0.4.0**.

## [v0.7.0] — Seat state preservation + lazy Firefox start

- **`preserve_state: true`** (desktop lease with `workspace_id`, opt-in): snapshot the Firefox profile (cookies, logins, open tabs, history) into the workspace at `seat-state/firefox.tar.gz` and restore it on a later fresh lease of that workspace, on any worker. Export runs only on **wipe** paths — explicit recycle and the parked-idle sweep (ephemeral destroy deferred until export completes) — **not** on park or park→acquire; `_abort_fresh_lease` (failed attach/import) never exports. Restore is fail-open (`seat_state_status: "error"`), `begin` failure fails the lease closed. Credentials are stored unencrypted in the workspace blob for `WORKSPACE_TTL_SEC` and are never served via artifact routes (`.seat-state/...` reserved: 400 write / 404 GET). New env `SEAT_STATE_MAX_BYTES` (default 128 MiB).
- **Lazy Firefox start**: desktop workers no longer autostart Firefox at boot; `POST /session/begin` starts it once per fresh lease (fresh or restored profile). Free-seat noVNC shows the bare desktop until leased; `/session/reset` leaves Firefox stopped; pending-begin waits cover `/screenshot`, `/action`, `/session/record/start`. New worker endpoints `POST /session/state/export` and `POST /session/state/import`.
- **Gateway**: `LeaseRequest.preserve_state` (desktop-only, requires `workspace_id`; 400 `preserve_state_requires_workspace` / `preserve_state_phone_unsupported`); `LeaseResponse` gains `preserve_state` and `seat_state_status` (`none|restoring|ready|error`), persisted across park/restart and burst reconcile adopt. Recycle override: `POST /v1/sessions/{id}/recycle` body `{"preserve_state": bool}` and `DELETE /v1/sessions/{id}?recycle=true&preserve_state=bool`; recycle response adds `seat_state_exported` / `seat_state_error` when an export was attempted. Export failures still free the seat.
- **Worker smoke fixes**: clean export closes Firefox windows (WM_DELETE) instead of SIGTERM so `sessionstore.jsonlz4` is flushed; overlayfs `EXDEV` profile-swap fallback; zombie-aware Firefox process checks; restore `user.js` keeps bundled prefs and adds `startup.page=3` + restore-on-demand.
- `@useapron/client` **0.1.8**: additive `preserve_state` lease param and `seat_state_status` lease data. `@useapron/mcp` **0.4.0**: `apron_lease` `preserve_state`, `apron_status` seat-state fields, README/BINDING notes.
- Docs: [docs/v1.md](docs/v1.md), [docs/architecture.md](docs/architecture.md), [docs/hosted-security.md](docs/hosted-security.md), [docs/hosted-ops.md](docs/hosted-ops.md), [AGENTS.md](AGENTS.md), [BINDING.md](BINDING.md).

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
