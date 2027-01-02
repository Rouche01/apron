# Hosted mode (tenancy + public URLs)

Invite-only / multi-customer mode on **one** gateway process. The **launch hosted model is shared-pool pay-as-you-go**: a tenant with `shared_pool: true` (empty `seat_ids`) claims only **k3s single-use desktop seats** — lease-burst or warm-floor seats spawned by the WorkerFactory within the global `*_BURST_MAX` ceiling — never static Compose inventory and never phones. Each seat is kept across park → acquire for the same tenant/session and destroyed on recycle or parked-idle TTL; the warm floor spawns a fresh replacement. Shared-pool tenants are capped by layered `max_concurrent_leases` and gated by the prepaid wallet. Per-tenant seat allowlists (`seat_ids`) remain supported for reserved tenants and ops pinning, but reserved-seat tenants are **deferred for launch**. OSS single-token mode is unchanged when `TENANTS_PATH` is unset.

**Hosted deployment shape:** run **gateway + k3s only** (`COMPOSE_FILE=docker-compose.hosted.yml`, empty reserved inventory [`gateway/workers.hosted-empty.json`](../gateway/workers.hosted-empty.json)). Do **not** start `worker-1`/`worker-2`/phone Compose containers on the shared-pool host — Compose workers stay for self-host/OSS quickstart, local dev/tests, and **dedicated single-customer stacks** (the hard-isolation escape hatch). Phones (cloud + physical, pin + burst) are excluded from the shared-pool beta. See **Hosted deployment shape** below.

Also covered here: **public `GATEWAY_PUBLIC_BASE` + desktop Watch URLs** behind LB/Caddy (phone Watch later).

**Ops (deploy, alerts, capacity, recording backup):** [hosted-ops.md](hosted-ops.md).  
**Security (threat model, isolation, token rotation, port check):** [hosted-security.md](hosted-security.md).

## Enable

1. Copy [`gateway/tenants.example.json`](../gateway/tenants.example.json) → e.g. `gateway/tenants.json` and replace the placeholder `keys` rows with the SHA-256 hashes of your real keys (shared-pool PAYG tenant: `shared_pool: true` + empty `seat_ids`; optional allowlist tenant: `seat_ids`; see **Manual onboarding** below for generating + hashing a key).
2. Point the gateway at it:

```bash
# .env / Compose
TENANTS_PATH=/etc/computer/tenants.json
COMPUTER_API_TOKEN=ops-secret   # ops principal: all seats (Desk / bind / register)
# Only for /v1/admin/tenants* (server-side provisioning + scoped tenant services; never COMPUTER_API_TOKEN)
PROVISIONING_TOKEN=high-entropy-provisioner-secret
```

Compose mount example (invite-only — ops edits `tenants.json` by hand):

```yaml
environment:
  TENANTS_PATH: /etc/computer/tenants.json
volumes:
  - ./gateway/tenants.json:/etc/computer/tenants.json:ro
```

**Automated provisioning** (`POST /v1/admin/tenants`, e.g. `apron-web` signup) writes
`tenants.json` in place with temp-file + `os.replace`, so mount a writable
**directory**, not a single file (replacing over a single-file bind mount fails with
`EROFS`/`EBUSY`):

```yaml
environment:
  TENANTS_PATH: /etc/computer/tenants/tenants.json
  PROVISIONING_TOKEN: ${PROVISIONING_TOKEN}
volumes:
  - ./deploy/tenants:/etc/computer/tenants:rw
```

