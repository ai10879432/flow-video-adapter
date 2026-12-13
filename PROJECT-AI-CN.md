# 项目说明与 AI 接手指南

版本日期：2026-11-19。运行部署先读 DEPLOYMENT-AI-CN.md。本说明描述打包时源码，不包含原机器业务账号或登录数据。所有相对路径以解压根目录为基准。

## 项目的实际职责

名称沿用 flow-image-cli，但当前部署的核心是 Google Flow 视频生成 Adapter：对外由定制 Sub2API 提供客户端鉴权、账号/分组管理与视频 API；Adapter 管理异步任务和多浏览器调度；gflow-cli 经 Playwright/CDP 操作 IXBrowser 内的 Flow 网页。不要只看 README.md 的早期图片 CLI 使用说明来判断当前生产入口。

```text
客户端 → Sub2API :18080 → Flow Adapter :18110
                              ↓
                         gflow-cli / Playwright CDP
                              ↓
                       IXBrowser API :53200
                              ↓
                   独立浏览器配置 → Google Flow 网页
```

Sub2API 使用 PostgreSQL 和 Redis。Adapter 的任务、额度缓存、冷却等主要是本地 JSON/JSONL，不是把任务直接写到 Sub2API PostgreSQL。Flow 页面负责真实提交；API/状态与媒体响应被观察解析，不能因监听超时而盲目重复提交。

## 代码入口

| 路径 | 职责 |
|---|---|
| flow_adapter/app.py | Flask API，模块启动时使用 Waitress；鉴权、提交、状态、内容、额度、就绪及 Gemini `v1beta` 路由 |
| flow_adapter/gemini_video.py | Gemini 官方视频 API / SDK 请求归一化、首尾帧（Frames）与参考图（Ingredients）模式裁决、多格式图像解码与 Operation 响应封装 |
| flow_adapter/worker.py | 浏览器互斥、排队/分配、项目准备、生成与错误处理（T2V / R2V / I2V）、分步耗时埋点、下载恢复、后台同步 |
| flow_adapter/asset_cache.py | 按 `(profile_id, project_id, sha256)` 缓存已上传素材（`data/asset-cache.json`），支持同项目公共设定图免重复上传及自动失效重建 |
| flow_adapter/config.py | Account / Config 和 data/adapter.json 加载 |
| flow_adapter/jobs.py | 任务模型、持久化、公开状态、排队任务转移 |
| flow_adapter/ixbrowser.py | 本地 API，取得 profile_id 对应 CDP 地址，打开/关闭浏览器 |
| flow_adapter/gflow_compat.py | 已安装 gflow-cli 的运行期兼容补丁：上传、选图、设置、错误观察、下载 |
| flow_adapter/download_recovery.py | 已完成媒体下载、多路径适配、原始尺寸菜单、MP4 完整性检查 |
| flow_adapter/watermark_remover.py | Flow 可见四角星水印梯度 NCC 检测与原生 yuv420p 反向 Alpha 无损去水印（支持 CLI） |
| flow_adapter/quota.py | Flow 额度探测、页面余额解析、额度缓存；最低生成额度 15 |
| flow_adapter/recovery.py | unusual activity 冷却状态、调度控制所有权、诊断事件 |
| flow_adapter/cooldown.py | 同浏览器任务间的随机间隔 |
| flow_adapter/policy_errors.py | 内容政策和 unusual activity 英文/中文识别 |
| flow_adapter/sub2api.py | 后台账号开关、额度及必要数据库支持 |
| flow_adapter/extension_backend.py / flow-token-updater | 保留的扩展模式；当前默认 gflow-cli，不要默认启用扩展 |
| flow_cli / interactive_generate.py | 原项目 CLI 与交互入口，区别于 Adapter 服务 |
| deployment/windows | 新电脑初始化、依赖检查、栈启动停止、账号配置 |
| scripts/build_windows_bundle.py / archive_windows_bundle.py | 可移植打包和 ZIP 校验 |
| tests | 隔离回归测试，不能指向生产数据 |
| runtime/Lib/site-packages/gflow_cli | 包内第三方 gflow-cli 源码和实现，不是另一个根目录仓库 |

