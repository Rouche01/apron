# Demo: seat + vision LLM

Product-shaped agent host using **`@useapron/seat`** + **`@useapron/client`** (^0.1.3). Inference stays **outside** Apron — you supply a vision API key.

| Status | |
|--------|--|
| **Scaffold** | This folder — package, tsconfig, env template, stub entry |
| **Next** | Wire `SeatDecider` + `navigateToUrl` / loop evidence (plan: `seat_demos_vision_utility`) |

## Prerequisites

```bash
# Repo root
cp -n .env.example .env
docker compose up --build -d
curl -sf http://localhost:9000/health
```

`UTILITY_TOOLS` is **not** required for this demo (no Kimoyo yet).

## Setup

```bash
cd demos/seat-vision
cp -n .env.example .env   # set COMPUTER_* (+ LLM keys when decide lands)
npm install
npm run typecheck
```

## Run

```bash
npm start
```

Today the stub only checks gateway env and exits. Full loop lands with the next plan todos (`demo1-decide`, `demo1-evidence`).

## Env

See [`.env.example`](.env.example). Gateway vars match the Compose stack; LLM vars are reserved for the decide step.
