#!/usr/bin/env bash
# Static exposure check for the hosted deployment shape:
#   * worker-control ports are not published (existing static check)
#   * docker-compose.hosted.yml (+ override, if present) publishes only
#     loopback-bound ports
#   * k3s manifests do not expose seats via hostNetwork / hostPort / NodePort /
#     LoadBalancer
#
# Live external reachability (from outside the host) must still be probed on
# the real box — see docs/hosted-ops.md "Security rehearsals".
#
# Usage: scripts/hosted-reachability-check.sh
# Exit: 0 clean | 1 findings
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

fail=0

# 1) Worker control port rules (existing static check). Pass both compose files
# plus the override explicitly: the helper only auto-adds the override when no
# args are given.
compose_files=()
for cf in docker-compose.yml docker-compose.hosted.yml docker-compose.override.yml; do
  if [[ -f "$cf" ]]; then
    compose_files+=("$cf")
  fi
done
if [[ ${#compose_files[@]} -gt 0 ]]; then
  if ! bash scripts/hosted-security-check.sh "${compose_files[@]}"; then
    fail=1
  fi
fi

# 2) Hosted compose (+ override): every published port must be loopback-bound.
check_loopback_binds() {
  local compose_path="$1"
  python3 - "$compose_path" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
lines = path.read_text(encoding="utf-8").splitlines()
bad = []
in_ports = False
ports_indent = 0

def check_value(value: str) -> None:
    value = value.strip().strip('"').strip("'")
    if not value:
        return
    if not value.startswith("127.0.0.1:"):
        bad.append(value)

i = 0
while i < len(lines):
    raw = lines[i]
    stripped = raw.strip()
    i += 1
    if not stripped or stripped.startswith("#"):
        continue
    indent = len(raw) - len(raw.lstrip())
    if stripped.startswith("ports:"):
        rest = stripped[len("ports:"):].strip()
        if rest.startswith("["):
            # Flow style: ports: ["9000:9000", "127.0.0.1:9001:9001"]
            inner = rest[1:]
            if inner.endswith("]"):
                inner = inner[:-1]
            for item in re.findall(r"""(?:"([^"]*)"|'([^']*)'|([^,\s][^,]*))""", inner):
                value = next((g for g in item if g), "")
                check_value(value)
        else:
            in_ports = True
            ports_indent = indent
        continue
    if in_ports:
        if stripped.startswith("ports:"):
            continue
        is_item = stripped.startswith("-")
        if is_item and indent >= ports_indent:
            check_value(stripped[1:])
            continue
        if indent <= ports_indent:
            in_ports = False

if bad:
    for value in bad:
        print(f"FAIL: non-loopback publish '{value}' in {path} (bind 127.0.0.1:...)", file=sys.stderr)
    sys.exit(1)
PY
}

for cf in docker-compose.hosted.yml docker-compose.override.yml; do
  if [[ -f "$cf" ]]; then
    if check_loopback_binds "$cf"; then
      echo "checked loopback binds in $cf"
    else
      fail=1
    fi
  fi
done

# 3) k3s manifests: no direct host-network / node-level exposure.
if [[ -d deploy/k3s ]]; then
  while IFS= read -r hit; do
    # Skip comment-only lines so prose mentioning hostNetwork doesn't fail.
    local_stripped="${hit#*:}"
    local_stripped="$(echo "${local_stripped#*:}" | sed 's/^[[:space:]]*//')"
    if [[ "$local_stripped" == \#* ]]; then
      continue
    fi
    echo "FAIL: $hit" >&2
    fail=1
  done < <(
    grep -nE 'hostNetwork:[[:space:]]*("?)true("?)($|[[:space:]])|hostPort:|\btype:[[:space:]]*(NodePort|LoadBalancer)\b' \
      deploy/k3s/*.yaml deploy/k3s/*.yaml.template 2>/dev/null || true
  )
  echo "checked deploy/k3s/* manifests for hostNetwork/hostPort/NodePort/LoadBalancer"
fi

if [[ "$fail" -ne 0 ]]; then
  echo "hosted-reachability-check: FAILED" >&2
  exit 1
fi
echo "hosted-reachability-check: passed"
exit 0
