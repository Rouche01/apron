#!/usr/bin/env bash
# Lightweight repository secret scan (no external tooling required).
# Complements external secret scanning (GitGuardian app, if installed): catches
# obvious live credentials committed to tracked files. Fixtures / docs / example
# env files are excluded so test doubles don't trip it. Findings print only
# file:line — never the matched secret content (CI logs can be public).
#
# Usage: scripts/secret-scan.sh
# Exit: 0 clean | 1 findings | 2 cannot scan
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if ! command -v git >/dev/null 2>&1 || ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "secret-scan: not a git work tree" >&2
  exit 2
fi

# Patterns for live credentials (ERE). Kept narrow on purpose: high-signal
# prefixes and obvious private-key blocks.
patterns=(
  'sk_live_[A-Za-z0-9]{10,}'
  'rk_live_[A-Za-z0-9]{10,}'
  'whsec_[A-Za-z0-9]{16,}'
  'pck_[A-Za-z0-9]{20,}'
  'ghp_[A-Za-z0-9]{20,}'
  'gho_[A-Za-z0-9]{20,}'
  'ghs_[A-Za-z0-9]{20,}'
  'ghu_[A-Za-z0-9]{20,}'
  'ghr_[A-Za-z0-9]{20,}'
  'github_pat_[A-Za-z0-9_]{20,}'
  'AKIA[0-9A-Z]{16}'
  '-----BEGIN (RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----'
  'cwa_[A-Za-z0-9_-]{20,}'
  'svc_[A-Za-z0-9_-]{20,}'
)
combined="$(IFS='|'; echo "${patterns[*]}")"

# Paths allowed to contain test/placeholder values (matched against tracked
# paths). NOTE: .github/workflows IS scanned (a pasted token there matters);
# nested *.env.example are skipped too.
exclude_re='((^|/)\.env\.example$|(^|/)tests?/|(^|/)test_[^/]*\.py$|(^|/)fixtures?/|\.md$|(^|/)docs/|package-lock\.json$|\.lock$|(^|/)scripts/secret-scan\.sh$)'

files="$(git ls-files)"
if [[ -z "$files" ]]; then
  echo "secret-scan: no tracked files" >&2
  exit 2
fi

found=0
while IFS= read -r file; do
  [[ -f "$file" ]] || continue
  if [[ "$file" =~ $exclude_re ]]; then
    continue
  fi
  while IFS= read -r match; do
    # Only print path:line — never echo the matched credential.
    echo "SECRET? $file:${match%%:*}" >&2
    found=$((found + 1))
  done < <(grep -nEI -- "$combined" "$file" 2>/dev/null || true)
done <<< "$files"

if [[ "$found" -ne 0 ]]; then
  echo "secret-scan: FAILED ($found finding(s))" >&2
  exit 1
fi
echo "secret-scan: passed (0 findings)"
exit 0
