param(
    [string]$Branch = "main",
    [switch]$NoRestart
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
Set-Location -LiteralPath $root

foreach ($gitCand in @("C:\Program Files\Git\cmd", "$env:LOCALAPPDATA\Programs\Git\cmd", "$env:LOCALAPPDATA\Programs\MinGit\cmd")) {
    if ((Test-Path -LiteralPath (Join-Path $gitCand "git.exe")) -and ($env:PATH -notlike "*$gitCand*")) {
        $env:PATH = "$gitCand;$env:PATH"
    }
}
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    foreach ($ffCand in @("C:\Program Files\ffmpeg\bin", "C:\ffmpeg\bin", "D:\ffmpeg-5.1.2-full_build\bin", (Join-Path $root "services\ffmpeg\bin"))) {
        if (Test-Path -LiteralPath (Join-Path $ffCand "ffmpeg.exe")) {
            $env:PATH = "$ffCand;$env:PATH"
            break
        }
    }
}

Write-Host "=== [1/4] 检查本地 Git 工作区状态 ===" -ForegroundColor Cyan
if (-not (Test-Path -LiteralPath (Join-Path $root ".git"))) {
    throw "当前目录尚未初始化 Git！请先运行一次：powershell -ExecutionPolicy Bypass -File deployment\git\bootstrap-existing-node.ps1"
}

$oldHead = (& git rev-parse HEAD 2>$null).Trim()
$dirtyTracked = (& git status --porcelain --untracked-files=no)
$stashed = $false

if ($dirtyTracked) {
    $stashMsg = "auto-stash-before-pull-" + (Get-Date -Format "yyyyMMdd-HHmmss")
    Write-Host "  检测到本地有未提交的源码修改，自动暂存 ($stashMsg) ..." -ForegroundColor Yellow
    & git stash push -m $stashMsg
    if ($LASTEXITCODE -ne 0) { throw "git stash 失败，已中止更新。" }
    $stashed = $true
}

Write-Host "=== [2/4] 从 GitHub 拉取并合并最新代码 (origin/$Branch) ===" -ForegroundColor Cyan
& git pull --rebase origin $Branch
if ($LASTEXITCODE -ne 0) {
    Write-Host "  [错误] git pull --rebase 遇到冲突或网络异常！请处理冲突 (git status) 或执行 git rebase --abort 回退。" -ForegroundColor Red
    exit 1
}

if ($stashed) {
    Write-Host "  正在恢复并自动合并你的本地暂存修改 (git stash pop) ..." -ForegroundColor Yellow
    & git stash pop
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  [注意] 本地未提交修改与远端更新存在行级冲突！已停止自动重启，请先打开冲突文件解决后再重启服务。" -ForegroundColor Red
        & git status
        exit 1
    }
}

$newHead = (& git rev-parse HEAD 2>$null).Trim()
if ($oldHead -eq $newHead) {
    Write-Host "  当前已是最新提交 ($newHead)。" -ForegroundColor Green
} else {
    Write-Host "  已从 $oldHead 更新至 $newHead ：" -ForegroundColor Green
    & git log --oneline "$oldHead..$newHead"
}

Write-Host "=== [3/4] 检查 Python 依赖是否变更 ===" -ForegroundColor Cyan
$venvPy = Join-Path $root ".venv\Scripts\python.exe"
$bundledPy = Join-Path $root "runtime\python.exe"
$python = if (Test-Path -LiteralPath $venvPy) { $venvPy } elseif (Test-Path -LiteralPath $bundledPy) { $bundledPy } else { "" }

if ($python -and ($oldHead -ne $newHead)) {
    $changedFiles = (& git diff --name-only $oldHead $newHead)
    if ($changedFiles -match "^requirements") {
        Write-Host "  检测到 requirements 依赖列表变更，正在增量同步依赖..." -ForegroundColor Yellow
        & $python -m pip install -r (Join-Path $root "requirements.txt")
    }
}

if ($NoRestart) {
    Write-Host "=== [4/4] 已指定 -NoRestart，跳过服务重启 ===" -ForegroundColor Yellow
    exit 0
}

Write-Host "=== [4/4] 平滑重启本机 Flow Video Adapter 并自检 ===" -ForegroundColor Cyan
$legacyDeployJson = Join-Path $root "data\deployment.json"
$legacyRestartPs1 = Join-Path $root "deployment\windows\restart-adapter.ps1"