开发者版同时附 Sub2API 定制二进制与 sources/sub2api 完整前后端源码、锁文件、迁移、测试及现有许可证；构建入口和验证见 DEVELOPER-AI-CN.md。IXBrowser 不附带程序或源码。

## 配置与身份映射

单个 Adapter 账号示意（全为占位符）：

```json
{
  "profile_id": 123456,
  "name": "Flow 123456",
  "token": "GENERATE_A_NEW_PRIVATE_TOKEN",
  "sub2api_account_id": 1,
  "project_id": "FLOW_PROJECT_UUID_FROM_THIS_BROWSER",
  "quota_total": 1050,
  "schedulable": true,
  "backend": "gflow-cli"
}
```

profile_id 是 IXBrowser ID，sub2api_account_id 是后台 ID，二者不同；project_id 只属于该账号可访问的 Flow 项目。不要套用示例值。内部 token 由 Sub2API 上游账号 credentials.api_key 使用；客户端 Key 另行创建。

Sub2API 上游账号 base_url 指向 Adapter，例如 http://127.0.0.1:18110，映射 flow-omni / omni-flash 到 omni-flash，映射 flow-omni-1.2 / omni-1.2 / omni-1.2-flash 到 omni-1.2-flash。后台 schedulable 为调度开关的权威来源，Adapter 另检查冷却、阻断与余额；只改本地 schedulable 不等于远程开关已开启。

环境文件默认优先 FLOW_SUB2API_ENV，其次包内 data/sub2api.env，再考虑开发目录的相邻 sub2api/app.env。新电脑使用本包生成的环境文件，不要保留旧机器绝对路径。

## API 与任务状态

| Adapter 路由 | 用途 |
|---|---|
| GET /health | 进程基本健康 |
| GET /ready | 同步后台开关并检查启用账号的 API/CDP；会调用 IXBrowser open |
| GET /ready/session | 基于 flow.google.com 检查启用账号登录态（复用已有标签页，不干扰正在登录的 accounts.google.com 页面） |
| POST /v1/videos 或 /v1/videos/generations | 异步提交（兼容 Gemini 官方 `instances`+`parameters` / `config` 及原有扁平格式），202 返回原始 request_id / id |
| GET /v1/videos/{id} | 查询原任务，客户端不能因账户停调度而失去读取权限 |
| GET /v1/videos/{id}/content | 已交付视频，支持 Range / HTTP 206 |
| POST /v1beta/models/{model}:predictLongRunning | Gemini 官方原生视频提交路由（同时兼容 `:generateVideos`，支持 `x-goog-api-key`、`?key=` 与 `Bearer`） |
| GET /v1beta/models/{model}/operations/{id} | Gemini 官方长任务轮询（亦支持 `GET /v1beta/operations/{id}`），完成后返回 `generateVideoResponse.generatedSamples[0].video.uri` |
| GET /v1beta/files/{id}:download | Gemini 官方视频文件流式下载（支持 `?alt=media` 与 Range / HTTP 206） |
| GET /v1/flow/quota | 内部账号额度，refresh=1 仍受探测和启用规则约束 |

Adapter 与 Sub2API 对外 API 的职责不同；集成客户端优先接 Sub2API，不要未经检查把两个服务的 Key、任务 ID 或响应格式混用。

内部状态包括 pending、running、generating、done、failed，以及 download_pending、download_recovering、download_failed。下载恢复状态对客户端有映射；看实现不要仅凭名字猜测。generation_completed=true 且有 flow_media_id / flow_project_id 说明应恢复已有媒体。

重要：JobStore 构造/恢复过程会处理遗留活动任务。线上只读审计不要创建另一个生产 JobStore 或调用 create_app()，否则可能改变运行中任务。读取 JSON 或使用在线 API；大于 256 KiB 的旧任务可能内嵌图片，不要为了统计把全部旧文件加载进内存。

## 当前业务规则

