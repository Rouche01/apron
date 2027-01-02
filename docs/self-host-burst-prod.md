# Self-host burst — production checklist

For operators running **Apron on their own machines** who want **lease-burst** (k3s / OrbStack Jobs beyond warm Compose seats) in a production-like setup.

This is **not** the Apron hosted product path. The hosted launch model is **shared-pool pay-as-you-go on k3s-only single-use desktop seats**: the gateway runs without Compose workers against an empty inventory, and shared-pool tenants claim only lease-burst / warm-floor Jobs within the global `DESKTOP_BURST_MAX` ceiling, gated by tenant keys, layered `max_concurrent_leases` and the prepaid wallet; `seat_ids` allowlists are an optional control for reserved tenants; phones are excluded ([hosted.md](hosted.md), [deploy/k3s/README.md](../deploy/k3s/README.md)).

Warm-only self-host (Compose desks, no burst) does **not** need this document — see [AGENTS.md](../AGENTS.md) and [profiles.md](profiles.md).

How to turn burst on and run the local pass bar: [deploy/k3s/README.md](../deploy/k3s/README.md).

## Who this is for

- Trusted / single-tenant self-host (your agents, your box)
- Optional elastic overflow when warm desks are full
- Soft isolation (OCI containers) is acceptable

**Not** for hostile multi-tenant sharing one gateway without separate stacks/namespaces (or a future harder isolation tier).

## Must have

- [ ] **Stable cluster** — k3s (or OrbStack Kubernetes) stays up; `kubectl apply -f deploy/k3s/namespace.yaml`
- [ ] **Gateway reaches kube API** — kubeconfig inside the gateway is not stuck on `127.0.0.1` (OrbStack: domain in kubeconfig and/or `SEAT_BURST_KUBE_SERVER_HOST`)
- [ ] **Gateway reaches burst control** — `SEAT_BURST_CONTROL_URL_TEMPLATE` resolves from the gateway (`*.svc.cluster.local` or NodePort/host override)
- [ ] **Worker image in the cluster** — registry pull or `ctr import`; pin a real tag for prod (not only laptop `:local`)
- [ ] **Burst caps set on purpose** — `DESKTOP_BURST_MAX` / `PHONE_BURST_MAX` sized to CPU/RAM; leave `0` until you want overflow. `DESKTOP_BURST_MAX` is **total** factory desktop capacity (warm floor + leased + parked)
- [ ] **Warm floor sized knowingly** — `DESKTOP_WARM_MIN` keeps pre-warmed replacement seats; warm-floor seats are **single-use** (destroyed on recycle / parked TTL, never returned to `free`), so recycle rate must not outpace spawn time or leases fall back to cold burst / 503
- [ ] **Worker control stays private** — never publish warm or burst `:8000` / phone `:8003` on the public face ([hosted-security.md](hosted-security.md))
- [ ] **Auth on** — `COMPUTER_API_TOKEN` (or tenants) required; empty token is dev-only
- [ ] **Pass bar on that host** — fill warm desks → `desk-burst-*` → screenshot/action → recycle → Job/Svc/**Ingress** gone ([deploy/k3s/README.md](../deploy/k3s/README.md))
- [ ] **LeaseState volume** — `gateway_pool_state` / `POOL_STATE_DIR=/data/pool-state` persists across gateway recreate; reserved + burst `session_id` survive boot reconcile ([deploy/k3s/README.md](../deploy/k3s/README.md) Gateway restart)
- [ ] **Restart dogfood** — lease warm + burst → `docker compose up -d --force-recreate gateway` → same ids in `/v1/seats` for leased/parked seats; acquire if parked before screenshot; recycle burst / warm-floor → Job gone and floor replacement spawned. Free spawned-warm rows are destroyed on reconcile, never re-adopted as free
- [ ] **Teardown path known** — recycle / parked-idle destroys Jobs (+ Svc + Ingress) for both burst and warm-floor seats; failed deletes retry and stay queued for sweep/reconcile, and orphan reconcile destroys live Jobs with no saved state row; ops can `kubectl -n computer-burst delete` leftovers

## HITL and ops

- [ ] **Burst Watch routed (B1 host-per-seat)** — Ingress (and/or Caddy Host) → Service `novnc:6080` only; `GATEWAY_BURST_VNC_BASE` is a host template (`http://{job}.localhost` or `https://{seat}.cu-burst.hsv`) matching Ingress Host; open lease `vnc_url` without port-forward ([deploy/k3s/README.md](../deploy/k3s/README.md) HITL)
- [ ] **Ingress controller reachable** — Traefik/nginx (or OrbStack expose) answers on the Watch origin; never publish worker `:8000` as the fix
- [ ] **Resource limits** on Job templates so burst cannot starve the node
- [ ] **Image pull / disk** headroom for N concurrent burst desks
- [ ] **Logs / alerts** — gateway spawn failures, kube API errors, node pressure
- [ ] **Deploy notes written down** — inventory file, `COMPOSE_FILE` overlay, kubeconfig path, `GATEWAY_BURST_VNC_BASE` (OrbStack `*.localhost` vs ThinkPad `*.cu-burst.hsv`)

## Multi-customer on one stack (stricter)

Only if untrusted tenants share infrastructure:

- [ ] Hosted shared pool = **k3s-only** graph: gateway + k3s (`docker-compose.hosted.yml`, empty inventory), never Compose worker containers on the shared-pool host
- [ ] Shared-pool PAYG tenants claim only factory-spawned single-use desktop seats (static inventory and phones excluded), gated by tenant keys + layered concurrency caps + prepaid wallet
- [ ] Per-tenant `seat_ids` allowlists for reserved tenants (optional; not required for PAYG)
- [ ] Dedicated Compose stack per customer (or cluster namespace) as the hard-isolation escape hatch — still the same `/v1` contract
- [ ] Harder isolation (microVM) is **deferred** — not available yet ([`.cursor/plans/microvm_seat_isolation.plan.md`](../.cursor/plans/microvm_seat_isolation.plan.md))

## Explicitly not required

- Hosted Stripe / tenant billing
- Making burst default-on in OSS Compose
- MicroVM seats
- Publishing worker control ports (anti-pattern)

## Minimum bar

Cluster + reachable kube API + reachable control URL + private `:8000` + token + capped `*_BURST_MAX` + proven lease → screenshot → recycle on **that** machine — plus B1 Watch (Ingress host + matching `GATEWAY_BURST_VNC_BASE`) if humans must watch burst desks.
