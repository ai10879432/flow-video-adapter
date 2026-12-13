#!/usr/bin/env bash
set -euo pipefail

UID_NUM="$(id -u)"
PLIST="$HOME/Library/LaunchAgents/com.flow.test-console.plist"

if [[ -f "$PLIST" ]]; then
    launchctl bootout "gui/${UID_NUM}/com.flow.test-console" >/dev/null 2>&1 || true
fi

PIDS="$(lsof -tiTCP:18120 -sTCP:LISTEN || true)"
if [[ -n "$PIDS" ]]; then
    kill $PIDS >/dev/null 2>&1 || true
fi
echo "[OK] Flow Web Test Console stopped."
