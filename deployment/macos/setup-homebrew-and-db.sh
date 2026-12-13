#!/usr/bin/env bash
set -euo pipefail

# Install Homebrew (Apple Silicon /opt/homebrew), FFmpeg, PostgreSQL 17, and FRP client on macOS,
# and initialize the LAN-shared `flow_cluster` PostgreSQL database.

DB_USER="${FLOW_DB_USER:-flow_cluster}"
DB_PASS="${FLOW_DB_PASS:-FlowCluster2026!}"
DB_NAME="${FLOW_DB_NAME:-flow_cluster}"

export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

echo "[1/4] Checking Homebrew..."
if ! command -v brew >/dev/null 2>&1; then
    if [[ ! -d /opt/homebrew ]]; then
        echo "Creating /opt/homebrew (requires administrator privilege once)..."
        sudo mkdir -p /opt/homebrew
        sudo chown -R "$(id -un):admin" /opt/homebrew
    fi
    NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    export PATH="/opt/homebrew/bin:/opt/homebrew/sbin:$PATH"
fi

# Ensure brew is in ~/.zprofile for interactive shells
if ! grep -q "/opt/homebrew/bin/brew shellenv" "$HOME/.zprofile" 2>/dev/null; then
    echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> "$HOME/.zprofile"
fi

echo "[2/4] Installing ffmpeg, postgresql@17, and frpc via Homebrew..."
yes | brew install ffmpeg postgresql@17 frpc || brew install ffmpeg postgresql@17 frpc

export PATH="/opt/homebrew/opt/postgresql@17/bin:$PATH"

echo "[3/4] Configuring PostgreSQL 17 for LAN shared access (:5432)..."
PG_DATA="/opt/homebrew/var/postgresql@17"
if [[ ! -f "$PG_DATA/PG_VERSION" ]]; then
    initdb --locale=C -E UTF-8 "$PG_DATA"
fi

PG_CONF="$PG_DATA/postgresql.conf"
PG_HBA="$PG_DATA/pg_hba.conf"

if grep -q "^#listen_addresses" "$PG_CONF"; then
    sed -i '' "s/^#listen_addresses.*/listen_addresses = '*'/" "$PG_CONF"
elif ! grep -q "^listen_addresses = '\*'" "$PG_CONF"; then
    echo "listen_addresses = '*'" >> "$PG_CONF"
fi

for cidr in "192.168.0.0/16" "10.0.0.0/8" "172.16.0.0/12"; do
    if ! grep -q "$cidr" "$PG_HBA"; then
        echo "host    all             all             ${cidr}            scram-sha-256" >> "$PG_HBA"
    fi
done

brew services restart postgresql@17

echo "Waiting for PostgreSQL :5432 to accept connections..."
for _ in {1..30}; do
    if pg_isready -h 127.0.0.1 -p 5432 >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

echo "[4/4] Creating role '${DB_USER}' and database '${DB_NAME}'..."
psql -h 127.0.0.1 -p 5432 -d postgres -v ON_ERROR_STOP=1 <<SQL
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = '${DB_USER}') THEN
        CREATE ROLE ${DB_USER} WITH LOGIN PASSWORD '${DB_PASS}';
    ELSE
        ALTER ROLE ${DB_USER} WITH LOGIN PASSWORD '${DB_PASS}';
    END IF;
END
\$\$;
SQL

if ! psql -h 127.0.0.1 -p 5432 -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1; then
    createdb -h 127.0.0.1 -p 5432 -O "${DB_USER}" "${DB_NAME}"
fi

LAN_IP="$(ipconfig getifaddr en1 2>/dev/null || ipconfig getifaddr en0 2>/dev/null || echo '127.0.0.1')"
echo "============================================================"
echo "Homebrew + FFmpeg + PostgreSQL 17 Ready!"
echo "  ffmpeg:        $(command -v ffmpeg)"
echo "  ffprobe:       $(command -v ffprobe)"
echo "  Local DB URL:  postgresql://${DB_USER}:${DB_PASS}@127.0.0.1:5432/${DB_NAME}"
echo "  LAN DB URL:    postgresql://${DB_USER}:${DB_PASS}@${LAN_IP}:5432/${DB_NAME}"
echo "============================================================"
