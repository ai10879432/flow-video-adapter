# 跨电脑从零部署实战手册（纯源码版）

本包仅包含本项目自身源码、自动化配置脚本与技术文档，**不包含 IXBrowser、Sub2API、PostgreSQL、Redis、FFmpeg 或原机器任何账号/密钥数据**。按照本手册，你可以在任意一台全新的 **Windows 10 / 11 / Windows Server 2019+（64 位）** 电脑上独立下载公开软件并完成全套部署。

> 技术原理与模块架构请配合阅读同目录下的 `ARCHITECTURE-TECH-CN.md`。

---

## 一、准备工作：下载安装外部公开软件

在解压本源码包（例如解压到 `D:\flow-video-adapter`，路径不要带中文或特殊符号体验最佳）之前，请先自行下载安装以下公开工具：

### 1. 必装软件（所有部署模式均需）

1. **Python 3.11 ~ 3.14（Windows 64-bit）**
   - 官方下载：<https://www.python.org/downloads/windows/>
   - 安装时勾选 **`Add python.exe to PATH`**。
2. **IXBrowser 指纹浏览器**
   - 官方下载：<https://www.ixbrowser.com/>
   - 安装后登录你的 IXBrowser 账号。
   - **开启本地 API**：进入 IXBrowser 客户端右上角/左侧 **设置（Settings） -> 本地 API（Local API）**，开启本地接口，确认端口为默认的 **`53200`**（监听 `http://127.0.0.1:53200`）。
3. **FFmpeg（用于自动检测并无损去除可见四角星水印）**
   - 官方推荐构建：<https://www.gyan.dev/ffmpeg/builds/>（下载 `ffmpeg-release-essentials.zip`）或通过终端安装：`winget install Gyan.FFmpeg`
   - 将解压后的 `bin` 目录（内含 `ffmpeg.exe` 与 `ffprobe.exe`）加入系统环境变量 `PATH`，或者直接放到本项目根目录下的 `services\ffmpeg\bin\` 目录中（程序会自动识别）。

### 2. 选装软件（仅“路线 B：接入 Sub2API 多租户计费后台”需要）

如果你只需要一个统一的本地/内网视频生成 API 服务（自动在多个 IXBrowser 浏览器间轮询负载均衡），**直接走下方“路线 A（轻量直连模式）”即可，无需安装以下组件**。若你需要多用户分发 API Key、额度计费与网页管理后台，再准备：

- **Sub2API 开源网关**：<https://github.com/Wei-Shaw/sub2api>（检出标签 `v0.1.185`）
- **PostgreSQL 15+**：<https://www.postgresql.org/download/windows/>
- **Redis 6+（Windows 版 / Memurai / Docker）**：<https://github.com/tporadowski/redis/releases> 或 Docker `redis:7-alpine`
- **编译工具链（编译打补丁后的 Sub2API 用）**：Go `1.24+`（<https://go.dev/dl/>）、Node.js `20+`（<https://nodejs.org/>）与 `pnpm`（`npm install -g pnpm`）

---

## 二、第一步：在 IXBrowser 中准备 Google Flow 浏览器环境

无论选择哪种部署路线，都请先在 IXBrowser 中准备好至少 1 个已开通 Google Flow 权限的账号窗口：

1. **创建浏览器配置（Profile）**：
   - 在 IXBrowser 新建浏览器配置，建议每个 Google 账号绑定独立的静态住宅代理（SOCKS5 / HTTP），记下 IXBrowser 列表显示的 **Profile ID**（正整数，如 `1`、`2`、`3`）。
2. **登录 Google Flow 并进入项目页**：
   - 打开该浏览器窗口，访问 `https://flow.google.com/` 并完成 Google 账号登录。
   - 点击新建或进入一个现有的项目，确保地址栏形如：
     `https://flow.google.com/project/<一串UUID>`
3. **【必做一次】完成新账号首次上传图片权利声明**：
   - 在该 Flow 项目页中，手工点击工具栏上传任意一张测试图片。
   - Google Flow 首次上传会弹出一次性的 **`Rights to use this image` / `I agree`（同意素材使用权）** 对话框，请人工点击同意一次（程序出于合规安全设计，绝不会替用户自动点击法律/权利同意按钮）。
