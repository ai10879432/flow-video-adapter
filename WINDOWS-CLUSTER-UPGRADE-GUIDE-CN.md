# Windows 节点集群化改造、多协议视频兼容与 Flow 生图接入完整技术文档

本文档面向局域网内另一台 **Windows 执行节点（`node_id = "win"`）** 的开发/运维人员，完整说明：
1. **云端穿透 + 统一调度 + 局域网共享数据库** 架构改造说明与代码变更清单；
2. **Windows 端升级改造与并入集群实操步骤**（支持在原有 Windows 工程上平滑升级，保留已绑定浏览器账号）；
3. **下游视频接口全兼容规范**（同时兼容 **Gemini 官方接口**、**OpenAI 视频接口**、以及第三方中转 **a6api 统一/旧版视频接口**）；
4. **新增 Flow 图片生成功能规范**（基于 Flow 网页端三款模型，严格对齐 **Gemini API 官方模型 ID**，同步支持 Gemini 原生、OpenAI Images、`a6api` 异步生图与 Chat 生图）。

---

## 一、整体架构与防错乱机制说明

```text
下游业务系统 / 第三方中转商 (如 a6api)
        │  同时支持 HTTP (http://154.64.246.202 / :18080)
        │  与官方受信证书 HTTPS (https://154.64.246.202)
        ▼
┌───────────────────────────────────────────────────────────────────┐
│ 云服务器 (154.64.246.202)                                          │
│  1. Caddy 2.11 双栈网关 (:80 HTTP + :443 Let's Encrypt IP HTTPS)  │
│  2. Sub2API 网关 (:18080) —— 统一 API Key 鉴权、分组计费、账号开关 │
│  3. Flow Cloud Hub (127.0.0.1:18100)                              │
│     - 全局跨机调度器（综合 Mac + Windows 窗口冷却、预热与额度打分）│
│     - job_id -> owner_node_id 持久化粘性路由（SQLite WAL）        │
│     - 24h 云端 SSD 临时缓存（视频 MP4 Range 206 + 生成图片缓存）   │
│  4. frps 内网穿透服务端 (:7000 TLS 双向 Token 鉴权)                │
└───────────────┬───────────────────────────────────┬───────────────┘
   frp 隧道 28111│                                   │frp 隧道 28112
                ▼                                   ▼
┌───────────────────────────────┐   ┌───────────────────────────────┐
│ 局域网 Mac 节点 (node_id=mac)  │   │ 局域网 Windows 节点 (node_id=win)│
│ - Flow Adapter (127.0.0.1:18110)│ │ - Flow Adapter (127.0.0.1:18110)│
│ - ixBrowser (:53200) + FFmpeg │   │ - ixBrowser (:53200) + FFmpeg │
│ - 宿主机 PostgreSQL 17 (:5432)│◄──┤   通过局域网直连 192.168.1.6:5432│
└───────────────────────────────┘   └───────────────────────────────┘
```

### 核心防错乱设计（Windows 改造必须了解的 4 条规则）
1. **原任务 ID 100% 粘性回源**：云端生成的视频任务 ID 固定编码归属节点（如 `flow-mac-<uuid>`、`flow-win-<uuid>`）并持久化在云端 `hub.sqlite3` 与局域网共享 PostgreSQL `cluster_jobs` 表中。下游查询状态或下载视频时，**永远精准路由回当初生成该任务的电脑**，绝不会跨机查出 `404`。
2. **启动崩溃恢复严格按 `node_id` 隔离**：`ClusterJobStore` 在进程重启时只执行 `WHERE node_id = 'win'` 的中断清理——重启 Windows 节点绝不会误伤 Mac 正在生成的任务（反之亦然）。
3. **跨机 `project_id` 互斥锁**：局域网共享库 `cluster_active_projects` 禁止 Mac 和 Windows 同时挂载同一个 Google Flow `project_id`，请确保两台电脑的 ixBrowser 登录不同的 Google Flow 账号/项目。
4. **未扣费跨机自动容灾，已提交严禁重发**：若某台电脑在点击发送前因代理断连失败（`pre_submit_unbilled=True`，消耗 0 积分），云端自动无感切到另一台电脑重试一次；一旦已点击提交进入生成，严禁重发以防双倍扣积分。

