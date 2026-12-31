# Project goal

**Let an agent lease an exclusive computer seat, do real work over a small HTTP contract, and keep the results in a durable workspace that can be picked up again or moved to another seat — while the model, the hardware, and the business model stay outside the control plane.**

## Why this exists

Computer-use agents need a machine to act on: a screen, a mouse, a keyboard, sometimes a phone. Running that machine inside the agent couples the agent to one model vendor, one host, and one deployment. Apron separates the two:

- **Agent hosts** (any model, any framework) bring the reasoning and call `/v1`.
- **Apron** supplies the seats: desktops and phones that are leased, watched, parked, reset, and scaled.
- **Durable storage** — workspaces and recordings — keeps what the work produced, independent of any single lease.

Inference never lives in this repo. Any model that can call HTTP can drive a seat.

**Repo boundary:** this repo is the infrastructure + `/v1` API + internal operator console (`/admin`). The customer-facing hosted web application (marketing/signup/account/API keys/billing/usage pages) lives in the separate `apron-web` repo; see [`docs/boundaries.md`](boundaries.md).

## What done looks like

1. **A complete lease loop over HTTP.** An agent can lease a seat, act on it, and release it without any other integration: `POST /v1/sessions` → screenshot/observe → `POST …/action` → `DELETE /v1/sessions/{id}` (or `?recycle=true`).
2. **Work leaves durable artifacts.** What an agent does on a seat can be saved into a **workspace** (files, downloads, documents) that outlives the lease — either **picked up again** on a later seat, or **transferred / forked** to a different seat or agent. Recordings give a replayable journal of the same work.
3. **Self-hosters run the whole thing.** A self-hoster can stand up the gateway plus any number of seats of any kind from one Compose file, add seats in inventory, and scale into a cluster they already run (k3s burst) — no Apron-hosted dependency.
4. **Hosted operators can charge for seats.** The same control plane can serve multiple customers as pay-per-use computers: per-tenant keys with a **shared-pool PAYG entitlement** (seat allowlists remain an ops option for reserved tenants — reserved tiers are deferred at launch), layered concurrency caps (`max_concurrent_leases`), recording/workspace quotas, and usage metered from an append-only ledger — active lease time, parked warm time, and stored workspace/recording bytes — so the price covers the idle cost of warm seats. Hosted PAYG is **prepaid**: tenants top up a USD wallet via Stripe one-off Checkout, usage deducts from the balance, low balance warns, and new leases fail with **402 `insufficient_balance`** below the reserve — so billing stops when the customer stops paying. Parked seats recycle at the tenant/plan `parked_ttl_sec`. Target isolation is a **VM boundary per seat** (microVM on k3s); a hosted beta may instead ship with an explicit sign-off on per-tenant network policy + allowlisted egress.

## The two faces — one control plane

Both deployment models speak the same `/v1` contract; hosting only wraps it in business layers.

| | Self-host | Hosted |
|---|---|---|
| Who runs it | The user, on their own hardware / cluster | An operator |
| Seats | Inventory file + Compose profiles + k3s burst | Reserved + burst, per tenant |
| Identity | One API token (optional) | Tenant keys (shared-pool PAYG; allowlist only for reserved tenants), concurrency caps, rate limits |
| Money | None | Prepaid wallet + Stripe top-ups, metering, suspension |
| Watch | noVNC / scrcpy on localhost / tailnet | Watch URLs behind the operator's proxy |

## In scope

- Desktop and phone seats, and the lease → park → recycle lifecycle.
- Human-in-the-loop watching (noVNC, scrcpy, vendor watch URLs).
- Durable workspaces (save, resume, fork, transfer) and session recordings.
- Multi-seat capacity: reserved inventory, physical/cloud phones, and opt-in burst.
- Multi-tenant hosting layers: keys, quotas, abuse limits, billing.
- Agent-host integrations and examples that prove the contract (client packages, demos, a pi extension).

## Out of scope

- Model inference in the gateway or workers, or gateway-hosted vision/LLM loops.
- Auto CAPTCHA solving.
- Controlling the user's own host machine (seats are disposable containers / devices managed by Apron).
- Per-vendor SDK code inside the pool — providers stay behind `CloudPhoneProvider`.

## How we judge a change

- Does it keep the model out of the control plane?
- Does it preserve the portable `/v1` contract (additive fields yes; breaking changes need a new prefix or a documented update)?
- Does it keep the golden path working: lease → act → release, and work that leaves a durable workspace?
- Does it serve both self-hosters and hosted operators without forking the contract?

## Where we are (known gaps)

The control plane works; the hosted face is not customer-ready until these are closed.

