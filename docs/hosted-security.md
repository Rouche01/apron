# Hosted security (threat model + hardening)

Companion to [hosted.md](hosted.md) (tenancy/billing) and [hosted-ops.md](hosted-ops.md) (deploy). Reporting: [SECURITY.md](../SECURITY.md).

## Trust boundaries

```text
                    public Internet
                           |
                     TLS (Caddy/LB)
                           |
         +-----------------+-----------------+
         |                                   |
   gateway :9000                      Watch (noVNC / scrcpy)
   Bearer + /v1                       view-only HITL
         |
   Compose network (computer_internal)
         |
   worker :8000  (desktop/phone control — never publish)
```

| Surface | Public? | Auth |
|---------|---------|------|
| Gateway `/v1` | Yes (via proxy) | Bearer (ops or tenant key) |
| Gateway `/health` `/ready` | Yes (probes) | None (no secrets) |
| Billing webhook | Yes | Stripe signature |
| noVNC / scrcpy Watch | Yes (via proxy) | URL knowledge; treat as sensitive |
| Worker `:8000` / phone `:8003` | **No** | Internal Compose DNS only |

## Tenant isolation (review)

Hosted mode is **soft isolation** on one gateway process:

| Layer | What you get | What you do not get |
|-------|--------------|---------------------|
| API | Per-tenant seat allowlist; cross-tenant session/recording → **404** | Separate VPC / network namespace per customer |
| Seats | Customer can only lease their `seat_ids` | Hard guarantee workers cannot talk to each other on the bridge |
| Recordings | Tenant-scoped list/get; S3 prefix `t/{tenant_id}/` | Crypto isolation between tenants on one disk |
| Seat snapshots | Tenant-scoped workspace blob (`preserve_state`); never served by artifact routes | Encryption at rest (plaintext Firefox profile for the workspace TTL) |
| Billing | Key issued per Stripe customer | Automatic purge of all worker state on key rotate |

**Escape hatch:** run a dedicated Compose stack (or cluster namespace) per large customer — still the same `/v1` contract; ops wires a different `GATEWAY_PUBLIC_BASE` / inventory.

### Target: VM isolation (plan, not built yet)

A leased seat is effectively customer-controlled code execution (the agent can open a terminal and type any command). For customer-facing hosting, one seat = one microVM, so a container escape stays inside that customer's seat. Staged path:

1. **Per-tenant network isolation (now):** k3s namespace per tenant + NetworkPolicy denying cross-namespace traffic; no shared Compose bridge for multi-customer deploys; allowlisted egress (deny cloud metadata `169.254.169.254`, deny other tenants' CIDRs).
2. **MicroVM per seat (target):** run seat Jobs/Pods under a VM runtime — Kata Containers (kata-qemu / kata-fc) or Firecracker directly — keeping the same `/v1` contract and `deploy/k3s` templates. Needs nodes with virtualization (bare metal / nested virt); check arm64 support before promising it on Apple-silicon dev hosts.
3. **Seat identity + egress:** per-seat token (no shared internal credential), gateway→seat over the private network only, public egress through a policy proxy.
4. **Keep the escape hatch:** a dedicated stack/namespace per large customer remains valid at any stage.

See [goal.md](goal.md) for the gap list this sits in.

Assume a compromised worker or leaked Watch URL is a **customer-incident** for that seat, not full multi-tenant breach of API keys — but treat the Compose network as a single trust zone.

## Seat state snapshots (`preserve_state`)

`preserve_state: true` on a desktop lease (requires `workspace_id`) snapshots the worker's Firefox profile — **cookies, logins, and open tabs** — into the workspace so it survives recycle / parked-idle expiry.

- **Opt-in only** (default off); desktop + workspace only; never bundled with `workspace_auto_export`.
- **Unencrypted at rest:** the gzip tar sits in the workspace blob at `{prefix}seat-state/firefox.tar.gz` (same disk/volume as other workspace blobs — no crypto isolation, same as recordings) for the workspace lifetime (`WORKSPACE_TTL_SEC`, default 7 days). Treat the workspace volume as credential-bearing storage.
- **Tenant-scoped:** cross-tenant reads/restores are refused; forks copy the snapshot inside the same tenant.
- **Never served by HTTP:** it lives outside `artifacts/`; `.seat-state/…` artifact paths are reserved (write/mirror → **400**, artifact GET → **404**). Workspace `GET` exposes only metadata (`file`, `bytes`, `sha256`, `created_at`, `format_version`, `partial`).
- **Removal:** `DELETE /v1/workspaces/{id}` and the workspace TTL sweep remove the blob with the workspace prefix.
- **Size:** capped by `SEAT_STATE_MAX_BYTES` (default 128 MiB) and counts toward workspace / tenant byte quotas.
- **Restore is fail-open** (bad blob → fresh profile, lease proceeds with `seat_state_status: "error"`), so a poisoned blob cannot deny service.

## No worker `:8000` on the public face

Desktop workers listen on `:8000` **inside** the container. Default [`docker-compose.yml`](../docker-compose.yml) publishes **only** noVNC (`6081/6082 → 6080`), not control.

Checklist:

1. Do not add `ports: ["8000:8000"]` (or any host mapping to worker control) on `worker-*`.
2. Hosted deploy: bind published ports to **loopback** (`127.0.0.1:9000`, `127.0.0.1:6081`, …) and terminate TLS at Caddy — see [hosted.md](hosted.md).
3. Phone control (`8003`) and scrcpy (`6083`) likewise loopback-only on a public host.
4. Run [`scripts/hosted-security-check.sh`](../scripts/hosted-security-check.sh) in CI / before go-live.

Inventory `url` values stay as Docker DNS (`http://worker-1:8000`). Lease `vnc_url` / `api_base` use public hostnames only.

## Token rotation

### Ops token (`COMPUTER_API_TOKEN`)

1. Generate a new secret; set it in host `.env` (and any secret store).
2. `docker compose up -d --force-recreate gateway`.
3. Update Desk / ops clients; revoke old token by not keeping it anywhere.

### Customer API keys (`tenants.json`)

1. Edit the tenant’s `api_keys` list: add a new `cwa_…` key (or replace).
2. With **rw** mount, either upsert via billing path or edit file then `reload` / recreate gateway so the registry reloads.
3. Give the customer the new key; remove the old key from `api_keys` once they cut over.
4. Stripe-provisioned tenants: rotating without Portal is a file edit (same as above). Suspend (`disabled` / webhook) clears keys.

### Stripe / Phone Harness secrets

Rotate in the vendor dashboard, update `.env`, recreate gateway. Never commit live keys.

## Abuse controls (related)

Rate limits, kill switch (`disabled` / `ABUSE_DISABLED_TENANT_IDS`), recording quotas: [hosted.md](hosted.md) Abuse limits.

## Out of scope (for this note)

- Per-tenant network policies / service mesh  
- mTLS between gateway and workers  
- Automatic key expiry / OAuth for builders  
- Hardening the Linux desktop image beyond current Compose defaults  

## GA go-live checklist (security)

- [ ] `scripts/hosted-security-check.sh` passes on the deploy compose + override  
- [ ] Published ports are `127.0.0.1:…` on the host; Caddy owns public TLS  
- [ ] Worker control not reachable from the internet (`curl` from outside fails)  
- [ ] Ops + at least one tenant key rotated once in staging  
- [ ] Watch URLs not posted in public channels; treat lease `vnc_url` as capability URLs  
- [ ] `TENANTS_PATH` set; billing webhook secret set only if open signup is on  
- [ ] Workspace volume treated as credential-bearing (plaintext `preserve_state` snapshots when tenants opt in)
