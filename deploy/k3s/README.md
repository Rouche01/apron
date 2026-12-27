# k3s burst workers

Reserved seats stay on **Docker Compose**. On-demand burst seats are **Kubernetes Jobs** (k3s, OrbStack Kubernetes, or any kube API `kubectl` can reach).

The **Compose gateway** talks to the cluster through `SEAT_BURST_BACKEND=k3s` (`gateway/workers/k3s.py`). The gateway image includes `kubectl`. Worker control `:8000` stays on the private Compose network (not published to the host).

Self-host production checklist (caps, auth, Watch, multi-tenant caveats): [`docs/self-host-burst-prod.md`](../../docs/self-host-burst-prod.md).

### Desk size (`SEAT_WORK_MAX_BYTES`)

Desktop burst Jobs set `SEAT_WORK_MAX_BYTES` from the template placeholder `{{SEAT_WORK_MAX_BYTES}}` (default **268435456** = 256 MiB). When a lease requests `seat_work_max_bytes` larger than every free warm desk, the gateway bursts with that value injected so the ephemeral seat can hold the backpack. Warm reserved seats keep their Compose env ceiling — request only **filters**, it does not raise a running container’s limit.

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
| Parked session + screenshot | `404` until `POST …/acquire` |

**OrbStack — kube API + burst control from the Compose gateway**

1. Enable Kubernetes in OrbStack.
2. Prefer domain in kubeconfig (Settings → Kubernetes → **Use domain in kubeconfig**, or `orb config set k8s.kubeconfig_use_domain true`) so `~/.kube/config` uses `k8s.orb.local` instead of `127.0.0.1`.
3. Burst overlay sets `SEAT_BURST_KUBE_SERVER_HOST=k8s.orb.local` by default — gateway entrypoint rewrites any remaining `127.0.0.1`/`localhost` server URL when mounting the Mac kubeconfig.
4. Post-spawn control defaults to `http://{service}.{namespace}.svc.cluster.local:8000` (OrbStack resolves `cluster.local` from Docker). Override with `SEAT_BURST_CONTROL_URL_TEMPLATE` if needed.
5. Images: Docker + K8s share the engine — `apron-worker:local` needs no `ctr import`.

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
DESKTOP_BURST_MAX=2          # 0 = never spawn
PHONE_BURST_MAX=1            # 0 = never spawn phone workers
PHONE_BURST_PROVIDER=phone-harness
KUBECONFIG=/path/to/k3s.yaml
SEAT_BURST_NAMESPACE=computer-burst
SEAT_BURST_DESKTOP_IMAGE=apron-worker:local
SEAT_BURST_PHONE_IMAGE=apron-phone:local
GATEWAY_BURST_VNC_BASE=http://{job}.localhost   # B1 host-per-seat template ({job}/{seat}/{service})
SEAT_BURST_INGRESS_CLASS=nginx                  # Traefik/k3s default often: traefik
```

Pool wiring is live: reserved seats are claimed first; when full and `*_BURST_MAX > 0` with `SEAT_BURST_BACKEND=k3s`, the gateway spawns a Job and registers an ephemeral seat. Recycle / parked-idle destroys the Job (and tears down cloud provider sessions for phone).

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
