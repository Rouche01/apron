# Metering & pricing plan (hosted pay-per-use)

Status: **implemented — build-order steps 1–7 are live**: usage ledger + `GET /v1/usage`, park policy + per-tenant parked TTL + billable parked seconds, prepaid wallet ledger + charging + `402 insufficient_balance` enforcement + `GET /v1/wallet`, Stripe one-off top-ups (`POST /v1/billing/topup` + webhook credit), shared PAYG pool + warm floor, and the hosted pricing/wallet docs. Known gaps: numeric `WALLET_RATE_*` values still pending measured host cost, the `snapshot_storage` producer is not yet wired into the reaper (so wallet `storage_bytes` / storage charges are `0`), and the ledgers assume a single gateway writer. Companion to [goal.md](goal.md) (gap list), [hosted.md](hosted.md) (tenancy/billing) and [hosted-security.md](hosted-security.md) (isolation).

**Repo boundary (locked 2026-12-29):** **gateway owns wallet mechanics; `apron-web` owns the customer experience.** This repo implements the usage ledger (`gateway/usage.py`) + `GET /v1/usage`, the wallet ledger (`gateway/wallet.py`), usage charging (`gateway/wallet_rating.py`), low-balance warning, lease enforcement (`402 insufficient_balance`), one-off Stripe Checkout top-ups + webhook credit (`gateway/wallet_topup.py`, `gateway/routes/billing.py`), and minimal APIs (`GET /v1/wallet`, `POST /v1/billing/topup`) — no HTML/customer pages. `apron-web` owns pricing/wallet pages, top-up buttons, balance/transactions display and receipts/invoices. Enforcement stays local next to `pool.lease` (no web call on the lease path), and `gateway/wallet.py` stays behind a small interface so the balance source could move later. Self-host stays `WALLET_ENABLED=0` (no wallet endpoints/charging/enforcement). See [`docs/boundaries.md`](boundaries.md).

`gateway/billing.py` now handles one-off Stripe Checkout wallet top-ups + webhook verification only; the legacy subscription flow (price-id Checkout → provision / resize / suspend tenants and seat allowlists) was retired pre-launch because no subscription or payment ever ran. `gateway/plans.py` keeps the `starter`/`pro` presets as ops-tenant defaults for concurrency / parked TTL. The usage ledger records what each tenant consumes; the prepaid wallet charges and gates over it.

## 1. What we meter

Three meters, each attributable to a tenant, a session and a seat.

| Meter | Unit | Source of truth | How it is priced |
|---|---|---|---|
| **Active** | seat-seconds while `leased` | pool state transitions | the main charge; the rate must cover warm idle capacity (§4) |
| **Parked** | seat-seconds while `parked` | pool state transitions | free for 300 s grace, then 0.25× active; per-tenant parked TTL controls recycle (auto-recycle-at-grace opt-in via TTL=300) |
| **Storage** | workspace bytes + recording bytes | `WorkspaceStore` / `RecordingStore` usage | GB-month, sampled once per billing period |

Rules:

- **Not metered:** API requests (already covered by `abuse.py` rate limits) and `GET`/`observe` calls.
- **Minimum charge:** the first `METER_MIN_ACTIVE_SEC` (e.g. 30s) of a lease is always billed, so a 3-second lease still pays for the cold start.
- **Cloud phone seats:** a parked cloud phone still costs real money (provider session is kept alive until recycle). Parked phone seconds are therefore always billed at cost-recovery, never free-graced.

## 2. Usage ledger

A new module `gateway/usage.py` with an append-only ledger, mirroring the `LeaseStateStore` pattern (file in a mounted dir, thread-safe, survives restart).

- **Where:** `$USAGE_DIR/usage.jsonl` (default: alongside `$POOL_STATE_DIR` → `$POOL_STATE_DIR/usage`; Compose volume `/data/usage`). Disabled unless `USAGE_ENABLED=1` (OSS default off).
- **What:** one JSON line per state transition. Derived from `SessionPool` (`gateway/pool.py`) via an optional `usage_sink` callback — same seam as `lease_state_store` — so `pool.py` stays thin:

