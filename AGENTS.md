# AGENTS.md — Apron

Guidance for agents working in this repo. Inference stays **outside**; this project is a model-agnostic desktop control plane.

## What this is

Self-hosted **computer-use** stack: warm Linux desktops (XFCE + Firefox) and optional **Android phone** seats behind a **gateway** that leases exclusive sessions. Agents call HTTP (screenshot / input); humans watch via noVNC or scrcpy-web.

Seat anatomy + pool lifecycle diagrams: [`docs/architecture.md`](docs/architecture.md).

**Repo boundary:** this repo is the self-hostable infra + `/v1` API + internal **operator** `/admin` console. The customer-facing hosted web app (signup/login/account/API-key UI/billing/usage pages) lives in the separate `apron-web` repo — do not build a customer portal or billing/tenant UI here; see [`docs/boundaries.md`](docs/boundaries.md). The usage ledger (`gateway/usage.py`) and additive `GET /v1/usage` are implemented (opt-in via `USAGE_ENABLED=1`; see [`docs/metering-plan.md`](docs/metering-plan.md)), as are park policy/per-tenant `parked_ttl_sec` and the prepaid wallet (ledger, charging, `402 insufficient_balance`, `GET /v1/wallet`, `POST /v1/billing/topup`, opt-in `WALLET_ENABLED=1`); customer-facing wallet/billing UI lives in `apron-web`, and postpaid Stripe meters and monthly usage caps are deferred.

Sibling consumer: `~/Projects/relay-os` (`@relay/engines-computer`, CommunityEngager `REDDIT_TRANSPORT=computer`).

## Layout

| Path | Role |
|------|------|
| `Dockerfile` + `entrypoint.sh` + `server/app.py` | **Desktop worker** — Xvfb, desktop, watch server + noVNC `:6080`, control API `:8000` |
| `server/watch_server.py` · `watch_state.py` · `watch.html` | **Watch auth** — token-gated `:6080` server (wrapper + `/watch.html`/`/vnc.html`, WS validation, status/control endpoints, view-only default, x11vnc toggle) |
| `Dockerfile.phone` + `phone/` | **Phone worker** — ADB screenshot/tap/swipe/key/launch, soft/hard reset `:8000` |
| `Dockerfile.scrcpy` + `scrcpy-web/` | **Phone HITL** — Mel0nFish/ws-scrcpy-enhanced (scrcpy-server 3.3.4) on host `:6083` (profile `phone`; Android 16 OK) |
| `Dockerfile.gateway` + `gateway/` | **Gateway** — lease/park/release, proxy, Bearer auth, OpenAPI `:9000` |
| `gateway/pool.py` | **SessionPool** — lock + lease/park/recycle/sweep/proxy; thin facade over seat helpers + mixins |
| `gateway/pool_watch.py` · `pool_workspace.py` · `pool_video.py` · `pool_capacity.py` | **Pool mixins** — watch token/control, workspace + seat-state attach, video bookkeeping, seat-work capacity + warm-floor/burst counts |
| `gateway/watch_auth.py` | **Watch auth helpers** — per-lease view token mint/append, control-code generation/hash, URL scrub |
| `gateway/recording.py` · `recording_blob.py` · `seat_video.py` | **Recordings** — opt-in screenshot/action journals (local volume, TTL; not video), blob storage backend (local / S3), worker screen-capture bridge |
| `gateway/workspace.py` | **WorkspaceStore** — durable workspace blobs (artifacts, seat-state snapshots, TTL/quota) |
| `gateway/billing.py` | **Billing** — Stripe config + one-off wallet top-up Checkout + webhook signature helpers (never provisions tenants or touches seat ACLs) |
| `gateway/plans.py` | **Plan presets** — leaf catalog (`starter`/`pro`) supplying tenant concurrency / parked-TTL defaults only (not billing or seat entitlement) |
| `gateway/usage.py` | **Usage ledger** — append-only metering ledger + `build_usage_report` (active/parked billable seconds, storage) |
| `gateway/abuse.py` | **Abuse limits** — sliding-window rate limiter + tenant kill-switch checks |
| `gateway/warm_floor.py` | **Warm floor** — keep N free factory seats by spawning `spawned_warm` seats; used warm seats are single-use (destroyed on recycle/TTL, never freed) and the floor respawns replacements |
| `gateway/inventory.py` · `lease_state.py` · `parseutil.py` | **Shared plumbing** — inventory loader (`WorkerSpec`), lease snapshot persistence, env parsing helpers |
| `gateway/wallet.py` · `wallet_rating.py` · `wallet_topup.py` · `wallet_view.py` | **Prepaid wallet** — append-only wallet ledger (`$USAGE_DIR/wallet.jsonl`, integer micro-USD), rate/charge from the usage ledger, Stripe top-up credit, shared per-tenant wallet view payload (opt-in `WALLET_ENABLED=1`) |
| `gateway/routes/` | **HTTP route modules** — `admin`, `billing`, `keys`, `recordings`, `seats`, `sessions`, `tenants`, `usage`, `wallet`, `workspaces` (`APIRouter` modules registered from `app.py`) |
| `gateway/runtime.py` | **Mutable process globals** — `pool`, `tenants`, `recordings`, `workspaces`, `usage_ledger`, `wallet`, `wallet_rates`, `API_TOKEN`, `rate_limiter` shared by routes and tests |
| `gateway/auth.py` | **Auth + rate limits** — `require_tenant` / `TenantDep`, `require_provisioning_token`, session/seat access checks, abuse rate-limit helpers |
| `gateway/session_lifecycle.py` · `workspace_sync.py` · `recording_lifecycle.py` | **Lifecycle modules** — non-HTTP seat prepare/abort/recycle/watch-token helpers; workspace import/mirror, seat-state export, resume; recording/video lifecycle helpers (shared by routes and the reaper) |
| `gateway/tenancy.py` | **TenantRegistry** — optional multi-customer hashed API keys in structured `keys` records (`TenantKey`: `id`, SHA-256 `hash`, `kind` `agent`\|`server`, `created_at`, optional `label`/`revoked_at`) + lock-safe `mutate_tenant` + `managed_by` owner marker + shared-pool PAYG entitlement (`shared_pool`) + optional `seat_ids` allowlist (soft isolation); legacy `api_keys`/`api_key_hashes` rows rejected |
| `gateway/provisioning.py` | **PAYG provisioning** — `generate_api_key(kind)` (`cwa_` agent / `svc_` server), `build_tenant_key`/`new_key_id`/`utc_now_iso`, `create_payg_tenant` (returns tenant + both plaintext keys, persists hashes + `managed_by="provisioner"`), `get_managed_tenant` (shared-pool + `managed_by` gate), `PROVISIONING_TOKEN` constant-time check (used by `routes/tenants.py` + `routes/keys.py`) |
| `gateway/key_management.py` | **Key management** — `list_keys` (metadata only), `issue_key`, `revoke_key` (soft-revoke), `rotate_key` (atomic replace, same kind/label), `key_metadata`/`key_fingerprint`; all mutations via `TenantRegistry.mutate_tenant`, hashed storage only, audit lines `keys audit action=key_issue\|key_revoke\|key_rotate` (no plaintext/full hash) |
| `gateway/system_info.py` · `system_info_groups.py` | **System info** — `system_info.py` builds `GET /v1/system-info`; `system_info_groups.py` holds the per-group curated read-only settings allowlist + redaction (ops-only; secrets configured/unset only; backs the `/admin` System tab) |
| `gateway/cloud_phone_seats.py` · `physical_phone_seats.py` · `burst_seats.py` | **Seat helpers** — cloud provision/teardown; physical register/bind/Watch; lease-burst spawn/destroy |
| `gateway/providers/` | **Cloud phone providers** — `CloudPhoneProvider` registry; `phone-harness` first impl |
| `gateway/tests/` | **Gateway tests** — `pytest tests` from `gateway/` (`conftest.py` puts `gateway/` on `sys.path`); CI runs the whole folder |
| `gateway/workers/` | **Burst WorkerFactory** — disabled by default; k3s backend for on-demand seats |
| `gateway/admin/` | **Admin UI** — static dashboard shell served at `/admin` (read views incl. read-only System settings + guarded actions: workspace fork/delete, session recycle, watch-control arm/disable; vanilla HTML/CSS/JS, no build; CSP, same-origin Bearer token in `sessionStorage`; [docs/admin-ui.md](docs/admin-ui.md)) |
| `deploy/k3s/` | **k3s manifests** — namespace, per-seat default-deny `network-policy.yaml`, hardened desktop + phone burst Job templates ([README](deploy/k3s/README.md); self-host prod: [docs/self-host-burst-prod.md](docs/self-host-burst-prod.md)) |
| `docker-compose.yml` | `gateway` + `worker-1` + `worker-2`; optional `phone` / `phone-cloud` profiles |
| `docker-compose.hosted.yml` | **Hosted shared-pool shape** — gateway only + k3s single-use desktop seats (`[]` inventory `gateway/workers.hosted-empty.json`); no Compose worker containers |
| `schemas/` + `BINDING.md` | OpenAI / Anthropic-shaped tool maps (incl. `computer_utility`) for any agent host |
| `packages/client` · `packages/seat` | `@useapron/client` / `@useapron/seat` — typed HTTP + policy loop (utility from 0.1.3) |
| `packages/mcp` | `@useapron/mcp` — stdio MCP server over `@useapron/client` (lifecycle, desktop + phone observe/act, workspaces; inference stays in the host) |
| `gateway/admin/` | Internal operator console at `/admin` (read views + guarded ops actions; token-gated; not the customer portal — see `docs/boundaries.md`) |
| `profile/` + `scripts/` | Firefox profile / launch helpers |

