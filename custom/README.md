# 个人私有 Windows-MCP 优化仓库

基于 [`CursorTouch/Windows-MCP`](https://github.com/CursorTouch/Windows-MCP)（MIT 协议），用于长期稳定地控制 Windows 桌面软件，同时保证：

- **仓库完全私有**（不会公开你的个人配置、黑名单或定制脚本）。
- **零侵入跟随作者更新**：`main` 分支与上游 `upstream/main` 保持 100% 一致；你的所有配置与脚本放在独立的 `custom/` 目录及 `custom` 分支里，同步作者新版时基本**零冲突、不用重新优化**。
- **跨电脑 / 跨客户端通用**：换电脑或重装系统后一键恢复；任何支持 MCP（`stdio`）的客户端（Antigravity、Codex、Claude Desktop、Cursor、VS Code、dsh 等）都能共用同一个 `windows-mcp.exe`。

## 目录说明

- `custom/settings.json`：共享优化配置（不含任何用户名、盘符或密钥）
- `custom/settings.local.json`：本机专属覆盖配置（已在 `.gitignore` 中忽略，不会提交到 Git）
- `custom/setup.ps1`：一键安装/修复 `.venv` 环境并写入 Antigravity 配置（UTF-8 无 BOM，自动备份）
- `custom/sync-upstream.ps1`：一键拉取作者新版更新并 rebase `custom` 分支

## 默认启用的零侵入优化

| 配置项 | 默认值 | 作用 |
| :--- | :--- | :--- |
| 直连 `.venv\Scripts\windows-mcp.exe` | 自动 | 绕过 `uvx` / `uv` 包装层，大幅加快启动速度，且清理 `uv\cache` 不会误删 |
| `ANONYMIZED_TELEMETRY` | `"false"` | 关闭 PostHog 匿名遥测（连 `posthog` 库都不会导入） |
| `PYTHONUNBUFFERED` | `"1"` | 禁用 Windows `stdio` 输出缓冲，减少通信延迟 |
| `WINDOWS_MCP_DISABLE_FLASH` | `"1"` | 关闭截图后的 3.5 秒橙红边框闪烁叠加层 |
| `WINDOWS_MCP_MERGE_WORD_NODES` | `"1"` | 合并 Electron/Chromium 拆碎的单个中文 `Word` 节点，显著减少 `Snapshot` 体积与耗时 |
| `WINDOWS_MCP_MAX_TREE_ELEMENTS` | `"350"` | 限制 UIA 树单次采集节点数（上游默认 500），避免大列表卡死 |
| `WINDOWS_MCP_UIA_CONNECTION_TIMEOUT_MS` | `"1200"` | UIA 连接超时（上游默认 2000ms） |
| `WINDOWS_MCP_UIA_TRANSACTION_TIMEOUT_MS` | `"2500"` | UIA 单次调用超时（上游默认 5000ms） |
| `WINDOWS_MCP_CONTROL` | `"false"` | 关闭默认防抢鼠标指示器层（实测首次接管从 2.2～5.7s 降至 **53ms**，消除 `CONTROL_PREEMPTED`；如需恢复提示框改为 `"true"`） |
| `WindowState` 工具（`src/windows_mcp/tools/window_state.py`） | 内置 | 窗口绑定 + 同进程弹窗/菜单合并矩形 + 增量 UIA 树 Diff（含 `selected` 选中态）+ `wait_settled` 异步稳定等待 + `[#idx]` 控件缓存 + 可选 ≤9.2KB 自适应内联截图 |
| `Batch` 工具（`src/windows_mcp/tools/batch.py`） | 内置 | 单次 MCP 调用执行多步操作（兼容 `op`/`action`、`window` 自动绑定窗口矩形、`return_state` 动作+增量 Diff 合一、`wait_settled` 等加载稳、`click_idx`/`click_text`/`wait_text`、`invoke_text`/`expand_text`/`set_value` UIA 原生直调、`if_text`/`while_not_text` 有界控制流与 `safe_margin_bottom`、`recipe`/`save_recipe`/`recipe_action` 可随时覆盖的本机配方） |
| `recipes` 模块（`src/windows_mcp/desktop/recipes.py`） | 内置 | 本机独立目录 `%LOCALAPPDATA%\windows-mcp\recipes`（不入 Git 防泄漏隐私）；支持 `{{var}}` 参数化、同名覆盖 `version+1`、失败自动附带最新 Diff 接管修复 |
| `text_finder` + `Esc` 急停（`src/windows_mcp/desktop/text_finder.py`） | 内置 | UIA 优先（含 `Invoke`/`SelectionItem`/`ExpandCollapse`/`Toggle`/`Value` 原生 Pattern 直调）+ Windows 自带离线中文 OCR（零新依赖）；执行中按物理 **`Esc`** 立即松开按键并退出屏幕控制（返回 `[ESC_ABORT]`） |
| `windows-desktop-fast` 技能（`custom/skill/`） | 自动安装 | 按需渐进式加载，主对话直用 `Batch` + `click_text` + 内联图（不派子代理，`setup.ps1` 自动同步） |
| `WINDOWS_MCP_EXCLUDE_PROCESSES` | `""` | 后续遇到 UIA 卡死的软件，直接填入进程名（逗号分隔）跳过其树解析 |
| `excludeTools` | `[]` | 如需隐藏与终端重叠的工具，可填 `["PowerShell", "FileSystem", "Registry", "Process"]` |

## 常用操作

### 1. 换电脑或重装 C 盘后恢复

```powershell
# 1) 确保已安装 Git、uv，并登录 GitHub（gh auth login）
git clone https://github.com/hufeiy/windows-mcp-custom.git D:\Tools\Windows-MCP
cd D:\Tools\Windows-MCP
git remote add upstream https://github.com/CursorTouch/Windows-MCP.git
git remote set-url --push upstream no_push
git checkout custom

# 2) 一键安装环境并写入 Antigravity 配置
.\custom\setup.ps1
```

如果只是重装了 C 盘而 D 盘仓库还在，只需直接跑最后一行 `.\custom\setup.ps1` 即可。

### 2. 作者更新后同步新版（不丢优化）

```powershell
cd D:\Tools\Windows-MCP
.\custom\sync-upstream.ps1 -Push
```

> 安全说明：`upstream` 的 push 地址已被设为 `no_push`，不会误推到作者仓库。`main` 分支永远只做快进同步，`custom` 分支 rebase 到最新 `main` 后仅用 `--force-with-lease` 推到你自己的私有库。

### 3. 给 Codex / Cursor / Claude Desktop 等其他客户端共用

```powershell
.\custom\setup.ps1 -SkipWriteConfig -SkipInstall -PrintSnippets
```

把打印出来的对应片段粘贴到目标客户端配置文件即可（注意：**不要让两个 AI 客户端同时操作桌面**）。
