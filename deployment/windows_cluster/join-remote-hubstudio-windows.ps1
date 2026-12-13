param(
    [string]$NodeId = "win2",
    [int]$RemotePort = 28113,
    [string]$CloudIp = "154.64.246.202",
    [Parameter(Mandatory = $true)]
    [string]$FrpToken,
    [Parameter(Mandatory = $true)]
    [string]$ClusterSecret,
    [Parameter(Mandatory = $true)]
    [string]$ContainerCodes,
    [string]$HubstudioApi = "http://127.0.0.1:6873",
    [string]$HubstudioAppId = "",
    [string]$HubstudioPrivateKey = "",
    [string]$CloudSshPort = "63238",
    [string]$CloudSshPassword = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root

Write-Host "=== [1/5] Creating Python virtual environment (.venv) & installing pinned dependencies ==="
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "deployment\source\install-venv.ps1")
$venvPy = Join-Path $root ".venv\Scripts\python.exe"
& $venvPy -m pip install --quiet "paramiko>=3.4.0"

$dataDir = Join-Path $root "data"
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null

Write-Host "=== [2/5] Binding Hubstudio containerCode(s) ($ContainerCodes) via $HubstudioApi ==="
$bindArgs = @(
    (Join-Path $root "deployment\macos\bind_profile.py"),
    "--profiles", $ContainerCodes,
    "--node-id", $NodeId,
    "--browser-provider", "hubstudio",
    "--browser-api", $HubstudioApi,
    "--cluster-secret", $ClusterSecret,
    "--port", "18110"
)
if ($HubstudioAppId) {
    $bindArgs += @("--hubstudio-app-id", $HubstudioAppId)
}
if ($HubstudioPrivateKey) {
    $bindArgs += @("--hubstudio-private-key", $HubstudioPrivateKey)
}
& $venvPy @bindArgs
if ($LASTEXITCODE -ne 0) {
    throw "Hubstudio binding exited with code $LASTEXITCODE. Ensure Hubstudio Local API ($HubstudioApi) is running and the browser environments are signed into https://flow.google.com/."
}

Write-Host "=== [3/5] Writing frpc tunnel configuration (data\frpc.toml -> ${CloudIp}:7000 remotePort $RemotePort) ==="
$frpcPath = Join-Path $dataDir "frpc.toml"
@"
serverAddr = "$CloudIp"
serverPort = 7000
auth.method = "token"
auth.token = "$FrpToken"
transport.tls.enable = true

[[proxies]]
name = "flow-node-$NodeId"
type = "tcp"
localIP = "127.0.0.1"
localPort = 18110
remotePort = $RemotePort
"@ | Set-Content -Path $frpcPath -Encoding UTF8

if ($CloudSshPassword) {
    Write-Host "=== [4/5] Registering node [$NodeId] (port $RemotePort) & accounts into Cloud Sub2API ($CloudIp) ==="
    & $venvPy (Join-Path $root "scripts\configure_cluster_accounts.py") `
        --sync-only `
        --node-id $NodeId `
        --remote-port $RemotePort `
        --cloud-host $CloudIp `
        --cloud-port $CloudSshPort `
        --cloud-password $CloudSshPassword
    if ($LASTEXITCODE -ne 0) {
        throw "Cloud Sub2API registration failed."
    }
} else {
    Write-Host "=== [4/5] Skipped automatic Cloud Sub2API sync (no -CloudSshPassword passed). Run later: ==="
    Write-Host "  .\.venv\Scripts\python.exe scripts\configure_cluster_accounts.py --sync-only --node-id $NodeId --remote-port $RemotePort --cloud-host $CloudIp --cloud-port $CloudSshPort"
}

Write-Host ""
Write-Host "=== [5/5] READY! Start Flow Adapter & frpc tunnel on this Windows machine: ==="
Write-Host "  1) Start Flow Adapter:  powershell -ExecutionPolicy Bypass -File deployment\source\start-adapter.ps1"
Write-Host "  2) Start frpc tunnel:   .\frpc.exe -c .\data\frpc.toml"
