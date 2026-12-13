#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
UID_NUM="$(id -u)"
PLIST="$HOME/Library/LaunchAgents/com.flow.video-adapter.plist"

if [[ -f "$PLIST" ]]; then
    launchctl bootstrap "gui/${UID_NUM}" "$PLIST" >/dev/null 2>&1 || true
    launchctl kickstart -k "gui/${UID_NUM}/com.flow.video-adapter"
    echo "[OK] Started Flow Video Adapter via launchd (com.flow.video-adapter)"
else
    exec "$ROOT/deployment/macos/launch-agent-entry.sh"
fi
