#!/usr/bin/env bash
set -euo pipefail

# Install and start macOS launchd LaunchAgents (auto-start at login + auto-restart on crash)
# for Flow Video Adapter (:18110) and optional FRP tunnel client (`frpc`).

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
mkdir -p "$LAUNCH_AGENTS_DIR" "$ROOT/logs"

chmod +x "$ROOT/deployment/macos/"*.sh

ADAPTER_LABEL="com.flow.video-adapter"
ADAPTER_PLIST="$LAUNCH_AGENTS_DIR/${ADAPTER_LABEL}.plist"

cat > "$ADAPTER_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${ADAPTER_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${ROOT}/deployment/macos/launch-agent-entry.sh</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${ROOT}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/opt/homebrew/sbin:/opt/homebrew/opt/postgresql@17/bin:${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>HOME</key>
        <string>${HOME}</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>5</integer>
    <key>ProcessType</key>
    <string>Interactive</string>
    <key>StandardOutPath</key>
    <string>${ROOT}/logs/launchd-adapter.out.log</string>
    <key>StandardErrorPath</key>
    <string>${ROOT}/logs/launchd-adapter.err.log</string>
</dict>
</plist>
PLIST

UID_NUM="$(id -u)"
launchctl bootout "gui/${UID_NUM}/${ADAPTER_LABEL}" >/dev/null 2>&1 || true
launchctl bootstrap "gui/${UID_NUM}" "$ADAPTER_PLIST"
launchctl kickstart -k "gui/${UID_NUM}/${ADAPTER_LABEL}"
echo "[OK] Installed and started LaunchAgent: ${ADAPTER_LABEL}"

FRPC_CONF="$ROOT/data/frpc.toml"
FRPC_BIN="$(command -v frpc || echo '/opt/homebrew/bin/frpc')"
if [[ -f "$FRPC_CONF" && -x "$FRPC_BIN" ]]; then
    FRPC_LABEL="com.flow.frpc"
    FRPC_PLIST="$LAUNCH_AGENTS_DIR/${FRPC_LABEL}.plist"
    cat > "$FRPC_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${FRPC_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${FRPC_BIN}</string>
        <string>-c</string>
        <string>${FRPC_CONF}</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${ROOT}</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>5</integer>
    <key>StandardOutPath</key>
    <string>${ROOT}/logs/frpc.out.log</string>
    <key>StandardErrorPath</key>
    <string>${ROOT}/logs/frpc.err.log</string>
</dict>
</plist>
PLIST
    launchctl bootout "gui/${UID_NUM}/${FRPC_LABEL}" >/dev/null 2>&1 || true
    launchctl bootstrap "gui/${UID_NUM}" "$FRPC_PLIST"
    launchctl kickstart -k "gui/${UID_NUM}/${FRPC_LABEL}"
    echo "[OK] Installed and started LaunchAgent: ${FRPC_LABEL}"
fi

CONSOLE_LABEL="com.flow.test-console"
CONSOLE_PLIST="$LAUNCH_AGENTS_DIR/${CONSOLE_LABEL}.plist"
cat > "$CONSOLE_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${CONSOLE_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${ROOT}/.venv/bin/python</string>
        <string>-m</string>
        <string>flow_adapter.test_console</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${ROOT}</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>5</integer>
    <key>StandardOutPath</key>
    <string>${ROOT}/logs/launchd-console.out.log</string>
    <key>StandardErrorPath</key>
    <string>${ROOT}/logs/launchd-console.err.log</string>
</dict>
</plist>
PLIST
launchctl bootout "gui/${UID_NUM}/${CONSOLE_LABEL}" >/dev/null 2>&1 || true
launchctl bootstrap "gui/${UID_NUM}" "$CONSOLE_PLIST"
launchctl kickstart -k "gui/${UID_NUM}/${CONSOLE_LABEL}"
echo "[OK] Installed and started LaunchAgent: ${CONSOLE_LABEL}"
