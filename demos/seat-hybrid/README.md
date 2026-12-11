# Demo: browser + Kimoyo hybrid

Product-shaped host using **`@useapron/seat`** `runSeatSession` (^0.1.5): navigate Firefox, then **search → describe → run** `image-resize` on seeded seat-work files. Inference is a **scripted** `SeatDecider` (swap for vision later).

Flow: **`runSeatSession({ startUrl, record, recycle, decide })`** → assert journal (actions + utility ops + `resized.png` in run `files`).

## Prerequisites

```bash
# Repo root .env
UTILITY_TOOLS=1
# Seed mount is default in docker-compose (demos/fixtures/seat-work-seed)

# Rebuild so workers include seed-on-boot + mount demos/fixtures/seat-work-seed
docker compose up --build -d

curl -sf http://localhost:9000/health
```

Confirm seed inside a worker (optional):

```bash
docker compose exec worker-1 ls -la /home/agent/work /opt/apron-seed
# expect seeded.png in both after a rebuilt image boots
# If work is empty (old image): ./scripts/seed-seat-work.sh
```

## Setup

```bash
cd demos/seat-hybrid
cp -n .env.example .env
# COMPUTER_API_TOKEN — or rely on ../../.env
npm install
npm run typecheck
```

## Run

```bash
npm start
```

OK line prints session, recording URL, utility ops, and output file name from the journal.

## Evidence (fails closed)

- Recording for `job_id=seat-hybrid-demo`
- Loop `done` with ≥3 utility steps
- Journal: screenshot + action (navigate) + utility `search` / `describe` / `run`
- Run event `ok: true` and `files` includes `resized.png` (artifact evidence; recycle wipes the hot dir)

## Env

See [`.env.example`](.env.example). Seed docs: [`../fixtures/README.md`](../fixtures/README.md).
