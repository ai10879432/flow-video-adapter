param(
    [Parameter(Mandatory = $true)]
    [string]$MacDbHost,
    [string]$DbPassword = "FlowCluster2026!",
    [Parameter(Mandatory = $true)]
    [string]$CloudIp,
    [Parameter(Mandatory = $true)]
    [string]$FrpToken,
    [Parameter(Mandatory = $true)]
    [string]$ClusterSecret,
    [Parameter(Mandatory = $true)]
    [string]$ProfileIds,
    [string]$CloudSshPort = "63238",
    [string]$CloudSshPassword = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root

Write-Host "[1/5] Initializing Python virtual environment..."
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "deployment\source\install-venv.ps1")

$venvPy = Join-Path $root ".venv\Scripts\python.exe"
& $venvPy -m pip install --quiet "paramiko>=3.4.0"
$dbUrl = "postgresql://flow_cluster:$DbPassword@${MacDbHost}:5432/flow_cluster"

Write-Host "[2/5] Binding Windows ixBrowser profiles ($ProfileIds) to LAN PostgreSQL ($MacDbHost:5432)..."
& $venvPy (Join-Path $root "deployment\macos\bind_profile.py") `
    --profiles $ProfileIds `
    --node-id "win" `
    --db-url $dbUrl `
    --cluster-secret $ClusterSecret `
    --port 18110
if ($LASTEXITCODE -ne 0) {
    throw "Profile binding exited with code $LASTEXITCODE. Ensure ixBrowser Local API (:53200) is enabled and profiles are signed into Google Flow."
}

Write-Host "[3/5] Writing Windows frpc configuration (data\frpc.toml -> ${CloudIp}:7000 remotePort 28112)..."
$frpcPath = Join-Path $root "data\frpc.toml"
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
    Write-Host "[4/5] Auto-registering [WIN] accounts into Cloud Sub2API ($CloudIp:18080)..."
    & $venvPy (Join-Path $root "scripts\configure_cluster_accounts.py") `
        --sync-only `
        --node-id "win" `
        --cloud-host $CloudIp `
        --cloud-port $CloudSshPort `
        --cloud-password $CloudSshPassword
} else {
    Write-Host "[4/5] Skipped automatic Cloud Sub2API sync (no -CloudSshPassword provided). Run: .\.venv\Scripts\python.exe scripts\configure_cluster_accounts.py --sync-only"
}

Write-Host "[5/5] Done! Start Windows Adapter + frpc:"
Write-Host "  1) Start Adapter: powershell -ExecutionPolicy Bypass -File deployment\source\start-adapter.ps1"
Write-Host "  2) Start frpc:    frpc.exe -c data\frpc.toml"
