#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

BRANCH="${1:-main}"

# Safety check: verify no live data/ secrets or private credential docs are tracked
LEAKED="$(git ls-files | grep -v '^data/adapter\.example\.json$' | grep -E '^data/|含云端密码|\.env$' || true)"
if [[ -n "$LEAKED" ]]; then
  echo "[ABORT] Refusing to push sensitive or per-node runtime files:" >&2
  echo "$LEAKED" >&2
  exit 1
fi

echo "=== [1/2] Pushing ${BRANCH} to GitHub private repository ==="
git push origin "$BRANCH"

if [[ -n "${FLOW_CLOUD_SSH:-}" ]]; then
  CLOUD_PORT="${FLOW_CLOUD_SSH_PORT:-63238}"
  CLOUD_DIR="${FLOW_CLOUD_DIR:-/opt/flow-cloud/flow-video-adapter}"
  echo "=== [2/2] Triggering Cloud Hub git pull & restart on ${FLOW_CLOUD_SSH}:${CLOUD_PORT} ==="
  ssh -p "$CLOUD_PORT" "$FLOW_CLOUD_SSH" "bash ${CLOUD_DIR}/deployment/git/update-cloud.sh ${BRANCH}"
else
  echo "=== [2/2] Push complete. (Tip: export FLOW_CLOUD_SSH=root@154.64.246.202 to auto-update Cloud on push) ==="
fi