```json
{"ts":"2026-12-23T15:00:00Z","event":"lease","tenant_id":"t_123","seat_id":"worker-1","seat_kind":"desktop","session_id":"s_abc","ephemeral":false,"provider":null}
```

Events: `lease` (free→leased), `park` (leased→parked), `acquire` (parked→leased), `recycle` (leased|parked→free), `expire` (lease TTL or parked idle, emitted from `sweep_expired` / `_park_expired_leases_locked`), plus a periodic `storage_snapshot`.

- **Seconds are computed, not stored:** duration = gap between a session's consecutive events (`lease`→`park`, `park`→`acquire`, `acquire`→`recycle`, `park`→`expire`).
- **Restart safety:** the ledger is the source of truth. If the gateway dies mid-lease, the next `free`/`expire` event closes the interval; an unclosed interval is charged to the last-seen timestamp and flagged in the report (no silent over- or under-billing).
- **Thread safety:** transitions come from request handlers and the 15s reaper thread; the sink serialises writes (single lock, same as the lease snapshot).
- **Storage snapshot:** daily (or once per period) sample `RecordingStore._usage_bytes(tenant)` and `WorkspaceStore._usage_bytes_tenant(tenant)` and append one `storage_snapshot` line. Reuse the existing usage helpers — no new accounting. `gateway/usage.py` `snapshot_storage` is implemented but **not scheduled in the reaper yet**, so `storage` reports `0` and wallet storage charges are `0` until it is wired.

## 3. Reading usage

New additive endpoint, same auth path as recordings (`TenantDep`; ops sees all, tenant sees only itself; cross-tenant → 404):

```
GET /v1/usage?from=<iso>&to=<iso>&tenant_id=<id>   # tenant_id ops-only
```

```json
{
  "tenant_id": "t_123",
  "from": "2026-12-01T00:00:00Z",
  "to":   "2026-12-31T23:59:59Z",
  "active_seat_seconds": 18300,
  "parked_seat_seconds": 5400,
  "billable_active_seconds": 18600,
  "billable_parked_seconds": 1275,
  "by_kind": {"desktop": {"active": 18000, "parked": 5400}, "phone": {"active": 300, "parked": 0}},
  "storage": {"recordings_bytes": 12000000, "workspaces_bytes": 48000000},
  "sessions": [{"session_id": "s_abc", "seat_id": "worker-1", "active_sec": 420, "parked_sec": 180, "billable_parked_sec": 0}]
}
```

Update `docs/v1.md` with the endpoint (additive within `/v1` — no version bump).

## 4. Pricing model — the warm-seat economics

A warm seat costs **C** per hour whether leased or parked (Xvfb + XFCE + noVNC hold RAM/CPU on a free seat; Firefox joins on lease and stays up through park). Let **u** = leased time / wall time. Break-even active rate:

```
active_rate ≥ C / u
```

So the pricing is really a capacity decision:

1. **Size the warm pool to expected peak concurrency**, not the worst case. Use lease-burst (`deploy/k3s`, `SEAT_BURST_*`) for spikes — burst seats have no idle cost and are billed at the same active rate.
2. **Make park short (locked: 300s free grace).** `PARKED_FREE_GRACE_SEC=300` is free for resume UX; beyond the grace, parked seconds are billed at `PARKED_RATE_FACTOR=0.25` of active (cloud phone parked is never free-graced — it keeps a paid vendor session). `PARKED_TTL_SEC` (default `1800` s) is when the parked-idle sweep recycles the seat; auto-recycle-at-grace is **off by default** and is opt-in per tenant by setting `parked_ttl_sec` equal to the grace (e.g. `300`) so the seat is recycled right as free grace ends and no parked billing accrues. A tenant that wants a longer resume window can raise it (billed 0.25× after grace). Setting TTL below the grace (minimum 30 s) recycles before grace ends — harmless, no parked billing.
3. **Retune `PARKED_TTL_SEC` / `SESSION_TTL_SEC` together with the rate.** `SESSION_TTL_SEC` gates lease expiry; `PARKED_TTL_SEC` (default `1800` s) gates the idle sweep (`gateway/pool.py`). **Per-tenant override (locked):** optional `Tenant.parked_ttl_sec` (`None` = inherit), resolved like concurrency: explicit tenant → plan default (optional) → global `PARKED_TTL_SEC`; minimum 30 s; stored on the `WorkerSlot` when parked and persisted in lease state so the sweep uses it. Keep the free grace ≤ parked TTL.
4. **Storage is not free.** Workspaces and recordings outlive leases; charge GB-month against the existing per-tenant quotas.

