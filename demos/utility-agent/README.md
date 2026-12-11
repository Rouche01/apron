# Demo: utility agent (NL → search → rank → describe → fill → run)

Stronger than [`../utility_loop.py`](../utility_loop.py): a structured planner builds the **search query + expect**, then a scripted `SeatDecider` runs **search → rank → describe → fill → run**. No vision. Defaults inject `createJevUtilityRanker` / `createJevUtilityArgsFiller` (`JEV_API_KEY`). Offline escapes: `SEAT_RANK_BACKEND=heuristic`, `SEAT_FILL_BACKEND=heuristic` (degraded).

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
cp -n .env.example .env   # set JEV_API_KEY for default jev backend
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

## Stress matrix

Live goldens + fail-closed ambiguous case (Jev by default):

```bash
npm run stress
STRESS_ROUNDS=3 npm run stress
STRESS_CASES=kebab,resize npm run stress
```

| Case | Goal | Expect |
|------|------|--------|
| `kebab` | kebab-case Hello Apron Utility | `ok` → tool `case` |
| `snake` | snake_case same input | `ok` → tool `case` |
| `camel` | camelCase same input | `ok` → tool `case` |
| `resize` | seeded.png width 32 | `ok` → `image-resize` (not video) |
| `ambiguous` | “make it nicer somehow” | `need_human` or fail-closed |

Exit non-zero on first unexpected outcome. See plan [utility_tool_rank](../../.cursor/plans/utility_tool_rank.plan.md).

## Evidence (fails closed)

- Recording per `job_id`
- Loop `done` with utility `search` / `describe` / `run` (tool from rank; args from fill after describe)
- Run tool matches the plan
- **text goals:** live run body contains expected string  
- **resize:** journal `files` includes the output name

## Env

| Variable | Default | Notes |
|----------|---------|--------|
| `JEV_API_KEY` | — | Required for Jev rank and/or fill |
| `SEAT_RANK_BACKEND` | `jev` | `heuristic` = degraded ranker |
| `SEAT_FILL_BACKEND` | `jev` | `heuristic` = degraded filler (`SEAT_DECIDE_BACKEND` alias) |
| `SEAT_UTILITY_GOAL` | kebab-case Hello Apron Utility | NL goal |
| `STRESS_ROUNDS` / `STRESS_CASES` | `1` / all | Stress harness only |

See [`.env.example`](.env.example).