## Run (local)

```bash
cp -n .env.example .env
docker compose up --build -d
curl -s http://localhost:9000/health
curl -s -H "Authorization: Bearer $COMPUTER_API_TOKEN" -X POST http://localhost:9000/v1/sessions
```

Desktop + phone (third seat; ADB on the Compose host — USB or wireless):

```bash
# .env: WORKER_INVENTORY_FILE=./gateway/workers.with-phone.json
#       COMPOSE_PROFILES=phone
#       ADB_SERIAL=…   # and/or ADB_CONNECT=host:port
# Authorize wireless on the host first: adb connect ip:5555 (Allow on phone)
docker compose up --build -d
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:6083/   # expect 200
curl -s -H "Authorization: Bearer $COMPUTER_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"kind":"phone"}' http://localhost:9000/v1/sessions
# Open lease vnc_url (…/watch.html) — live stream; intervene via gateway action / physical device
```

Desktop + **cloud** phone (Phone Harness; no physical phone / no scrcpy):

```bash
# .env: WORKER_INVENTORY_FILE=./gateway/workers.with-phone-cloud.json
#       COMPOSE_PROFILES=phone-cloud   # or phone,phone-cloud with physical too
#       PHONE_HARNESS_API_KEY=pck_…
docker compose up --build -d
curl -s -H "Authorization: Bearer $COMPUTER_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"kind":"phone"}' http://localhost:9000/v1/sessions
# Prefer leasing until seat phone-cloud1 is claimed (or free physical first).
# Open lease vnc_url — vendor watch_url (view-only). Recycle to stop billing.
```

- Gateway: `http://localhost:9000` (`/docs`, `/openapi.json`)
- noVNC: `http://localhost:6081/vnc.html?…` and `:6082` — `/watch.html` and `/vnc.html` both serve the token-gated wrapper. Open the lease `vnc_url` (it includes `autoconnect=1&resize=scale` plus a per-lease `token`/`expires_at`); tokenless/wrong token shows the `Lease ended` page
- Phone HITL (physical): Compose `scrcpy-web` on `:6083` (`/watch.html?udid=` from bind/lease; `/` is the device picker)
- Phone HITL (cloud): lease `vnc_url` is the provider `watch_url` (not scrcpy)

## Agent-facing API (gateway)

Public contract + freeze notes: [`docs/v1.md`](docs/v1.md).

Base: `/v1` · Auth: `Authorization: Bearer $COMPUTER_API_TOKEN` (optional if token unset — dev only).

