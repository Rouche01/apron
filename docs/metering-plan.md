# Metering & pricing plan (hosted pay-per-use)

Status: **partially implemented — build-order steps 1–2 (usage ledger + `GET /v1/usage`) are live; step 7 PR A (shared-pool `shared_pool` entitlement, burst `tenant_id` attribution, layered `max_concurrent_leases`) is implemented.** Step 7's warm-floor manager (`DESKTOP_WARM_MIN` / `PHONE_WARM_MIN`) and steps 3–6 (park auto-recycle policy, usage caps, Stripe usage reporting, hosted pricing docs) remain pending. Companion to [goal.md](goal.md) (gap list), [hosted.md](hosted.md) (tenancy/billing) and [hosted-security.md](hosted-security.md) (isolation).

**Repo boundary:** the usage ledger (`gateway/usage.py`) and additive `GET /v1/usage` are implemented here; Stripe usage reporting, metered pricing, usage caps, park auto-recycle policy and customer-facing usage/invoice/checkout UI remain deferred (customer-facing UI belongs in the separate `apron-web` repo, not `/admin` here) — see [`docs/boundaries.md`](boundaries.md).

Today `gateway/billing.py` is subscription-plan shaped: Stripe Checkout for a `price_id` → webhook → provision / resize / suspend a tenant in `tenants.json`. The usage ledger records what each tenant consumes; pricing/Stripe reporting over it is still to come. This plan adds a meter without changing the `/v1` contract.

## 1. What we meter

Three meters, each attributable to a tenant, a session and a seat.

| Meter | Unit | Source of truth | How it is priced |
|---|---|---|---|
| **Active** | seat-seconds while `leased` | pool state transitions | the main charge; the rate must cover warm idle capacity (§4) |
| **Parked** | seat-seconds while `parked` | pool state transitions | free for a short grace window, then a cheaper rate — or auto-recycle (recommended) |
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
- **Storage snapshot:** daily (or once per period) sample `RecordingStore._usage_bytes(tenant)` and `WorkspaceStore._usage_bytes_tenant(tenant)` and append one `storage_snapshot` line. Reuse the existing usage helpers — no new accounting.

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
  "by_kind": {"desktop": {"active": 18000, "parked": 5400}, "phone": {"active": 300, "parked": 0}},
  "storage": {"recordings_bytes": 12000000, "workspaces_bytes": 48000000},
  "sessions": [{"session_id": "s_abc", "seat_id": "worker-1", "active_sec": 420, "parked_sec": 180}]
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
2. **Make park short and auto-recycle.** `PARKED_FREE_GRACE_SEC` (e.g. 300s) is free for resume UX; after that the existing parked-idle sweep recycles the seat and cost stops. A tenant that wants to keep a seat warm pays `PARKED_RATE_FACTOR` (e.g. 0.25× active) — never 0 for cloud phone seats.
3. **Retune `PARKED_TTL_SEC` / `SESSION_TTL_SEC` together with the rate.** `SESSION_TTL_SEC` gates lease expiry; `PARKED_TTL_SEC` gates the idle sweep (`gateway/pool.py`). Keep the free grace ≤ parked TTL.
4. **Storage is not free.** Workspaces and recordings outlive leases; charge GB-month against the existing per-tenant quotas.

Illustrative only: if holding a warm seat costs C = $0.06/hr and average utilisation is u = 10%, a break-even active rate is about $0.60/hr. Low utilisation means a high per-second price — or fewer warm seats.

## 5. Launch model — shared pay-as-you-go

Launch with **one hosted tenant shape: shared pay-as-you-go**. Any paying tenant leases from the
same global warm pool and pays only for metered use (active/parked seat-seconds + storage) at a
rate that absorbs warm idle cost (§4). There is no monthly base fee and no seat reserved for a
particular tenant. Reserved seats, mixed plans and per-tenant burst allowances are **deferred**
(future design: [`.pi/plans/reserved-seats-and-burst.md`](../.pi/plans/reserved-seats-and-burst.md);
not built now). Launch implementation plan:
[`.pi/plans/payg-launch-allocation.md`](../.pi/plans/payg-launch-allocation.md).

Rules:

