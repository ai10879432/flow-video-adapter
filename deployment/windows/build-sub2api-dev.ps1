param([switch]$Frontend, [switch]$Restore, [switch]$UseModuleCache)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$sourceRoot = Join-Path $root 'sources\sub2api'
$outputRoot = Join-Path $root 'build'
if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot 'backend\go.mod'))) { throw 'Use the developer edition containing sources/sub2api.' }
if (-not (Get-Command go -ErrorAction SilentlyContinue)) { throw 'Install Go 1.27.0 or later first.' }
if ($Frontend) {
    if (-not (Get-Command pnpm -ErrorAction SilentlyContinue)) { throw 'Install Node.js and pnpm first.' }
    Push-Location -LiteralPath (Join-Path $sourceRoot 'frontend')
    try {
        if ($Restore) {
            & pnpm install --frozen-lockfile
            if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency restore failed.' }
        }
        & pnpm run build
        if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed.' }
    } finally { Pop-Location }
}
New-Item -ItemType Directory -Path $outputRoot -Force | Out-Null
$env:CGO_ENABLED = '0'
$env:GOOS = 'windows'
$env:GOARCH = 'amd64'
Push-Location -LiteralPath (Join-Path $sourceRoot 'backend')
try {
    $moduleMode = '-mod=mod'
    if (-not $UseModuleCache -and (Test-Path -LiteralPath 'vendor\modules.txt')) { $moduleMode = '-mod=vendor' }
    & go build $moduleMode -tags embed -trimpath -o (Join-Path $outputRoot 'sub2api.exe') ./cmd/server
    if ($LASTEXITCODE -ne 0) { throw 'Sub2API build failed.' }
} finally { Pop-Location }
Write-Host 'Built build/sub2api.exe. No running executable or service was replaced.'
