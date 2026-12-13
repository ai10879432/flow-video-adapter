#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

BRANCH="${1:-main}"
OLD_HEAD="$(git rev-parse HEAD)"

echo "=== [1/3] Pulling latest origin/${BRANCH} on Cloud Hub ==="
git fetch origin "$BRANCH"
git merge --ff-only "origin/${BRANCH}"
NEW_HEAD="$(git rev-parse HEAD)"

if [[ "$OLD_HEAD" != "$NEW_HEAD" ]]; then
  echo "Updated ${OLD_HEAD:0:8} -> ${NEW_HEAD:0:8}:"
  git log --oneline "${OLD_HEAD}..${NEW_HEAD}"
  if git diff --name-only "$OLD_HEAD" "$NEW_HEAD" | grep -qE '^(deployment/cloud/patch_sub2api_cloud\.py|patches/sub2api)'; then
    echo "=== Detected Sub2API patch updates; rebuilding Sub2API ==="
    bash "$ROOT/deployment/cloud/rebuild_sub2api_cloud.sh"
  fi
else
  echo "Already up to date (${NEW_HEAD:0:8})."
fi

echo "=== [2/3] Restarting flow-cloud-hub & flow-test-console ==="
systemctl restart flow-cloud-hub flow-test-console
sleep 2

echo "=== [3/3] Verifying Cloud Hub health ==="
systemctl is-active flow-cloud-hub flow-test-console sub2api caddy
curl -fsS http://127.0.0.1:18100/health
echo ""
