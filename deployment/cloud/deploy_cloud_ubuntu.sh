#!/usr/bin/env bash
set -euo pipefail

# One-shot Cloud Server deployment for Ubuntu 22.04 / 24.04 x86_64:
# Installs & starts:
#   1. PostgreSQL + Redis (for Sub2API, bound strictly to 127.0.0.1)
#   2. Patched Sub2API v0.1.185 (:18080, 48h video-task Redis TTL + Flow quota bar UI)
#   3. Flow Cloud Hub (127.0.0.1:18100, global Mac+Win scheduler, sticky job router, 24h MP4 cache)
#   4. frps (:7000 TLS + token auth, mapping Mac->127.0.0.1:28111 and Win->127.0.0.1:28112)

export DEBIAN_FRONTEND=noninteractive
export CI=true

CLOUD_ROOT="/opt/flow-cloud"
ADAPTER_DIR="$CLOUD_ROOT/flow-video-adapter"
SUB2API_SRC="$CLOUD_ROOT/sub2api-src"
CACHE_DIR="/var/lib/flow-hub/video-cache"
HUB_DATA_DIR="/var/lib/flow-hub"
SECRETS_FILE="$CLOUD_ROOT/secrets.env"

mkdir -p "$CLOUD_ROOT/bin" "$CACHE_DIR" "$HUB_DATA_DIR" "/etc/flow-hub" "/etc/sub2api" "/etc/frp"

# Ensure 4 GiB swap on 2 GB RAM cloud servers so Node/Go builds and peak traffic never OOM
if [[ "$(swapon --show --bytes --noheadings | awk '{s+=$3} END {print s+0}')" -lt 2000000000 ]]; then
    if [[ ! -f /swapfile ]]; then
        fallocate -l 4G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=4096
        chmod 600 /swapfile
        mkswap /swapfile
    fi
    swapon /swapfile || true
    if ! grep -q "^/swapfile " /etc/fstab; then
        echo "/swapfile none swap sw 0 0" >> /etc/fstab
    fi
fi

echo "[1/7] Installing system packages (PostgreSQL, Redis, FFmpeg, Python3, Git, Build tools)..."
if ! command -v psql >/dev/null 2>&1 || ! command -v redis-server >/dev/null 2>&1 || ! command -v ffmpeg >/dev/null 2>&1; then
    apt-get update -y
    apt-get install -y curl ca-certificates git build-essential tar gzip unzip jq ffmpeg \
        postgresql postgresql-contrib redis-server python3 python3-venv python3-pip
fi

# Enable Google TCP BBR congestion control for faster international video streaming
cat > /etc/sysctl.d/99-flow-bbr.conf <<EOF
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
EOF
sysctl --system >/dev/null 2>&1 || true

systemctl enable --now postgresql redis-server

# Generate or load persistent secrets
if [[ ! -f "$SECRETS_FILE" ]]; then
    PG_PASS="$(openssl rand -hex 16)"
    ADMIN_PASS="FlowAdmin_$(openssl rand -hex 8)!"
    JWT_SEC="$(openssl rand -hex 32)"
    TOTP_SEC="$(openssl rand -hex 32)"
    CLUSTER_SEC="$(openssl rand -hex 24)"
    FRP_TOKEN="$(openssl rand -hex 24)"
    HUB_MASTER_KEY="sk-hub-$(openssl rand -hex 18)"
    cat > "$SECRETS_FILE" <<EOF
SUB2API_DB_PASS=${PG_PASS}
SUB2API_ADMIN_EMAIL=admin@flow.local
SUB2API_ADMIN_PASS=${ADMIN_PASS}
SUB2API_JWT_SECRET=${JWT_SEC}
SUB2API_TOTP_KEY=${TOTP_SEC}
FLOW_CLUSTER_SECRET=${CLUSTER_SEC}
FRP_AUTH_TOKEN=${FRP_TOKEN}
FLOW_HUB_MASTER_KEY=${HUB_MASTER_KEY}
EOF
    chmod 600 "$SECRETS_FILE"
