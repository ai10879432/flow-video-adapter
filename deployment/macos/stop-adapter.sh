#!/usr/bin/env bash
set -euo pipefail

# Safely stop or restart Flow Video Adapter on macOS after checking in-flight jobs (read-only JSON scan).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
FORCE="${1:-}"

ACTIVE_JOBS="$("$ROOT/.venv/bin/python" -c '
import json, pathlib
root = pathlib.Path("'"$ROOT"'") / "data" / "jobs"
active = []
if root.is_dir():
    for p in root.glob("*.json"):
        if p.stat().st_size > 262144:
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if d.get("node_id", "mac") in ("mac", "local") and d.get("status") in (
                "pending", "running", "configuring", "submitting", "generating",
                "downloading", "download_pending", "download_recovering"
            ):
                active.append(str(d.get("id")) + ":" + str(d.get("status")))
        except Exception:
            pass
print(" ".join(active))
')"

if [[ -n "$ACTIVE_JOBS" && "$FORCE" != "--force" ]]; then
    echo "[ABORT] Active jobs are still in flight: $ACTIVE_JOBS"
    echo "Wait for them to finish or pass --force if intentional."
    exit 1
fi

UID_NUM="$(id -u)"
launchctl bootout "gui/${UID_NUM}/com.flow.video-adapter" >/dev/null 2>&1 || true
pkill -f "flow_adapter.app" >/dev/null 2>&1 || true
echo "[OK] Flow Video Adapter stopped cleanly."
