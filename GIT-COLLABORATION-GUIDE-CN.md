# 三端 Git 统一代码管理与多节点协同合并手册

本仓库用于统一管理 **Flow Video Adapter 分布式集群** 的全部核心源码（同时驱动 **Mac 节点**、**多台 Windows 节点** 与 **云端调度中心 Cloud Hub**），彻底告别手工互传 ZIP 压缩包。

---

## 一、三端架构与「代码共享、配置隔离」铁律

同一套 GitHub 私有仓库代码同时运行在三类终端上，通过启动入口与本地 `data/` 配置文件区分角色：

| 终端角色 | 部署路径 / 节点代号 | 运行模块 | 本地私有隔离文件（Git 永久忽略，**绝不入库**） |
| :--- | :--- | :--- | :--- |
| **1. Mac 开发/工作端** | `/Users/admin/AI/flow-video-adapter` (`mac`) | `flow_adapter.app` + `test_console` | `data/adapter.json`、`data/frpc.toml`、`.venv/`、`logs/` |
| **2. Windows 工作节点端** | 局域网 `win`（ixBrowser）<br>异地 `win2`（Hubstudio） | `flow_adapter.app` | `data\adapter.json`、`data\frpc.toml`、`.venv\`、`logs\` |
| **3. 云服务器调度中心端** | `/opt/flow-cloud/flow-video-adapter` (`cloud`) | `flow_hub.app` + `test_console` | `/etc/flow-cloud/hub.json`（或 `data/hub.json`）、24h 视频缓存与 SQLite 路由账本 |

### 为什么 `git pull` 绝不会冲掉你本地的浏览器窗口和穿透配置？
仓库根目录的 `.gitignore` 已严格配置：
- **受 Git 统一管控**：`flow_adapter/`、`flow_cli/`、`flow_hub/`、`deployment/`、`scripts/`、`patches/`、`tests/`、公共技术文档与 `data/adapter.example.json` 示例模板。
- **各机器永久私有隔离**：`/data/*`（含 `adapter.json` 账号绑定、`frpc.toml` 穿透端口、视频与状态缓存）、`/logs/`、`/.venv/`、`*.env`、含密码的内部文档。
- **跨系统换行符保护**：`.gitattributes` 已强制锁定 `*.sh` 保持 `LF`（Linux/macOS 脚本永不因 Windows 拉取而损坏），`*.ps1` / `*.cmd` 保持 `CRLF`。

---

## 二、致其他 Windows 节点维护者：存量目录「首次原地接入 GitHub」操作步骤

如果你电脑上**之前已经通过解压 ZIP 压缩包跑起了程序**（目录里已有配好的 `data\adapter.json`、`data\frpc.toml` 和 `.venv`），**千万不要删目录重新 clone**，按以下 3 步原地无损接入即可：

### 第 1 步：确认已安装 Git 并获取仓库访问权限
1. 打开 PowerShell 输入 `git --version`；若未安装，请先安装 [Git for Windows](https://git-scm.com/download/win)。
2. 让仓库管理员把你的 GitHub 账号加入私有仓库 **Collaborators（协作者）**，并任选一种鉴权方式：
   - **方式 A（推荐，SSH 免密）**：在 PowerShell 执行 `ssh-keygen -t ed25519 -C "flow-win-node"` 一路回车，把生成的 `$HOME\.ssh\id_ed25519.pub` 公钥粘贴到你自己的 **GitHub -> Settings -> SSH and GPG keys**，仓库地址使用 `git@github.com:ai10879432/flow-video-adapter.git`。
   - **方式 B（HTTPS + Token）**：仓库地址使用 `https://github.com/ai10879432/flow-video-adapter.git`，首次拉取弹窗登录 GitHub 或输入 Personal Access Token。

> **国内网络连 GitHub 超时提示**：若你的 Windows 开有本地代理（例如端口 `7890` 或 `10808`），可在下一步命令末尾加上 `-ProxyUrl "http://127.0.0.1:7890"`，脚本会自动为该仓库配置 Git 代理（不影响你电脑上的其他软件）。

### 第 2 步：在原有程序目录执行「原地转 Git 并保留本地修改」脚本
在你的 `flow-video-adapter` 根目录下打开 PowerShell，先把本次提供的 `deployment\git\bootstrap-existing-node.ps1` 放入对应位置（或先在临时目录 `git clone` 一份把 `.git` 同步过来；更推荐直接运行以下一键引导命令）：

如果目录里还没有 `deployment\git\bootstrap-existing-node.ps1`，直接在你现有的 `flow-video-adapter` 根目录打开 PowerShell 依次执行以下 5 行命令完成首次绑定（SSH 可换成 `git@github.com:ai10879432/flow-video-adapter.git`）：

```powershell
# 1. 先自动备份本地 data 私有配置目录（双重保险）
Copy-Item -Path .\data -Destination ".\data.backup-$(Get-Date -Format yyyyMMdd-HHmmss)" -Recurse -Force

# 2. 原地初始化 Git 并关联 GitHub 私有仓库
git init -b main
git remote add origin https://github.com/ai10879432/flow-video-adapter.git

# （可选）若国内裸连 GitHub 超时，取消下一行注释并改成你本机的代理端口：
# git config http.proxy http://127.0.0.1:7890 ; git config https.proxy http://127.0.0.1:7890

# 3. 拉取远端代码
git fetch origin main
```

接着**根据你是否自己修改过 `.py` / `.ps1` 源码**二选一：

- **情况 A：你之前没有改过源码（只是运行了之前发的压缩包）**
  直接强制对齐最新 `main`（`data\adapter.json` 与 `data\frpc.toml` 不受任何影响）：
  ```powershell
  git checkout -B main origin/main --force
  git branch --set-upstream-to=origin/main main
  ```
- **情况 B：你在自己电脑上修改过源码，需要和最新 `main` 合并！**
  不要用 `--force` 覆盖，按下面 4 行把你的本地文件先存为本地分支再安全合并：
  ```powershell
  # 先应用远端的 .gitignore 以防误把 data/ 或 .venv/ 提交进去
  git checkout origin/main -- .gitignore .gitattributes
  git checkout -b local/my-node-edits
  git add -A
  git commit -m "chore: snapshot local node edits before merging origin/main"

  # 将远端最新 main 合并进来（Git 会自动标出差异与冲突文件）
  git merge origin/main --allow-unrelated-histories
  ```
  > 若提示 `CONFLICT`（冲突），用 VS Code 或编辑器打开提示冲突的文件，保留两边需要的逻辑后执行 `git add . && git commit -m "merge origin/main"`。

### 第 3 步：验证并重启本机 Adapter
首次对齐完成后，目录里就会出现 **`04-git-update-and-restart.cmd`**。双击它即可自动校验依赖、重启本机 `flow_adapter.app` 并完成 `127.0.0.1:18110/health` 健康自检！

---

## 三、日常三端代码同步标准流程（最常用）

完成首次接入后，以后所有代码升级都不再传压缩包：

### 1. 主控端（Mac）修改代码并发布
```bash
cd /Users/admin/AI/flow-video-adapter
git status
git add -p                        # 检查改动，确认不含任何本地密钥
git commit -m "feat: 功能或修复说明"
./deployment/git/push-and-deploy-cloud.sh
```
> 若设置了环境变量 `export FLOW_CLOUD_SSH=root@154.64.246.202`，上述脚本推完 GitHub 后会**自动通过 SSH 通知云服务器拉取最新 `main` 并平滑重启 `flow-cloud-hub`**。

### 2. 云服务器（Cloud Hub）更新
若未开启自动联动，登录云端执行一行即可：
```bash
/opt/flow-cloud/flow-video-adapter/deployment/git/update-cloud.sh
```

### 3. 其他 Windows 节点（`win` / `win2`）一键拉取并重启
收到群里「代码已更新」通知后：
- **直接双击项目根目录的 `04-git-update-and-restart.cmd`**（或运行 `powershell -ExecutionPolicy Bypass -File deployment\git\update-node.ps1`）。
- 脚本会自动完成：
  1. 若你本地有未提交临时改动，自动 `git stash` 保护；
  2. `git pull --rebase origin main` 拉取最新主干并自动恢复你的本地改动；
  3. 若 `requirements.txt` 有新增库，自动增量 `pip install`；
  4. 自动重启后台 `flow_adapter.app` 并请求 `http://127.0.0.1:18110/health` 验证 `status=ok`。

### 4. Mac 端拉取其他端合并进 `main` 的更新
```bash
./deployment/git/update-macos.sh
```

---

## 四、多端协同开发与代码合并规范（防互相覆盖）

如果其他端（如 `win` 或 `win2` 的维护者）优化了某处逻辑（例如适配了新浏览器接口、修复了某个报错），想回传合并给全集群：

1. **先拉最新主干，再切独立功能分支**（尽量不要多人同时直接往 `main` 硬推）：
   ```bash
   git checkout main
   git pull --rebase origin main
   git checkout -b fix/win2-hubstudio-timeout
   ```
2. **安全红线（提交前必查 `git status`）**：
   - **严禁使用 `git add -f`** 强行把 `data/adapter.json`、`data/frpc.toml`、`.env`、日志或真实密码提交进仓库！
   - 所有机器差异项（端口、路径、AppID、私钥、节点名）一律放在 `data/adapter.json` 或环境变量中读取，不要硬编码在 `.py` 源码里。
   - 提交前最好跑一次单元测试确认未破坏其他端协议：
     ```bash
     # Windows:
     .\.venv\Scripts\pytest.exe -q
     # macOS / Linux:
     .venv/bin/pytest -q
     ```
3. **推送分支到 GitHub 并发起 Pull Request（PR）合并**：
   ```bash
   git add .
   git commit -m "fix(hubstudio): 增加端口重连超时容错"
   git push -u origin fix/win2-hubstudio-timeout
   ```
   然后在 GitHub 网页上点击 **Compare & pull request** 合并入 `main`。合并完成后，三端各自运行一键更新脚本即可全网同步生效！

---

## 五、常见 Git 问题速查

| 现象 | 原因 | 一行解决命令 |
| :--- | :--- | :--- |
| Windows 执行 `git pull` 报错 `Failed to connect to github.com port 443` | 国内网络直连 GitHub 超时 | 配本地代理：`git config http.proxy http://127.0.0.1:7890` 以及 `git config https.proxy http://127.0.0.1:7890`（把 `7890` 换成你代理软件的 HTTP 端口） |
| Windows 使用 SSH 走代理仍连不上 `22` 端口 | 部分网络封禁 SSH `22` 端口 | 在 `$HOME\.ssh\config` 中为 `github.com` 配 `Hostname ssh.github.com` + `Port 443`，或直接改用 `https://github.com/...` 仓库地址 |
| `04-git-update-and-restart.cmd` 提示行级冲突停止重启 | 你改的同一行代码与远端最新提交撞车 | 运行 `git status` 查看带 `both modified` 的文件，手动打开删掉 `<<<<<<<` / `>>>>>>>` 冲突标记保存后，再双击一次更新脚本 |
| 想放弃本机所有源码临时改动、完全恢复成 GitHub 最新版 | 本地调试改乱了代码 | `git fetch origin main && git reset --hard origin/main`（**放心：该命令只重置源码，不会删除被 `.gitignore` 忽略的 `data\adapter.json` 和 `data\frpc.toml`**） |