fi
# shellcheck disable=SC1090
source "$SECRETS_FILE"

echo "[2/7] Initializing Cloud PostgreSQL database for Sub2API..."
su - postgres -c "psql -v ON_ERROR_STOP=1" <<SQL
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'sub2api') THEN
        CREATE ROLE sub2api WITH LOGIN PASSWORD '${SUB2API_DB_PASS}';
    ELSE
        ALTER ROLE sub2api WITH LOGIN PASSWORD '${SUB2API_DB_PASS}';
    END IF;
END
\$\$;
SQL
if ! su - postgres -c "psql -tAc \"SELECT 1 FROM pg_database WHERE datname='sub2api'\"" | grep -q 1; then
    su - postgres -c "createdb -O sub2api sub2api"
fi

echo "[3/7] Installing Go 1.24+, Node.js 22, pnpm, and frps..."
ARCH="$(uname -m)"
GO_ARCH="amd64"
FRP_ARCH="amd64"
if [[ "$ARCH" == "aarch64" || "$ARCH" == "arm64" ]]; then
    GO_ARCH="arm64"
    FRP_ARCH="arm64"
fi

if ! /usr/local/go/bin/go version 2>/dev/null | grep -qE "go1\.(2[4-9]|3[0-9])"; then
    GO_VER="1.24.4"
    curl -fsSL "https://go.dev/dl/go${GO_VER}.linux-${GO_ARCH}.tar.gz" -o /tmp/go.tgz
    rm -rf /usr/local/go
    tar -C /usr/local -xzf /tmp/go.tgz
    rm -f /tmp/go.tgz
fi
export PATH="/usr/local/go/bin:$PATH"

if ! command -v node >/dev/null 2>&1 || [[ "$(node -v | cut -d. -f1 | tr -d v)" -lt 20 ]]; then
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
    apt-get install -y nodejs
fi
if ! command -v pnpm >/dev/null 2>&1 || ! pnpm --version | grep -q "^9\."; then
    npm install -g pnpm@9
fi

if [[ ! -x "$CLOUD_ROOT/bin/frps" ]]; then
    FRP_VER="0.61.1"
    curl -fsSL "https://github.com/fatedier/frp/releases/download/v${FRP_VER}/frp_${FRP_VER}_linux_${FRP_ARCH}.tar.gz" -o /tmp/frp.tgz
    tar -C /tmp -xzf /tmp/frp.tgz
    cp "/tmp/frp_${FRP_VER}_linux_${FRP_ARCH}/frps" "$CLOUD_ROOT/bin/frps"
    chmod +x "$CLOUD_ROOT/bin/frps"
    rm -rf /tmp/frp.tgz "/tmp/frp_${FRP_VER}_linux_${FRP_ARCH}"
fi

echo "[4/7] Setting up Flow Cloud Hub Python environment & 24h Video Cache..."
if [[ ! -x "$ADAPTER_DIR/.venv/bin/python" ]]; then
    python3 -m venv "$ADAPTER_DIR/.venv"
    "$ADAPTER_DIR/.venv/bin/pip" install --upgrade pip
    "$ADAPTER_DIR/.venv/bin/pip" install Flask waitress requests psycopg[binary] tomli Pillow numpy
fi
echo "$ADAPTER_DIR" > "$("$ADAPTER_DIR/.venv/bin/python" -c 'import site; print(site.getsitepackages()[0])')/flow_cloud.pth"

