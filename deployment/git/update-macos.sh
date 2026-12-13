#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

BRANCH="${1:-main}"
OLD_HEAD="$(git rev-parse HEAD)"

echo "=== [1/3] Pulling latest origin/${BRANCH} on macOS ==="
git pull --rebase origin "$BRANCH"
NEW_HEAD="$(git rev-parse HEAD)"

if [[ "$OLD_HEAD" != "$NEW_HEAD" ]]; then
  echo "Updated ${OLD_HEAD:0:8} -> ${NEW_HEAD:0:8}:"
  git log --oneline "${OLD_HEAD}..${NEW_HEAD}"
  if git diff --name-only "$OLD_HEAD" "$NEW_HEAD" | grep -q '^requirements'; then
    echo "=== [2/3] Syncing updated Python dependencies ==="
    .venv/bin/pip install -r requirements.txt
  fi
else
  echo "Already up to date (${NEW_HEAD:0:8})."
fi

echo "=== [3/3] Restarting macOS launchd services (com.flow.video-adapter & com.flow.test-console) ==="
launchctl kickstart -k "gui/$(id -u)/com.flow.video-adapter"
launchctl kickstart -k "gui/$(id -u)/com.flow.test-console" || true
sleep 2
curl --noproxy '*' -fsS http://127.0.0.1:18110/health
echo ""
