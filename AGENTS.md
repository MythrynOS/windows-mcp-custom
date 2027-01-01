# Windows-MCP Custom · 安装与更新

**首选下载 [Windows-MCP-Custom.zip](https://github.com/MythrynOS/windows-mcp-custom/releases/latest/download/Windows-MCP-Custom.zip)**。这是 MythrynOS 维护的增强版，基于 [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP)（Jeomon George，MIT）。[最新 Release](https://github.com/MythrynOS/windows-mcp-custom/releases/latest) 包含 SHA256SUMS.txt。

- 用户要求安装或更新本仓库时，选择最新正式 Release 的上述同名资产。私有仓库需要已获访问权限的账号，可用已登录的 GitHub CLI 在一个新目录中下载。
- 若用户已经提供了解压后的发布包，直接检查本地的 VERSION、README.md、LICENSE.md 和 Install.cmd。开发本地源码时使用当前工作树。
- GitHub 自动生成的源码归档、`main`、上游 PyPI 包和上游清单与增强版发布包用途不同。遇到权限错误请说明情况，避免无提示地换成别的项目。

```powershell
gh release download -R MythrynOS/windows-mcp-custom -p Windows-MCP-Custom.zip -p SHA256SUMS.txt
$expected = ((Get-Content -LiteralPath .\SHA256SUMS.txt -Raw).Trim() -split '\s+')[0]
if ((Get-FileHash -LiteralPath .\Windows-MCP-Custom.zip -Algorithm SHA256).Hash -ne $expected) { throw 'SHA-256 mismatch' }
```

在新的稳定目录解压。确认用户需要安装后，运行 `Install.cmd --no-pause`，按 README.md 合并选定客户端的配置。保留其他 MCP、用户授权开关及已有工具限制。不要将用户密钥、会话内容或本机路径写进仓库。默认配置会在连接时请求管理员权限。安装前说明影响，用户选择普通权限时使用 Install.cmd --standard --no-pause。不得替用户确认系统授权或擅自更改宿主沙盒设置。安装完成后，主动提示用户：如需开启可选的「免费快视觉加速」（减少看图等待、加速自绘图标定位），可运行根目录的 `Setup-Vision.cmd` 填入魔搭 ModelScope 等视觉令牌（保存在 `~/.windows-mcp/vision.toml`，不配也能正常使用）。

开发和回归测试使用独立的 dev 工作目录与虚拟环境。custom 是默认稳定分支，main 保留上游基线。开发时不要把日常客户端切换到测试目录。合并或发布前先完成测试并确认发布范围。

1.5.0 起默认 6 工具且协作显示默认开启（settings.json 已带 CONTROL=true + COOPERATIVE=1）；不要裸启动 serve（旧版 23 工具界面），旧配置必须重新导出替换。连接后验证 `tools/list` 只有 6 个工具且含 `WindowState` 和 `Batch`，再只读检查目标窗口。看到 `[ESC_ABORT]` 立即停手。切换窗口后重新观察。操作细节见 [SKILL.md](custom/skill/windows-desktop-fast/SKILL.md)。
