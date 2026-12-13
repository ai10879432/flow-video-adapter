#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
UID_NUM="$(id -u)"
PLIST="$HOME/Library/LaunchAgents/com.flow.test-console.plist"

if [[ -f "$PLIST" ]]; then
    launchctl bootstrap "gui/${UID_NUM}" "$PLIST" >/dev/null 2>&1 || true
    launchctl kickstart -k "gui/${UID_NUM}/com.flow.test-console"
    echo "[OK] Started Flow Web Test Console via launchd (com.flow.test-console -> http://0.0.0.0:18120)"
else
    FLOW_TEST_CONSOLE_FOREGROUND=1 exec "$ROOT/.venv/bin/python" -m flow_adapter.test_console
fi
