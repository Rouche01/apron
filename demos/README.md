# Demos

Runnable examples against a **local** Apron gateway. Inference stays outside — these scripts are the “agent host.”

| Path | What it shows |
|------|----------------|
| [`utility_loop.py`](utility_loop.py) | Lease (`record=true`) → screenshot → utility search/describe/run → recycle → **assert** kebab + recording journal |
| [`seat-vision/`](seat-vision/) | **Scaffold** — `@useapron/seat` + `@useapron/client` ^0.1.3; BYO vision LLM (decide/evidence next) |

**Evidence (demo exits non‑zero on failure):** lease journal on; kebab output must be `hello-apron-utility`; `GET /v1/recordings/{session_id}` must list `screenshot` plus utility ops `search` / `describe` / `run`.

**vs `scripts/`:** `scripts/oss-smoke.sh` is the CI/release golden path (lease/act/recordings). Demos are pedagogical and may require optional features (`UTILITY_TOOLS=1`).

**vs `packages/`:** Prefer demos for copy-paste HTTP learning. Product path: `@useapron/client` `type: "utility"` and `@useapron/seat` `kind: "utility"` (≥0.1.3).

## Prerequisites

```bash
cp -n .env.example .env
# Enable seat utilities:
#   UTILITY_TOOLS=1
docker compose up --build -d
curl -sf http://localhost:9000/health
```

Then:

```bash
python3 demos/utility_loop.py
# OK line prints session id + /v1/recordings/{id} path
```