The invite-only single-file `:ro` mount still works when the provisioning endpoint
is unused (the gateway's billing routes only read `tenants.json`). Directory must
already contain `tenants.json` (seed it from `gateway/tenants.example.json`).

3. Validate the file, then recreate gateway:

```bash
# Reports every invalid row with its index (exit 1); boot fails fast on the first one.
# Run from the repo root; pass a path or set TENANTS_PATH (no argument).
python3 scripts/check-tenants.py gateway/tenants.json
docker compose up -d --force-recreate gateway
```

### Onboard a PAYG tenant

**Automated (recommended for `apron-web` signup / a server-side provisioner).**
With a writable tenants directory and a separate high-entropy `PROVISIONING_TOKEN`
(never `COMPUTER_API_TOKEN`), the provisioner calls `POST /v1/admin/tenants` with
the customer API's Bearer token set to `PROVISIONING_TOKEN`:

```bash
curl -s -X POST "$GW/v1/admin/tenants" \
  -H "Authorization: Bearer $PROVISIONING_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"email":"buyer@example.com","plan":"starter","max_concurrent_leases":1,"parked_ttl_sec":300}'
```

- Creates a shared-pool PAYG tenant (`shared_pool: true`, empty `seat_ids`, generated
  `t_…` id, `managed_by: "provisioner"`) and returns **201**
  `{"tenant_id", "api_key", "server_key", "tenant"}` with `Cache-Control: no-store`.
  `api_key` (`cwa_…`, `kind: agent`) is the customer/agent key; `server_key`
  (`svc_…`, `kind: server`) is the `apron-web` server-to-server credential. Both
  are shown **once**; only their SHA-256 digests are written to `tenants.json` in
  the structured `keys` list (with random `k_…` key ids, `kind`, `created_at`) —
  never log or persist plaintext keys server-side. The gateway logs
  `provisioning audit action=create` with the tenant id plus each key's id, kind
  and fingerprint (never secrets).
- **Server key scope:** `svc_…` is accepted only on `GET /v1/wallet`, `GET /v1/usage`,
  `POST /v1/billing/topup` and tenant key management (`GET/POST /v1/keys`,
  `DELETE /v1/keys/{key_id}`, `POST /v1/keys/{key_id}/rotate`); every other route
  (sessions, seats, workspaces, recordings, watch-control/action, system-info, …)
  returns **403** `key_scope`. Agent keys (`cwa_…`) keep the full tenant `/v1` API.
- Auth: `PROVISIONING_TOKEN` only — `COMPUTER_API_TOKEN` and tenant keys get **401**;
  **404** when `PROVISIONING_TOKEN` is unset or tenancy is off; **400** unknown `plan`;
  **429** per-IP limit (`ABUSE_RATE_LIMIT_PROVISIONING_RPM`, default 20/min);
  **503** `provisioning_unavailable` when the registry has no writable path, or
  `provisioning_misconfigured` if `PROVISIONING_TOKEN` equals the ops token or matches
  a tenant API key (fail closed). See
  [v1.md](v1.md) **Tenant provisioning (server-side)**.
- No caller-chosen tenant id, and no caller-supplied key: the endpoint always mints
  the id and both keys. The provisioner can then start a top-up and read wallet/usage
  for the provisioned shared-pool tenant with
  `POST /v1/admin/tenants/{tenant_id}/topup`,
  `GET /v1/admin/tenants/{tenant_id}/wallet` and
  `GET /v1/admin/tenants/{tenant_id}/usage` (same `PROVISIONING_TOKEN` and gate).
  Those service routes require `shared_pool: true` **and**
  `managed_by: "provisioner"` — manually added shared-pool rows return **404**.
  `apron-web` can alternatively call the customer routes with the tenant's
  `server_key`. The customer-key route `POST /v1/billing/topup` is unchanged.
- **Key management (`apron-web` flow):** the create response gives `apron-web` the
  tenant's `agent` key (`cwa_…`, deliver once) and `server` key (`svc_…`, store
  encrypted server-side). Logged-in requests use the tenant's `svc_…` key; the
  API-keys page uses it on `GET /v1/keys` (list metadata), `POST /v1/keys` (issue
  an `agent` key, plaintext once, `Cache-Control: no-store`),
  `DELETE /v1/keys/{key_id}` (soft-revoke) and
  `POST /v1/keys/{key_id}/rotate` (replace an agent key, same kind/label). A
  `svc_…` key can never list, issue, revoke, or rotate `server` keys. If
  `apron-web` loses its server key, the provisioner recovers with
  `PROVISIONING_TOKEN` on `/v1/admin/tenants/{id}/keys*` (list either kind, issue
  a new `server` key, revoke/rotate server keys including the last active one).
  Listings never include hashes or plaintext; `tenants.json` stores only SHA-256
  digests; key operations log `keys audit action=key_issue|key_revoke|key_rotate`
  with actor/tenant/key id/kind/fingerprint (never secrets). Details:
  [v1.md](v1.md) **Keys (management)**; end-to-end sample flow:
  [apron-web-flow.md](apron-web-flow.md).

**Manual (invite-only launch).** Ops can still onboard a tenant by hand (the `:ro`
single-file mount is fine for this):

1. Generate a high-entropy key:
   - agent key: `python3 -c "import secrets; print('cwa_' + secrets.token_urlsafe(32))"`
   - server key (only if `apron-web` calls the gateway directly):
     `python3 -c "import secrets; print('svc_' + secrets.token_urlsafe(32))"`
2. Hash it (never put the plaintext key in `tenants.json`):

```bash
python3 -c "import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())" '<plaintext-key>'
```

3. Add/update the row in `tenants.json` — `shared_pool: true`, empty `seat_ids`,
   explicit `max_concurrent_leases` (and optional `email`, `max_lease_ttl_sec`,
   `max_recording_bytes`; example in [`gateway/tenants.example.json`](../gateway/tenants.example.json)).
   Append a `keys` entry (or add a new row) with:

```json
{
  "id": "k_abc123def456",
  "hash": "<64-char lowercase sha256 hex>",
  "kind": "agent",
  "label": "customer agent key",
  "created_at": "2026-01-01T00:00:00Z"
}
```

   `id` is a random key id (`k_` + 12 lowercase alnum, unique across all tenants);
   `kind` is `agent` (`cwa_…`) or `server` (`svc_…`); `label` and `revoked_at` are
   optional. To soft-revoke later, set `"revoked_at": "<ISO timestamp>"` on the entry
   (keep it for audit; auth ignores revoked keys).
4. Validate the file (command above), recreate gateway, and verify the key
   authenticates: `curl -s -H "Authorization: Bearer <key>" "$GW/v1/wallet"`.
5. Deliver the key once over a secure channel. For provisioned shared-pool tenants
   use the key-management endpoints (`/v1/keys*` with a `svc_…` key, or
   `/v1/admin/tenants/{id}/keys*` with `PROVISIONING_TOKEN`). For hand-added rows
   (no managed_by), add the new hashed `keys` entry, set `revoked_at` on the old
   one (or set `"disabled": true` for the whole tenant), and recreate gateway again
   — see [`hosted-security.md`](hosted-security.md) **Token rotation**.