- 同一浏览器串行操作；不同浏览器可并发。任务间冷却默认 180–300 秒随机，这与风控冷却不是一回事。
- 明确 unusual activity、提交前网络/代理异常（network_error）或提交前积分不足（quota_exhausted）：仅在严格确认任务尚未提交且未计费（无 submitted_at / flow_media_id、未完成生成、非提交监听超时）时，允许向其他合格账号单次重分配（上限 1 次）；unusual activity 与积分不足会停用原账号调度并迁移未提交排队任务，network_error 会对故障浏览器施加 300 秒本地冷却。已提交或状态不明的任务绝不重提。
- 风控首次冷却 30 分钟；重复拒绝冷却 2 小时。手工关闭后台开关的所有权要保留，不能任意自动打开。相关数据库版本触发器用于区别手工/自动开关更新。
- 剩余额度小于 15 或明确积分不足：停止该浏览器新生成调度，迁移未提交队列；额度探测优先复用已打开的健康 Flow 项目页读取积分面板，默认至少间隔一小时探测，不因排查临时恢复高频检查。
- 政策拒绝与 unusual activity 分开。未成年人、知名人物的明确政策拒绝返回 HTTP 403 和可修改请求所需的标准原因；其他内部错误通常保持通用客户端错误，不能把账号/网络诊断原样暴露。
- 登录/额度检查通过不保证下一次生成没有风控。不要把“人工能生成一次”当作脚本必然安全或把所有 403 归为同一原因。

## 当前下载适配（2026-11-19 更新）

所有浏览器使用同一套逻辑，没有 browser_original_download 开关，也没有按 profile_id 分配下载方法。

1. `download_adaptive` 统一优先走 `signed_url`（已有签名直链预算 30 秒；无直链或 `/asb/` 预览代理时自动剥离预览/封面 URL，在独立临时标签页通过 `gflow 0.97` 的 `migrated_recover.read_clip` 打开 `/project/<id>/edit/<media_id>` 拦截 `as29s` 新鲜签名 CDN 直链拉流，预算 60 秒，不干扰主项目编辑页）。
2. 若 `signed_url` 网络失败、超时或非完整 MP4，自动回退 `original_ui`（`download_browser_original`，预算 90 秒，支持独立 `download` 按钮及 `more_vert → Download media → Original size` 中英文菜单，不选择 GIF、Upscaled 或 Generate）。
3. 后台 `recover_clip` 在进入 `/edit/<media_id>` 后立即捕获 `as29s` 签名直链（12 秒快速窗口），无需强依赖旧版 `video.main-video` 或等待整页按钮水合；未捕获时仍回退重载与原片菜单导出。
4. 下载使用临时文件，验证 `ftyp/moov/mdat` 和 MP4 原子边界，再原子发布。精确项目/媒体页面必须匹配，不能下载到别的任务。
5. 恢复只读取已有媒体，不重新提交生成。两条路径都失败时保留原记录，进入有限下载恢复。原有恢复线程对调度状态的许可条件仍在，不能假定手工停用账号时也会自动下载。

这解决了预览链接不可取但 Flow 原片导出可用的情况；没有扩大第三方下载域名白名单，也没有修改代理/IP。重新部署时应保留这套兼容层，不能直接升级 gflow-cli 后删除补丁。

## 弹窗处理、双布局与拟人操作（2026-11-04 后）

