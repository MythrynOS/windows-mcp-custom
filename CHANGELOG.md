# Windows-MCP Custom

## 1.5.1 · Esc 锁自动解锁

[最新发行版](https://github.com/MythrynOS/windows-mcp-custom/releases/latest)

- 按实体 Esc 急停后，控制锁 10 秒后自动解锁，不再无限期停留在 `esc_paused`；自动解锁不恢复被取消的旧任务，解锁后只执行用户新发起的任务。物理确认加 review 清单的提前清锁路径保留。

## 1.5.0 · 通用稳定性与精确点击升级

[最新发行版](https://github.com/MythrynOS/windows-mcp-custom/releases/latest)

- 协作控制显示默认开启：`custom/settings.json` 默认 `WINDOWS_MCP_CONTROL=true` + `WINDOWS_MCP_COOPERATIVE=1` 并随 `Install.cmd` 生成的配置片段导出；默认 6 工具。裸启动 `serve` 仍是旧版 23 工具界面，请勿使用，旧配置需重新导出替换。
- 中断自动续跑（等待空闲后从断点继续，Esc 绝不恢复）、控制空闲释放可配置（`WINDOWS_MCP_CONTROL_IDLE_RELEASE`，默认导出 120 秒）。
- 精确点击：真实点击轨迹与停留、菜单项真实点击、`visual_click` 裁剪复核、`verify_effect` 点击后验证、UIA 命中名称校验（填充/字体颜色、最大化/还原、色盘颜色）。
- 新 Batch 能力：`maximize_window`、模板匹配三件套（`capture_template`/`wait_template`/`click_template`，只存内存）、`hover`、步骤级 `on_error: "skip"`。
- 通用修复：弹出层先关、裸字母守卫、前台检测误判、模态对话框拦截（`allow_dialog`）、skip 状态校验、折叠组/广告面板恢复指引。

## 1.4.1 · 视觉优先自动引导补丁

[最新发行版](https://github.com/MythrynOS/windows-mcp-custom/releases/latest)

- 当本机已配置并启用快视觉小脑时，MCP 启动自动向全局 `instructions` 与 `Batch` 描述注入中/英文「视觉优先」策略，让所有客户端在任意新会话中自动优先用 `visual_click` / `visual_drag` / `visual_check` 处理自绘图标、色盘、画布与验收（标准控件继续 UIA、表格继续 `paste_grid`/`read_cells`）；未配置时零改动，保持默认纯本地行为。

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
