# Demo: seat + vision LLM

Product-shaped agent host using **`@useapron/seat`** + **`@useapron/client`** (^0.1.3). Inference stays **outside** Apron.

Flow: **lease (`record: true`) → `navigateToUrl` → observe → vision `decide` → act\*** → recycle.

| Status | |
|--------|--|
| **Decide** | OpenAI-compatible or Anthropic vision → `act` / `done` / `need_human` (no utility yet) |
| **Next** | Stronger evidence asserts (`demo1-evidence`) |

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
# Set COMPUTER_API_TOKEN (+ OPENAI_API_KEY or ANTHROPIC_API_KEY)
npm install
npm run typecheck
```

## Run

```bash
# Live vision
npm start

# Wire without an LLM key (stub Escape + done)
SEAT_VISION_STUB=1 npm start
```

Prints `vncUrl`, recording path hint, and per-step decisions. Exit `0` on `done`, `2` on `need_human`, `1` on errors/stuck.

## Env

See [`.env.example`](.env.example). Loads `.env` then falls back to repo-root `../../.env` for unset keys.
