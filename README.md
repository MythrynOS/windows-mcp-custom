# Windows-MCP Custom

**[下载最新版 Windows-MCP-Custom.zip](https://github.com/MythrynOS/windows-mcp-custom/releases/latest/download/Windows-MCP-Custom.zip)**　·　[校验值](https://github.com/MythrynOS/windows-mcp-custom/releases/latest)　·　[版本记录](https://github.com/MythrynOS/windows-mcp-custom/releases)　·　[AI 安装说明](AGENTS.md)　·　[English](#english)

Windows 桌面自动化的非官方增强版。基于 [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP)，原作者 **Jeomon George**，增强版由 [@MythrynOS](https://github.com/MythrynOS) 维护。保留[原始 MIT 许可证](LICENSE.md)，详见[来源与改动](NOTICE.md)。

### 1.4.0 更新

- **新增可插拔「免费快视觉小脑」（可选，零侵入）**：内置 [Setup-Vision.cmd](Setup-Vision.cmd) 10 秒向导与本机共享私密配置（`%USERPROFILE%\.windows-mcp\vision.toml`，绝不入库）。开启后 `Batch` 自动透出 `[Vision=ON]`，支持零落盘 `visual_click` / `visual_drag` / `visual_check`（默认适配免费魔搭 ModelScope `Qwen/Qwen3.8-Flash-Next` + `Qwen/Qwen4-35B-A3B` 自动热备，也兼容智谱、百炼、本地 Ollama 及任意 OpenAI 兼容视觉接口）。**不仅能大幅减少截图读图等待，更重要的是显著提升自绘控件、色盘、极小图标与视觉验收的完成质量**；对无视觉或视觉较弱的 AI 模型提升尤为明显。不配置时自动保持默认纯本地模式，零额外开销。
- **底层提速与消除高频误拦截**：常规步间优化至 `120ms`、`auto` 扫描压缩至 `0.25s`；修复开启 pipeline 时同窗口切页改标题误报 `[FOCUS_CHANGED]`；修复 `select_cell(sheet=...)` 跨表跳转漏表名、表格单元格 `paste(clear=true)` 误全选整表、自绘黑窗/终端静态只读值触发 `[PASTE_MISMATCH]`、资源管理器文件行双击被拦截，以及多个完全同名窗口 `[WINDOW_AMBIGUOUS]` 死锁（优先锁定当前前台窗口）。
- **延续 1.3.x 稳定底座**：精简 6 工具 Batch-First 入口、实体 `Esc` 急停与自动解锁、`read_ocr` 纯文本读屏、预览图 `100px` 屏幕坐标标尺及弱模型自然别名兼容。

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

## 可选增强：免费快视觉小脑（10 秒配置）

不配置此项也可完整使用全部桌面自动化能力，并照常享受 1.4.0 全部底层提速与稳定性修复。

在自绘界面（如 eNSP、画图、调色板、复杂工具栏）和排版核验场景下，开启快视觉小脑**不仅能用 1–2 秒零落盘识别替代沉重的截图回传轮次，更重要的是大幅提升任务完成质量与点击准确率**——对**纯文本、无视觉或视觉较弱的 AI 模型**效果尤为显著（对于本身读图极快、原生识图已很强的宿主客户端，可按需开启或保持默认纯本地模式）。

安装完成后，双击根目录的 **`Setup-Vision.cmd`**（或运行 `.\custom\setup-vision.ps1`）：

1. 选择预设（推荐 `[1]` 魔搭 ModelScope，0 元每日免费额度、国内直连，默认 `Qwen/Qwen3.8-Flash-Next` + `Qwen/Qwen4-35B-A3B` 自动热备；也支持智谱免费 `glm-4v-flash`、阿里云百炼、本地 Ollama 或任意 OpenAI 兼容视觉接口）。
2. 粘贴访问令牌（魔搭获取页：[访问令牌](https://www.modelscope.cn/my/myaccesstoken)，需完成邮箱验证并绑定阿里云账号），脚本会自动保存到本机私密目录 `%USERPROFILE%\.windows-mcp\vision.toml` 并现场测通。
3. **一次配置，本机所有 AI 客户端（Antigravity / Codex / Cursor / Claude / DSH）自动共享**，绝不写入仓库或导出配置片段。重载 MCP 后返回自动带上 `[Vision=ON]`；随时可再次运行 `Setup-Vision.cmd` 切换模型或选 `0` 关闭。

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

[Download the latest Windows-MCP Custom ZIP](https://github.com/MythrynOS/windows-mcp-custom/releases/latest/download/Windows-MCP-Custom.zip). This independent edition by **MythrynOS** builds on **Jeomon George’s [Windows-MCP](https://github.com/CursorTouch/Windows-MCP)** under the [MIT license](LICENSE.md). It adds window-scoped state, batched desktop actions, local OCR, optional pluggable fast vision (`visual_click` / `visual_drag` / `visual_check` via `Setup-Vision.cmd`), and configuration export.

Extract the archive to a stable path on Windows. Install uv and PowerShell 7, run `Install.cmd`, then merge the matching snippet from the generated folder into your local stdio client. Optionally run `Setup-Vision.cmd` to configure a free OpenAI-compatible vision model (stored locally in `%USERPROFILE%\.windows-mcp\vision.toml`, shared across clients, never committed) for higher click accuracy and faster visual checks on custom-drawn UIs—especially helpful for text-only or weaker-vision models. Check that `tools/list` includes `WindowState` and `Batch`. Only connect trusted clients. Desktop input has real effects and screenshots may be sent to your model. Starting with 1.0.1, generated profiles request administrator access through gsudo when connecting. Setup downloads and verifies gsudo 2.6.1 if needed. Approve Windows prompts yourself. Use `Install.cmd --standard` to inherit client permissions instead. Regenerate and merge the entry to update older installations.

Drag is not supported on XAML shell surfaces such as Start menu tiles and pinned taskbar buttons. Check the result before continuing.
