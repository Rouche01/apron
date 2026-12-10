#!/usr/bin/env bash
# One-shot: push host fixtures into running desktop workers' SEAT_WORK_DIR.
# Prefer Compose bind + automatic re-seed (default). Use this when the mount
# is missing or you changed fixtures without recycling.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SEED="${SEAT_SEED_HOST_DIR:-$ROOT/demos/fixtures/seat-work-seed}"
WORK="${SEAT_WORK_DIR:-/home/agent/work}"

if [[ ! -d "$SEED" ]]; then
  echo "seed dir missing: $SEED" >&2
  exit 1
fi

services=(worker-1 worker-2)
if [[ $# -gt 0 ]]; then
  services=("$@")
fi

for svc in "${services[@]}"; do
  echo "seed → $svc:$WORK  (from $SEED)"
  docker compose -f "$ROOT/docker-compose.yml" cp "$SEED/." "$svc:$WORK/"
done
echo "done (note: next hard recycle re-applies SEAT_SEED_DIR mount, not this cp)"