- **Shared pool + burst.** A tenant may lease any free warm seat. Claims are warm-first; when the
  free spare warm count is at the floor and replacements are still booting, a claim can wait for
  the replacement or take a direct burst seat within the global `DESKTOP_BURST_MAX` /
  `PHONE_BURST_MAX` ceiling. Warm-floor spawns are non-ephemeral (`spawned_warm`) and return to
  `free` on recycle (retired above the floor); direct burst seats are destroyed on recycle/reap;
  static inventory stays.
- **Concurrency is flexible and layered.** `max_concurrent_leases` is resolved at lease time
  (counts leased + parked):

  | Priority | Source | Set by |
  |---|---|---|
  | 1 | Explicit tenant field (`max_concurrent_leases`) | Ops (or `apron-web` self-service within plan max) |
  | 2 | Plan default (`gateway/billing.py` `PLANS`) | Product/owner |
  | 3 | `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` (unset = unlimited) | Hosted config |
  | 4 | Unlimited | Ops token / OSS single-token mode |

  `Tenant.max_concurrent_leases` becomes optional (`None` = inherit); existing numeric rows stay
  explicit overrides. Self-service, if enabled, is bounded by the plan maximum.
- **Minimum warm-seat floor (global).** `DESKTOP_WARM_MIN` / `PHONE_WARM_MIN` (default `0` = off)
  set how many **free spare** warm seats to keep ready. When a lease drops the free spare count
  below the floor, the gateway spawns a replacement seat that joins the pool in `free` state
  (spawn-to-warm path on `WorkerFactory`; today `lease_burst` spawns straight into `leased`) —
  ready for the next tenant. Spawned seats above the floor are retired on scale-down; static
  inventory stays. If the burst backend is disabled (`SEAT_BURST_BACKEND=disabled`) the manager
  logs and does nothing — never crashes the gateway.
- **Every lease must be attributed, including burst.** The ledger's `tenant_id` is currently not
  passed on the burst path (`lease_burst()`); fixing that is a prerequisite for billing ANY
  tenant usage on burst seats.
- **Shared-pool entitlement.** Today a tenant with `seat_ids: []` is denied all claims; pay-as-you-go
  needs a simple tenant-level "shared pool access" entitlement (wildcard / `pool: "shared"`) —
  no per-tenant reservations needed. Existing `seat_ids` stays as an ops pin option.
- **Self-host stays neutral by default.** All hosted mechanics are opt-in and off when unset:
  `TENANTS_PATH` unset → single-token mode with no concurrency cap, no billing, no allowlist;
  `USAGE_ENABLED=0` (ledger off); warm floor `0`. Same worker image, same `/v1`; self-hosters can
  enable any piece via env. Out of the box a self-host gateway behaves exactly as today.
- **Existing subscription plans** (`starter`/`pro`) remain as-is for now; whether they stay as
  manual/legacy plans or are retired from self-serve before hosted pricing launch is an open
  question (see §9).

## 6. Caps and guardrails

- **Hard usage cap** per tenant (`max_active_seconds_per_period`, optional): once hit, refuse new leases (403) and let existing ones expire. Reuse the `Tenant.disabled` / `abuse.py` kill-switch path rather than inventing a new one.
- **Soft warning** at 80% (log + response field on `/v1/usage`).
- **Stripe reporting:** add a metered price (Stripe Meter / usage-based billing item) alongside the existing plan price; `StripeClient` posts usage records on a schedule (daily or hourly) via the same raw HTTP pattern as `billing.py`. Alternatives: a periodic invoice job (`scripts/`) if Stripe meters are not wanted. Choose during implementation.
- **No new secrets**: reuse `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`; add `STRIPE_USAGE_PRICE_*` only if the meter is a separate price.

## 7. Env and data additions (proposed)

