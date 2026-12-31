#!/usr/bin/env bash
# Make a release: tag the current main as vX.Y.Z, push the tag, and create the Gitea release.
#
#   scripts/release.sh 1.2.0
#
# Before running: add a "## [1.2.0] - <date>" section to CHANGELOG.md and commit it.
# The Gitea push mirror then copies the tag to GitHub, where .github/workflows/release.yml builds
# and publishes ghcr.io/ericdano/hallpass:1.2.0 and creates the GitHub release.
# For the Gitea release page, set GITEA_TOKEN (Gitea: Settings > Applications, scope write:repository);
# without it the script prints the link to create it by hand.
set -euo pipefail
cd "$(dirname "$0")/.."

VERSION="${1:-}"
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$ ]] || { echo "Usage: $0 X.Y.Z" >&2; exit 1; }
TAG="v$VERSION"
REMOTE="${REMOTE:-origin}"
# Gitea address and repo from the remote's URL (https://host/owner/repo.git), unless set.
ORIGIN_URL="$(git remote get-url "$REMOTE" | sed -E 's#\.git$##; s#^git@([^:]+):#https://\1/#; s#//[^@/]+@#//#')"
GITEA_URL="${GITEA_URL:-$(echo "$ORIGIN_URL" | sed -E 's#^(https?://[^/]+)/.*#\1#')}"
GITEA_REPO="${GITEA_REPO:-$(echo "$ORIGIN_URL" | sed -E 's#^https?://[^/]+/##')}"

[[ "$(git rev-parse --abbrev-ref HEAD)" == "main" ]] || { echo "Switch to main first." >&2; exit 1; }
[[ -z "$(git status --porcelain --untracked-files=no)" ]] || { echo "Commit or stash your changes first." >&2; exit 1; }
git fetch -q "$REMOTE"
[[ "$(git rev-parse HEAD)" == "$(git rev-parse "$REMOTE/main")" ]] || { echo "main isn't the same as $REMOTE/main: push or pull first." >&2; exit 1; }
git rev-parse -q --verify "refs/tags/$TAG" >/dev/null && { echo "$TAG already exists." >&2; exit 1; }

NOTES="$(awk -v v="$VERSION" '$0 ~ "^## \\[?v?" v "\\]?([ ]|$)" {on=1; next} on && /^## / {exit} on {print}' CHANGELOG.md)"
[[ -n "${NOTES//[[:space:]]/}" ]] || { echo "CHANGELOG.md has no section for $VERSION." >&2; exit 1; }

git tag -a "$TAG" -m "Hall Pass $TAG"
git push "$REMOTE" "$TAG"
echo "Pushed $TAG."

if [[ -n "${GITEA_TOKEN:-}" ]]; then
  body="$(python3 -c 'import json,sys; print(json.dumps({"tag_name": sys.argv[1], "name": "Hall Pass " + sys.argv[1], "body": sys.argv[2], "prerelease": "-" in sys.argv[1]}))' "$TAG" "$NOTES")"
  curl -fsS -X POST -H "Authorization: token $GITEA_TOKEN" -H "Content-Type: application/json" \
       -d "$body" "$GITEA_URL/api/v1/repos/$GITEA_REPO/releases" >/dev/null
  echo "Gitea release: $GITEA_URL/$GITEA_REPO/releases/tag/$TAG"
else
  echo "Create the Gitea release page (optional): $GITEA_URL/$GITEA_REPO/releases/new?tag=$TAG"
fi
echo "GitHub builds the image when the mirror syncs: https://github.com/ericdano/hallpass/actions"