if ((Test-Path -LiteralPath $legacyDeployJson) -and (Test-Path -LiteralPath $legacyRestartPs1) -and (Test-Path -LiteralPath $bundledPy)) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $legacyRestartPs1
} else {
    if (-not $python) { $python = "python" }
    # 查找当前目录下正在运行的 flow_adapter.app 进程并停止
    $procs = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match "flow_adapter\.app" }
    foreach ($p in $procs) {
        Write-Host "  正在停止旧 Adapter 进程 PID=$($p.ProcessId) ..."
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 1
    $logsDir = Join-Path $root "logs"
    $dataDir = Join-Path $root "data"
    New-Item -ItemType Directory -Force -Path $logsDir, $dataDir | Out-Null
    $proc = Start-Process -FilePath $python `
        -ArgumentList @("-m", "flow_adapter.app") `
        -WorkingDirectory $root `
        -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logsDir "adapter.out.log") `
        -RedirectStandardError (Join-Path $logsDir "adapter.err.log") `
        -PassThru
    @{ id = $proc.Id; path = $python; started = (Get-Date).ToUniversalTime().ToString("o") } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $dataDir "adapter-process.json") -Encoding UTF8
    $adapterPort = 18110
    $adapterJson = Join-Path $dataDir "adapter.json"
    if (Test-Path -LiteralPath $adapterJson) {
        try {
            $cfg = Get-Content -LiteralPath $adapterJson -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($cfg.port) { $adapterPort = [int]$cfg.port }
        } catch {}
    }
    Write-Host "  已后台启动新 Flow Adapter 进程 (PID=$($proc.Id))，等待健康自检..."
    Start-Sleep -Seconds 3
    $health = Invoke-RestMethod -Uri "http://127.0.0.1:${adapterPort}/health" -TimeoutSec 15
    Write-Host ("  [OK] 健康检查通过: node_id=" + $health.node_id + ", status=" + $health.status) -ForegroundColor Green

    $frpcExe = Join-Path $root "frpc.exe"
    $frpcCfg = Join-Path $dataDir "frpc.toml"

    # 自动将旧云端 IP (154.64.246.202) 迁移切换至新 10G 云端服务器 IP (179.253.229.137)
    $frpcMigrated = $false
    $activeFrpcProcs = Get-CimInstance Win32_Process -Filter "Name = 'frpc.exe'" -ErrorAction SilentlyContinue
    $candidateCfgs = [System.Collections.Generic.List[string]]::new()
    foreach ($cand in @($frpcCfg, (Join-Path $root "frpc.toml"), (Join-Path $root "deployment\frpc.toml"))) {
        if (Test-Path -LiteralPath $cand) { [void]$candidateCfgs.Add($cand) }
    }
    foreach ($fp in $activeFrpcProcs) {
        if ($fp.ExecutablePath -and (Test-Path -LiteralPath $fp.ExecutablePath)) {
            $frpcExe = $fp.ExecutablePath
        }
        if ($fp.CommandLine -match '-c\s+"?([^"\s]+frpc[^"\s]*\.toml)"?') {
            $cmdCfg = $Matches[1]
            if (-not [System.IO.Path]::IsPathRooted($cmdCfg)) {
                $cmdCfg = Join-Path $root $cmdCfg
            }
            if ((Test-Path -LiteralPath $cmdCfg) -and (-not $candidateCfgs.Contains($cmdCfg))) {
                [void]$candidateCfgs.Add($cmdCfg)
            }
        }
    }
    foreach ($cfgFile in $candidateCfgs) {
        $rawToml = Get-Content -LiteralPath $cfgFile -Raw -Encoding UTF8
        if ($rawToml -match '154\.64\.246\.202') {
            $updatedToml = $rawToml -replace '154\.64\.246\.202', '179.253.229.137'
            [System.IO.File]::WriteAllText($cfgFile, $updatedToml, (New-Object System.Text.UTF8Encoding($false)))
            Write-Host "  [云端迁移] 已自动将 $cfgFile 中的 serverAddr 更新为 179.253.229.137" -ForegroundColor Yellow
            $frpcCfg = $cfgFile
            $frpcMigrated = $true
        }
    }
    if ($frpcMigrated -and $activeFrpcProcs) {
        foreach ($fp in $activeFrpcProcs) {
            Write-Host "  正在重启旧 frpc 穿透进程 (PID=$($fp.ProcessId)) 以连接新云服务器..." -ForegroundColor Yellow
            Stop-Process -Id $fp.ProcessId -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Seconds 1
    }

    if ((Test-Path -LiteralPath $frpcExe) -and (Test-Path -LiteralPath $frpcCfg)) {
        $runningFrpc = Get-Process -Name "frpc" -ErrorAction SilentlyContinue
        if (-not $runningFrpc) {
            $frpcProc = Start-Process -FilePath $frpcExe `
                -ArgumentList @("-c", $frpcCfg) `
                -WorkingDirectory $root `
                -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $logsDir "frpc.out.log") `
                -RedirectStandardError (Join-Path $logsDir "frpc.err.log") `
                -PassThru
            Write-Host "  已自动拉起 frpc 内网穿透隧道 -> 179.253.229.137 (PID=$($frpcProc.Id))" -ForegroundColor Green
        } else {
            Write-Host "  [OK] frpc 内网穿透隧道运行中 (PID=$($runningFrpc[0].Id))" -ForegroundColor Green
        }
    }
}
