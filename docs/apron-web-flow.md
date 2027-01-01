# `apron-web` integration flow (sample contract)

Backend contract for the separate customer-facing `apron-web` repo. This repo owns the APIs
([v1.md](v1.md)); `apron-web` owns signup/login, account, API-key UI, billing/usage pages.
`/admin` stays an internal operator console.

## Credentials

| Credential | Held by | Used for |
|---|---|---|
| `PROVISIONING_TOKEN` | `apron-web` signup/provisioning service only | Create tenants; issue/recover keys via `/v1/admin/tenants/{id}/keys*` |
| `svc_…` server key (`kind: server`) | `apron-web` backend (store encrypted) | Logged-in customer requests: top-up, wallet/usage reads, `/v1/keys*` agent-key management |
| `cwa_…` agent key (`kind: agent`) | Customer (agents/MCP); shown once | Full tenant `/v1` API (sessions, seats, workspaces, recordings, …) |
| `COMPUTER_API_TOKEN` | Ops humans / Desk | Global ops only — **never** held by `apron-web` |

## Flow

### 1. Signup — create tenant (server-side, once)

```bash
curl -s -X POST "$GW/v1/admin/tenants" \
  -H "Authorization: Bearer $PROVISIONING_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"email":"buyer@example.com","plan":"starter"}'
```

Returns `201` (`Cache-Control: no-store`):

```json
{
  "tenant_id": "t_ab12cd34ef56",
  "api_key": "cwa_…",
  "server_key": "svc_…",
  "tenant": {"id": "t_ab12cd34ef56", "shared_pool": true, "managed_by": "provisioner", …}
}
```

- Store the mapping `customer account → tenant_id` and `server_key` encrypted server-side.
- Deliver `api_key` (`cwa_…`) to the customer **once**; never persist or log it (the gateway
  stores only SHA-256 digests, so it cannot be recovered — rotate/issue a new agent key
  instead).
- `tenant_id` is opaque; do not parse it.

### 2. Logged-in customer requests — use that tenant's `svc_…` key

First verify the `apron-web` session and that the user owns `tenant_id`, then call the gateway
with that tenant's `server_key` (the key itself scopes the request to its tenant):

```bash
# Top-up
curl -s -X POST "$GW/v1/billing/topup" \
  -H "Authorization: Bearer $SERVER_KEY" -H 'Content-Type: application/json' \
  -d '{"amount_cents": 2500}'

# Wallet balance + recent ledger
curl -s "$GW/v1/wallet" -H "Authorization: Bearer $SERVER_KEY"

# Usage report
curl -s "$GW/v1/usage?from=2026-01-01T00:00:00Z" -H "Authorization: Bearer $SERVER_KEY"
```

A `svc_…` key gets **403 `key_scope`** on every route outside `GET /v1/wallet`,
`GET /v1/usage`, `POST /v1/billing/topup`, and `/v1/keys*` — a leak of the website key cannot
lease seats or read session/video data. Customers needing the wallet/usage routes directly can
also call them with their `cwa_…` agent key.

Top-up response gives the Stripe Checkout `url` + `session_id`; the wallet is credited only by
the signed Stripe webhook (never by the browser redirect).

### 3. API-keys page — manage the customer's agent keys (using `svc_…`)

```bash
# List metadata (active + revoked; never plaintext/hash)
curl -s "$GW/v1/keys" -H "Authorization: Bearer $SERVER_KEY"

# Issue a new agent key for the customer; plaintext returned once
curl -s -X POST "$GW/v1/keys" \
  -H "Authorization: Bearer $SERVER_KEY" -H 'Content-Type: application/json' \
  -d '{"label":"laptop agent"}'

# Soft-revoke / rotate an agent key (rotate returns new plaintext once)
curl -s -X DELETE "$GW/v1/keys/k_abc123def456" -H "Authorization: Bearer $SERVER_KEY"
curl -s -X POST "$GW/v1/keys/k_abc123def456/rotate" -H "Authorization: Bearer $SERVER_KEY"
```

`svc_…` can never list/issue/revoke/rotate **server** keys and cannot issue `kind: "server"`.
Revoked keys stop authenticating immediately; entries stay for audit (`revoked_at`).

### 4. Recovery — `apron-web` lost its `svc_…` key

Use `PROVISIONING_TOKEN` on the provisioner key routes (explicit tenant path, shared-pool
tenant with `managed_by: "provisioner"`):

```bash
# List keys (metadata only; readable even if tenant disabled)
curl -s "$GW/v1/admin/tenants/$TENANT_ID/keys" -H "Authorization: Bearer $PROVISIONING_TOKEN"

# Issue a replacement server key (plaintext returned once)
curl -s -X POST "$GW/v1/admin/tenants/$TENANT_ID/keys" \
  -H "Authorization: Bearer $PROVISIONING_TOKEN" -H 'Content-Type: application/json' \
  -d '{"kind":"server","label":"apron-web prod"}'

# Revoke the old server key
curl -s -X DELETE "$GW/v1/admin/tenants/$TENANT_ID/keys/$OLD_KEY_ID" \
  -H "Authorization: Bearer $PROVISIONING_TOKEN"
```

The provisioner routes also manage `kind: "agent"` keys and can rotate either kind.

## Safety rules

- Never call customer routes with `COMPUTER_API_TOKEN` or `PROVISIONING_TOKEN`.
- Never store or log `cwa_…` plaintext; store `svc_…` encrypted; send both only over TLS.
- `tenants.json` stores only SHA-256 key hashes; the gateway cannot re-show a lost key — issue
  or rotate instead.
- Disabled/killed tenants (`disabled` or `ABUSE_DISABLED_TENANT_IDS`): top-up and key
  issue/revoke/rotate return **403 `tenant_disabled`**; wallet/usage/admin-key listings stay
  readable for support; agent keys are rejected at auth.
- Import-into-key UIs: the key metadata fields are `id`, `kind`, `label`, `created_at`,
  `revoked_at`; plaintext appears only in the `api_key` response field of
  `POST /v1/keys` / rotate / `POST /v1/admin/tenants/{id}/keys` (`Cache-Control: no-store`).

## Docs

- Endpoints + status codes: [v1.md](v1.md) **Tenant provisioning (server-side)**, **Provisioner
  tenant services**, **Keys (management)**.
- Hosted setup/mounts: [hosted.md](hosted.md) **Enable**, **Onboard a PAYG tenant**.
- Ops runbook/rotation: [hosted-ops.md](hosted-ops.md), [hosted-security.md](hosted-security.md).
- Repo boundary: [boundaries.md](boundaries.md).
