# Demos

Runnable examples against a **local** Apron gateway. Inference stays outside — these scripts are the “agent host.”

| Path | What it shows | Needs |
|------|----------------|--------|
| [`utility_loop.py`](utility_loop.py) | Lease (`record=true`) → utility search/describe/run → **assert** kebab + journal | `UTILITY_TOOLS=1` |
| [`seat-vision/`](seat-vision/) | TS `@useapron/seat` + BYO vision (or `SEAT_VISION_STUB=1`) → navigate → act → **assert** journal | Gateway + optional LLM key |

**Evidence (demos exit non‑zero on failure):**

- **utility_loop:** kebab output `hello-apron-utility`; recording has screenshot + utility ops `search` / `describe` / `run`
- **seat-vision:** `recording=true`, `vnc_url`, loop `done`; recording has screenshot + action events

**vs `scripts/`:** `scripts/oss-smoke.sh` is the CI/release golden path. Demos are pedagogical.

**vs `packages/`:** Prefer packages (`@useapron/client` / `@useapron/seat` ≥0.1.3) for product-shaped hosts; `utility_loop.py` is raw HTTP learning.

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
