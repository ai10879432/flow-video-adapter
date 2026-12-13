# Google Flow 视频生成网关 —— 技术方案说明

本文档系统梳理本项目的整体架构、核心技术选型、模块职责边界及生产级稳定性设计，供异地部署、二次开发与技术交接使用。

---

## 一、项目定位与核心设计思想

本项目是一套面向 **Google Flow（`flow.google.com`）** 的生产级异步视频生成网关（`flow_adapter`）。它将网页端交互的 Google Flow 视频生成能力（文生视频、首尾帧插值、多参考图一致性生成）封装为标准化的 **OpenAI 风格异步视频 API** 与 **Google Gemini 官方 `v1beta` 视频生成 API**。

### 为什么采用“指纹浏览器 + CDP 旁路观察”而非纯协议逆向？

Google Flow 前端运行在 `flow.google.com`（Angular Material + ProseMirror），底层通过 Google 私有 `batchexecute` RPC（如提交 `YhhmEf` / `eb1hJf` / `MZZa6b` / `nprQif`、轮询 `jwpduf`、拉取结果 `as29s`、上传素材 `maseQ`）通信，并在点击生成瞬间由页面原生环境签发高强度 reCAPTCHA Enterprise 与会话指纹令牌。若脱离真实浏览器直接用脚本伪造 POST 请求，极易触发 Google `We noticed some unusual activity` 风控拦截或封禁账号。

因此本项目采用**真实浏览器环境驱动 + 网络帧只读观察**方案：
1. **环境隔离**：每个 Google 账号运行在独立的 **IXBrowser** 指纹浏览器窗口与独立代理链路中，Cookie、WebGL/Canvas 指纹与网络出口完全隔离。
2. **原生提交**：通过 Playwright / Patchright 的 **CDP（Chrome DevTools Protocol）** 连接已打开的 IXBrowser 窗口，以拟人化轨迹操作编辑器，由 Flow 网页自身的 JavaScript 组装请求、生成 reCAPTCHA 令牌并发送。
3. **旁路解析**：Adapter 在浏览器侧只监听并解析 Flow 自身的 RPC 响应帧与媒体状态，**绝不在网络超时后盲目重放点击**，从根源上杜绝二次扣费。

---

## 二、系统部署拓扑（支持双模式）

本源码包原生支持**轻量直连模式**与**Sub2API 多租户网关模式**，部署者可按需选择：

### 模式 A：轻量直连模式（推荐快速落地 / 内部业务系统直连）

无需安装 PostgreSQL、Redis 与 Go 网关，仅需 `Python + IXBrowser + FFmpeg`，由 `Flow Adapter` 直接对外提供统一鉴权、多账号负载均衡与视频接口：

```text
业务客户端 (OpenAI /v1/videos 或 Gemini /v1beta SDK)
        │  (携带 universal_keys / FLOW_ADAPTER_API_KEY)
        ▼
Flow Adapter (:18110, Python Flask + Waitress)
  ├─ 请求协议归一化 & 图像解码 (gemini_video.py)
  ├─ 多浏览器队列调度 / 限速暖机 / 风控自动换号 (worker.py / pacing.py / recovery.py)
  ├─ 同项目 SHA-256 素材免重复上传缓存 (asset_cache.py)
  ├─ gflow-cli 0.97.0 + 热补丁兼容层 (gflow_compat.py / page_guard.py / humanize.py)
  ├─ 双通道自适应下载 & 断点恢复 (download_recovery.py)
  └─ 可见四角星水印检测与 yuv420p 无损还原 (watermark_remover.py + FFmpeg)
        │  (Playwright / Patchright over CDP)
        ▼
IXBrowser 本地 API (:53200) ──► 多个独立指纹浏览器窗口 ──► https://flow.google.com
```

### 模式 B：Sub2API 多租户计费网关模式（面向多用户分发 / 额度计费后台）