Illustrative only: if holding a warm seat costs C = $0.06/hr and average utilisation is u = 10%, a break-even active rate is about $0.60/hr. For a target margin `m`, price at `rate = C / (u × (1 − margin))` (e.g. 50% margin → $1.20/hr at those numbers). Low utilisation means a high per-second price — or fewer warm seats.

## 5. Launch model — shared pay-as-you-go

Launch with **one hosted tenant shape: shared pay-as-you-go**. Any paying tenant leases from the
same global warm pool and pays only for metered use (active/parked seat-seconds + storage) at a
rate that absorbs warm idle cost (§4). There is no monthly base fee and no seat reserved for a
particular tenant. Reserved seats, mixed plans and per-tenant burst allowances are **deferred**
(future design: [`.pi/plans/reserved-seats-and-burst.md`](../.pi/plans/reserved-seats-and-burst.md);
not built now). Launch allocation implementation:
[`.pi/plans/payg-launch-allocation.md`](../.pi/plans/payg-launch-allocation.md) (shipped in PR #44/#45).

Rules:

- **Shared pool + burst (k3s-only single-use desktop seats).** A shared-pool tenant claims only
  factory-spawned seats — free warm-floor (`spawned_warm`) or direct burst within the global
  `DESKTOP_BURST_MAX` ceiling; static Compose inventory and phone seats are never claimable
  (static `seat_id` pin → 404). Every factory seat is single-use: park → acquire keeps the pod
  for the same tenant/session, while recycle / parked-idle TTL destroys it and warm-floor
  replacement spawns a fresh seat (never returned to `free`; free saved warm rows are not
  re-adopted on restart). Static inventory stays reset-to-free for self-host/ops/allowlist.
- **Concurrency is flexible and layered.** `max_concurrent_leases` is resolved at lease time
  (counts leased + parked):

  | Priority | Source | Set by |
  |---|---|---|
  | 1 | Explicit tenant field (`max_concurrent_leases`) | Ops (or `apron-web` self-service within plan max) |
  | 2 | Plan preset default (`gateway/plans.py` `PLANS`) | Product/owner |
  | 3 | `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` (unset = unlimited) | Hosted config |
  | 4 | Unlimited | Ops token / OSS single-token mode |

  `Tenant.max_concurrent_leases` is optional (`None` = inherit); existing numeric rows are
  explicit overrides. Self-service, if enabled, is bounded by the plan maximum.
- **Minimum warm-seat floor (global).** `DESKTOP_WARM_MIN` / `PHONE_WARM_MIN` (default `0` = off)
  set how many **free spare** factory seats to keep ready. When a lease drops the free spare
  count below the floor, the gateway spawns a replacement seat that joins the pool in `free`
  state (`spawned_warm`) — ready for the next tenant. Used warm-floor seats are single-use:
  recycle / parked-idle TTL destroys them and the floor spawns a fresh replacement (never
  returned to `free`); free spawned seats above the floor are retired on scale-down; static
  inventory stays. If the burst backend is disabled (`SEAT_BURST_BACKEND=disabled`) the manager
  logs and does nothing — never crashes the gateway.
- **Every lease is attributed, including burst.** `tenant_id` is passed through
  `lease()` → `_lease_burst()` → `burst_seats.lease_burst()` and stored on the burst `WorkerSlot`,
  so ledger events and `/v1/usage` attribute burst seat-seconds to the tenant.
- **Shared-pool entitlement.** A hosted PAYG tenant uses `shared_pool: true` (requires empty
  `seat_ids`) → factory-spawned k3s single-use desktop seats only (lease-burst + warm-floor)
  within `*_BURST_MAX`; static inventory and phones excluded; `ctx.id` stays the tenant id.
  Existing `seat_ids` stays as an ops pin/allowlist option.
- **Self-host stays neutral by default.** All hosted mechanics are opt-in and off when unset:
  `TENANTS_PATH` unset → single-token mode with no concurrency cap, no billing, no allowlist;
  `USAGE_ENABLED=0` (ledger off); warm floor `0`. Same worker image, same `/v1`; self-hosters can
  enable any piece via env. Out of the box a self-host gateway behaves exactly as today.
- **Plan presets** (`starter`/`pro`) are not subscriptions: they supply only default concurrency /
  parked-TTL values for ops-created tenants (`gateway/plans.py`). Subscription billing was retired
  pre-launch (see §9).

## 6. Prepaid wallet, top-ups and guardrails

Hosted pay-as-you-go is **prepaid** (locked 2026-12-29): a tenant tops up a USD wallet balance and
usage deducts from it. The balance **is the spending limit** — no monthly active-seconds cap at
launch; optional caps remain a later enterprise guardrail. Stripe is used for **one-off top-up
payments** (Checkout `mode=payment`) and webhooks — not postpaid metered invoices at launch.

- **Wallet ledger (implemented):** append-only `$USAGE_DIR/wallet.jsonl` (single-writer lock, same pattern as
  the usage ledger): `topup` (keyed by Stripe Checkout session id), `charge` (billable
  active/parked/storage since cursor, with breakdown) and optional ops `adjust`. Balance =
  credits − charges in integer **micro-USD** (`1 USD = 1,000,000`; `1 cent = 10,000`),
  rounded half-up at conversion, displayed as cents/USD. Idempotent: replays or retries never
  double-credit or double-charge (keys `topup:stripe:<session>` / `charge:<tenant>:<period_end>`).
- **Charging (implemented):** the reaper runs a charge cycle at most once per
  `WALLET_CHARGE_INTERVAL_SEC` (default 60 s; reaper tick 15 s). It computes billable usage since
  the cursor via `build_usage_report`, converts with wallet rates (`gateway/wallet_rating.py`),
  appends a charge, and advances the cursor to that window's `period_end`. The cursor is the
  latest `charge` `period_end`, else the tenant's earliest wallet event (no back-fill before the
  wallet existed); windows tile `(cursor, now]` and zero-priced windows write no row. Active
  leases accrue charges while running; parked uses `billable_parked_seconds` (grace/factor
  applied, cloud phone never graced); storage bytes are pro-rated from the latest usage
  `storage_snapshot` — **the snapshot producer is not yet wired into the reaper, so storage
  charges are `0` for now**.
