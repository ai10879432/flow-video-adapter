# 异地 Windows 主机（Hubstudio 指纹浏览器）并入云端统一调度部署与架构手册

本文档面向**非同一局域网（异地公网）**、使用 **Hubstudio 指纹浏览器** 的 Windows 执行节点开发与运维人员，说明整体分布式调度架构、防串乱机制、Hubstudio 本地 API 开启方法以及一键并网步骤。

---

## 一、项目整体架构与防串乱原理

```text
下游业务系统 / 第三方中转平台 (Gemini 官方 / OpenAI / a6api 协议)
        │  HTTPS: https://<CLOUD_IP>  |  HTTP: http://<CLOUD_IP> (:18080)
        ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 云服务器 (统一入口 + 全局调度 + 24h 缓存中心)                             │
│  1. Caddy 双栈网关 (:80 HTTP + :443 Let's Encrypt 官方受信 HTTPS)        │
│  2. Sub2API 网关 (:18080) —— 客户端 API Key 鉴权、账号开关、积分进度条    │
│  3. Flow Cloud Hub (127.0.0.1:18100)                                    │
│     - 每 3 秒通过 frp 隧道采集所有异地/本地节点的空闲窗口、冷却与积分打分 │
│     - 任务 ID 强制编码归属节点前缀（如 flow-win2-<uuid>）持久化粘性回源   │
│     - 请求级幂等去重 + 24h 云端 SSD 视频/图片高速缓存                    │
│  4. frps 内网穿透服务端 (:7000 TLS + Token 鉴权, 开放 28111~28120 隧道)   │
└──────────┬───────────────────────────┬───────────────────────────┬──────┘
 frp 28111 │                 frp 28112 │                 frp 28113 │
           ▼                           ▼                           ▼
┌─────────────────────┐     ┌─────────────────────┐     ┌─────────────────────────┐
│ 节点 1: Mac (mac)    │     │ 节点 2: Windows(win)│     │ 节点 3: 异地 Win (win2) │
│ - ixBrowser (:53200)│     │ - ixBrowser (:53200)│     │ - Hubstudio (:6873)     │
│ - Adapter (:18110)  │     │ - Adapter (:18110)  │     │ - Adapter (:18110)      │
│ - 局域网共享 PG 库  │◄────┤ - 共享局域网 PG 库  │     │ - 独立本地存储 (方案 A) │
└─────────────────────┘     └─────────────────────┘     └─────────────────────────┘
```

### 为什么异地节点采用「独立本地存储（方案 A）」绝对不会串乱？
1. **浏览器账号物理隔离**：异地节点使用独立的 Hubstudio 环境（`containerCode`），与原局域网的 ixBrowser 没有任何重叠窗口，不存在跨机争抢同一浏览器的可能。
2. **原任务 ID 100% 粘性路由**：云端 `Flow Cloud Hub` 派发给异地节点的任务 ID 固定为 `flow-win2-<32位hex>`，并在云端 SQLite（`hub.sqlite3`）与 Sub2API Redis（`video-task:` 48h 绑定）双重持久化。下游无论何时轮询进度或下载成片，**100% 精准路由回 `win2`（或直接命中云端 24h SSD 缓存）**，绝不会误查到 `mac` 或 `win` 上。
3. **穿透远程日志一键可查**：每个节点内置受 `X-Cluster-Secret` 保护的 `/internal/logs/recent` 诊断接口，管理员无需远程桌面，直接通过云端即可实时拉取 `win2` 的 `adapter.out.log` 与最近 15 条本地任务耗时/报错明细。

---

## 二、异地 Windows 主机前置环境准备

1. **安装 Python 3.11 ~ 3.13（勾选 `Add Python to PATH`）**：
   打开 PowerShell 验证 `python --version`。
2. **安装全局 FFmpeg（用于视频无损去水印）**：
   ```powershell
   winget install Gyan.FFmpeg
   ```
   重新打开 PowerShell 验证 `ffmpeg -version` 可正常输出。