| Method | Path | Notes |
|--------|------|--------|
| `POST` | `/v1/sessions` | Lease a free worker (`kind`: `desktop` default, or `phone`). Phone without `seat_id` → cloud only; pass `seat_id` to pin physical (or any) seat. Optional `record: true` starts a journal; optional `record_video: true` (desktop) records the seat screen (worker ffmpeg x11grab; 10 fps default; one MP4 per leased interval; shared recording id with the journal). Desktop: optional `workspace_id` auto-imports **async** on fresh claim (`workspace_status` importing→ready; `workspace_auto_export` mirrors on park/recycle); optional `preserve_state: true` (desktop + `workspace_id` only; default false) snapshots the Firefox profile (cookies/logins, unencrypted for `WORKSPACE_TTL_SEC`) into the workspace on recycle / parked-idle sweep and restores it on the next fresh lease (`seat_state_status`; phone or no `workspace_id` → 400); optional `seat_work_max_bytes` filters warm capacity / burst-injects; phone + `workspace_id` → 400. |
| `POST` | `/v1/sessions/{id}/heartbeat` | Extend lease TTL |
| `POST` | `/v1/sessions/{id}/acquire` | Re-lease a **parked** desktop |
| `DELETE` | `/v1/sessions/{id}` | Soft release → **park** (warm; Firefox stays running); `?recycle=true` wipes + frees (optional `&preserve_state=bool` export override) |
| `POST` | `/v1/sessions/{id}/recycle` | Hard wipe + free (optional body `{"preserve_state":bool}` override; returns `seat_state_exported` / `seat_state_error` when an export was attempted) |
| `POST` | `/v1/sessions/{id}/watch-control` | Desktop only: arm a one-time Watch control code (`{"enabled":true,"ttl_sec":30..3600}`, default 300 → `control_code` shown once) or disable armed/active control (`{"enabled":false}`). Arm does **not** enable interaction — the human enters the code in the Watch overlay. 404 cross-tenant/parked, 400 `watch_control_desktop_only`, 502 `watch_control_push_failed` |
| `GET` | `/v1/sessions/{id}/screenshot` | Base64 PNG |
| `GET` | `/v1/sessions/{id}/observe` | Phone: PNG + trimmed UIAutomator `elements[]` (desktop: 404) |
| `POST` | `/v1/sessions/{id}/action` | Forward to worker (`click`/`tap`, `swipe`, `type`, `key`, `launch`, `ref`, …) |
| `POST` | `/v1/sessions/{id}/utility` | Kimoyo search/describe/run on desktop (`UTILITY_TOOLS=1`); phone → 404; `@useapron/client` / `@useapron/seat` ≥0.1.3 |
| `GET` | `/v1/recordings` | List journals (`job_id` / `kind` / `limit`); survives park/recycle |
| `GET` | `/v1/recordings/{id}` | Manifest (meta + events; frame paths, not base64) |
| `GET` | `/v1/recordings/{id}/frames/{name}` | Raw PNG frame |
| `GET` | `/v1/recordings/{id}/video` | Raw MP4 (`?segment=N` for earlier leased intervals; tenant-scoped 404) |
| `GET` | `/v1/usage` | Metered active/parked seat-seconds + storage (`from`/`to`/`tenant_id`; tenant-scoped; ops sees all; ledger opt-in `USAGE_ENABLED=1`) |
| `GET` | `/v1/wallet` | Prepaid wallet balance (micro-USD/cents/USD), `low_balance`, charge `cursor` + `recent` ledger rows; tenant-scoped, ops sees a summary + `?tenant_id=`; 404 `wallet_disabled` unless `WALLET_ENABLED=1` — [docs/v1.md](docs/v1.md) |
| `POST` | `/v1/billing/topup` | Start a one-off Stripe Checkout wallet top-up (`{"amount_cents": 100..100000}`, customer key only) → Checkout `url` + `session_id`; credited only by the signed webhook |
| `POST` | `/v1/admin/tenants` | Server-side PAYG tenant provisioning (`PROVISIONING_TOKEN` only — never ops/tenant keys); creates a `shared_pool` tenant (`managed_by: "provisioner"`) and returns its agent `cwa_…` key (`api_key`) and server `svc_…` key (`server_key`) once (only SHA-256 digests are stored in structured `keys` records); 404 when token unset or tenancy off — [docs/v1.md](docs/v1.md) |
| `POST` | `/v1/admin/tenants/{tenant_id}/topup` | Provisioner-only (`PROVISIONING_TOKEN`) Stripe Checkout top-up for a provisioner-managed shared-pool tenant (`shared_pool` + `managed_by: "provisioner"`); same body/response as `/v1/billing/topup`; 404 unknown/non-managed tenant, `wallet_disabled`, or billing unconfigured — [docs/v1.md](docs/v1.md) |
| `GET` | `/v1/admin/tenants/{tenant_id}/wallet` | Provisioner-only (`PROVISIONING_TOKEN`) wallet read for a provisioner-managed shared-pool tenant (`recent_limit` 1–200); same payload as `GET /v1/wallet` for a tenant — [docs/v1.md](docs/v1.md) |
| `GET` | `/v1/admin/tenants/{tenant_id}/usage` | Provisioner-only (`PROVISIONING_TOKEN`) usage report for a provisioner-managed shared-pool tenant (`from`/`to` ISO-8601); same report shape as `GET /v1/usage` — [docs/v1.md](docs/v1.md) |
| `GET` | `/v1/keys` | Tenant server key (`svc_…`) only: list key metadata (`id`, `kind`, `label`, `created_at`, `revoked_at`) for its own tenant; agent/ops keys → 403 `key_scope`; no hash/plaintext — [docs/v1.md](docs/v1.md) **Keys (management)** |
| `POST` | `/v1/keys` | Tenant server key only: issue an `agent` key (`{"kind":"agent","label"?}`; `server` → 403 `key_scope`); 201 `Cache-Control: no-store` with plaintext `api_key` once — [docs/v1.md](docs/v1.md) |
| `DELETE` | `/v1/keys/{key_id}` | Tenant server key only: soft-revoke an agent key (404 unknown/revoked/cross-tenant; 403 `key_scope` for server keys; revoking last agent key allowed) — [docs/v1.md](docs/v1.md) |
| `POST` | `/v1/keys/{key_id}/rotate` | Tenant server key only: rotate an agent key (same kind/label, old revoked; new plaintext once `no-store`; 404/403 as delete) — [docs/v1.md](docs/v1.md) |
| `GET` | `/v1/admin/tenants/{tenant_id}/keys` | Provisioner-only (`PROVISIONING_TOKEN`) key metadata for a provisioner-managed shared-pool tenant (readable when disabled) — [docs/v1.md](docs/v1.md) **Keys (management)** |
| `POST` | `/v1/admin/tenants/{tenant_id}/keys` | Provisioner-only issue `agent` or `server` key for a provisioned tenant (server-key recovery); 201 `no-store` plaintext once; disabled tenant → 403 `tenant_disabled` — [docs/v1.md](docs/v1.md) |
| `DELETE` | `/v1/admin/tenants/{tenant_id}/keys/{key_id}` | Provisioner-only soft-revoke any key incl. last active server key (404 unknown/revoked/cross-tenant; disabled → 403) — [docs/v1.md](docs/v1.md) |
| `POST` | `/v1/admin/tenants/{tenant_id}/keys/{key_id}/rotate` | Provisioner-only rotate any key (`agent` \| `server`; new plaintext once `no-store`; same 404/403 rules) — [docs/v1.md](docs/v1.md) |
| `POST` | `/v1/workspaces` | Create durable workspace (`label` optional) |
| `GET` | `/v1/workspaces` | List workspaces (tenant-scoped) |
| `GET` | `/v1/workspaces/{id}` | Manifest + artifact list (top-level `seat_state` is metadata only; the snapshot blob is never served) |
| `GET` | `/v1/workspaces/{id}/artifacts` | Artifact listing |
| `GET` | `/v1/workspaces/{id}/artifacts/{path}` | Raw artifact bytes |
| `POST` | `/v1/workspaces/{id}/fork` | Eager copy → new workspace id |
| `DELETE` | `/v1/workspaces/{id}` | Delete workspace + blobs |
| `POST` | `/v1/sessions/{id}/workspace/export` | Seat `SEAT_WORK_DIR` → workspace; with `workspace_id` **mirrors** (prunes durable paths absent from seat) |
| `POST` | `/v1/sessions/{id}/workspace/import` | Workspace → seat work dir (`replace` default true; respects `SEAT_WORK_MAX_BYTES`) |
| `GET` | `/v1/seats` | Per-worker inventory (`kind` + state + `session_id`/`vnc_url`/`job_id`); leased desktop `vnc_url` carries the per-lease view token (ops: free/parked tokenless) and desktop seats add `vnc_token_expires_at` / `vnc_control_code_expires_at` / `vnc_control_until`; phone seats add live `device_ready` / `device_state` / `device_serial` by default (`?device_status=0` to skip) + `physical_phones` summary (ops-only). Tenant callers see inventory/capacity only: foreign/free lease fields (session/agent/job/vnc/timestamps/phone bind) are `null` and `worker_base_url` is omitted; no live device probe |
| `GET` | `/v1/seats/{id}/devices` | Phone (ops-only): adb devices visible to the seat |
| `GET` | `/v1/seats/{id}/device` | Phone (ops-only): current bind + selected device — **preflight** before pinning a physical lease (`selected.state` should be `device`) |
| `POST` | `/v1/devices/register` | Phone (ops-only, physical): pick free unbound seat (or `seat_id`) + bind; if none and `PHONE_WARM_SPAWN_MAX>0`, spawn warm reserved worker; returns `seat_id` for lease pin |
| `POST` | `/v1/devices/unregister` | Phone (physical): destroy a **warm-spawned** seat (unbind + factory destroy); inventory seats use `/unbind` only |
| `POST` | `/v1/seats/{id}/pair` | Phone (ops-only, physical): wireless debugging `adb pair` (`connect` pairing host:port + `code`) — then `/bind`; refused while leased or on cloud seats |
| `POST` | `/v1/seats/{id}/bind` | Phone (ops-only, physical): runtime bind (`serial` / `connect` / optional `unlock`) — refused while leased or on cloud seats |
| `POST` | `/v1/seats/{id}/unbind` | Phone (ops-only, physical): clear runtime bind — refused on cloud seats |
| `GET` | `/health` · `/ready` | Ops aggregates |