- flow_adapter/page_guard.py：通用弹窗清理。在“编辑器就绪、打开设置面板、输入提示词前、提交前”这些检查点，凡是可见的模态框（mat-dialog / role=dialog / aria-modal）都视为外来弹窗，按“X/取消 → 无害确认按钮(Get started/Got it/知道了…) → Escape → 点遮罩”顺序关闭，并以 WARNING 记录 flow.popup.dismissed / not_dismissed 及文字摘要。永不点击 I agree/Accept/删除/升级/生成等；涉及权利、条款、积分、删除的弹窗只允许 X/取消/Escape。unusual activity 弹窗保留给 worker 判定。
- 双布局：窗口窄时为经典输入框；窗口宽时右侧出现 Agent 侧栏并隐藏经典设置按钮。page_guard 会点侧栏自身的关闭按钮并关掉 Agent 芯片，统一回到经典输入框（支持参考图、分辨率、精确时长）。日志 flow.layout.normalized。经典输入框不可达时仍回退 gflow 的 agent 路径（仅文生视频）。
- flow_adapter/humanize.py：全局让 Playwright 点击沿曲线移动鼠标、落点随机、按键有按住时长；提示词按词/短语分段输入并回读校验，不一致则清空后整段输入，保证提交文本不变。设置环境变量 FLOW_HUMANIZE=0 可关闭。
- 首次上传参考图时 Flow 会弹出一次性“Rights to use this image / I agree”。它代表账号所有者声明拥有素材权利，程序不会代为同意（会点“取消”并让该任务以 upload_error 失败、不扣费）。每个新账号需人工在浏览器上传任意图片并点一次 I agree。

## Omni 1.2 Flash 与 gflow-cli 0.97.0 适配（2026-11-11 后）

- 运行时升级至 `gflow-cli 0.97.0`（保留 `patchright 1.64.4` / `playwright 1.61.0`），在 `flow_adapter/gflow_compat.py` 中默认关闭遥测与自动更新检查（`GFLOW_CLI_TELEMETRY=0`、`GFLOW_CLI_UPDATE_CHECK=0`），并兼容 `0.97.0` 新增的 `ClipSaver` 下载回调签名。
- 新增 `omni-1.2-flash` 模型支持（时长 `3..15` 秒整数，原生 `flow-duration-slider` 控制；兼容别名 `omni-1.2`、`flow-omni-1.2`、`flow-omni-1.2-flash`、`omni_1_2_flash`），同时完整保留 `omni-flash`（时长 `4/6/8/10` 秒，兼容别名 `flow-omni`、`omni`、`flow-omni-flash`）。
- 废弃已返回 `HTTP 410 Gone` 的旧 `labs.google/fx/api/auth/session` 接口：`worker._check_session` 改为直接检查 `flow.google.com` 登录态并复用已打开标签页；若检测到浏览器停留在 `accounts.google.com` 登录流，立即返回未就绪且不新建或操作标签页。
- 轻量积分探测与前置单次容错：`quota.py` 优先读取已打开项目页的积分面板，仅在无可用项目页时才回退临时标签页；提交前未计费的 `unusual_activity`、`network_error`（附带 300 秒本地冷却）与 `quota_exhausted` 支持向健康账号自动单次重分配。
- 素材选择器短后缀快速检索（`gflow_compat._picker_search_query`，`PICKER_SEARCH_SUFFIX_LEN = 8`）：上传素材时 gflow 生成 `<stem>-<8位随机hex><.ext>`（约 56 字符），在 `@` 引用选择器（`_mention_by_name_resilient`）与首尾帧选择器（`_pick_frame_by_name_resilient`）的搜索框中仅输入去扩展名后的末尾 `8` 个字符（即完整 32-bit 随机十六进制标识），列表点击仍按完整文件名精确过滤；若极端同后缀候选未命中则自动回退输入完整文件名。

## 可见水印自动检测与反向 Alpha 还原（2026-11-12 后）

