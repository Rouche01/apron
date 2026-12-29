# Repository boundaries — what lives where

Status: **product boundary** (2026-12-27). Read this before adding UI/admin features here.

**Apron (this repo) is the self-hostable infrastructure + agent HTTP API + internal operator console.** It is **not** the customer-facing hosted web application. The public hosted app lives in the separate `apron-web` repo and talks to this repo's `/v1` API.

## Surface map

| Surface | Owner | Purpose |
|---|---|---|
| `/v1` HTTP API | **this repo** | Stable contract for agents, MCP/client packages, and `apron-web` — sessions, seats, workspaces, recordings, `preserve_state`, watch-control, health/ready, usage metering (`GET /v1/usage`), billing/tenant provisioning endpoints |
| `/admin` Admin UI | **this repo** | **Internal operator console** for hosted ops and self-host operators: seats/leases, workspaces/artifacts, recordings, watch-control, create/fork/delete workspace, health, read-only system info. Token-gated, same-origin; disable with `ADMIN_UI=0` |
| Hosted web app (`apron-web`) | **separate repo** | Marketing/pricing pages, signup & customer login, checkout, wallet top-up UI + balance/transactions display, customer account, API key creation/rotation UI, usage/invoice display, Stripe customer portal link, support/docs UX — calls `/v1` |
| Metering/billing backend | **this repo (partial)** | Usage ledger (`gateway/usage.py`, opt-in `USAGE_ENABLED=1`) + additive `GET /v1/usage` are **implemented** (`docs/metering-plan.md` §1–§3). Planned (locked 2026-12-29): gateway owns prepaid wallet mechanics — wallet ledger, usage charging, low-balance/402 enforcement, one-off Stripe Checkout top-ups + webhook credit, minimal APIs (`GET /v1/wallet`, `POST /v1/billing/topup`); `apron-web` owns customer wallet/pricing/checkout UI. Park policy/per-tenant TTL and wallet implementation remain pending |

## Roles

| Role | Surface | Notes |
|---|---|---|
| Hosted operator (ops) | `/admin` + `/v1` | Ops token (`COMPUTER_API_TOKEN`) sees all tenants/seats; ops-only settings/system views must reject tenant-scoped keys |
| Self-host operator | `/admin` + `/v1` | Same console; env / Compose / k3s is the control plane for workers & settings; billing/usage features off by default |
| Hosted customer | **`apron-web`** (not `/admin`) | Signup, account, API key UI, usage/invoices, billing portal; agents call `/v1` with the tenant key. Tenant keys are scoped by `/v1` and must never reach global ops data |

## Belongs in this repo

- Gateway, desktop/phone workers, watch server, Compose/k3s deploy, phone HITL.
- `/v1` contracts and backend features (preserve_state, workspaces/artifacts, recordings, watch-control, tenancy/abuse primitives, billing/tenant provisioning **API** endpoints as needed by `apron-web`).
- `@useapron/client`, `@useapron/seat`, `@useapron/mcp` packages.
- **Internal operator console** (`/admin`): entities/actions an operator needs; token-gated; no inference; no customer-facing flows.
- Operator/self-host docs (`docs/v1.md`, `docs/hosted*.md`, `docs/admin-ui.md`, etc.).

## Belongs in `apron-web` (not here)

- Public marketing/pricing, waitlist, signup/login, customer account/session auth, password/magic-link flows.
- Customer-facing API key creation/rotation UI, usage/invoice dashboards, Stripe Checkout/customer portal UX, support pages.
- Hosted customer "portal" or tenant-facing settings UI.
- A login/auth system inside `/admin` beyond the existing same-origin Bearer token panel.

## Explicit non-goals for now (revisit with a dedicated plan)

- **Customer-facing payment/wallet/usage UI** in this repo (pricing pages, top-up buttons, wallet/transactions display, checkout/portal UX) — belongs in `apron-web`; gateway only exposes the wallet/top-up/usage APIs. **Postpaid Stripe meters, monthly usage caps and park auto-recycle-at-grace defaults** are deferred (wallet balance is the spending limit). The usage ledger + `GET /v1/usage` are implemented; prepaid wallet + park policy/per-tenant TTL are planned (`docs/metering-plan.md` §6–§9).
- **Customer portal / tenant self-service UI** inside `/admin`.
- **Hosted tenant CRUD / API key management UI** in `/admin` (operator uses `/v1` or a future admin API; `apron-web` drives customer-facing key UI via `/v1`).
- **Editable settings store / worker-inventory editing UI** in `/admin` (env/Compose/k3s remains the control plane; a read-only System/Settings view is in scope).
- Ops console is **not** exposed as the hosted customer front door; if `apron-web` needs an ops-level call, expose a narrowly scoped `/v1` admin endpoint with tests/docs rather than a gateway UI page.

## Admin UI scope reminder

`/admin` is the operator console; reads: Overview, Seats, Workspaces, Recordings, and a **read-only System/Settings** view (effective config, secrets masked, restart-required badges). Guarded actions: Create/Fork/Delete workspace, Recycle session, Arm/Disable watch-control. Static shell contains no data/token; token lives in `sessionStorage`; CSP/DOM-only safety invariants apply. See [`docs/admin-ui.md`](admin-ui.md).

## Review trigger

If a task proposes:
- customer accounts/signup/login, billing checkout/portal, usage/invoice dashboards, or a "customer portal" inside `/admin`, **stop** — that belongs in `apron-web` (or a separately scoped backend API).
- editing Compose/env/worker inventory from the web console, or building a tenant/billing/settings store UI here — check with this document first and write a dedicated plan.

See also: [`docs/goal.md`](goal.md), [`docs/admin-ui.md`](admin-ui.md), [`docs/hosted.md`](hosted.md), [`docs/hosted-security.md`](hosted-security.md), [`docs/metering-plan.md`](metering-plan.md), [`docs/architecture.md`](architecture.md).
