# Demo: utility agent (NL → search → describe → run)

Stronger than [`../utility_loop.py`](../utility_loop.py): a structured planner builds the **search query + expect**, then a scripted `SeatDecider` runs **search → rank → describe → fill → run**. No vision; tool name and args default to **TypeSafe Jev** (`JEV_API_KEY`). Use `SEAT_DECIDE_BACKEND=heuristic` for offline CI.

## Prerequisites

```bash
# Repo .env
UTILITY_TOOLS=1

docker compose up -d
curl -sf http://localhost:9000/health
```

Resize goals also need the seed (`demos/fixtures/seat-work-seed`); kebab goals do not.

## Setup

```bash
cd demos/utility-agent
cp -n .env.example .env
npm install
npm run typecheck
```

## Run

```bash
# Default: kebab-case "Hello Apron Utility"
npm start

# Resize (needs seed in SEAT_WORK_DIR)
SEAT_UTILITY_GOAL='Resize seeded.png to width 32 as resized.png' npm start
```

## Evidence (fails closed)

- Recording for `job_id=utility-agent-demo`
- Loop `done` with utility `search` / `describe` / `run` (tool from rank; args from fill after describe)
- Run tool matches the plan
- **kebab:** live run body contains expected kebab text  
- **resize:** journal `files` includes the output name

## Env

See [`.env.example`](.env.example).