3. **准备 `frpc.exe` 内网穿透客户端**：
   下载 Windows amd64 版 [`frp` (v0.61+)](https://github.com/fatedier/frp/releases)，将解压出的 `frpc.exe` 放到本项目根目录（例如 `D:\flow-video-adapter\frpc.exe`）。
4. **配置 Hubstudio 指纹浏览器并开启本地 API（默认端口 `6873`）**：
   - 在 Hubstudio 中创建用于跑任务的独立浏览器环境，启动浏览器登录 Google 账号并进入 `https://flow.google.com/` 创建一个项目。
   - **重要一步（消除一次性弹窗）**：在项目输入框手动上传任意一张测试图片，弹出版权提示时点击一次 **`I agree`**，确保网页能正常输入后，记下该环境的 **环境 ID（`containerCode` 纯数字编号）**。
   - 开启 Hubstudio 本地 HTTP API 服务（监听 `127.0.0.1:6873`）：
     - **方式 1（客户端界面开启）**：在 Hubstudio 客户端 `API / 开放接口` 页面开启本地 API 服务（端口 `6873`；若开启了接口凭证鉴权，记下 `app_id` 与 `private_key` / `app_secret`）。
     - **方式 2（官方 CLI 连接器启动，支持与客户端同时运行）**：在 Hubstudio 安装目录执行：
       ```powershell
       .\hubstudio_connector.exe --server_mode=http --http_port=6873 --threads=20 --app_id=<你的APP_ID> --group_code=<团队编码> --app_secret=<你的密钥>
       ```

---

## 三、一键初始化绑定并接入云端调度

将代码包解压到例如 `D:\flow-video-adapter`，在 PowerShell 中进入该目录，执行一键接入脚本（将 `-ContainerCodes` 替换为你自己的 Hubstudio 环境 ID，多个环境用英文逗号分隔）：

```powershell
cd D:\flow-video-adapter

powershell -NoProfile -ExecutionPolicy Bypass -File .\deployment\windows_cluster\join-remote-hubstudio-windows.ps1 `
  -NodeId "win2" `
  -RemotePort 28113 `
  -CloudIp "<云服务器IP>" `
  -FrpToken "<FRP_AUTH_TOKEN>" `
  -ClusterSecret "<FLOW_CLUSTER_SECRET>" `
  -ContainerCodes "223012801,223012802" `
  -HubstudioApi "http://127.0.0.1:6873" `
  -CloudSshPort "<SSH端口>" `
  -CloudSshPassword "<云服务器SSH密码>"
```
*(注：若你的 Hubstudio 本地 6873 端口要求每次请求带 HTTP Basic 鉴权，额外加上 `-HubstudioAppId "xxx" -HubstudioPrivateKey "yyy"` 即可。)*

该脚本会自动完成：
1. 创建 `.venv` 虚拟环境并安装锁定依赖（`gflow-cli==0.97.0` + `patchright` 反检测拟人驱动）；
2. 通过 `http://127.0.0.1:6873/api/v1/browser/start` 校验每个 `containerCode` 的 Flow 登录态并绑定 `project_id`，生成 `data\adapter.json`（`browser_provider = "hubstudio"`, `node_id = "win2"`）；
3. 生成 `data\frpc.toml`（将本机 `127.0.0.1:18110` 加密穿透至云端 `127.0.0.1:28113`）；
4. 自动在云端 `Flow Cloud Hub` 注册 `win2 (28113)` 节点，并在云端 `Sub2API` 创建 `[WIN2] Flow <环境ID>` 调度账号！

---

## 四、启动服务、开机自启与联调验证

1. **启动本地 Flow Adapter（监听 `127.0.0.1:18110`）**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\deployment\source\start-adapter.ps1
   ```
2. **启动 `frpc` 内网穿透隧道**：
   ```powershell
   .\frpc.exe -c .\data\frpc.toml
   ```
   看到 `start proxy success` 即表示隧道打通！（建议用 NSSM 或 Windows 任务计划程序将上述两条命令设为开机自启后台运行。）
3. **本机自检**：
   ```powershell
   curl.exe http://127.0.0.1:18110/health
   curl.exe http://127.0.0.1:18110/ready/session
   ```
   确认返回 `"browser_provider": "hubstudio"`、`"browser_engine": "patchright"`、`"node_id": "win2"`、`"status": "ready"`。
4. **公网全链路联调测试**：
   - 登录云端 Sub2API 管理后台 `https://<云服务器IP>` -> **账号管理**，即可看到 `[WIN2] Flow ...` 账号在线及实时 1050 积分进度条。
   - 运行端到端冒烟脚本验证出片：
     ```powershell
     .\.venv\Scripts\python.exe scripts\e2e_cluster_smoke.py `
       --base-url "https://<云服务器IP>" `
       --api-key "<Sub2API客户端测试Key>" `
       --duration 4 `
       --output ".\data\win2_smoke.mp4"
     ```

---

## 五、日常运维与日志排查方式

- **Windows 本机查日志**：直接查看项目目录下 `logs\adapter.out.log`（含分步耗时 `flow.job.timings` 与 RPC 状态）和 `logs\adapter.err.log`，单任务详情在 `data\jobs\<job_id>.json`。
- **云端/远程免登录查日志**：无需远程桌面连接该 Windows，管理员可直接通过穿透诊断接口实时拉取 `win2` 最新日志与本地任务列表：
  ```bash
  curl -H "X-Cluster-Secret: <FLOW_CLUSTER_SECRET>" \
    "https://<云服务器IP>/v1/cluster/nodes/win2/diagnostics?lines=120"
  ```
- **后续新增 Hubstudio 环境窗口**：
  ```powershell
  .\.venv\Scripts\python.exe scripts\configure_cluster_accounts.py `
    --node-id win2 `
    --browser-provider hubstudio `
    --browser-api http://127.0.0.1:6873 `
    --remote-port 28113 `
    --profiles "223012803,223012804"
  ```
