# Runtime architecture

How Apron seats are built and how the gateway wires them. Inference stays **outside** this repo — agents call `/v1`; humans Watch.

Contract details: [v1.md](v1.md) · layout/env: [AGENTS.md](../AGENTS.md) · isolation today: [hosted-security.md](hosted-security.md).

## Big picture

```mermaid
flowchart LR
  Agent["Agent host<br/>(any model)"]
  HITL["Human Watch"]
  GW["Gateway :9000<br/>lease / park / recycle<br/>proxy screenshot·action"]

  Agent -->|Bearer /v1| GW
  HITL -->|noVNC / scrcpy / vendor| Seat

  subgraph pool["SessionPool"]
    GW
  end

  subgraph seats["Seats (exclusive while leased)"]
    Desk["Desktop container(s)"]
    Phone["Phone worker(s)"]
  end

  GW -->|internal :8000| Desk
  GW -->|internal :8000/:8003| Phone
  Seat["Watch URL from lease"]
  Desk -.-> Seat
  Phone -.-> Seat
```

Warm **reserved** seats live in Compose inventory. Optional **k3s burst** spawns ephemeral desks/phones when the pool is full ([deploy/k3s/README.md](../deploy/k3s/README.md)). Durable **workspaces** sit on the gateway and move via explicit export/import ([v1.md](v1.md)).

---

## One desktop seat

Each desktop is **one OCI container** (shared host kernel — cgroups/namespaces only; not a microVM).

```mermaid
flowchart TB
  subgraph host["Host — Compose service or k3s Job"]
    subgraph c["Desktop container"]
      X["Xvfb :1<br/>virtual display"]
      D["XFCE<br/>(Firefox starts on lease)"]
      V["x11vnc → :5900<br/>view-only default"]
      N["watch server + noVNC :6080<br/>per-lease token"]
      API["FastAPI :8000<br/>screenshot / action / utility"]
      W["SEAT_WORK_DIR<br/>/home/agent/work"]

      X --> D
      D --> V
      V --> N
      D --> API
      API --> W
    end
  end

  GW["Gateway"] -->|proxy<br/>never publish :8000| API
  Human["Human"] -->|lease vnc_url| N
```

| Port | Role | Public? |
|------|------|---------|
| `:8000` | Control API | **No** — Compose/k8s internal only |
| `:6080` | noVNC Watch (custom watch server) | Yes via host map / Caddy (`vnc_url` + per-lease token) |

Each desktop lease gets a freshly minted **view token** appended to its `vnc_url` (`token=…&expires_at=…`). The watch server on `:6080` validates it for the wrapper page, the status/control endpoints, and the WebSocket; the token rotates on acquire/reattach and is revoked on park, recycle, lease-TTL expiry, and the parked-idle sweep, which drops active viewers and shows a `Lease ended` page. Watch is **view-only by default** (`x11vnc -viewonly`); interactive control needs a one-time code armed via `POST /v1/sessions/{id}/watch-control` and entered in the overlay. Phone Watch (`scrcpy-web` / vendor `watch_url`) is unchanged static-URL HITL — follow-up gap ([v1.md](v1.md) **Desktop Watch (noVNC) auth**).

Park keeps the desktop warm. Recycle wipes Firefox/session state and reseeds `SEAT_WORK_DIR` (hot disk ceiling: `SEAT_WORK_MAX_BYTES`).

Firefox starts **lazily on each fresh lease** (`POST /session/begin`): a freshly leased seat's Watch shows the bare desktop until `begin` finishes (free seats have no live Watch token), `/session/reset` leaves Firefox stopped, and a fresh claim pays the Firefox cold start (~2–4 s). With `preserve_state: true` (opt-in, desktop + `workspace_id`), recycle and parked-idle expiry snapshot the Firefox profile into the workspace's reserved `seat-state/` blob, and a fresh lease on that workspace restores it before Firefox starts ([v1.md](v1.md)).

---

## One phone seat

A phone seat is an **ADB control worker**, not an emulator in the box. The device is physical USB/wireless or a **cloud** ADB session (`CloudPhoneProvider`). HITL is **outside** the worker image.

```mermaid
flowchart TB
  subgraph host["Host — Compose phone-1 / phone-cloud-1 or k3s Job"]
    subgraph pw["Phone worker container"]
      ADB["adb + platform-tools"]
      API["FastAPI :8000<br/>screenshot / observe / action<br/>bind · pair · reset"]
      ADB --> API
    end
  end

  Dev["Android device<br/>USB · wireless · cloud ADB"]
  API <-->|adb -s …| Dev

  GW["Gateway"] -->|proxy| API
  SCR["scrcpy-web :6083<br/>physical HITL read-only"]
  CloudWatch["Vendor watch_url<br/>cloud HITL view-only"]

  Human["Human"] -->|physical lease vnc_url| SCR
  Human -->|cloud lease vnc_url| CloudWatch
  SCR -.->|stream| Dev
```

