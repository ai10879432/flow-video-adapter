param(
    [string]$RepoUrl = "",
    [string]$Branch = "main",
    [string]$ProxyUrl = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root

Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host " Flow Video Adapter — 存量节点原地接入 GitHub 私有仓库向导" -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "未检测到 git 命令，请先安装 Git for Windows (https://git-scm.com/download/win) 后重试。"
}

if (-not $RepoUrl) {
    $RepoUrl = (Read-Host "请输入 GitHub 私有仓库地址 (SSH 或 HTTPS，例如 git@github.com:xxx/flow-video-adapter.git)").Trim()
}
if (-not $RepoUrl) {
    throw "仓库地址不能为空。"
}

# 1. 自动备份本地 data\ 目录（包含 adapter.json、frpc.toml 等所有节点私有配置）
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$dataDir = Join-Path $root "data"
if (Test-Path -LiteralPath $dataDir) {
    $backupDataDir = Join-Path $root "data.backup-$stamp"
    Write-Host "[1/5] 正在备份本地 data\ 私有配置目录 -> $backupDataDir ..." -ForegroundColor Yellow
    New-Item -ItemType Directory -Force -Path $backupDataDir | Out-Null
    foreach ($cfgName in @("adapter.json", "frpc.toml", "test-console.json", "deployment.json", "sub2api.env", "cloud-cluster.env")) {
        $srcFile = Join-Path $dataDir $cfgName
        if (Test-Path -LiteralPath $srcFile) {
            Copy-Item -LiteralPath $srcFile -Destination (Join-Path $backupDataDir $cfgName) -Force
        }
    }
    Write-Host "  [OK] 节点私有配置已安全备份（.gitignore 已隔离 data/*，后续 git pull 绝不会覆盖）。" -ForegroundColor Green
}

# 2. 如果之前通过压缩包部署且存在 MANIFEST.sha256，智能检测本机是否手工改过源码文件
$manifestPath = Join-Path $root "MANIFEST.sha256"
$modifiedLocalFiles = New-Object System.Collections.Generic.List[string]
if ((Test-Path -LiteralPath $manifestPath) -and (-not (Test-Path -LiteralPath (Join-Path $root ".git")))) {
    Write-Host "[2/5] 正在扫描本机是否对旧版压缩包源码做过本地修改..." -ForegroundColor Yellow
    $lines = Get-Content -LiteralPath $manifestPath -Encoding UTF8
    foreach ($line in $lines) {
        if ($line -match "^([0-9a-fA-F]{64})\s+(.+)$") {
            $expectedHash = $Matches[1].ToLower()
            $relPath = $Matches[2].Trim()
            if ($relPath -in @("BUILD.json", "START-HERE.md", "data/adapter.example.json")) { continue }
            $fullPath = Join-Path $root ($relPath -replace "/", "\")
            if (Test-Path -LiteralPath $fullPath) {
                $actualHash = (Get-FileHash -LiteralPath $fullPath -Algorithm SHA256).Hash.ToLower()
                if ($actualHash -ne $expectedHash) {
                    $modifiedLocalFiles.Add($relPath)
                }
            }
        }
    }
}

$localDiffBackupDir = Join-Path $root "logs\pre-git-local-edits-$stamp"
if ($modifiedLocalFiles.Count -gt 0) {
    New-Item -ItemType Directory -Force -Path $localDiffBackupDir | Out-Null
    Write-Host "  [注意] 检测到以下 $($modifiedLocalFiles.Count) 个源码文件曾在本机被手工修改，已自动备份至 $localDiffBackupDir ：" -ForegroundColor Magenta
    foreach ($rel in $modifiedLocalFiles) {
        Write-Host "    - $rel" -ForegroundColor Magenta
        $src = Join-Path $root ($rel -replace "/", "\")
        $dst = Join-Path $localDiffBackupDir ($rel -replace "/", "\")
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst) | Out-Null
        Copy-Item -LiteralPath $src -Destination $dst -Force
    }
} else {
    Write-Host "[2/5] 未检测到旧压缩包源码手工改动，可直接平滑对齐最新主干。" -ForegroundColor Green
}

# 3. 初始化 Git 仓库并配置远端与可选代理
Write-Host "[3/5] 正在初始化本地 Git 仓库并绑定 origin -> $RepoUrl ..." -ForegroundColor Yellow
if (-not (Test-Path -LiteralPath (Join-Path $root ".git"))) {
    & git init -b $Branch
}
if ($ProxyUrl) {
    & git config http.proxy $ProxyUrl
    & git config https.proxy $ProxyUrl
    Write-Host "  已为当前仓库设置 Git 代理: $ProxyUrl"
}

$existingOrigin = (& git remote get-url origin 2>$null)
if ($LASTEXITCODE -eq 0 -and $existingOrigin) {
    & git remote set-url origin $RepoUrl
} else {
    & git remote add origin $RepoUrl
}

# 4. 拉取远端最新代码并对齐主干
Write-Host "[4/5] 正在从 GitHub 拉取 origin/$Branch ..." -ForegroundColor Yellow
& git fetch origin $Branch
if ($LASTEXITCODE -ne 0) {
    throw "git fetch 失败！请检查：1) GitHub 仓库权限（SSH Key 或 Personal Access Token）；2) 国内网络是否需传入 -ProxyUrl http://127.0.0.1:7890"
}

& git checkout -B $Branch "origin/$Branch" --force
if ($LASTEXITCODE -ne 0) {
    throw "git checkout 对齐 origin/$Branch 失败。"
}
& git branch --set-upstream-to="origin/$Branch" $Branch | Out-Null

# 5. 如果本机之前手工改过源码，自动恢复到工作区供 git diff 核对合并！
if ($modifiedLocalFiles.Count -gt 0) {
    Write-Host "[5/5] 正在将你之前手工修改过的文件写回工作区以便查看差异与合并..." -ForegroundColor Yellow
    foreach ($rel in $modifiedLocalFiles) {
        $bak = Join-Path $localDiffBackupDir ($rel -replace "/", "\")
        $dst = Join-Path $root ($rel -replace "/", "\")
        Copy-Item -LiteralPath $bak -Destination $dst -Force
    }
    Write-Host ""
    Write-Host "=================================================================" -ForegroundColor Magenta
    Write-Host " 已完成 Git 绑定！你之前的本地改动已保留在工作区，请执行：" -ForegroundColor Magenta
    Write-Host "   git status" -ForegroundColor White
    Write-Host "   git diff          (核对你的本地改动与最新 main 的差异)" -ForegroundColor White
    Write-Host " - 若确认你的改动仍需保留并提交给团队：git checkout -b feat/win-local-merge && git commit -am 'merge local changes' && git push -u origin feat/win-local-merge" -ForegroundColor White
    Write-Host " - 若最新 main 已包含所需功能、无需保留旧改动：git checkout -- ." -ForegroundColor White
    Write-Host "=================================================================" -ForegroundColor Magenta
} else {
    Write-Host "[5/5] 已无损对齐到 GitHub 最新 $Branch 分支！后续日常更新只需双击 04-git-update-and-restart.cmd" -ForegroundColor Green
}
