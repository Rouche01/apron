# k3s burst workers

For **self-host / dev**, reserved seats stay on **Docker Compose** and on-demand burst seats are **Kubernetes Jobs** (k3s, OrbStack Kubernetes, or any kube API `kubectl` can reach). For the **hosted shared-pool launch**, k3s Jobs are the **only** seats: the host runs gateway + k3s with an empty reserved inventory and **no Compose worker containers** (see below).

The gateway talks to the cluster through `SEAT_BURST_BACKEND=k3s` (`gateway/workers/k3s.py`). The gateway image includes `kubectl`. Worker control `:8000` stays private/cluster-internal (not published to the host).

Self-host production checklist (caps, auth, Watch, multi-tenant caveats): [`docs/self-host-burst-prod.md`](../../docs/self-host-burst-prod.md).

### Desk size (`SEAT_WORK_MAX_BYTES`)

Desktop burst Jobs set `SEAT_WORK_MAX_BYTES` from the template placeholder `{{SEAT_WORK_MAX_BYTES}}` (default **268435456** = 256 MiB). When a lease requests `seat_work_max_bytes` larger than every free warm desk, the gateway bursts with that value injected so the ephemeral seat can hold the backpack. Warm reserved seats keep their Compose env ceiling — request only **filters**, it does not raise a running container’s limit.

### Seat control token (`APRON_SEAT_TOKEN`)

Spawned seat Jobs set `APRON_SEAT_TOKEN` from the template placeholder `{{SEAT_TOKEN}}` — a distinct random token minted by the gateway per spawn (desktop and phone burst templates). The worker rejects every internal route except `GET/HEAD /health` and `/ready` unless the request carries a matching `X-Apron-Seat-Token` header, and the gateway sends it on all worker calls. The token is destroyed with the single-use pod (no rotation) and is never logged or returned by the API. Static inventory seats have no token env and keep working tokenless.

## Hosted shared-pool shape (gateway + k3s only)

Shared-pool PAYG tenants (`shared_pool: true`) claim **only factory-spawned desktop seats** — lease-burst (`desk-burst-*`) or warm-floor (`desk-warm-*`). Static Compose inventory and phone seats are never claimable by them. Every factory seat is **single-use**: park → acquire keeps the same pod for the same tenant/session; recycle and parked-idle TTL destroy the pod; the warm floor spawns a fresh replacement. Phones are excluded from the shared-pool beta.

```bash
# Hosted host .env — gateway only, no worker-1/worker-2/phone-* containers
COMPOSE_FILE=docker-compose.hosted.yml          # standalone gateway service
WORKER_INVENTORY_FILE=./gateway/workers.hosted-empty.json   # []
SEAT_BURST_BACKEND=k3s
DESKTOP_BURST_MAX=4        # total capacity (warm floor + leased + parked)
DESKTOP_WARM_MIN=1         # pre-warmed single-use replacements
PHONE_BURST_MAX=0
PHONE_WARM_MIN=0
KUBECONFIG_FILE=/path/to/k3s.yaml               # mounted → /kube/config
deploy/k3s mounted at /opt/deploy/k3s
GATEWAY_BURST_VNC_BASE=https://{seat}.cu-burst.example.com
SEAT_BURST_INGRESS_CLASS=nginx                  # or traefik on stock k3s
```

An empty inventory array (`[]`) is accepted only when `SEAT_BURST_BACKEND=k3s` and at least one of `DESKTOP_BURST_MAX`, `PHONE_BURST_MAX`, `DESKTOP_WARM_MIN`, `PHONE_WARM_MIN` is `> 0`; otherwise boot keeps the non-empty inventory error. With zero reserved seats the pool starts empty and the warm floor / burst factory spawns all seats on boot and on demand.

Lifecycle / restart expectations:

| Case | Behavior |
|------|----------|
| Lease / acquire | Shared-pool tenant gets a factory seat (`desk-warm-*` free or `desk-burst-*`); static inventory/pins → **404** `seat_not_found`; `kind=phone` → **503** / pin **404** |
| Park → acquire | Keeps the same pod/Job for the same tenant/session (no destroy, no reuse across tenants) |
| Recycle / parked-idle TTL | Pod/Job/Svc/Ingress destroyed; slot removed before teardown; warm floor spawns a replacement |
| Failed Job delete | Bounded retry + `logger.error`; handle stays queued and is retried on sweep/reconcile; orphan reconcile destroys live Jobs without state |
| Gateway restart | Leased/parked factory rows adopted for their saved tenant/session (single-use markers preserved); **free** saved warm rows / orphan warm Jobs are destroyed, never re-adopted — the floor respawns |

