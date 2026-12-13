$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
foreach ($name in @('adapter','sub2api','redis-server','redis')) {
    $recordPath = Join-Path $root "data\$name-process.json"
    if (-not (Test-Path -LiteralPath $recordPath)) { continue }
    $record = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
    $process = Get-Process -Id $record.id -ErrorAction SilentlyContinue
    if ($process) {
        if ($process.Path -ne $record.path -or $process.StartTime.ToUniversalTime().ToString('o') -ne $record.started) {
            throw "PID identity changed for $name; refusing to stop another process."
        }
        if ($name -eq 'redis-server') {
            $settings = Get-Content -LiteralPath (Join-Path $root 'data\deployment.json') -Raw | ConvertFrom-Json
            $secretLine = Get-Content -LiteralPath (Join-Path $root 'data\sub2api.env') -Encoding UTF8 | Where-Object { $_.StartsWith('REDIS_PASSWORD=') }
            $env:REDISCLI_AUTH = $secretLine.Substring('REDIS_PASSWORD='.Length)
            try {
                & (Join-Path $root 'services\redis\redis-cli.exe') -h 127.0.0.1 -p $settings.redis_port SHUTDOWN SAVE
                if ($LASTEXITCODE -ne 0) { throw 'Redis shutdown failed.' }
            } finally { Remove-Item Env:REDISCLI_AUTH -ErrorAction SilentlyContinue }
            $process.WaitForExit(10000) | Out-Null
        } else {
            $savedPreference = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            $killResult = & taskkill.exe /PID $process.Id /T /F 2>&1
            $killExitCode = $LASTEXITCODE
            $ErrorActionPreference = $savedPreference
            if ($killExitCode -ne 0 -and (Get-Process -Id $process.Id -ErrorAction SilentlyContinue)) { throw "Could not stop $name`: $killResult" }
        }
    }
    Remove-Item -LiteralPath $recordPath
}
$pgData = Join-Path $root 'data\postgres'
if (Test-Path -LiteralPath (Join-Path $pgData 'postmaster.pid')) {
    & (Join-Path $root 'services\postgresql\bin\pg_ctl.exe') -D $pgData -m fast -w stop
    if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL stop failed.' }
}
Write-Host 'This deployment is stopped.'
