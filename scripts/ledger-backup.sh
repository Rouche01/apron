#!/usr/bin/env bash
# Backup gateway durable state: tenants.json + wallet/usage ledgers.
#
# The prepaid wallet balance exists ONLY in wallet.jsonl (append-only JSONL,
# single writer) and tenant keys/entitlements live in tenants.json. Ledgers are
# appended without locking across processes, so copying a live file can catch a
# half-written line — quiesce the gateway (stop it, or copy during a window
# with no billing activity) before running this.
#
# The snapshot is staged and verified before it is moved into place: a torn
# line or invalid JSON makes the script exit non-zero and no snapshot is left
# behind, so a corrupt backup can never be mistaken for a good one.
#
# Usage:
#   scripts/ledger-backup.sh --out DIR [--tenants PATH] [--usage-dir DIR]
#
# Env fallbacks:
#   TENANTS_PATH            tenants.json file path (default: --tenants)
#   USAGE_DIR               ledger directory (default: --usage-dir)
#   POOL_STATE_DIR          fallback for USAGE_DIR/usage
#
# Exit codes: 0 ok · 2 source missing / nothing backed up · 3 usage error
set -euo pipefail

OUT_DIR=""
TENANTS=""
USAGE_DIR_PATH=""
TENANTS_EXPLICIT=0

usage() {
  cat <<'EOF'
Usage: ledger-backup.sh --out DIR [--tenants PATH] [--usage-dir DIR]

  --out DIR        Destination directory (a timestamped subdir is created)
  --tenants PATH   tenants.json FILE (default: $TENANTS_PATH); required to exist
  --usage-dir DIR  directory holding wallet.jsonl + usage.jsonl
                   (default: $USAGE_DIR, else $POOL_STATE_DIR/usage)

Notes:
  * Ledgers are single-writer append-only files — quiesce the gateway (or copy
    when no billing activity is in flight) so a partial line is never captured.
  * The snapshot is verified (JSON parse of tenants.json + every JSONL line)
    before it is moved into place. A corrupt source fails non-zero and leaves
    no snapshot behind.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out)
      [[ $# -ge 2 ]] || { echo "--out requires a value" >&2; exit 3; }
      OUT_DIR="$2"; shift 2 ;;
    --tenants)
      [[ $# -ge 2 ]] || { echo "--tenants requires a value" >&2; exit 3; }
      TENANTS="$2"; TENANTS_EXPLICIT=1; shift 2 ;;
    --usage-dir)
      [[ $# -ge 2 ]] || { echo "--usage-dir requires a value" >&2; exit 3; }
      USAGE_DIR_PATH="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown arg: $1" >&2; usage; exit 3 ;;
  esac
done

if [[ -z "$OUT_DIR" ]]; then
  echo "--out DIR is required" >&2
  usage
  exit 3
fi

if [[ "$TENANTS_EXPLICIT" -eq 0 ]]; then
  TENANTS="${TENANTS:-${TENANTS_PATH:-}}"
fi
if [[ -z "$USAGE_DIR_PATH" ]]; then
  if [[ -n "${USAGE_DIR:-}" ]]; then
    USAGE_DIR_PATH="$USAGE_DIR"
  elif [[ -n "${POOL_STATE_DIR:-}" ]]; then
    USAGE_DIR_PATH="${POOL_STATE_DIR%/}/usage"
  fi
fi

if [[ -z "$TENANTS" && -z "$USAGE_DIR_PATH" ]]; then
  echo "nothing to back up: set --tenants/--usage-dir (or TENANTS_PATH / USAGE_DIR / POOL_STATE_DIR)" >&2
  exit 3
fi

if [[ -n "$TENANTS" && ! -f "$TENANTS" ]]; then
  echo "tenants file not found: $TENANTS" >&2
  exit 2
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required for snapshot verification" >&2
  exit 3
fi

mkdir -p "$OUT_DIR"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
dest="$OUT_DIR/ledger-backup-$stamp.$$"
# Stage in a temp dir; only a verified snapshot is moved into place.
work="$(mktemp -d "${TMPDIR:-/tmp}/ledger-backup.XXXXXX")"
trap 'rm -rf "$work"' EXIT

copied=0
if [[ -n "$TENANTS" ]]; then
  cp -p "$TENANTS" "$work/tenants.json"
  copied=$((copied + 1))
fi

if [[ -z "$USAGE_DIR_PATH" ]]; then
  echo "no ledger dir resolved (USAGE_DIR / POOL_STATE_DIR unset, --usage-dir omitted): wallet.jsonl NOT backed up" >&2
else
  for name in wallet.jsonl usage.jsonl; do
    if [[ -f "$USAGE_DIR_PATH/$name" ]]; then
      cp -p "$USAGE_DIR_PATH/$name" "$work/$name"
      copied=$((copied + 1))
    else
      echo "ledger missing, skipping: $USAGE_DIR_PATH/$name" >&2
    fi
  done
fi

if [[ "$copied" -eq 0 ]]; then
  echo "no files backed up" >&2
  exit 2
fi

# Verify every snapshot: tenants.json must match the strict loader shape
# (dict with a 'tenants' list of dict rows, no legacy api_keys/api_key_hashes);
# each JSONL ledger line must be a JSON object. Blank lines are ignored like the
# gateway readers do, but a torn/invalid line is a hard failure.
python3 - "$work" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
tenants = root / "tenants.json"
if tenants.exists():
    try:
        doc = json.loads(tenants.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        sys.exit(f"INVALID tenants.json: {e}")
    if not isinstance(doc, dict) or not isinstance(doc.get("tenants"), list):
        sys.exit("INVALID tenants.json: expected {'tenants': [...]}")
    for idx, row in enumerate(doc["tenants"]):
        if not isinstance(row, dict):
            sys.exit(f"INVALID tenants.json: row {idx} is not an object")
        if "api_keys" in row or "api_key_hashes" in row:
            sys.exit(
                f"INVALID tenants.json: row {idx} uses removed legacy api_keys/api_key_hashes"
            )

for name in ("wallet.jsonl", "usage.jsonl"):
    path = root / name
    if not path.exists():
        continue
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as e:
        sys.exit(f"UNREADABLE {name}: {e}")
    for lineno, line in enumerate(lines, start=1):
        raw = line.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            sys.exit(f"INVALID {name} line {lineno}: {e}")
        if not isinstance(data, dict):
            sys.exit(f"INVALID {name} line {lineno}: not a JSON object")
PY

# Manifest inside the snapshot so the checksums travel with the backup.
( cd "$work" && ls -1 | grep -v '^SHA256SUMS$' | if command -v sha256sum >/dev/null 2>&1; then xargs sha256sum; else xargs shasum -a 256; fi > SHA256SUMS )

mv "$work" "$dest"
trap - EXIT
chmod 700 "$dest" 2>/dev/null || true

echo "backup written: $dest"
( cd "$dest" && ls -1 && cat SHA256SUMS )
