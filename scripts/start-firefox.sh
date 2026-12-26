#!/bin/bash
# Launch Firefox ESR with the dedicated relay-agent profile.
# Callers run this in the background or via Popen (POST /session/begin).
set -euo pipefail

PROFILE="${FIREFOX_PROFILE:-/home/agent/.mozilla/firefox/relay-agent}"

if [[ "${FIREFOX_KEEP_SESSION:-0}" == "1" ]]; then
  # Restored seat state: keep sessionstore.jsonlz4 so startup.page=3 reopens tabs.
  rm -f "$PROFILE/.parentlock" 2>/dev/null || true
else
  # Clear crash/session restore artifacts so a prior pkill never resurfaces UI.
  rm -f \
    "$PROFILE/sessionstore.jsonlz4" \
    "$PROFILE/recovery.jsonlz4" \
    "$PROFILE/.parentlock" \
    2>/dev/null || true
  rm -rf "$PROFILE/sessionstore-backups" 2>/dev/null || true
fi

mkdir -p "$PROFILE"
exec firefox-esr -profile "$PROFILE" --no-remote