**Schema note / one-time conversion:** `tenants.json` uses only the structured
hashed `keys` list. Legacy plaintext `api_keys` and `api_key_hashes` rows were
removed and are **rejected at boot** (fail loudly, no silent compatibility). If you
have an old self-host file, convert each plaintext key once with the hash command
above into a `keys` entry before upgrading. Rollback to an older gateway will not
understand `keys`; do not roll back on a live deployment without converting back
or recreating tenants.

The tenant-scoped top-up credential gap is resolved for provisioned shared-pool
tenants via the provisioner-scoped endpoints above and the `server_key`; residual
notes and other follow-ups: `.pi/plans/payg-tenant-onboarding.md`.

## Auth

| Bearer | Access |
|--------|--------|
| Agent key `cwa_…` from `tenants.json` `keys` (`kind: "agent"`) | Full tenant `/v1` API: shared-pool PAYG (`shared_pool: true`): factory-spawned k3s seats only (never static inventory or phones); allowlist/reserved tenant: only its `seat_ids`; own sessions + recordings + wallet/usage/topup |
| Server key `svc_…` from `tenants.json` `keys` (`kind: "server"`) | Tenant-scoped **server-only** routes: `GET /v1/wallet`, `GET /v1/usage`, `POST /v1/billing/topup`, and tenant key management (`GET/POST /v1/keys`, `DELETE /v1/keys/{key_id}`, `POST /v1/keys/{key_id}/rotate`; agent keys only). Every other route (sessions, seats, workspaces, recordings, watch-control/action, system-info, …) → **403** `key_scope` |
| `COMPUTER_API_TOKEN` | Ops — all seats / sessions / recordings |
| `PROVISIONING_TOKEN` | Provisioner only: `POST /v1/admin/tenants` plus scoped `/v1/admin/tenants/{id}/topup` · `/wallet` · `/usage` · `/keys*` for provisioner-managed (`managed_by: "provisioner"`) shared-pool tenants (never maps to ops; cannot lease). 404 when unset |
| Missing / wrong | **401** |

When `TENANTS_PATH` is unset: legacy OSS behavior (`COMPUTER_API_TOKEN` optional in dev).

## Isolation rules

- Shared-pool PAYG tenants may lease / pin **only factory-spawned seats** (`ephemeral` lease-burst or `spawned_warm` warm-floor). Static inventory seats — free or parked, desktop or phone — are never claimable; a static `seat_id` pin returns **404** `seat_not_found` (no existence leak). Phone leases (`kind: phone`) return no capacity for shared-pool tenants.
- Allowlist tenants lease / pin only within `seat_ids` (foreign pin → **404**); ops/OSS unchanged (static inventory claimable).
- Cross-tenant session id on screenshot/action/release → **404**
- `GET /v1/seats` and recordings list are filtered per tenant (shared-pool tenants see inventory/capacity, like ops minus foreign lease data; allowlist tenants see only `seat_ids`)
- Lease-burst: shared-pool tenants may burst within the global `DESKTOP_BURST_MAX` ceiling (phone burst is not used for shared pool); allowlist tenants do **not** burst outside their `seat_ids`

## Capacity model + metering

**Single-use k3s pool + per-tenant caps** (launch PAYG; allowlists optional for reserved tenants; still not a full autoscaler).

| Field | Meaning |
|-------|---------|
| `keys` | Structured list of hashed tenant API keys: `[{id, hash, kind, label?, created_at, revoked_at?}]` (`id` unique across tenants; `hash` 64-char lowercase SHA-256 hex of the plaintext key; `kind` `agent` \| `server`; optional `label`; `created_at` ISO timestamp; optional `revoked_at` soft-revokes while keeping the entry for audit). Plaintext keys are never stored; revoked keys never authenticate; duplicate key ids or hashes across active/revoked entries or tenants fail validation. Legacy `api_keys` / `api_key_hashes` rows are rejected at boot |
| `managed_by` | Optional owner marker. `create_payg_tenant` writes `"provisioner"`; the provisioner-scoped `/v1/admin/tenants/{id}/{topup,wallet,usage,keys*}` routes require `shared_pool: true` **and** `managed_by: "provisioner"` (else **404**). Manually added shared-pool rows omit it |
| `seat_ids` | Optional allowlist of inventory seats this tenant may claim — for reserved tenants and ops pinning (required empty when `shared_pool: true`; a tenant with neither claims nothing) |
| `shared_pool` | Optional bool (default `false`; launch PAYG tenants set `true`). Shared-pool entitlement: factory-spawned k3s desktop seats only (lease-burst + warm-floor, single-use, destroyed on recycle / parked TTL) within `*_BURST_MAX`; static inventory and phones excluded; auth stays tenant-scoped |
| `max_concurrent_leases` | Optional max **leased + parked** sessions owned by the tenant. Omit/`null` = inherit: plan (`gateway/plans.py` `PLANS`) → `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` → unlimited. `plan` is a defaults preset only (`starter`/`pro`), not a billing entitlement. A number ≥ 1 is an explicit override |
| `max_lease_ttl_sec` | Optional clamp on lease / heartbeat / acquire TTL (min 30) |
| `parked_ttl_sec` | Optional parked-idle TTL override (seconds, min 30). Omit/`null` = inherit: plan → global `PARKED_TTL_SEC` (default 1800). Set `300` for opt-in auto-recycle at grace |