Pass bar on the hosted host (no Compose workers): lease a shared-pool tenant key → expect `desk-warm-*`/`desk-burst-*` → screenshot/action → park → acquire → recycle → Job gone and a new `desk-warm-*` replacement appears within `DESKTOP_WARM_MIN` / `DESKTOP_BURST_MAX`.

## Network policy + pod hardening (hosted shared pool)

`deploy/k3s/network-policy.yaml` is the per-seat default-deny policy; the Job templates carry the hardened `securityContext` and resource limits. Applied to the namespace that hosts the seat pods (`computer-burst` by default — must match `SEAT_BURST_NAMESPACE`).

### Apply / ops-set values

Edit the placeholders **before** applying (all placeholders use RFC 5737 TEST-NET ranges — not real addresses):

| Placeholder | Where | Set to |
|-------------|-------|--------|
| `192.0.2.10/32` | gateway ingress `:8000` peer, DNS egress `:53` peer | The **source IP** seat pods see: out-of-cluster gateway → ClusterIP traffic is SNAT'd to the node, and the kubelet readiness probe also arrives from the node side (on stock k3s/flannel this is usually the node's CNI bridge IP, e.g. `10.42.0.1`). HostNetwork CoreDNS answers on the node's primary IP — **observe both and use exact `/32`s** (split the peer entries if they differ). If the readiness-probe IP is missing the pod stays NotReady; do **not** widen to the pod CIDR. One entry per node if multi-node. |
| `192.0.2.0/24` | public egress `except` (IPv4) | The node/host network CIDR (if not already covered by RFC1918/tailnet ranges). |
| `2001:db8::/32` | public egress `except` (IPv6) | The IPv6 node/host network CIDR, if the host has IPv6. |
| `ingress-nginx` namespace label | Watch ingress `:6080` peer | `ingress-nginx` for ingress-nginx; **`kube-system`** for stock k3s Traefik (or label your controller namespace and match it). |
| `metadata.namespace` | all policies | `SEAT_BURST_NAMESPACE` (default `computer-burst`). |

```bash
kubectl apply -f deploy/k3s/namespace.yaml
# after replacing the placeholders above
kubectl apply -f deploy/k3s/network-policy.yaml
# sanity check — every seat pod should show the policies
kubectl -n computer-burst get networkpolicy
```

### What the policy allows / denies

Selects every pod with the `computer.burst/seat` label (both Job templates) and is additive on top of default-deny:

