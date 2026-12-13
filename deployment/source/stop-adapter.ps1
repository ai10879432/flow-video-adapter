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

$listeners = Get-NetTCPConnection -State Listen -LocalPort 18110 -ErrorAction SilentlyContinue
foreach ($conn in $listeners) {
    Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
    Write-Host "Stopped listener on :18110 PID=$($conn.OwningProcess)"
}
Write-Host "Flow Adapter is stopped."