4. **交还本地 API 托管（避免 `111003` 报错）**：
   - 确认登录态已保存后，**先关闭刚才在 IXBrowser 界面里手工点开的浏览器窗口**，随后在配置绑定前既可由脚本自动通过本地 API 打开，也可通过 API 打开，避免出现 `profile is open outside the local API (111003)` 提示。

---

## 三、第二步：初始化 Python 虚拟环境与依赖

以 PowerShell 进入解压后的项目根目录（如 `D:\flow-video-adapter`），执行一键环境安装脚本：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\deployment\source\install-venv.ps1
```

> **关键说明**：
> - 该脚本会在项目下创建 `.venv` 虚拟环境并安装 `requirements.txt`。
> - **请勿升级 `gflow-cli`**（必须保持 `gflow-cli==0.97.0`）：本项目的 `flow_adapter/gflow_compat.py` 已针对 `0.97.0` 完整移植了上游 `v0.98~v0.105` 的防退役、新版 UI 选择器与错误码提取能力，强行升级破坏内部钩子签名。
> - **无需执行 `playwright install chromium`**：程序通过 CDP 直接连接你本机的 IXBrowser 浏览器内核。

安装完成后，可随时运行隔离单元测试验证代码环境（不会触碰浏览器、不消耗任何积分）：

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

---

## 四、第三步：绑定账号并启动服务（路线 A / 路线 B 二选一）

### 路线 A：轻量直连模式（推荐，10 分钟跑通，免数据库与 Sub2API）

适合个人开发者、工作流自动化（如 ComfyUI / Dify / n8n / 自研后端）直接调用。`Flow Adapter` 本身即具备完整的多浏览器负载均衡、风控冷却换号、参考图缓存与双协议视频接口。

1. **运行交互式绑定向导**（确保 IXBrowser 客户端已打开且开启 `53200` 本地 API）：
   ```powershell
   .\.venv\Scripts\python.exe .\deployment\source\configure_standalone.py
   ```
   - 按提示确认 IXBrowser API 地址（直接回车使用默认 `http://127.0.0.1:53200`）。
   - 输入要加入调度的 IXBrowser **Profile ID**（多个用英文逗号分隔，如 `1,2,3`）。
   - 脚本会自动通过 API 打开对应窗口、自动识别（或提示输入）Flow 项目 UUID、校验编辑器就绪状态，并生成配置文件 `data/adapter.json` 与一把全局客户端密钥 **`sk-flow-...`**（同时支持多账号自动轮询调度）。

2. **启动 Flow Adapter 服务**：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\deployment\source\start-adapter.ps1
   ```
   服务默认监听 `http://127.0.0.1:18110`。

3. **无损健康验收（不消耗生成积分）**：
   另开一个 PowerShell 窗口执行：
   ```powershell
   Invoke-RestMethod http://127.0.0.1:18110/health
   Invoke-RestMethod http://127.0.0.1:18110/ready
   Invoke-RestMethod http://127.0.0.1:18110/ready/session
   ```
   当 `/ready` 与 `/ready/session` 返回 `"status": "ready"` 时，即可使用刚才生成的 `sk-flow-...` 密钥直接向 `http://127.0.0.1:18110` 发起视频生成请求！

---

### 路线 B：接入 Sub2API 多租户计费网关模式

适合需要多用户注册、独立 API Key 额度管控、分组倍率和可视化账号开关的场景。

#### B.1 获取公开版 Sub2API 并应用本项目 Flow 适配补丁

```powershell
# 1. 克隆公开仓库 Wei-Shaw/sub2api 的 v0.1.185 版本到相邻目录
git clone --branch v0.1.185 --depth 1 https://github.com/Wei-Shaw/sub2api.git D:\sub2api-src
Set-Location D:\sub2api-src

# 2. 应用本项目提供的 Flow 视频网关补丁（打通 Gemini API-Key 视频转发与停用账号任务查询绑定）
git apply D:\flow-video-adapter\patches\sub2api-v0.1.185-flow.patch

# 3. 构建前端静态资源并嵌入编译 Go 后端
Set-Location D:\sub2api-src\frontend
pnpm install --frozen-lockfile
pnpm run build
Copy-Item -Recurse -Force .\dist\* ..\backend\internal\web\dist\

Set-Location D:\sub2api-src\backend
$env:CGO_ENABLED = "0"
go build -tags embed -trimpath -o D:\sub2api\sub2api.exe .\cmd\server
```

