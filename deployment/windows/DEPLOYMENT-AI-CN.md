# 新 Windows 电脑部署说明（供用户和 AI）

版本日期：2026-11-01。先读本文件，再读 PROJECT-AI-CN.md。所有命令均从解压后的 flow-windows 根目录运行，目录可以有空格。

## 交付内容

这是 flow-image-cli 当前源码和 Windows x64 运行依赖包，包含 Python、gflow-cli、Playwright/Node、Sub2API 定制二进制、PostgreSQL、Redis 和 VC++ 运行库安装器。不包含 IXBrowser 程序、浏览器内核、原机器账号/密钥/Cookie/生产数据。

目标系统：Windows 10/11 或 Windows Server 2019 以上 x64。完整解压到本地可写目录，如 D:\Flow；不要直接从 ZIP 运行。至少预留 4 GB，视频和数据库另需空间。包内 Python 可直接运行，无需安装系统 Python，不要用系统 pip 覆盖包内依赖。具体版本查看 BUILD.json 和 requirements-windows-lock.txt。

## 首次部署步骤

1. 自行安装 IXBrowser，登录 IXBrowser 账号，启用本地 API，默认端口 53200。IXBrowser 版本/许可/浏览器内核下载由其厂商提供。
2. 双击 00-install-vc-runtime.cmd 安装 VC++ 运行库；可能出现系统 UAC。
3. 双击 01-check.cmd。AI 可在 PowerShell 执行无 pause 的等价命令：

```powershell
.\runtime\python.exe -I .\deployment\windows\doctor.py
```

