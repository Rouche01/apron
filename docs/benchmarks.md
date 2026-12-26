# CUA plumbing benchmarks

Baseline runs from [`scripts/bench-cua.py`](../scripts/bench-cua.py). The script measures the plumbing (gateway + worker) with **no model in the loop**, plus a scripted HN-style end-to-end task.

Run:

```bash
python3 scripts/bench-cua.py --iterations 10 --json docs/benchmarks/baseline-YYYY-MM-DD.json
```

## Baseline — 2026-12-26 (`@useapron/mcp` 0.2.0, local Compose)

Environment: local Compose stack on macOS dev host, warm desktop seat (`desk1`, 1280×720), gateway `http://localhost:9000`, 10 iterations. Full JSON: [`benchmarks/baseline-2026-12-26.json`](benchmarks/baseline-2026-12-26.json).

| Metric | p50 (ms) | p95 (ms) |
|---|---:|---:|
| lease | 5.30 | 5.30 |
| first screenshot | 64.56 | 64.56 |
| screenshot | 39.99 | 46.88 |
| click | 115.80 | 119.60 |
| type | 77.87 | 83.98 |
| key | 28.92 | 40.91 |
| scroll | 332.22 | 337.29 |
| workspace export | 25.40 | 40.46 |
| workspace import | 12.87 | 32.59 |

- Screenshot: 1280×720, ~35.5 KB PNG (p50)
- Scripted end-to-end task (open URL → screenshot → scroll → terminal note → export → recycle): **9.59 s wall, 16 tool calls**

Notes: `lease`, `first_screenshot`, and the end-to-end task are single-shot (`n=1`) per run. Timings include local Docker/loopback overhead. Compare runs on the same host/seat shape.