| Behavior | What happens |
|----------|----------------|
| New lease while at cap | **429** `tenant_lease_cap` (plan overage — not the same as pool empty) |
| New lease with low wallet balance (`WALLET_ENABLED=1`) | **402** `insufficient_balance` — see **Prepaid wallet (PAYG)** |
| Reattach (`job_id` / parked pin) | Does **not** consume an extra concurrent slot |
| No free seat | **503** `no free … workers` (capacity) — allowlist tenants: none free in `seat_ids`; shared-pool: no free factory seat and burst unavailable |
| On-the-fly new computers | Allowlist tenants: **No** (cannot burst outside `seat_ids`). Shared-pool tenants: **Yes** — factory-spawned single-use seats (burst + warm floor) within global `*_BURST_MAX` |
| Warm floor (shared PAYG) | `DESKTOP_WARM_MIN` / `PHONE_WARM_MIN` (default `0` = off) keep free spare factory seats ready: below the floor the gateway spawns a replacement into `free` off the request path; above it spawned-warm seats are retired (static inventory never destroyed). Warm-floor seats are **single-use**: recycle / parked-idle TTL destroys the pod and the floor spawns a fresh replacement (never reused across tenants). Spawns count against the global `*_BURST_MAX` ceiling (total capacity = floor + leased + parked); with `SEAT_BURST_BACKEND=disabled` the floor stays unmet without crashing. Phone floor counts cloud-provider seats only and is not used by shared-pool beta |
| Growing capacity | Shared-pool tenants: raise `DESKTOP_BURST_MAX` (total capacity) and/or `DESKTOP_WARM_MIN` (warm floor), and raise `max_concurrent_leases` per tenant. Allowlist tenants additionally add `seat_ids` (cannot exceed seats they can actually claim) |

Shared-pool example (launch): `{"id": "payg", "keys": [{"id": "k_…", "hash": "…", "kind": "agent", "created_at": "…"}], "seat_ids": [], "shared_pool": true, "max_concurrent_leases": 1}` → claims warm-floor / lease-burst k3s desktop seats within `*_BURST_MAX`; static inventory and phones are never claimable; concurrency is the explicit `max_concurrent_leases` if set, else plan default, else `TENANT_DEFAULT_MAX_CONCURRENT_LEASES`, else unlimited. `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` unset/empty/`0` = unlimited; values ≥ 1 set the fallback only when neither an explicit tenant field nor a known `plan` supplies a cap.

Allowlist example (reserved): `"seat_ids": ["desk1","desk2"], "max_concurrent_leases": 1` → two possible machines, but only **one** held session at a time. `"max_lease_ttl_sec": 3600` → requests for longer TTLs are clamped to 1h.

**Parked seats hold a slot.** A parked (soft-released) seat still counts against `max_concurrent_leases` and stays warm until the parked TTL — tenant `parked_ttl_sec`, else plan, else `PARKED_TTL_SEC` (default 1800s). Hosted / pay-per-use deploys should prefer a shorter parked window (300–600s) so abandoned sessions free quickly; `APRON_ON_EXIT=recycle` on MCP hosts frees the seat immediately on exit. The first `PARKED_FREE_GRACE_SEC` (default 300s) of a parked interval is free; beyond grace parked seconds bill at `PARKED_RATE_FACTOR` (default 0.25) of active (`billable_parked_seconds` in `/v1/usage`; charged to the wallet when enabled) — cloud-phone parked seconds are never free-graced and keep vendor billing. See **Prepaid wallet (PAYG)** and `docs/metering-plan.md`.

### Elasticity (built vs later)

1. Single-use k3s pool + burst under the same concurrent cap + global warm floor — **implemented** (launch model; PR A: `shared_pool: true`, burst `tenant_id` attribution, layered `max_concurrent_leases`; PR B: `DESKTOP_WARM_MIN` / `PHONE_WARM_MIN` warm-floor spawn/retire; single-use: shared-pool claims factory seats only and warm/burst pods are destroyed on recycle / parked TTL, never reused)  
2. Reserved-seat tiers / per-tenant burst allowances — **deferred for launch** (optional `seat_ids` allowlists remain supported for reserved tenants and ops pinning)  
3. Cumulative seat-time billing / quotas (beyond per-lease TTL clamp)  
4. Hard stacks per large customer (dedicated Compose stack escape hatch)  

Launch hosted tenants are shared-pool PAYG: the k3s factory (`DESKTOP_WARM_MIN` + `DESKTOP_BURST_MAX`) provides every seat, `max_concurrent_leases` is the per-tenant envelope, and the prepaid wallet is the spending limit.

## Hosted deployment shape (k3s-only shared pool)

Shared-pool PAYG tenants run only on **k3s single-use desktop seats**. The hosted host runs **gateway + k3s**; Compose worker containers (`worker-1`, `worker-2`, `phone-*`) are **not** started there (they would be static inventory that shared-pool cannot claim, duplicate warm capacity/cost, and a shared bridge).

```bash
# .env on the hosted host
COMPOSE_FILE=docker-compose.hosted.yml
GATEWAY_PUBLIC_BASE=https://api.example.com
WORKER_INVENTORY_FILE=./gateway/workers.hosted-empty.json   # [] — no reserved seats
SEAT_BURST_BACKEND=k3s
DESKTOP_BURST_MAX=4          # total capacity: warm floor + leased + parked
DESKTOP_WARM_MIN=1           # pre-warmed single-use replacement floor
KUBECONFIG_FILE=/path/to/k3s.yaml
GATEWAY_BURST_VNC_BASE=https://{seat}.cu-burst.example.com
SEAT_BURST_INGRESS_CLASS=nginx
TENANTS_PATH=/etc/computer/tenants/tenants.json
# mount ./deploy/tenants:/etc/computer/tenants:rw when provisioning
```

