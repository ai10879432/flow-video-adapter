$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$recordPath = Join-Path $root 'data\adapter-process.json'
if (Test-Path -LiteralPath $recordPath) {
    $record = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
    $process = Get-Process -Id $record.id -ErrorAction SilentlyContinue
    if ($process) {
        if ($process.Path -ne $record.path -or $process.StartTime.ToUniversalTime().ToString('o') -ne $record.started) { throw 'Adapter PID identity changed.' }
        Stop-Process -Id $process.Id
        $process.WaitForExit()
    }
}
$settings = Get-Content -LiteralPath (Join-Path $root 'data\deployment.json') -Raw | ConvertFrom-Json
$env:FLOW_SUB2API_ENV = Join-Path $root 'data\sub2api.env'
$env:FLOW_SUB2API_BASE_URL = "http://127.0.0.1:$($settings.sub2api_port)/api/v1"
$python = Join-Path $root 'runtime\python.exe'
$process = Start-Process -FilePath $python -ArgumentList @('-m','flow_adapter.app') -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput (Join-Path $root 'logs\adapter.out.log') -RedirectStandardError (Join-Path $root 'logs\adapter.err.log') -PassThru
@{id=$process.Id;path=$python;started=$process.StartTime.ToUniversalTime().ToString('o')} | ConvertTo-Json | Set-Content -LiteralPath $recordPath -Encoding UTF8
Start-Sleep -Seconds 3
$ready = Invoke-RestMethod -Uri "http://127.0.0.1:$($settings.adapter_port)/ready" -TimeoutSec 45
$ready | ConvertTo-Json -Depth 4
