# Demo: seat + vision LLM

Product-shaped agent host using **`@useapron/seat`** + **`@useapron/client`** (^0.1.3). Inference stays **outside** Apron.

Flow: **lease (`record: true`) → `navigateToUrl` → observe → vision `decide` → act\*** → recycle → **assert recording journal**.

## Evidence (fails closed)

- Lease returns `recording: true`
- `session_id` + `vnc_url` present
- Loop ends `stoppedReason: "done"` with ≥1 step (exit `2` on `need_human`)
- After recycle: `GET /v1/recordings/{id}` lists **screenshot** + **action** events (`job_id=seat-vision-demo`)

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