| Name | Default | Meaning |
|---|---|---|
| `USAGE_ENABLED` | `0` (unset/0 = off; set `1` to record) | Record the ledger |
| `USAGE_DIR` | `$POOL_STATE_DIR/usage` | Ledger location (Compose volume `/data/usage`) |
| `METER_MIN_ACTIVE_SEC` | `30` | Minimum billed per lease |
| `PARKED_FREE_GRACE_SEC` | `300` | Free parked time before billing/recycling |
| `PARKED_RATE_FACTOR` | `0.25` | Parked seconds billed at this fraction of active rate |
| `USAGE_HARD_CAP_DEFAULT_SEC` | unset (off) | Fallback cap for tenants without one |
| `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` | unset (unlimited) | Default lease concurrency for hosted tenants when neither tenant field nor plan sets it |
| `DESKTOP_WARM_MIN` | `0` (off) | Target number of free spare warm desktop seats; spawn replacements below it |
| `PHONE_WARM_MIN` | `0` (off) | Same for phone seats |

`tenants.json` (`gateway/tenancy.py` `Tenant`) would gain optional `max_active_seconds_per_period`,
an optional `max_concurrent_leases` (`None` = inherit plan / env default) and a shared-pool
entitlement for pay-as-you-go tenants. Reserved-seat fields (`reserved_seats`, `reservation_kind`,
`burst_max`) are deferred. Nothing else changes for existing tenants.

## 8. Build order

1. **Ledger** — `gateway/usage.py`, `usage_sink` on `SessionPool`, env switch, unit tests (`gateway/test_usage.py`): false→leased→parked→recycle interval math, expiry, restart with an unclosed interval, thread safety. — **implemented**
2. **Read API** — `GET /v1/usage` in `gateway/app.py` + `docs/v1.md` + API tests (tenant scoping, ops bypass). — **implemented**
3. **Policy** — `PARKED_FREE_GRACE_SEC` / auto-recycle / parked pricing factor; tests on the sweep path.
4. **Caps** — hard cap enforcement + soft warning; test that the cap refuses a lease and that ops can still operate.
5. **Stripe usage reporting** — scheduled poster + tests with a fake `StripeClient`.
6. **Docs/ops** — `docs/hosted.md` pricing section; add metering to `docs/hosted-ops.md`.
7. **Pay-as-you-go launch allocation** — **PR A implemented:** shared-pool tenant entitlement (`shared_pool: true`, requires empty `seat_ids`), burst `tenant_id` attribution (ledger + `/v1/usage`), layered `max_concurrent_leases` (tenant → plan → `TENANT_DEFAULT_MAX_CONCURRENT_LEASES` → unlimited; optional = inherited); tests in `gateway/test_payg_allocation.py` + `gateway/test_tenancy.py`. **PR B implemented:** global warm-floor manager (`DESKTOP_WARM_MIN` / `PHONE_WARM_MIN`) spawns replacement seats into `free` (`spawned_warm`, non-ephemeral, background spawn off the request path), counts them against `*_BURST_MAX`, retires spawned-warm seats above the floor, persists/reconciles them across restart, and triggers on lease/recycle/sweep/reconcile/reaper; tests in `gateway/test_warm_floor.py` (floor 0 no-op, spawn/reclaim, retirement, failure tolerance, ceiling, phone cloud-only, persistence/reconcile, burst-disabled no-crash). Reserved seats / mixed tiers are deferred (see [`.pi/plans/reserved-seats-and-burst.md`](../.pi/plans/reserved-seats-and-burst.md)).

## 9. Open questions

- Stripe Meter/usage records vs. an internal invoice job — pick one before phase 5.
- Free grace default: 5 minutes vs 10 minutes (UX vs idle cost).
- Whether active rate should differ by seat kind (desktop vs cloud phone) — likely yes, since cloud phone has a real per-session vendor cost.
- Multi-replica gateway (`docs/goal.md` gap): the ledger file assumes one writer today. When the gateway becomes multi-replica, the ledger moves to a shared store (SQLite/Postgres or object storage) — out of scope here.
- Launch commercial model (§5) is locked: shared pay-as-you-go, layered concurrency, global warm floor, self-host-neutral defaults; reserved/mixed tiers deferred. Open items:
  - Default warm floor per seat kind (`DESKTOP_WARM_MIN` / `PHONE_WARM_MIN`) and retirement rule/speed for spawned seats above the floor.
  - Default hosted pay-as-you-go concurrency (`TENANT_DEFAULT_MAX_CONCURRENT_LEASES`) and whether tenants may self-serve raise it within plan limits.
  - Price points / per-kind rates; whether existing `starter`/`pro` subscription plans stay as manual/legacy tiers or are retired from self-serve.
