#!/usr/bin/env bash
set -euo pipefail

# launchd background daemon entrypoint for Flow Video Adapter on macOS.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"

export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:/opt/homebrew/opt/postgresql@17/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PYTHONUNBUFFERED="1"
export GFLOW_CLI_TELEMETRY="0"
export GFLOW_CLI_UPDATE_CHECK="0"

mkdir -p "$ROOT/logs" "$ROOT/data"

# Wait up to 45s on system boot for local PostgreSQL (if configured) to come up.
if command -v pg_isready >/dev/null 2>&1; then
    for _ in {1..45}; do
        if pg_isready -h 127.0.0.1 -p 5432 >/dev/null 2>&1; then
            break
        fi
        sleep 1
    done
fi

# Launch ixBrowser automatically if installed and not yet running in the GUI session.
if [[ -d "/Applications/ixBrowser.app" ]] && ! pgrep -x "ixBrowser" >/dev/null 2>&1; then
    open -gj -a "/Applications/ixBrowser.app" || true
    for _ in {1..20}; do
        if nc -z 127.0.0.1 53200 >/dev/null 2>&1; then
            break
        fi
        sleep 1
    done
fi

exec "$ROOT/.venv/bin/python" -m flow_adapter.app