在 `Flow Adapter` 前置公开开源项目 **Sub2API**（配合本项目提供的 20 KB Flow 媒体路由补丁 `patches/sub2api-v0.1.185-flow.patch`），实现多租户 API Key 分发、分组权限管理、并发配额控制与后台可视化调度开关：

```text
多租户客户端 ──► Sub2API (:18080, Go + Vue + PostgreSQL + Redis)
                      │  (按账号映射内部 Token 转发 + 任务归属持久化绑定)
                      ▼
               Flow Adapter (:18110) ──► IXBrowser (:53200) ──► Google Flow
```

---

## 三、技术栈清单与边界说明

| 类别 | 组件名称 | 版本要求 | 获取方式 | 在系统中的职责 |
| :--- | :--- | :--- | :--- | :--- |
| **自有核心源码** | `flow_adapter` | 本仓库内置 | 随源码包提供 | 异步 HTTP 服务、多号调度、防风控容错、缓存、下载恢复、无损去水印 |
| **自有辅助工具** | `flow_cli` / `deployment` / `patches` | 本仓库内置 | 随源码包提供 | 命令行入口、跨机器环境初始化脚本、Sub2API 差异补丁 |
| **Python 运行时** | CPython (Windows x64) | `3.11 ~ 3.14` | 用户自行安装 | 运行 `flow_adapter` 与自动化驱动 |
| **Flow 驱动库** | `gflow-cli` | **严格锁定 `0.97.0`** | `pip` 自动安装 | 提供 `flow.google.com` 基础 DOM 与 `batchexecute` 帧解析；上层由 `gflow_compat.py` 注入增强补丁 |
| **CDP 自动化** | `playwright` / `patchright` | `>=1.50` | `pip` 自动安装 | 通过 CDP 附着到 IXBrowser 窗口（无需下载内置 Chromium） |
| **指纹浏览器** | IXBrowser | 最新稳定版 | 官网自行下载 | 多账号环境指纹与代理隔离，暴露本地 API（默认 `:53200`） |
| **音视频处理** | FFmpeg (`ffmpeg` / `ffprobe`) | `5.x ~ 7.x` | 官网/winget 下载 | 配合 `watermark_remover.py` 完成可见星标水印检测与原生像素还原 |
| **可选网关** | Sub2API (`Wei-Shaw/sub2api`) | 基于 `v0.1.185` | GitHub 自行下载 | 多租户 API Key 鉴权、用量统计与网页端调度开关（需应用 `patches/` 补丁） |
| **可选存储** | PostgreSQL + Redis | PG 15+ / Redis 6+ | 官网/Docker 下载 | 仅在启用 Sub2API 模式时作为 Sub2API 的后端存储（Adapter 自身使用本地原子 JSON） |

---

## 四、核心模块与关键技术方案详解

### 1. 双协议视频接口与三种生成模式（`flow_adapter/gemini_video.py`、`app.py`）

- **对外双协议原生支持**：
  1. **OpenAI 兼容视频路由**：`POST /v1/videos`（及 `/v1/videos/generations`）、`GET /v1/videos/{id}`、`GET /v1/videos/{id}/content`（支持 HTTP Range `206 Partial Content` 分片流式播放）。
  2. **Google Gemini 官方 `v1beta` 路由**：`POST /v1beta/models/{model}:predictLongRunning`（兼容 `:generateVideos`）、`GET /v1beta/models/{model}/operations/{id}`、`GET /v1beta/files/{id}:download`，可直接对接官方 `google-genai` SDK（支持 `x-goog-api-key`、`?key=` 与 `Authorization: Bearer`）。