4. 双击 02-start.cmd，按提示输入新的 Sub2API 管理员邮箱、至少 12 位密码。使用未占用的默认端口时，也可运行：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\deployment\windows\start-stack.ps1
```

脚本初始化全新的 PostgreSQL 数据库、Redis 配置与应用密钥，启动数据库、Redis、Sub2API、Adapter。访问 http://127.0.0.1:18080，用新账号登录。首次合规阅读确认需要用户本人在网页完成；若账号配置 API 返回 423，先完成该步骤。

5. 在 IXBrowser 创建/同步需要的浏览器配置，打开并登录 Google Flow，进入一个可以编辑的项目。使用新电脑实际浏览器 ID，不能复制旧机器的 ID 或项目绑定。若浏览器手动打开后不在 API 列表或没有 CDP 端口，先确认登录已保存，再关闭该浏览器，使用本地 API 打开。
6. 双击 03-configure-accounts.cmd，输入浏览器 ID（英文逗号分隔）。它检查编辑器可访问性、取得项目 ID、生成新的 Adapter 账号密钥、创建 Sub2API flow/universal 分组和账号绑定，开启后台调度开关，并重启本包 Adapter。因此只应填写已经登录且准备接单的浏览器，且在没有生成任务时运行。该脚本不会提交生成。
7. 在 Sub2API 后台创建客户端 API Key，关联 flow 分组；客户端地址 http://127.0.0.1:18080。客户端 Key 与 data/adapter.json 的内部账号 token 不同，不可混用。需要 Adapter 统一入口时，可由管理员创建名称严格为 universal 的 Key 并按项目实际设置分组；代码按此名称读取，不能改成 flow-universal。首次部署不必依赖该可选入口。

## 部署验收（不消耗生成积分）

```powershell
Invoke-RestMethod http://127.0.0.1:18080/health
Invoke-RestMethod http://127.0.0.1:18110/health
Invoke-RestMethod http://127.0.0.1:18110/ready
.\runtime\python.exe -I .\deployment\windows\doctor.py --online
```

未配置账号时 /ready 返回 503、profiles=[] 是预期状态。配置完成后，目标浏览器应为 schedulable=true、managed=true、cdp=true。/ready 会对启用账号调用 IXBrowser open，因此这不只是纯内存检查。每个账号还应验证 Flow 编辑器与账户面板额度至少 15；网页正常不等于后续一定不会出现 unusual activity。

Flow 登录检查优先使用当前项目编辑器和账户面板。现有 /ready/session 还包含旧 labs.google 会话检查；不能仅凭这个旧端点否定新版 flow.google.com 的实际登录状态。

不要为了验收自动提交收费生成。若用户明确要求真实生成测试，先确认目标账号和内容，再仅提交一次；遇到不确定提交结果，先查原任务/媒体，避免重复扣费。

## 默认端口与配置文件

| 组件 | 默认监听 | 配置 |
|---|---|---|
| Sub2API | 127.0.0.1:18080 | data/sub2api.env、data/deployment.json |
| Adapter | 127.0.0.1:18110 | data/adapter.json、data/deployment.json |
| PostgreSQL | 127.0.0.1:15432 | data/deployment.json、data/sub2api.env |
| Redis | 127.0.0.1:16379 | data/redis.conf、data/deployment.json、data/sub2api.env |
| IXBrowser API | 127.0.0.1:53200 | IXBrowser 设置、data/adapter.json |

先检查端口占用；不要结束其他项目服务。需要自定义端口时，首次启动前按 setup.py 的 offset 参数逻辑配置，或修改其中默认值；已经初始化后必须同步修改相关 deployment.json、sub2api.env、redis.conf 和 adapter.json，以及 Sub2API 内部账号 base_url。不要只改其中一个文件。

例如首次初始化前执行下列命令，可将本包四个服务端口各加 10000（IXBrowser API 不变），随后再运行 02-start.cmd；它会交互式要求新管理员账号：

```powershell
.\runtime\python.exe -c "from deployment.windows.setup import configure; configure(offset=10000)"
```

start-stack.ps1 按包内独立进程启动，默认不安装 Windows 系统服务。必须保持这台电脑和服务运行。自动开机启动可后续另配，不要假定原机器的 flow-video-adapter 服务已存在。

## 日常操作和迁移

- 启动：02-start.cmd；停止：04-stop.cmd。停止只处理本包记录且路径/启动时间匹配的进程。
- 查看日志：logs；账号与项目：data/adapter.json；数据库和生成数据都在 data。
- 修改账号/源码需要加载到 Adapter 时，用 deployment/windows/restart-adapter.ps1；先确认无 pending/running/generating/download_pending/download_recovering 任务。查询任务应读 JSON 或在线 API，禁止为查看生产任务而实例化 JobStore。
- 若人工登录浏览器，应先在 Sub2API 关闭其调度，完成登录和项目/额度检查再启用。添加账号需要更新 Adapter 配置并重新加载；只在后台创建账号不会自动加入 Adapter。
- 不要在运行时手工覆盖 quota.json/recovery-state.json，内存缓存可能覆盖你的修改。需要受控数据维护时先停止相应服务并备份，再按目标字段修改。
- 移动解压目录前完整停止栈。移动后 data/sub2api.env 中 DATA_DIR、ZONEINFO 等绝对路径必须更新；再检查进程记录、路径和端口。不要复制旧电脑运行中的数据库目录作为部署配置。

## 常见问题

| 现象 | 排查与处理 |
|---|---|
| 53200 拒绝连接 | IXBrowser 未运行、未登录或本地 API 未开启；确认端口，不要重试提交生成 |
| API 打开报 ETIMEDOUT | IXBrowser 自己访问外部服务超时，区别于本地 API 未启动；检查其网络/代理 |
| API 返回 111003 | 浏览器已在 API 管理外打开，登录保存后关闭一次，再由 API 打开 |
| 页面没有输入框 | 看是否登录选择页、项目无权限、订阅不可用或新版 UI；不要直接判为选择器变化 |
| 额度小于 15 | 该账号应退出新生成调度，补充额度并核验后再开；不要改缓存伪造额度 |
| unusual activity | 自动关闭后台调度并冷却；不立即重新提交失败任务，不把它伪装成正常重试 |
| 已生成但下载失败 | 保留 project/media ID，按 download_recovery.py 多路径取回原片，不重新生成 |
| 内容策略拒绝 | 根据明确政策原因修改请求，不反复提交原内容 |
| 任务显示不一致 | 区分 Sub2API 客户端记录、Adapter 状态和 Flow 媒体；查看同一任务 ID 的时间线 |

## 已有 Sub2API / 运行测试

已有服务时，不要再启动本包同端口数据库栈。FLOW_SUB2API_ENV 指向可用的管理员/数据库环境文件，FLOW_SUB2API_BASE_URL 指向现有 /api/v1；然后启动 Adapter。Adapter 内部账号 base_url 与其实际监听端口一致。务必确认是带本项目所需接口的定制 Sub2API，不要直接用官方最新版替换。

```powershell
.\runtime\python.exe -m pytest tests -q
.\runtime\python.exe -m gflow_cli --help
.\runtime\python.exe -c "from flow_cli.cli import main; main()" --help
```

测试使用隔离临时数据；不要给测试指定生产 data 目录。包自带 Playwright Node 驱动，通过 CDP 使用 IXBrowser，无需执行 playwright install。

完整性：MANIFEST.sha256 为包内文件校验清单，ZIP 旁有 .sha256。构建验证范围见 VALIDATION.txt；在原机器验证通过不等于已在另一台物理电脑完成部署。
