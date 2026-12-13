$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

$recordPath = Join-Path $root "data\adapter-process.json"
if (Test-Path -LiteralPath $recordPath) {
    $rec = Get-Content -LiteralPath $recordPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($rec.id) {
        Stop-Process -Id $rec.id -Force -ErrorAction SilentlyContinue
        Write-Host "Stopped recorded Flow Adapter process PID=$($rec.id)"
    }
    Remove-Item -LiteralPath $recordPath -Force -ErrorAction SilentlyContinue
}

$adapterPort = 18110
$adapterJson = Join-Path $root "data\adapter.json"
if (Test-Path -LiteralPath $adapterJson) {
    try {
        $cfg = Get-Content -LiteralPath $adapterJson -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($cfg.port) { $adapterPort = [int]$cfg.port }
    } catch {}
}

$listeners = Get-NetTCPConnection -State Listen -LocalPort $adapterPort -ErrorAction SilentlyContinue
foreach ($conn in $listeners) {
    Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
    Write-Host "Stopped listener on :$adapterPort PID=$($conn.OwningProcess)"
}
Write-Host "Flow Adapter is stopped."