---

## 二、核心代码改动清单（供 Windows 对照合并或直接覆盖）

如果你在原有 Windows 工程上合并代码，本次新增与修改的核心模块如下（**切勿修改本地 `data/` 目录下的已有浏览器登录数据，保持 `gflow-cli==0.97.0` 版本锁定**）：

| 文件路径 | 变更类型 | 说明 |
| :--- | :--- | :--- |
| `flow_adapter/platform_keys.py` | **新增** | Windows (`Control+a`/`Control+End`) 与 macOS (`Meta+a`/`Meta+ArrowDown`) 跨平台热键抽象 |
| `flow_adapter/cluster_store.py` | **新增** | 局域网共享 PostgreSQL 存储层（`ClusterDB`、`ClusterJobStore`、`ClusterCoordinator`、`ClusterPacing`、`ClusterAssetCache`） |
| `flow_adapter/gemini_image.py` | **新增** | **第 4 点核心**：Flow 三款生图模型与 Gemini 官方模型 ID 映射、14 种比例解析、Gemini/OpenAI/Chat 协议编解码 |
| `flow_adapter/model_catalog.py` | **新增** | OpenAI / Gemini / `a6api` 模型发现目录（含 `openai-video` 与 `image-generation` 能力标签）及异步生图任务池 |
| `flow_cli/migrated_image.py` | **升级** | 适配新版 Flow 网页端比例下拉菜单（14 种比例）、模型菜单精准匹配、参考图 `@mention` 挂载（图生图/修图）及多 CDN 下载 |
| `flow_adapter/gemini_video.py` | **升级** | **第 3 点核心**：支持 OpenAI/`a6api` 的 `seconds`（含 `"5s"`/`"5秒"`/小数向上取整）、`size`（`1280x720` 等）、`multipart/form-data` 上传、Veo 官方模型别名、`queued -> in_progress -> completed` 状态格式及 `a6api` 标准错误码 |
| `flow_adapter/worker.py` | **升级** | 新增 `generate_images_sync` 同步浏览器生图管线（与视频共用单窗口线程锁与集群项目锁，互不抢占页面） |
| `flow_adapter/config.py` / `jobs.py` | **升级** | 新增 `node_id`、`cluster_database_url`、`cluster_secret` 配置字段与 `pre_submit_unbilled` 标记 |
| `flow_adapter/app.py` | **升级** | 新增全套视频兼容路由、`/remix`、全套同步/异步生图路由、`/v1/models` 以及供云端穿透调用的 `/internal/*` 接口 |
| `flow_hub/*` | **新增** | 云端统一调度与 24h 视频/图片缓存中心（部署在云服务器，本地节点无需运行 `flow_hub`） |
| `scripts/configure_cluster_accounts.py` | **新增** | Mac / Windows 通用的一键绑定本地 ixBrowser 窗口并同步账号至云端 Sub2API 脚本 |
| `deployment/windows_cluster/*` | **新增** | Windows 原有工程一键平滑升级脚本 `upgrade-existing-windows.ps1` 与全新接入脚本 `join-cluster-windows.ps1` |

---

## 三、Windows 端改造与并入集群实操步骤