| Goal | Status |
|---|---|
| HTTP lease loop; park / recycle | Built |
| Durable workspaces (save, resume, fork, transfer) + recordings | Built |
| Self-host multi-seat (inventory, Compose profiles, k3s burst) | Built |
| Hosted tenants, PAYG billing, quotas | Built — shared-pool PAYG tenants (`shared_pool: true`) created by ops/`apron-web`, optional `seat_ids` ops allowlist, recording/workspace quotas, usage ledger + `GET /v1/usage`; plan presets (`starter`/`pro`) supply concurrency/TTL defaults only (subscription billing retired pre-launch) |
| **Pay-per-use billing** | **Built** — prepaid wallet ledger + charging from `/v1/usage` (active/parked; storage pricing coded but not charged until the storage-snapshot producer is wired), `402 insufficient_balance` + low-balance warning, `GET /v1/wallet`, Stripe one-off top-ups (`POST /v1/billing/topup` + webhook credit), park policy (300 s grace + per-tenant `parked_ttl_sec`); numeric `WALLET_RATE_*` values pending measured host cost; customer UI in `apron-web` |
| **Warm-seat economics** | **Partly built** — warm-floor manager (`DESKTOP_WARM_MIN` / `PHONE_WARM_MIN`), park grace/TTL, and usage ledger exist; still open: seat-utilization tracking, pool sizing from expected concurrency, and numeric `WALLET_RATE_*` from measured host cost |
| **VM isolation for hosted seats** | **Open** — today hosted is soft isolation on one Compose network. Decision pending: one microVM per seat (Kata / Firecracker on k3s) **or** explicit beta sign-off with per-tenant NetworkPolicy + allowlisted egress |
| Gateway HA / multi-replica | **Open** — single replica with in-process reaper and a local lease snapshot |
| **Phone launch parity** | **Open** — phone seats need the desktop launch contract: token-gated Watch, durable workspaces, `record_video` screenrecord, metering/allocation/warm-floor parity verified; `preserve_state` documented exception |

Suggested order (remaining): isolation decision (per-tenant network policy + beta sign-off, or microVM seats) → backup/restore rehearsal, load test, HA decision (multi-replica or documented single-replica limit) → phone parity → final docs/hosting.

## Focus for the first public release

**The wedge: operated seats, not another sandbox.**

- **Own the intersection, not the category.** Don't compete with general sandboxes (E2B, Daytona, Scrapybara, Browserbase) on raw sandbox features. Compete on the *operated seat*: desktop **and** real Android phone, watchable (HITL), durable workspace, self-hostable, one `/v1`. Competitors each cover a slice; nobody owns the whole intersection.
- **Make resume-after-park the signature demo.** Lease → do half the work → park → resume (or hand off to another seat/agent) with the workspace intact. Nobody makes that a first-class operation today; it is the clearest proof of why operated seats beat raw sandboxes.
- **Earn trust before selling it.** Per-seat VM isolation, metered pricing that covers warm seats, and a gateway that is not a single point of failure. Until those are true, hosted stays beta and documents the soft-isolation limit.
- **Distribution is cheap leverage.** The MCP server + pi demo, a self-host quickstart, and fixing the stale docs/versions cost little and widen the audience.

## Before public release (launch gate)

Tracked as todos in `.pi/plans/public-launch.md`.

**Trust & safety**
- [ ] VM-per-seat isolation (Kata / Firecracker), or an explicit beta sign-off with per-tenant network policy + allowlisted egress
- [ ] Secret scan, port check, token rotation rehearsed

**Money**
- [x] Usage ledger + `GET /v1/usage`
- [x] Prepaid wallet + Stripe one-off top-ups (gateway mechanics; customer UI in `apron-web`)
- [x] Park policy (300 s grace + per-tenant `parked_ttl_sec`, auto-recycle opt-in)
- [x] Low-balance warning/402 enforcement

**Reliability**
- [ ] Backup + restore for pool state, workspaces, recordings — restore actually tested
- [ ] Load test: N seats with lease / park / recycle churn
- [ ] Multi-replica gateway (or documented single-replica limit for the beta)

**Contract & docs**
- [ ] `docs/v1.md` covers the final surface; CHANGELOG, npm versions, BINDING OpenAPI version consistent
- [ ] Self-host quickstart (one entry point) + hosted deploy guide

**Demo & distribution**
- [x] MCP server (`@useapron/mcp`) — stdio v1, see `.pi/plans/apron-mcp-server.md`
- [x] pi + MCP demo — resume-after-park walkthrough in `demos/`
- [ ] README leads with the operated-seat pitch

**Phone parity** (plan: `.pi/plans/phone-seat-parity.md`)
- [ ] Phone usage/allocation/warm-floor/park-TTL parity tests + docs
- [ ] Phone durable workspaces: device work dir via ADB, lease `workspace_id` + auto-export/import, artifacts, `SEAT_WORK_MAX_BYTES`
- [ ] Phone Watch auth: per-lease token (rotate/revoke), token-gated scrcpy-web + `Lease ended`; cloud watch token or documented beta exception
- [ ] Phone `record_video`: `adb shell screenrecord` → existing recording/video API
- [ ] Phone HITL control decision (view-only + gateway actions vs interactive overlay) + `watch-control` phone behavior documented
- [ ] `preserve_state` phone 400 exception documented + docs/v1/architecture/AGENTS/BINDING/CI updates

## Where things live

- Phone launch parity plan: `.pi/plans/phone-seat-parity.md`
- How seats and the gateway are built: [architecture.md](architecture.md)
- Public HTTP contract and freeze notes: [v1.md](v1.md)
- Repo layout, env vars, conventions: [AGENTS.md](../AGENTS.md)
- Hosted operator setup: [hosted.md](hosted.md) · [hosted-ops.md](hosted-ops.md) · [hosted-security.md](hosted-security.md)
- Pay-per-use metering design: [metering-plan.md](metering-plan.md)
- Self-host profiles: [profiles.md](profiles.md) · burst: [self-host-burst-prod.md](self-host-burst-prod.md)
