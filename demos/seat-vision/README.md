# Demo: seat + vision LLM

Product-shaped agent host using **`@useapron/seat`** `runSeatSession` (^0.1.4). Inference stays **outside** Apron — import seat only (client is transitive).

Flow: **`runSeatSession({ record, recycle, startUrl, decide })`** → **assert recording journal**.

## Evidence (fails closed)

- A recording exists for `job_id=seat-vision-demo` (implies `record: true`)
- Loop ends `stoppedReason: "done"` with ≥1 step (exit `2` on `need_human`)
- After recycle (owned by the facade): `GET /v1/recordings/{id}` lists **screenshot** + **action** events

## Prerequisites

```bash
# Repo root
cp -n .env.example .env
docker compose up --build -d
curl -sf http://localhost:9000/health
```

`UTILITY_TOOLS` is **not** required.

## Setup

```bash
cd demos/seat-vision
cp -n .env.example .env
# Set COMPUTER_API_TOKEN (+ OPENAI_API_KEY or ANTHROPIC_API_KEY for live vision)
npm install
npm run typecheck
```

## Run

```bash
# Offline wiring + evidence (no LLM key)
SEAT_VISION_STUB=1 npm start

# Live vision
npm start
```

OK line prints `session`, `recording` URL, screenshot/action counts.

## Env

See [`.env.example`](.env.example). Loads `.env` then falls back to repo-root `../../.env` for unset keys.
