[Windows-MCP Custom · 最新安装包 / Latest ZIP](https://github.com/MythrynOS/windows-mcp-custom/releases/latest/download/Windows-MCP-Custom.zip) · [使用说明 / Guide](../README.md) · [Credits](../NOTICE.md)

# 多客户端桌面配置

每台 Windows 电脑在本地生成配置。以下命令从仓库根目录执行，选择一个新的导出目录。使用 -ExportClients 时只准备运行环境和导出配置，不写入 Antigravity、DSH 或其他客户端。已有环境可追加 -SkipInstall。

~~~powershell
# 按当前客户端权限运行
.\custom\setup.ps1 -ExportClients .\local-standard

# 由安装者明确选择管理员版。将 gsudo 路径换成本机路径
.\custom\setup.ps1 -ExportClients .\local-admin -AdminDesktop -GsudoPath 'C:\Tools\gsudo.exe'
~~~

## 管理员模式

管理员版使用 [gsudo 官方发行版](https://github.com/gerardog/gsudo/releases/tag/v2.6.1)，本机验证版本为 2.6.1 x64。可解压官方便携包，将对应架构的 gsudo.exe 留在可信的固定路径。已安装到 PATH 时可省略 -GsudoPath。导出器核验签名和发布者，不下载、不安装、不启用权限缓存。更新或更换路径后重新导出。无须给客户端本身加管理员权限。若现有客户端已经被设为管理员，普通版会继承该权限。

| 片段 | 合并位置 |
| --- | --- |
| mcp.json | Antigravity、Cursor、Claude Desktop 等使用 mcpServers 的客户端 |
| vscode.mcp.json | VS Code 的 servers 条目 |
| codex.toml | Codex 的 mcp_servers.windows-mcp 段 |
| dsh.cordis.patch.yml | 已装 dsh-windows-mcp 的 DSH，在活动 profile 的 cordis.patch.yml 找到 windows-mcp-bridge，按原缩进合并到该行，不重复增加同名桥。原桥有 name 或其他限制时保留。插件更新可能重写此行。 |

备份已有配置，只合并一个条目。不要把带本机绝对路径的文件发给其他用户。保留客户端自身的工具许可与桌面授权。DSH 已禁用的桥应由用户决定是否启用。管理员配置在每次启动服务器时正常请求提升权限，UAC 或管理员凭据由本人确认，取消后停止。DSH 片段关闭自动重连以免重复弹窗，其他客户端请按需设置启动超时与重连。恢复普通模式时替换为普通片段，结束旧连接并重启客户端。

这四份片段均面向允许启动本机 stdio 子进程的客户端。仅 HTTP/SSE、远程沙盒、WSL 或云端客户端不能直接使用。没有开放网络端口或设置自启动。使用 gsudo 默认通信模式，避免强制 --piped，本机实测后者在初始化时超时。

导出器只列入桌面操作工具，保留 WindowState、Batch、键盘鼠标和截图，ControlStatus 由服务自动提供。不直接开放 App、PowerShell、FileSystem、Registry、Process。工具筛选不构成安全隔离，Batch 与键鼠仍能操作管理员桌面。只用可信仓库、插件和客户端，避免多个客户端同时控制桌面。若不需要控制高权限窗口，优先普通模式。使用后断开 MCP，操作中按 Esc 急停。

验收时先查 tools/list，再用 WindowState 读取已知管理员窗口的完整标题。出现 [UIPI] 或 [ACCESS_UNKNOWN] 时检查客户端实际调用的路径与进程权限。不要仅凭工具能列出或截图可见判断输入已成功。


## 其他安装选项

直接调用 setup.ps1 且省略 -ExportClients 时会沿用旧模式，写入 Antigravity 配置和技能。只使用导出片段时请保留 -ExportClients。已有虚拟环境可直接运行 export-clients.ps1 并指定 -OutputDir。开发者同步脚本 sync-upstream.ps1 仅限维护者在 Git 工作区使用。
