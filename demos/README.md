# Demos

Runnable examples against a **local** Apron gateway. Inference stays outside — these scripts are the “agent host.”

| Path | What it shows | Needs |
|------|----------------|--------|
| [`utility_loop.py`](utility_loop.py) | Lease (`record=true`) → utility search/describe/run → **assert** kebab + journal | `UTILITY_TOOLS=1` |
| [`seat-vision/`](seat-vision/) | TS `@useapron/seat` `runSeatSession` + BYO vision (or `SEAT_VISION_STUB=1`) → **assert** journal | Gateway + optional LLM key |
| [`seat-hybrid/`](seat-hybrid/) | Navigate + Kimoyo `image-resize` on `seeded.png` (scripted decide) → **assert** journal | `UTILITY_TOOLS=1` + seed |
| [`utility-agent/`](utility-agent/) | NL goal → plan → search/describe/run (no vision) → **assert** kebab or files | `UTILITY_TOOLS=1` (+ seed if resize) |
| [`fixtures/seat-work-seed/`](fixtures/seat-work-seed/) | Sample `seeded.png` for utilities (Compose bind; wipe+re-seed on recycle) | Desktop workers (default mount) |

**Evidence (demos exit non‑zero on failure):**

- **utility_loop:** kebab output `hello-apron-utility`; recording has screenshot + utility ops `search` / `describe` / `run`
- **seat-vision:** recording for `job_id`, loop `done`; journal has screenshot + action events
- **seat-hybrid:** navigate actions + utility search/describe/run; run `files` includes `resized.png`
- **utility-agent:** plan picks tool from goal; journal search/describe/run; kebab text or output file

**vs `scripts/`:** `scripts/oss-smoke.sh` is the CI/release golden path. Demos are pedagogical.

**vs `packages/`:** Prefer `@useapron/seat` ≥0.1.4 (`runSeatSession`) for product-shaped hosts; `@useapron/client` for advanced control; `utility_loop.py` is raw HTTP learning.

## Prerequisites

```bash
cp -n .env.example .env
docker compose up --build -d
curl -sf http://localhost:9000/health
```

### utility_loop (Kimoyo)

```bash
# .env: UTILITY_TOOLS=1  then rebuild workers
python3 demos/utility_loop.py
```

### seat-vision

```bash
cd demos/seat-vision && npm install
SEAT_VISION_STUB=1 npm start
# or set OPENAI_API_KEY / ANTHROPIC_API_KEY and omit STUB
```

### seat-hybrid

```bash
# .env: UTILITY_TOOLS=1  then recreate workers if needed
cd demos/seat-hybrid && npm install && npm start
```

### utility-agent

```bash
cd demos/utility-agent && npm install && npm start
# or: SEAT_UTILITY_GOAL='Resize seeded.png to width 32 as resized.png' npm start
```