- **Rates (gateway env, not code):** `WALLET_RATE_DESKTOP_USD_PER_HOUR`,
  `WALLET_RATE_PHONE_USD_PER_HOUR`, `WALLET_RATE_STORAGE_USD_PER_GB_MONTH` (unset = `0`; all-zero
  logs a boot warning); formula `rate ≥ C / (u × (1 − margin))`, cloud phone = vendor cost +
  margin. Values are estimates until numeric rates are set from measured host cost `C`.
- **Enforcement (implemented):** `POST /v1/sessions` refuses with **402 Payment Required**
  (`insufficient_balance`) when the balance is below `WALLET_MIN_LEASE_RESERVE_USD` (or `<= 0`
  when the reserve is `0`); running leases are not killed (small negative balance allowed, blocks
  new leases until top-up); reattach to the tenant's own parked seat is exempt. Enforced tenants
  are `shared_pool` (PAYG) tenants always, and any other tenant only once it has wallet activity
  — allowlist tenants with no wallet activity are not gated. Ops token / OSS / self-host
  are never charged or blocked. Low-balance warning log + `low_balance` flag on `GET /v1/wallet`.
- **Top-ups (implemented):** `POST /v1/billing/topup` (tenant-authenticated, customer key only)
  creates a Stripe Checkout one-off payment (`mode=payment`, inline `price_data`, product
  "Apron credit", `amount_cents` 100..100000, metadata `tenant_id`/`kind=wallet_topup`); the
  signed webhook (`checkout.session.completed` **and** `checkout.session.async_payment_succeeded`,
  `payment_status == "paid"` only) credits the wallet idempotently by session id. In the
  webhook, unknown tenant / bad metadata → 400 and wallet disabled → 503; the top-up route
  itself returns 404 `wallet_disabled`. Customer UI (top-up buttons, balance, receipts) lives
  in `apron-web`.