MCP hosts (pi, Cursor, Claude Desktop) can skip the HTTP table: the stdio adapter `@useapron/mcp` wraps the same `/v1` routes as `apron_*` (lease/park/acquire/recycle, workspaces) + `computer_*` tools — [BINDING.md](BINDING.md) §8, [`packages/mcp/README.md`](packages/mcp/README.md).

Worker (internal; spawned k3s seats also require `X-Apron-Seat-Token` — see `APRON_SEAT_TOKEN` below): `GET /health` (includes `watch_token_present`), `GET /screenshot`, `POST /action`, `POST /utility` (opt-in), `POST /session/begin` (lazy Firefox start, called per fresh claim; body may carry `vnc_token` / `vnc_token_expires_at`), `POST /session/vnc-token` (set/rotate/revoke the per-lease view token), `POST /session/vnc-control` (arm control-code hash or disable), `POST /session/reset`, `POST /session/state/export|import` (profile snapshot), `POST /session/record/start|stop|discard`, `GET /session/record/{id}` (screen video; temp files wiped on reset).

**Desktop Watch (noVNC) auth:** the worker's `:6080` is a custom watch server (`server/watch_server.py`, replacing stock websockify). `GET /watch.html` (and `/vnc.html` alias; `/` redirects) serves the overlay wrapper for a valid `?token=`; a missing/invalid/expired token gets a friendly **`Lease ended`** page (200, not raw 403). The WebSocket `/websockify?token=…` is token-validated and proxied to `127.0.0.1:5900`; `/session/watch/status?token=` and `POST /session/watch/control {token, code|release}` back the overlay. Tokens are minted per leased interval (rotated on acquire/reattach; revoked on park/recycle/sweep/TTL; absolute `expires_at` also enforced worker-side), active viewers are dropped when the lease ends, and **view-only is the default** (`x11vnc -viewonly`). Control needs a code armed through `POST /v1/sessions/{id}/watch-control` and entered in the overlay (single-use, TTL, worker-side rate limit, audit-logged). Static noVNC JS/CSS assets remain tokenless (no seat data). Phone Watch (scrcpy-web / cloud `watch_url`) is unchanged and still static-URL read-only — documented follow-up gap. Never log `vnc_url`, `vnc_token`, or control codes.

Phone worker env: `ADB_SERIAL` (required if multiple devices), `ADB_CONNECT` (optional `host:port`), `ALLOW_EMPTY_DEVICE` (cloud worker: healthy before bind), `RESET_FORCE_STOP_PACKAGES` / `RECYCLE_CLEAR_PACKAGES` (comma package lists). Soft park → force-stop; recycle / idle wipe → `pm clear`.

Compose `phone-1` + `scrcpy-web` share the bridge network and host `~/.android`. **First-time wireless trust:** phone → Pair device with pairing code → `POST /v1/seats/{id}/pair` with that host:port + code (runs `adb pair` inside `phone-1` with the mounted keys), then `POST /v1/seats/{id}/bind` with the main Wireless debugging IP & port. USB: tap **Allow** once, then bind with `{"serial":"…"}`. Boot env `ADB_SERIAL`/`ADB_CONNECT` is an optional default; runtime bind updates Watch `vnc_url` with `?udid=`. Inventory `vnc_url` points at scrcpy-web (`http://localhost:6083/watch.html`). Watch is **read-only**; drive the device via gateway `POST …/action` or the physical phone.

### Cloud phone seats (`CloudPhoneProvider`)

Inventory seats may set `"provider": "phone-harness"` (kind still `phone`). On lease the gateway:

1. Calls the registered provider (`gateway/providers/`) — provision until ADB-ready
2. Binds `phone-cloud-1` with `connect` + vendor `unlock`
3. Sets lease `vnc_url` to the provider **watch_url** (view-only HITL)

Soft **park** keeps the cloud session (billing continues). **Recycle** / parked-idle free calls provider **teardown** (stops billing). Manual `/v1/seats/{id}/bind` is refused on cloud seats.

Add another ADB+watch vendor later: new module under `gateway/providers/`, `register()`, add id to `KNOWN_CLOUD_PROVIDERS` in `gateway/inventory.py`, inventory `provider` string. Pool never imports vendor SDKs.

Pool states: **free** → **leased** → **parked** (idle TTL) → free after reset for **static inventory**; single-use **factory** seats (**lease-burst** `ephemeral` and **warm-floor** `spawned_warm`) are **destroyed** on recycle / parked-idle TTL (never returned to free; warm floor spawns a fresh replacement — a used warm pod is never re-adopted as free on restart); **warm-spawned** physical seats survive recycle until `POST /v1/devices/unregister`.

**Shared-pool claim rule:** `shared_pool: true` PAYG tenants (non-ops) may claim **only factory-spawned seats** (`ephemeral` or `spawned_warm`) — static Compose inventory and phone seats are never claimable (`seat_id` pin → 404 `seat_not_found`; `kind=phone` → 503 / pin 404). Ops/OSS and `seat_ids` allowlist tenants keep claiming static inventory. Park → acquire keeps the same factory pod for the same tenant/session; recycle / parked TTL destroys it.

Capacity:

- **Reserved** Compose inventory (desktop + optional physical/cloud phone) — self-host/OSS, local dev/tests, allowlist tenants, dedicated customer stacks. Empty `[]` is allowed only when `SEAT_BURST_BACKEND=k3s` with `DESKTOP_BURST_MAX` / `PHONE_BURST_MAX` / `DESKTOP_WARM_MIN` / `PHONE_WARM_MIN` > 0 (hosted shared-pool shape).
- **Lease burst** (opt-in): when claimable seats of a `kind` are full → k3s `WorkerFactory` (`DESKTOP_BURST_MAX` / `PHONE_BURST_MAX`, default `0`; `DESKTOP_BURST_MAX` is total factory desktop capacity incl. warm floor + leased + parked). Phone burst = phone worker Pod + `CloudPhoneProvider` (not a physical phone; excluded from shared-pool beta — keep `PHONE_BURST_MAX=0`).
- **Warm floor** (opt-in, hosted PAYG): `DESKTOP_WARM_MIN` / `PHONE_WARM_MIN` (default `0` = off) keep that many free claimable factory seats; below the floor the gateway spawns a replacement into `state="free"` (`spawned_warm`), above it retires spawned-warm seats (static inventory is never destroyed). Warm-floor seats are **single-use**: recycle / parked-idle TTL destroys the pod and the floor spawns a fresh seat (never returned to free or reused across tenants); failed deletes retry/queue for sweep/reconcile and orphan reconcile cleans up live Jobs without state. Spawns count against `*_BURST_MAX` and are spawned off the request path (background). Phone free claimable = cloud-provider seats only.
- **Physical register** (ops): `POST /v1/devices/register` binds a physical phone; optional warm spawn when collection full (`PHONE_WARM_SPAWN_MAX`, default `0`). Agents pin with `seat_id`. Default `kind=phone` lease is **cloud-only**.
- **Hosted deployment shape:** shared-pool host runs **gateway + k3s only** (`COMPOSE_FILE=docker-compose.hosted.yml`, empty `gateway/workers.hosted-empty.json`, burst + warm floor); do **not** start Compose `worker-1`/`worker-2`/phone containers there. Compose workers remain for self-host/OSS, local dev/tests, and dedicated single-customer stacks. Phones are excluded from the shared-pool beta.

Plans: [`.cursor/plans/elastic_seats.plan.md`](.cursor/plans/elastic_seats.plan.md) (desktop + burst factory) · [`.cursor/plans/phone_seat_flows_8a1a7577.plan.md`](.cursor/plans/phone_seat_flows_8a1a7577.plan.md) (phone cloud default, pin, register, phone burst). Constraints: one desktop worker per seat; one ADB bind per phone worker.

## Conventions

- **Do not** put LLM calls in the gateway or worker. Bind models via `BINDING.md` / `schemas/`.
- Prefer **warm pool + park/reset** for reserved seats. Use **k3s burst** (not ad-hoc Docker socket) when you need elastic capacity beyond inventory.
- Keep worker `:8000` off the public/tailnet face; publish the watch server (`:6080`) + gateway via Caddy (or localhost only). Desktop Watch is token-auth and view-only by default; control is the `watch-control` code + overlay.
- Display: set **`ASPECT_RATIO`** (e.g. `16:9`, `16:10`) + **`WIDTH`**; `entrypoint.sh` derives `HEIGHT` (default `16:10` → 1280×800). Explicit `WIDTH`+`HEIGHT` with empty `ASPECT_RATIO` still works. VNC uses **local** `resize=scale`, not remote desktop resize.
- Gateway injects `autoconnect=1&resize=scale` on inventory `vnc_url` if missing, then appends the per-lease `token=…&expires_at=…` to a leased desktop `vnc_url` (preserving the existing query).
- **Import order is enforced** — `ruff check gateway` (config `ruff.toml`, isort rules only; `src = ["gateway"]` keeps gateway flat imports first-party). Style: stdlib → third-party → first-party (gateway modules), blank line between groups, alphabetical within group. CI runs it; when you touch a file, run `ruff check --fix <file>` so its imports are sorted in the same change.
- **Types are checked** — `pyright` from the repo root (config `pyrightconfig.json`, venv `.venv-test`, basic mode, include `gateway`). CI enforces 0 errors; prefer Optional narrowing (`assert x is not None`) over blanket ignores. Fresh checkout: `python -m venv --system-site-packages .venv-test && .venv-test/bin/pip install -r gateway/requirements-dev.txt`.
- **Keep gateway modules small and modular** — new HTTP route groups go in their own module under `gateway/routes/` (FastAPI `APIRouter`) registered from `app.py`; new business logic goes in a focused module (`gateway/wallet.py` is the reference) rather than growing `app.py`/`pool.py`. Refactors are separate, behavior-free PRs with the gateway suite green — see [`.pi/plans/gateway-modularization.md`](.pi/plans/gateway-modularization.md).
- **Dependency direction** — `app` → `routes` → lifecycle/domain modules → `pool`/stores. Route modules must not import each other's private helpers; `app.py` imports only `router`s from `routes.*` and pulls non-HTTP orchestration from the lifecycle modules (`session_lifecycle.py`, `workspace_sync.py`, `recording_lifecycle.py`). New non-HTTP orchestration goes in a flat focused module, not in a route module.
- **`is_ops` is not an authorization check in OSS mode** — with tenancy off `oss_context()` has `is_ops=True` for every request, including token-less ones when `COMPUTER_API_TOKEN` is unset. Privileged gates must use `is_privileged_ops(ctx)` (`gateway/auth.py`), which requires a hosted ops context or a configured+presented OSS token.
- **`TenantRegistry.upsert_tenant` replaces the whole tenant row** — partial updates must read the current row and `dataclasses.replace` it (or use `mutate_tenant`), or unrelated fields (`shared_pool`, `email`, `max_recording_bytes`, `managed_by`) are silently reset. Tenant writes fire registered change listeners (e.g. `tenant_quotas.attach_quota_sync` keeps recording/workspace byte quotas in sync without a restart).
- **Validate `tenants.json` before recreating the gateway** — `python3 scripts/check-tenants.py [path]` (or `$TENANTS_PATH`) reuses the loader's validation and reports every bad row with its index; the gateway itself fails fast at boot on the first bad row.

### Env that matters

