# Metering & pricing plan (hosted pay-per-use)

Status: **partially implemented — build-order steps 1–2 (usage ledger + `GET /v1/usage`) are live.** Steps 3–6 (park auto-recycle policy, usage caps, Stripe usage reporting, hosted pricing docs) remain proposals pending owner decisions. Companion to [goal.md](goal.md) (gap list), [hosted.md](hosted.md) (tenancy/billing) and [hosted-security.md](hosted-security.md) (isolation).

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

## 5. Caps and guardrails

- **Hard usage cap** per tenant (`max_active_seconds_per_period`, optional): once hit, refuse new leases (403) and let existing ones expire. Reuse the `Tenant.disabled` / `abuse.py` kill-switch path rather than inventing a new one.
- **Soft warning** at 80% (log + response field on `/v1/usage`).
- **Stripe reporting:** add a metered price (Stripe Meter / usage-based billing item) alongside the existing plan price; `StripeClient` posts usage records on a schedule (daily or hourly) via the same raw HTTP pattern as `billing.py`. Alternatives: a periodic invoice job (`scripts/`) if Stripe meters are not wanted. Choose during implementation.
- **No new secrets**: reuse `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`; add `STRIPE_USAGE_PRICE_*` only if the meter is a separate price.

## 6. Env and data additions (proposed)

| Name | Default | Meaning |
|---|---|---|
| `USAGE_ENABLED` | `0` (unset/0 = off; set `1` to record) | Record the ledger |
| `USAGE_DIR` | `$POOL_STATE_DIR/usage` | Ledger location (Compose volume `/data/usage`) |
| `METER_MIN_ACTIVE_SEC` | `30` | Minimum billed per lease |
| `PARKED_FREE_GRACE_SEC` | `300` | Free parked time before billing/recycling |
| `PARKED_RATE_FACTOR` | `0.25` | Parked seconds billed at this fraction of active rate |
| `USAGE_HARD_CAP_DEFAULT_SEC` | unset (off) | Fallback cap for tenants without one |

`tenants.json` (`gateway/tenancy.py` `Tenant`) would gain optional `max_active_seconds_per_period`. Nothing else changes for existing tenants.

## 7. Build order

1. **Ledger** — `gateway/usage.py`, `usage_sink` on `SessionPool`, env switch, unit tests (`gateway/test_usage.py`): false→leased→parked→recycle interval math, expiry, restart with an unclosed interval, thread safety. — **implemented**
2. **Read API** — `GET /v1/usage` in `gateway/app.py` + `docs/v1.md` + API tests (tenant scoping, ops bypass). — **implemented**
3. **Policy** — `PARKED_FREE_GRACE_SEC` / auto-recycle / parked pricing factor; tests on the sweep path.
4. **Caps** — hard cap enforcement + soft warning; test that the cap refuses a lease and that ops can still operate.
5. **Stripe usage reporting** — scheduled poster + tests with a fake `StripeClient`.
6. **Docs/ops** — `docs/hosted.md` pricing section; add metering to `docs/hosted-ops.md`.

## 8. Open questions

- Stripe Meter/usage records vs. an internal invoice job — pick one before phase 5.
- Free grace default: 5 minutes vs 10 minutes (UX vs idle cost).
- Whether active rate should differ by seat kind (desktop vs cloud phone) — likely yes, since cloud phone has a real per-session vendor cost.
- Multi-replica gateway (`docs/goal.md` gap): the ledger file assumes one writer today. When the gateway becomes multi-replica, the ledger moves to a shared store (SQLite/Postgres or object storage) — out of scope here.