- **No new secrets:** reuse `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`; optional
  `BILLING_TOPUP_SUCCESS_URL` / `BILLING_TOPUP_CANCEL_URL` override the Checkout return pages.
  Postpaid Stripe meters/usage records and monthly usage caps are deferred (postpaid/invoice tier
  later if a customer asks).

## 7. Env and data additions

| Name | Default | Meaning |
|---|---|---|
| `USAGE_ENABLED` | `0` (unset/0 = off; set `1` to record) | Record the ledger |
| `USAGE_DIR` | `$POOL_STATE_DIR/usage` | Ledger location (Compose volume `/data/usage`) |
| `METER_MIN_ACTIVE_SEC` | `30` | Minimum billed per lease |
| `PARKED_FREE_GRACE_SEC` | `300` | Free parked time before parked billing (recycling governed by PARKED_TTL_SEC / per-tenant parked_ttl_sec) |
| `PARKED_RATE_FACTOR` | `0.25` | Parked seconds billed at this fraction of active rate |
| `PARKED_TTL_SEC` | `1800` | Global parked-idle sweep TTL before recycle; per-tenant `parked_ttl_sec` overrides (None = inherit) |
| `WALLET_ENABLED` | `0` (hosted `1`) | Wallet charging + lease enforcement |
| `WALLET_RATE_DESKTOP_USD_PER_HOUR` | unset (`0`) | Desktop billable active rate (wallet credits) |
| `WALLET_RATE_PHONE_USD_PER_HOUR` | unset (`0`) | Cloud-phone billable active rate |
| `WALLET_RATE_STORAGE_USD_PER_GB_MONTH` | unset (`0`) | Storage GB-month rate |
| `WALLET_LOW_BALANCE_USD` | `1.00` | Low-balance warning threshold |
| `WALLET_MIN_LEASE_RESERVE_USD` | `0` | Required balance headroom before a new lease (`0` = block only at `<= 0`) |
| `WALLET_CHARGE_INTERVAL_SEC` | `60` | Wallet deduction cadence (reaper ticks every 15 s) |
| `BILLING_TOPUP_SUCCESS_URL` / `BILLING_TOPUP_CANCEL_URL` | billing URLs | Optional top-up Checkout return pages |
| `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` | unset (unlimited) | Default lease concurrency for hosted tenants when neither tenant field nor plan sets it |
| `DESKTOP_WARM_MIN` | `0` (off) | Target number of free spare warm desktop seats; spawn replacements below it |
| `PHONE_WARM_MIN` | `0` (off) | Same for phone seats |

`tenants.json` (`gateway/tenancy.py` `Tenant`) has an optional
`max_concurrent_leases` (`None` = inherit plan / env default), an optional
`parked_ttl_sec` (`None` = inherit: tenant → plan → `PARKED_TTL_SEC`; setting it to `300` =
opt-in auto-recycle at grace) and a shared-pool entitlement for pay-as-you-go tenants. Reserved-seat fields (`reserved_seats`, `reservation_kind`,
`burst_max`) are deferred. Wallet balance lives in the wallet ledger (not a tenant field);
optional `max_active_seconds_per_period` caps are deferred. Nothing else changes for existing tenants.

## 8. Build order

