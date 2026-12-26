# Demos

Runnable **agent hosts** against a local Apron gateway. Inference stays outside the gateway/worker — these scripts decide and call `/v1`.

## Matrix

| Path | Shows | `UTILITY_TOOLS` | Seed | LLM / key | Package |
|------|--------|:---------------:|:----:|-----------|---------|
| [`utility_loop.py`](utility_loop.py) | Raw HTTP: kebab + `image-resize` marker → workspace export/recycle/import (+ optional quota 413) | **1** | **yes** | — | curl-style learning |
| [`seat-vision/`](seat-vision/) | `runSeatSession` + vision (or stub) → navigate → act → journal | — | — | Optional (`SEAT_VISION_STUB=1` or OpenAI/Anthropic) | `@useapron/seat` ≥0.1.5 |
| [`seat-hybrid/`](seat-hybrid/) | Navigate + `image-resize` on `seeded.png` (scripted) → journal | **1** | **yes** | — (scripted) | `@useapron/seat` ≥0.1.5 |
| [`utility-agent/`](utility-agent/) | NL → search → rank → describe → fill → run (no vision); `npm run stress` | **1** | only if resize goal | `JEV_API_KEY` (default); heuristic escapes | `@useapron/seat` ≥0.1.5 |
| [`pi-mcp/`](pi-mcp/) | Two `@useapron/mcp` processes: Agent A GUI-writes + parks, Agent B resumes the durable workspace on another seat → fork → recycle | — | — | — | `@useapron/mcp` (built checkout) |
| [`fixtures/seat-work-seed/`](fixtures/) | `seeded.png` bind → `/opt/apron-seed` → `SEAT_WORK_DIR` | — | source | — | Compose default mount |

**Seed:** Compose mounts `demos/fixtures/seat-work-seed` into desktop workers; boot/hard-recycle re-copy into work. Helper: [`scripts/seed-seat-work.sh`](../scripts/seed-seat-work.sh). See [fixtures/README.md](fixtures/README.md).

## Evidence (fail closed)

| Demo | Pass bar |
|------|----------|
| **utility_loop** | Kebab `hello-apron-utility`; journal screenshot + utility ops; `resized.png` survives export → recycle → import; optional quota 413 when `SEAT_WORK_MAX_BYTES` ≤1MiB (or `DEMO_QUOTA_FILL=1`) |
| **seat-vision** | Recording for `job_id`; loop `done`; journal screenshot + action |
| **seat-hybrid** | Navigate actions + utility trio; run `files` includes `resized.png` |
| **utility-agent** | Rank+fill pick tool/args; journal utility trio; kebab text or output file; stress matrix fail-closed |
| **pi-mcp** | Agent A parks → manifest lists `note.txt` (19 B); fresh MCP process on desk2 imports it, GUI appends (38 B), forks, recycles; both workspaces survive |

## vs `scripts/` and `packages/`

| | Role |
|--|------|
| [`scripts/oss-smoke.sh`](../scripts/oss-smoke.sh) | **CI / release golden path** — lease → act → recycle (no Kimoyo, no LLM). See [docs/oss-smoke.md](../docs/oss-smoke.md). |
| **Demos** | Pedagogical product-shaped hosts (seat loop, utilities, optional vision). Not required for OSS smoke. |
| **`@useapron/seat`** | Prefer ≥0.1.5 (`runSeatSession` + `UtilityToolRanker` / `UtilityArgsFiller`) for new TS demos. |
| **`@useapron/client`** | Advanced control / custom engines; seat re-exports the happy path. |
| **`utility_loop.py`** | Minimal HTTP binding for utilities — keep for teaching raw `/v1`. |

Related plans: [seat demos](../.cursor/plans/seat_demos_vision_utility.plan.md) · [utility tool rank / Jev](../.cursor/plans/utility_tool_rank.plan.md) · [workspace artifacts](../.cursor/plans/workspace_artifacts.plan.md).

## Prerequisites

```bash
cp -n .env.example .env
docker compose up --build -d
curl -sf http://localhost:9000/health
```

For Kimoyo demos, set `UTILITY_TOOLS=1` in `.env` and recreate workers if they were started without it.

### utility_loop

```bash
# UTILITY_TOOLS=1 + seed mount (resized.png marker). Gateway must include /v1/workspaces.
python3 demos/utility_loop.py

# Fast quota 413 dogfood (optional):
# SEAT_WORK_MAX_BYTES=8192 WORKSPACE_MAX_BYTES=1048576 docker compose up --build -d
# python3 demos/utility_loop.py
```

### seat-vision

```bash
cd demos/seat-vision && npm install
SEAT_VISION_STUB=1 npm start
# live: OPENAI_API_KEY or ANTHROPIC_API_KEY, omit STUB
```

### seat-hybrid

```bash
# UTILITY_TOOLS=1 + seed (Compose mount or ./scripts/seed-seat-work.sh)
cd demos/seat-hybrid && npm install && npm start
```

### utility-agent

```bash
cd demos/utility-agent && cp -n .env.example .env   # set JEV_API_KEY
npm install && npm start
# resize: SEAT_UTILITY_GOAL='Resize seeded.png to width 32 as resized.png' npm start
# stress: npm run stress
```

### pi-mcp

```bash
cd demos/pi-mcp && cp -n .env.example .env
npm install && npm run demo
```

Needs the built MCP server (`cd packages/mcp && npm install && npm run build`); pi walkthrough + assertions: [`pi-mcp/README.md`](pi-mcp/README.md).