- 强监管地区代理/账号在 Flow 中会被强制锁定开启 `Visible watermarking`（右下角半透明白色四角星 `✦`），而非受限地区账号（如 `Profile 20`）则直出无可见水印原片。
- `flow_adapter/watermark_remover.py` 在任务视频发布阶段（`worker._publish_video`，覆盖常规生成、下载恢复与扩展后端）自动执行：
  1. 先对右下角候选区做多帧亮度加权梯度归一化互相关（Gradient NCC，阈值 `0.55`）：无可见水印的视频（NCC 约 `0.20–0.27`）直接原样透传、不重编码；带水印视频（NCC 约 `0.93–0.998`）自动锁定偶数对齐坐标与尺寸（360p 为 `48x48` 边距 `36`，720p 为 `96x96` 边距 `72`，1080p 为 `144x144` 边距 `108`）。
  2. 直接在原生 `yuv420p` 空间按 BT.709 白电平（`L_Y=235.0`、中性色度 `128.0`）查表做反向 Alpha 数学还原，仅修改星标像素并配合 2px 边缘 DCT 振铃抑制，音频轨 `-c:a copy` 无损拷贝，经 `_validate_mp4` 校验后原子落盘（6s 720p 视频总耗时约 `0.9s`）。
  3. 默认开启（`adapter.json` 的 `remove_watermark: true`），可通过 `FLOW_REMOVE_WATERMARK=0` 临时关闭；亦支持独立 CLI 批量清理历史文件：`runtime\python.exe -m flow_adapter.watermark_remover <文件或目录> [--in-place | --dir]`。

## Frames 首尾帧模式与 Gemini 官方视频接口封装（2026-11-13 后）

- **三种生成模式自动判定与强校验（`flow_adapter/gemini_video.py`）**：
  1. **Frames 首尾帧模式（`Mode.I2V`，Flow 图标 `crop_free`）**：传入 `image`（首帧必填）及可选 `lastFrame`（尾帧可选）。仅传 `image` 走单首帧生成（`eb1hJf`）；同时传 `image` + `lastFrame` 走首尾帧插值（`nprQif`）。若仅传 `lastFrame` 缺 `image`、显式指定 `mode="frames"`/`"i2v"` 缺 `image`、或将 `image`/`lastFrame` 与 `referenceImages` 混用，均在 HTTP 入口直接返回 `400` 拦截，不占用浏览器且不扣费。
  2. **Ingredients 多参考图模式（`Mode.R2V`）**：传入 `referenceImages`（或兼容字段 `reference_images` / `images`，最多 10 张，单张上限 20 MiB）。
  3. **文生视频模式（`Mode.T2V`）**：仅传 `prompt`。
- **模型与时长约束**：
  - `omni-1.2-flash`：单首帧（`image`）与参考图/文生视频支持 `3..15` 秒整数；带尾帧（`image` + `lastFrame`）受 Flow 平台限制自动校验为 `3..10` 秒整数（超过 10 秒 Flow 会静默丢弃尾帧）。
  - `omni-flash`：支持 `4 / 6 / 8 / 10` 秒。
  - 画幅支持 `16:9` 与 `9:16`；分辨率支持 `360p` 与 `720p`。
- **Gemini 官方格式与 Sub2API 透传兼容**：
  - 同时兼容 Gemini REST `predictLongRunning` 结构（`instances[0].{prompt, image, lastFrame, referenceImages}` + `parameters.{aspectRatio, resolution, durationSeconds}`）与 `google-genai` SDK `generate_videos` 扁平/`config` 结构（`prompt`, `image`, `config.{lastFrame/last_frame, referenceImages/reference_images, aspectRatio/aspect_ratio, durationSeconds/duration_seconds, resolution}`）。
  - 图像对象统一支持 `{"bytesBase64Encoded": "...", "mimeType": "image/..."}`、`{"image_bytes": "...", "mime_type": "..."}`、`{"inlineData": {"data": "...", "mimeType": "..."}}`、`{"uri": "https://..."}`、`{"referenceType": "asset"|"style", "image": {...}}` 及 `data:` URL / 纯 base64。
  - Sub2API `:18080/v1/videos`（及 `/v1/videos/generations`）对上述 JSON 字段原样透传至 Adapter，且 `Job.public()` 在 `video.duration` 中回填精确秒数以对齐 Sub2API 状态轮询计费；Adapter 同时原生暴露 `/v1beta/models/<model>:predictLongRunning`、`/v1beta/.../operations/<id>` 与 `/v1beta/files/<id>:download`。
- **Frames 浏览器兼容加固（`flow_adapter/gflow_compat.py`）**：绑定首帧前自动清理输入框残留 `button.chip-container`（`_clear_stale_frame_chips`），并为无 `?rpcids=` 查询参数的裸 `batchexecute` 请求（首尾帧提交 `nprQif`）补充基于 `f.req` 请求体的 RPC 识别、回退读取与诊断日志。