`docker-compose.hosted.yml` defines only the gateway (same image, env, recordings/workspaces/pool-state volumes, kubeconfig + `deploy/k3s` mounts, loopback-friendly ports) — no worker `depends_on`/health wait. `gateway/workers.hosted-empty.json` is `[]`; an empty inventory array is accepted only when `SEAT_BURST_BACKEND=k3s` and a burst or warm-floor count (`DESKTOP_BURST_MAX`, `PHONE_BURST_MAX`, `DESKTOP_WARM_MIN`, `PHONE_WARM_MIN`) is greater than `0` — otherwise boot keeps the non-empty inventory error. On boot the pool starts with zero static seats and the warm floor / burst factory spawns all seats.

| Stack | Seats | Use |
|-------|-------|-----|
| Default `docker-compose.yml` | Reserved Compose warm seats (+ optional burst overlay) | OSS/self-host quickstart, local dev/tests |
| `docker-compose.hosted.yml` | k3s single-use desktop seats only (empty inventory, burst + warm floor) | Hosted shared-pool PAYG beta |
| Dedicated Compose stack per customer | Reserved Compose seats (+ optional burst) | Escape hatch for a large customer; same `/v1` contract |

Phone seats (cloud + physical, pin + burst) are excluded from the shared-pool beta. Ops/allowlist tenants and self-host remain unchanged (static inventory claimable).

See [`deploy/k3s/README.md`](../deploy/k3s/README.md) for k3s setup, manifest templates and pass bar, and [`docs/hosted-security.md`](hosted-security.md) for the isolation threat model.

## Public URLs (desktop first)

Agents and browsers must reach the **same** origins you bake into lease responses:

| Surface | Env / inventory | Example |
|---------|-----------------|--------|
| API (`api_base`) | `GATEWAY_PUBLIC_BASE` | `https://api.example.com` |
| Desktop Watch (`vnc_url`) | `GATEWAY_BURST_VNC_BASE` template (k3s seats; hosted shared pool) or inventory `vnc_url` per reserved seat | `https://{seat}.cu-burst.example.com/vnc.html?…&token=<per-lease>&expires_at=…` |

Worker **control** URLs (`url`: `http://worker-1:8000`) stay on the Compose network — never publish worker `:8000` on the public face.

### Checklist

1. Copy [`gateway/workers.hosted.example.json`](../gateway/workers.hosted.example.json) → e.g. `gateway/workers.hosted.json`; replace `example.com` with your DNS names (desktop seats only in this template).
2. Set:

```bash
GATEWAY_PUBLIC_BASE=https://api.example.com
WORKER_INVENTORY_FILE=./gateway/workers.hosted.json
```

3. On the host, bind Compose published ports to **loopback** so only the reverse proxy is reachable:

```yaml
ports:
  - "127.0.0.1:9000:9000"
  - "127.0.0.1:6081:6080"
  - "127.0.0.1:6082:6080"
```

(Prefer a local `docker-compose.override.yml` — do not commit ThinkPad-only binds into the shared compose file.)

4. Terminate TLS at Caddy (or LB) with Host routes → those loopback ports. Starter file: [`deploy/hosted-caddy.example.caddyfile`](../deploy/hosted-caddy.example.caddyfile).

5. Smoke from a laptop (not the host):

```bash
export GW=https://api.example.com
export AUTH="Authorization: Bearer <tenant-or-ops-token>"
curl -s -H "$AUTH" "$GW/health"
# Lease → confirm api_base and vnc_url are https://…example.com (not localhost)
# Open vnc_url in a browser; Watch should connect over WSS via Caddy
```

Gateway already injects `autoconnect=1&resize=scale` (and `port=443` on HTTPS noVNC URLs when needed), then appends the per-lease Watch view token (`token=…&expires_at=…`) to each leased desktop `vnc_url` (existing query preserved). Watch is **view-only by default**; interactive control needs a one-time code armed via `POST /v1/sessions/{id}/watch-control` and entered in the overlay. Proxy notes:

- The proxy must pass the **query string** through unchanged (all examples above do) — the token lives only in `?token=`.
- **Access-log caveat:** Caddy access logs / ingress-nginx URI logs can record `?token=` (a view-only capability that dies with the lease). Restrict log access or disable URI logging on Watch hostnames if that is not acceptable.
- Caddy `forward_auth` in front of the Watch host is **optional hardening**, not required; worker-enforced tokens work on localhost Compose too.
- Leave `VNC_VIEWONLY` at its default (`1`); `VNC_VIEWONLY=0` is a dev opt-out that starts x11vnc interactive (token auth still applies).
- Tokenless noVNC static JS/CSS assets remain served for the wrapper; they carry no seat data.

### Phone Watch

Physical scrcpy (`:6083`) / cloud vendor `watch_url` follow the same pattern (public hostname → loopback) but are **out of this desktop-first pack**, and they do **not** get per-lease tokens or lease-end revocation yet (documented follow-up gap — treat those URLs as sensitive static capabilities). See [AGENTS.md](../AGENTS.md) ThinkPad / Caddy notes when you add them.

