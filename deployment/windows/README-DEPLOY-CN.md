# Windows 完整部署包

适用：Windows 10/11 或 Windows Server 2019 及以上，x64。先完整解压到本地可写目录，例如 `D:\Flow`，不要在 ZIP 内直接运行。预留至少 4 GB 空间，生成的视频需要额外空间。

本包附带 Python 3.14、当前安装的 Python 第三方库（含 gflow-cli 0.86.0、Playwright 及其 Node 驱动、curl-cffi、Pillow、Flask、Waitress、psycopg）、IXBrowser 程序及浏览器资源、当前定制 Sub2API 二进制、PostgreSQL 18 和 Redis。Python 依赖无需再联网安装。联网仍用于 IXBrowser 登录和 Google Flow。

## 新电脑首次部署

1. 新系统先双击 `00-install-vc-runtime.cmd` 安装随包附带的微软 x64 VC++ 运行库（如弹出 UAC，请按系统提示处理），然后双击 `01-check.cmd`，确认依赖检查通过。
2. 双击 `02-start.cmd`，输入新建 Sub2API 管理员邮箱和密码。脚本生成新的数据库、Redis 和应用密钥，初始化数据库并启动 PostgreSQL、Redis、Sub2API 和 Adapter。启动成功后访问 `http://127.0.0.1:18080`，用刚创建的账号登录。Sub2API 首次使用要求管理员阅读并确认其合规文档；需要你在网页中完成，此包不会代为接受。
3. 双击 `open-ixbrowser.cmd`，登录 IXBrowser。在 IXBrowser 设置中启用本地 API（端口 53200）。新建或同步目标浏览器配置，并打开浏览器登录 Google Flow，进入一个项目。浏览器 ID 要使用新电脑 IXBrowser 实际返回的 ID，不能直接沿用旧机器的绑定。
4. 双击 `03-configure-accounts.cmd`，输入要加入调度的浏览器 ID，多个用英文逗号隔开。脚本检查项目可访问性，创建 flow/universal 分组和账号绑定，并重启本包的 Adapter。它不会提交视频生成。
5. 在 Sub2API 后台创建客户端 API Key，分配到 flow 分组。客户端使用 `http://127.0.0.1:18080` 及自己的 API Key。若需跨电脑访问，应自行配置受控的监听地址、认证和网络规则；默认仅本机访问。

日常启动使用 `02-start.cmd`；停止使用 `04-stop.cmd`。重复启动会检查端口占用，不接管或结束其他服务。停止脚本只结束本包记录且路径、启动时间匹配的进程。配置账号脚本重启 Adapter，故应在没有生成任务时运行。

## 包含与不包含

- 所有源码位于 flow_adapter、flow_cli、scripts、tests；第三方 Python 源码与二进制位于 runtime/Lib/site-packages。精确版本清单是 requirements-windows-lock.txt；许可证随各第三方目录保留。
- 未包含原电脑的账号密钥、Cookie、登录状态、生产数据库、历史任务、图片或视频。Google/IXBrowser 账号需要自行登录；新建数据库不会自动拥有原电脑的 Sub2API 用户、余额、API Key 或任务记录。
- 业务行为与打包时的当前源码一致，包含低额度停止调度、策略错误分类及现有视频下载恢复逻辑；Google Flow 的 unusual activity 仍可能发生，部署包不保证消除风控错误。
- IXBrowser 的登录、许可、首次系统依赖安装及账号服务仍由厂商负责。若系统提示缺少 VC++ 运行库，可运行 services/postgresql/bin/vcredist_x64.exe（若提供）或安装微软官方 x64 VC++ 运行库。
- 依赖中的 gflow-cli 等为 Python 包；Sub2API、IXBrowser、PostgreSQL、Redis 在本包中以可运行二进制分发，不代表本项目拥有其源码或许可。请遵守各自条款。

## 配置、日志和迁移

`data/adapter.json` 存浏览器、项目和账号绑定。`data/sub2api.env` 存新部署的密钥；不要公开。`data/deployment.json` 存端口。日志在 logs。完整停止全部进程后再移动目录；环境文件中 DATA_DIR、ZONEINFO 等绝对路径需改为新位置。

默认端口：Adapter 18110，Sub2API 18080，PostgreSQL 15432，Redis 16379，IXBrowser API 53200。首次启动前可修改 deployment/windows/setup.py 的默认端口；初始化后修改 data/deployment.json、data/sub2api.env 和 data/adapter.json，保持一致。

已有其他 Sub2API 服务时，可直接设置 FLOW_SUB2API_ENV 指向它的 app.env，并用 FLOW_SUB2API_BASE_URL 指定 API 地址，然后运行 `start-adapter.cmd`；不要启动本包的数据库栈。

CLI 示例：`runtime\python.exe -c "from flow_cli.cli import main; main()" --help`。本包 Adapter 通过 CDP 使用 IXBrowser，无需运行 playwright install；独立 CLI 使用 Chrome 时，需提供自己的 Chrome 或使用其浏览器登录流程。

校验文件：MANIFEST.sha256。生成后部署验证结果见 VALIDATION.txt。
