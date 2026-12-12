#!/bin/sh
# Fail fast if the inventory mount is missing (Docker turns a missing host
# file into an empty directory at the container path).
set -eu

INV="${WORKER_INVENTORY_PATH:-}"
if [ -n "$INV" ]; then
  if [ -d "$INV" ]; then
    echo "FATAL: WORKER_INVENTORY_PATH is a directory: $INV" >&2
    echo "Hint: host WORKER_INVENTORY_FILE was missing; Docker mounted an empty dir." >&2
    echo "Fix: set WORKER_INVENTORY_FILE in .env to an existing JSON file, then recreate the gateway." >&2
    exit 1
  fi
  if [ ! -f "$INV" ]; then
    echo "FATAL: WORKER_INVENTORY_PATH is not a file: $INV" >&2
    exit 1
  fi
elif [ "${REQUIRE_WORKER_INVENTORY:-}" = "1" ] || [ "${REQUIRE_WORKER_INVENTORY:-}" = "true" ]; then
  echo "FATAL: REQUIRE_WORKER_INVENTORY set but WORKER_INVENTORY_PATH is empty" >&2
  exit 1
fi

# Burst: kubeconfig from the Mac often has server: https://127.0.0.1:… which is
# unreachable inside this container. Rewrite to a host reachable from Docker
# (OrbStack: k8s.orb.local after `orb config set k8s.kubeconfig_use_domain true`,
# or set SEAT_BURST_KUBE_SERVER_HOST). Copies to a writable path — mount stays :ro.
KC_SRC="${KUBECONFIG:-}"
KC_HOST="${SEAT_BURST_KUBE_SERVER_HOST:-}"
if [ -n "$KC_SRC" ] && [ -f "$KC_SRC" ] && [ -n "$KC_HOST" ]; then
  KC_DST="/tmp/apron-kubeconfig"
  # Replace 127.0.0.1 / localhost in cluster server URLs only (simple sed).
  sed -E \
    -e "s#(server: https?://)127\\.0\\.0\\.1(:[0-9]+)#\\1${KC_HOST}\\2#g" \
    -e "s#(server: https?://)localhost(:[0-9]+)#\\1${KC_HOST}\\2#g" \
    "$KC_SRC" >"$KC_DST"
  chmod 600 "$KC_DST"
  export KUBECONFIG="$KC_DST"
  echo "entrypoint: KUBECONFIG rewritten server host → ${KC_HOST}"
fi

exec uvicorn app:app --host 0.0.0.0 --port 9000