### Localhost warning

If `TENANTS_PATH` is set and `GATEWAY_PUBLIC_BASE` still looks like `localhost` / `127.0.0.1`, the gateway logs a **warning** at boot — fine for dogfood, wrong for real customers.

## Hosted recordings (object storage)

Same `/v1/recordings` API as OSS. Storage backend is selectable:

| Env | Meaning |
|-----|---------|
| `RECORDING_BACKEND` | `local` (default) or `s3` (S3/R2/MinIO) |
| `RECORDING_DIR` | Local root when `local` |
| `RECORDING_S3_BUCKET` | Bucket name (required for `s3`) |
| `RECORDING_S3_PREFIX` | Key prefix (default `recordings`) |
| `RECORDING_S3_ENDPOINT` | Optional (R2/MinIO endpoint URL) |
| `RECORDING_S3_REGION` | Optional region |
| `RECORDING_S3_ACCESS_KEY` / `RECORDING_S3_SECRET_KEY` | Credentials (or ambient IAM) |

Object key layout (per-tenant prefix):

```text
{prefix}/t/{tenant_id}/…/meta.json
{prefix}/t/{tenant_id}/…/events.jsonl
{prefix}/t/{tenant_id}/…/frames/000001.png
{prefix}/_sessions/{session_id}.json   # lookup index
```

Anonymous / OSS sessions use tenant segment `anon`.

### Quota

Optional tenant field `max_recording_bytes`. When set:

- `start` refuses new journals over quota (lease still succeeds; `recording: false`)
- frame appends over quota are omitted with event note `frame_omitted_quota`

TTL remains `RECORDING_TTL_SEC` (default 7d) via the existing sweeper.

## Billing (Stripe wallet top-ups)

Hosted billing is **prepaid wallet top-ups only** (launch model: shared-pool PAYG). Tenants are created by ops (or `apron-web`) in `tenants.json` — a PAYG tenant sets `shared_pool: true` with empty `seat_ids` — then funded through `POST /v1/billing/topup` (tenant agent key or `svc_` server key) or, for provisioned shared-pool tenants, `POST /v1/admin/tenants/{tenant_id}/topup` with `PROVISIONING_TOKEN` (no customer key needed server-side; the provisioner can also read `GET /v1/admin/tenants/{tenant_id}/wallet` and `…/usage`). There is no subscription signup, seat claiming, Stripe Customer Portal, or tenant provisioning via Stripe: the pre-launch subscription endpoints (`GET /v1/billing/plans`, `POST /v1/billing/checkout`, `GET /v1/billing/checkout/{session_id}`, `POST /v1/billing/portal`) were removed. Off when `STRIPE_SECRET_KEY` is unset.

**Repo boundary:** gateway keeps the billing **API** endpoints below; the customer-facing hosted web app (pricing/wallet pages, top-up buttons, account, API-key UI, usage views) lives in the separate `apron-web` repo. `/admin` is the internal operator console, not a customer portal — see [`docs/boundaries.md`](boundaries.md).

### Env

| Variable | Role |
|----------|------|
| `STRIPE_SECRET_KEY` | Stripe secret; billing disabled if empty |
| `STRIPE_WEBHOOK_SECRET` | Verify `Stripe-Signature` on `/v1/billing/webhook` |
| `BILLING_SUCCESS_URL` | Checkout return (include `{CHECKOUT_SESSION_ID}`) |
| `BILLING_CANCEL_URL` | Checkout cancel |
| `BILLING_TOPUP_SUCCESS_URL` / `BILLING_TOPUP_CANCEL_URL` | Optional dedicated return pages for top-up Checkout |
| `TENANTS_PATH` | **Required** for billing — registry the top-up route/webhook reads |

The gateway's billing routes only **read** `tenants.json` (top-up looks up the caller's tenant; the webhook credits its wallet), so the invite-only `:ro` mount works. Mount a writable **directory** (`./deploy/tenants:/etc/computer/tenants:rw` + `TENANTS_PATH=/etc/computer/tenants/tenants.json`) when using `POST /v1/admin/tenants` provisioning — see **Enable** above.

### Tenant plans

`tenants.json` accepts an optional `plan` label (`starter` = concurrency 1, `pro` = concurrency 2; catalog in `gateway/plans.py`). It is a **defaults preset only**: omitted `max_concurrent_leases` / `parked_ttl_sec` resolve from the plan. It is not a Stripe product and grants no seat claim or allowlist.

### Flow (wallet top-up)

See **Prepaid wallet (PAYG)** → Top-up flow below. The webhook credits paid wallet top-ups (`checkout.session.completed` / `checkout.session.async_payment_succeeded` with `metadata.kind == "wallet_topup"`). Any other event type is logged and acknowledged with `{"ok": true, "ignored": "<type>"}` — no tenant is created or modified.

### Capacity rule

For hosted shared-pool, size `DESKTOP_BURST_MAX` (total capacity = warm floor + leased + parked) and `DESKTOP_WARM_MIN` (pre-warmed single-use replacements) for expected concurrency; recycled / parked-TTL seats are destroyed and replaced by the floor. Static inventory and phones are not claimable by shared-pool tenants; `seat_ids` allowlists are an ops option for reserved tenants (deferred for launch).

### Not in this pack

