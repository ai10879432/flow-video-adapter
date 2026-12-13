$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root

$logsDir = Join-Path $root "logs"
$dataDir = Join-Path $root "data"
New-Item -ItemType Directory -Force -Path $logsDir, $dataDir | Out-Null

# Ensure FFmpeg is in PATH if installed in common Windows locations
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    foreach ($cand in @("C:\Program Files\ffmpeg\bin", "C:\ffmpeg\bin", "D:\ffmpeg-5.1.2-full_build\bin", (Join-Path $root "services\ffmpeg\bin"))) {
        if (Test-Path -LiteralPath (Join-Path $cand "ffmpeg.exe")) {
            $env:PATH = "$cand;$env:PATH"
            break
        }
    }
}

$venvPy = Join-Path $root ".venv\Scripts\python.exe"
$python = if (Test-Path -LiteralPath $venvPy) { $venvPy } else { (Join-Path $root "runtime\python.exe") }
$frpcExe = Join-Path $root "frpc.exe"
$frpcCfg = Join-Path $dataDir "frpc.toml"

if (-not (Test-Path -LiteralPath $frpcExe)) { throw "Missing frpc.exe at $frpcExe" }
if (-not (Test-Path -LiteralPath $frpcCfg)) { throw "Missing frpc.toml at $frpcCfg" }

$adapterPort = 18110
$adapterJson = Join-Path $dataDir "adapter.json"
if (Test-Path -LiteralPath $adapterJson) {
    try {
        $cfg = Get-Content -LiteralPath $adapterJson -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($cfg.port) { $adapterPort = [int]$cfg.port }
    } catch {}
}

if (-not (Get-NetTCPConnection -State Listen -LocalPort $adapterPort -ErrorAction SilentlyContinue)) {
    $adapterProc = Start-Process -FilePath $python `
        -ArgumentList @("-m", "flow_adapter.app") `
        -WorkingDirectory $root `
        -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logsDir "adapter.out.log") `
        -RedirectStandardError (Join-Path $logsDir "adapter.err.log") `
        -PassThru
    @{ id = $adapterProc.Id; path = $python; started = $adapterProc.StartTime.ToUniversalTime().ToString("o") } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $dataDir "adapter-process.json") -Encoding UTF8
    Write-Host "Started Flow Adapter PID=$($adapterProc.Id)"
}

for ($i = 0; $i -lt 30; $i++) {
    try {
        $h = Invoke-RestMethod -Uri "http://127.0.0.1:${adapterPort}/health" -TimeoutSec 2
        if ($h.status -eq "ok") { break }
    } catch {}
    Start-Sleep -Seconds 1
}

$existingFrpc = Get-Process -Name "frpc" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $frpcExe }
if (-not $existingFrpc) {
    $frpcProc = Start-Process -FilePath $frpcExe `
        -ArgumentList @("-c", $frpcCfg) `
        -WorkingDirectory $root `
        -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logsDir "frpc.out.log") `
        -RedirectStandardError (Join-Path $logsDir "frpc.err.log") `
        -PassThru
    @{ id = $frpcProc.Id; path = $frpcExe; started = $frpcProc.StartTime.ToUniversalTime().ToString("o") } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $dataDir "frpc-process.json") -Encoding UTF8
    Write-Host "Started frpc tunnel PID=$($frpcProc.Id)"
}
$frpcLog = Join-Path $logsDir "frpc.out.log"
for ($i = 0; $i -lt 20; $i++) {
    if (Test-Path -LiteralPath $frpcLog) {
        $tail = (Get-Content -LiteralPath $frpcLog -Tail 20 -ErrorAction SilentlyContinue) -join "`n"
        if ($tail -match "start proxy success") {
            Write-Host "[OK] frpc tunnel connected: start proxy success"
            break
        }
    }
    Start-Sleep -Milliseconds 500
}
Write-Host "=== WINDOWS_CLUSTER_NODE_UP ==="