1. **Ledger** — `gateway/usage.py`, `usage_sink` on `SessionPool`, env switch, unit tests (`gateway/tests/test_usage.py`): false→leased→parked→recycle interval math, expiry, restart with an unclosed interval, thread safety. — **implemented**
2. **Read API** — `GET /v1/usage` in `gateway/app.py` + `docs/v1.md` + API tests (tenant scoping, ops bypass). — **implemented**
3. **Policy** — locked `PARKED_FREE_GRACE_SEC=300`, parked billing factor 0.25× applied in `/v1/usage` reporting (cloud phone never free-graced); per-tenant `parked_ttl_sec` (layered tenant → plan → `PARKED_TTL_SEC=1800`, min 30 s, persisted on the parked `WorkerSlot`, used by the parked-idle sweep); opt-in auto-recycle-at-grace via `parked_ttl_sec=300` (default off); tests on parked billing/window math, sweep TTL resolution/persistence, and opt-in grace recycle. — **implemented** (`gateway/pool.py`, `gateway/usage.py`, `gateway/tenancy.py`, `gateway/lease_state.py`)
4. **Prepaid wallet** — `gateway/wallet.py` ledger (topup/charge/adjust, idempotent, integer accounting), rating/charging from usage ledger (active/parked/storage) with cursor, lease enforcement (402 `insufficient_balance` + low-balance warning), `GET /v1/wallet`; tests incl. ops/self-host unaffected. — **implemented** (`gateway/wallet.py`, `gateway/wallet_rating.py`, `gateway/routes/wallet.py`, `gateway/app.py`); storage pricing is coded but `storage_bytes` stays `0` until the usage `snapshot_storage` producer is wired into the reaper, and numeric `WALLET_RATE_*` values are still env placeholders
5. **Stripe top-ups** — `POST /v1/billing/topup` one-off Checkout (`mode=payment`) + signed webhook idempotent wallet credit; fake `StripeClient`/webhook tests. Postpaid Stripe meters and monthly caps deferred. — **implemented** (`gateway/billing.py`, `gateway/wallet_topup.py`, `gateway/routes/billing.py`, `gateway/app.py`); webhook credits on `checkout.session.completed` and `checkout.session.async_payment_succeeded`
6. **Docs/ops** — `docs/hosted.md` pricing + wallet/top-up/park policy; add wallet+usage ops to `docs/hosted-ops.md`. — **implemented** (`docs/hosted.md`, `docs/hosted-ops.md`, `docs/v1.md`, `docs/boundaries.md`, `AGENTS.md`)
7. **Pay-as-you-go launch allocation** — **PR A implemented:** shared-pool tenant entitlement (`shared_pool: true`, requires empty `seat_ids`), burst `tenant_id` attribution (ledger + `/v1/usage`), layered `max_concurrent_leases` (tenant → plan → `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` → unlimited; optional = inherited); tests in `gateway/tests/test_payg_allocation.py` + `gateway/tests/test_tenancy.py`. **PR B implemented:** global warm-floor manager (`DESKTOP_WARM_MIN` / `PHONE_WARM_MIN`) spawns replacement seats into `free` (`spawned_warm`, non-ephemeral, background spawn off the request path), counts them against `*_BURST_MAX`, retires spawned-warm seats above the floor, persists/reconciles them across restart, and triggers on lease/recycle/sweep/reconcile/reaper; tests in `gateway/tests/test_warm_floor.py` (floor 0 no-op, spawn/reclaim, retirement, failure tolerance, ceiling, phone cloud-only, persistence/reconcile, burst-disabled no-crash). Reserved seats / mixed tiers are deferred (see [`.pi/plans/reserved-seats-and-burst.md`](../.pi/plans/reserved-seats-and-burst.md)).

Steps 3–6 implementation detail (park policy + per-tenant `parked_ttl_sec`, billable parked reporting, prepaid wallet + top-ups) is in [`.pi/plans/payg-wallet-billing.md`](../.pi/plans/payg-wallet-billing.md) (implemented; the step-6 docs/ops wrap-up closes that plan).

## 9. Decisions and remaining questions

### Locked (2026-12-29)

