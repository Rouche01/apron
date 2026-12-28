#!/usr/bin/env bash
# Cut a runtime / OSS release: annotated tag vX.Y.Z on origin/main.
# Triggers .github/workflows/release.yml (GitHub Release, Latest).
# Requires curated notes at docs/releases/vX.Y.Z.md (see docs/release.md).
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/release-runtime.sh <X.Y.Z> [--dry-run] [--yes]

Creates annotated tag vX.Y.Z on origin/main and pushes it.

Requires on the tagged commit:
  docs/releases/vX.Y.Z.md     curated GitHub Release body (required)
  docs/releases/vX.Y.Z.name   optional one-line release title

Options:
  --dry-run   Print actions only; do not tag or push
  --yes       Do not prompt for confirmation

Examples:
  scripts/release-runtime.sh 0.2.0 --dry-run
  scripts/release-runtime.sh 0.2.0
EOF
}

VERSION=""
DRY_RUN=0
ASSUME_YES=0

for arg in "$@"; do
  case "$arg" in
    -h|--help)
      usage
      exit 0
      ;;
    --dry-run) DRY_RUN=1 ;;
    --yes|-y) ASSUME_YES=1 ;;
    -*)
      echo "unknown option: $arg" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [[ -n "$VERSION" ]]; then
        echo "unexpected argument: $arg" >&2
        usage >&2
        exit 2
      fi
      VERSION="$arg"
      ;;
  esac
done

if [[ -z "$VERSION" ]]; then
  usage >&2
  exit 2
fi

if [[ ! "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.]+)?$ ]]; then
  echo "version must look like X.Y.Z (got: $VERSION)" >&2
  exit 2
fi

TAG="v${VERSION}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

NOTES_PATH="docs/releases/${TAG}.md"
NAME_PATH="docs/releases/${TAG}.name"

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "not a git repository" >&2
  exit 1
fi

if [[ -n "$(git status --porcelain)" ]]; then
  echo "working tree is dirty; commit or stash first" >&2
  git status -sb >&2
  exit 1
fi

if [[ ! -f "$NOTES_PATH" ]]; then
  echo "missing curated release notes: $NOTES_PATH" >&2
  echo "Write the GitHub Release body (see docs/release.md), commit it on main, then re-run." >&2
  exit 1
fi

if ! git cat-file -e "HEAD:${NOTES_PATH}" 2>/dev/null; then
  echo "$NOTES_PATH exists on disk but is not in HEAD; commit it before tagging." >&2
  exit 1
fi

# GitHub Release bodies render outside the repository tree: relative links
# (../docs/v1.md etc.) break on the release page. Require absolute URLs.
if grep -nE '\[[^]]+\]\(\.\.?/[^)]+\)' "$NOTES_PATH" >&2; then
  echo "relative markdown links found in $NOTES_PATH; use absolute URLs" >&2
  echo "(e.g. https://github.com/Rouche01/apron/blob/main/docs/v1.md) — see docs/release.md" >&2
  exit 1
fi

RELEASE_NAME="$TAG"
if [[ -f "$NAME_PATH" ]]; then
  if ! git cat-file -e "HEAD:${NAME_PATH}" 2>/dev/null; then
    echo "$NAME_PATH exists on disk but is not in HEAD; commit it before tagging." >&2
    exit 1
  fi
  RELEASE_NAME="$(tr -d '\r' < "$NAME_PATH" | sed -n '1p' | sed 's/[[:space:]]*$//')"
  if [[ -z "$RELEASE_NAME" ]]; then
    RELEASE_NAME="$TAG"
  fi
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

echo
echo "Ready to release runtime $TAG from origin/main"
echo "  commit: $(git rev-parse --short HEAD) $(git log -1 --pretty=%s)"
echo "  title:  $RELEASE_NAME"
echo "  notes:  $NOTES_PATH ($(wc -l < "$NOTES_PATH" | tr -d ' ') lines)"
echo "  action: annotated tag + push → Release runtime (GitHub Latest)"
echo
echo "----- notes preview (first 20 lines) -----"
sed -n '1,20p' "$NOTES_PATH"
echo "------------------------------------------"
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
  echo "  git tag -a $TAG -m \"Release $TAG\""
  echo "  git push origin $TAG"
  exit 0
fi

git tag -a "$TAG" -m "Release $TAG"
git push origin "$TAG"

echo
echo "Pushed $TAG. Watch Actions → Release runtime."
echo "Checklist: docs/release.md"