- Reserved-seat tiers / mixed plans / per-tenant burst allowances (deferred for launch; `seat_ids` allowlists remain supported as an ops/reserved-tenant option)  
- Subscription signup, seat auto-claim and Stripe Customer Portal (retired pre-launch) — removed from `/v1`  
- Postpaid Stripe usage meters, monthly usage caps and customer-facing wallet UI (wallet mechanics are in **Prepaid wallet (PAYG)** below; the UI lives in `apron-web`)  

## Prepaid wallet (PAYG)

Hosted pay-as-you-go is **prepaid**: a tenant tops up a USD balance and usage deducts from it. **The balance is the spending limit** — no monthly active-seconds cap and no postpaid metered invoices at launch. Stripe is used for **one-off top-up payments** (Checkout `mode=payment`) and signed webhooks; receipts stay in Stripe. Off unless `WALLET_ENABLED=1` (self-host / OSS unchanged). Mechanics: `gateway/wallet.py` (ledger), `gateway/wallet_rating.py` (pricing + charge cycle), `gateway/wallet_topup.py` (webhook credit), `gateway/routes/wallet.py`, `gateway/routes/billing.py`. API contract: [v1.md](v1.md) **Wallet (prepaid)**; ops: [hosted-ops.md](hosted-ops.md) **Prepaid wallet ops**.

**Repo boundary:** gateway owns the wallet ledger, charging, enforcement (`402 insufficient_balance`) and the minimal APIs (`GET /v1/wallet`, `POST /v1/billing/topup`, plus the provisioner-scoped `/v1/admin/tenants/{id}/wallet` · `/topup` · `/usage` for provisioned shared-pool tenants). `apron-web` owns the customer wallet/pricing pages, top-up buttons, balance/low-balance display and receipts — see [boundaries.md](boundaries.md).

### Env

| Variable | Default | Role |
|----------|---------|------|
| `WALLET_ENABLED` | `0` (off) | Wallet ledger, charging, `GET /v1/wallet`, `POST /v1/billing/topup`, lease enforcement |
| `WALLET_RATE_DESKTOP_USD_PER_HOUR` | unset (`0`) | Desktop billable active rate (parked seconds bill at this rate too, already grace/factor-weighted) |
| `WALLET_RATE_PHONE_USD_PER_HOUR` | unset (`0`) | Cloud-phone billable active rate |
| `WALLET_RATE_STORAGE_USD_PER_GB_MONTH` | unset (`0`) | Storage GB-month rate (pro-rated per charge window) |
| `WALLET_LOW_BALANCE_USD` | `1.00` | Low-balance flag + warning-log threshold |
| `WALLET_MIN_LEASE_RESERVE_USD` | `0` | Required balance headroom before a new lease |
| `WALLET_CHARGE_INTERVAL_SEC` | `60` | Minimum time between charge cycles (reaper ticks every 15 s) |
| `BILLING_TOPUP_SUCCESS_URL` / `BILLING_TOPUP_CANCEL_URL` | billing `success_url` / `cancel_url` | Optional dedicated return pages for top-up Checkout |

Charging also needs the usage ledger (`USAGE_ENABLED=1`) — the wallet prices that report. All `WALLET_RATE_*` at `0` logs a boot warning (`usage will not be charged`); invalid values fail loudly at boot. **Rates are estimates** until real host costs are measured: set them from `rate ≥ C / (u × (1 − margin))` (`C` = warm seat cost/hour, `u` = utilization; cloud phone = vendor session cost + margin) — see [metering-plan.md](metering-plan.md) §4.

### Charging

- Append-only ledger `$USAGE_DIR/wallet.jsonl` (single writer, same pattern as the usage ledger); events `topup` / `charge` / `adjust`; **integer micro-USD** (`1 USD = 1,000,000`; `1 cent = 10,000`) — no floats stored, USD inputs rounded half-up at conversion. Balance = sum of events per tenant; negatives mean overspent.
- The reaper runs a charge cycle at most once per `WALLET_CHARGE_INTERVAL_SEC`: for each tenant with wallet activity it prices billable usage in `(cursor, now]` via `build_usage_report`, appends one `charge` row (window, billable active/parked seconds, storage bytes, per-component micro-USD breakdown) and advances the cursor to that window's end.
- **Cursor:** latest `charge` `period_end`; before the first charge, the tenant's earliest wallet event (usage from before the tenant ever had a wallet is never back-filled). Windows tile exactly, so tiled charges price the same billable seconds as one `/v1/usage` window. A window priced at zero appends nothing and the next window re-covers it.
- Billable inputs: `billable_active_seconds` (with the `METER_MIN_ACTIVE_SEC` floor, per seat kind), `billable_parked_seconds` (grace + `PARKED_RATE_FACTOR` applied), storage bytes (recordings + workspaces; GB = `1024³` bytes, month = 30 days, pro-rated over the window). **Storage charging is not live yet:** the usage ledger's `snapshot_storage` producer is not wired into the reaper, so `storage_bytes` is `0` (and storage charges are `0`) until it is.
- Idempotency: charge rows key `charge:<tenant>:<period_end ISO>`, top-ups `topup:stripe:<checkout session id>`; a duplicate append is a no-op.

### Lease enforcement

