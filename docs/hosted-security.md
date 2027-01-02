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
   gateway :9000                    Watch `:6080` per desktop seat
   Bearer + /v1                     per-lease view token, view-only
         |                           (control code entered in overlay)
   Compose network (computer_internal)
         |
   worker :8000  (desktop/phone control — never publish)
```

| Surface | Public? | Auth |
|---------|---------|------|
| Gateway `/v1` | Yes (via proxy) | Bearer (ops, agent `cwa_…` key, or scoped server `svc_…` key) |
| Gateway `/admin` (admin UI shell + guarded actions) | Yes (via proxy) | **Public static shell — no data or token**; Bearer entered in the browser, kept in `sessionStorage`, sent only to same-origin `/v1`; actions use existing `/v1` auth/tenant checks; CSP applied; disable with `ADMIN_UI=0` |
| Gateway `/health` `/ready` | Yes (probes) | None (no secrets) |
| Billing webhook | Yes | Stripe signature |
| Desktop Watch (noVNC `:6080`) | Yes (via proxy) | **Per-lease view token** (`?token=…`) on wrapper, status/control, and WebSocket; **view-only by default**; interaction needs an armed one-time control code |
| noVNC static JS/CSS assets | Yes (via proxy) | Tokenless (ES modules cannot carry the query; no seat data) |
| Phone Watch (scrcpy-web `:6083` / cloud vendor `watch_url`) | Yes (via proxy) | Static URL / vendor-controlled — **no per-lease token yet** (follow-up gap); treat as sensitive |
| Worker `:8000` / phone `:8003` | **No**; spawned k3s seats also require `X-Apron-Seat-Token` | Internal Compose DNS only; k3s seat pods are default-deny NetworkPolicy (gateway node IP → `:8000` only) |
| k3s seat pods (shared-pool) | Watch `:6080` via Ingress controller only; pod/service/cross-seat traffic denied by NetworkPolicy (when the CNI enforces it — see go/no-go) | Per-lease view token + `X-Apron-Seat-Token`; NetworkPolicy is defense-in-depth, enforcement must be proven live on the host |

## Desktop Watch auth (noVNC)

This replaces the old “URL knowledge” model for desktop seats:

- **Per-lease view token.** A leased desktop's `vnc_url` carries `token=…&expires_at=…` (minted on fresh lease / `acquire` / reattach; the worker rejects it past the absolute expiry). It is revoked on park, recycle, lease-TTL expiry, and the parked-idle sweep — active viewer WebSockets are dropped and the page shows `Lease ended`. Free/parked `/v1/seats` entries are tokenless. `LeaseResponse` also returns `vnc_token` / `vnc_token_expires_at`.
- **Per-seat control token.** Spawned k3s seats get a distinct random `APRON_SEAT_TOKEN` (gateway-minted per spawn, injected via the Job template). The worker rejects all internal routes except `GET/HEAD /health` and `/ready` without a matching `X-Apron-Seat-Token`, closing the SNAT hole where gateway traffic appears to come from the node IP and any pod could otherwise reach a peer seat's `:8000`. The token is a cross-seat boundary, not an intra-seat secret (tenant code in its own pod can read it); it dies with the single-use pod, and static Compose/self-host seats stay tokenless. Never logged; never exposed via `/v1/seats`; stored in the pool-state snapshot (`$POOL_STATE_DIR/leases.json`) for restart adoption, so treat that volume/backups as secret-bearing.
- **Secret handling.** Treat `vnc_url`, `vnc_token`, and any control code as secrets: never log them or paste them into shared channels. Gateway and watch-server logs redact token query values; **proxy/ingress access logs (Caddy access log, ingress-nginx URI logs) can still record `?token=`** — restrict log access or disable URI logging on Watch hostnames. This leaks a *view* capability only (never control), and the token dies with the lease.
- **View-only by default.** x11vnc starts with `-viewonly`. The view token cannot enable control; there is no “button the view token can click”.
- **Control is arm → code.** `POST /v1/sessions/{id}/watch-control` (`Authorization: Bearer`, same tenant/session checks as the lease) *arms* an 8-char one-time code (default 300 s control TTL, unused code expires in 600 s). The gateway stores/pushes only the SHA-256 hash and returns the plain code **once**. The human enters it in the Watch overlay; the watch server validates it (single-use, TTL, rate-limited on failed attempts), enables interaction for the TTL, and auto-reverts to view-only on timeout, release, or lease end. Arm, disable, activation, failed attempts, release, and auto-revert are audit-logged (the plain code never is).
- **Lease end terminates viewers.** Revoke/rotate/expiry closes active viewer sockets; an old link opened later serves a friendly `Lease ended` page (200, not a raw 403), and the WebSocket handshake rejects invalid/expired tokens with 403 `watch_ended`.
- **Tokenless static assets.** NoVNC JS/CSS under `/usr/share/novnc` stay served without a token (the wrapper, `/session/watch/*`, and `/websockify` are gated). They carry no seat data.
- **Caddy `forward_auth` is optional hardening**, not the core fix — worker-enforced tokens work on localhost Compose where no proxy is in the path. If you add it, keep the `?token=` query intact.
- **`VNC_VIEWONLY=0`** is a dev/self-host opt-out that starts x11vnc interactive by default. Token auth still applies, but a view token then controls the seat — do **not** set it on a hosted fleet.
- **Phone gap (follow-up).** Physical scrcpy-web (`:6083`) and cloud vendor `watch_url` are unchanged: no per-lease token, no lease-end termination. Treat them as sensitive static URLs; do not expose them cross-tenant.

## Admin UI (`/admin`)

`/admin` serves a static dashboard shell (`gateway/admin/index.html` + `app.js` + `styles.css`, no build, no third-party scripts/fonts) with read views and guarded actions (workspace fork/delete, session recycle, watch-control arm/disable) that call the same public `/v1` endpoints. Details: [admin-ui.md](admin-ui.md).

- **Public, no data.** The shell HTML contains no token, inventory, tenant, or seat data, so serving it on the public face is not a leak. `/admin*` serves only an exact asset whitelist (traversal → 404) and is disabled entirely with `ADMIN_UI=0` (or `false`/`off`).
- **Token stays in the browser.** The operator pastes a Bearer token; it is kept in `sessionStorage` (cleared on Sign out / tab close) and sent only as an `Authorization` header to same-origin `/v1/...` — never in URLs, cookies, or server sessions; never logged. Browser-XSS is the residual risk, mitigated by strict CSP (`script-src 'self'; style-src 'self'; connect-src 'self'; media-src 'self' blob:`), no inline script/style, no third-party deps, and DOM `textContent`-only rendering (no `innerHTML` with API data).
- **Scoping comes from `/v1`.** Tenant keys see the seats their entitlement allows (shared-pool PAYG: the whole pool; allowlist: `seat_ids`) and act only on their own sessions/workspaces/recordings; the ops token sees and can act on everything and bypasses per-tenant abuse rate limits — keep ops tokens with operators. The UI never adds a write path or bypasses `/v1` auth/tenant checks. `vnc_url` is masked by default (Reveal/Copy/Open only); the `seat_state` snapshot blob is never served (metadata only) and `.seat-state/...` is never fetched; artifact/frame/video downloads use Bearer `fetch` → Blob, not URL tokens.
- **Guarded actions.** Destructive actions require explicit confirmation (workspace delete requires typing the exact id; recycle/disable default-focus Cancel; buttons disable while pending). No CSRF token is needed because the Bearer header is not ambient. Watch-control arm returns a **one-time control code** shown once in a modal; the UI never persists it (`sessionStorage`/`localStorage`, URL/hash, logs) and clears it when the dialog closes or the view changes; view-only remains the default until the code is entered in the Watch overlay. `ADMIN_UI=0` disables the entire UI (shell, reads, and actions).
- **Caddy** `reverse_proxy` for the gateway already covers `/admin`; optional proxy auth / IP allowlist remains compatible. Disable with `ADMIN_UI=0` if the UI should not be reachable at all.

## Tenant isolation (review)

Hosted mode is **soft isolation** on one gateway process:

| Layer | What you get | What you do not get |
|-------|--------------|---------------------|
| API | Tenant-scoped keys + session/recording/workspace ownership (cross-tenant → **404**); shared-pool PAYG tenants claim only factory-spawned k3s desktop seats (static inventory and phones → **404**/503); optional `seat_ids` allowlist for reserved tenants | Separate VPC / network namespace per customer |
| Seats | Hosted shared pool = **k3s-only single-use desktop seats** (`docker-compose.hosted.yml`, empty inventory, no Compose workers): one pod per tenant-held session, kept across park → acquire, destroyed on recycle / parked-idle TTL, warm floor replaces; per-seat default-deny NetworkPolicy (ingress only gateway → `:8000` and ingress controller → desktop `:6080`; egress only DNS + public internet with private/metadata/tailnet/cluster/node ranges excluded, DNS/5353 port-scoped out of public egress); hardened Job templates (no SA token, non-root desktop user, drop ALL caps, no privilege escalation, seccomp RuntimeDefault, cpu/memory/ephemeral-storage limits) + per-lease `X-Apron-Seat-Token`; allowlist/self-host tenants may claim their static inventory (no NetworkPolicy; Compose bridge is one trust zone) | Shared host kernel (no VM boundary); NetworkPolicy is only as strong as the CNI that enforces it (must be proven live on the beta host) and public egress is a tested private/metadata denylist, not a domain allowlist or egress proxy; phone image still runs as root |
| Recordings | Tenant-scoped list/get; S3 prefix `t/{tenant_id}/` | Crypto isolation between tenants on one disk |
| Seat snapshots | Tenant-scoped workspace blob (`preserve_state`); never served by artifact routes | Encryption at rest (plaintext Firefox profile for the workspace TTL) |
| Billing | Key issued per tenant; prepaid wallet + `402 insufficient_balance` lease gate for PAYG | Automatic purge of all worker state on key rotate |