| Traffic | Policy |
|---------|--------|
| **Ingress** (all else denied) | Gateway (node IP placeholder) → `:8000` TCP only; ingress controller namespace (`ingress-nginx` placeholder) → desktop seats `:6080` TCP only. Nothing else may reach a seat (no pod-to-pod, no node/kubelet other ports, no other namespace) — when the CNI enforces the policy (see host go/no-go). |
| **Egress** (all else denied) | DNS: `kube-system` `k8s-app=kube-dns` pods **and** node IP placeholder → `:53` UDP/TCP (if CoreDNS runs hostNetwork — e.g. some k3s setups — without the node-IP rule DNS dies). Public internet: `0.0.0.0/0` and `::/0` with `ipBlock except` private/metadata/CGNAT/tailnet/cluster/node ranges (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16`, `127.0.0.0/8`, `224.0.0.0/4`, `240.0.0.0/4`, k3s pod/service `10.42.0.0/16` / `10.43.0.0/16`, node CIDR placeholder; `fc00::/7`, `fe80::/10`, `::1/128`, IPv6 node placeholder). No egress to other pods, ClusterIP services, the node network, metadata `169.254.169.254`, or Tailscale `100.64.0.0/10`. |

The gateway runs **outside the cluster** today, so out-of-cluster → ClusterIP traffic is SNAT'd to the node IP — the policy pins gateway ingress to that node IP placeholder. The per-lease `APRON_SEAT_TOKEN` (`X-Apron-Seat-Token`, see above) is the **primary** cross-seat boundary; this policy is defense-in-depth. If the gateway moves in-cluster later, replace the `:8000` `ipBlock` peer with a `namespaceSelector`/`podSelector` peer for the gateway pods.

**Public egress port scoping (53/5353 exclusion):** Kubernetes NetworkPolicy has no “all ports except” primitive, so the public allow uses explicit `endPort` ranges — `1–52`, `54–5352`, `5354–65535` for TCP and UDP — which excludes DNS `53` and mDNS `5353` to block DNS-tunnel exfiltration to public resolvers. `endPort` requires Kubernetes ≥ 1.25 and a CNI that enforces port ranges; verify with the live negative test. If the CNI cannot enforce ranges, replace the range list with an explicit allowed-port list (e.g. TCP 80/443, plus any ports your workloads need) — do not widen to all ports, and hold shared-pool onboarding until the live test passes (see **Host go/no-go** in [`docs/hosted-ops.md`](../../docs/hosted-ops.md)).

This is a **tested private/metadata denylist**, not a domain allowlist — browsers need open public egress. Enforcement is unproven until the live negative isolation test has been recorded on the beta host.

The `:6080` Watch ingress rule admits **pod IPs** in the ingress controller namespace. If your ingress controller runs `hostNetwork` (or uses an `svclb`-style path) the connection arrives from the node IP and is denied — add a node-IP peer for `:6080` or verify in the go/no-go §2.

`limits.ephemeral-storage` (`4Gi` desktop / `1Gi` phone) caps the pod's writable layer plus `/tmp`; recordings, screenshots and seat-work files count against it. Exceeding it **evicts the pod mid-lease** — raise the limit deliberately, not by dropping the cap.

### Hardening on the Job templates

| Setting | Desktop | Phone |
|---------|---------|-------|
| `automountServiceAccountToken: false` | yes | yes |
| Pod `seccompProfile: RuntimeDefault` | yes | yes |
| `allowPrivilegeEscalation: false` / `privileged: false` | yes | yes |
| `capabilities.drop: [ALL]` | yes | yes |
| `runAsNonRoot: true`, `runAsUser`/`runAsGroup`/`fsGroup: 1000` | yes | **no** — phone image runs as root (`HOME=/root`, adb keys); needs an image change first |
| Real `requests` + `limits` (cpu, memory, ephemeral-storage) | `250m`/`512Mi`/`1Gi` → `2`/`2Gi`/`4Gi` | `100m`/`256Mi`/`256Mi` → `1`/`1Gi`/`1Gi` |
| `readOnlyRootFilesystem` | **false** (kept writable) | not set (image root) |

The desktop image ends with `USER agent` (uid/gid 1000). The template sets **numeric** `runAsUser: 1000` because kubelet cannot verify a non-numeric image `USER` (`agent`) against `runAsNonRoot`, and the pod would otherwise fail admission/start. `readOnlyRootFilesystem` stays off: Xvfb writes `/tmp/.X11-unix`, XFCE/Firefox write `$HOME/.mozilla` (profile baked into the image) and the seat work dir, and recordings/screenshots land in `/tmp` — making the root fs read-only would need extra writable volumes and a profile copy step. Verify Firefox still starts under `seccompProfile: RuntimeDefault` + dropped capabilities during the host go/no-go.

### Host go/no-go + escape hatch

NetworkPolicy enforcement, post-SNAT source IPs, CoreDNS placement, IPv6 coverage, host firewall, image pull strategy and Firefox under the hardened `securityContext` must be proven on the beta host before onboarding — checklist in [`docs/hosted-ops.md`](../../docs/hosted-ops.md) **Host go/no-go checklist** (summary in [`docs/hosted-security.md`](../../docs/hosted-security.md)). If the host cannot prove CNI NetworkPolicy enforcement (e.g. OrbStack/macOS or a CNI that ignores policy), **hold shared-pool onboarding** and run a **dedicated Compose stack per customer** instead (escape hatch — see hosted-ops/security).

## Compose overlay (recommended local / OrbStack)

```bash
# Cluster ready (OrbStack: enable Kubernetes in the app; or k3s below)
kubectl apply -f deploy/k3s/namespace.yaml

# Toggle like a profile — in .env:
#   COMPOSE_FILE=docker-compose.yml:docker-compose.burst.yml
# Then normal up (overlay mounts kubeconfig + deploy/k3s; DESKTOP_BURST_MAX default 1):
docker compose up --build -d

# One-shot equivalent without .env:
#   docker compose -f docker-compose.yml -f docker-compose.burst.yml up --build -d
# Optional: KUBECONFIG_FILE=/path/to/config if not ~/.kube/config
```

### Pass bar (Compose gateway burst)

```bash
# Token from .env
TOKEN="${COMPUTER_API_TOKEN:?}"
G=http://localhost:9000

# 1) Health
curl -sf "$G/health" | head -c 200; echo

# 2) Fill warm desks
curl -sf -H "Authorization: Bearer $TOKEN" -X POST "$G/v1/sessions" | tee /tmp/lease1.json
curl -sf -H "Authorization: Bearer $TOKEN" -X POST "$G/v1/sessions" | tee /tmp/lease2.json

# 3) Burst — expect seat_id desk-burst-*
curl -sf -H "Authorization: Bearer $TOKEN" -X POST "$G/v1/sessions" | tee /tmp/lease3.json
# jq -r '.seat_id,.vnc_url' /tmp/lease3.json

# 4) Screenshot on burst seat
SID=$(jq -r .session_id /tmp/lease3.json)
curl -sf -H "Authorization: Bearer $TOKEN" "$G/v1/sessions/$SID/screenshot" | jq -r '.image|length'

# 5) Watch — open lease vnc_url in a browser (B1 host-per-seat; see HITL below)
#    VNC=$(jq -r .vnc_url /tmp/lease3.json); curl -sfI "$VNC" | head -1   # expect HTTP from Ingress

# 6) Recycle → Job / Svc / Ingress gone
curl -sf -H "Authorization: Bearer $TOKEN" -X POST "$G/v1/sessions/$SID/recycle"
kubectl -n computer-burst get job,svc,ingress | grep desk-burst && echo FAIL || echo OK gone
```

Teardown warm leases: `DELETE /v1/sessions/{id}?recycle=true` for lease1/2. Tear down stack: unset `COMPOSE_FILE` (or set to `docker-compose.yml` only) and `docker compose down`.

### Gateway restart (LeaseState)

Compose mounts `gateway_pool_state` → `POOL_STATE_DIR=/data/pool-state`. On boot the gateway restores reserved leases/parks from that snapshot, then reconciles burst Jobs (`list_live` ∩ snapshot). Same `session_id` survives `docker compose up -d --force-recreate gateway`.

```bash
TOKEN="${COMPUTER_API_TOKEN:?}"
G=http://localhost:9000

# Lease warm + burst; keep ids in files (shell vars are easy to lose)
curl -sf -H "Authorization: Bearer $TOKEN" -X POST "$G/v1/sessions" | tee /tmp/r1.json
curl -sf -H "Authorization: Bearer $TOKEN" -X POST "$G/v1/sessions" | tee /tmp/r2.json
curl -sf -H "Authorization: Bearer $TOKEN" -X POST "$G/v1/sessions" | tee /tmp/burst.json
SID1=$(jq -r .session_id /tmp/r1.json)
SIDB=$(jq -r .session_id /tmp/burst.json)

docker compose up -d --force-recreate gateway
# wait healthy…

# Seats should still list SID1 / SIDB (leased or parked)
curl -sf -H "Authorization: Bearer $TOKEN" "$G/v1/seats" \
  | jq '.seats[] | {id,state,session_id,ephemeral}'

# Screenshot only works while leased — acquire if parked
curl -sf -H "Authorization: Bearer $TOKEN" -X POST "$G/v1/sessions/$SID1/acquire" >/dev/null
curl -sf -H "Authorization: Bearer $TOKEN" "$G/v1/sessions/$SID1/screenshot" | jq -r '.image|length'
curl -sf -H "Authorization: Bearer $TOKEN" "$G/v1/sessions/$SIDB/screenshot" | jq -r '.image|length'

curl -sf -H "Authorization: Bearer $TOKEN" -X POST "$G/v1/sessions/$SIDB/recycle"
kubectl -n computer-burst get job,svc,ingress | grep desk-burst && echo FAIL || echo OK gone
```

| After recreate | Expected |
|----------------|----------|
| Reserved seat in `/v1/seats` | Same `session_id` (leased or parked) |
| Ready burst ∩ snapshot | Adopted ephemeral with same `session_id` |
| Ready Job, no snapshot row | Destroyed (orphan) |
| Snapshot burst row, no Job | Dropped from state |
| Free saved warm row (`spawned_warm`, state `free`) | Live Job destroyed (never re-adopted — may have been used); floor respawns a fresh seat |
| Leased/parked warm row (`spawned_warm`) | Adopted for its saved tenant/session with `spawned_warm` preserved; single-use destroy on recycle/TTL |
| Parked session + screenshot | `404` until `POST …/acquire` |

**OrbStack — kube API + burst control from the Compose gateway**

1. Enable Kubernetes in OrbStack.
2. Prefer domain in kubeconfig (Settings → Kubernetes → **Use domain in kubeconfig**, or `orb config set k8s.kubeconfig_use_domain true`) so `~/.kube/config` uses `k8s.orb.local` instead of `127.0.0.1`.
3. Burst overlay sets `SEAT_BURST_KUBE_SERVER_HOST=k8s.orb.local` by default — gateway entrypoint rewrites any remaining `127.0.0.1`/`localhost` server URL when mounting the Mac kubeconfig.
4. Post-spawn control defaults to `http://{service}.{namespace}.svc.cluster.local:8000` (OrbStack resolves `cluster.local` from Docker). Override with `SEAT_BURST_CONTROL_URL_TEMPLATE` if needed.
5. Images: Docker + K8s share the engine — `apron-worker:local` needs no `ctr import`.
6. **If `k8s.orb.local` resolves to a stale IP** (after an OrbStack restart/update: `kubectl get nodes` fails with `no route to host`, and `dns-sd -G v4 k8s.orb.local` shows an address the host has no route to):
   - cleanest: restart the Kubernetes VM (`orbctl stop k8s && orbctl start k8s`) so mDNS re-registers;
   - or bypass the name: set the cluster `server: https://127.0.0.1:26443` **and** `tls-server-name: k8s.orb.local` in `~/.kube/config`, and set `SEAT_BURST_KUBE_SERVER_HOST=host.docker.internal` in `.env` (the gateway entrypoint rewrites `127.0.0.1` → that host; the OrbStack cert does not cover `host.docker.internal`, so `tls-server-name` is required or kubectl fails x509 verification).
   - Container DNS can be stale too (`k8s.orb.local` inside the gateway container) — the entrypoint rewrite is what makes the container path work.

**ThinkPad / Compose bridge + bare k3s:** `cluster.local` often does **not** resolve from the gateway container. Options: set `SEAT_BURST_CONTROL_URL_TEMPLATE` to a NodePort/host URL pattern, put the gateway on a network that can reach the cluster, or run an in-cluster gateway later. Do **not** publish warm-worker `:8000` on the host as the fix.

## One-time host setup (ThinkPad / bare k3s)

```bash
# Install k3s (writes kubeconfig to /etc/rancher/k3s/k3s.yaml)
curl -sfL https://get.k3s.io | sh -

# Make kubeconfig usable by your user / gateway container
sudo cp /etc/rancher/k3s/k3s.yaml ~/.kube/k3s.yaml
sudo chown "$USER" ~/.kube/k3s.yaml
export KUBECONFIG=~/.kube/k3s.yaml

kubectl apply -f deploy/k3s/namespace.yaml

# Import the Compose-built desktop image into k3s containerd (local dogfood):
docker save apron-worker:local -o /tmp/worker.tar
sudo k3s ctr images import /tmp/worker.tar
```

## Gateway env (burst still opt-in)

```bash
SEAT_BURST_BACKEND=k3s
DESKTOP_BURST_MAX=2          # 0 = never spawn (total capacity incl. warm floor)
PHONE_BURST_MAX=1            # 0 = never spawn phone workers (shared-pool beta: 0)
DESKTOP_WARM_MIN=1           # free spare single-use desktop seats (0 = off)
PHONE_WARM_MIN=0
PHONE_BURST_PROVIDER=phone-harness
KUBECONFIG=/path/to/k3s.yaml
SEAT_BURST_NAMESPACE=computer-burst
SEAT_BURST_DESKTOP_IMAGE=apron-worker:local
SEAT_BURST_PHONE_IMAGE=apron-phone:local
GATEWAY_BURST_VNC_BASE=http://{job}.localhost   # B1 host-per-seat template ({job}/{seat}/{service})
SEAT_BURST_INGRESS_CLASS=nginx                  # Traefik/k3s default often: traefik
```

Pool wiring is live: reserved seats are claimed first (ops/allowlist); shared-pool PAYG tenants skip static inventory and claim only factory seats. When no claimable seat is free and `*_BURST_MAX > 0` with `SEAT_BURST_BACKEND=k3s`, the gateway spawns a Job and registers an ephemeral seat. Warm-floor seats (`spawned_warm`) are spawned into `free` below the floor. Recycle / parked-idle destroys burst **and** warm-floor Jobs (single-use; never returned to free) and tears down cloud provider sessions for phone.

Import phone image for phone burst:

```bash
docker save apron-phone:local -o /tmp/phone.tar
sudo k3s ctr images import /tmp/phone.tar
```

## HITL (noVNC) — desktop burst (B1 host-per-seat)

Each desktop Job gets:

| Object | Role |
|--------|------|
| Service (ClusterIP) | `control:8000` (gateway only) + `novnc:6080` |
| Ingress | Host `{{VNC_HOST}}` → **novnc only** (never control) |

Lease `vnc_url` is minted from `GATEWAY_BURST_VNC_BASE` after expanding `{job}` / `{seat}` / `{service}`:

```text
default → http://desk-burst-….localhost/vnc.html?autoconnect=1&resize=scale
```

On a leased desktop the gateway appends the per-lease watch view token (`&token=<…>&expires_at=<ISO Z>`); the Ingress must keep the query string intact (no rewrite) — the worker's `:6080` watch server serves a `Lease ended` page for tokenless/expired links and is view-only by default (control code via `POST /v1/sessions/{id}/watch-control`).

The Ingress Host **must** match that hostname. Control `:8000` stays private.

### Prerequisites

1. An **Ingress controller** in the cluster (install [ingress-nginx](https://github.com/kubernetes/ingress-nginx) on OrbStack, or use k3s Traefik). Set `SEAT_BURST_INGRESS_CLASS` to match (`nginx` or `traefik`).
2. Browser (or DNS) resolves the seat host to the controller — `*.localhost` → `127.0.0.1` on most OSes; ThinkPad uses Caddy Host names (below).
3. Set `GATEWAY_BURST_VNC_BASE` to the public origin template you actually route (include non-default port if needed, e.g. `http://{job}.localhost:18080`).

**OrbStack:** `orb config set k8s.expose_services true` then restart OrbStack so LoadBalancer Services get a host port. Until EXTERNAL-IP is assigned, dogfood with:

```bash
kubectl -n ingress-nginx port-forward svc/ingress-nginx-controller 18080:80
# GATEWAY_BURST_VNC_BASE=http://{job}.localhost:18080
```

Do **not** publish worker `:8000`.

**ThinkPad / Caddy:** point a Host (or `*.cu-burst.hsv`) at the cluster Ingress. Example env + Caddy:

```bash
# .env / gateway
GATEWAY_BURST_VNC_BASE=https://{seat}.cu-burst.hsv
```

```caddy
# On the deploy host — wildcard or per-seat Host → Ingress controller (loopback)
*.cu-burst.hsv {
  reverse_proxy 127.0.0.1:80
}
```

Laptop `/etc/hosts` or Tailscale MagicDNS must resolve those names to the ThinkPad. Same pattern as warm-desk Caddy Host routes in [AGENTS.md](../../AGENTS.md).

**Debug fallback (no Ingress):**

```bash
kubectl -n computer-burst port-forward svc/<job> 6080:6080
# then http://localhost:6080/vnc.html?autoconnect=1&resize=scale
```

Plan / intent: [`.cursor/plans/burst_vnc_hitl.plan.md`](../../.cursor/plans/burst_vnc_hitl.plan.md).

## Phone burst

`phone-burst-job.yaml.template` runs the phone worker (`ALLOW_EMPTY_DEVICE=1`, control `:8000`). After Pod ready the pool sets `provider=PHONE_BURST_PROVIDER` and runs `CloudPhoneProvider.provision` + ADB bind. Lease `vnc_url` is the vendor **watch_url** (not scrcpy). Recycle → provider teardown + Job delete.

Phone **lease** overflow uses this Job + `PHONE_BURST_MAX` / `PHONE_BURST_PROVIDER`. Physical phone growth is separate (`POST /v1/devices/register`, `PHONE_WARM_SPAWN_MAX`) — same phone image template, warm seat not ephemeral burst.

See [`.cursor/plans/phone_seat_flows_8a1a7577.plan.md`](../../.cursor/plans/phone_seat_flows_8a1a7577.plan.md) and [`.cursor/plans/elastic_seats.plan.md`](../../.cursor/plans/elastic_seats.plan.md).

## Why not Nomad

Kubernetes is the common “standard” orchestrator; k3s keeps it runnable on one machine. Nomad is fine but would be a second ops dialect for the same Jobs-vs-warm-pool split.
