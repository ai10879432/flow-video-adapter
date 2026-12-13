# Google Flow 视频生成网关（纯源码版）

本压缩包仅包含本项目核心源码、补丁与自动化配置脚本，**不包含 IXBrowser、Sub2API、PostgreSQL、Redis、FFmpeg 或任何历史账号隐私数据**。

## 阅读与部署顺序

1. **三端 Git 统一代码管理与其他节点原地接入/更新合并手册（日常维护必读）**：`GIT-COLLABORATION-GUIDE-CN.md`
2. **跨电脑从零部署实战手册**：`DEPLOY-FROM-SCRATCH-CN.md`
3. **技术方案与架构白皮书**：`ARCHITECTURE-TECH-CN.md`
4. **模块细节与维护规范**：`PROJECT-AI-CN.md`

## Windows 快捷入口（先安装 Python 3.11+、IXBrowser/Hubstudio 与 FFmpeg）

- 双击 `01-install-venv.cmd`：自动创建 `.venv` 并安装锁定的 Python 依赖（`gflow-cli==0.97.0`）
- 双击 `02-configure-standalone.cmd`：连接本地 IXBrowser (`:53200`) 绑定 Flow 项目并生成 API Key（免数据库直连模式）
- 双击 `03-start-adapter.cmd`：启动 Flow Adapter (`http://127.0.0.1:18110`)
- 双击 `04-git-update-and-restart.cmd`：从 GitHub 私有仓库一键拉取合并最新代码并平滑重启本机服务
- 若需接入公开版 Sub2API 多租户后台，请按 `DEPLOY-FROM-SCRATCH-CN.md` 路线 B 应用 `patches/sub2api-v0.1.185-flow.patch` 并运行 `deployment/source/configure_sub2api_accounts.py`。
