# Hosted beta ops

Runbook for an invite-only hosted fleet (launch model: shared-pool pay-as-you-go) on this repo’s gateway + **k3s single-use desktop seats** (`docker-compose.hosted.yml`, empty reserved inventory, no Compose workers). Product surface stays `/v1`; this doc is for the operator who deploys and pages on it. A dedicated Compose stack per customer remains the escape hatch (Compose worker containers are not started on the shared-pool host).

Pair with [hosted.md](hosted.md) (tenancy, public URLs, metering, S3 recordings), [hosted-security.md](hosted-security.md) (threat model / ports / token rotation), and [v1.md](v1.md) (API contract).

## Launch-gate status (shared-pool beta)

Status of the `.pi/plans/isolation-beta-signoff.md` gate items in this repo:

| # | Item | Status |
|---|------|--------|
| 3 | Per-lease worker control token (`APRON_SEAT_TOKEN` / `X-Apron-Seat-Token`) | **done** — code + tests, merged (#67) |
| 4 | Per-seat default-deny NetworkPolicy + hardened Job templates | **done in repo** — manifests, tests, go/no-go checklist (#69) |
| 6 | Secret scan + exposure/port check + token-rotation runbook | **done in repo** — scripts, CI steps, runbook (#71) |
| 7 | Ledger + tenants backup/restore | **done in repo** — script, round-trip test, runbook (#70) |
| 5 | Live negative isolation test | **script done** (`scripts/isolation-live-test.sh`, #72); recorded run **pending** |
| — | Bounded spawn/destroy churn test at beta capacity | **pending** |
| 8 | Signed beta risk acceptance + gate wording | **pending (owner)** |

### Beta-host hold (open)

**No beta host has been selected yet. Shared-pool onboarding is on hold until one is
proven.** Do not onboard a paying shared-pool tenant on an unproven host.

A valid host needs: real Linux + k3s (or k8s) with a CNI that **enforces NetworkPolicy**
(proven by running `scripts/isolation-live-test.sh` and getting a PASS), enough headroom
for the warm floor + burst (each desktop seat: `2 CPU / 2Gi` limit, `4Gi` ephemeral
storage — budget ~4 vCPU / 8 GB RAM / 80 GB disk for 1 warm + 1–2 burst), a public
HTTPS front (Caddy or Cloudflare Tunnel/DNS) and a host firewall with no stray
NodePort/hostPort/LoadBalancer. A box that is also running customer-facing services is
not recommended; an OrbStack/macOS host cannot prove enforcement.

Before onboarding the first customer, record on the chosen host: the **host go/no-go
checklist** below, the `scripts/isolation-live-test.sh` output, the security rehearsal
runs (secret scan, external port probe, token rotation drills — see `hosted-security.md`),
and one tested ledger + tenants restore. Items without a live run are not covered by
the gate.

## Deploy runbook

### Preconditions

| Item | Notes |
|------|--------|
| Host | Linux with Docker Compose + k3s; loopback-bound published ports; shared-pool host uses `docker-compose.hosted.yml` (gateway only, **no** `worker-1`/`worker-2`/phone containers) |
| k3s | Namespace applied (`deploy/k3s/namespace.yaml`), **network policy applied** (`deploy/k3s/network-policy.yaml` with real node-IP / ingress-namespace placeholders — see [`deploy/k3s/README.md`](../deploy/k3s/README.md)), hardened Job templates in use (`automountServiceAccountToken: false`, drop ALL caps, seccomp RuntimeDefault, limits, desktop non-root), `KUBECONFIG_FILE` mounted, worker image in the cluster, Ingress controller + `GATEWAY_BURST_VNC_BASE` matching Ingress Host. Complete the **host go/no-go checklist** below before onboarding (equivalent to `.pi/plans/isolation-beta-signoff.md` items 4–5) |
| Network isolation | Per-seat default-deny NetworkPolicy enforced by the CNI (must be **proven live**, not inferred from `kubectl apply`); host firewall blocks node/kubelet/kube-API; no unintended NodePort/hostPort/LoadBalancer. If the host cannot prove enforcement (e.g. OrbStack/macOS, CNI ignores policy), **hold shared-pool onboarding** and use the dedicated-stack escape hatch below |
| DNS / TLS | `GATEWAY_PUBLIC_BASE` + Watch origin template hostnames → Caddy/LB |
| Secrets | `.env` with real `COMPUTER_API_TOKEN`, tenant keys, optional `PROVISIONING_TOKEN` (only if using `/v1/admin/tenants*` provisioning/scoped services), optional `RECORDING_S3_*`, Stripe top-up billing vars if the prepaid wallet is on |
| Inventory | Empty `[]` for hosted shared pool (`gateway/workers.hosted-empty.json`); allowed only with `SEAT_BURST_BACKEND=k3s` and `DESKTOP_BURST_MAX` / `DESKTOP_WARM_MIN` > 0. Static inventory JSON (not localhost Watch URLs) only for self-host / Allowlist / dedicated Compose stacks |
| Tenants | `gateway/tenants.json` mounted; ops token ≠ customer keys; provisioner token ≠ both |
| Billing (optional) | Public HTTPS to `/v1/billing/webhook`; Stripe secret + webhook secret; tenants mount can stay `:ro` (billing only reads it) unless the provisioning endpoint is used |

### First bring-up

```bash
# On the deploy host
cp -n .env.example .env
# Edit: COMPOSE_FILE=docker-compose.hosted.yml (gateway + k3s only),
#       COMPUTER_API_TOKEN, GATEWAY_PUBLIC_BASE=https://api.example.com,
#       WORKER_INVENTORY_FILE=./gateway/workers.hosted-empty.json,
#       SEAT_BURST_BACKEND=k3s, DESKTOP_BURST_MAX=4, DESKTOP_WARM_MIN=1,
#       KUBECONFIG_FILE=/path/to/k3s.yaml,
#       GATEWAY_BURST_VNC_BASE=https://{seat}.cu-burst.example.com,
#       TENANTS_PATH=/etc/computer/tenants/tenants.json, RECORDING_* as needed

cp gateway/tenants.example.json gateway/tenants.json
# Replace placeholder API keys (shared_pool PAYG example included;
# optional seat_ids allowlists for reserved tenants)
kubectl apply -f deploy/k3s/namespace.yaml
# Edit placeholders in deploy/k3s/network-policy.yaml first (node IP, node CIDRs,
# ingress-nginx vs kube-system Traefik, namespace) — see deploy/k3s/README.md
kubectl apply -f deploy/k3s/network-policy.yaml
kubectl -n computer-burst get networkpolicy

# Loopback binds (local override — do not commit host-specific compose)
cat > docker-compose.override.yml <<'EOF'
services:
  gateway:
    ports: ["127.0.0.1:9000:9000"]
    environment:
      TENANTS_PATH: /etc/computer/tenants/tenants.json
      # Optional Stripe wallet top-ups — see docs/hosted.md Billing
      # STRIPE_SECRET_KEY: ${STRIPE_SECRET_KEY:-}
      # STRIPE_WEBHOOK_SECRET: ${STRIPE_WEBHOOK_SECRET:-}
      # BILLING_SUCCESS_URL: ${BILLING_SUCCESS_URL:-}
      # BILLING_CANCEL_URL: ${BILLING_CANCEL_URL:-}
      # BILLING_TOPUP_SUCCESS_URL: ${BILLING_TOPUP_SUCCESS_URL:-}
      # BILLING_TOPUP_CANCEL_URL: ${BILLING_TOPUP_CANCEL_URL:-}
      # Optional server-side provisioning — never COMPUTER_API_TOKEN
      # PROVISIONING_TOKEN: ${PROVISIONING_TOKEN:-}
    volumes:
      # Invite-only hand-edited keys: :ro is fine (billing only reads tenants).
      - ${TENANTS_FILE:-./gateway/tenants.json}:/etc/computer/tenants.json:ro
      # Using POST /v1/admin/tenants? Mount a WRITABLE DIRECTORY instead
      # (os.replace fails over a single-file bind mount):
      # TENANTS_PATH: /etc/computer/tenants/tenants.json
      # - ./deploy/tenants:/etc/computer/tenants:rw
EOF

docker compose up --build -d
curl -sf http://127.0.0.1:9000/health | python3 -m json.tool
curl -sf -H "Authorization: Bearer $COMPUTER_API_TOKEN" \
  http://127.0.0.1:9000/v1/seats | python3 -m json.tool
# Expect the warm floor to spawn desk-warm-* seats (no worker-1/worker-2).
```

Dedicated single-customer stack (escape hatch): use the default `docker-compose.yml` with a per-customer inventory + Compose workers instead of `docker-compose.hosted.yml` — see **Dedicated-stack escape hatch** below.

Apply Caddy from [`deploy/hosted-caddy.example.caddyfile`](../deploy/hosted-caddy.example.caddyfile). External smoke:

```bash
export GW=https://api.example.com
export AUTH="Authorization: Bearer <tenant-key>"
curl -sf -H "$AUTH" "$GW/health"
curl -sf -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"kind":"desktop"}' "$GW/v1/sessions"
# Confirm api_base + vnc_url use public https hostnames; open Watch; DELETE session
```

### Upgrade

1. `git fetch && git checkout <tag>` (prefer annotated release tags).
2. Diff `.env.example` / inventory / tenants schema; merge new env keys.
3. `docker compose pull` (if using registry images) or `docker compose up --build -d`.
4. Probe `/health` then `/ready`; spot-check one lease + Watch.
5. If tenants or inventory changed: validate `tenants.json` with `python3 scripts/check-tenants.py gateway/tenants.json` (or `TENANTS_PATH=…`, no argument) — it reuses the loader's validation and reports **every** invalid row with its index before boot would fail on the first one (see [hosted.md](hosted.md) **Enable**) — then recreate gateway so mounts reload  
   (`docker compose up -d --force-recreate gateway`). The gateway has no live reload trigger.

### Rollback

1. `git checkout <previous-tag>`.
2. `docker compose up --build -d` (same override / secrets).
3. Recording volume / S3 objects are **not** wiped by a gateway recreate — only by TTL sweep or explicit delete.
4. If a bad tenants.json shipped: restore previous file, recreate gateway.

### Safe vs unsafe ops

| Safe | Avoid without plan |
|------|---------------------|
| Recreate gateway | `docker volume rm` of `gateway_recordings` |
| Soft release / park | Bulk recycle of customer seats mid-job |
| Raise `max_concurrent_leases` (allowlist tenants: within `seat_ids`) | Publishing worker `:8000` |
| Raise `DESKTOP_BURST_MAX` / `DESKTOP_WARM_MIN` (plus `seat_ids` for reserved tenants) | Sharing one customer API key across orgs |

## Host go-no-go checklist (beta onboarding gate)

Run on the **beta host** before onboarding any shared-pool tenant. Applying `deploy/k3s/network-policy.yaml` is not proof — the CNI must enforce it. The live negative isolation test (`.pi/plans/isolation-beta-signoff.md`) has **not** been recorded yet; do not over-claim enforcement in docs/customer comms until it is.

### 1. CNI NetworkPolicy enforcement proven live

[`scripts/isolation-live-test.sh`](../scripts/isolation-live-test.sh) automates the seat-side checks below — it leases a seat, runs the negative/positive probes **inside the pod** via `kubectl exec`, checks the marker survives park→acquire and vanishes after recycle, and (given `TENANT_A_KEY`/`TENANT_B_KEY`) checks cross-tenant 404/redaction:

```bash
GATEWAY_URL=https://gateway.example OPS_TOKEN=... \
TENANT_A_KEY=cwa_... TENANT_B_KEY=cwa_... \
  ./scripts/isolation-live-test.sh
```

Exit 0 = all checks passed; paste the output into the launch-gate record. A run on OrbStack/macOS is expected to **fail** the negative probes (no enforcing CNI) — that host cannot be the gate host.

- [ ] `kubectl -n computer-burst get networkpolicy` shows all five policies (`apron-seat-default-deny`, `…-gateway-control`, `…-ingress-watch`, `…-dns`, `…-public-egress`)
- [ ] From inside a leased seat (tenant code / `kubectl exec` into a `desk-warm-*`/`desk-burst-*` pod) the **negative** probes fail: another seat's pod IP and Service `:8000` / `:6080`, kube API (`kubernetes.default.svc` / `:443` / `:6443`), kubelet `:10250`, node IP on ports other than the admitted `:8000`/`:53` (i.e. `10250`, `6443`, `2379/2380`), metadata `169.254.169.254`, RFC1918/`100.64.0.0/10`/`fc00::/7`/`fe80::/10` targets, and **public resolver DNS** (`dig @8.8.8.8` / `@1.1.1.1`, UDP+TCP 53 and 5353) fail. If any succeeds, the CNI is not enforcing policy (or it ignores `endPort`) — **stop here**
- [ ] **Positive control**: public HTTPS works (`curl https://example.com`) and DNS resolves through kube-dns (or node IP:53)
- [ ] No service-account token mounted (`/var/run/secrets/kubernetes.io/serviceaccount` absent) and the worker rejects a control call without `X-Apron-Seat-Token` (401/403)
- [ ] Record the run (date, host, commands, output) for the launch gate

### 2. Post-SNAT source IPs

- [ ] Observe the source IP the seat sees for gateway worker calls (e.g. a `ss -tn`/`tcpdump`/worker log check during a lease) and confirm it matches the `192.0.2.10/32` placeholder you replaced. Out-of-cluster gateway → ClusterIP traffic is SNAT'd to the node
- [ ] Confirm the **kubelet readiness-probe source** is also admitted — a leased pod must reach `Ready` (on stock k3s/flannel the probe and gateway SNAT address is the node's CNI bridge IP, e.g. `10.42.0.1`, which may differ from the node primary IP used by hostNetwork CoreDNS; split the `/32` peers if so). Never widen to the pod CIDR
- [ ] Confirm the ingress controller reaches `:6080` from its own pod namespace (`ingress-nginx`, or `kube-system` for Traefik) — update the `namespaceSelector` label if your controller namespace differs
- [ ] If the gateway or NodePorts route through a different source/SNAT path, fix the policy placeholders before onboarding

### 3. CoreDNS placement

- [ ] `kubectl -n kube-system get pods -l k8s-app=kube-dns -o wide` — note pod IPs vs node IPs. If CoreDNS is `hostNetwork` (e.g. some k3s setups), confirm the node-IP:53 egress rule is the one keeping DNS alive; if it is pod-network, confirm the `kube-system`/`kube-dns` selector rule works
- [ ] DNS still resolves with the default-deny policy applied (re-test after any pod restart)

### 4. No unintended NodePort / hostPort / LoadBalancer

- [ ] `kubectl -n computer-burst get svc,ingress` — seat Services are `ClusterIP` only; desktop Ingress exposes **novnc** `:6080` only (never `:8000`); no `NodePort`/`LoadBalancer` seats, no `hostPort`/`hostNetwork` in seat pods
- [ ] Host listeners: `ss -lntup` (or `nft list ruleset`) shows kube API `6443`, kubelet `10250`, etcd `2379/2380` and seat `:8000` **not** reachable from the public/tailnet face; only Caddy/ingress `:80/:443` (and loopback gateway `:9000`) are published
- [ ] `kubectl -n computer-burst get pods -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.hostNetwork}{"\t"}{.spec.containers[*].ports[*].hostPort}{"\n"}{end}'` shows no `hostNetwork`/`hostPort`

### 5. IPv6 posture

- [ ] `ip -6 addr` / `sysctl net.ipv6.conf.all.disable_ipv6` — if IPv6 is disabled on the host, the `::/0` rule is inert; keep it for portability
- [ ] If IPv6 is enabled: replace `2001:db8::/32` with the real IPv6 node/host CIDR, confirm private/link-local/loopback IPv6 (`fc00::/7`, `fe80::/10`, `::1`) are denied from a seat, and decide whether public IPv6 egress is allowed (or remove the `::/0` rule to deny all IPv6 egress)

### 6. Host firewall blocks node / kubelet / kube API

- [ ] Host firewall (ufw/nftables/firewalld/cloud security group) denies inbound `6443`, `10250`, `10255`, `2379`, `2380`, `10257`, `10259`, NodePort range `30000–32767` (and `8000`/`6083` if ever bound) from the public/tailnet face
- [ ] Verify from an external host **and** from inside a leased seat that kube API/kubelet/node paths are unreachable
- [ ] kubeconfig used by the gateway is scoped/dedicated to the burst namespace where possible (cluster-admin kubeconfig on the gateway is a known residual risk)

### 7. Image registry / pull strategy

- [ ] `SEAT_BURST_DESKTOP_IMAGE` (and phone image if enabled) is an explicit immutable tag/digest pulled from a registry the node can reach; local `apron-worker:local` + `imagePullPolicy: IfNotPresent` is a single-node node-local-image assumption only (valid only if the image was `ctr images import`ed on that node) — verify a fresh pod actually runs the intended digest
- [ ] Registry credentials (if private) are node-level/imagePullSecrets, not baked into the gateway or seat env
- [ ] Confirm the pulled image ends with `USER agent` (uid 1000) so the template's `runAsNonRoot` + `runAsUser: 1000` admission passes

### 8. Firefox works under the hardened securityContext

- [ ] Lease a shared-pool test seat → screenshot → open Firefox (`POST /v1/sessions/{id}/action` / lease begin path) → navigate to a public HTTPS page, type, scroll, screenshot again
- [ ] Watch (`vnc_url` + per-lease token) loads over the Ingress; x11vnc/Xvfb/XFCE healthy (`GET /health` ok)
- [ ] Check for seccomp/capability denials (`dmesg`, host audit/logs); park → acquire keeps the session; recycle destroys the pod and a `desk-warm-*` replacement appears
- [ ] If Firefox fails under `seccompProfile: RuntimeDefault` + dropped caps, do not silently loosen the whole fleet — fix the image/profile or hold onboarding
- [ ] Watch for CPU throttling under the new `limits.cpu: "2"` (Firefox + 10 fps `libx264` screen capture can pin 2 cores — if screenshots lag, raise the limit rather than dropping seccomp/caps)
- [ ] Watch for `ephemeral-storage` eviction mid-lease (`4Gi` desktop / `1Gi` phone covers recordings, screenshots and `/tmp`; exceeding it evicts the pod — raise the limit deliberately)

### 9. Docs & fallback

- [ ] `deploy/k3s/README.md` apply steps and placeholders matched to this host (node IP, node CIDRs, ingress namespace, `SEAT_BURST_NAMESPACE`)
- [ ] Any failed item → **hold shared-pool onboarding** and use the dedicated-stack escape hatch below

## Dedicated-stack escape hatch

Use this when the beta host cannot prove CNI NetworkPolicy enforcement (OrbStack/macOS, CNI ignores policy or `endPort`, source-IP assumptions don't hold), or when a customer needs stronger isolation than the shared pool.

- **Hold shared-pool onboarding** for that host — do not issue shared-pool tenant keys or advertise the hosted endpoint. Keep the host out of the shared pool until a real Linux k3s node with an enforcing CNI is verified.
- **Run one dedicated Compose stack per customer** on its own host (or isolated VM): default `docker-compose.yml` with **Compose workers** (`worker-1`/`worker-2` or per-customer worker services), a per-customer `WORKER_INVENTORY_FILE` inventory (public `vnc_url`s), per-customer `COMPUTER_API_TOKEN` / `TENANTS_PATH` / volumes, loopback-bound ports, and Caddy Host routes from [`deploy/hosted-caddy.example.caddyfile`](../deploy/hosted-caddy.example.caddyfile). Same `/v1` contract; no shared-pool tenants on that stack. Shared-host caveats still apply inside a stack (shared kernel, Compose bridge is one trust zone) — the dedicated host/stack is the isolation boundary.
- Steps: start from the [first bring-up](#first-bring-up) above but use `docker-compose.yml` (not `docker-compose.hosted.yml`) with the dedicated inventory, and [hosted.md](hosted.md) / [self-host-burst-prod.md](self-host-burst-prod.md) for Compose setup. Keep the worker `:8000` off the public face as usual.

## Server-side tenant provisioning

`POST /v1/admin/tenants` (Bearer `PROVISIONING_TOKEN`) creates a shared-pool PAYG tenant (`managed_by: "provisioner"`) and returns its agent `cwa_…` key (`api_key`) and server `svc_…` key (`server_key`) once; only their SHA-256 digests are written to `tenants.json` in structured `keys` entries (`kind: "agent"` / `"server"`, random `k_…` ids, `created_at`). Use it for `apron-web` signup instead of hand-editing tenants:

- **Scoped services:** the same token can start a top-up and read wallet/usage for a provisioned shared-pool tenant via `POST /v1/admin/tenants/{id}/topup`, `GET /v1/admin/tenants/{id}/wallet` and `GET /v1/admin/tenants/{id}/usage` — so `apron-web` does not need to store the customer key. These routes require `shared_pool: true` **and** `managed_by: "provisioner"`; unknown, non-shared-pool, or manually added shared-pool tenants return **404**. Top-up logs `provisioning audit action=topup tenant=<id> amount_cents=<n>` (no secrets). `apron-web` can instead call `GET /v1/wallet`, `GET /v1/usage`, `POST /v1/billing/topup` with the tenant's `server_key` (`svc_…`); server keys get **403** `key_scope` on every agent route (sessions, seats, workspaces, recordings, watch, system-info).
- **Key management:** provisioner-scoped key ops live at `GET/POST /v1/admin/tenants/{id}/keys`, `DELETE /v1/admin/tenants/{id}/keys/{key_id}` and `POST /v1/admin/tenants/{id}/keys/{key_id}/rotate` (same token/gate; list readable when the tenant is disabled, mutations 403 `tenant_disabled`). Issue either `agent` or `server`; use `POST …/keys {"kind":"server"}` to **recover a lost `apron-web` server key** and rotate server keys (including the last active one — the provisioner is the recovery path). Tenants manage their own agent keys with their `svc_…` key on `GET/POST /v1/keys`, `DELETE /v1/keys/{key_id}`, `POST /v1/keys/{key_id}/rotate`: svc can never list, issue, revoke, or rotate server keys. Listings return metadata only (`id`, `kind`, `label`, `created_at`, `revoked_at`); issue/rotate return plaintext once with `Cache-Control: no-store`; only SHA-256 digests are stored; unknown/revoked/cross-tenant key ids return **404**.
- **Env:** set a separate high-entropy `PROVISIONING_TOKEN` (never reuse `COMPUTER_API_TOKEN`; ops and tenant keys are rejected 401). Unset → **404**. Restrict the `/v1/admin/tenants` path subtree (including `/keys*`) at the proxy to the provisioner origin.
- **Mount:** writable **directory** (`./deploy/tenants:/etc/computer/tenants:rw` + `TENANTS_PATH=/etc/computer/tenants/tenants.json`); a single-file `:ro` mount fails atomically writes with `EROFS`/`EBUSY`. Registry has no path → **503** `provisioning_unavailable`.
- **Audit:** gateway logs `provisioning audit action=create tenant=… plan=… keys=<kind>:<key_id>:<8 hex chars>,… path=…`, `provisioning audit action=topup tenant=… amount_cents=…`, and key-management `keys audit action=key_issue|key_revoke|key_rotate actor=<svc|provisioning> tenant=… key=… kind=… fp=<8 hex chars>` (rotate logs `old_key`, `new_key`, `old_fp`, `new_fp`) — never plaintext keys, full hashes, or tenant rows with secrets. Rotate `PROVISIONING_TOKEN` by generating a new secret, updating `.env`, and recreating the gateway (`docker compose up -d --force-recreate gateway`); existing tenant keys keep working. If `apron-web` loses a tenant server key, list the tenant's keys and issue/rotate a `server` key with the admin routes; the old entry is soft-revoked (`revoked_at` kept for audit).
- **Revoke/rotate a key:** use the key-management endpoints (`DELETE`/`POST …/rotate` on `/v1/admin/tenants/{id}/keys/{key_id}` with `PROVISIONING_TOKEN`, or `/v1/keys/{key_id}` with the tenant's `svc_…` key for agent keys). Soft-revoke keeps the entry with `revoked_at` for audit and auth ignores revoked keys immediately (no gateway restart). For hand-added rows without `managed_by`, or manual fallback, edit `tenants.json` (set `"revoked_at": "<ISO timestamp>"` on the `keys` entry) and recreate the gateway — or set `"disabled": true` / `ABUSE_DISABLED_TENANT_IDS` to suspend the whole tenant (see **Kill a tenant**).

## Health / ready alerts

Unauthenticated probes (safe to scrape from the host or a private checker):

| Path | Expect | Meaning |
|------|--------|---------|
| `GET /health` | **200**, `"ok": true` | Process up; includes `free` / `leased` / `parked` / `workers` and `orphan_factory_handles` (failed seat teardowns still queued for retry/reconcile — alert if non-zero; they still count against `*_BURST_MAX` capacity) |
| `GET /ready` | **200**, `"ok": true` | ≥1 free seat **and** ≥1 healthy worker — will accept new leases |
| `GET /ready` | **503** | Full pool and/or no healthy worker — page capacity / workers |

Suggested check (also [`scripts/hosted-health-probe.sh`](../scripts/hosted-health-probe.sh)):

```bash
# Critical — gateway down
curl -sf --max-time 5 "$GW/health" >/dev/null || exit 2

# Warning — cannot accept new leases (full or unhealthy)
code=$(curl -s -o /tmp/ready.json -w '%{http_code}' --max-time 5 "$GW/ready")
# 200 = ok; 503 = alert (capacity or workers); else unexpected
```

### Alert matrix (beta)

| Signal | Severity | First action |
|--------|----------|--------------|
| `/health` fail ≥2m | **P1** | `docker compose ps`; gateway logs; recreate gateway if crashed |
| `/ready` 503, `healthy_workers: false` | **P1** | Worker healthchecks; `docker compose logs worker-1`; restart unhealthy worker |
| `/ready` 503, `free: 0`, workers healthy | **P2** | Capacity playbook — pool full (expected under load) |
| Sustained `leased` ≈ `workers` while customers 429 | **P2** | Raise `DESKTOP_BURST_MAX` / `DESKTOP_WARM_MIN`; dedicated/self-host stack: grow inventory; allowlist tenants: rebalance `seat_ids` |
| Tenant 429 `tenant_lease_cap` spikes | **P3** | Plan/cap — not infra failure; raise `max_concurrent_leases` (or `seat_ids` for reserved tenants) |
| 402 `insufficient_balance` spikes / low-balance warnings | **P3** | Customer wallet exhausted — billing, not infra; check `GET /v1/wallet` and top-up webhook delivery |
| Caddy / TLS errors on Watch | **P2** | Confirm loopback ports + Host routes; lease `vnc_url` hostnames |

Do **not** alert on `/ready` 503 alone during planned full utilization without a free-seat SLO. For beta, treat “health down” and “zero healthy workers” as pages; treat “free=0” as a capacity ticket unless it lasts beyond your advertised seat count.

Compose already healthchecks gateway `:9000/health` and each worker. Prefer probing the **public** `GATEWAY_PUBLIC_BASE` from outside the host so Caddy is in the path for API alerts; probe loopback for worker-only issues.

## Stripe webhook (wallet top-ups)

When wallet top-ups are enabled ([hosted.md](hosted.md) Billing / Prepaid wallet):

1. In Stripe Dashboard → Webhooks, endpoint  
   `https://<GATEWAY_PUBLIC_BASE host>/v1/billing/webhook`  
   Events: `checkout.session.completed`, **`checkout.session.async_payment_succeeded`** (delayed-payment wallet top-ups — see **Prepaid wallet ops**). Do not subscribe to subscription events — any other event type is logged and acknowledged with `{"ok": true, "ignored": "<type>"}` and never creates or modifies a tenant.
2. Copy the signing secret into `STRIPE_WEBHOOK_SECRET`. Endpoint must be reachable on **public HTTPS** (same Caddy path as the API).
3. Launch PAYG tenants are not created by Checkout: a server-side provisioner (`apron-web` signup) calls `POST /v1/admin/tenants` with `PROVISIONING_TOKEN` (writable tenants directory + hashed keys at rest), or ops adds a `shared_pool: true` (empty `seat_ids`) row to `tenants.json` by hand and recreates the gateway (runbook in [hosted.md](hosted.md) **Onboard a PAYG tenant**). The customer funds the tenant through `POST /v1/billing/topup`, or the provisioner starts the top-up with `POST /v1/admin/tenants/{id}/topup` (and reads wallet/usage at `GET /v1/admin/tenants/{id}/wallet` · `/usage`, and manages keys at `/v1/admin/tenants/{id}/keys*`) without storing the customer key (see **Prepaid wallet ops**). The gateway's billing routes only read `tenants.json`, so the invite-only `:ro` mount is fine when provisioning is unused.

Smoke (after a test top-up in Stripe test mode):

```bash
curl -s -H "Authorization: Bearer <tenant-key>" -H 'Content-Type: application/json' \
  -d '{"amount_cents": 2500}' "$GW/v1/billing/topup" | python3 -m json.tool
# Complete Checkout in the browser → Stripe posts checkout.session.completed →
# GET "$GW/v1/wallet" shows the credited balance.
```

## Prepaid wallet ops

When `WALLET_ENABLED=1` ([hosted.md](hosted.md) **Prepaid wallet (PAYG)**) the gateway keeps a second append-only ledger beside usage:

| Item | Where |
|------|-------|
| Wallet ledger | `$USAGE_DIR/wallet.jsonl` (same dir as `usage.jsonl`: `USAGE_DIR`, else `$POOL_STATE_DIR/usage`; Compose volume `/data/usage`) |
| Usage ledger | `$USAGE_DIR/usage.jsonl` — charging prices this report; `USAGE_ENABLED=1` is required or nothing is charged |
| Reads | `GET /v1/wallet` — ops summary of every tenant with ledger activity; `?tenant_id=` for one tenant, `recent_limit` 1–200; provisioner-scoped `GET /v1/admin/tenants/{id}/wallet` for a provisioned shared-pool tenant |
| Charge cycle | reaper thread, at most once per `WALLET_CHARGE_INTERVAL_SEC` (default 60 s; reaper ticks every 15 s) |
| Top-up checkout | `POST /v1/billing/topup` (customer key only, `amount_cents` 100..100000) → Stripe Checkout `mode=payment`; provisioner-scoped `POST /v1/admin/tenants/{id}/topup` (`PROVISIONING_TOKEN`) for a provisioned shared-pool tenant |

### Ledger rows

One JSON object per line with a signed integer `amount_micro_usd` (`1 USD = 1_000_000`; `1 cent = 10_000`) and a ledger-unique `idempotency_key`:

| Kind | Sign | Key shape | Carries |
|---|---|---|---|
| `topup` | `+` | `topup:stripe:<checkout session id>` | `stripe_session_id`, `stripe_payment_intent` |
| `charge` | `≤ 0` | `charge:<tenant>:<period_end ISO>` | `period_start` / `period_end`, `billable_active_sec`, `billable_parked_sec`, `storage_bytes`, `breakdown` (micro-USD per component) |
| `adjust` | either | ops-chosen (e.g. `adjust:<ticket>`) | `reason`, `actor` |

Balance = sum of the tenant's rows (negatives allowed — they block new leases). Corrupt/invalid lines are skipped with a warning; an unreadable ledger fails closed (**503** `wallet_unavailable` on the lease gate and `GET /v1/wallet`). **Append-only:** never hand-edit rows to change a balance — use an `adjust` row.

### Cursor

The charge cursor is the tenant's latest `charge` `period_end`; before the first charge it is the tenant's earliest wallet event (usage from before the tenant ever had a wallet is never back-filled). A zero-priced window writes no row, so the cursor stays put and the next window re-covers the idle span. If charges stop for an active tenant, check the gateway log for `wallet charge failed tenant=…` (per-tenant failures are logged and the cycle continues) and that not all `WALLET_RATE_*` are `0` (`wallet enabled but all WALLET_RATE_* are 0` is logged at boot).

### Failed webhook / missed credit

| Case | What happens | Recovery |
|---|---|---|
| Webhook arrived while `WALLET_ENABLED` was unset | **503** `wallet_disabled` — Stripe retries, then stops | Enable the wallet, then replay the event from Stripe Dashboard → Webhooks |
| Unknown tenant / bad metadata | **400** — retries, then stops | Fix `TENANTS_PATH` / include the tenant, replay; or credit manually with an `adjust` row |
| Paid session, event never delivered | No `topup` row | Find the Checkout session in Stripe and replay the event; if it predates the endpoint, append a manual `adjust` (keep the session id in the reason/key) |
| Duplicate / replayed event | `{"ok": true, "credited": false}` (idempotent, no double credit) | None |
| Delayed payment method (unpaid at `checkout.session.completed`) | No credit until `checkout.session.async_payment_succeeded` arrives | Ensure the webhook subscription includes the async event, then replay it |
| Non-top-up `checkout.session.*` event | Ignored: `{"ok": true, "ignored": "<type>"}`, no tenant created or changed | None |

### Manual `adjust` (credit / debit)

No admin route or CLI exists for adjustments; the `adjust` event kind is for ops use with Python on the gateway host (run from the gateway code dir — `/opt/gateway` in the image, `cd gateway` locally — so `wallet` imports). **Stop the gateway first** — the ledger lock is in-process, so an external writer could race the idempotency check:

```python
from datetime import datetime, timezone
from wallet import WalletEvent, WalletLedger, usd_to_micro_usd

wallet = WalletLedger("/data/usage")  # = $USAGE_DIR (or WalletLedger.from_env() with WALLET_ENABLED=1)
wallet.append(WalletEvent(
    ts=datetime.now(timezone.utc),
    kind="adjust",
    tenant_id="t_123",
    amount_micro_usd=usd_to_micro_usd("25.00"),  # negative to debit
    idempotency_key="adjust:INC-1234",           # unique; replay-safe
    reason="Stripe top-up cs_live_... credited manually",
    actor="ops@apron",
))
```

Use a negative amount to debit (e.g. reversing a bad credit). The key must be unique for the life of the ledger; a repeated key is a no-op. A positive adjustment also counts as wallet activity for the lease gate (see caveats).

### Low balance

`GET /v1/wallet` logs `wallet low balance tenant=… balance_micro_usd=… threshold_micro_usd=…` when a tenant reads a balance below `WALLET_LOW_BALANCE_USD` (default `1.00`) and returns `low_balance: true`. New leases are refused with **402** `insufficient_balance` when the balance is below `WALLET_MIN_LEASE_RESERVE_USD` (or `<= 0` when the reserve is `0`); running leases are not killed. Watch for `wallet ledger enabled path=…` at boot to confirm charging is on.

### Known caveats

- **Single-writer ledger, blocking read on the async webhook:** `wallet.jsonl` assumes one gateway writer (same as the usage ledger). `billing_webhook` is `async` but `credit_wallet_topup` → `wallet.append` does a blocking full-file dedupe read under the ledger lock on the event loop — a large ledger briefly stalls other requests. Multi-replica gateways need a shared store first (see [metering-plan.md](metering-plan.md) §9).
- **Activity-based gating vs plan flip:** the lease gate enforces any `shared_pool` tenant *and* any tenant that has **any** wallet row, so moving a tenant from PAYG to an allowlist plan does **not** un-gate it. To un-gate a non-shared tenant, credit the balance above the reserve (manual `adjust`); only as a last resort (the ledger is append-only — never hand-edit to change a balance) remove that tenant's rows from `wallet.jsonl` while the gateway is stopped. A tenant with no wallet rows is never gated.
- **Per-tenant `parked_ttl_sec` vs plan flip:** the TTL is resolved at lease/acquire time and stored on the slot, so a tenant/plan TTL change applies to new leases; already-parked seats keep the TTL they were parked with until recycled.
- **Storage charges are 0:** the usage `snapshot_storage` producer is not wired into the reaper yet, so `storage_bytes` on charge rows is `0`. Rates are estimates until numeric `WALLET_RATE_*` values are set.
- **Zero-reserve default:** `WALLET_MIN_LEASE_RESERVE_USD` defaults to `0` (= refuse only at balance `<= 0`); set it to at least a minute of the desktop rate in production.

## Kill a tenant (abuse)

Instant deny without waiting on Stripe:

1. Set `"disabled": true` on the tenant in `tenants.json` and recreate the gateway (hand edits are read on boot; there is no live reload trigger), **or**
2. Set `ABUSE_DISABLED_TENANT_IDS=cus_…,other_id` and recreate gateway.

Customer Bearer → **403** `tenant_disabled`. Ops token still works. Provisioner top-ups (`POST /v1/admin/tenants/{id}/topup`) are also refused **403** `tenant_disabled` for disabled/killed tenants, while provisioner wallet/usage reads stay available. Billing webhooks never suspend or modify tenants; the kill switch is the only disable path.

Rate-limit spikes: lower `ABUSE_RATE_LIMIT_*` or investigate; Watch bandwidth is Caddy/LB, not the gateway.

## Capacity playbook

Hosted launch capacity = **k3s single-use desktop seats** only: `DESKTOP_BURST_MAX` (total capacity = warm floor + leased + parked) + `DESKTOP_WARM_MIN` (pre-warmed replacements) + per-tenant **`max_concurrent_leases`**. Shared-pool PAYG tenants claim only factory-spawned seats (never static inventory or phones); each seat is destroyed on recycle / parked-idle TTL and the warm floor spawns a replacement, so `DESKTOP_BURST_MAX` is the ceiling on total live factory seats (floor + active + parked). With `WALLET_ENABLED=1` new leases are gated by the prepaid wallet (`402 insufficient_balance`). Per-tenant `seat_ids` allowlists are an ops option for reserved tenants; billing never auto-claims seats.

### Read the room

```bash
# Ops token — all seats
curl -sf -H "Authorization: Bearer $COMPUTER_API_TOKEN" "$GW/v1/seats" | python3 -m json.tool
curl -sf "$GW/ready" | python3 -m json.tool
```

| Symptom | Likely cause | Action |
|---------|--------------|--------|
| Agent **503** `no free … workers` | No claimable seat (allowlist tenant: `seat_ids` all leased/parked or unhealthy; shared-pool: no free factory seat and burst ceiling `DESKTOP_BURST_MAX` reached) | Wait park TTL, recycle idle parked, check failed spawns, raise `DESKTOP_BURST_MAX` / `DESKTOP_WARM_MIN` |
| Agent **429** `tenant_lease_cap` | Hit `max_concurrent_leases` | Raise cap (≤ claimable seats) or free their sessions |
| `/ready` 503, `free: 0` | Fleet saturated | Raise `DESKTOP_BURST_MAX` / `DESKTOP_WARM_MIN`; dedicated/self-host stack: add Compose workers + inventory; allowlist tenants: also update `seat_ids` |
| One tenant starves others | Shared pool exhausted or uneven allowlists | Raise `DESKTOP_BURST_MAX` / `DESKTOP_WARM_MIN`; reserved tenants: rebalance `seat_ids`; keep ops token for Desk intervention |

### Grow a desktop seat (checklist)

- **Shared-pool hosted (k3s-only):** raise `DESKTOP_BURST_MAX` (total capacity) and/or `DESKTOP_WARM_MIN` (warm floor) and recreate the gateway — nothing tenant-side; the factory spawns the new seats. Do not add Compose workers to the shared-pool host.
- **Dedicated / self-host / reserved-allowlist stack (Compose):**
  1. Add Compose worker service (or scale pattern) with loopback noVNC port.
  2. Append seat to inventory JSON (`id`, `url` internal, public `vnc_url`).
  3. Caddy Host route → new loopback port.
  4. Reserved/allowlist tenants: add `id` to the tenant’s `seat_ids` (and bump `max_concurrent_leases` if the plan allows).
  5. Recreate gateway; confirm `GET /v1/seats`.

### Park vs recycle under pressure

- **Park** (soft `DELETE`): keeps the desktop seat (k3s pod stays alive for the same tenant/session); still counts toward tenant concurrent cap.
- **Recycle**: wipe + free for static inventory; for factory seats (k3s lease-burst and warm-floor) the pod is **destroyed** and the warm floor spawns a fresh replacement — use for stuck/idle seats when you need capacity back now (`POST …/recycle` or `DELETE ?recycle=true`).

Parked-idle sweeper (`PARKED_TTL_SEC`, or a tenant's `parked_ttl_sec` / plan default) returns static inventory seats to **free** after reset, and **destroys** single-use factory seats (burst + warm-floor) before the floor replaces them. `parked_ttl_sec: 300` on a tenant recycles as the 300 s free grace ends, with no parked billing.

### Workspace seat-state snapshots (`preserve_state`)

When a tenant leases with `preserve_state: true` (desktop + `workspace_id`), the gateway snapshots the Firefox profile into the workspace's reserved `seat-state/` blob on recycle and on the parked-idle sweep. Operational notes:

- `SEAT_STATE_MAX_BYTES` (default `134217728` = 128 MiB; Compose + `.env.example`) caps each snapshot. Keep it **below** `WORKSPACE_MAX_BYTES` (default 256 MiB): snapshot bytes count toward workspace `bytes` / `WORKSPACE_MAX_BYTES` and the tenant byte quota, so an oversized value can consume a workspace's whole budget. Typical snapshots are a few MiB — cache-like profile data (favicons, suggest, cert-revocation cache, Remote Settings IDB, OpenH264 plugin) is excluded from export; cookies/logins/history/site storage are kept.
- Export errors never block freeing the seat: HTTP recycle reports `seat_state_exported: false` + `seat_state_error`; parked-idle sweep failures are logged only and leave the previous snapshot in place. Watch gateway logs for `seat state export failed` / `seat state restore failed`.
- Cleanup: `DELETE /v1/workspaces/{id}` removes the snapshot with the workspace prefix; the workspace TTL sweep (`WORKSPACE_TTL_SEC`, default 7 days) removes it together with the workspace. `fork` copies it (same tenant) and counts its bytes in the fork total.
- Snapshots contain plaintext cookies/logins for the workspace lifetime — see [hosted-security.md](hosted-security.md). Delete workspaces used for restore tests after inspecting them (or rely on `WORKSPACE_TTL_SEC`); `DELETE /v1/workspaces/{id}` removes the snapshot immediately.

## Recordings backup / restore

Journals are **not** video: `meta.json`, `events.jsonl`, `frames/*.png`, plus `_sessions/{session_id}.json` index. TTL (`RECORDING_TTL_SEC`, default 7d) deletes expired objects via the gateway sweeper — backups are for operator error / disk loss inside that window, not long-term archive.

### What to back up

| Backend | Critical | Optional |
|---------|----------|----------|
| `local` | Volume `gateway_recordings` (or `RECORDING_DIR`) — especially `**/meta.json`, `**/events.jsonl`, `_sessions/` | `frames/` (large; skip if meta+events enough for audit) |
| `s3` | Bucket versioning / provider snapshot on `{RECORDING_S3_PREFIX}/` | Same; frames dominate size |

Also back up **config**: `tenants.json`, inventory JSON, `.env` (secrets store — not git), and the `$USAGE_DIR` ledgers (`usage.jsonl`, `wallet.jsonl` — prepaid balances exist only here). See **Ledger + tenants backup / restore** below for the tested procedure.

### Backup (local volume)

[`scripts/recording-backup.sh`](../scripts/recording-backup.sh) copies metadata (+ optional frames) from the Compose volume or a host path:

```bash
# Metadata-only tarball (default)
./scripts/recording-backup.sh --out /var/backups/cwa-recordings

# Include PNG frames
./scripts/recording-backup.sh --out /var/backups/cwa-recordings --frames
```

Schedule daily via cron/systemd while TTL is 7d (retention of tarballs can be shorter than product TTL).

### Backup (S3 / R2)

Prefer bucket **versioning** + lifecycle aligned with `RECORDING_TTL_SEC`. Cross-account/region replication is optional for beta. Do not rely on gateway process backups for object storage — protect the bucket.

### Restore

**Local**

1. Stop gateway writes: `docker compose stop gateway` (or scale to 0).
2. Extract tarball into the recordings root (Compose volume mount target or `RECORDING_DIR`).
3. Ensure `_sessions/{id}.json` and `t/{tenant}/{id}/meta.json` are both present for each session you care about — list/get resolve via the index.
4. `docker compose start gateway`; `GET /v1/recordings` with ops or tenant key.

**S3**

1. Restore objects under the same `RECORDING_S3_PREFIX` (including `_sessions/`).
2. Point gateway at the same bucket/prefix; no local volume required.
3. Confirm one known `session_id` via `GET /v1/recordings/{id}`.

### Integrity notes

- Restoring **meta + events** without frames still lists the recording; frame GETs 404 for missing PNGs.
- Restoring frames without `_sessions` index leaves orphans until you rebuild index entries (`{"tenant_seg":"…","session_id":"…"}`) or re-list only finds legacy flat layouts.
- TTL sweep will delete restored journals whose `expires_at` / age is past TTL — bump TTL or rewrite meta expiry before start if you need a longer hold after restore.

## Ledger + tenants backup / restore (money state)

Three files hold state that cannot be recomputed:

| File | Contents | Why it matters |
|------|----------|----------------|
| `tenants.json` (`TENANTS_PATH`) | Tenant rows, hashed `agent`/`server` keys (`revoked_at`), entitlements (`shared_pool`, `max_concurrent_leases`, `parked_ttl_sec`, `max_recording_bytes`, `seat_ids`), `managed_by` | Customers lose access and entitlements |
| `wallet.jsonl` (`$USAGE_DIR`) | Append-only prepaid ledger: top-ups, usage charges, adjustments (integer micro-USD, `idempotency_key` per event) | **The prepaid balance exists only here** — losing it loses real money |
| `usage.jsonl` (`$USAGE_DIR`) | Append-only usage events; `GET /v1/usage` and wallet charging price from this | Charges become unauditable / wrong |

The ledgers are single-writer append-only JSONL on a Docker volume. **Quiesce the gateway before copying** (`docker compose stop gateway`, or a window with no billing activity) so a half-written line is never captured.

### Backup

[`scripts/ledger-backup.sh`](../scripts/ledger-backup.sh) snapshots all three into a timestamped directory and **verifies** the snapshot (JSON parse of `tenants.json`, every JSONL line) before reporting success — a torn line fails the script non-zero.

```bash
./scripts/ledger-backup.sh --out /var/backups/cwa-ledgers \
  --tenants ./deploy/tenants/tenants.json \
  --usage-dir /path/to/usage      # or set TENANTS_PATH / USAGE_DIR / POOL_STATE_DIR
```

Exit codes: `0` ok · `2` missing source / nothing backed up · `3` usage error. A corrupt source fails non-zero and leaves no snapshot behind.

Missing optional ledgers are skipped with a notice; the snapshot lists every file with its `sha256`. Schedule daily (same backup host/secrets store as `.env` — `tenants.json` holds hashed keys, not plaintext).

### Restore

1. **Stop the gateway** (`docker compose stop gateway`) so the ledgers have no writer.
2. Copy the snapshot files into place:
   - the snapshot's `tenants.json` over the **file** named by `$TENANTS_PATH` (hosted Compose: `./deploy/tenants/tenants.json` inside the writable tenants directory),
   - `wallet.jsonl` and `usage.jsonl` → `$USAGE_DIR` (Compose volume `/data/usage`).
   Preserve ownership/permissions of the existing files; **never hand-edit `wallet.jsonl`** to change a balance — it is append-only.
3. Start the gateway (`docker compose start gateway`).
4. Verify:
   - **Wallet:** `GET /v1/wallet` (tenant `svc_…`/`cwa_…` key) or `GET /v1/admin/tenants/{id}/wallet` (`PROVISIONING_TOKEN`) — balance, `cursor` and `recent` rows match the pre-backup values.
   - **Usage:** `GET /v1/usage?from=…&to=…` matches the pre-backup report for the same window.
   - **Tenants:** `GET /v1/keys` (tenant `svc_…` key) lists the same key metadata; a known active key still authenticates; a **revoked** key still returns 401; tenant entitlement fields (`shared_pool`, limits) are unchanged.
   - **Idempotency:** a re-delivered Stripe top-up webhook (`wallet.jsonl` idempotency key already seen) does **not** credit twice.

### Automated round-trip

`gateway/tests/test_ledger_backup_restore.py` exercises the procedure in CI: it builds a tenant + wallet (top-up + charge) + usage ledger, runs `scripts/ledger-backup.sh`, restores into a fresh directory, and asserts the tenant key still authenticates (revoked key still denied), the wallet balance / last-charge cursor are identical, re-appending a seen idempotency key is a no-op, and the usage report is identical. It also asserts a torn JSONL line makes the backup fail non-zero.

### Gate sign-off — recorded run

> **Not recorded yet.** The launch gate (item 7 of `.pi/plans/isolation-beta-signoff.md`) requires one restore run on the beta host with the date, host, commands and verification output recorded here before onboarding the first paying customer.

## Security rehearsals (launch gate)

Launch-gate item 6: prove the secret scan, the exposure/port check and the token
rotation drills work before onboarding — and record the run.

### 1. Secret scan (CI)

- External secret scanning: the GitGuardian GitHub app check (if installed on the repo).
- [`scripts/secret-scan.sh`](../scripts/secret-scan.sh) is the in-repo lightweight scan (no external
  tooling): live credential prefixes (`sk_live_…`, `rk_live_…`, `whsec_…`, `pck_…`,
  `ghp_…`/`gho_…`/`ghs_…`/`ghu_…`/`ghr_…`, `github_pat_…`, `AKIA…`, PEM private-key blocks,
  `cwa_…`/`svc_…` tenant keys) across tracked files. It excludes tests, fixtures, docs
  (`*.md`, `docs/`), `*.lock`, `package-lock.json`, `*.env.example`, and itself; `.github/`
  IS scanned. Findings print `file:line` only — never the matched secret content.
- CI runs it in the `compose-security` job. Local run: `bash scripts/secret-scan.sh`.
- A finding means a live credential was committed: rotate it first, then purge history.

### 2. Exposure / port check

- [`scripts/hosted-reachability-check.sh`](../scripts/hosted-reachability-check.sh) runs the
  worker-control port check on the compose files, requires every published port in
  `docker-compose.hosted.yml` (and `docker-compose.override.yml`, if present) to be
  loopback-bound, and fails if any k3s manifest uses `hostNetwork: true`, `hostPort`,
  `NodePort` or `LoadBalancer`.
- CI runs it in the `compose-security` job. Local run: `bash scripts/hosted-reachability-check.sh`.
- **External reachability (live):** from a machine *outside* the host, probe the public
  names — only Caddy/ingress `:80/:443` should answer. Example:

  ```bash
  # 1) Public HTTPS should answer (200/401/... = reachable, expected).
  for h in desk.hsv cu-gateway.hsv; do
    curl -sS -o /dev/null -w "%{http_code} %{remote_ip} $h\n" "https://$h/health" || echo "UNREACHABLE $h"
  done
  # 2) Worker control must NOT answer from outside. curl exit 7 (refused) or
  #    28 (timeout) = good; any HTTP response = FAIL.
  for h in desk.hsv cu-gateway.hsv; do
    for scheme in http https; do
      code="$(curl -sS -o /dev/null --max-time 3 -w "%{http_code}" "${scheme}://${h}:8000/health")" && {
        echo "FAIL: ${scheme}://${h}:8000 answered (HTTP $code)"; exit 1; }
      rc=$?
      if [[ $rc -ne 7 && $rc -ne 28 ]]; then
        echo "NOTE: ${scheme}://${h}:8000 curl exit $rc (DNS/other error) — check manually"
      fi
    done
  done
  echo "OK: worker control not reachable from outside"
  ```

  Record the probe output with the sign-off below.

### 3. Token rotation drill

Three separate credentials; rehearse each and record the result:

| Credential | Where | Rehearsal |
|---|---|---|
| Ops token `COMPUTER_API_TOKEN` | host `.env` / secret store | Set a new value, `docker compose up -d --force-recreate gateway`, confirm old token now 401 and new token works on `GET /v1/seats`; update Desk/ops clients |
| Provisioning token `PROVISIONING_TOKEN` | host `.env` / secret store | Prereqs: tenancy enabled, writable tenants **directory** mount (single-file `:ro` → 503 `provisioning_unavailable`), token distinct from ops/tenant keys (reuse → 503 `provisioning_misconfigured`). Set a new value, recreate gateway; confirm the **old token returns 401** (404 means the token is unset/tenancy off — a misconfiguration, not a successful rotation), the new token can `POST /v1/admin/tenants` (create a throwaway tenant), and clean up by soft-revoking its keys via `DELETE /v1/admin/tenants/{tenant_id}/keys/{key_id}` and disabling it (`"disabled": true` in `tenants.json` + gateway recreate — there is no tenant delete endpoint) |
| Tenant keys (`cwa_…` / `svc_…`) | `tenants.json` (hashed) | Tenant `svc_…` key rotates an `agent` key via `POST /v1/keys/{key_id}/rotate` → old key 401 immediately, new key works; provisioner rotates a `server` key via `POST /v1/admin/tenants/{tenant_id}/keys/{key_id}/rotate`; `GET /v1/keys` shows the revoked entry for audit |

See `docs/hosted-security.md` **Token rotation** for full procedures.

### 4. Rehearsal record

> **Not recorded on the beta host yet.** Fill in date, host, commands and output for each
> drill before the launch sign-off (item 6 of `.pi/plans/isolation-beta-signoff.md`).

| Drill | Date | Host | Result / findings |
|---|---|---|---|
| Secret scan (CI + local) | | | |
| Exposure/port check (static + external probe) | | | |
| Ops token rotation | | | |
| Provisioning token rotation | | | |
| Tenant key rotation | | | |

## Beta exit checklist

Before calling hosted beta “ops-ready”:

- [ ] Public `/health` + `/ready` probed on a schedule (script or uptime checker)
- [ ] Deploy + upgrade + rollback exercised once on the real host
- [ ] Capacity playbook understood (503 vs 429)
- [ ] Recording backup job exists (local cron or S3 versioning)
- [ ] Wallet + usage ledger backups exist (`$USAGE_DIR/usage.jsonl`, `wallet.jsonl`) — use `scripts/ledger-backup.sh` (see **Ledger + tenants backup / restore**)
- [ ] Worker `:8000` not on the public face; only gateway + Watch via proxy  
- [ ] `scripts/hosted-security-check.sh` passes (compose + override)  
- [ ] Ops / tenant token rotation exercised once — [hosted-security.md](hosted-security.md)
- [ ] `deploy/k3s/network-policy.yaml` applied with host placeholders; seat pods default-deny; live negative isolation test recorded (CNI enforcement proven)
- [ ] Host go/no-go checklist above completed and signed off; dedicated-stack escape hatch ready if any item fails
- [ ] Hardened Job templates verified (no SA token, non-root desktop, drop ALL, seccomp RuntimeDefault, limits; Firefox works)