Seat allowlists (`seat_ids`) are an optional control for reserved tenants and ops pinning — not part of the launch PAYG isolation boundary; quotas, rate limits and wallet gating apply to shared-pool tenants. Phones (cloud + physical) are excluded from the shared-pool beta.

**Shared-pool seat lifecycle (launch gate):** shared-pool tenants cannot claim static Compose inventory (including free `seat_id` pins) or any phone seat; every factory seat (lease-burst or warm-floor) is single-use — never returned to `free` after use, destroyed on recycle and parked-idle TTL, never re-adopted from a saved free warm row on restart, and failed pod deletes retry/alert and are cleaned up by orphan reconcile. Compose worker containers must not run on the hosted shared-pool host (`docker-compose.hosted.yml` is gateway + k3s only).

**Seat network policy + pod hardening (launch gate):** [`deploy/k3s/network-policy.yaml`](../deploy/k3s/network-policy.yaml) is default-deny ingress + egress for every pod carrying `computer.burst/seat` in `computer-burst` (`SEAT_BURST_NAMESPACE`): ingress only gateway → worker `:8000` (node-IP `ipBlock` placeholder, because the out-of-cluster gateway is SNAT'd to the node IP) and ingress controller → desktop Watch `:6080`; egress only DNS (`kube-system` `kube-dns` **and** node-IP `:53` UDP/TCP for hostNetwork CoreDNS) plus public `0.0.0.0/0` / `::/0` with `ipBlock except` for RFC1918, CGNAT/Tailscale (`100.64/10`), link-local/metadata (`169.254/16`), loopback, multicast/reserved, pod/service/node CIDRs, IPv6 `fc00::/7`/`fe80::/10`/`::1/128`. Public egress is port-scoped via `endPort` ranges to exclude `53`/`5353` (Kubernetes NetworkPolicy cannot express “all ports except”; `endPort` needs K8s ≥ 1.25 + CNI support — documented in [`deploy/k3s/README.md`](../deploy/k3s/README.md)). The per-lease `APRON_SEAT_TOKEN` is the primary cross-seat boundary; the policy is defense-in-depth. Both Job templates set `automountServiceAccountToken: false`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault`, and cpu/memory/ephemeral-storage requests+limits; the desktop template adds `runAsNonRoot` with numeric `runAsUser`/`runAsGroup`/`fsGroup` 1000 (image `USER agent` is uid 1000), while the phone template cannot use `runAsNonRoot` until the phone image grows a non-root user. `readOnlyRootFilesystem` stays off (Xvfb/XFCE/Firefox need writable `/tmp`, `$HOME/.mozilla`, seat work dir).

**Host go/no-go (not yet proven):** the live negative isolation test has **not** been recorded on a beta host — applying the manifest does not prove the CNI enforces it. Before onboarding, the host must demonstrate every item in the [host go/no-go checklist](hosted-ops.md#host-go-no-go-checklist-beta-onboarding-gate) (CNI enforcement live, post-SNAT source IPs match the policy placeholders, CoreDNS placement, no unintended NodePort/hostPort/LoadBalancer, IPv6 posture, host firewall blocks node/kubelet/kube-API, image registry/pull strategy, Firefox works under the hardened securityContext).

**Escape hatch:** if the host is OrbStack/macOS or its CNI cannot prove NetworkPolicy enforcement (or any go/no-go item fails), **hold shared-pool onboarding** and run a **dedicated Compose stack per customer** instead — default `docker-compose.yml` with its own inventory, `.env`, Caddy routes and volumes, one customer per host/stack (still the same `/v1` contract; shared-host risks documented). Do not run shared-pool tenants on an unproven host.

### Target: VM isolation (plan, not built yet)

A leased seat is effectively customer-controlled code execution (the agent can open a terminal and type any command). For customer-facing hosting, one seat = one microVM, so a container escape stays inside that customer's seat. Staged path:

1. **Per-seat network isolation (now, shared-pool k3s seats):** default-deny per-seat NetworkPolicy + private/metadata denylist, hardened pod securityContext, per-lease seat control token; per-tenant namespaces/mesh remain future work. Compose stays a single trust zone — multi-customer deploys use k3s single-use seats or dedicated stacks.
2. **MicroVM per seat (target):** run seat Jobs/Pods under a VM runtime — Kata Containers (kata-qemu / kata-fc) or Firecracker directly — keeping the same `/v1` contract and `deploy/k3s` templates. Needs nodes with virtualization (bare metal / nested virt); check arm64 support before promising it on Apple-silicon dev hosts.
3. **Seat identity + egress:** per-seat token (no shared internal credential), gateway→seat over the private network only, public egress through a policy proxy.
4. **Keep the escape hatch:** a dedicated stack/namespace per large customer remains valid at any stage.

See [goal.md](goal.md) for the gap list this sits in.

Assume a compromised worker or leaked Watch URL is a **customer-incident** for that seat, not full multi-tenant breach of API keys — but treat the Compose network as a single trust zone. A leaked desktop view link expires with the lease and cannot drive input without an armed control code; a leaked phone Watch URL (static) remains a screen-exposure risk until the phone follow-up lands.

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
2. Hosted deploy: bind published ports to **loopback** (`127.0.0.1:9000`, `127.0.0.1:6081`, …) and terminate TLS at Caddy — see [hosted.md](hosted.md). The published desktop port is now the token-auth watch server (`server/watch_server.py`), not stock websockify; keep the `?token=` query intact through the proxy.
3. Phone control (`8003`) and scrcpy (`6083`) likewise loopback-only on a public host.
4. Run [`scripts/hosted-security-check.sh`](../scripts/hosted-security-check.sh) in CI / before go-live.

Inventory `url` values stay as Docker DNS (`http://worker-1:8000`). Lease `vnc_url` / `api_base` use public hostnames only.

## Token rotation

### Ops token (`COMPUTER_API_TOKEN`)

1. Generate a new secret; set it in host `.env` (and any secret store).
2. `docker compose up -d --force-recreate gateway`.
3. Update Desk / ops clients; revoke old token by not keeping it anywhere.

### Customer API keys (`tenants.json`)

Tenant rows store only hashed keys in a structured `keys` list:
`[{"id", "hash", "kind", "label"?, "created_at", "revoked_at"?}]` — `hash` is the
lowercase SHA-256 hex digest of the plaintext key, `kind` is `agent` (`cwa_…`,
full tenant `/v1` API) or `server` (`svc_…`, `apron-web` server-to-server:
`GET /v1/wallet`, `GET /v1/usage`, `POST /v1/billing/topup`, tenant key management
`/v1/keys*` — **403** `key_scope` on other routes). Plaintext keys never go in
`tenants.json`.

**Rotation/revocation via the key-management endpoints** (provisioned shared-pool
tenants; immediate, no gateway restart):

- **Agent keys:** the tenant's `svc_…` key can `GET /v1/keys`, `POST /v1/keys`
  (issue), `DELETE /v1/keys/{key_id}` (soft-revoke) and
  `POST /v1/keys/{key_id}/rotate` on its own tenant. `POST /v1/keys` and rotate
  return the new plaintext **once** with `Cache-Control: no-store`; only the hash
  is stored. The old key fails auth immediately (`revoked_at` soft-revoke keeps
  the entry for audit). Revoking the last active agent key is allowed.
- **Server keys (`svc_…`):** only the provisioner (`PROVISIONING_TOKEN`) can issue,
  revoke, or rotate them via `/v1/admin/tenants/{id}/keys*` — a tenant `svc_…` key
  can never mint, revoke, or rotate a server key (403 `key_scope`). This is the
  recovery path if `apron-web` loses its stored server key: `POST
  /v1/admin/tenants/{id}/keys {"kind":"server"}` issues a replacement; the
  provisioner may revoke/rotate even the last active server key. Mutations on
  disabled/killed tenants → 403 `tenant_disabled`; the admin key list stays
  readable.
- **Audit/leaks:** listings and responses carry metadata only (`id`, `kind`,
  `label`, `created_at`, `revoked_at`); logs record `keys audit
  action=key_issue|key_revoke|key_rotate` with actor (`svc` | `provisioning`),
  tenant id, key id(s), kind, and fingerprint (first 8 hex chars of the hash) —
  never plaintext or the full hash. Unknown, revoked, and cross-tenant key ids
  all return **404**.

**Manual file rotation** (hand-added tenants without `managed_by`, or break-glass):

1. Generate a new key (`cwa_…` agent, or `svc_…` server) and hash it:
   `python3 -c "import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())" '<key>'`.
2. Edit the tenant’s `keys` list: append a new entry with a fresh random `id`
   (`k_` + 12 lowercase alnum, unique across tenants), the `hash`, `kind`,
   optional `label`, and `created_at` (ISO-8601 UTC). To **soft-revoke** the old
   key, set `"revoked_at": "<ISO timestamp>"` on its entry — keep the entry for
   audit; auth ignores revoked keys (duplicate hashes/ids are still rejected).
3. Validate the file, then recreate the gateway so the registry reloads on boot
   (there is no live reload trigger; billing never upserts tenants).
4. Give the customer the new key once; old keys stop working as soon as the
   gateway reloads.
5. Suspend/kill: set `"disabled": true` in `tenants.json` (or `ABUSE_DISABLED_TENANT_IDS`) and recreate the gateway; billing webhooks never modify tenants. Key mutations for a disabled tenant are refused (403 `tenant_disabled`).

Legacy `api_keys` (plaintext) / `api_key_hashes` rows were removed and are rejected
at boot; convert them once to `keys` entries before upgrading.

### Stripe / Phone Harness secrets

Rotate in the vendor dashboard, update `.env`, recreate gateway. Never commit live keys.

## Abuse controls (related)

Rate limits, kill switch (`disabled` / `ABUSE_DISABLED_TENANT_IDS`), recording quotas: [hosted.md](hosted.md) Abuse limits.

## Out of scope (for this note)

- Per-tenant namespaces / service mesh (launch isolation is per-seat k3s NetworkPolicy + per-lease worker control token; see `.pi/plans/isolation-beta-signoff.md`)  
- mTLS between gateway and workers  
- Automatic key expiry / OAuth for builders  
- Hardening the Compose desktop image beyond current Compose defaults (the k3s Job templates add pod-level hardening only)  
- Domain-level egress control / egress proxy (public egress is a private/metadata denylist; see gate wording)  

## GA go-live checklist (security)

- [ ] `scripts/hosted-security-check.sh` passes on the deploy compose + override  
- [ ] Published ports are `127.0.0.1:…` on the host; Caddy owns public TLS  
- [ ] Worker control not reachable from the internet (`curl` from outside fails)  
- [ ] Ops + at least one tenant key rotated once in staging  
- [ ] Admin UI reviewed for the deploy (`ADMIN_UI=1` dashboard with guarded actions or `ADMIN_UI=0`; `/admin` headers + CSP verified; ops token policy accepted)  
- [ ] Watch URLs not posted in public channels (desktop lease `vnc_url` carries a per-lease `token`); treat `vnc_url`/`vnc_token`/control codes as secrets, never logged
- [ ] `VNC_VIEWONLY` left at default (`1`) on the hosted fleet
- [ ] Proxy / ingress access-log retention accepted (URI logs can contain `?token=`)  
- [ ] `TENANTS_PATH` set; billing webhook secret set only if wallet top-ups are on  
- [ ] Workspace volume treated as credential-bearing (plaintext `preserve_state` snapshots when tenants opt in)
- [ ] `deploy/k3s/network-policy.yaml` applied with real node-IP / ingress-namespace placeholders; seat pods default-deny; live negative isolation test **recorded** on the beta host (CNI enforcement proven, not config-read) — see [host go/no-go](hosted-ops.md#host-go-no-go-checklist-beta-onboarding-gate)
- [ ] Hardened Job templates in use (no SA token mounted, drop ALL caps, no privilege escalation, seccomp RuntimeDefault, limits; desktop runs non-root; Firefox verified under the hardened securityContext)
- [ ] Host firewall blocks node/kubelet/kube-API from seats and public; no unintended NodePort/hostPort/LoadBalancer; IPv6 posture confirmed
- [ ] Dedicated-stack escape hatch ready if the host cannot prove enforcement (hold shared-pool onboarding)
