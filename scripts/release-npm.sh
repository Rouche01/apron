#!/usr/bin/env bash
# Cut an npm package release: tag client-vX.Y.Z, seat-vX.Y.Z, or mcp-vX.Y.Z on origin/main.
# Triggers publish-client.yml / publish-seat.yml / publish-mcp.yml (npm + non-Latest GitHub Release).
# See docs/release.md — publish client before seat/mcp when its API changed.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/release-npm.sh <client|seat|mcp> <X.Y.Z> [--dry-run] [--skip-tests] [--yes]

Creates tag client-vX.Y.Z, seat-vX.Y.Z, or mcp-vX.Y.Z on origin/main and pushes it.
package.json "version" must already equal X.Y.Z on HEAD.

For seat and mcp: dependency @useapron/client must be a registry range (not file:../client),
and that client version should already be on npm.

Options:
  --dry-run      Print actions only; do not tag or push
  --skip-tests   Skip npm test in the package directory
  --yes          Do not prompt for confirmation

Examples:
  scripts/release-npm.sh client 0.1.3 --dry-run
  scripts/release-npm.sh client 0.1.3
  scripts/release-npm.sh seat 0.1.3
  scripts/release-npm.sh mcp 0.4.0
EOF
}

PKG_KIND=""
VERSION=""
DRY_RUN=0
SKIP_TESTS=0
ASSUME_YES=0

for arg in "$@"; do
  case "$arg" in
    -h|--help)
      usage
      exit 0
      ;;
    --dry-run) DRY_RUN=1 ;;
    --skip-tests) SKIP_TESTS=1 ;;
    --yes|-y) ASSUME_YES=1 ;;
    -*)
      echo "unknown option: $arg" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [[ -z "$PKG_KIND" ]]; then
        PKG_KIND="$arg"
      elif [[ -z "$VERSION" ]]; then
        VERSION="$arg"
      else
        echo "unexpected argument: $arg" >&2
        usage >&2
        exit 2
      fi
      ;;
  esac
done

if [[ -z "$PKG_KIND" || -z "$VERSION" ]]; then
  usage >&2
  exit 2
fi

case "$PKG_KIND" in
  client|seat|mcp) ;;
  *)
    echo "package must be client, seat, or mcp (got: $PKG_KIND)" >&2
    usage >&2
    exit 2
    ;;
esac

if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.]+)?$ ]]; then
  echo "version must look like X.Y.Z (got: $VERSION)" >&2
  exit 2
fi

TAG="${PKG_KIND}-v${VERSION}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PKG_DIR="$ROOT/packages/$PKG_KIND"
cd "$ROOT"

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "not a git repository" >&2
  exit 1
fi

if [[ -n "$(git status --porcelain)" ]]; then
  echo "working tree is dirty; commit or stash first" >&2
  git status -sb >&2
  exit 1
fi

if [[ ! -f "$PKG_DIR/package.json" ]]; then
  echo "missing $PKG_DIR/package.json" >&2
  exit 1
fi

PKG_VERSION="$(node -p "require('$PKG_DIR/package.json').version")"
if [[ "$PKG_VERSION" != "$VERSION" ]]; then
  echo "packages/$PKG_KIND/package.json version is '$PKG_VERSION', expected '$VERSION'" >&2
  echo "Bump and merge to main before tagging." >&2
  exit 1
fi

NPM_NAME="$(node -p "require('$PKG_DIR/package.json').name")"

case "$PKG_KIND" in
  client) ACTION_NAME="Client" ;;
  seat) ACTION_NAME="Seat" ;;
  mcp) ACTION_NAME="MCP" ;;
esac

if [[ "$PKG_KIND" == "seat" || "$PKG_KIND" == "mcp" ]]; then
  CLIENT_DEP="$(node -p "require('$PKG_DIR/package.json').dependencies['@useapron/client'] || ''")"
  case "$CLIENT_DEP" in
    file:*)
      echo "packages/$PKG_KIND still depends on $CLIENT_DEP" >&2
      echo "Switch to ^X.Y.Z from npm, refresh the lock, merge, then re-run." >&2
      exit 1
      ;;
    "")
      echo "packages/$PKG_KIND missing @useapron/client dependency" >&2
      exit 1
      ;;
  esac
fi

git fetch origin main --tags

LOCAL_MAIN="$(git rev-parse main 2>/dev/null || true)"
ORIGIN_MAIN="$(git rev-parse origin/main)"
HEAD="$(git rev-parse HEAD)"

if [[ "$HEAD" != "$ORIGIN_MAIN" ]]; then
  echo "HEAD ($HEAD) is not origin/main ($ORIGIN_MAIN)." >&2
  echo "Checkout and update main first: git checkout main && git pull --ff-only" >&2
  exit 1
fi

if [[ -n "$LOCAL_MAIN" && "$LOCAL_MAIN" != "$ORIGIN_MAIN" ]]; then
  echo "local main differs from origin/main; run: git checkout main && git pull --ff-only" >&2
  exit 1
fi

if git rev-parse "$TAG" >/dev/null 2>&1; then
  echo "tag $TAG already exists locally" >&2
  exit 1
fi

if git ls-remote --exit-code --tags origin "refs/tags/$TAG" >/dev/null 2>&1; then
  echo "tag $TAG already exists on origin" >&2
  exit 1
fi

if [[ "$SKIP_TESTS" -eq 0 ]]; then
  echo "→ npm ci && npm test ($PKG_KIND)"
  (
    cd "$PKG_DIR"
    if [[ "$PKG_KIND" == "seat" ]]; then
      # Match CI when lock still used file:; registry installs just need seat npm ci.
      if node -p "require('./package.json').dependencies['@useapron/client']" | grep -q '^file:'; then
        (cd ../client && npm ci && npm run build)
      fi
    fi
    npm ci
    npm test
  )
else
  echo "→ skipping tests (--skip-tests)"
fi

echo
echo "Ready to release $NPM_NAME@$VERSION (tag $TAG) from origin/main"
echo "  commit: $(git rev-parse --short HEAD) $(git log -1 --pretty=%s)"
echo "  action: tag + push → Publish $ACTION_NAME (npm + GitHub Release, not Latest)"
if [[ "$PKG_KIND" == "seat" || "$PKG_KIND" == "mcp" ]]; then
  echo "  note:   ensure @useapron/client matching the $PKG_KIND range is already on npm"
fi
echo

if [[ "$ASSUME_YES" -eq 0 ]]; then
  read -r -p "Proceed? [y/N] " reply
  case "$reply" in
    y|Y|yes|YES) ;;
    *)
      echo "aborted"
      exit 1
      ;;
  esac
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "dry-run: would run:"
  echo "  git tag $TAG"
  echo "  git push origin $TAG"
  exit 0
fi

git tag "$TAG"
git push origin "$TAG"

echo
echo "Pushed $TAG. Watch Actions → Publish $ACTION_NAME."
echo "After green: npm view $NPM_NAME version"
echo "Checklist: docs/release.md"
