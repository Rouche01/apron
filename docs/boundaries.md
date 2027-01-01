# Repository boundaries — what lives where

Status: **product boundary** (2026-12-27). Read this before adding UI/admin features here.

**Apron (this repo) is the self-hostable infrastructure + agent HTTP API + internal operator console.** It is **not** the customer-facing hosted web application. The public hosted app lives in the separate `apron-web` repo and talks to this repo's `/v1` API.

## Surface map

| Surface | Owner | Purpose |
|---|---|---|
| `/v1` HTTP API | **this repo** | Stable contract for agents, MCP/client packages, and `apron-web` — sessions, seats, workspaces, recordings, `preserve_state`, watch-control, health/ready, usage metering (`GET /v1/usage`), prepaid wallet (`GET /v1/wallet`, `POST /v1/billing/topup`, 402 `insufficient_balance`), server-side tenant provisioning (`POST /v1/admin/tenants`, `PROVISIONING_TOKEN`) and tenant key management (`/v1/keys*` with the tenant `svc_` server key, `/v1/admin/tenants/{id}/keys*` with `PROVISIONING_TOKEN`) — see [apron-web-flow.md](apron-web-flow.md) |
| `/admin` Admin UI | **this repo** | **Internal operator console** for hosted ops and self-host operators: seats/leases, workspaces/artifacts, recordings, watch-control, create/fork/delete workspace, health, read-only system info. Token-gated, same-origin; disable with `ADMIN_UI=0` |
| Hosted web app (`apron-web`) | **separate repo** | Marketing/pricing pages, signup & customer login, checkout, wallet top-up UI + balance/transactions display, customer account, API key creation/rotation UI, usage/invoice display, Stripe customer portal link, support/docs UX — calls `/v1` |
| Metering/billing backend | **this repo (implemented)** | Usage ledger (`gateway/usage.py`, opt-in `USAGE_ENABLED=1`) + additive `GET /v1/usage`, park policy/per-tenant `parked_ttl_sec`, and the prepaid wallet (`gateway/wallet.py` ledger, `gateway/wallet_rating.py` charging, `gateway/wallet_topup.py` webhook credit): charge from usage, low-balance flag/warning, lease enforcement (`402 insufficient_balance`), one-off Stripe Checkout top-ups (`POST /v1/billing/topup`), minimal APIs (`GET /v1/wallet`, `POST /v1/billing/topup`) — see `docs/metering-plan.md` §6–§9 and `docs/v1.md` **Wallet (prepaid)**. `apron-web` owns customer wallet/pricing/checkout UI (balance/low-balance display, top-up buttons, receipts) |

## Roles

| Role | Surface | Notes |
|---|---|---|
| Hosted operator (ops) | `/admin` + `/v1` | Ops token (`COMPUTER_API_TOKEN`) sees all tenants/seats; ops-only settings/system views must reject tenant-scoped keys |
| Self-host operator | `/admin` + `/v1` | Same console; env / Compose / k3s is the control plane for workers & settings; billing/usage features off by default |
| Hosted customer | **`apron-web`** (not `/admin`) | Signup, account, API key UI, usage/invoices, billing portal; agents call `/v1` with the tenant `cwa_` agent key; `apron-web` server-side calls use the tenant `svc_` server key (billing/wallet/usage/key management only). Tenant keys are scoped by `/v1` and must never reach global ops data |

## Belongs in this repo

- Gateway, desktop/phone workers, watch server, Compose/k3s deploy, phone HITL.
- `/v1` contracts and backend features (preserve_state, workspaces/artifacts, recordings, watch-control, tenancy/abuse primitives, billing/tenant provisioning and key-management **API** endpoints as needed by `apron-web` — `/v1/admin/tenants*`, `/v1/keys*`, `/v1/wallet`, `/v1/usage`, `/v1/billing/topup`).
- `@useapron/client`, `@useapron/seat`, `@useapron/mcp` packages.
- **Internal operator console** (`/admin`): entities/actions an operator needs; token-gated; no inference; no customer-facing flows.
- Operator/self-host docs (`docs/v1.md`, `docs/hosted*.md`, `docs/admin-ui.md`, etc.).

## Belongs in `apron-web` (not here)

- Public marketing/pricing, waitlist, signup/login, customer account/session auth, password/magic-link flows.
- Customer-facing API key creation/rotation UI, usage/invoice dashboards, Stripe Checkout/customer portal UX, support pages.
- Hosted customer "portal" or tenant-facing settings UI.
- A login/auth system inside `/admin` beyond the existing same-origin Bearer token panel.

## Explicit non-goals for now (revisit with a dedicated plan)

- **Customer-facing payment/wallet/usage UI** in this repo (pricing pages, top-up buttons, wallet/transactions display, balance/low-balance display, receipts, checkout/portal UX) — belongs in `apron-web`; gateway only exposes the wallet/top-up/usage APIs and does the ledger/charging/enforcement. **Postpaid Stripe meters, monthly usage caps and park auto-recycle-at-grace defaults** are deferred (wallet balance is the spending limit; opt-in grace recycle via `parked_ttl_sec: 300`). Usage ledger + `GET /v1/usage`, park policy/per-tenant TTL, and the prepaid wallet are implemented (`docs/metering-plan.md` §6–§9).
- **Customer portal / tenant self-service UI** inside `/admin`.
- **Hosted tenant CRUD / API key management UI** in `/admin` (tenant provisioning and key lifecycle are backend `/v1` APIs: `POST /v1/admin/tenants`, `/v1/keys*`, `/v1/admin/tenants/{id}/keys*`; `apron-web` drives the customer-facing key UI via `/v1/keys*` — see [apron-web-flow.md](apron-web-flow.md)).
- **Editable settings store / worker-inventory editing UI** in `/admin` (env/Compose/k3s remains the control plane; a read-only System/Settings view is in scope).
- Ops console is **not** exposed as the hosted customer front door; if `apron-web` needs an ops-level call, expose a narrowly scoped `/v1` admin endpoint with tests/docs rather than a gateway UI page.

## Admin UI scope reminder

`/admin` is the operator console; reads: Overview, Seats, Workspaces, Recordings, and a **read-only System/Settings** view (effective config, secrets masked, restart-required badges). Guarded actions: Create/Fork/Delete workspace, Recycle session, Arm/Disable watch-control. Static shell contains no data/token; token lives in `sessionStorage`; CSP/DOM-only safety invariants apply. See [`docs/admin-ui.md`](admin-ui.md).

## Review trigger

If a task proposes:
- customer accounts/signup/login, billing checkout/portal, usage/invoice dashboards, or a "customer portal" inside `/admin`, **stop** — that belongs in `apron-web` (or a separately scoped backend API).
- editing Compose/env/worker inventory from the web console, or building a tenant/billing/settings store UI here — check with this document first and write a dedicated plan.

See also: [`docs/goal.md`](goal.md), [`docs/admin-ui.md`](admin-ui.md), [`docs/hosted.md`](hosted.md), [`docs/hosted-security.md`](hosted-security.md), [`docs/metering-plan.md`](metering-plan.md), [`docs/architecture.md`](architecture.md).