| Variable | Meaning |
|----------|---------|
| `COMPUTER_API_TOKEN` | Bearer for gateway |
| `GATEWAY_PUBLIC_BASE` | Origin baked into `api_base` (e.g. `http://desk.hsv` on ThinkPad) |
| `ADMIN_UI` | Default `1` → gateway serves the `/admin` dashboard shell + guarded actions; `0` (or `false`/`off`) → `/admin*` returns 404 — [docs/admin-ui.md](docs/admin-ui.md) |
| `WORKER_INVENTORY_PATH` | Path to JSON array of seats (`url`, `vnc_url`, `kind`, optional `id`). Empty `[]` is accepted only when `SEAT_BURST_BACKEND=k3s` and a burst/warm-floor count > 0 (hosted shared-pool: `gateway/workers.hosted-empty.json`) |
| `WORKER_INVENTORY_FILE` | Host path Compose mounts to that file (default `./gateway/workers.json`) |
| `COMPOSE_PROFILES` | `phone` → `phone-1` + `scrcpy-web`; `phone-cloud` → `phone-cloud-1` (comma-combine both) |
| `ADB_SERIAL` / `ADB_CONNECT` | Default phone + scrcpy-web bind at boot (host must see the device; Allow once) |
| `SCRCPY_ADB_API_URL` | Gateway → scrcpy-web internal bind API (default `http://scrcpy-web:8001`) |
| `PHONE_HITL_URL` | Optional override mirrored into phone-1 health detail (default `http://localhost:6083/watch.html`) |
| `PHONE_HARNESS_API_KEY` | Bearer for Phone Harness (`pck_…`); required to lease cloud seats |
| `PHONE_HARNESS_API_BASE` | Default `https://api.phone-harness.com` |
| `PHONE_HARNESS_TIMEOUT_SEC` | Cloud session lifetime floor (default max(SESSION+PARKED, 900)) |
| `PHONE_HARNESS_PROFILE_ID` | Optional persistent harness profile |
| `REQUIRE_WORKER_INVENTORY` | Compose/`Dockerfile.gateway` set to `1` — refuse legacy URL lists |
| `UTILITY_TOOLS` | `1` → desktop worker Kimoyo toolbox (`POST …/utility`); default off |
| `SEAT_WORK_DIR` | Hot seat files for utilities (default `/home/agent/work`; wiped on recycle) |
| `SEAT_WORK_MAX_BYTES` | Hard ceiling for `SEAT_WORK_DIR` (default `268435456` = 256 MiB); utility `run` / seed fail closed (413) when exceeded |
| `SEAT_SEED_DIR` / `SEAT_SEED_HOST_DIR` | Read-only fixtures → work dir on boot + after hard recycle (default Compose mount `demos/fixtures/seat-work-seed`) |
| `WORKSPACE_DIR` | Gateway durable workspace blob root (Compose `/data/workspaces`) |
| `POOL_STATE_DIR` | Durable lease/park snapshot (`session_id` for reserved + burst); Compose `/data/pool-state`; unset disables |
| `WORKSPACE_MAX_BYTES` | Per-workspace durable cap (default 256 MiB; keep ≤ hot seat max for full attach) |
| `VNC_VIEWONLY` | Desktop worker `x11vnc` view-only default (`1`); `0` dev/self-host opt-out starts x11vnc interactive (token auth still applies) |
| `APRON_SEAT_TOKEN` | Worker-side per-lease control token (set only on k3s-spawned seat Jobs; gateway mints a random value per spawn and sends `X-Apron-Seat-Token` on every worker call). All internal routes except `GET/HEAD /health` and `/ready` reject missing (401) / wrong (403) tokens. Unset/empty = auth disabled (static Compose / self-host seats stay tokenless). Token dies with the single-use pod and is never logged or exposed via `/v1/seats` |
| `WORKSPACE_TTL_SEC` | Delete expired workspaces (default 7d) |
| `SEAT_STATE_MAX_BYTES` | Per-workspace cap for the opt-in `preserve_state` Firefox profile snapshot (default 128 MiB = 134217728); counts toward workspace cap + tenant usage |
| `SESSION_TTL_SEC` / `PARKED_TTL_SEC` | Lease and parked idle TTLs |
| `RECORDING_DIR` | Journal root (Compose volume `/data/recordings`) |
| `RECORDING_TTL_SEC` | Delete journals after this (default 7d); **not** the same as park TTL |
| `RECORD_SESSIONS_DEFAULT` | `1` → every lease records unless `record: false` |
| `RECORDING_MAX_FRAME_BYTES` | Skip oversized frames (event note only) |
| `RECORD_VIDEO_FPS` | Worker screen capture fps for `record_video: true` (default 10, max 30) |
| `RECORD_VIDEO_MAX_SEC` | Hard cap per leased-interval video segment in seconds (default 600) |
| `RECORD_VIDEO_MAX_BYTES` | Hard cap per video segment in bytes (default 268435456 = 256 MiB) |
| `USAGE_ENABLED` | `1` → append usage-ledger events to `$USAGE_DIR/usage.jsonl`; unset/`0` (default) disables the ledger (`GET /v1/usage` still answers zeros) |
| `USAGE_DIR` | Usage ledger dir (default `$POOL_STATE_DIR/usage`; Compose volume `/data/usage`) |
| `METER_MIN_ACTIVE_SEC` | Minimum billable active seconds per lease interval (default `30`) |
| `PARKED_FREE_GRACE_SEC` | Free parked seconds before parked billing applies (default `300`; cloud phone seats are never free-graced) |
| `PARKED_RATE_FACTOR` | Parked seconds billed at this fraction of the active rate (default `0.25`) |
| `WALLET_ENABLED` | `1` → prepaid wallet ledger (`$USAGE_DIR/wallet.jsonl`), usage charging, `GET /v1/wallet`, `POST /v1/billing/topup`, lease `402 insufficient_balance` enforcement; default off (self-host unchanged) — [docs/hosted.md](docs/hosted.md) |
| `WALLET_RATE_DESKTOP_USD_PER_HOUR` / `WALLET_RATE_PHONE_USD_PER_HOUR` / `WALLET_RATE_STORAGE_USD_PER_GB_MONTH` | Wallet rates (unset = `0`; all zero → boot warning, no charges; storage charges stay `0` until the usage `snapshot_storage` producer is wired) |
| `WALLET_LOW_BALANCE_USD` / `WALLET_MIN_LEASE_RESERVE_USD` | Low-balance flag + log threshold (default `1.00`) and required balance headroom before a new lease (default `0` = block only at `<= 0`) |
| `WALLET_CHARGE_INTERVAL_SEC` | Minimum seconds between wallet charge cycles (default `60`; reaper ticks 15 s) |
| `BILLING_TOPUP_SUCCESS_URL` / `BILLING_TOPUP_CANCEL_URL` | Optional top-up Checkout return pages (default to `BILLING_SUCCESS_URL` / `BILLING_CANCEL_URL`) |
| `RECORDING_BACKEND` | `local` (default) or `s3` (R2/S3) — [docs/hosted.md](docs/hosted.md) |
| `RECORDING_S3_*` | Bucket / prefix / endpoint / keys when backend is `s3` |
| `TENANTS_PATH` | Optional tenants JSON (hosted soft isolation); unset = OSS single-token — [docs/hosted.md](docs/hosted.md) |
| `PROVISIONING_TOKEN` | Separate high-entropy Bearer for `POST /v1/admin/tenants` (issues `cwa_…` agent + `svc_…` server keys once; sets `managed_by: "provisioner"`) and the scoped `/v1/admin/tenants/{id}/topup` · `/wallet` · `/usage` routes for provisioner-managed shared-pool tenants (never `COMPUTER_API_TOKEN` or a tenant key); unset → 404; needs a writable tenants directory — [docs/hosted.md](docs/hosted.md) |
| `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` | Hosted default lease concurrency when neither tenant field nor plan sets it; unset/empty/`0` = unlimited — [docs/hosted.md](docs/hosted.md) |
| `STRIPE_SECRET_KEY` (+ webhook/success/cancel/topup URLs) | Optional hosted billing; one-off Checkout wallet top-ups (`POST /v1/billing/topup`) credited by the signed webhook; tenants are ops/`apron-web` created — [docs/hosted.md](docs/hosted.md) Billing |
| `ABUSE_RATE_LIMIT_*` / `ABUSE_DISABLED_TENANT_IDS` | Hosted rate limits + kill switch when tenancy on — [docs/hosted.md](docs/hosted.md) Abuse limits |
| `COMPOSE_FILE` | Burst toggle: `docker-compose.yml:docker-compose.burst.yml` then `docker compose up` (overlay mounts kubeconfig + manifests). **Hosted shared pool:** `docker-compose.hosted.yml` (gateway only + k3s; no Compose workers) |
| `SEAT_BURST_BACKEND` | `disabled` (default) or `k3s` — on-demand worker factory. With `k3s` + a burst/warm-floor count > 0, an empty inventory `[]` is allowed |
| `DESKTOP_BURST_MAX` / `PHONE_BURST_MAX` | Max factory seats of a kind (default `0`; burst overlay defaults desktop to `1`; hosted compose defaults desktop to `2`). For desktop this is **total** factory capacity: warm floor + leased + parked. Shared-pool beta uses desktop only |
| `DESKTOP_WARM_MIN` / `PHONE_WARM_MIN` | Target free spare factory seats (`0` = off); below the floor spawn replacements into `free` (needs `*_BURST_MAX ≥ floor` + headroom; disabled burst backend leaves floor unmet). Warm-floor seats are single-use (destroyed on recycle/TTL; floor respawns) |
| `KUBECONFIG_FILE` | Host kubeconfig path for burst overlay (default `~/.kube/config` → `/kube/config` in gateway) |
| `SEAT_BURST_KUBE_SERVER_HOST` | Rewrite kubeconfig `127.0.0.1`/`localhost` → this host inside gateway (OrbStack default `k8s.orb.local`) |
| `SEAT_BURST_CONTROL_URL_TEMPLATE` | Burst worker control URL (`{service}` `{namespace}` `{job}`); default `*.svc.cluster.local:8000` |
| `PHONE_BURST_PROVIDER` | Cloud provider id for phone burst seats (default `phone-harness`) |
| `SEAT_BURST_DESKTOP_IMAGE` | k3s desktop worker image (default `apron-worker:local`) |
| `SEAT_BURST_PHONE_IMAGE` | k3s phone worker image (default `apron-phone:local`) |
| `PHONE_WARM_SPAWN_MAX` | Max register-spawned reserved physical seats (default `0` = bind existing only) |
| `KUBECONFIG` | kubeconfig for k3s burst (when backend is `k3s`) |

