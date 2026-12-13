$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root
$python = Join-Path $root 'runtime\python.exe'
$env:PATH = (Join-Path $root 'runtime') + ';' + $env:PATH
if (-not (Test-Path -LiteralPath 'data\deployment.json')) {
    & $python 'deployment\windows\setup.py'
    if ($LASTEXITCODE -ne 0) { throw 'Configuration failed.' }
}
$settings = Get-Content -LiteralPath 'data\deployment.json' -Raw | ConvertFrom-Json
$values = @{}
Get-Content -LiteralPath 'data\sub2api.env' -Encoding UTF8 | ForEach-Object {
    if ($_ -match '^([A-Z_0-9]+)=(.*)$') {
        $values[$matches[1]] = $matches[2]
        [Environment]::SetEnvironmentVariable($matches[1], $matches[2], 'Process')
    }
}
$env:FLOW_SUB2API_ENV = Join-Path $root 'data\sub2api.env'
$env:FLOW_SUB2API_BASE_URL = "http://127.0.0.1:$($settings.sub2api_port)/api/v1"
foreach ($port in @($settings.db_port,$settings.redis_port,$settings.sub2api_port,$settings.adapter_port)) {
    if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) {
        throw "Port $port is already in use. Stop the existing stack before starting this copy."
    }
}
$pg = Join-Path $root 'services\postgresql\bin'
$pgData = Join-Path $root 'data\postgres'
if (-not (Test-Path -LiteralPath (Join-Path $pgData 'PG_VERSION'))) {
    $pwFile = Join-Path $root 'data\postgres-init-password.tmp'
    [IO.File]::WriteAllText($pwFile, $values.DATABASE_PASSWORD, [Text.Encoding]::ASCII)
    try {
        & (Join-Path $pg 'initdb.exe') -D $pgData -U sub2api --encoding=UTF8 --locale=C --auth-host=scram-sha-256 --auth-local=scram-sha-256 "--pwfile=$pwFile"
        if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL initialization failed.' }
    } finally { Remove-Item -LiteralPath $pwFile -ErrorAction SilentlyContinue }
}
& (Join-Path $pg 'pg_ctl.exe') -D $pgData -l (Join-Path $root 'logs\postgres.log') -o "-h 127.0.0.1 -p $($settings.db_port)" -w start
if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL failed to start.' }
$env:PGPASSWORD = $values.DATABASE_PASSWORD
$dbExists = & (Join-Path $pg 'psql.exe') -h 127.0.0.1 -p $settings.db_port -U sub2api -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='sub2api'"
if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL authentication failed.' }
if ($dbExists -ne '1') {
    & (Join-Path $pg 'createdb.exe') -h 127.0.0.1 -p $settings.db_port -U sub2api sub2api
    if ($LASTEXITCODE -ne 0) { throw 'Database creation failed.' }
}
Remove-Item Env:PGPASSWORD
function Start-BundledProcess($name, $file, $arguments, $workingDirectory) {
    $options = @{ FilePath=$file; WorkingDirectory=$workingDirectory; WindowStyle='Hidden'; RedirectStandardOutput=(Join-Path $root "logs\$name.out.log"); RedirectStandardError=(Join-Path $root "logs\$name.err.log"); PassThru=$true }
    if ($arguments.Count -gt 0) { $options.ArgumentList = $arguments }
    $process = Start-Process @options
    $record = @{ id=$process.Id; path=$file; started=$process.StartTime.ToUniversalTime().ToString('o') }
    $record | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $root "data\$name-process.json") -Encoding UTF8
}
Start-BundledProcess 'redis' (Join-Path $root 'services\redis\RedisService.exe') @('run','--foreground','--config',('"' + (Join-Path $root 'data\redis.conf') + '"'),'--dir',('"' + (Join-Path $root 'data\redis') + '"'),'--port', $settings.redis_port) $root
for ($i=0; $i -lt 30; $i++) {
    if (Get-NetTCPConnection -State Listen -LocalPort $settings.redis_port -ErrorAction SilentlyContinue) { break }
    Start-Sleep -Seconds 1
}
if ($i -eq 30) { throw 'Redis failed to start; inspect logs.' }
$redisProcessId = (Get-NetTCPConnection -State Listen -LocalPort $settings.redis_port | Select-Object -First 1).OwningProcess
$redisProcess = Get-Process -Id $redisProcessId
$expectedRedis = Join-Path $root 'services\redis\redis-server.exe'
if ($redisProcess.Path -ne $expectedRedis) { throw 'Unexpected Redis listener process.' }
@{ id=$redisProcess.Id; path=$redisProcess.Path; started=$redisProcess.StartTime.ToUniversalTime().ToString('o') } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $root 'data\redis-server-process.json') -Encoding UTF8
Start-BundledProcess 'sub2api' (Join-Path $root 'services\sub2api\sub2api.exe') @() (Join-Path $root 'services\sub2api')
for ($i=0; $i -lt 90; $i++) {
    try {
        $null = Invoke-RestMethod -Uri "http://127.0.0.1:$($settings.sub2api_port)/health" -TimeoutSec 2
        break
    } catch { Start-Sleep -Seconds 1 }
}
if ($i -eq 90) { throw 'Sub2API failed to become healthy; inspect logs.' }
Start-BundledProcess 'adapter' $python @('-m','flow_adapter.app') $root
for ($i=0; $i -lt 30; $i++) {
    try {
        $null = Invoke-RestMethod -Uri "http://127.0.0.1:$($settings.adapter_port)/health" -TimeoutSec 2
        break
    } catch { Start-Sleep -Seconds 1 }
}
if ($i -eq 30) { throw 'Adapter failed to start; inspect logs.' }
Write-Host "Sub2API: http://127.0.0.1:$($settings.sub2api_port)"
Write-Host "Adapter: http://127.0.0.1:$($settings.adapter_port)/ready"
Write-Host 'Started. Log in to IXBrowser, create/login profiles, then run 03-configure-accounts.cmd.'