| Flavor | Control | Watch (`vnc_url`) | Park / recycle |
|--------|---------|-------------------|----------------|
| **Physical** | `phone-1` + bind/pair | scrcpy-web `/watch.html?udid=` | Park → force-stop packages; recycle → `pm clear` |
| **Cloud** | worker + provider provision | provider `watch_url` | Park keeps billing; recycle/teardown stops it |

Default `kind=phone` lease is **cloud-only**; pin a physical seat with `seat_id` after register/bind ([profiles.md](profiles.md)).

---

## How the runtime connects seats

Gateway owns **exclusive** claims. Agents never talk to workers directly.

```mermaid
stateDiagram-v2
  [*] --> free: inventory / burst spawn

  free --> leased: POST /v1/sessions
  leased --> parked: DELETE (soft park)\nor lease TTL
  parked --> leased: POST …/acquire\nor same job_id lease
  leased --> free: recycle / parked idle\n(reserved seat)
  leased --> [*]: recycle / idle\n(ephemeral burst — destroy)
  parked --> free: parked idle TTL + reset
  parked --> [*]: idle + ephemeral destroy

  note right of leased
    Exclusive: screenshot / observe / action / utility
    Heartbeat extends lease TTL + Watch token expiry
    Watch: per-lease view token, view-only by default
  end note

  note right of parked
    Watch token revoked; active viewers dropped
    (`Lease ended` page)
  end note
```

### Lease path (happy)

1. `POST /v1/sessions` (`kind`: `desktop` default, or `phone`; optional `seat_id`, `record`, …).
2. Pool picks a **free** claimable seat (shared-pool PAYG entitlement; optional `seat_ids` allowlist for reserved tenants). If none and burst enabled → `WorkerFactory` spawn.
3. Phone cloud: provider **provision** + bind; `vnc_url` = watch URL. Physical: existing bind / scrcpy Watch. Desktop: mint a per-lease Watch view token and push it synchronously to that seat's watch server.
4. Response: `session_id`, `api_base`, `vnc_url` (desktop: inventory URL + `token`/`expires_at`), `vnc_token`, `vnc_token_expires_at`, `seat_id`, …
5. Fresh desktop claim (async): restore a stored `preserve_state` snapshot (fail-open), then `POST /session/begin` starts Firefox; a parked reattach / `acquire` skips both (Firefox is already running).
6. Agent loop: `GET …/screenshot` or `…/observe` → model → `POST …/action` (and optional `…/utility` on desktop).
7. `POST …/heartbeat` while working.

### Park vs recycle

| Call | Seat | Worker | Burst / cloud |
|------|------|--------|----------------|
| `DELETE /v1/sessions/{id}` | **parked** (warm) | Soft reset (phone: force-stop); desktop Watch token revoked, viewers dropped | Cloud session **kept** (billing continues) |
| `DELETE …?recycle=true` or `POST …/recycle` | **free** or destroyed | Hard wipe (desktop Firefox; phone `pm clear`); Watch token revoked | Cloud **teardown**; ephemeral Job **destroyed** |

Parked idle (`PARKED_TTL_SEC`) eventually recycles/frees the same way (also revoking the Watch token). `job_id` can reattach a parked seat on a later lease — a desktop reattach/acquire rotates the Watch view token. With `preserve_state: true` (desktop + `workspace_id`), recycle and parked-idle expiry export the Firefox profile into the workspace's reserved `seat-state/` blob first; park and lease-TTL park do not export.

### Where durable files live

```text
workspace (gateway volume, forkable)
   ├─ artifacts/   ← explicit …/workspace/export · …/import (SEAT_WORK_DIR mirror)
   └─ seat-state/firefox.tar.gz   ← opt-in preserve_state profile snapshot (reserved; never served as an artifact)
session → seat → SEAT_WORK_DIR (hot, wiped on recycle)
```

Recording journals are separate (`record: true`) and survive park/recycle for audit.

---

## Isolation (today vs later)

| Layer | Today |
|-------|--------|
| Per seat | One container (or phone worker + device) |
| Hosted tenants | Soft tenant scoping — shared-pool PAYG (keys, quotas, rate limits, wallet gating); optional `seat_ids` allowlist for reserved tenants — [hosted-security.md](hosted-security.md) |
| Harder box | Deferred opt-in microVM tier — [`.cursor/plans/microvm_seat_isolation.plan.md`](../.cursor/plans/microvm_seat_isolation.plan.md) |
