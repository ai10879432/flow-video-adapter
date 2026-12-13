param(
    [string]$Sub2ApiEnv = "",
    [string]$Sub2ApiBaseUrl = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root

$venvPy = Join-Path $root ".venv\Scripts\python.exe"
$bundledPy = Join-Path $root "runtime\python.exe"
$python = if (Test-Path -LiteralPath $venvPy) {
    $venvPy
} elseif (Test-Path -LiteralPath $bundledPy) {
    $bundledPy
} else {
    "python"
}

if ($Sub2ApiEnv) { $env:FLOW_SUB2API_ENV = $Sub2ApiEnv }
if ($Sub2ApiBaseUrl) { $env:FLOW_SUB2API_BASE_URL = $Sub2ApiBaseUrl }

if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Warning "ffmpeg not found in PATH. Visible watermark removal will be skipped unless ffmpeg is installed or added to PATH."
}

Write-Host "Starting Flow Adapter using Python: $python"
& $python -m flow_adapter.app
