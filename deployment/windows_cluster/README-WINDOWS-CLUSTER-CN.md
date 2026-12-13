# 局域网 Windows 节点改造与集群接入速查

完整的架构说明、代码变更清单、**第 3 点（Gemini / OpenAI / `a6api` 视频兼容规范）** 与 **第 4 点（Flow 三款官方模型图片生成规范）** 已整理在项目根目录：
👉 **[`WINDOWS-CLUSTER-UPGRADE-GUIDE-CN.md`](../../WINDOWS-CLUSTER-UPGRADE-GUIDE-CN.md)**

## 常用脚本一览

1. **`upgrade-existing-windows.ps1`（推荐：在已有旧版 Windows 工程上平滑升级，保留原 `data\adapter.json` 账号）**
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

2. **`join-cluster-windows.ps1`（全新目录部署接入）**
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

3. **日常在 Windows 或 Mac 新增 ixBrowser 账号并同步至云端 Sub2API**
   ```powershell
   .\.venv\Scripts\python.exe scripts\configure_cluster_accounts.py --profiles 3,4
   ```