> 可选：若希望在 Sub2API 账号列表直接展示 `Flow 剩余积分/1050` 进度条，可参考 `scripts/patch_sub2api_flow_quota_window.ps1` 或在前端组件中读取 `account.extra.flow_quota_snapshot`。

#### B.2 启动 PostgreSQL、Redis 与 Sub2API

1. 在本地启动 PostgreSQL（例如端口 `5432` 或 `15432`，新建数据库 `sub2api`）与 Redis（例如端口 `6379` 或 `16379`）。
2. 为 Sub2API 创建配置文件或环境变量文件（例如 `D:\sub2api\app.env`）：
   ```ini
   AUTO_SETUP=true
   DATA_DIR=D:\sub2api\data
   SERVER_HOST=127.0.0.1
   SERVER_PORT=18080
   SERVER_MODE=release
   DATABASE_HOST=127.0.0.1
   DATABASE_PORT=5432
   DATABASE_USER=postgres
   DATABASE_PASSWORD=你的数据库密码
   DATABASE_DBNAME=sub2api
   DATABASE_SSLMODE=disable
   REDIS_HOST=127.0.0.1
   REDIS_PORT=6379
   REDIS_PASSWORD=你的Redis密码
   REDIS_DB=0
   ADMIN_EMAIL=admin@example.com
   ADMIN_PASSWORD=请设置12位以上强密码
   JWT_SECRET=请生成64位随机十六进制字符串
   TOTP_ENCRYPTION_KEY=请生成64位随机十六进制字符串
   TZ=Asia/Shanghai
   ```
   > **注意 URL 安全白名单**：Sub2API 转发到本地 `http://127.0.0.1:18110` 时，请确保 Sub2API 配置（`config.yaml` 或后台系统安全设置）中允许本地 HTTP 上游（`security.url_allowlist.allow_insecure_http: true` 或关闭严格公网域名限制）。
3. 启动 `D:\sub2api\sub2api.exe`，在浏览器打开 `http://127.0.0.1:18080`，使用管理员账号登录，**阅读并点击确认首次启动的管理员合规声明**（未确认前调用管理 API 会返回 `423 ADMIN_COMPLIANCE_ACK_REQUIRED`）。

#### B.3 运行自动绑号脚本并启动 Flow Adapter

回到本项目根目录执行：

```powershell
# 1. 自动在 Sub2API 创建 flow/universal 分组、注册浏览器上游账号并写入 data/adapter.json
.\.venv\Scripts\python.exe .\deployment\source\configure_sub2api_accounts.py

# 2. 启动 Flow Adapter（传入你的 Sub2API app.env 路径与 API 地址）
powershell -NoProfile -ExecutionPolicy Bypass -File .\deployment\source\start-adapter.ps1 `
  -Sub2ApiEnv "D:\sub2api\app.env" `
  -Sub2ApiBaseUrl "http://127.0.0.1:18080/api/v1"
```

最后在 Sub2API 网页后台（`http://127.0.0.1:18080`）创建一个**客户端 API Key**，分组勾选 **`flow`**，下游业务即可统一请求 `http://127.0.0.1:18080`！

---

## 五、下游 API 调用示例

假设服务地址 `$BASE_URL` 为：
- **路线 A（直连 Adapter）**：`http://127.0.0.1:18110`（使用 `configure_standalone.py` 输出的 `sk-flow-...` 密钥）
- **路线 B（通过 Sub2API）**：`http://127.0.0.1:18080`（使用 Sub2API 后台创建的客户端 Key）

### 示例 1：OpenAI 风格异步视频接口（支持文生视频 / 首尾帧 / 多参考图）

```bash
# 1. 提交生成任务（默认模型 omni-1.2-flash，支持 3~15 秒整数时长）
curl -X POST "$BASE_URL/v1/videos/generations" \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "omni-1.2-flash",
    "prompt": "90s hand-drawn anime style, a steam train crossing a sunlit sea bridge, gentle waves",
    "aspect_ratio": "16:9",
    "resolution": "720p",
    "duration": 8
  }'
# 返回 202: {"id": "flow-xxx...", "request_id": "flow-xxx...", "status": "pending"}

# 2. 轮询任务状态（直到 status 变为 "completed" / "succeeded" / "done"）
curl "$BASE_URL/v1/videos/flow-xxx" -H "Authorization: Bearer YOUR_API_KEY"

# 3. 下载最终 MP4 视频（已自动完成无损去可见水印校验）
curl -L "$BASE_URL/v1/videos/flow-xxx/content" \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -o output.mp4
```