## 全链路生成耗时优化与分步埋点（2026-11-16 后）

- **收敛云端出片后无效直链空等（`RESULT_URL_GRACE_S = 2.0s`）**：自 2026-11-05 起 Flow 状态包不再携带视频签名直链，`gflow_compat.py` 将 `status=3` 后的等待窗口由 `20.0s` 调整为 `2.0s`（可通过环境变量 `FLOW_RESULT_URL_GRACE_S` 覆盖），所有模式每单固定节省约 `18s` 空等。
- **页面复用与选图确认并发响应**：
  - `worker._open_project_editor` 在浏览器当前标签页已停留在目标项目页时直接校验复用，不再无条件触发整页 `page.goto` 刷新（若首轮校验异常仍自动回退整页重载），并移除早已关闭的 Cookie 横幅 `3s` 固定超时等待。
  - `gflow_compat._close_picker_or_confirm` 在点击素材候选后并发监听“弹窗自动收起”与“详情确认按钮（`detail-add-to-prompt-btn`）出现”，消除确认分支每张图 `1.5–3.0s` 的前置超时死等。
- **同项目参考图 / 首尾帧 SHA-256 免重复上传缓存（`flow_adapter/asset_cache.py`）**：
  - 在 `reuse_project=True` 下按 `(profile_id, project_id, image_sha256) -> (media_id, display_name)` 原子持久化至 `data/asset-cache.json`（默认单项目上限 500 条 LRU，可通过 `FLOW_ASSET_CACHE=0` 临时关闭）。
  - 后续任务在同一项目遇到相同 SHA-256 的参考图或首尾帧时跳过上传，直接走 8 位短后缀检索挂载；若素材在网页端被手工清理导致检索未命中，自动驱逐缓存条目并回退重新上传。
  - `submit_and_observe` 在混合命中缓存时将丢包认领 `adopt_ids` 收窄为当次新上传 ID（全缓存命中时改走 `adopt_prompt`），避免与同项目历史视频冲突。
- **单任务结构化分步耗时埋点（`job.timings`）**：`data/jobs/<id>.json` 与 `adapter.out.log`（`flow.job.timings`）自动记录 `queue_wait_s`、`ix_open_s`、`input_decode_s`、`browser_ready_s`、`settings_s`、`upload_s`、`attach_s`、`prompt_s`、`pre_submit_total_s`、`cloud_generate_s`、`url_grace_s`、`download_s`、`watermark_s`、`total_s` 以及 `images_total` / `images_uploaded` / `images_cached` 计数，不影响对外 `public()` 响应结构。
- **锁等待与冷却期快速重平衡 + 未送出断流自动换号 + 独立临时页直链优先下载（2026-11-19 后）**：
  - `download_recovery.download_adaptive` 优先在独立临时标签页（关闭时不影响常驻项目页）执行 `signed_url`（`migrated_recover.read_clip`，过滤 `/asb/` 预览缩略图，`60s` 预算），仅在未命中时回退 `original_ui`（`90s`），兼顾 ~10s 极速交片与多语言稳健性。
  - `worker._run_thread` 在排队等待浏览器互斥锁时每 `5s` 轮询检查空闲浏览器，`_rebalance_waiting_job` 换号门槛调优至 `remaining >= 45s` 且目标可省 `>= 25s`，避免突发排队任务卡在慢浏览器后面。
  - 当提交等待 120s 无新任务且 `_composer_retains_unsent_prompt` 在原项目页确认输入框仍保留本次未清空的完整提示词前缀（证明请求在代理链路断流、Flow 未创建任务且未扣积分）时，自动清空草稿、对该浏览器施加 `300s` 网络冷却并向健康账号单次重分配；若输入框已清空则保持严格保守隔离，绝不重复提交。

## 上游 gflow-cli v0.98.0..v0.105.1 核心稳定性增量移植（2026-11-23 后，方案 A）

