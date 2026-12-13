$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

foreach ($name in @("frpc", "adapter")) {
    $recordPath = Join-Path $root "data\$name-process.json"
    if (Test-Path -LiteralPath $recordPath) {
        $rec = Get-Content -LiteralPath $recordPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($rec.id) {
            Stop-Process -Id $rec.id -Force -ErrorAction SilentlyContinue
            Write-Host "Stopped $name PID=$($rec.id)"
        }
        Remove-Item -LiteralPath $recordPath -Force -ErrorAction SilentlyContinue
    }
}
Get-Process -Name "frpc" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq (Join-Path $root "frpc.exe") } | Stop-Process -Force -ErrorAction SilentlyContinue
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "deployment\source\stop-adapter.ps1")
Write-Host "Windows cluster node (Flow Adapter + frpc) stopped."
