param(
    [string]$MacDbHost = "192.168.1.6",
    [string]$DbPassword = "FlowCluster2026!",
    [string]$CloudIp = "154.64.246.202",
    [Parameter(Mandatory = $true)]
    [string]$FrpToken,
    [Parameter(Mandatory = $true)]
    [string]$ClusterSecret,
    [string]$AddProfileIds = "",
    [string]$CloudSshPort = "63238",
    [string]$CloudSshPassword = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root

Write-Host "=== [1/5] Updating Python virtual environment (.venv) ==="
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "deployment\source\install-venv.ps1")
$venvPy = Join-Path $root ".venv\Scripts\python.exe"
& $venvPy -m pip install --quiet "paramiko>=3.4.0" "psycopg[binary]>=3.2.0,<4.0.0"

$dataDir = Join-Path $root "data"
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$adapterJson = Join-Path $dataDir "adapter.json"
$dbUrl = "postgresql://flow_cluster:${DbPassword}@${MacDbHost}:5432/flow_cluster"

Write-Host "=== [2/5] Testing LAN PostgreSQL connectivity ($MacDbHost:5432) ==="
& $venvPy -c "from flow_adapter.cluster_store import ClusterDB; db = ClusterDB('$dbUrl'); db.ensure_schema(); print('  [OK] Connected to LAN shared PostgreSQL successfully!')"
if ($LASTEXITCODE -ne 0) {
    throw "Cannot reach LAN PostgreSQL at ${MacDbHost}:5432. Check LAN IP and firewall."
}

Write-Host "=== [3/5] Upgrading data\adapter.json (preserving existing bound profiles) ==="
if (Test-Path -LiteralPath $adapterJson) {
    $backupPath = Join-Path $dataDir ("adapter.backup." + (Get-Date -Format "yyyyMMddHHmmss") + ".json")
    Copy-Item -LiteralPath $adapterJson -Destination $backupPath -Force
    Write-Host "  Backed up existing adapter.json -> $backupPath"
}

& $venvPy -c @"
import json, pathlib, secrets
p = pathlib.Path(r'$adapterJson')
cfg = json.loads(p.read_text(encoding='utf-8')) if p.is_file() else {
    'host': '127.0.0.1',
    'port': 18110,
    'ixbrowser_api': 'http://127.0.0.1:53200',
    'accounts': [],
    'backend': 'gflow-cli',
    'poll_timeout_seconds': 1800,
    'submission_timeout_seconds': 180,
    'profile_cooldown_seconds': 180,
    'profile_cooldown_max_seconds': 300,
    'reuse_project': True,
    'browser_engine': 'patchright',
    'remove_watermark': True,
}
cfg['host'] = '127.0.0.1'
cfg['port'] = int(cfg.get('port') or 18110)
cfg['browser_engine'] = 'patchright'
cfg['node_id'] = 'win'
cfg['cluster_database_url'] = '$dbUrl'
cfg['cluster_secret'] = '$ClusterSecret'
if not cfg.get('universal_keys'):
    cfg['universal_keys'] = ['sk-flow-' + secrets.token_urlsafe(24)]
for acc in cfg.get('accounts', []):
    name = str(acc.get('name') or f"Flow {acc['profile_id']}").strip()
    if not name.upper().startswith('[WIN]'):
        acc['name'] = f"[WIN] {name}"
p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print(f"  [OK] Updated adapter.json (node_id=win, accounts={len(cfg.get('accounts', []))})")
"@

if ($AddProfileIds) {
    Write-Host "  Binding additional ixBrowser profiles: $AddProfileIds ..."
    & $venvPy (Join-Path $root "deployment\macos\bind_profile.py") `
        --profiles $AddProfileIds `
        --node-id "win" `
        --db-url $dbUrl `
        --cluster-secret $ClusterSecret
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to bind profiles: $AddProfileIds"
    }
}

Write-Host "=== [4/5] Writing frpc configuration (data\frpc.toml -> ${CloudIp}:7000 remotePort 28112) ==="
$frpcPath = Join-Path $dataDir "frpc.toml"
@"
serverAddr = "$CloudIp"
serverPort = 7000
auth.method = "token"
auth.token = "$FrpToken"
transport.tls.enable = true

[[proxies]]
name = "flow-node-win"
type = "tcp"
localIP = "127.0.0.1"
localPort = 18110
remotePort = 28112
"@ | Set-Content -Path $frpcPath -Encoding UTF8

if ($CloudSshPassword) {
    Write-Host "=== [5/5] Syncing [WIN] accounts to Cloud Sub2API ($CloudIp) ==="
    & $venvPy (Join-Path $root "scripts\configure_cluster_accounts.py") `
        --sync-only `
        --node-id "win" `
        --cloud-host $CloudIp `
        --cloud-port $CloudSshPort `
        --cloud-password $CloudSshPassword
} else {
    Write-Host "=== [5/5] Run account sync to Cloud Sub2API when ready: ==="
    Write-Host "  .\.venv\Scripts\python.exe scripts\configure_cluster_accounts.py --sync-only --cloud-host $CloudIp --cloud-port $CloudSshPort"
}

Write-Host ""
Write-Host "[READY] Restart Windows Adapter & start frpc:"
Write-Host "  1) Stop old adapter (if running): powershell -ExecutionPolicy Bypass -File deployment\source\stop-adapter.ps1"
Write-Host "  2) Start new adapter:             powershell -ExecutionPolicy Bypass -File deployment\source\start-adapter.ps1"
Write-Host "  3) Start frpc tunnel:             frpc.exe -c data\frpc.toml"