在不升级底层 `gflow-cli 0.97.0` 依赖包、不引入原生角色库（Characters）的前提下，将上游高价值防故障改动增量合入本地兼容层：

- **`2026-12-05` `omni-flash` 退役平滑过渡（`gemini_video.py`、`app.py`、`gflow_compat.py`）**：
  - 未显式指定 `model` 时默认升级为 `"omni-1.2-flash"`（显式传 `"omni-flash"` / `"flow-omni"` 等旧别名仍正常受理）。
  - 运行时菜单兜底：当任务请求 `omni-flash` 但 Flow 账号菜单已下架 Omni 1.1 Flash（抛出 `model 'omni_flash' is not offered...`）时，`apply_video_settings` 自动无缝切换为 `omni-1.2-flash` 重试设置（含 `flow-duration-slider`），避免模型下架日引发批量拒单。
- **Flow `2026-11-20` 新版前端 Agent 开关与面板关闭选择器兼容（`page_guard.py`、`gflow_compat.py`）**：
  - `AGENT_PANEL_CLOSE` 同时兼容 `right_panel_close` 与 `close` 图标，并通过 `:not(flow-creative-agent-prompt-box button)` 严格排除输入框内参考图标签上的 `close` 按钮；弹窗按钮点击超时自动回退 `dispatch_event("click")`。
  - `AGENT_CHIP_PRESSED`（并同步写入 `migrated_composer.AGENT_MODE_CHIP` / `AGENT_MODE_CHIP_ANY`）同时兼容旧版 `button.agent-mode-chip` 与新版 `flow-agent-mode-switch button.switch`，关闭侧栏后等待开关渲染完成再切回经典输入栏。
- **多语言 `count`（`x1`）单选框识别（`gflow_compat._count_number`）**：在德/西/葡/法/越/中日韩等界面语言下兼容 `1`、`x1`、`1x`、`1-mal`、`1 vez`、`1 fois`、`1 lần` 等数量标签，同时严格排除画幅（`16:9`）、分辨率（`720p`/`4K`）与秒数（`4s`/`4 Sek.`）。
- **`status=4` 真实失败 `(code, text)` 提取 + 提交前 `UiSelectorDriftError` 单次换号（`gflow_compat.py`、`worker.py`）**：
  - 拦截 `batchexecute.generation_record` 与 `migrated_composer.run_video`，从 `rec[5][8]` 提取服务端返回的 `[code, text]` 并在 `VideoResult.status.error_message` 中记录 `Flow failed the generation (code <code >): <text>`，替代笼统的 `migrated host reported status 4`。
  - `classify_error` 将未提交阶段的 `UiSelectorDriftError` 及发送前路由拦截（`ABORTED_BEFORE_SEND`）归类为 `ui_drift`；严格确认未提交未扣费时，对该浏览器施加 `60s` 短冷却并自动向另一健康浏览器单次重分配。

## 给接手 AI 的工作顺序

1. 读取本文件和部署说明，再检查 BUILD.json、requirements-windows-lock.txt 和真实配置；不输出环境文件/账号 token。
2. 先跑依赖 doctor 和隔离测试，再检查服务健康、后台开关、API 已打开列表、CDP 和 Flow 项目。不要先提交收费任务。
3. 只修改用户要求的范围。重启前核实无活动任务；数据库、端口、服务名与其他软件分清，不接管已有服务。
4. 审计按 Asia/Shanghai 当日创建时间统计，区分生成成功、交付成功、下载最终失败；把独立浏览器测试与 API 正式任务分开。累计下载尝试次数不是独立任务数。
5. 错误排查先确认任务是否已经生成；保留媒体 ID，优先恢复。对外只给通用/标准政策错误；内部记录脱敏真实原因与方法选择。
6. 修改后运行相关测试，必要时灰度下载已有视频。实际生成需要用户明确授权，不把自动重提当修复。

数据目录、logs 和 .env 是部署后生成的本地状态，不在源码分发包中。敏感配置备份应留在目标电脑，不上传到公开仓库或重新分发的 ZIP。