- **三种生成模式自动识别与前置强校验**：
  - **文生视频（`Mode.T2V`，RPC `YhhmEf`）**：仅传文本 `prompt`。
  - **首尾帧模式（`Mode.I2V` / Frames，Flow 图标 `crop_free`）**：传入首帧 `image`（必填）与可选尾帧 `lastFrame`。单首帧走 `eb1hJf`；首尾帧插值走 `nprQif`（自动对无 URL 参数的裸 `batchexecute` 请求做 `f.req` 包体 RPC 解析）。对 `omni-1.2-flash` + `lastFrame` 强制执行 `3..10s` 前置校验（规避超过 10s 时 Flow 静默丢弃尾帧的问题）。
  - **多参考图模式（`Mode.R2V` / Ingredients，RPC `MZZa6b`）**：传入 `referenceImages`（最多 7 张，支持 Base64、Data URL、`inlineData`、远程 HTTPS URI 等多种输入形态），通过 `@` 引用精确挂载。
  - 混用互斥参数或缺失必填图时直接在 HTTP 入口返回 `400`，不触碰浏览器、不消耗额度。
- **模型默认策略与退役自动兜底**：
  - 默认模型为 `omni-1.2-flash`（支持 `3..15s` 整数秒原生滑块 `flow-duration-slider`、画幅 `16:9`/`9:16`、分辨率 `360p`/`720p`）。
  - 保留旧版 `omni-flash` 别名受理；当某账号前端下拉菜单已下架 Omni 1.1 Flash 时，`gflow_compat.py` 自动捕获 `ConfigurationError` 并无缝降级切换至 `omni-1.2-flash` 继续执行。

### 2. `gflow-cli 0.97.0` 运行时热补丁体系（`flow_adapter/gflow_compat.py`）

为在不破坏第三方包目录的前提下适配真实多语言生产环境，`gflow_compat.install()` 在进程启动时注入以下关键能力：
- **主世界 `window.fetch` 响应体兜底捕获（`_CAPTURE_RPC_FETCH_JS`）**：当 Chromium CDP 因流式回收偶发丢失 `maseQ`（上传）、`YhhmEf/eb1hJf/MZZa6b/nprQif`（提交）或 `jwpduf/as29s`（状态）响应体时，自动从页面主世界环形缓冲区回读真实报文，彻底消除“已扣费生成但因丢包误判超时”的顽疾。
- **同项目 SHA-256 素材免重复上传缓存（`flow_adapter/asset_cache.py`）**：
  - 启用 `reuse_project=True` 时，按 `(profile_id, project_id, image_sha256) -> (media_id, display_name)` 持久化在 `data/asset-cache.json`。
  - 连续分镜任务复用相同角色设定图或公共首帧时直接跳过上传，每张图节省 `5–15s`；若网页端素材被删导致检索未命中，自动驱逐失效缓存并重传。
- **8 位短后缀极速检索（`_picker_search_query`）**：上传文件名含 8 位随机十六进制后缀，在 `@` 引用框与首尾帧搜索框中仅键入末尾 8 字符即可唯一命中，输入耗时缩短约 80%。
- **多语言单选框适配与 `status=4` 真实错误提取**：支持中/英/越/德/西/法/日/韩等界面的时长与数量（`x1` / `1-mal` / `1 vez` / `1 lần`）识别；从 `rec[5][8]` 提取服务端 `[code, text]` 详细报错信息；将 `status=3` 后的无效直链等待窗口由 `20s` 压缩至 `2.0s`（每单立省 `18s`）。

### 3. 外来弹窗守卫、响应式双布局归一与拟人化输入（`page_guard.py`、`humanize.py`）

- **安全分级弹窗清理（`page_guard.dismiss_popups`）**：在编辑器就绪、打开设置、输入提示词前、点击提交前四个检查点自动扫描外来模态框，按 `关闭(X)/取消 -> 无害确认(Get started/Got it/知道了) -> Escape -> 背景遮罩` 顺序关闭；**绝不自动点击涉及版权声明（`I agree`/`Accept`）、扣费升级或删除数据的按钮**。
- **新旧版 Flow 双布局自动归一（`page_guard.prefer_classic_composer`）**：宽屏窗口默认展开右侧 `flow-agent-panel` 隐藏经典设置按钮；守卫自动点击侧栏关闭图标（兼容 `2026-11-20` 新版 `right_panel_close` 并排除输入框内参考图标签的 `close` 按钮），等待 `flow-agent-mode-switch` / `agent-mode-chip` 渲染后将其关闭，统一回到功能最全的经典输入栏。
- **拟人操作（`humanize.py`）**：鼠标沿三次贝塞尔曲线加随机微抖动移动，按键带随机驻留时长，长提示词按语义分段输入并执行 ProseMirror 纯文本回读比对，不一致时自动修正，确保提示词一字不差。

