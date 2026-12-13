param(
    [string]$PythonExe = "python",
    [switch]$UseWindowsLock
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root

Write-Host "[1/3] Checking Python version..."
$ver = & $PythonExe -c "import sys; assert sys.version_info >= (3, 11), f'Python >= 3.11 required, got {sys.version}'; print(sys.version.split()[0])"
if ($LASTEXITCODE -ne 0) { throw "Please install Python 3.11+ (64-bit) from https://www.python.org/downloads/ first." }
Write-Host "  Found Python $ver"

$venvDir = Join-Path $root ".venv"
$venvPy = Join-Path $venvDir "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPy)) {
    Write-Host "[2/3] Creating virtual environment at .venv ..."
    & $PythonExe -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create virtual environment." }
} else {
    Write-Host "[2/3] Reusing existing virtual environment at .venv ..."
}

$reqFile = if ($UseWindowsLock) { "requirements-windows-lock.txt" } else { "requirements.txt" }
Write-Host "[3/3] Installing dependencies from $reqFile (keeping gflow-cli==0.97.0 pinned)..."
& $venvPy -m pip install --upgrade pip
& $venvPy -m pip install -r (Join-Path $root $reqFile)
if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }

Write-Host ""
Write-Host "Environment ready! Note: Playwright connects to IXBrowser over CDP, so 'playwright install chromium' is NOT needed."
Write-Host "Next step:"
Write-Host "  - Standalone Mode (no Sub2API/DB): .\.venv\Scripts\python.exe deployment\source\configure_standalone.py"
Write-Host "  - Sub2API Mode:                    .\.venv\Scripts\python.exe deployment\source\configure_sub2api_accounts.py"
