#!/usr/bin/env bash
set -euo pipefail

# Re-apply Git-managed Sub2API patches (Go backend + Vue secret-path frontend)
# and atomically restart sub2api.service on the Cloud Server.

CLOUD_ROOT="${CLOUD_ROOT:-/opt/flow-cloud}"
ADAPTER_DIR="${ADAPTER_DIR:-$CLOUD_ROOT/flow-video-adapter}"
SUB2API_SRC="${SUB2API_SRC:-$CLOUD_ROOT/sub2api-src}"
ADMIN_PREFIX="${SUB2API_ADMIN_PREFIX:-}"

if [[ -z "$ADMIN_PREFIX" && -f /etc/caddy/Caddyfile ]]; then
  ADMIN_PREFIX="$(grep -oE 'mgr-[a-z0-9]+' /etc/caddy/Caddyfile | head -n 1 || true)"
fi
ADMIN_PREFIX="${ADMIN_PREFIX:-mgr-admin}"

export PATH="/usr/local/go/bin:$PATH"

echo "=== [1/4] Resetting clean upstream Sub2API v0.1.185 tree & applying Git patches ==="
if [[ ! -d "$SUB2API_SRC/.git" ]]; then
  rm -rf "$SUB2API_SRC"
  git clone --branch v0.1.185 --depth 1 https://github.com/Wei-Shaw/sub2api.git "$SUB2API_SRC"
else
  pushd "$SUB2API_SRC" >/dev/null
  git checkout -- .
  git clean -fd -e node_modules -e frontend/node_modules
  popd >/dev/null
fi

"$ADAPTER_DIR/.venv/bin/python" "$ADAPTER_DIR/deployment/cloud/patch_sub2api_cloud.py" \
  --sub2api-dir "$SUB2API_SRC" \
  --patch "$ADAPTER_DIR/patches/sub2api-v0.1.185-flow.patch"

echo "=== [2/4] Building Sub2API Vue frontend (base=/${ADMIN_PREFIX}/) ==="
pushd "$SUB2API_SRC/frontend" >/dev/null
if [[ ! -f node_modules/.modules.yaml ]]; then
  CI=true pnpm install --frozen-lockfile || CI=true pnpm install --no-frozen-lockfile
fi
NODE_OPTIONS="--max-old-space-size=3072" ./node_modules/.bin/vite build --base="/${ADMIN_PREFIX}/"
mkdir -p /var/www/sub2api-mgr-dist ../backend/internal/web/dist
rm -rf /var/www/sub2api-mgr-dist/*
if [[ -d dist ]]; then
  cp -r dist/* /var/www/sub2api-mgr-dist/
  cp -r dist/* ../backend/internal/web/dist/
else
  cp -r ../backend/internal/web/dist/* /var/www/sub2api-mgr-dist/
fi
popd >/dev/null

echo "=== [3/4] Building Sub2API Go server binary ==="
pushd "$SUB2API_SRC/backend" >/dev/null
GOGC=25 GOMEMLIMIT=1300MiB GOTOOLCHAIN=auto CGO_ENABLED=0 go build -p 1 -gcflags="all=-c=1" -tags embed -trimpath -ldflags="-s -w" -o "$CLOUD_ROOT/bin/sub2api.new" ./cmd/server
mv -f "$CLOUD_ROOT/bin/sub2api.new" "$CLOUD_ROOT/bin/sub2api"
chmod +x "$CLOUD_ROOT/bin/sub2api"
popd >/dev/null

echo "=== [4/4] Restarting sub2api.service ==="
systemctl restart sub2api.service
sleep 2
systemctl is-active sub2api.service
curl -fsS http://127.0.0.1:18080/health && echo ""