### 4. 多账号并发调度、平滑限速与“零重复扣费”容错（`worker.py`、`pacing.py`、`recovery.py`）

- **单号互斥与全局最优派单**：同一 `profile_id` 严格串行锁，不同浏览器完全并发；`best_account` 综合评估当前运行锁、冷却剩余秒数、排队长度与小时/日配额窗口，平局按 LRU（最久未使用）轮转；排队等待锁期间每 `5s` 探测一次，若其他健康浏览器可提前 `>=25s` 接单（且当前等待 `>=45s`），自动无感迁移排队任务。
- **反风控节流与新号暖机**：同号两单间随机冷却 `180–300s`；单号默认上限 `6 单/小时`、`60 单/天`；新接入账号自动执行暖机期（满 2 天且成功 5 单前限制 `2 单/小时`）。
- **提交前换号 vs 提交后冻结（铁律）**：
  - **提交前（确认 0 扣费）**：遇到 `unusual_activity`、代理网络异常 `network_error`（冷却 300s）、素材上传失败 `upload_error`、UI 选器漂移/发送前路由拦截 `ui_drift`（冷却 60s）、积分不足 `<15`（停用该号调度），或者提交等待 120s 后经 `_composer_retains_unsent_prompt` 证实输入框仍保留未发出的完整提示词草稿（代理断流未送达），系统自动清空草稿并向另一台健康浏览器**单次重分配（上限 1 次）**。
  - **提交后或状态不明**：一旦提交点击已发出且输入框已清空（即使未收到响应包），**绝不重提**，立即将该异常浏览器本地隔离，防止后续任务继续踩坑或造成双倍扣费。
  - **阶梯风控冷却**：触发 `unusual_activity` 后按 `2h -> 6h -> 24h` 阶梯冷却，连续拒绝达阈值转入人工复核，并严格保留管理员手工关闭开关的所有权，绝不越权开启人工停用的账号。

### 5. 双通道自适应下载与原生 `yuv420p` 无损去水印（`download_recovery.py`、`watermark_remover.py`）

- **双通道自适应下载**：
  1. **通道一（`signed_url`，优先，预算 60s）**：在独立临时标签页调用 `migrated_recover.read_clip` 打开 `/project/<id>/edit/<media_id>` 实时捕获 `as29s` 新鲜签名 CDN 直链拉流（关闭临时页不影响常驻主项目编辑页，平均约 `10s` 完成下载）。
  2. **通道二（`original_ui`，兜底，预算 90s）**：若直链超时或被拦截，自动回退主页面点击原片下载按钮或 `more_vert -> Download media -> Original size` 菜单。
  3. **原子校验与断点恢复**：所有落盘视频强制校验 `ftyp` / `moov` / `mdat` MP4 原子边界；若生成已成功（`generation_completed=true`）但两条下载路径均因网络抖动失败，任务转入 `download_pending` 由后台恢复线程按退避间隔（60s / 180s）自动重拉已有成片，**绝不重新扣费生成**。
- **可见星标水印自动检测与数学逆还原（`watermark_remover.py`）**：
  - 部分受限地区账号生成的视频右下角会被叠加半透明白色四角星（`✦`），而非受限地区账号则直出纯净原片。
  - 发布阶段先对右下角候选框做多帧亮度加权梯度归一化互相关（Gradient NCC，阈值 `0.55`）：无水印原片（NCC `~0.23`）直接原样拷贝透传，0 画质损耗；检出水印（NCC `>0.93`）时，直接在原生 BT.709 `yuv420p` 空间按预标定 D4 对称 Alpha 查表对星标像素执行反向 Alpha 数学还原，配合 2px 边缘 DCT 振铃抑制，音频轨 `-c:a copy` 无损直拷，约 `0.9s` 完成处理。