**Tenant fields (`tenants.json`):** `keys` holds structured hashed API keys: `[{id, hash, kind, label?, created_at, revoked_at?}]` (`hash` = 64-char lowercase SHA-256 hex of the plaintext key; `kind` = `agent` (`cwa_…`, full tenant `/v1` API) or `server` (`svc_…`, only `GET /v1/wallet`, `GET /v1/usage`, `POST /v1/billing/topup`, and tenant key management `/v1/keys*`; **403** `key_scope` elsewhere); key `id`s and hashes must be unique across active/revoked entries and tenants; revoked entries never authenticate; plaintext keys are never stored). Key lifecycle via `GET/POST /v1/keys`, `DELETE /v1/keys/{key_id}`, `POST /v1/keys/{key_id}/rotate` (tenant `svc_…` key, agent keys only) and `GET/POST /v1/admin/tenants/{id}/keys`, `DELETE …/keys/{key_id}`, `POST …/keys/{key_id}/rotate` (`PROVISIONING_TOKEN`, any kind incl. server-key recovery) — [docs/v1.md](docs/v1.md) **Keys (management)**. Legacy `api_keys` / `api_key_hashes` rows were removed and are rejected at boot. `managed_by` is `"provisioner"` on tenants created by `POST /v1/admin/tenants`; the provisioner-scoped `/v1/admin/tenants/{id}/{topup,wallet,usage,keys*}` routes require `shared_pool: true` **and** `managed_by: "provisioner"` (else 404). Hosted launch tenants are shared-pool PAYG: `shared_pool: true` with empty `seat_ids` → **factory-spawned k3s desktop seats only** (lease-burst + warm-floor, single-use, destroyed on recycle/parked TTL) within `*_BURST_MAX`; static inventory and phone seats excluded; auth stays tenant-scoped (`shared_pool` defaults `false`). `seat_ids` is an optional per-tenant allowlist for reserved tenants and ops pinning (required empty when `shared_pool: true`; a tenant with neither claims nothing). `plan` is an optional preset (`gateway/plans.py` `starter`/`pro`) supplying only `max_concurrent_leases` / `parked_ttl_sec` defaults — not a subscription or seat entitlement. `max_concurrent_leases` is optional: omit/`null` = inherit (plan → `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` → unlimited); a number ≥ 1 is an explicit override. `parked_ttl_sec` is optional: omit/`null` = inherit (plan → `PARKED_TTL_SEC`); min 30 s; stored on the parked slot and persisted in lease state; set `300` for opt-in auto-recycle at the free grace. Concurrency counts leased + parked; reattach does not consume a slot.

**Per-environment inventory:** do not reuse one `vnc_url` across hosts. Point `.env` at the right file:

- Local desktop-only: `WORKER_INVENTORY_FILE=./gateway/workers.json`
- Local + physical phone: `workers.with-phone.json` + `COMPOSE_PROFILES=phone`
- Local + cloud (and optional physical): `workers.with-phone-cloud.json` + `COMPOSE_PROFILES=phone-cloud` (add `phone` if both)
- ThinkPad/Caddy: copy `gateway/workers.hsv.example.json` → e.g. `gateway/workers.hsv.json`, edit hostnames (includes optional `phone1`)
- Hosted shared-pool (k3s-only): `gateway/workers.hosted-empty.json` (`[]`) + `docker-compose.hosted.yml` + `deploy/hosted-caddy.example.caddyfile` — [docs/hosted.md](docs/hosted.md)
- Hosted dedicated/reserved desktop (Compose stack): `gateway/workers.hosted.example.json` + `docker-compose.yml` — self-host/allowlist/dedicated stacks
- Hosted beta ops (deploy / alerts / capacity / recording backup): [docs/hosted-ops.md](docs/hosted-ops.md)
- Hosted security (threat model / isolation / token rotation / port check): [docs/hosted-security.md](docs/hosted-security.md)

On boot the gateway **logs each seat** (`id`, `kind`, `provider`, `url`, `vnc_url`) and **exits** if the mount is missing/invalid (Docker empty-dir footgun), the inventory is empty without a k3s factory source, or an inventory `provider` is unregistered. Confirm with `GET /v1/seats` after up (hosted shared pool starts with zero static seats and warm-floor/burst seats appear as the factory spawns them).

