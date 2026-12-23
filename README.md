# Windows-MCP Custom

**[下载最新版 Windows-MCP-Custom.zip](https://github.com/MythrynOS/windows-mcp-custom/releases/latest/download/Windows-MCP-Custom.zip)**　·　[校验值](https://github.com/MythrynOS/windows-mcp-custom/releases/latest)　·　[版本记录](https://github.com/MythrynOS/windows-mcp-custom/releases)　·　[AI 安装说明](AGENTS.md)　·　[English](#english)

Windows 桌面自动化的非官方增强版。基于 [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP)，原作者 **Jeomon George**，增强版由 [@MythrynOS](https://github.com/MythrynOS) 维护。保留[原始 MIT 许可证](LICENSE.md)，详见[来源与改动](NOTICE.md)。

### 1.3.0 更新

- **精简 6 工具 Batch-First 入口 & 智能“睁眼”状态**：默认导出精简为 6 个核心桌面工具（`Batch`、`WindowState`、`Screenshot`、`Clipboard`、`DisplayInventory`、`ControlStatus`），防止任意强弱模型退化成反复单步点击；`Batch` 默认 `return_state="auto"`，不附图或失败时自动在限时内回传精简控件 Diff 与 `Fg` 前台窗口名，彻底告别“闭眼盲猜”。
- **速度与精度同步跃升**：
  - 按控件类型精准裁剪 UIA 跨进程探测（静态节点 0 次冗余 COM 调用），纯截图路径不再白扫双树；
  - 预览图默认叠加极细每 `100px` 真实屏幕坐标标尺（`Ruler=ScreenCoords`），看 1 张图即可一次点准；高清终审（`inline_max_bytes=0` / `save_path` / `release_after=true`）保持纯净无标尺原图；
  - 新增按需纯文本读字 `read_ocr`（专为命令行终端、日志、弹窗纯文字省掉额外读图轮次，不替代精细看图）。
- **更从容的节奏与强兼容弱模型**：常规默认步间调整至 `180ms`（单步仍可用 `wait_after` 自由覆盖）；全面兼容 `drag(from/to/loc+to)`、`hotkey`、`sleep`/`seconds`、`double_click`、`right_click`、`x/y` 拆写及无 `loc` 的 `type`；修复 RichEdit 多行粘贴 `\r` 换行比对、放宽单批预算至 `200` 步并移除残留 `[OWNED_POPUP]` 硬暂停。

安装器沿用原来的桌面输入配置。如需协作模式，在客户端的 Windows-MCP 环境变量中设置 `WINDOWS_MCP_CONTROL=true` 和 `WINDOWS_MCP_COOPERATIVE=1`，然后重新连接。按实体 Esc 可随时停止控制。详见[操作指南](custom/skill/windows-desktop-fast/SKILL.md)。

### 适合什么任务

假设你要从一个窗口读取设置，在另一个窗口修改表单，再回到原窗口验证。先用 `WindowState` 找到窗口和控件，让 `Batch` 一次执行连续且确定的动作。窗口失焦或界面变化时，重新观察后再决定下一步。

| 能力 | 使用方式 |
| --- | --- |
| 窗口状态 | 按标题查找，优先完整匹配。可返回控件树增量、选中状态、控件编号和局部截图。 |
| 批量操作 | 在同一次调用里查找文字、点击、输入、滚动、拖拽、读取和检查结果。支持 UI Automation 和 Windows 本地 OCR。 |
| 出错恢复 | 支持焦点检查、过期编号检查和有界循环。收到 `[ESC_ABORT]` 后停止，不自动重放。 |
| 客户端配置 | 为 DSH、Antigravity、Cursor、Claude Desktop、VS Code 和 Codex 等本机 stdio 客户端生成配置。 |

## 安装

**从 1.0.1 起，默认配置会在连接时通过 gsudo 请求管理员权限。** 只给可信的本地客户端使用，授权后它可以控制管理员窗口。普通模式请运行 `Install.cmd --standard`。已有安装需要重新导出、替换对应条目并重连。

准备 Windows、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [PowerShell 7](https://learn.microsoft.com/powershell/scripting/install/installing-powershell-on-windows)。首版在 Windows 11 x64 上测试。安装器使用锁文件和 Python 3.14，首次同步通常需要联网。找不到已安装的 gsudo 时，安装器会下载官方 2.6.1 便携版，核对 ZIP 和程序哈希、发布者签名后保存在当前用户的本地应用数据目录。

1. 下载页面顶部的 ZIP，解压到固定目录。打开包含 `Install.cmd` 的文件夹。
2. 双击 `Install.cmd`。它会创建项目虚拟环境，在本地生成配置片段，不改写客户端设置。也可在该目录用 PowerShell 7 运行下方命令。
3. 备份客户端配置，只合并相应条目，重启连接。移动文件夹或换电脑时重新生成路径。

```powershell
.\custom\setup.ps1 -ExportClients .\client-config
```

| 客户端 | 选用文件 | 合并位置 |
| --- | --- | --- |
| DSH + dsh-windows-mcp | `dsh.cordis.patch.yml` | 活动 profile 的 `cordis.patch.yml` 中已有的 `windows-mcp-bridge`，保留原有授权限制 |
| Antigravity、Cursor、Claude Desktop | `mcp.json` | `mcpServers` |
| VS Code | `vscode.mcp.json` | `servers` |
| Codex | `codex.toml` | `mcp_servers.windows-mcp` |

导出目录需为新目录。已安装依赖时可追加 `-SkipInstall`。只支持 HTTP/SSE 的客户端不能直接使用这些本机配置。更多选项见[客户端说明](custom/README.md)。

## 第一次连接

先调用 `tools/list`，确认能看到 `WindowState` 和 `Batch`。然后用 `WindowState` 读取一个已打开窗口。以下参数只请求窗口信息，请把示例标题换成你实际看到的完整标题。

```json
{"window":"无标题 - 记事本","include_text":false,"include_screenshot":false}
```

确认标题和句柄正确后再操作。控件树为空时可以请求截图。坐标按物理屏幕像素计算。示例和参数见[操作参考](custom/skill/windows-desktop-fast/SKILL.md)。

## 拖拽限制

开始菜单磁贴、任务栏固定按钮等 Windows XAML 外壳控件可能忽略模拟拖拽。请先检查结果，避免在未生效时反复尝试。

## 权限和隐私

- 默认由 Windows-MCP 单独申请管理员权限，系统提示由本人核对并确认。拒绝授权或启动失败时请检查配置，避免客户端反复重试。受限宿主可能阻止提升，详见[管理员模式](custom/README.md#管理员模式)。
- 这是对真实桌面的控制。工具列表限制不构成安全隔离。只连接可信客户端，不要让多个智能体同时操作同一桌面。快速配置关闭了额外的桌面控制协调层，执行 Batch 时可按 Esc 急停。
- 截图和界面文本可能传给所连接的模型。本地配方会保存步骤，避免写入密码或令牌。出现权限不明、窗口歧义或确认对话框时先暂停。
- 这里发布的是带安装脚本的源码包。仓库中的上游包名与版本号用于依赖兼容。直接从 PyPI 安装 `windows-mcp` 不能获得本仓库的定制功能。

## English

[Download the latest Windows-MCP Custom ZIP](https://github.com/MythrynOS/windows-mcp-custom/releases/latest/download/Windows-MCP-Custom.zip). This independent edition by **MythrynOS** builds on **Jeomon George’s [Windows-MCP](https://github.com/CursorTouch/Windows-MCP)** under the [MIT license](LICENSE.md). It adds window-scoped state, batched desktop actions, local OCR and configuration export.

Extract the archive to a stable path on Windows. Install uv and PowerShell 7, run `Install.cmd`, then merge the matching snippet from the generated folder into your local stdio client. Check that `tools/list` includes `WindowState` and `Batch`. Only connect trusted clients. Desktop input has real effects and screenshots may be sent to your model. Starting with 1.0.1, generated profiles request administrator access through gsudo when connecting. Setup downloads and verifies gsudo 2.6.1 if needed. Approve Windows prompts yourself. Use `Install.cmd --standard` to inherit client permissions instead. Regenerate and merge the entry to update older installations.

Drag is not supported on XAML shell surfaces such as Start menu tiles and pinned taskbar buttons. Check the result before continuing.
