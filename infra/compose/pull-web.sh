#!/usr/bin/env bash
# Publish the frontend build from the `deploy/web` branch, which CI writes only
# after the suite passes. New hashed assets land first and index.html is
# swapped last, so a visitor never gets a page whose files are missing, and
# assets from recent builds stay for tabs that are already open.
set -euo pipefail

REPO=/opt/jobpilot/web-src
WEB=/srv/jobpilot/web
STATE=/var/lib/jobpilot/web-sha
export GIT_SSH_COMMAND="ssh -i /root/.ssh/jobpilot_web_deploy -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"

[ -d "$REPO/.git" ] || git clone -q --depth 1 --branch deploy/web \
  git@github.com:Aithrex/jobpilot-frontend.git "$REPO"
git -C "$REPO" fetch -q --depth 1 origin deploy/web
NEW=$(git -C "$REPO" rev-parse FETCH_HEAD)
if [ "$NEW" = "$(cat "$STATE" 2>/dev/null || true)" ] &&
   [ "$NEW" = "$(git -C "$REPO" rev-parse HEAD)" ]; then
  # Repair missing chunks on the next poll without republishing the HTML.
  rsync -rlt --ignore-existing --chmod=D755,F644 "$REPO/assets/" "$WEB/assets/"
  exit 0
fi

# Git preserves mtimes on unchanged chunks. Start the retention window for
# the outgoing build now, even if a file has been in use for months.
if [ -d "$REPO/assets" ] && [ -d "$WEB/assets" ]; then
  (cd "$REPO" && find assets -type f -print0) |
    (cd "$WEB" && xargs -0 -r touch -c --)
fi

git -C "$REPO" checkout -q --force --detach FETCH_HEAD
rsync -rlt --chmod=D755,F644 --exclude .git --exclude index.html "$REPO/" "$WEB/"
install -m 0644 "$REPO/index.html" "$WEB/.index.html.new"
mv "$WEB/.index.html.new" "$WEB/index.html"
# Never prune a current asset, regardless of its source timestamp.
(
  cd "$WEB"
  find assets -type f -mtime +30 -print0 |
    while IFS= read -r -d '' asset; do
      if [ ! -e "$REPO/$asset" ]; then
        rm -f -- "$asset"
      fi
    done
)
echo "$NEW" > "$STATE"
echo "web deployed ${NEW:0:12}"
