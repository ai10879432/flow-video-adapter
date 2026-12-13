# 开发者版：源码、构建与优化指南

本文件补充 DEPLOYMENT-AI-CN.md、PROJECT-AI-CN.md。此版仍不含 IXBrowser，但新增定制 Sub2API 前后端完整源码，不只是运行二进制。

## 目录与来源

- 根目录 flow_adapter、flow_cli、flow-token-updater：当前 Python 项目源码。
- runtime/Lib/site-packages/gflow_cli：当前实际使用的 gflow-cli Python 源码；兼容补丁在 flow_adapter/gflow_compat.py，优先理解补丁再修改依赖。
- sources/sub2api/backend：定制 Go 后端、Ent 生成代码和 schema、迁移、资源、单元测试。
- sources/sub2api/frontend：Vue/TypeScript 前端源码、public、package.json、pnpm-lock.yaml、构建配置。
- sources/sub2api/deploy、docs、tools 等：该源码树中的部署、开发文档与工具。
- sources/sub2api/backend/internal/web/dist：当前后端内嵌前端资源，后端可直接带 embed 标签编译；修改前端后需要重新生成这里的资源。
- services/sub2api/sub2api.exe：原先验证可运行的定制程序；不会因为编译源码而自动覆盖。
- SOURCE-PROVENANCE.json、VALIDATION-DEVELOPER.txt：源码与二进制关系、构建与测试结果。以实际记录为准，不根据目录名猜版本。

本地历史源码目录名含 0.1.185，但该树 backend/cmd/server/VERSION 是 0.1.184。目录标签不等于运行版本。此包保留原有版本字段，不人为把版本号改大。

未包含 .git 历史、node_modules、原机器 .env、账号、Cookie、数据库或日志。不要从文件名推断这是原封不动的官方上游：其中包含当前使用的 Flow 定制修改。

## 开发工具与依赖

部署运行依赖仍随包提供，无需编译即可按部署说明启动。开发编译另需安装 Go 1.27.0 或更高版本、Node.js（本机验证使用 24.x）、pnpm（本机使用 11.25.0）。精确版本与离线构建边界见验证记录。

Go 依赖声明为 backend/go.mod 和 go.sum；如附 vendor，默认脚本优先使用 vendor。新增/升级 Go 依赖后，应更新 go.mod、go.sum，再重新生成 vendor，不要强行用旧 vendor 编译。

前端依赖使用 pnpm-lock.yaml 锁定，不包含机器相关 node_modules。首次前端开发需要联网执行 pnpm install --frozen-lockfile，或在有相应 pnpm 缓存的环境恢复。不要承诺在未安装 Go/Node/pnpm 的电脑上可以离线编译。

## 构建

在包根目录执行：

```powershell
# 只改 Go：直接复用已附带的内嵌前端资源
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\deployment\windows\build-sub2api-dev.ps1

# 前后端一起构建，第一次自动恢复锁定的前端依赖
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\deployment\windows\build-sub2api-dev.ps1 -Frontend -Restore
```

输出仅为 build/sub2api.exe，不自动替换运行程序、不重启生产服务。不要直接运行上游 Makefile 的不带 embed 后端目标后就覆盖现有程序，那可能不含前端资源。

手工命令：

```powershell
Set-Location .\sources\sub2api\frontend
pnpm install --frozen-lockfile
pnpm run build
Set-Location ..\backend
$env:CGO_ENABLED='0'
go build -tags embed -trimpath -o ..\..\..\build\sub2api.exe ./cmd/server
```

最后命令可能需要联网解析 Go 依赖；使用已附 vendor 时可加 -mod=vendor。目录仅作当前包内部相对定位，不要复制原电脑盘符路径。

## 测试与开发服务

```powershell
# Python Adapter 回归
.\runtime\python.exe -m pytest tests -q

# Go 关键 Flow 路由与查询归属；具体测试名以代码为准
Set-Location .\sources\sub2api\backend
go test ./internal/handler -run 'GrokMedia|Flow' -count=1

# 前端
Set-Location ..\frontend
pnpm run typecheck
pnpm run test:run
```

Go 全量集成/E2E 测试可能需要 Docker、PostgreSQL、Redis 或专门测试配置；不要把本机的生产服务当测试依赖。查看测试 build tag，不能把“命令编译通过但没有匹配测试”当作已测试业务行为。

前端开发 Vite 默认代理 localhost:8080，而部署包后端默认 18080。开发前设置 VITE_DEV_PROXY_TARGET=http://127.0.0.1:18080（独立测试后端则用其端口），然后 pnpm dev。不要误将开发前端指向生产管理员会话。

## 关键定制与优化入口

- backend/internal/handler/grok_media.go：Flow 视频创建、查询和内容转发，与通用媒体路由复用；不要看到 grok 文件名就判断它不影响 Flow。
- backend/internal/service 中 Grok/媒体相关 gateway 实现：任务归属绑定、上游账号选择、流式/非流式转发。
- backend/internal/repository/account_repo.go、handler/dto：账号属性、额度、调度和序列化。
- frontend/src 的账号管理与媒体页面：修改后先构建前端再带 embed 编译 Go。
- Python 侧由 flow_adapter/app.py 暴露异步生成、状态、内容 API，worker.py 管理浏览器和错误；下载适配统一在 download_recovery.py，不按浏览器 ID 固定方法。

特别保留视频查询的账号归属绑定：生成可能已完成，账号却因额度/冷却退出新任务调度；此时状态/下载查询仍必须命中原归属，不能换到另一个浏览器或让客户端重新生成。

运行 Sub2API 与源码开发要区分：后台数据库账号 ID、IXBrowser profile_id、Flow project_id、任务 ID 和 media_id 都不是同一个值。调度开关与冷却规则、错误对外格式沿用 PROJECT-AI-CN.md。

## 安全替换流程

先在独立端口和新数据目录构建验证，不替换当前服务。确认无活动任务后停止目标服务，备份旧 exe 与数据库，再人工决定替换；新程序启动后检查 /health、后台登录、媒体路由与已生成视频读取。不要因构建成功就自动把程序复制到生产路径。

修改 Python 仍使用包内运行时；在没有活动任务时加载到目标 Adapter。禁止为只读检查实例化生产 JobStore。任何修复优先恢复已生成媒体，避免用再次 Generate 掩盖下载或查询 bug。
