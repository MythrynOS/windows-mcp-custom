# Windows-MCP Custom

## 1.4.0 · 快视觉小脑与跨软件稳定性升级

[最新发行版](https://github.com/MythrynOS/windows-mcp-custom/releases/latest)

- 新增可选、零侵入「快视觉小脑」（`visual_click` / `visual_drag` / `visual_check`）与 10 秒交互向导 `Setup-Vision.cmd`（配置存于 `%USERPROFILE%\.windows-mcp\vision.toml`，全客户端共享且不入库；支持免费魔搭 ModelScope `Qwen/Qwen3.8-Flash-Next` + `Qwen/Qwen4-35B-A3B` 自动热备、智谱、百炼、Ollama 及任意 OpenAI 兼容视觉接口）。显著提升自绘界面点击精度与视觉验收质量，对无视觉或弱视觉模型尤为明显；未配置时自动保持默认纯本地模式。
- 底层提速与减障：默认步间调至 `120ms`、`auto` 扫描限时压至 `0.25s`；修复开启 pipeline 时同窗口切页改标题误报 `[FOCUS_CHANGED]`、`select_cell(sheet=...)` 跨表跳转漏表名、表格单元格 `paste(clear=true)` 误全选整表、自绘终端静态只读值触发 `[PASTE_MISMATCH]`、资源管理器文件行双击被拦截及完全同名多窗口 `[WINDOW_AMBIGUOUS]` 死锁。
- 安装脚本（`Install.cmd` / `custom/setup.ps1`）与 `AGENTS.md` 补充可选快视觉配置提示，`Batch` 就绪时自动透出 `[Vision=ON]`；操作技能补充残留浮层及时收起规范。

## 1.0.0 · 首个独立发行版

[首版下载](https://github.com/MythrynOS/windows-mcp-custom/releases/download/custom-v1.0.0/Windows-MCP-Custom.zip) · [最新发行版](https://github.com/MythrynOS/windows-mcp-custom/releases/latest)

- 基于 CursorTouch/Windows-MCP 的 0.9.1 代码线，保留原作者署名和 MIT 许可。
- 新增 WindowState 与 Batch。支持增量状态、控件编号、窗口匹配、UIA 和系统 OCR、局部截图、步骤配方、焦点校验及 Esc 急停。
- 支持 DSH、通用 JSON、VS Code 和 Codex 的本机 stdio 配置导出，管理员模式由使用者主动选择。
- 提供 Install.cmd、AI 安装入口、版本信息与独立 SHA-256 校验文件。

下载包包含源码和安装脚本。Python、依赖包、uv、PowerShell 7 及可选的 gsudo 均不随包分发。