`POST /v1/sessions` refuses with **402** `insufficient_balance` before any seat is claimed when the tenant's balance is below `WALLET_MIN_LEASE_RESERVE_USD` (or `<= 0` when the reserve is `0`); `detail` carries `balance_micro_usd`, `balance_usd`, `reserve_usd` and `topup_endpoint`.

- **Enforced tenants:** `shared_pool: true` (PAYG) tenants always; any other tenant (e.g. an allowlist/reserved tenant) only once it has wallet activity. Ops token, OSS and `WALLET_ENABLED` unset are unaffected.
- **Exempt:** reattach to the tenant's own parked seat (`job_id` / `seat_id` pin) — probed before the gate, so a low balance cannot strand a parked session.
- **Running leases are not killed** — heartbeat / park / recycle keep working; a lease may overspend slightly while charging catches up or its TTL ends. A negative balance blocks new leases until topped up.
- Unreadable ledger → **503** `wallet_unavailable` (fail closed on the lease gate and `GET /v1/wallet`).
- Low balance (`balance < WALLET_LOW_BALANCE_USD`): `low_balance: true` on the tenant's `GET /v1/wallet` plus a gateway warning log on low-balance reads — `apron-web` renders the customer prompt.

### Top-up flow

1. Tenant agent key or `svc_` server key → `POST /v1/billing/topup` `{"amount_cents": 2500}` (US cents, integer `100`..`100000` = $1..$1000; ops keys refused). Returns the Stripe Checkout `url` + `session_id`. Checkout is `mode=payment` with inline `price_data` (product "Apron credit", no Stripe price ids needed) and metadata `tenant_id` / `kind=wallet_topup`; the tenant's `stripe_customer_id` is attached when set, else `email`. Return pages default to the billing URLs unless `BILLING_TOPUP_SUCCESS_URL` / `BILLING_TOPUP_CANCEL_URL` are set. For a provisioned shared-pool tenant, the server-side provisioner can start the same Checkout at `POST /v1/admin/tenants/{tenant_id}/topup` with `PROVISIONING_TOKEN` without storing the customer key (see [v1.md](v1.md) **Tenant provisioning (server-side)**).
2. Stripe → `POST /v1/billing/webhook`. Subscribe the endpoint to **both** `checkout.session.completed` **and** `checkout.session.async_payment_succeeded` (delayed payment methods settle later — without the async event those top-ups never credit). A `wallet_topup` session with `payment_status == "paid"` appends one `topup` row (`amount_total` cents → micro-USD) keyed on the Checkout session id; replays are no-ops and unpaid sessions credit nothing. Unknown tenant / bad metadata → **400**, wallet disabled → **503** — fix config and replay from the Stripe dashboard.
3. Balance is visible at `GET /v1/wallet` (a tenant sees itself; ops sees a summary and may filter `?tenant_id=`); the provisioner can read it at `GET /v1/admin/tenants/{tenant_id}/wallet` (and usage at `…/usage`).

### Park policy

- `PARKED_FREE_GRACE_SEC` (default `300`) is free parked time; beyond grace parked seconds bill at `PARKED_RATE_FACTOR` (default `0.25`) of active. Cloud-phone parked seconds are never free-graced (the vendor session keeps billing).
- `PARKED_TTL_SEC` (default `1800`) is when the parked-idle sweep recycles the seat (15 s sweep granularity). Optional tenant field `parked_ttl_sec` overrides it (resolved tenant → plan → global; min 30 s; stored on the parked slot and persisted in lease state).
- Auto-recycle at grace is **off by default** — opt in per tenant with `parked_ttl_sec: 300`: the seat recycles as free grace ends, with no parked billing. A shorter TTL recycles before grace ends; a longer one keeps resume and bills 0.25× after grace.

## Abuse limits

Active when **tenancy is on** (`TENANTS_PATH` set). OSS single-token mode is unchanged.

| Control | Behavior |
|---------|----------|
| Rate limit | Per-tenant sliding window on authenticated `/v1/*` (**429** `rate_limited`). Screenshot / observe / action use a stricter bucket. |
| Billing IP limit | `POST /v1/billing/topup` per client IP (not webhook; still subject to the per-tenant general limit). |
| Kill switch | Tenant `"disabled": true` in `tenants.json`, or `ABUSE_DISABLED_TENANT_IDS` — **403** `tenant_disabled`. Ops Bearer (`COMPUTER_API_TOKEN`) is exempt. |
| Recording fair-use | Tenant `max_recording_bytes` (see Hosted recordings); billing no longer provisions tenants. |

| Variable | Default | Role |
|----------|---------|------|
| `ABUSE_RATE_LIMIT_RPM` | `120` | General `/v1` per tenant (`0` = off) |
| `ABUSE_RATE_LIMIT_OBSERVE_RPM` | `60` | Screenshot / observe / action |
| `ABUSE_RATE_LIMIT_BILLING_RPM` | `20` | Billing top-up requests per client IP |
| `ABUSE_DISABLED_TENANT_IDS` | (empty) | Comma-separated tenant ids to deny immediately |

**Watch (noVNC / scrcpy):** the gateway does **not** proxy Watch bytes — desktop Watch is enforced per seat by the worker's token-auth `:6080` server (view-only default; control code for HITL). Fair-use there is infra (Caddy/LB). Agent load is controlled via the observe/action rate limits above.

See [docs/v1.md](v1.md) for the shared `/v1` contract and [hosted-ops.md](hosted-ops.md) for deploy / alert / backup / webhook / kill-switch ops.