- **Park grace & parked TTL:** `PARKED_FREE_GRACE_SEC=300` (5 minutes free parked time). Beyond grace, parked seconds bill at `PARKED_RATE_FACTOR=0.25` of active; cloud-phone parked is never free-graced. `PARKED_TTL_SEC` (default `1800` s) controls when the parked-idle sweep recycles the seat; the parked TTL is **editable per tenant** via optional `Tenant.parked_ttl_sec` (None = inherit; tenant → plan → global `PARKED_TTL_SEC`; min 30 s), stored on the parked slot and persisted in lease state. **Auto-recycle-at-grace is off by default** and is opt-in per tenant by setting `parked_ttl_sec` to the grace time (`300` s) so the seat is recycled as free grace ends (saves cost; no parked billing); longer TTLs keep the seat resumable and bill 0.25× after grace.
- **Billing shape — prepaid wallet:** hosted PAYG uses a **prepaid USD wallet**; the balance is the spending limit, so **no monthly active-seconds cap at launch** (optional caps deferred as an enterprise guardrail). Top-ups are **Stripe Checkout one-off payments** (`mode=payment`, webhook credit, idempotent by session/payment id); Stripe Checkout provides receipts; no postpaid metered invoices at launch.
- **Rates — structure:** wallet rates in gateway env per seat kind (desktop vs cloud phone); active seconds billed from `billable_active_seconds` (`METER_MIN_ACTIVE_SEC=30`), parked seconds after grace at 0.25×, storage GB-month; integer wallet accounting. Numeric rates live in env, never code; derive from measured host cost: `rate ≥ C / (u × (1 − margin))` (C = warm seat cost/hour, u = utilization); cloud phone = vendor session cost + margin. Initial numbers come after measuring C on real hosting.
- **Wallet mechanics (locked during phases 5–6):** accounting unit is **integer micro-USD** (round half-up at conversion; cents for display); charges run from the reaper at most once per `WALLET_CHARGE_INTERVAL_SEC` (default 60 s); a window priced at zero writes no row (cursor stays put, next window re-covers it); the charge cursor starts at the tenant's first wallet event (no back-fill); `WALLET_MIN_LEASE_RESERVE_USD` defaults to `0` (block only at balance `<= 0`); overspend policy = allow a small negative balance, never kill running leases, negatives block new leases; top-up is one-off Checkout with `amount_cents` `100`..`100000` (inline `price_data`, no `STRIPE_TOPUP_PRICE_*`); lease gating is activity-based (`shared_pool` tenants always, others once they have any wallet row), so non-shared tenants without wallet activity are never gated.
- **Launch commercial model (§5):** shared pay-as-you-go, layered `max_concurrent_leases`, global warm floor, self-host-neutral defaults; reserved/mixed tiers deferred.
- **Observation/browser spike (2026-12-29):** stay on Firefox ESR screenshot-only; desktop observe text channel not adopted (A/B: no token win, success 2/3 vs 3/3); no Chromium switch for observation.

### Remaining open questions

- **Numeric wallet rates:** desktop active, cloud phone active, storage GB-month, low-balance threshold, lease reserve — set from measured host cost C and target margin; configured in env (unset rates price at `0` and charge nothing).
- **Storage charging producer:** `gateway/usage.py` `snapshot_storage` exists but is not wired into the reaper, so `storage_bytes` on wallet charges is `0` until a snapshot cadence is scheduled; then decide storage deduction vs included quota.
- **Top-up UX:** presets/minimum and customer wallet UI live in `apron-web` (gateway accepts any integer `amount_cents` in `100`..`100000`).
- **Postpaid/invoice tier:** deferred; whether to revive Stripe meters + caps later for customers who want monthly invoices.
- Default warm floor per seat kind (`DESKTOP_WARM_MIN` / `PHONE_WARM_MIN`) and retirement rule/speed for spawned seats above the floor.
- Default hosted pay-as-you-go concurrency (`TENANT_DEFAULT_MAX_CONCURRENT_LEASES`) and whether tenants may self-serve raise it within plan limits.
- **Resolved (2026-12-31):** legacy `starter`/`pro` subscription plans are retired as billing (no subscription or payment ever ran). Hosted launch is shared-pool PAYG funded by wallet top-ups; `gateway/plans.py` keeps `starter`/`pro` only as ops-tenant default presets (`max_concurrent_leases` / `parked_ttl_sec`). Reserved/allowlist tiers remain deferred.
- Multi-replica gateway (`docs/goal.md` gap): both JSONL ledgers (usage + wallet) and their cursors assume one writer today. When the gateway becomes multi-replica, the ledger moves to a shared store (SQLite/Postgres or object storage) — out of scope here.
