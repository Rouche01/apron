# Self-host burst — production checklist

For operators running **Apron on their own machines** who want **lease-burst** (k3s / OrbStack Jobs beyond warm Compose seats) in a production-like setup.

This is **not** the Apron hosted product path. Hosted beta uses **reserved inventory + tenant allowlists**; customers do not get shared-pool burst ([hosted.md](hosted.md)).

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
- [ ] **Burst caps set on purpose** — `DESKTOP_BURST_MAX` / `PHONE_BURST_MAX` sized to CPU/RAM; leave `0` until you want overflow
- [ ] **Worker control stays private** — never publish warm or burst `:8000` / phone `:8003` on the public face ([hosted-security.md](hosted-security.md))
- [ ] **Auth on** — `COMPUTER_API_TOKEN` (or tenants) required; empty token is dev-only
- [ ] **Pass bar on that host** — fill warm desks → `desk-burst-*` → screenshot/action → recycle → Job/Svc gone ([deploy/k3s/README.md](../deploy/k3s/README.md))
- [ ] **Teardown path known** — recycle / parked-idle destroys Jobs; ops can `kubectl -n computer-burst delete` leftovers

## HITL and ops

- [ ] **Burst Watch routed** — NodePort / Ingress / Caddy → Pod `:6080`; `GATEWAY_BURST_VNC_BASE` matches the public origin (until then: `kubectl port-forward`; tracked in `.cursor/plans/burst_vnc_hitl.plan.md`)
- [ ] **Resource limits** on Job templates so burst cannot starve the node
- [ ] **Image pull / disk** headroom for N concurrent burst desks
- [ ] **Logs / alerts** — gateway spawn failures, kube API errors, node pressure
- [ ] **Deploy notes written down** — inventory file, `COMPOSE_FILE` overlay, kubeconfig path, VNC base (OrbStack vs ThinkPad differ)

## Multi-customer on one stack (stricter)

Only if untrusted tenants share infrastructure:

- [ ] Separate Compose stacks or cluster namespaces per customer (or accept soft-isolation risk)
- [ ] Per-tenant seat allowlists — do not expose shared-pool burst to strangers
- [ ] Harder isolation (microVM) is **deferred** — not available yet ([`.cursor/plans/microvm_seat_isolation.plan.md`](../.cursor/plans/microvm_seat_isolation.plan.md))

## Explicitly not required

- Hosted Stripe / tenant billing
- Making burst default-on in OSS Compose
- MicroVM seats
- Publishing worker control ports (anti-pattern)

## Minimum bar

Cluster + reachable kube API + reachable control URL + private `:8000` + token + capped `*_BURST_MAX` + proven lease → screenshot → recycle on **that** machine — plus Watch routing if humans must watch burst desks.
