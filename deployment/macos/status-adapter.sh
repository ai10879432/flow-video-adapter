#!/usr/bin/env bash
set -euo pipefail

echo "=== launchd services ==="
launchctl list | grep -E "com\.flow\.|postgresql" || echo "(no launchd flow services loaded)"
echo ""
echo "=== Local Adapter /health (:18110) ==="
curl -fsS http://127.0.0.1:18110/health 2>/dev/null || echo "Adapter :18110 not responding"
echo ""
echo "=== ixBrowser Local API (:53200) ==="
lsof -iTCP:53200 -sTCP:LISTEN -P -n 2>/dev/null || echo "ixBrowser :53200 not listening"
echo ""
echo "=== Shared PostgreSQL (:5432) ==="
lsof -iTCP:5432 -sTCP:LISTEN -P -n 2>/dev/null || echo "PostgreSQL :5432 not listening"
