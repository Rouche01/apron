# Demo fixtures

## `seat-work-seed/`

Read-only tree mounted into desktop workers at `/opt/apron-seed` (Compose).

On **boot** and after each **hard recycle**, the worker copies these files into `SEAT_WORK_DIR` (`/home/agent/work` by default). Soft park does **not** wipe or re-seed.

| File | Purpose |
|------|---------|
| `seeded.png` | 64×64 sample for Kimoyo resize/convert (demos 2–3) |

**Env (optional):**

| Variable | Default | Meaning |
|----------|---------|---------|
| `SEAT_SEED_HOST_DIR` | `./demos/fixtures/seat-work-seed` | Host path Compose bind-mounts |
| `SEAT_SEED_DIR` | `/opt/apron-seed` | In-container seed path |

This is a **temporary** stand-in until [workspace artifacts](../../.cursor/plans/workspace_artifacts.plan.md) (import/export). Do not `docker exec` to plant files for the happy path.

**Wipe-on-recycle:** recycle clears seat work, then re-copies from the seed mount — host fixtures stay intact (`:ro`).