- **首尾帧模式（Frames）**：在请求 JSON（或 `instances[0]`）中传入 `"image": {"bytesBase64Encoded": "...", "mimeType": "image/png"}` 及可选尾帧 `"lastFrame": {...}`（带尾帧时 `duration` 需为 `3..10` 秒）。
- **多参考图模式（Ingredients）**：传入 `"referenceImages": [{"image": {"bytesBase64Encoded": "...", "mimeType": "image/jpeg"}, "referenceType": "asset"}]`（最多 7 张）。

### 示例 2：Google Gemini 官方 `v1beta` 原生接口（仅直连 `:18110` 或前置反代 `/v1beta`）

```python
import time
import requests

BASE = "http://127.0.0.1:18110"
API_KEY = "YOUR_API_KEY"

# 1. 提交 predictLongRunning 长任务
resp = requests.post(
    f"{BASE}/v1beta/models/omni-1.2-flash:predictLongRunning",
    headers={"x-goog-api-key": API_KEY},
    json={
        "instances": [{"prompt": "A golden retriever running through autumn leaves, cinematic lighting"}],
        "parameters": {"aspectRatio": "16:9", "resolution": "720p", "durationSeconds": 6},
    },
    timeout=30,
)
resp.raise_for_status()
op_name = resp.json()["name"]  # e.g. "models/omni-1.2-flash/operations/flow-..."

# 2. 轮询 Operation 直到 done=True
while True:
    op = requests.get(f"{BASE}/v1beta/{op_name}", headers={"x-goog-api-key": API_KEY}, timeout=15).json()
    if op.get("done"):
        break
    time.sleep(5)

if "error" in op:
    raise RuntimeError(op["error"])

video_uri = op["response"]["generateVideoResponse"]["generatedSamples"][0]["video"]["uri"]
video_bytes = requests.get(video_uri, headers={"x-goog-api-key": API_KEY}, timeout=120).content
open("gemini_out.mp4", "wb").write(video_bytes)
```

---

## 六、常见问题与排障速查表

| 现象 / 报错信息 | 原因说明与解决步骤 |
| :--- | :--- |
| `53200` 拒绝连接 (`Connection refused`) | IXBrowser 客户端未启动、未登录，或未在设置中打开 **Local API（端口 53200）**。 |
| `profile X is open outside the local API (111003)` | 该浏览器窗口是你在 IXBrowser 界面手动点开的，未受本地 API 接管。**手动关闭该窗口一次**，之后让 Adapter 或脚本自动通过 API 拉起即可。 |
| `ERR_SOCKS_CONNECTION_FAILED` / `ETIMEDOUT` | 该 IXBrowser 窗口配置的代理线路不可达，或窗口冷启动刚打开 1~2 秒本地代理桥尚未就绪。检查 IXBrowser 内代理连通性。 |
| 首张参考图上传报 `upload_error` 且未扣费 | 新 Google 账号首次在 Flow 上传图片弹出了 `Rights to use this image` 授权框。人工在该窗口上传任意图片点一次 `I agree` 即可永久解除。 |
| `We noticed some unusual activity` | Google Flow 对该账号/IP 当前环境的风控拦截（未扣费）。系统会自动单次换到其他健康浏览器重试，并让该浏览器进入阶梯冷却（2h -> 6h -> 24h），请勿强行高频重提。 |
| 状态显示 `download_pending` / `download_recovering` | 视频已在云端生成成功，仅拉取原片时遇到网络波动。后台恢复线程会自动重试取回已有媒体，**切勿重复提交新任务以免双倍扣费**。 |
| 生成的视频右下角仍有白色四角星水印 | 本机未安装 `ffmpeg`（启动时会有告警）。安装 FFmpeg 加入系统 `PATH` 后重启 Adapter，或手动执行：`.\.venv\Scripts\python.exe -m flow_adapter.watermark_remover video.mp4 --in-place`。 |
| 修改配置或更新代码后如何安全重启？ | 先检查 `data/jobs/*.json` 确认没有处于 `pending` / `running` / `generating` / `downloading` 状态的在途任务，再按 `Ctrl+C` 停止并重新启动 `start-adapter.ps1`。 |