Legacy (only if `WORKER_INVENTORY_PATH` is unset and `REQUIRE_WORKER_INVENTORY` is off): `WORKER_URLS` + `WORKER_VNC_URLS` → all `desktop`.

## ThinkPad / Caddy (`.hsv`)

Match relay-os deploy style: backends on `127.0.0.1`, Caddy Host routing, laptop `/etc/hosts` → Tailscale IP.

Suggested names: **`desk.hsv`** / **`desk1.hsv`** / **`desk2.hsv`**, or the live Desk deploy pair **`cu-gateway.hsv`** / **`cu1.hsv`** / **`cu2.hsv`** (phone HITL e.g. **`cu-phone.hsv`**). Laptop install + Settings: `relay-os/apps/relay-desk/LAPTOP.md`.

Phone ADB must reach the device **from the ThinkPad** (wireless ADB preferred; USB into ThinkPad OK). Laptop-only USB does not attach to a ThinkPad-hosted `phone-1`.

On deploy hosts, bind Compose ports to loopback:

```yaml
ports:
  - "127.0.0.1:9000:9000"
  - "127.0.0.1:6081:6080"
  - "127.0.0.1:6082:6080"
  - "127.0.0.1:6083:8000"   # scrcpy-web (profile phone)
```

Caddy Host route for phone Watch (apply on the deploy host; see also `relay-os/apps/relay-desk/LAPTOP.md`):

```caddy
cu-phone.hsv {
  reverse_proxy 127.0.0.1:6083
}
```

Set `GATEWAY_PUBLIC_BASE` and edit the inventory JSON `vnc_url`s to those hostnames (see `gateway/workers.hsv.example.json` — phone uses `https://cu-phone.hsv/watch.html`). Keep desktop worker `url`s as Docker DNS; phone control URL is `http://phone-1:8003` when using the Compose `phone` profile (bridge).

## Relay OS

- Package: `@relay/engines-computer` (`ExecutionEngine` type `"computer"`)
- CommunityEngager: `REDDIT_TRANSPORT=computer` is **evidence-only** (lease → open thread URL → screenshot → release; **never posts**). Needs `COMMUNITY_POST_MODE=auto` to reach execute; `COMPUTER_GATEWAY_URL` + matching token.

### Downstream bind notes (phone) — no relay-os changes required for phase 1

Agents can curl this gateway today. When Relay grows phone seats, keep inference/persona in relay-os and treat this repo as the device control plane only.

| Relay surface | Suggested change (later) |
|---------------|--------------------------|
| `@relay/engines-computer` | Pass `kind: "phone"` on `POST /v1/sessions` (cloud default). Optional `seat_id` when Desk pre-registered a physical phone. Forward phone action bodies (`swipe`, `long_press`, `launch`, `key` with `back`/`home`/`recents`, optional `ref`). Prefer `GET …/observe` when the loop is vision+tree; fall back to screenshot pixels for custom views (Reels, etc.). |
| `@relay/browse-policy` (or phone system prompt) | Phone priors: swipe-heavy navigation, avoid desktop chords (`ctrl+l`), use `launch`/`uri` to open apps, `home`/`back` for system chrome. HITL **Watch** via lease `vnc_url` (scrcpy-web / `cu-phone.hsv`). |
| Desk / Settings | `/v1/seats` exposes `kind`, `provider`, `ephemeral`, `warm_spawned`, `bound_serial`. Physical prep: `POST /v1/devices/register` → copy `seat_id` into the run; Watch via `vnc_url`. Cloud: omit `seat_id` on lease (no manual bind). |
| Desk take-over (intervene) | **relay-os Desk** — when `need_human`, drive via gateway `POST …/action` (same control plane as the agent), not by injecting clicks into scrcpy-web. Physical phone OK for local dogfood. |
| ThinkPad Caddy / `cu-phone.hsv` | **Deploy + Desk docs** (`relay-os/apps/relay-desk/LAPTOP.md`) — live Caddyfile Host route → `127.0.0.1:6083`. This repo documents the snippet and ships `workers.hsv.example.json`; applying Caddy on the host is not an Apron code change. |
| CommunityEngager | Stay **desktop evidence-only** unless an explicit phone transport is designed; do not silently lease `kind=phone` for Reddit. |

Park/recycle semantics: phone park → soft force-stop (packages stay logged in); recycle → `pm clear` on configured packages — map Relay “job done” to recycle only when a clean app state is intended.

Phone HITL Watch contract (this runtime): Compose `scrcpy-web` on `:6083` is **read-only**; inventory `vnc_url` is `http://localhost:6083/watch.html` or `https://cu-phone.hsv/watch.html`. Cloud seats use the provider `watch_url` instead. See [`.cursor/plans/phone_seat_flows_8a1a7577.plan.md`](.cursor/plans/phone_seat_flows_8a1a7577.plan.md) (selection + register + burst) and older HITL notes under `.cursor/plans/phone_scrcpy_web_hitl.plan.md` if present.

## Out of scope (for now)

- Multi-cluster / HPA-based scaling (lease-demand burst is opt-in via `*_BURST_MAX`; see elastic + phone_seat_flows plans)
- Gateway-hosted vision/LLM loops
- Auto CAPTCHA solve
- Reliable Cmd+V into noVNC canvas (use `type` action or noVNC clipboard UI)
- Non-ADB cloud tooling inside `CloudPhoneProvider` (different worker/kind)
- Lease-time spawn of **physical** workers (physical phones grow via register / warm spawn only)

## Quick bind loop

```
POST /v1/sessions → screenshot → model → POST .../action → … → DELETE /v1/sessions/{id}
```

## Apron CUA recipe (MCP hosts / pi)

Gold path: `apron_workspace_create` → `apron_lease { workspace_id, workspace_auto_export: true }` → work (`computer_screenshot` → `computer_click` / `computer_type` / `computer_key` / `computer_scroll`, verify, export if needed) → `apron_recycle` when done. Seats are sticky per host process (`job_id` defaults to a random per-process id; pass a stable `job_id` / `APRON_JOB_ID` or pin `seat_id` to resume across restarts). `apron_park` = pause (warm, still holds a seat slot until `PARKED_TTL_SEC`); `apron_recycle` = done (wipes + frees now). Announce every release; preference: recycle when the user is finished, park + ask when unsure. On exit `APRON_ON_EXIT=park|recycle|none` applies (phone seats always recycle; stdin EOF/transport close is hooked too).

Desktop Firefox starts **lazily on each fresh lease** (`POST /session/begin`, ~2–4 s cold start): a free seat's noVNC shows the bare desktop, and `/session/reset` leaves Firefox stopped. With `preserve_state: true` (desktop, requires `workspace_id`), recycle / parked-idle sweep snapshot the Firefox profile (cookies/logins, unencrypted for `WORKSPACE_TTL_SEC`) into the workspace's reserved `seat-state/` blob, and the next fresh lease on that workspace restores it before Firefox starts.

See `BINDING.md` for curl / Python / fetch examples and tool JSON; MCP hosts lease/drive the same loop via `@useapron/mcp` (`pi mcp add apron -- npx -y @useapron/mcp`, BINDING.md §8).