### 前置检查
1. Windows 与 Mac（局域网 IP `192.168.1.6`）处于同一局域网，Windows 可访问 `192.168.1.6:5432`（Mac 上的共享 PostgreSQL 已放通局域网网段）。
2. Windows 已安装 **Python 3.11+**、全局 **FFmpeg**（`ffmpeg -version` 可用）、**ixBrowser**（已开启本地 API 端口 `127.0.0.1:53200`）。
3. 下载 Windows 版 [`frpc.exe` (v0.72+)](https://github.com/fatedier/frp/releases) 放到项目根目录（例如 `D:\flow-video-adapter\frpc.exe`）。
4. **首次生图/图生视频避坑**：新登录 Google Flow 的 ixBrowser 窗口，请先手动进项目上传任意一张图片并点击一次 `I agree`（消除一次性版权确认弹窗），随后**关闭手动打开的浏览器窗口**，交由 Adapter 本地 API 自动托管。

---

### 方式 A：在已有旧版 Windows 工程上平滑升级（推荐，保留原 `data\adapter.json` 账号）

1. 先停止 Windows 上正在运行的旧版 `flow-video-adapter`（及本地旧 Sub2API，现统一收拢至云端 Sub2API）：
   ```powershell
   cd D:\flow-video-adapter
   powershell -ExecutionPolicy Bypass -File .\deployment\source\stop-adapter.ps1
   ```
2. 将本压缩包解压覆盖代码文件（压缩包内不含 `data/` 目录，**不会覆盖你原有的 `data\adapter.json`**）。
3. 执行一键平滑升级脚本（自动备份原 `adapter.json`、安装 `psycopg`/`paramiko` 依赖、测试 `192.168.1.6:5432` 连通性、写入 `node_id="win"` 与 `data\frpc.toml` `remotePort=28112`、并将现有账号自动加上 `[WIN]` 前缀同步到云端 Sub2API）：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\deployment\windows_cluster\upgrade-existing-windows.ps1 `
     -MacDbHost "192.168.1.6" `
     -DbPassword "<共享数据库密码>" `
     -CloudIp "154.64.246.202" `
     -FrpToken "<FRP_AUTH_TOKEN>" `
     -ClusterSecret "<FLOW_CLUSTER_SECRET>" `
     -CloudSshPort "63238" `
     -CloudSshPassword "<云服务器SSH密码>"
   ```
   *(注：如需顺带新增绑定新的 ixBrowser 窗口，可附加参数 `-AddProfileIds "3,4"`。实际密钥由管理员私信发送。)*

---

### 方式 B：全新目录一键部署接入

若在全新目录部署，解压后直接执行：
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\deployment\windows_cluster\join-cluster-windows.ps1 `
  -MacDbHost "192.168.1.6" `
  -DbPassword "<共享数据库密码>" `
  -CloudIp "154.64.246.202" `
  -FrpToken "<FRP_AUTH_TOKEN>" `
  -ClusterSecret "<FLOW_CLUSTER_SECRET>" `
  -ProfileIds "1,2" `
  -CloudSshPort "63238" `
  -CloudSshPassword "<云服务器SSH密码>"
```

---

### 启动 Windows 服务与配置后台常驻

1. **启动本地 Adapter（监听 `127.0.0.1:18110`）**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\deployment\source\start-adapter.ps1
   ```
2. **启动 `frpc` 内网穿透客户端（映射云端 `127.0.0.1:28112 -> Windows 127.0.0.1:18110`）**：
   ```powershell
   .\frpc.exe -c .\data\frpc.toml
   ```
   *(常驻建议：可使用 NSSM 或 Windows 任务计划程序将 `frpc.exe -c D:\flow-video-adapter\data\frpc.toml` 与 `start-adapter.ps1` 设为开机自启。)*
3. **日后在 Windows 新增/变更 ixBrowser 调度账号**：
   只需运行一条命令即可完成本地校验 + 云端 Sub2API 注册同步：
   ```powershell
   .\.venv\Scripts\python.exe scripts\configure_cluster_accounts.py --profiles 5,6
   ```
   同步后登录云端 Sub2API 后台 `https://154.64.246.202` -> **账号管理**，即可看到 `[WIN] Flow 1`、`[MAC] Flow 18` 等全部窗口的实时积分进度条与一键参与调度开关。

---

## 四、下游视频生成多协议兼容规范（第 3 点：Gemini 官方 + OpenAI + `a6api`）

本系统在 **云端 Sub2API (`http://` & `https://154.64.246.202`) -> Flow Cloud Hub -> 本地 Mac/Windows Adapter** 三层均已完成全协议打通，下游或 `a6api` 中转商可直接按任意熟悉的标准接入：

### 1. 支持的视频端点清单
| 协议体系 | 提交任务 | 查询任务状态 | 下载 MP4 视频流（支持 Range 206 + 24h 缓存） |
| :--- | :--- | :--- | :--- |
| **OpenAI 官方 / `a6api` 统一视频接口（推荐）** | `POST /v1/videos`（兼容省略 `/v1`）<br>二创：`POST /v1/videos/{video_id}/remix` | `GET /v1/videos/{task_id}` | `GET /v1/videos/{task_id}/content` |
| **`a6api` 旧版兼容入口（单数 `video`）** | `POST /v1/video/generations` | `GET /v1/video/generations/{task_id}` | `GET /v1/video/generations/{task_id}/content` |
| **Grok / Sub2API 兼容入口（复数 `videos`）** | `POST /v1/videos/generations` | `GET /v1/videos/generations/{task_id}` | `GET /v1/videos/generations/{task_id}/content` |
| **Gemini 官方原生视频接口 (`Veo`)** | `POST /v1beta/models/{model}:predictLongRunning`<br>`POST /v1beta/models/{model}:generateVideos` | `GET /v1beta/operations/{job_id}`<br>`GET /v1beta/models/{model}/operations/{job_id}` | `GET /v1beta/files/{job_id}:download?alt=media` |

### 2. 视频模型名与灵活入参兼容
- **视频模型 ID**：
  - 原生模型：`omni-1.2-flash`（默认，支持 3~15 秒任意整数秒、首尾帧插值、多参考图 R2V）、`omni-flash`（支持 4/6/8/10 秒）。
  - Gemini 视频别名自动映射至 `omni-1.2-flash`：`gemini-omni-1.2-flash`、`gemini-omni-1.1-flash`、`veo-3.1-fast-generate-preview`、`veo-3.1-generate-preview`、`veo-3.0-fast-generate-001`、`veo-3.0-generate-001`（`veo-2.0-generate-001` 映射至 `omni-flash`）。
- **请求编码格式**：同时支持 `application/json` 与 `multipart/form-data`（可直接上传图片文件字段 `image` / `input_reference` / `first_frame_image` / `last_frame_image`）。
- **参数自动归一**：
  - 时长：支持 `seconds` / `duration` / `durationSeconds` / `metadata.duration`，接受整数（`5`）、小数（向上取整）或带单位字符串（`"5s"`、`"5秒"`）。传 `-1` / `"auto"` 按 `a6api` 规范返回 `400 video_duration_auto_unsupported`。
  - 尺寸与比例：支持 `size`（`"1280x720"` -> `16:9 + 720p`、`"720x1280"` -> `9:16 + 720p`、`"640x360"` / `"360x640"` -> `360p`）、`aspect_ratio` / `aspectRatio`（`16:9` / `9:16` / `landscape` / `portrait`）、`resolution`（`720p` / `360p`）。
  - 图生视频字段：全兼容 `image`、`input_image`、`input_reference`、`first_frame_image`、`firstFrame`、`last_frame_image`、`lastFrame`、`images`、`reference_images`（支持 HTTP(S) URL、`data:image/...;base64,...`、Gemini `inlineData`/`bytesBase64Encoded`）。

### 3. `a6api` / OpenAI 标准响应示例（`/v1/videos`）
```json
{
  "id": "flow-win-9b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e",
  "task_id": "flow-win-9b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e",
  "request_id": "flow-win-9b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e",
  "object": "video",
  "model": "omni-1.2-flash",
  "status": "completed",
  "progress": 100,
  "seconds": "5",
  "duration": 5,
  "size": "1280x720",
  "aspect_ratio": "16:9",
  "created_at": 1764547200,
  "completed_at": 1764547268,
  "expires_at": 1764633668,
  "url": "https://154.64.246.202/v1/videos/flow-win-9b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e/content",
  "video_url": "https://154.64.246.202/v1/videos/flow-win-9b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e/content",
  "video": {
    "url": "https://154.64.246.202/v1/videos/flow-win-9b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e/content",
    "duration": 5
  }
}
```
- 在 `/v1/videos*` 与 `/v1/video/generations*` 上，`status` 严格遵循 OpenAI / `a6api` 枚举：`queued` -> `in_progress` -> `completed` | `failed`。
- `GET /v1/models` 返回每个模型的 `supported_endpoint_types`（视频含 `"openai-video"`，图片含 `"image-generation"`），方便 `a6api` 渠道自动同步模型能力。

---

## 五、新增 Flow 图片生成功能规范（第 4 点：对齐 Gemini 官方模型名称）

### 1. Flow 网页端 4 款模型与 Gemini API 官方模型名称对照表

| Flow 网页端展示名称 | 标准 Gemini API 官方模型名称（主 ID） | 兼容别名（均自动识别） | 模型定位与比例能力 |
| :--- | :--- | :--- | :--- |
| **`🍌 Nano Banana 3`** | **`gemini-nano-banana-3`** | `gemini-nano-banana-3-preview`, `nano-banana-3`, `nanobanana-3`, `nano3` | 最新旗舰推理级生图与精修模型（最高支持 14 张参考图与 2K 原生画质）；**支持全部 14 种比例（含 `4:1`、`1:4`、`8:1`、`1:8`）** |
| **`🍌 Nano Banana 2.1`** | **`gemini-nano-banana-2.1`** *(默认)* | `gemini-3.1-flash-image`, `gemini-3.1-flash-image-preview`, `gemini-2.5-flash-image`, `nano-banana-2.1`, `nano-banana-2`, `nano2` | 主力均衡生图与修图模型；**支持全部 14 种比例（含 `4:1`、`1:4`、`8:1`、`1:8`）** |
| **`🍌 Nano Banana 2 Lite`** | **`gemini-3.1-flash-lite-image`** | `gemini-3.1-flash-lite-image-preview`, `nano-banana-2-lite`, `nano2-lite` | 极速低延迟生成；支持 10 种常规比例 |
| **`🍌 Nano Banana Pro`** | **`gemini-3-pro-image`** | `gemini-3-pro-image-preview`, `nano-banana-pro`, `nano-pro` | 兼容保留模型；支持 10 种常规比例（若当前 Google 账号菜单已将 Pro 升级替换为 Nano Banana 3，适配器自动平滑回退至 `Nano Banana 3`） |

- **支持的画幅比例**：
  - 全部模型通用（10 种）：`1:1`、`16:9`、`9:16`、`4:3`、`3:4`、`3:2`、`2:3`、`5:4`、`4:5`、`21:9`
  - `gemini-nano-banana-3` 与 `gemini-nano-banana-2.1` 额外支持（4 种）：`4:1`、`1:4`、`8:1`、`1:8`
- **参考图张数上限（前置校验，超限返回 HTTP 400）**：
  - `gemini-nano-banana-3`：最多 **14 张**；`gemini-nano-banana-2.1` / `gemini-3-pro-image`：最多 **10 张**；`gemini-3.1-flash-lite-image`：最多 **3 张**。
- **`gemini-nano-banana-3` 专属画质与思考档位（可选）**：
  - **画质分辨率**：`image_size` / `generationConfig.imageConfig.imageSize` 支持 `"1K"` 与 `"2K"`（两者拥有独立的每日生图配额池）。
  - **思考深度**：`thinking_level` / `generationConfig.thinkingConfig.thinkingLevel` 支持 `"low"`、`"medium"`、`"high"`。
- **单次出图数量**：`n` / `candidateCount` 支持 `1 ~ 4` 张。
- **云端 24h 图片缓存**：生成的图片自动缓存在云端 SSD 24 小时，通过 `https://154.64.246.202/v1/images/files/<image_id>` 毫秒级直出。

### 2. 四种生图调用协议示例

#### 方式 1：Gemini 官方原生接口 (`POST /v1beta/models/{model}:generateContent`)
```bash
curl -X POST "https://154.64.246.202/v1beta/models/gemini-3-pro-image:generateContent" \
  -H "x-goog-api-key: YOUR_SUB2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "contents": [{"role": "user", "parts": [{"text": "极简主义玻璃香水瓶产品摄影，柔和晨光"}]}],
    "generationConfig": {
      "responseModalities": ["IMAGE"],
      "imageConfig": {"aspectRatio": "3:4"}
    }
  }'
```

#### 方式 2：OpenAI / `a6api` 同步文生图与图生图 (`POST /v1/images/generations` & `/v1/images/edits`)
```bash
curl -X POST "https://154.64.246.202/v1/images/generations" \
  -H "Authorization: Bearer YOUR_SUB2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-nano-banana-2.1",
    "prompt": "赛博朋克雨夜霓虹街道全景插画",
    "aspect_ratio": "21:9",
    "n": 1,
    "response_format": "url"
  }'
```
*(若需 Base64 返回，传 `"response_format": "b64_json"`；图生图/修图调用 `POST /v1/images/edits`，支持 JSON `images` 数组或 `multipart/form-data` 上传 `image` 文件。)*

#### 方式 3：`a6api` 异步生图任务 (`POST /v1/images/generations/async` -> `GET /v1/images/tasks/{task_id}`)
```bash
# 1. 提交异步生图（立即返回 HTTP 202 与 task_id）
curl -X POST "https://154.64.246.202/v1/images/generations/async" \
  -H "Authorization: Bearer YOUR_SUB2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "gemini-3.1-flash-lite-image", "prompt": "水彩风格的森林小鹿", "aspect_ratio": "1:1"}'

# 2. 轮询异步结果（status: processing -> completed，返回 image_url 与 result.data[]）
curl "https://154.64.246.202/v1/images/tasks/imgtask_xxxxxxxx" \
  -H "Authorization: Bearer YOUR_SUB2API_KEY"
```

#### 方式 4：OpenAI Chat 对话生图 (`POST /v1/chat/completions`，兼容 `google.image_config`)
```bash
curl -X POST "https://154.64.246.202/v1/chat/completions" \
  -H "Authorization: Bearer YOUR_SUB2API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gemini-nano-banana-2.1",
    "messages": [{"role": "user", "content": "画一幅雪山日出油画"}],
    "google": {"image_config": {"aspect_ratio": "16:9"}}
  }'
```

---

## 六、Windows 节点接入后联调自检步骤

Windows 启动 `start-adapter.ps1` 和 `frpc.exe -c data\frpc.toml` 后，按以下顺序自检：

1. **本机健康与图片模型检查**：
   ```powershell
   curl.exe http://127.0.0.1:18110/health
   curl.exe http://127.0.0.1:18110/ready/session
   ```
   确认返回 `"node_id": "win"`、`"browser_engine": "patchright"`、`"cluster_db": true`、`"status": "ready"`，且 `image_models` 包含三款 Gemini 官方图片模型。

2. **公网 HTTPS 全链路视频与缓存联调验证**：
   ```powershell
   .\.venv\Scripts\python.exe scripts\e2e_cluster_smoke.py `
     --base-url "https://154.64.246.202" `
     --api-key "<Sub2API客户端Key>" `
     --duration 4 `
     --output ".\data\win_e2e_test.mp4"
   ```
   可在 Sub2API 后台临时关闭 `[MAC]` 账号开关、仅保留 `[WIN]` 账号开启，验证返回的 `job_id` 前缀为 **`flow-win-...`**，且轮询与二次 `Range 206` 下载全绿通过！