### 6. Sub2API 适配补丁原理说明（`patches/sub2api-v0.1.185-flow.patch`）

公开版 [Wei-Shaw/sub2api](https://github.com/Wei-Shaw/sub2api) 原生仅将 `/v1/videos/*` 路由开放给 `grok` 平台账号，且当某个上游账号被关闭调度开关后，客户端轮询该账号名下已创建的视频任务会因选不到该账号而误返 `404`。本仓库附带的 `patches/sub2api-v0.1.185-flow.patch`（仅修改 8 个 Go 文件，约 20 KB）完成了两项核心增强：
1. 允许 `gemini` 平台的 `apikey` + 自定义 `base_url` 账号（即指向本地 `Flow Adapter :18110`）接入 `/v1/videos/generations`、`/v1/videos/{id}` 与 `/v1/videos/{id}/content` 异步视频流水线。
2. 将 Redis 中的**视频任务所有权绑定（`video-task:` 前缀，长生命周期）**与**普通调度粘性会话**彻底分离，并在状态查询/内容下载阶段直接按归属 ID 加载原上游账号（跳过新任务调度准入过滤），确保即使某浏览器中途因积分耗尽或冷却退出新任务调度，历史在途任务依然可被客户端完整轮询和下载。

---

## 五、源码目录结构导览

```text
flow-video-adapter/
├── ARCHITECTURE-TECH-CN.md        # 本技术方案说明文档
├── DEPLOY-FROM-SCRATCH-CN.md      # 跨电脑从零部署实操手册（推荐先读）
├── PROJECT-AI-CN.md               # 模块细节与维护规范参考
├── requirements.txt               # Python 依赖声明（锁定 gflow-cli==0.97.0）
├── requirements-windows-lock.txt  # 已验证的 Windows x64 完整精确锁版本参考
├── pyproject.toml                 # Python 包元数据与入口定义
├── flow_adapter/                  # 核心异步视频网关源码
│   ├── app.py                     # HTTP 路由（OpenAI /v1/videos + Gemini /v1beta）
│   ├── gemini_video.py            # 请求归一化、Frames/Ingredients 模式裁决与响应封装
│   ├── worker.py                  # 多浏览器调度器、并发锁、限速与容错换号核心
│   ├── gflow_compat.py            # gflow-cli 0.97.0 热补丁、主世界 fetch 兜底与短后缀检索
│   ├── asset_cache.py             # 同项目参考图/首尾帧 SHA-256 免重复上传缓存
│   ├── page_guard.py              # 外来弹窗分级清理与 Agent/经典输入栏双布局归一
│   ├── humanize.py                # 贝塞尔鼠标曲线与拟人分段键入校验
│   ├── download_recovery.py       # 独立页签名直链优先 + UI 原片回退 + MP4 校验与恢复
│   ├── watermark_remover.py       # 右下角可见星标水印 NCC 检测与 yuv420p 反向 Alpha 还原
│   ├── pacing.py / cooldown.py    # 滑动窗口限速、新号暖机与任务间随机冷却
│   ├── recovery.py / quota.py     # 风控阶梯冷却状态机与低频页面积分探测
│   ├── ixbrowser.py               # IXBrowser 本地 API 客户端 (:53200)
│   └── sub2api.py                 # 可选 Sub2API 后台调度开关与额度同步客户端
├── deployment/
│   ├── source/                    # 【纯源码部署入口】虚拟环境创建、独立模式/Sub2API 模式绑定与启动脚本
│   └── windows/                   # 离线集成栈辅助脚本参考
├── patches/
│   └── sub2api-v0.1.185-flow.patch # 针对公开项目 Wei-Shaw/sub2api v0.1.185 的 Flow 视频网关补丁
├── scripts/                       # 诊断、额度探测、灰度检查与源码打包工具
└── tests/                         # 270+ 项隔离回归单元测试（pytest）
```
