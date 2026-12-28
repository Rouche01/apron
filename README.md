# Apron

**Lease exclusive computers for any agent — bring your own model.**

Self-hosted control plane for computer-use: warm Linux desktops (XFCE + Firefox) behind a gateway. Agents call HTTP (screenshot / act); humans watch via noVNC. Inference stays outside this repo.

**Requirements:** Docker with Compose v2. First `up --build` pulls/builds images and can take several minutes. Optional: `jq` for prettier JSON.

## Quick start (desktop)

No Compose profile needed — default stack is gateway + two desktop seats.

```bash
cp -n .env.example .env
docker compose up --build -d

export COMPUTER_API_TOKEN=dev-token   # must match .env
curl -s http://localhost:9000/health

# Lease a desktop seat
curl -s -H "Authorization: Bearer $COMPUTER_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"agent_id":"demo","job_id":"demo-job"}' \
  http://localhost:9000/v1/sessions
# Prefer: … | jq .   if jq is installed
```

Open the lease `vnc_url` for live Watch. Then screenshot → model → action → release:

```bash
SID=…   # session_id from the lease response

curl -s -H "Authorization: Bearer $COMPUTER_API_TOKEN" \
  "http://localhost:9000/v1/sessions/$SID/screenshot" | jq -r .image | head -c 64
echo …

curl -s -H "Authorization: Bearer $COMPUTER_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"type":"key","text":"ctrl+l"}' \
  "http://localhost:9000/v1/sessions/$SID/action"

# Soft release (park warm) — or add ?recycle=true to wipe and free
curl -s -H "Authorization: Bearer $COMPUTER_API_TOKEN" \
  -X DELETE "http://localhost:9000/v1/sessions/$SID"
```

- Gateway: `http://localhost:9000` ([OpenAPI](http://localhost:9000/docs))
- Admin UI (dashboard + guarded actions): `http://localhost:9000/admin` — paste a gateway Bearer token; it stays in browser `sessionStorage` and is sent only to same-origin `/v1`. Seats, workspaces/artifacts, recordings, plus confirmed workspace fork/delete, session recycle, and watch-control arm/disable. Disable with `ADMIN_UI=0` — [docs/admin-ui.md](docs/admin-ui.md)
- Desktop Watch: lease `vnc_url` (noVNC on `:6081` / `:6082`; carries a per-lease view token — view-only by default, control via `POST /v1/sessions/{id}/watch-control` code in the overlay; never log it)

Default inventory is two warm desktop seats (`gateway/workers.json`).

## Bind your agent

Tool shapes and curl / TypeScript / Python examples: **[BINDING.md](BINDING.md)**  
Typed client: [`packages/client`](packages/client) (`@useapron/client`) — optional; curl stays enough for the golden path  
Seat loop: [`packages/seat`](packages/seat) (`@useapron/seat`) — observe → decide → act on top of the client  
OpenAI / Anthropic-style JSON: [`schemas/`](schemas/)  
Public HTTP contract (auth, lease/park/recycle, **503**, freeze notes): **[docs/v1.md](docs/v1.md)**

Loop: `POST /v1/sessions` → screenshot → model → `POST …/action` → `DELETE /v1/sessions/{id}`

## Docs for contributors / ops

What Apron is for and where the boundary sits: **[docs/goal.md](docs/goal.md)**  
Repo boundaries (this repo = infra + `/v1` + internal operator console; hosted customer web app = `apron-web`): **[docs/boundaries.md](docs/boundaries.md)**  
How seats are built and wired (desktop / phone diagrams, lease · park · recycle): **[docs/architecture.md](docs/architecture.md)**  
Repo layout, env vars, reverse-proxy notes: **[AGENTS.md](AGENTS.md)**

## Advanced profiles

Not required for the desktop golden path. How to enable each profile and inventory file: **[docs/profiles.md](docs/profiles.md)**
k3s / OrbStack burst how-to: **[deploy/k3s/README.md](deploy/k3s/README.md)** · self-host prod checklist: **[docs/self-host-burst-prod.md](docs/self-host-burst-prod.md)**
Hosted multi-customer API keys (soft seat isolation): **[docs/hosted.md](docs/hosted.md)** · security note: **[docs/hosted-security.md](docs/hosted-security.md)**

| Profile | What |
|---------|------|
| **Physical phone** | ADB seat + scrcpy Watch (`COMPOSE_PROFILES=phone`) |
| **Cloud phone** | Vendor session via `CloudPhoneProvider` (`phone-cloud`) |
| **k3s burst** | On-demand seats when reserved inventory is full |

Phone without `seat_id` leases **cloud** seats only; pin a physical device with `"seat_id"` after register/bind.

## Verify install

After `docker compose up --build -d`:

```bash
./scripts/oss-smoke.sh

# Optional: seat utilities demo (needs UTILITY_TOOLS=1 on workers)
python3 demos/utility_loop.py
```

Release gate (clone → lease → act → recycle → recordings + CI): [docs/oss-smoke.md](docs/oss-smoke.md).  
More demos: [`demos/`](demos/).  
Public launch hygiene (secrets, tag): [docs/oss-launch.md](docs/oss-launch.md) · [CHANGELOG.md](CHANGELOG.md). Maintainer release tracks (`v*` / `client-v*` / `seat-v*`): [docs/release.md](docs/release.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security reports: [SECURITY.md](SECURITY.md).

## License

[Apache License 2.0](LICENSE)