echo "[5/7] Cloning, patching, and building Sub2API v0.1.185..."
if [[ ! -x "$CLOUD_ROOT/bin/sub2api" ]]; then
    if [[ ! -d "$SUB2API_SRC/.git" ]]; then
        rm -rf "$SUB2API_SRC"
        git clone --branch v0.1.185 --depth 1 https://github.com/Wei-Shaw/sub2api.git "$SUB2API_SRC"
    fi
    "$ADAPTER_DIR/.venv/bin/python" "$ADAPTER_DIR/deployment/cloud/patch_sub2api_cloud.py" \
        --sub2api-dir "$SUB2API_SRC" \
        --patch "$ADAPTER_DIR/patches/sub2api-v0.1.185-flow.patch"

    if [[ ! -f "$SUB2API_SRC/backend/internal/web/dist/index.html" ]]; then
        pushd "$SUB2API_SRC/frontend" >/dev/null
        if [[ ! -f node_modules/.modules.yaml ]]; then
            rm -rf node_modules
            CI=true pnpm install --frozen-lockfile || CI=true pnpm install
        fi
        NODE_OPTIONS="--max-old-space-size=3072" ./node_modules/.bin/vite build
        if [[ -d dist ]]; then
            mkdir -p ../backend/internal/web/dist
            cp -r dist/* ../backend/internal/web/dist/
        fi
        popd >/dev/null
    fi

    pushd "$SUB2API_SRC/backend" >/dev/null
    GOTOOLCHAIN=auto CGO_ENABLED=0 go build -tags embed -trimpath -o "$CLOUD_ROOT/bin/sub2api" ./cmd/server
    popd >/dev/null
fi

echo "[6/7] Writing frps, Sub2API, and Flow Cloud Hub configurations..."
cat > /etc/frp/frps.toml <<EOF
bindAddr = "0.0.0.0"
bindPort = 7000
auth.method = "token"
auth.token = "${FRP_AUTH_TOKEN}"
transport.tls.force = true
allowPorts = [
  { single = 28111 },
  { single = 28112 },
  { start = 28113, end = 28120 }
]
EOF

mkdir -p /var/lib/sub2api/data
cat > /etc/sub2api/app.env <<EOF
AUTO_SETUP=true
DATA_DIR=/var/lib/sub2api/data
SERVER_HOST=127.0.0.1
SERVER_PORT=18080
SERVER_MODE=release
DATABASE_HOST=127.0.0.1
DATABASE_PORT=5432
DATABASE_USER=sub2api
DATABASE_PASSWORD=${SUB2API_DB_PASS}
DATABASE_DBNAME=sub2api
DATABASE_SSLMODE=disable
REDIS_HOST=127.0.0.1
REDIS_PORT=6379
REDIS_PASSWORD=
REDIS_DB=0
ADMIN_EMAIL=${SUB2API_ADMIN_EMAIL}
ADMIN_PASSWORD=${SUB2API_ADMIN_PASS}
JWT_SECRET=${SUB2API_JWT_SECRET}
TOTP_ENCRYPTION_KEY=${SUB2API_TOTP_KEY}
SECURITY_URL_ALLOWLIST_ENABLED=false
SECURITY_URL_ALLOWLIST_ALLOW_INSECURE_HTTP=true
SECURITY_URL_ALLOWLIST_ALLOW_PRIVATE_HOSTS=true
TZ=Asia/Shanghai
EOF
chmod 600 /etc/sub2api/app.env

if [[ ! -f /etc/flow-hub/hub.json ]]; then
    cat > /etc/flow-hub/hub.json <<EOF
{
  "host": "127.0.0.1",
  "port": 18100,
  "cluster_secret": "${FLOW_CLUSTER_SECRET}",
  "universal_keys": ["${FLOW_HUB_MASTER_KEY}"],
  "db_path": "/var/lib/flow-hub/hub.sqlite3",
  "cache_dir": "/var/lib/flow-hub/video-cache",
  "cache_ttl_seconds": 86400,
  "cache_max_bytes": 32212254720,
  "node_poll_interval_seconds": 3.0,
  "enable_cross_node_failover": true,
  "sub2api_base_url": "http://127.0.0.1:18080/api/v1",
  "sub2api_env_path": "/etc/sub2api/app.env",
  "nodes": [
    {"node_id": "mac", "base_url": "http://127.0.0.1:28111", "enabled": true},
    {"node_id": "win", "base_url": "http://127.0.0.1:28112", "enabled": true}
  ],
  "accounts": []
}
EOF
fi
chmod 600 /etc/flow-hub/hub.json

echo "[7/7] Configuring and starting systemd services (frps, sub2api, flow-cloud-hub)..."
cat > /etc/systemd/system/frps.service <<EOF
[Unit]
Description=FRP Server for Flow Cluster
After=network.target

[Service]
Type=simple
ExecStart=${CLOUD_ROOT}/bin/frps -c /etc/frp/frps.toml
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/sub2api.service <<EOF
[Unit]
Description=Sub2API Gateway (Flow Cloud Edition)
After=network.target postgresql.service redis-server.service
Requires=postgresql.service redis-server.service

[Service]
Type=simple
WorkingDirectory=/var/lib/sub2api
EnvironmentFile=/etc/sub2api/app.env
ExecStart=${CLOUD_ROOT}/bin/sub2api
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/flow-cloud-hub.service <<EOF
[Unit]
Description=Flow Cloud Hub (Multi-Node Scheduler & 24h Video Cache)
After=network.target sub2api.service frps.service

[Service]
Type=simple
WorkingDirectory=${ADAPTER_DIR}
Environment=FLOW_HUB_CONFIG=/etc/flow-hub/hub.json
Environment=PYTHONUNBUFFERED=1
ExecStart=${ADAPTER_DIR}/.venv/bin/python -m flow_hub.app
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/flow-test-console.service <<EOF
[Unit]
Description=Flow Web Test Console (Cloud Gateway Edition)
After=network.target flow-cloud-hub.service sub2api.service

[Service]
Type=simple
WorkingDirectory=${ADAPTER_DIR}
Environment=FLOW_TEST_CONSOLE_CONFIG=/etc/flow-hub/test-console.json
ExecStart=${ADAPTER_DIR}/.venv/bin/python -m flow_adapter.test_console
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# Open UFW ports if UFW is active (Sub2API :18080 stays bound strictly to 127.0.0.1)
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
    ufw allow 63238/tcp || true
    ufw allow 80/tcp || true
    ufw allow 443/tcp || true
    ufw allow 443/udp || true
    ufw allow 7000/tcp || true
fi

systemctl daemon-reload
systemctl enable --now frps.service sub2api.service flow-cloud-hub.service flow-test-console.service

# Install & configure Caddy 2.x for simultaneous HTTP (:80) and Let's Encrypt shortlived IP HTTPS (:443)
PUBLIC_IP="$(curl -4 -fsS https://ifconfig.me || hostname -I | awk '{print $1}')"
if ! command -v caddy >/dev/null 2>&1; then
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg --yes
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    apt-get update -y
    apt-get install -y caddy
fi

cat > /etc/caddy/Caddyfile <<EOF
{
	auto_https disable_redirects
	default_sni ${PUBLIC_IP}
}

http://:80 {
	reverse_proxy 127.0.0.1:18080 {
		flush_interval -1
		header_up X-Forwarded-Proto http
		header_up X-Forwarded-Host {host}
	}
}

https://${PUBLIC_IP} {
	tls {
		issuer acme {
			profile shortlived
		}
	}
	reverse_proxy 127.0.0.1:18080 {
		flush_interval -1
		header_up X-Forwarded-Proto https
		header_up X-Forwarded-Host {host}
	}
}
EOF
systemctl enable --now caddy
systemctl reload caddy || systemctl restart caddy

sleep 3
echo "=== Cloud Health Check ==="
curl -fsS http://127.0.0.1:18100/health && echo ""
curl -fsS http://127.0.0.1:18080/health && echo "" || true
echo "CLOUD DEPLOYMENT COMPLETE!"
