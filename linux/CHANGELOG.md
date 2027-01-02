# Linux-MCP Custom · 变更记录（linux/ 目录）

> 版本号与主仓库 Windows 版对齐：本文件记录 Linux 移植线。当前功能代际 = Windows 1.5.0。
> 所有「实测」均为本机（Arch + Hyprland 0.57.2 + Wayland，1920×1080，2x 缩放）真机数据。

## linux-v1.6.4 · 2027-01-02（静默放置消除启动/切换焦点抢占 + 多进程并发自动隔离 + soak 清理加固）

v1.6.3 让隔离桌面默认生效，但启动/切换仍需先聚焦宿主上的 `LMCP-AI-*` 离屏输出/工作区再恢复宿主焦点，实测会短暂抢占宿主 focused monitor/activeworkspace（约 0.3–0.6s）。本轮改为全程不触碰宿主焦点的静默放置，并补齐多进程并发自动隔离验证与测试脚本清理。

### 一、静默放置（`session.py`）

1. **静默切换离屏工作区**：新增 `_set_headless_workspace_silent()`，通过 Hyprland Lua `mon:set_workspace(...)` 直接设置 `LMCP-AI-*` 离屏输出的当前工作区并轮询校验；不聚焦该输出/显示器、不改变宿主 `activewindow`/`activeworkspace`/`focused monitor`。`_switch_impl` 只调用它切换命名会话；失败返回错误且不改变活动会话/状态。
2. **隐藏窗口规则 + 显式移动**：`_start_impl` 先在当前聚焦的真实显示器上选非活动隐藏工作区（`900000 + pid%100000*8 + slot`，避开已有工作区），用临时 `hl.window_rule`（匹配 `^(aquamarine|Hyprland)$`、`monitor=当前真实显示器`、`workspace=隐藏工作区`、`no_initial_focus/no_focus/focus_on_activate=false/float=true`）让嵌套 Hyprland 窗口静默落在隐藏工作区；找到宿主窗口后立即 `set_enabled(false)` 移除规则，再用显式 `window=address:...` 的 float/resize/move（`follow=false`）移到离屏输出目标工作区并校验 `_client_on_output` + workspace。
3. **全程不 focus / 不 restore**：移除旧 `_focus_headless_workspace` / `_focus_headless_with_retry` / `_restore_active_workspace` / `_restore_host_focus`；启动/切换/失败清理不再调用任何 focus/restore dispatch。失败时只终止嵌套进程、清 runtime、禁用规则、移除离屏输出，并在已有活动会话时静默切回其工作区（`_restore_active_output_workspace`），绝不把窗口留在用户显示器，也不触碰宿主焦点。start 响应新增 `host_focus_untouched: true`。
4. **兼容性**：需要 Hyprland Lua API `window_rule` 与 `mon:set_workspace`（本机 Hyprland 0.57.2 验证）；API 不可用时 fail-closed 返回错误，不退回抢焦点路径。

### 二、并发与测试加固

- `bench/bench_mcp.py` 新增焦点稳定性断言：`desktop_session start keeps host focus`、`auto-isolate start keeps host focus`、`multi-session start/switch keeps host focus`、`multi-process auto-isolate concurrent`（隔离外层内 3 个 MCP 进程并发自动隔离，各自唯一 `LMCP-AI-*` 输出与工作区，外层焦点不变，结束后外层显示器恢复且无 `LMCP-AI-*` 残留）。
- `bench/soak_mcp.py`：`mkdtemp` 后的清理移入 `finally`（MCP 启动失败也不残留 workdir）；`temp_entries()` 覆盖 `lmcpai*` / `lmcp-soak-*` / `lmcp-bench-*`。
- `selftest.py`：更新会话失败回切故障注入为静默切换 helper 失败路径；新增「静默放置与隐藏窗口规则（v1.6.4）」检查 helper 不调用 focus dispatch、错误返回 False、隐藏/隔离工作区不冲突。

### 三、验证

- `selftest` **38/38 PASS**。
- quick `bench_mcp.py --quick` **60.5s / 26 checks PASS**（含新增焦点稳定性检查）。
- 完整 `bench_mcp.py` **102.6s / 35 checks PASS**（含 `multi-process auto-isolate concurrent` 与全部焦点稳定性断言，宿主仅 `HDMI-A-1`、无残留）；`soak_mcp.py --iterations 60 --session-churn 4` **27.4s / 20 checks PASS**（churn 4 轮、foot 存活、宿主仅 `HDMI-A-1`、无进程/临时目录残留、RSS 收敛）。
- **Capy 端到端**：清理旧 MCP 子进程后新进程 PID 1370579；`desktop_session(status)` 返回 `auto_isolate:true, host_opt_in:false`；真实调用 `desktop_state` 自动启动隔离会话（`active:true, mode:isolated, hidden_on_host:true, headless_output:LMCP-AI-1370579, workspace:565632`），全程每 20ms 轮询宿主焦点仅见 `capy/ws 4/HDMI-A-1` 无变化；`desktop_session(stop, all=true)` 后宿主恢复仅 `HDMI-A-1`、无残留。
- **DSH**：活动 profile 仍只有 `mcp-linux-desktop` 且 `LINUX_MCP_AUTO_ISOLATE=1`；重写 profile 触发 DSH 于 22:44:18 重启 MCP 子进程（PID 1366024，晚于 22:42:56 部署代码；日志 22:44:20 启动 `linux-desktop`）；同一二进制/env 的本地 stdio 验证 22 tools/instructions/status 通过（未在 DSH 会话里直接发工具调用，避免打扰用户会话）。
- **多进程并发与资源**：Capy 按线程/回合 spawn 多个 MCP 子进程（重启前 4 个）；空闲进程 RSS 约 5MB，未调用桌面工具不启动嵌套 Hyprland；完整 bench 的 3 进程并发自动隔离检查通过（各自唯一 `LMCP-AI-*` 输出/工作区、外层焦点不变、stop 后清空）。

## linux-v1.6.3 · 2027-01-02（默认隔离桌面门控 + 宿主 opt-in；Capy/DSH 默认不再触碰宿主界面）

用户反馈：控制电脑时仍有时会控制到自己的界面/无法操作电脑，怀疑 Capy 加载了别的控制端。排查确认 Capy 仅配置一个控制 MCP（key `linux-desktop`，stdio 命令指向本仓库部署二进制，22 tools），DSH 活动 profile 也只有 `mcp-linux-desktop`；根因是隔离桌面一直是显式 opt-in：新线程/新 MCP 进程默认处于 host 模式，模型不主动调用 `desktop_session(start)` 时所有工具直接操作宿主桌面。

### 一、默认隔离门控（`server.py` / `session.py`）

1. **`_DefaultIsolationMiddleware`**：除 `desktop_session` 与 `vision_status` 外，工具调用前若 `auto_isolate_enabled()` 为真、当前无活动隔离会话且未显式 `host_opt_in`，则在 `asyncio.to_thread` 中调用 `session.start()` 自动启动隔离会话，再执行工具；后续调用复用会话。
2. **fail-closed**：自动启动失败（用户正在操作触发协作守卫、未安装 Hyprland 等）时返回 `[ISOLATION_REQUIRED]`（`isolation:"required"`、`auto_start` 诊断，用户活动时附 `aborted/abort_reason=user_interrupted`），**不执行**原工具，绝不回退宿主桌面。
3. **宿主 opt-in 与状态**：`_switch_impl("host")` 设置 `_HOST_OPT_IN=True`；`_start_impl` 与切换到命名会话清除；`stop` 不设置 opt-in（下一次桌面工具仍自动隔离）。`status()` 新增 `auto_isolate`、`host_opt_in`；新增 `auto_isolate_enabled()`（`LINUX_MCP_AUTO_ISOLATE` 默认 `1`，`0/false/no/off` 关闭）与 `host_opt_in()`。
4. **instructions/docstring**：MCP instructions 与 `desktop_session` docstring 改为「隔离桌面默认启用，直接调用桌面工具即可自动进入；仅用户明确要求操作宿主桌面时用 `desktop_session(action='host')`；stop 后下一次工具仍自动隔离」。
5. **DSH/Capy 配置**：DSH 活动 profile 的 `mcp-linux-desktop` 增加 `env: LINUX_MCP_AUTO_ISOLATE: "1"`；Capy 仅有一个控制 MCP（cached `listServer` 仅 `linux-desktop`），部署后新 MCP 进程默认自动隔离。同时修复 selftest 模板匹配改为固定截取主显示器 `0,0,1280,720`，避免宿主存在额外 `HEADLESS-*` 输出时 grim 区域不相交；测试期间宿主出现的外部 `HEADLESS-2`（无窗口，来源未完全定位）已移除。

### 二、验证

- `selftest` **37/37 PASS**（新增「默认隔离桌面门控（v1.6.3）」：默认开启、`LINUX_MCP_AUTO_ISOLATE=0/false` 关闭、显式 host opt-in、status 字段；模板匹配固定主显示器区域）。
- 定向 `test_auto_isolate.py`（`~/.capy/work/auto_isolate_result.json`）：PATH=/nonexistent 时 fail-closed 返回 `[ISOLATION_REQUIRED]` 且未执行 `desktop_state`；在隔离外层会话内启动第二个 MCP 进程：`desktop_session status` 初始 `mode=host, auto_isolate=true, host_opt_in=false`；首次 `desktop_state` 自动启动内层隔离会话 `active=true, mode=isolated`，第二次调用复用同一 pid；`stop` 回 host；显式 `host` 后 `host_opt_in=true`，后续 `desktop_state` 保持 host 不再自动启动；外层 stop 后宿主干净。
- `bench_mcp.py --quick` **48.9s / 24 checks PASS**（新增 `default auto-isolate gate`、`auto-isolate fail-closed`；原有 Calc/OCR/a11y/终端检查全过）；完整 `bench_mcp.py` **69.2s / 31 checks PASS**（含新增 `default auto-isolate gate`、`auto-isolate fail-closed` 及原有全部 Calc/OCR/a11y/终端/多会话检查，宿主仅 `HDMI-A-1`、无残留）；`soak_mcp.py --iterations 60 --session-churn 4` **43.7s / 20 checks PASS**（churn 4 轮、foot 存活、宿主仅 `HDMI-A-1`、无进程/临时目录残留、RSS 收敛）。
- 部署为 1.6.3；重启 DSH/Capy MCP 进程后验证 `desktop_session(status)` 返回 `auto_isolate: true, host_opt_in: false`、instructions 含默认隔离说明，宿主仅 `HDMI-A-1`。

## linux-v1.6.2 · 2027-01-02（LibreOffice Calc 表格动作 select_cell / paste_grid / read_cells）

按 v1.6.1 复盘继续推进：落地 LibreOffice Calc 表格动作（`calc.py` + MCP 工具 + batch 动作），并解决启动竞态/焦点/Tip of the Day 与粘贴校验可靠性问题。

### 一、Calc 表格动作（`src/linux_mcp/calc.py` / `server.py` / `batch.py`）

1. **`select_cell(cell, sheet?, window?)`**：通过 Calc Name Box（`Ctrl+Shift+F5`）+ wtype 输入归一化引用（`A1` / `A1:D4` / `Sheet2.A1` / `'My Sheet'.A1` / `Sheet2!A1`），支持单区域定位；无效引用返回 `[CALC_REF_INVALID]`，阻塞对话框返回 `[CALC_DIALOG]`。
2. **`read_cells(cells|range, sheet?, window?)`**：`cells` 支持最多 64 个地址列表或地址/区域字符串，`range='A1:D4'` 为区域别名；选中后 `Ctrl+C` 读取显示值 TSV 并解析；返回与请求区域同形状 `rows` 二维数组（`_fit_grid` 对尾部空行/列/全空补齐为 `""`），地址列表额外返回 `cells` 映射；保存并尽量恢复原文本剪贴板。
3. **`paste_grid(start, rows, sheet?, pad_rows?, verify?, window?)`**：校验二维数组（1–1000 行、1–256 列、≤10000 格；默认拒绝不等宽，`pad_rows=true` 空白补齐；单元格仅 str/int/float/bool/None，拒绝制表符/换行/NUL），生成 TSV 写入剪贴板后 `Ctrl+V` 粘贴；多行粘贴自动处理 `Text Import` 对话框（Return 接受默认 Tab/UTF-8）；粘贴后读回显示值校验（≤500 格全量，>500 抽样 16 格；公式仅核对结果非空且非错误），不一致返回 `[GRID_UNVERIFIED]` 且不自动重贴。
4. **batch 支持**：`batch` 新增同名动作及归一化别名（`range`/`address`/`target`、`data`、`addresses` 等），纳入 `_USER_GUARDED_OPS` 受协作守卫/Esc 急停保护；`server.py` instructions 与工具 docstring 同步。

### 二、竞态与焦点加固（`calc.py` / `input.py` / `session.py` / `selftest.py` / `bench_mcp.py`）

1. **启动就绪握手**：真机高负载测试发现 Calc 主窗口出现时 UI 可能尚未就绪，且 `Tip of the Day` 会延迟数秒弹出并抢焦点，直接发 Name Box 键可能把引用文本写进单元格（曾把 `A1` 从 `Name` 改成 `A1:C5`）。现在首次操作某 Calc 窗口先发送无害 `Ctrl+H`（Find and Replace）探测，检测到对话框后 Escape 关闭并保持 0.5s 安静期，同时按窗口地址等待 `Tip of the Day` 真正消失；探测至少间隔 1.2s 避免排队重复对话框；超时返回 `[CALC_NOT_READY]` 不发送表格输入；其他阻塞对话框返回 `[CALC_DIALOG]`。首次握手结果按窗口地址缓存，后续操作不再重复。
2. **粘贴校验改用键盘扩选**：粘贴后活动单元格为左上角锚点，验证不再经 Name Box 重新选区（曾出现焦点竞态把 `Sheet1.K1:L1` 写入 K1）；新增 `input.key_repeat(name, count)`（单次 wtype 调用重复按键），用 `Shift+Right`/`Shift+Down` 扩展出 `nrows × ncols` 选区后 `Ctrl+C` 读回。
3. **虚拟输出过滤**：测试期间宿主出现外部 `HEADLESS-1` 输出（FreeRDP 全屏窗口在其工作区 1021；来源未完全定位），旧 `session._start_impl` 只排除 `LMCP-AI-*`，会误把 `HEADLESS-1` 当宿主显示器 `host_monitor`。现新增 `_is_virtual_output()` 同时排除 `HEADLESS-*`；已手动将 FreeRDP 窗口移回工作区 4/HDMI-A-1 并移除该输出。bench 改为以启动前显示器清单为基线，selftest 模板匹配按截图实际尺寸裁剪区域以兼容多显示器。
4. **边界**：仅支持 Calc 主窗口、单区域；操作会改变活动表/选区；非文本剪贴板无法恢复；读回显示值不校验公式原文；无效引用可能留下无标题错误框；首次向导等阻塞对话框不自动关闭。大表（>500 格抽样 16 格）、1000 行/10000 格与含引号/换行单元格未做真机大样本验证。

### 三、验证

- `selftest` **36/36 PASS**（新增「Calc 表格解析/TSV/校验（v1.6.2）」；`_session_guard_v157` 增加虚拟输出过滤断言；模板匹配按截图尺寸裁剪）。
- 定向 Calc（隔离会话 + 临时 profile + 标准库生成 xlsx）：`select_cell B3` 0.57s；`read_cells A1:C3` 0.42s；`read_cells` 列表 0.36s；`paste_grid` 2×2 **1.04–1.11s**（`verified=true, checked=4`，原剪贴板 `CLIP-OLD` 恢复）；公式粘贴 `formula_cells=1`；`My Sheet` 1×1 粘贴 **1.06s**；`pad_rows=true` 通过；不等宽 2–4ms 报错；batch select+read+paste 2.4s 通过；无效 sheet 返回 `[CALC_REF_INVALID]`；空区域 `D1:F3` 返回 3×3 空串、`A1:C5` 补齐 5 行；启动探测失败场景修复后多次立即读取返回正确数据、`A1` 不再被污染（首次操作含握手 1.6–4.7s，高负载下偶发 ~10s）。
- `bench_mcp.py --quick` **39.8s / 22 checks PASS**（新增 6 项 Calc 检查：launch LibreOffice Calc、read_cells、paste_grid verified、read back、带空格 sheet 粘贴/读取、batch select+read）；完整 `bench_mcp.py` **56.6s / 29 checks PASS**（宿主高负载：`calc_read_cells` 1715.9ms 首次、`calc_paste_grid` 1142.2ms、`calc_read_pasted` 438.4ms、`calc_paste_spaced_sheet` 1057.7ms、`calc_read_spaced_sheet` 441.9ms、`calc_batch` 964.4ms；宿主显示器基线/恢复 `['HDMI-A-1']`）。
- `soak_mcp.py --iterations 60 --session-churn 4` **33.9s / 20 checks PASS**（churn 4 轮全过、foot 存活、宿主仅 `HDMI-A-1`、无临时目录/进程残留、线程 4→4）。
- 版本同步部署为 `1.6.2`；旧 MCP 进程重启后验证新版本。

## linux-v1.6.1 · 2027-01-02（OCR 语言快路径/多语言预热 + 会话聚焦原子化 + soak 稳定性）

按上一轮复盘的可优化点推进：OCR 语言快路径与多语言预热、多会话失败回切故障注入与 soak 稳定性；同时评估 Calc/Excel UNO 通道（本轮暂不落地表格动作）。

### 一、OCR 语言快路径与多语言预热（`ocr.py` / `server.py`）

1. **`read_ocr(lang=...)`**：新增可选 `lang` 参数并透传到 `ocr.ocr_lines`，返回实际使用的 `lang`；纯英文/ASCII 界面传 `lang="eng"` 走单模型快路径，纯中文可传 `lang="chi_sim"`，默认仍为 `chi_sim+eng`。`ocr.normalize_lang()` 校验语言格式（`^[a-z0-9_]+(\+[a-z0-9_]+)*$`）与 tessdata 可用性，非法/缺失语言毫秒级返回明确错误；`_lang_for_query` 也复用校验与回退。
2. **多语言预热**：`prewarm_langs()` 返回默认主语言 + `eng`（显式 `LINUX_MCP_OCR_LANGS` 时只预热配置语言）；新增 `prewarm_many()` 顺序预热、单个失败不影响其余；`prewarm_async()` 改为预热 `['chi_sim+eng', 'eng']`。默认不预热独立 `chi_sim` 以省内存（实测冷加载 87.3ms / +42MB RSS，按需加载即可；`eng` 预热 63.3ms / +14.4MB RSS）。
3. **实测**：
   - 定向 dense 终端（隔离 foot，MCP stdio）：默认 `chi_sim+eng` **1155.2ms** / 27 行；`lang="eng"` **408.5ms** / 27 行（约 **2.8×**）；`lang="chi_sim"` 916.9ms / 8 行（行合并、英文识别略差）；非法 `lang="bad;lang"` 1.5ms 报错；缺失 `nope_lang` 2.0ms 报错并列出可用语言。
   - 完整 `bench_mcp.py`（多次运行）：dense foot 首次默认 **1007.7–1208.7ms**、同图缓存 **59.4–61.1ms**、`lang="eng"` **392.9–429.1ms**；区域 OCR 首次 133.1–148.6ms / 缓存 12.9ms（随宿主负载波动）。
4. **边界**：`eng` 会把中文识别成拉丁乱码，仅适用于确认纯英文/ASCII 的界面；缓存仍按 PNG 字节哈希，光标闪烁导致整窗 miss 的问题未用启发式规避（避免返回过期文字）。

### 二、会话聚焦原子化与失败回切故障注入（`session.py`）

1. **soak 暴露的偶发失败**：首次 soak 运行在 `churn 1 start soak-b` 失败，错误「无法把离屏输出设为当前工作区（hyprctl focus 校验失败）」。根因是旧 `_focus_headless_workspace` 分两阶段（先 focus 离屏显示器、再 focus 工作区），阶段之间无原子性：宿主焦点被抢/异步竞态时，第二阶段可能在宿主显示器上操作或永远无法满足离屏输出校验；且没有重试。
2. **修复**：合并为统一轮询，每轮用单次 `hyprctl eval` 在 compositor 内原子检查当前活动显示器：当前不是离屏输出时只聚焦离屏输出；确认是离屏输出后才以 `on_current_monitor = true` 切目标工作区；旧版 Hyprland 无 `eval` 时回退 `dispatch`。外层新增 `_focus_headless_with_retry` 再试一次；`start`/`switch` 失败返回带 `focus_debug`（最后观测的 focused/active_workspace）便于诊断。
3. **故障注入测试**：`selftest` 新增「会话失败回切故障注入（v1.6.1）」，用 mock 验证 `_restore_active_workspace` 聚焦旧会话输出/工作区、focus 异常被吞、`switch` 失败调用回切且 `_ACTIVE_NAME`/`_STATE` 不变；另新增「OCR 语言快路径与多语言预热（v1.6.1）」。
4. **高负载 `ensure_window` 加固**：一次宿主高负载（同时运行 Windows VM + ffmpeg，load≈10）下的完整基准中 `force_type_cjk` 偶发绑定窗口失败且只返回 `绑定窗口失败: None`（未完全定位单一根因，推测 hyprctl 响应变慢/聚焦延迟）；`dstate.ensure_window` 改为 2.5s 截止时间/最多 30 次重试、捕获 hyprctl 异常，失败时返回当前活动窗口诊断（class/address）；bench `run_case` 记录 batch error。高负载下复测完整基准 44.3s/22 checks 全 PASS，未再复现。

### 三、soak 稳定性测试（`bench/soak_mcp.py`）

1. 新增 soak 脚本：隔离会话内启动 foot，重复 `desktop_state`/`window_state`/`clipboard_set`/`clipboard_get`/`screenshot`/区域 OCR，每 5 轮做一次输入落盘、每 10 轮做整窗 OCR（默认与 `lang=eng` 交替），随后做多会话 start/switch/stop churn；记录各操作 p50/p95/max、错误、MCP 进程 RSS/线程数、宿主显示器/进程/临时目录残留，失败退出码非 0。
2. **实测**：修复后 `--iterations 60 --session-churn 4` 全 PASS（28.0s，20 checks）：`desktop_state` p50/p95 14.2/19.6ms；`window_state` 14.2/17.8ms；`clipboard_set` 4.2/6.2ms；`clipboard_get` 3.8/6.3ms；`screenshot` 57.0/67.0ms；`read_ocr_region` 20.8/31.5ms；`input_roundtrip` 295.4/299.3ms（12/12 落盘）；整窗 OCR 默认 p50 522.5ms / `eng` 251.4ms；churn 4 轮全部通过，`foot survives churn`，宿主仅 `HDMI-A-1`，无进程/临时目录残留，线程数 4→4。RSS 在内存吃紧时被内核回收（191.9→81.3MB；另一轮 184.0→220.0MB），不作为单一泄漏判据。

### 四、Calc/Excel 表格动作评估（未落地）

- 本机 `/usr/bin/soffice` = LibreOffice 26.8.3.1；系统 `python3`（3.14）可 `import uno`；项目 `.venv` 是 Python 3.13，无法导入系统 3.14 的 pyuno 扩展；当前无带 `--accept` UNO socket 的 soffice 实例；隔离 profile 启动 Calc 仍出现首次启动向导（`--nofirststartwizard` 实测未消除）。
- 本轮不实现 `select_cell`/`paste_grid`/`read_cells`；现有 Calc 路径继续走「a11y 大表跳过/熔断 + OCR/剪贴板」。后续建议独立设计系统 python3 UNO 子进程桥或先验证 Calc Name Box 的可靠键盘/点击路径。

### 五、验证

- `selftest` **35/35 PASS**（新增 OCR 语言快路径/多语言预热、会话失败回切故障注入）。
- `bench_mcp.py --quick` 17.5s **15 checks PASS**；完整 `bench_mcp.py` 多次 **22 checks PASS**（33.9s；高负载下 44.3s；新增 `read_ocr lang=eng fast path`；原有终端输入/OCR/a11y/多会话检查全过）。
- `soak_mcp.py --iterations 60 --session-churn 4` 28.0s **PASS**（20 checks）；宿主仅 `HDMI-A-1`、无残留。
- 版本同步部署为 `1.6.1`；旧 MCP 进程重启后验证新版本。

## linux-v1.6.0 · 2027-01-02（P2：同进程多命名隔离会话 + 高级 batch 控制流）

按 P2 路线完成两项：同进程多隔离会话（命名/切换/独立停止）与上游 batch 高级流程控制（if_text/while_not_text/expect/await_window/read/yield/switch）。

### 一、同进程多命名隔离会话

1. **`session.py` 多会话架构**：`_SESSIONS` 保存同进程全部存活会话，`_STATE` 指向当前活动会话；`_HOST` 保存宿主原始 env/sig/monitor（第二会话启动/切换时不会被当前隔离 env 污染）；`_ACTIVE_NAME` 记录活动会话名。
   - `start(name=None)`：省略 name 且已有活动会话时保持旧行为（返回当前 status）；指定 name 可启动新会话并切换；首个会话创建共享离屏 headless 输出 `LMCP-AI-<pid>`，后续会话复用同一输出、使用独立工作区（`1000 + pid%100000*8 + slot`）与独立 runtime `/tmp/lmcpai<uid>-<pid>-<slot>`。
   - `switch(name)`：把共享离屏输出切到目标会话工作区并校验，恢复宿主焦点，然后切 `XDG_RUNTIME_DIR`/`WAYLAND_DISPLAY`/`HYPRLAND_INSTANCE_SIGNATURE`；`name="host"` 回到宿主且保留所有隔离会话；`status()` 返回 `name` 与 `sessions` 列表（active/pid/session_id/workspace/runtime_dir/headless_output/size/started_at）。
   - `stop(name=None, all=False)`：停止指定/当前活动会话；宿主模式下省略 name 清理全部存活会话；`all=true` 全部停止；仅当最后一个会话停止时移除共享离屏输出并清理 registry；会话停止后其它会话不受影响。`_atexit_stop` 停止全部会话。
   - registry 升级为 `<pid>.json` 内 `sessions` 字典（兼容读取旧单会话格式）；跨进程 stale 清理按会话逐个杀 runtime、清理 runtime 目录并移除输出；runtime 目录扫描兼容新命名 `lmcpai<uid>-<pid>-<slot>`。
   - `desktop_session` 工具新增 `name`/`all` 参数与 `switch`/`use`/`select`/`host`/`list` action；会话名校验 `[a-z0-9][a-z0-9_-]{0,23}`。
2. **实测（同一 MCP 进程，隔离会话）**：`start default` 4.44s（冷）、`start work` 1.52s；两会话共享输出 `LMCP-AI-1607382`，workspace 60056/60057，runtime 槽 0/1；`switch default` 175ms、`switch host` 3.1ms、`switch work` 147ms；`stop default`（work 仍活动）1.07s，work 随后 `read_ocr` 293ms 仍命中 SESSION-BETA；`stop all` 487ms；宿主仅 `HDMI-A-1`、无残留。基准内多会话检查（start 2/switch/switch host/stop one/stop all/host clean）全部 PASS。

### 二、高级 batch 控制流（`batch.py`）

1. **`if_text`**：`{text, then:[...], else:[...], timeout?, exact?, min_score?, window?, region?}`，a11y 优先/OCR 兜底判断，命中执行 then 否则 else；分支动作以 `depth:1` 平铺追加到执行队列，嵌套深度上限 2、每层最多 30 步。
2. **`while_not_text`**：`{text, steps:[...], max_iters?, check_first?, optional?, wait_between?, ...}`；每轮前检查（`check_first=false` 可先执行 body），body 执行后由 loop_back 标记复检；默认 max_iters=8、上限 20；达上限复检仍未见返回 `[WHILE_TIMEOUT]`，`optional=true` 则正常结束 `found=false`。全部步骤共享同一 bound 与结果队列，受 Esc 急停/协作守卫保护。
3. **`expect`**：等待 `text` 出现且 `absent` 不出现（可只用其一），超时返回 `[EXPECT_TIMEOUT]`；**`await_window`**：只读轮询窗口出现，歧义 `[WINDOW_AMBIGUOUS]`、超时 `[WINDOW_TIMEOUT]`，`focus=true` 时顺便 `ensure_window` 并更新绑定；**`read`**：返回 `lines`/`text`/`source`（a11y 可用优先，否则 OCR，不抢焦点）；**`yield`**：主动暂停整批（`aborted=true, abort_reason="yield", yielded=true, yield_reason=...`，后续步骤不派发）；**`switch`**：归一为 `ensure_window` 别名。
4. **误判修复**：首轮真机 `while_not_text(text="WHILE-OK")` 因 OCR 模糊匹配把已有 `IF-ELSE-OK` 中的 `LSE-OK` 当成命中（score 0.714），提前结束循环；控制类文字判断默认 `min_score` 提到 **0.8**（精确子串仍 0.95/1.0），复测 body 执行 1 轮后正确命中 `WHILE-OK` 并落盘文件。
5. **实测（隔离 foot，MCP stdio）**：`expect` 存在 414.6ms / absent 305.9ms / 超时 586.8ms；`read` 418.5ms；`if_text` else 586.1ms / then 595.8ms（文件 IF-ELSE-OK / IF-THEN-OK 落盘）；`while_not_text` optional 2 轮 1104.8ms / body 生成目标后 1 轮命中 866.3ms（文件 WHILE-OK）；`await_window` 存在 141.1ms / 超时 387.4ms；`switch` 143.2ms；两层嵌套 919.6ms（NESTED-OK）；`yield` 411.4ms（只执行 yield 前步骤，后一步未执行）。

### 三、验证

- `selftest` **33/33 PASS**（新增「高级 batch 控制流（v1.6.0）」「同进程多会话接口（v1.6.0）」；selftest 仍为只读链路，不启动隔离会话）。
- 完整 `bench_mcp.py` **48.7s，21 checks 全 PASS**（原 15 项 + 6 项多会话检查；两次完整运行 65.8s/48.7s 均全过）：最终一次终端 auto 短/长/特殊/中文 310.4/309.7/305.5/315.1ms；强制逐字 1274.5/3347.2/1593.5/1329.2ms；`ctrl+c` 后 312.5ms；显式 ctrl 145.4ms 被拒、恢复 336.0ms；shift_insert 296.8ms；多行 311.4ms；`key Return` 160.5ms；desktop_state 23.9ms；window_state 28.7ms；ensure_window 24.8ms；screenshot 47.0ms；clipboard_set/get 6.2/4.9ms；read_ocr dense foot 首次 2262.9ms（另一次 1383.2ms，随屏幕文字密度/负载波动）/ 同图缓存 71.3ms（cache_hit=true）/ auto 131.9ms（cache_hit=true）；区域 OCR 175.0ms / 14.0ms（cache_hit=true）；read_a11y zenity 300.5ms；click_text zenity OCR 488.8ms；a11y_set_text 30.9ms；a11y_invoke 28.4ms；隔离 start 0.89s / stop 1.12s；stop 后宿主仅 `HDMI-A-1`、无残留。
- 同进程多会话基准：start ms-a/ms-b 两会话共享输出 `LMCP-AI-1663147`，workspace 506176/506177，runtime 槽 0/1；switch ms-a、switch host（保留 2 会话）、stop ms-a（剩 ms-b）、stop all、宿主 clean 全 PASS。

### 四、边界

- 多会话是「共享离屏输出 + 独立工作区 + 活动会话切换」：同一时刻所有工具作用于当前活动会话，不是单个 batch 并发操作两个会话；切换耗时约 150ms，切回宿主约 3ms。
- 控制流嵌套深度上限 2、每层 30 步、while_not_text 最多 20 轮；`if_text`/`while_not_text` 的 OCR 判断建议绑定 `window`/`region` 并按需传 `min_score`/`exact`。
- `read`/`expect`/`await_window` 本身只读不抢焦点；`await_window(focus=true)` 与 `switch`/`ensure_window` 受协作守卫保护。

## linux-v1.5.8 · 2027-01-02（P1：协作接管 latch / 长输入分块可中断 + OCR 预热 / 终端快路径 / 缓存）

按 v1.5.7 复盘后的 P1 路线：先优化协作模式接管体验，再优化 OCR 首次冷启动与终端读屏路径。

### 一、协作模式接管体验

1. **接管 latch**：`user_activity.py` 新增 `_takeover` 状态；物理键鼠事件置位，`should_yield()` 在 latch 期间按 `max(LINUX_MCP_USER_IDLE_MS, LINUX_MCP_USER_RESUME_MS)` 判定，用户必须连续安静 `LINUX_MCP_USER_RESUME_MS`（默认 **1200ms**）才恢复 AI 操作，避免用户短暂停顿（>350ms）就被抢回焦点。`LINUX_MCP_USER_RESUME_MS=0` 可退回旧行为；`LINUX_MCP_USER_IDLE_MS` 兼容保留。
2. **状态可观测**：`desktop_state.cooperative` 新增 `resume_ms`、`takeover`、`yielding`；保留 `enabled`/`isolated`/`active`/`idle_ms`/`threshold_ms`/`last_device`。`server.py` instructions 与工具文档同步说明。
3. **长文本分块可中断**：`input.type_text` 强制逐字输入（`method="type"`）按约 0.5s 分块（默认 12ms/字符 → 42 字符/块；`_type_chunks` 可测），每块前调用 `_guard_user()`；用户中途接管立即抛 `UserActive`，`batch` 返回 `aborted=true, abort_reason=user_interrupted, user_interrupted=true` 且不再打剩余文本（已打出的首块保留，不重试/不重放）。短文本仍单次 `wtype`；auto 终端/Electron 粘贴快路径不变。

### 二、OCR 加速与缓存

1. **终端/自绘界面跳过 a11y 探测**：`a11y.py` 新增 `_SELF_DRAWN_TERMINAL_CLASSES`（foot/alacritty/kitty/wezterm/ghostty/xterm/uxterm/rxvt/urxvt/termite/st）与 `_is_self_drawn_terminal()`；`read_ocr`/`click_text`/`wait_text` 自动路径直接跳过 a11y 走 OCR，不再每次白等 foot 探测失败 ~400ms；`read_a11y(match="foot")` 立即返回 `skipped=true` 诊断；`force=True` 仍可强制尝试；Capy/DSH/zenity 等不误跳过。
2. **OCR 模型后台预热**：`ocr.prewarm()` / `prewarm_async()` 在 MCP `main()` 启动时后台加载 PIL/tesserocr 模型并做一次极小识别（`LINUX_MCP_OCR_PREWARM=0` 可关）；首次 `read_ocr` 不再冷启动 1–2.5s。
3. **缓存与可观测**：同图 OCR 缓存 TTL 10s→**30s**；`ocr._recognize_data`/`ocr_lines` 支持 meta 计时（截图/预处理/识别/解析）；`read_ocr` 返回 `cache_hit` 布尔值。区域 OCR（`region`）继续裁图加速，避开闪烁光标时缓存命中稳定。
4. **启动/基准稳健性**：`session._focus_headless_workspace` 焦点校验等待从 1s 放宽到 2s（高负载下避免偶发校验失败）；`bench_mcp.py` 若 `desktop_session start` 失败立即中止并返回非 0，绝不在宿主桌面继续跑输入/点击（本轮曾因一次 start 校验超时误跑宿主，已修正并清理残留 foot）。
5. **基准脚本**：`bench/bench_mcp.py` 版本 v1.5.8，新增 `cooperative status fields`、`read_ocr foot auto falls back OCR`、`read_ocr region cache hit` 检查，记录 OCR force/auto/region 缓存命中与耗时。

### 三、验证

- `selftest` **31/31 PASS**（新增「协作模式接管 latch」「长文本分块可中断」「batch 长输入中途让出」「终端 OCR 快路径跳过 a11y」「OCR 缓存元数据与预热」）。
- 完整 `bench_mcp.py` 39.1s **15 checks 全 PASS**（隔离会话 foot/zenity，真实 MCP stdio）：
  - 终端 auto 短/长/特殊/中文 347.0/311.7/331.3/340.8ms；强制逐字 1301.9/3352.3/1455.0/1324.3ms（长文本已分块，耗时与旧版 3310.6ms 基本持平）；`ctrl+c` 后 309.0ms；显式 ctrl 155.0ms 被拒绝、恢复 313.7ms；shift_insert 294.8ms；多行 331.2ms。
  - 基础：key Return 153.4ms、desktop_state 17.5ms、window_state 18.9ms、ensure_window 18.3ms、screenshot 38.8ms、clipboard_set/get 5.0/5.0ms、read_a11y(zenity) 282.7ms、click_text(zenity OCR) 504.8ms、a11y_set_text 38.9ms、a11y_invoke 35.4ms。
  - OCR：dense foot `read_ocr(source=ocr)` 首次 1545.4ms（冷，含模型初始化/识别）、同图二次 76.6ms（cache_hit=true）、auto 75.0ms（跳过 a11y 命中缓存）；区域 0,0,640,120 首次 145.3ms / 二次 13.0ms（cache_hit=true）；`read_ocr` foot auto 返回 `source=ocr`。
  - 隔离：start 1.25s、stop 1.02s；host_monitor=HDMI-A-1；stop 后宿主仅 `HDMI-A-1`、无残留。
- 同会话稀疏 foot 定向 OCR 实测（5 行）：`read_a11y(match="foot")` **18.8ms**（旧 398.9ms，skipped=true）；`read_ocr(window="foot")` 首次 auto **253.1ms**（旧 992.2ms，elapsed 218.3ms，source=ocr）；换屏后强制 OCR 292.6ms；auto 换屏后 409.2ms；区域 `0,0,700,300` 首次 220.5ms / 二次 **26.8ms**（cache_hit=true）。`desktop_state.cooperative` 实测字段含 `resume_ms=1200/takeover/yielding`。

### 四、边界

- 同图缓存按 PNG 字节哈希命中：终端闪烁光标等逐帧变化会让整窗截图变化从而 miss（区域 OCR 避开光标可稳定命中）；缓存不跨图复用，避免返回过期文字。
- 终端/自绘跳过 a11y 是自动路径策略；`read_a11y` 仍返回明确诊断，需要强制探测可走内部 `force=True`。
- 长文本分块只针对逐字输入；自动粘贴（终端/Electron）本身 ~300ms 不可中途拆分，协作检查在粘贴前后。
- 1200ms latch 默认值可在 `LINUX_MCP_USER_RESUME_MS` 调整；用户活动后 AI 恢复最多多等约 1.2s，属用户优先权衡。

## linux-v1.5.7 · 2027-01-02（稳定性收口：a11y 桥/零坐标回退 + 多隔离会话/启停优化 + 终端键位防呆 + 仓库基准）

按 v1.5.6 实测复盘后的 P0 清单继续收口。

### 一、修复与增强

1. **a11y 宿主 D-Bus 回退**：`a11y._worker_call()` 之前用当前 `XDG_RUNTIME_DIR` 拼 `unix:path=.../bus`；隔离会话下指向 `/tmp/lmcpai...`（没有 session bus），worker 直接 EOF（“worker 无响应”）。现在通过 `session.host_runtime_dir()` / `host_dbus_address()` 取宿主 `/run/user/<uid>/bus`（启动隔离前保存 host env）；`apps.launch()` 给子进程补 `DBUS_SESSION_BUS_ADDRESS` 与 `XDG_RUNTIME_DIR`。实测把 MCP 进程 env 里的 DBUS 去掉后启动隔离会话：zenity 子进程仍拿到宿主 bus，`a11y_set_text` / `a11y_invoke` 正常。
2. **zenity/GTK4 局部/零 extents 回退**：`read_a11y` 之前空树——zenity 返回窗口局部坐标 `(0,0,w,h)`，被屏幕 bounds 全部过滤。worker 与进程内通道现在保留被过滤节点作兜底并标记 `no_extent:true` / `extent_unreliable:true` / `no_extent_fallback:true`；`read_a11y` 返回 `Name?`/`OK` 等文本且 `usable=true`。`a11y_find` 过滤无可靠坐标节点，`click_text`/`wait_text` 自动回退 OCR（实测 zenity `click_text("Name?")` 返回 `source:"ocr"`，429.5ms）；`a11y_set_text`（verified true）/ `a11y_invoke("OK")` 语义动作不受影响，zenity 输出 `lmcp-bench-ok`。
3. **隔离会话多进程唯一化 + stale 清理 + 跨进程锁**：离屏输出改为 `LMCP-AI-<pid>`、工作区 `1000 + pid%100000`、新增 `session_id`；registry 写 `/tmp/lmcpai-sessions-<uid>/<pid>.json`；`start`/`stop` 用 `flock` 跨进程串行化。`start` 清理已死进程遗留的 registry/runtime/离屏输出（按输出名里的 pid 判活，不误删正在启动的活跃会话）；宿主显示器选择跳过 `LMCP-AI-*` 离屏输出并校验 `prev_active` 属于宿主显示器。两进程并发 start 各自得到独立输出/工作区（两个 aquamarine 窗口分别在各自离屏输出，host_monitor 均为 HDMI-A-1、host_focus_restored=true），stop 后宿主仅 `HDMI-A-1`；并发 start 因串行锁约 1.5–4.4s。
4. **离屏放置校验（真机发现并修复）**：full bench 中曾出现嵌套窗口落回宿主显示器、导致 grim 卡 15s 超时的竞态。现在 start 先 focus 离屏输出+工作区并轮询校验，再启动嵌套 Hyprland；移动窗口后校验宿主 client 的 monitor/workspace 确实在离屏输出，失败则终止并清理，绝不把 AI 窗口留在用户显示器。连续 4 次启停校验嵌套窗口均在离屏 monitor（id=1）。
5. **stop 提速**：`_kill_session_procs` 不再把僵尸进程当存活，主动 `proc.wait` reap；stop 从固定 2.53s 降到典型 **0.07–1.1s**（空启停 0.38–0.63s；含应用/并发偶发 ~1.7s）。
6. **start 遵守协作守卫**：用户正在使用物理键鼠时 `desktop_session(start)` 返回 `[USER_INTERRUPTED]`（`aborted=true, abort_reason=user_interrupted, user_interrupted=true`），不抢焦点；`selftest` 用 mock 验证。
7. **终端键位细分与防呆**：xterm/uxterm/rxvt/urxvt 自动 `shift_insert`（Shift+Insert），其余终端 `ctrl_shift`；新增 `PASTE_MODIFIERS["shift_insert"]`。终端里显式传 `modifier:"ctrl"` 直接 `ValueError` 并提示终端键位，不再静默进入 quoted-insert 污染输入；后续 auto 命令立即恢复。foot 实测显式 `shift_insert` 成功；多行粘贴 `M1\nM2` 成功。
8. **文档/接口**：`server.py`/`session.py` 更新 `LMCP-AI-<pid>`、唯一工作区、`session_id`、协作守卫、a11y `no_extent` 说明；新增仓库内基准脚本 `bench/bench_mcp.py`（隔离会话真实 MCP stdio，任何断言失败退出码非 0）。

### 二、验证

- `selftest` **26/26 PASS**（新增「隔离会话协作守卫与 host 环境辅助」「a11y 零 extents 文本回退」；终端键位测试扩到 shift_insert/xterm/显式 ctrl 报错）。
- `linux/.venv/bin/python linux/bench/bench_mcp.py --quick` 13.0s PASS；完整 `bench_mcp.py` 44.2s PASS（12 项 checks 全 PASS）：
  - 终端 auto：短 300.8ms、长 303.1ms、特殊 301.0ms、中文 299.0ms；强制 type：1277.9/3310.6/1448.3/1297.1ms；`ctrl+c` 后 303.9ms；显式 ctrl 147.2ms 被拒绝且后续 300.5ms 恢复；shift_insert 293.2ms；多行 303.4ms。
  - 桌面：`key Return` 147.9ms、`desktop_state` 15.3ms、`window_state` 15.3ms、`ensure_window` 16.1ms、`screenshot` 38.4ms、`clipboard_set/get` 4.8/4.4ms、`read_ocr(foot)` 2369.1ms、`read_a11y(zenity)` 345.7ms（usable=true）、`click_text` OCR 429.5ms、`a11y_set_text` 64.2ms、`a11y_invoke` 33.2ms。
  - 隔离：4 次连续 start 0.70–0.99s、stop 0.38–0.63s；并发两进程各自输出/工作区（串行 start 1.5–4.4s）、host_monitor=HDMI-A-1；stale fake output/runtime/registry 被清理；stop 后宿主仅 `HDMI-A-1`、无残留。
- 边界：本机未安装 xterm，`shift_insert` 映射由单测 + foot 显式 `shift_insert` 验证；`read_ocr` 仍 1.2–2.4s（P1 待优化）；start 瞬间仍会短暂抢焦点约 0.3s（仅用户活跃时被协作守卫阻止）；同一 MCP 进程同时只维护一个隔离会话（多进程可各自一个）。

## linux-v1.5.6 · 2027-01-02（协作模式：用户优先 + 隔离 AI 桌面：嵌套 Hyprland 离屏会话）

按用户反馈「AI 一旦控制电脑，我就没法再控制电脑」定位并修复：Wayland 单 seat 下旧版虚拟指针/键盘与用户物理键鼠共享同一光标/焦点/输入框，AI 操作会和用户抢控制权。

### 一、根因与设计

1. **不是焦点守卫失效**：旧版只有 batch 绑定窗口后的焦点守卫和物理 Esc 急停；用户移动鼠标、点击、打字时没有抢占机制，AI 的下一步仍会继续移动光标/点击/输入，用户无法夺回控制。
2. **单 seat 限制**：`zwlr_virtual_pointer` + `wtype` 注入的是当前 compositor 默认 seat，无法在同一桌面内变出第二个独立指针/焦点；因此采用两层方案：
   - **协作模式（默认开启）**：检测到物理键鼠活动立即让出，绝不和用户抢；
   - **隔离 AI 桌面**：给 AI 一个独立嵌套 Hyprland 会话（独立 seat/焦点/Wayland socket/Hyprland IPC/剪贴板），放到宿主离屏 headless 输出上，用户桌面不受影响。

### 二、实现

1. **`user_activity.py`**：常驻只读监听物理 evdev 设备（不 grab、不消费；跳过 `ydotool`/`lmcp`/`uu-remote`/`wtype`/`virtual` 等合成/远程设备，跳过只有 abs 能力的键盘传感器节点与 WMI hotkeys）。按键/鼠标键/移动/滚轮/触摸均更新最近活动时间；`should_yield()` 在最近 350ms 内有活动时返回 True（`LINUX_MCP_COOPERATIVE=0` 可关，`LINUX_MCP_USER_IDLE_MS` 可调）。
2. **全入口拦截**：`input.move/move_trajectory/hover/click/drag/scroll/paste/type_text/key`、`dstate.ensure_window/maximize_window`、`server.click_text/a11y_invoke/a11y_set_text/launch_app/clipboard_set/visual_click/visual_drag` 都在派发前检查；`batch` 对会改变界面/焦点的步骤（click/type/key/scroll/drag/click_text/invoke_text/set_text/visual_*/click_template/ensure_window/maximize_window）提前拦截，命中时中止整批并返回 `[USER_INTERRUPTED]`（`aborted=true, abort_reason="user_interrupted", user_interrupted=true`），不重试/不重放；只读步骤（read_ocr/read_a11y/wait_text/sleep/state）不受影响。
3. **`session.py` + `desktop_session` 工具**：
   - `start`：在宿主创建离屏 headless 输出 `LMCP-AI`；在短路径 runtime（`/tmp/lmcpai<uid>-<pid>`）启动嵌套 Hyprland（`--config` 最小 Lua 配置，禁用嵌套 Xwayland）；把嵌套窗口浮动并调整到目标尺寸、移到 `LMCP-AI` 的工作区 `99`，恢复宿主原显示器/原窗口焦点；把本进程 `XDG_RUNTIME_DIR`/`WAYLAND_DISPLAY`/`HYPRLAND_INSTANCE_SIGNATURE` 切到嵌套实例，所有现有工具自动跟随。
   - `stop`：杀掉嵌套 Hyprland 及以该 runtime 为 `XDG_RUNTIME_DIR` 的应用、移除 `LMCP-AI` 离屏输出、恢复宿主环境并清理 runtime。
   - 隔离会话中 `user_activity` 自动停用（用户可在宿主桌面同时操作，互不干扰）；`desktop_state` 返回 `session` 与 `cooperative` 状态；进程正常退出时 atexit 自动 stop。
   - `dstate.hyprland_sig()` 改为动态读取 `XDG_RUNTIME_DIR`（原为模块加载常量，切会话后会找错 hypr 目录）。

### 三、验证

- `selftest` **24/24 PASS**（新增「协作模式用户活动判定」「协作模式用户优先拦截」「wtype 修饰键释放与终端粘贴自动键位」）。
- 协作模式单测：模拟用户活动时 `batch` 立即返回 `aborted/user_interrupted` 且不调用 `input.click`；只读 sleep 不受影响；`ensure_window`/`maximize_window` 返回 `[USER_INTERRUPTED]` 不抢焦点；物理设备过滤只保留 Telink 键盘/鼠标事件节点。
- 隔离会话真机验证：`desktop_session(start)` 后嵌套 monitors `1280x720`，`launch_app("foot --title=LMCP-ISOLATED-TEST")` 在嵌套 Hyprland 出现；`batch` 的 `type`+`Return`、`screen.shoot()`（grim 不再因隐藏而卡住）、`clipboard_set/get`、`input.socket_ok()`、`read_ocr(source="ocr")` 全部通过；`stop` 后宿主环境/活动窗口/显示器恢复（仅 `HDMI-A-1`），无残留 `lmcpai*` 进程、无 `LMCP-AI` 输出、无 foot 残留。
- 宿主焦点：启动后宿主活动窗口保持原 Capy 窗口（隐藏嵌套窗口并恢复焦点），用户显示器无额外输出。

### 四、边界

- 隔离会话需要宿主也是 Hyprland；启动瞬间嵌套宿主窗口会闪现约 0.3s 后移走。
- 同一用户建议同时只开一个隔离会话（固定离屏输出 `LMCP-AI` / 工作区 `99`）；隔离会话里打开的是新应用，宿主上已打开的窗口不会自动迁移。
- 协作模式是「用户一操作 AI 就让出」；若需要 AI 与用户同时操作互不打扰，用隔离会话。

### 五、真实案例实测发现并修复：终端命令行输入（2027-01-02）

在隔离会话 foot 终端用真实命令（文件落盘逐例校验）测终端输入，发现 3 个缺陷并修复：

1. **wtype 修饰键残留（根因：`input._wtype_args` / `PASTE_MODIFIERS` 只 `-M` 不 `-m`）**：`key("ctrl+c")` 或 `paste` 的 Ctrl+V / Ctrl+Shift+V 后，foot 里 Ctrl/Shift 仍按下；后续空格、`>`、`/`、`.`、`-`、数字、回车变成 `;5;32~` / `;6;13~` 等 modifyOtherKeys 序列，命令不执行（修复前截图实测 `echo;6;32~...`）。修复：组合键/粘贴在 key 之后按逆序显式 `-m` 释放。
2. **终端粘贴键位静默失败**：foot 粘贴是 Ctrl+Shift+V，旧默认 Ctrl+V 进入 quoted-insert，`batch` 返回 `ok:true` 但文件为空。修复：`paste`/`type` 的 `modifier` 省略时按活动窗口自动选择——终端（foot/kitty/alacritty/wezterm/gnome-terminal/konsole/xterm 等）用 `ctrl_shift`，其余 GUI 用 `ctrl`；显式 `modifier` 仍可覆盖。
3. **终端长命令默认逐字太慢**：旧版终端 `type` 走 wtype 12ms/字符；现在 `type` 默认 `auto` 在终端也走剪贴板粘贴（自动 Ctrl+Shift+V），`method:"type"` 保留强制逐字。

**实测（MCP stdio 端到端，隔离 foot 1280×720，中位数，均校验文件内容）**：

| 场景 | 字符数 | 默认 auto | 强制 method=type | 结果 |
| --- | --- | --- | --- | --- |
| 短命令 | 50 | **311.8ms**（5/5） | 1147.5ms（3/3） | 3.7× |
| 长命令 | 169 | **322.7ms**（3/3） | 3098.3ms（2/2） | 9.6× |
| 特殊字符 `A|B>C;D$E` | 55 | **329.4ms**（3/3） | 1232.8ms（2/2） | 3.7× |
| 中文 `中文测试-OK` | 47 | **298.9ms**（3/3） | 1094.2ms（2/2） | 3.7× |
| `ctrl+c` 后继续输入 | 46 | **337.9ms**（3/3） | — | 修复前后续全部失败 |
| 显式 paste 自动/ctrl_shift | 50/52 | 297.5ms / 307.9ms（3/3） | — | 均成功 |

其他同会话实测：`key Return` 156ms；`clipboard_set/get` 6.3/6.8ms；`desktop_state` 17.7ms；`window_state` 18.4ms；`ensure_window` 15.6ms；`screenshot` 54.5ms；`read_ocr(window="foot")` 74–2297ms（中位 1186ms）；`launch_app` foot 110–1109ms、zenity 328–435ms；`desktop_session` start 464–1252ms（3 次空启停 464/561/743ms）、stop 2.53–2.54s；协作守卫 `should_yield` 0.0016ms / `status` 0.0019ms（200 次中位）；`desktop_state` 返回 `cooperative` 正常。zenity a11y：`a11y_set_text` 41ms（verified true）、`a11y_invoke("OK")` 38ms、输出 `lmcp-a11y-ok`；`read_a11y` 28ms 但 zenity extents 全 0 导致树为空（已知边界，语义动作不受影响）。宿主隔离收尾：`stop` 后仅 `HDMI-A-1`，无 `lmcpai*`/`LMCP-AI`/隔离应用残留。

**边界**：显式 `modifier:"ctrl"` 给 foot 仍会进入 quoted-insert（终端键位差异，用默认 auto 或 `ctrl_shift`）；终端自动粘贴会覆盖系统剪贴板（与 Electron 自动粘贴一致）；隔离会话需宿主为 Hyprland。

## linux-v1.5.5 · 2027-01-02（多用户输入隔离根因修复：ydotool/uinput → 当前 Wayland 会话虚拟指针/虚拟键盘）

按用户质询「为什么操控电脑能操到另一个账户的桌面系统上去、触发了什么 bug」取证并修复。

### 一、根因（多用户 Hyprland + 全局 uinput 注入）

1. **不是 MCP 的 Hyprland IPC / AT-SPI / 截图跨账户**：这些只连当前用户 `arlune_innersea`（UID 1000）的 Hyprland socket / session D-Bus / Wayland display。
2. **旧输入层走全局内核设备**：`input.py` 的 `ydotool`（`ydotoold virtual device`，`/dev/input/event22`）和 `wheel.py` 自建的 `/dev/uinput` `lmcp-wheel` 都是 `group=input 660` 的全局 evdev 设备。本机 Elysia（UID 1003，`input` 组）和 Echo_Curtai（UID 1001）各有独立 Hyprland 同时运行；任何持有该 evdev 句柄的 compositor 都会收到同一批鼠标/键盘事件。
3. **隔离机制为何没挡住**：
   - `uu-input-guard` 每 3 秒轮询才 `setfacl`，赢不了 libinput 热插拔 open 的毫秒级竞争；`/etc/udev/rules.d/99-uu-remote-owner.rules` 只匹配 `uu-remote-linux*`，**不匹配 `ydotoold*`**；`99-elysia-input-isolation.rules` 的 `ydotoold*` 条款把两个 `ATTRS{name}` 写在同一规则（不可能同时匹配）。
   - ACL 只影响后续 open，**不撤销已打开句柄**。guard 日志实证：`2026-12-27 23:15:26 locked event22 -> Echo_Curtai`（旧版 v1 时间启发式误判；ydotoold 不打开自己的 evdev 节点，fd 实证失败后按启动时间猜）；`2026-12-29 11:01:24` 才改锁回 arlune，但 Echo 已持有的 fd 不会自动失效。Elysia 在 `input` 组，可在设备重建瞬间（含 00:34:39 重启 ydotoold 后的 3 秒窗口）抢开新 event22。
4. **误开软件证据**：MUSE-1 线程 00:20–00:30 用 `mclick.py`/`ydotool` 做点击测试；其点击坐标同时落到 Elysia/Echo 的桌面。`00:20:15` Echo 启动 `omacalc`；`00:29:22.854–855` **同一毫秒** Elysia 与 Echo 各自 `uwsm_app-daemon` 收到 `foot ... cliamp` 并启动 `cliamp`；`23:36:35` 的 `SUPER+SHIFT+M` 与 Elysia Chromium `SIGILL` 异常时间吻合。Elysia 20:31 的 `grok` 终端属另一条独立 agent 命令，未归因于本次输入。

### 二、修复

1. **输入层换到当前 compositor 内**：新增 `native/vptr`（`wlr-virtual-pointer-unstable-v1` C helper，编译产物 `src/linux_mcp/bin/vptr`）；`input.py` 的移动/点击/拖拽/滚轮改用 `zwlr_virtual_pointer_manager_v1`，键盘/文本/粘贴改用 `wtype`（`zwp_virtual_keyboard_manager_v1`）。两者只连当前用户 `WAYLAND_DISPLAY`，事件天然只进 arlune 的 Hyprland，不创建 `/dev/uinput` 设备、不再调用 ydotool。
2. **`wheel.py`** 改为兼容转发层，不再打开 `/dev/uinput` 创建 `lmcp-wheel`。
3. **停用全局 ydotoold**：`systemctl --user stop ydotoold`、移除 `default.target.wants` 链接，并把 `~/.config/systemd/user/ydotoold.service` 改名为 `ydotoold.service.disabled-v155`（可恢复），避免旧 MCP 进程/其他脚本再次拉起全局注入；同时删除残留 socket。
4. **告知 MUSE-1**：已发紧急通知要求停止 `mclick.py`/`ydotool` 全局注入；MUSE-1 确认已停止并改用离屏快照 + 页面内 DOM click。

### 三、验证

- Qt Wayland 测试窗口：左/右/中键、拖拽、滚轮 `dy>0` 向下（scrollbar 0→180）、`dy<0` 向上（180→60）、`dx>0` 向右（0→180）、文本输入、Ctrl+A/C、粘贴全部通过；停用 ydotoold 后复测通过。
- MCP stdio 新进程 `desktop_state` + `batch`（click/type/key/scroll）返回 `ok:true`，4 步 815.6ms。
- `selftest` **21/21 PASS**（首项改为 Wayland 虚拟输入就绪；急停过滤改为名称谓词 + 物理 ESC 设备检查）。
- 当前无 `ydotoold` 进程、无 `ydotoold` 输入设备；其他账户已打开的 `omacalc`/`cliamp` 未越权强杀（属其他账户进程，无权限且不应擅动）。

## linux-v1.5.4 · 2027-01-01（QQ Ctrl+C 崩溃根因修复 + X11 socket 守护 + AT-SPI 语义动作 / 剪贴板 / 应用启动）

按用户反馈「修改 QQ 操作后复制或按 Ctrl+C，QQ 界面断开、整个桌面受影响、QQ 进程被关」先取证再修复，同时补强 QQ / 浏览器 / Linux 系统 / 其他软件的操控能力。

### 一、QQ Ctrl+C 崩溃根因（已定位到指令级并真机验证）

1. **崩溃现场**：`~/.cache/linuxqq-wayland-fix/crash/` 2026-12-26 / 12-29 / 12-31 的 tombstone 全部是同一签名：`wrapper.node+0x667676f`，`SIGSEGV (SEGV_MAPERR) fault addr=0xe8`；Crashpad 12-26 两次同样。
2. **反汇编定位**：对 `~/.local/opt/qq/app/resources/app/wrapper.node` 0x6676750 处反汇编：`push...; call XInitThreads; call XOpenDisplay(NULL); mov %rax,%r14; mov 0xe8(%rax),%rax`——`XOpenDisplay(NULL)` 返回 NULL 后直接解引用 0xe8 崩溃。即 QQ 剪贴板仍是 X11 实现（`qq-fixed --doctor` 也确认 `XSetSelectionOwner`），复制/Ctrl+C 时起的 X11 剪贴板线程拿不到 display。
3. **为什么拿不到 display**：本机 Hyprland rootless Xwayland 只发布 `/tmp/.X11-unix/X3_`；`/usr/lib/tmpfiles.d/x11.conf` 的 `D /tmp/.X11-unix 1777 root root 1h` 会清理超过 1 小时的非 live socket 条目（live socket 跳过，**符号链接不跳过**）。`qq-fixed` 只在启动瞬间建 `X3 -> X3_`；链接被清理或外部删除后，QQ 运行一段时间再复制即崩。12-29、12-31 的崩溃都在 X11 模式启动数小时后；今天 14:37 启动的 QQ 在 22:34 前 `X3` 链接也处于缺失状态，是本次能复现/验证的关键。此前 qq-fixed 注释把根因归到 Wayland + clipbridge，属于误判（崩点不在 clipbridge 而在 QQ 自己的 `XOpenDisplay`）。
4. **修复**：
   - `~/.local/bin/qq-fixed`（备份 `~/.local/bin/qq-fixed.bak-x11socket-20270101-224105`）：`fix_x_socket` 处理断链；新增 `watch_x_socket`，`exec` 后以 `$$`（即 QQ 主进程 PID）为生命周期，每 2s 补齐链接；更新根因注释；`--doctor` 修正 X11 模式「没有注入」误报（X11 模式按设计跳过 wl-portal/clipbridge），新增 X11 socket 可连接检查。
   - 新增用户级 systemd 服务 `xwayland-x11-socket-link.service`（`~/.local/bin/xwayland-x11-socket-link`，已 enable --now）：每 2s 仅为当前 UID 的 `X*_` socket 维护 `Xn -> Xn_`；即使 QQ 未启动也保护 WPS/其他 X11 应用。
   - MCP 新增 `x11socket.py`：`input.key` / `input.paste` 发送前自动 `ensure_display_socket()`；`desktop_state` 返回 `x11_socket` 并在缺失时自动补齐。
5. **真机验证**：
   - `qq-fixed --doctor`：19 通过 / 6 提醒 / 0 失败（原失败项消除）；删除 `/tmp/.X11-unix/X3` 后服务 1s 内重建，`xdpyinfo -display :3` 正常。
   - 通过 MCP 在 QQ 搜索框：`click_text("搜索")` → `type("lmcp-copy-test", method=paste)` → `ctrl+a` → `ctrl+c`；`wl-paste` 精确得到 `lmcp-copy-test`；QQ PID 135177 存活、窗口仍映射、a11y 正常、tombstone 仍为 13 条（无新增）。测试后清空搜索框、QQ 移回工作区 2、焦点恢复 Capy。
   - 附带发现：QQ 主窗口按 `Esc` 会把主窗口隐藏/取消映射（实测，非崩溃）；操作 QQ 时不要用 `key esc` 关弹窗；被隐藏可用 `DISPLAY=:3 xdotool windowmap <window-id>` 恢复（本次已恢复）。

### 二、新增/加强的操控能力

1. **AT-SPI 语义动作（QQ / DSH / GTK / Qt / LibreOffice 等）**：新增 `a11y_invoke(text, match?, action?, min_score?, region?, exact?)`、`a11y_set_text(text, value, match?, ...)`，batch 支持 `invoke_text` / `set_text`。worker 支持 `Atspi.Action.do_action`（优先 press/click/activate/open/select/check/uncheck/toggle/doDefault，跳过 showContextMenu）与 `Atspi.EditableText.set_text_contents`（回读验证）；修复 `_dedupe` 误删同名可编辑节点（GTK label 与 text entry 同名重叠时保留 text entry）、无 extents 节点被丢弃、`_target_bounds` 指定 match 找不到窗口时误用活动窗口 bounds 的问题；`node_texts`/`set_text` 改用 `Atspi.Text.*` 正确 API。
   - 实测：`zenity --entry`：`a11y_set_text("hello", "lmcp-set-ok")` → `verified: true`；`a11y_invoke("OK")` 触发 `click`，zenity stdout 输出 `lmcp-set-ok`；batch `set_text`+`invoke_text` 同样成功；QQ `a11y_invoke("搜索", action="activate")` 成功（action=activate）；QQ/DSH a11y 仍正常（129/255 行，~300ms）。
2. **剪贴板读写**：新增 `clipboard_get(max_chars?)` / `clipboard_set(text)`（wl-paste / wl-copy；`wl-copy` 用 `start_new_session` 驻留，跨命令保持；写入确认已持有）。`input.paste` 复用同一实现。
3. **应用启动**：新增 `launch_app(command, wait_window?, timeout?)`：字符串按 `shlex` 拆分（不经 shell）、单个 `.desktop` 走 `gtk-launch`，可选轮询等待窗口出现；实测启动 zenity 到窗口出现 218ms。
4. **浏览器**：当前用户 Chrome 未带 `--force-renderer-accessibility`，AT-SPI 只有 frame，`read_ocr`/`click_text` 自动回退 OCR；键盘快捷键与 OCR 路径正常；需要语义 a11y 时可带该参数重启或 `launch_app` 启动新实例。
5. **Linux 系统**：X11 socket 守护 + 剪贴板 + 启动应用 + 原有窗口/工作区/输入/截图/OCR/a11y 能力组合；未移植的仍是上游协作 HUD/自动续跑/if_text/while_not_text/graphic/verify_path/await_window 等。

### 三、自测

- `selftest` **21/21 PASS**（原 17 项 + X11 socket 自愈守护 / Batch 1.5.4 语义动作归一化 / 剪贴板读取接口 / a11y 目标窗口 bounds 判定）。
- 注意：测试期间曾临时覆盖系统剪贴板，原剪贴板文本（一段关于 Muse 的文字）在恢复时因 `wl-copy` 子进程随命令退出未能保留；当前剪贴板已清空。

## linux-v1.5.3 · 2027-01-01（Excel/LibreOffice Calc 真机延迟测试：a11y 大表卡死修复 + OCR 编号折叠匹配）

按用户要求生成 `~/Downloads/lmcp_excel_latency_test_*.xlsx`（2 sheet、30 行数据 + 公式）并用 LibreOffice Calc 26.8.3 真机打开操作、测完删除；用 MCP stdio 客户端（与 Capy/DSH 同一服务器协议）逐项计时。发现并修复两个新 bug：

### 一、根因与修复

1. **LibreOffice Calc a11y 查询卡死（>90s，soffice CPU 74%）**：旧 `a11y._worker_call(req, timeout=15)` 的 `timeout` 参数从未生效（`p.stdout.readline()` 无限阻塞）；`a11y_worker.node_texts` 对 `get_child_count()` 极大的表格节点只让递归空转，仍对每个子节点发 D-Bus 调用（超过 MAXNODES=5000 也不中断）；实测 `read_a11y`/`read_ocr(auto)` 卡住 90s+，强制 kill 才退出。
   - 修复：worker 加 `DEFAULT_MAX_MS=2500` 遍历预算，命中 deadline 或节点上限立即抛 `_BudgetExceeded` 退出整棵循环；主进程 `select.select` 真正执行 5s 超时并杀/重启 worker；`libreoffice-calc`/`soffice` 加入 `_A11Y_HEAVY_CLASSES` 自动跳过 a11y，并按 pid 记录 120s 熔断（同一 LO 进程的保存对话框也跳过）；`force=True` 仍可显式强制尝试。
   - 实测：修复前 >90s 卡死；修复后 `read_a11y` 19.6–21.6ms 返回 `skipped=true`；`read_ocr` auto 不再等 a11y，直接 OCR；关闭保存对话框 `click_text("Don't Save")` 2595ms → 378.7ms。
2. **OCR 编号模糊匹配错行（Excel 单元格误点）**：小字号单元格 OCR 读成 `(ORD-1001`、`oRD-1oo5`、`JORD-1015` 等；旧 `_match_line` 模糊兜底允许短窗（delta=-1/-2），`find_text("ORD-1001")` 命中 `JORD-1015` 的 `ORD-101`（score 0.933），会点到别的行；而 `ORD-1002` 因前缀 `J` 等无法精确匹配。
   - 修复：含数字且长度 ≥4 的查询先做形近字符折叠（o→0、l/i→1、s→5、b→8、z→2、g→6，1:1 保持长度）的精确子串匹配；模糊兜底对编号类禁止短窗且要求 ratio ≥0.9。实测 `ORD-1001..ORD-1030` 全部可定位（score 0.95，行坐标正确）；`JORD-1015` 不再误配 `ORD-1001`；`oRD-1oo5`→`ORD-1005`、`oORD-1002`→`ORD-1002` 精确命中。

### 二、v1.5.3 真机延迟数据（LibreOffice Calc 26.8.3，1886×1030 最大化，MCP stdio 端到端）

| 操作 | 实测延迟 |
| --- | --- |
| 启动 `libreoffice --calc <xlsx>` → 窗口出现 | 0.96–2.16s（多次运行 958.6 / 1227.5 / 1406 / 2158ms；热启动曾 640ms） |
| `ensure_window` | 18.0–65.0ms |
| `desktop_state` / `window_state` | 15.0–32.9ms / 13.4–16.5ms |
| `maximize_window`（batch） | 330.8–339.5ms（917×1030 → 1886×1030） |
| `read_a11y`（Calc 自动跳过） | 19.6–21.6ms（修复前 >90s 卡死） |
| `read_ocr` 整窗（auto 首次/换屏刷新） | 2269.9–3067.7ms（冷 OCR 模型/截图）；同屏重复 121.6–126.8ms（截图哈希缓存） |
| `read_ocr` 裁到表格区域（`region=17,168,1400,900`, limit=300） | 1406.0ms，213 行，含 `ORD-1001` |
| `wait_text("ORD-1001")` | 1096.2–1194.2ms |
| `click_text("ORD-1001")` | 375.3–380.2ms（同屏 OCR 缓存命中，命中 `(ORD-1001` score 0.95）；换屏后 `click_text("说明")` 2187.3–2299.3ms |
| `type` 12 字符（`LMCP-EDIT-OK`，auto → ydotool type） | 517.2–529.0ms |
| `key enter` | 167.3–167.4ms |
| `batch`：`click_text("ORD-1002")` + `type` + `Enter` | 2045.1–2097.3ms（三步全 ok） |
| 验证单元格值：Up + Ctrl+C 读剪贴板 | 447.9–462.9ms；精确得到 `LMCP-EDIT-OK` / `LMCP-BATCH-OK` / `LMCP-SHEET2-OK` |
| `shortcut ["ctrl+home"]` | 303.1–310.7ms |
| 切 sheet：`click_text("说明")` | 2187.3–2299.3ms（命中 score 1.0）；随后 `read_ocr` 1133.7–1246.5ms，命中 `TARGET-CELL`、`STATUS:READY` |
| `click_text("TARGET-CELL")` | 807.7–892.8ms（score 0.95） |
| `edit_sheet2`：type + Enter | 729.1–734.9ms |
| `screenshot` | 116.8–119.8ms |
| Ctrl+Q 关闭 | 297.6–301.6ms |
| 关闭确认框点击 `Don't Save` | 378.7ms（修复熔断前 2595.4ms） |

- 整个自动化脚本（启动、最大化、读取、编辑两处、切 sheet、验证、关闭）总耗时约 30–35s，其中大部分是多次全窗 OCR 与验证等待；单次状态/键盘/输入操作 0.1–0.5s，OCR 类 1.1–3.1s，带 OCR 的点击 0.4–2.3s（取决于是否命中同屏 OCR 缓存）。
- **边界**：本机 WPS 表格（`/usr/bin/et`）只带 Qt xcb 插件，当前 `DISPLAY=:3` 无可用 X socket/auth，启动即退出（强制 wayland 段错误），本次未能测 WPS；数据均来自 LibreOffice Calc 打开同一个 `.xlsx`。`read_ocr` 默认 `limit=120` 可能截断大表行（整窗 281 行只回 120 行）；大表建议 `region` + `limit=300`（实测 1.4s 返回 213 行）。测试文件已在测完关闭窗口后从 `~/Downloads` 删除。
- selftest **17/17 PASS**（新增 OCR 编号折叠匹配、a11y 大表跳过与熔断检查）。

## linux-v1.5.2 · 2027-01-01（输入/全选/快捷键真机审计：选中高亮 OCR 盲区 / 组合键原子发送 / 急停误中止 / 绑定滚轮）

针对「选中/全选是否真的全选、左键/右键/滚轮是否正常、快捷键是否正常」逐项真机实测（临时 Chrome 暗色无 a11y `--app` 窗口模拟 Capy，页面把点击/右键菜单/双击/中键/滚动/选中/输入/按键事件实时写进窗口标题与剪贴板；真实右键菜单用像素差分验证），发现并修复 4 个真实缺陷：

### 一、根因与修复

1. **Ctrl+A 全选后 OCR 整窗空读（选中高亮盲区）**：`ocr._preprocess` full 模式对暗色界面做 `ImageOps.invert(RGB)`，返回带彩色背景的 RGB 图；Ctrl+A 全选后 Chrome 呈蓝底白字，反相成橙底黑字，Tesseract 对这张彩色图整图返回空文本（实测 `read_text` 为 `''`，`find_text('DBLBTN'/'LEFTBTN'/'BOTTOM-MARKER'/'SELECTION-ALPHA'/'INPUTLABEL')` 全 False，等于全选后 OCR 全盲）。修复：full/ascii 与 cjk 浅色路径统一转灰度 `L` 再反相/识别（暗色普通页面识别不变）。实测同一张全选高亮截图：修复前 `read_text=''`；修复后完整读出 `STATUS:PAGESEL:129:AB`、`LEFTBTN RIGHTBTN DBLBTN MIDBTN`、`SELECTION-ALPHA...`，`find_text('DBLBTN')` 命中 x=1321 score=0.95。
2. **组合键拆成多个 ydotool 子进程 → 单次原子发送 + 键表扩充**：旧 `_send_chord` 每个事件单独起一次 `ydotool key`（进程间 40ms），慢且任一次失败/被中断会把 Ctrl/Shift 留在按下状态；改为一次 `ydotool key --key-delay 40 <整组事件>`，修饰键逆序松开（Ctrl+Shift+K → 先松 Shift 再松 Ctrl，与 paste 一致）。`KEYMAP` 补全 F1-F12、insert/capslock/numlock/scrolllock/print/pause/menu 与 control/option/super/meta/cmd/altgr 别名；支持 shifted 符号（plus/underscore/colon/question/exclam/at/...，如 `ctrl+plus` 展开为 Ctrl+Shift+=，并兼容 `ctrl++`）。新增纯函数 `_key_sequence` 供自测。
3. **Esc 急停误中止下一批 / 被工具自身 Esc 触发（批次级 bug）**：`estop.py` 的 evdev fd 常驻复用但 disarm 期间不读，期间按 Esc（如右键菜单后 Esc 关闭）事件排队；下一批 `arm()` 立刻读到旧 Esc，返回 `{"ok": false, "steps": [], "aborted": true, "aborted_at": 0, "abort_reason": "esc_estop"}`（实测 Esc 后 batch 双击 17.8ms 即假中止）；此外工具用 ydotool 注入的 Esc（如 batch 内 `key esc`）也会被自己当成急停。修复：`arm()` 先同步 drain 所有排队事件；跳过 `ydotool`/`lmcp` 合成键盘设备，仅保留物理键盘。实测：armed 时 ydotool Esc 不触发（false）；disarm 期间按 Esc 再 arm 不触发（false）；模拟物理键盘 Esc 正常触发（true）；Esc 后 batch 双击恢复 `ok=true` → `DBL`；batch 内 `key esc` 返回 `ok=true` 不中止。
4. **batch 绑定窗口滚动时未把光标移入窗口**：旧版 `scroll` 在 `window=` 绑定但未给 `loc`/`x,y` 时直接发滚轮，光标在 (5,5) 等窗口外位置会滚到光标下的其他窗口或无效（实测光标 (5,5) 直接 `input.scroll(dy=4)` 测试页标题不变）。修复：绑定窗口且未给滚动坐标时，若光标不在绑定窗口矩形内先移到窗口中心再滚。实测同一条件 `batch(window=..., scroll dy=4)` 把测试页从 `SCROLL:120` 滚到 `SCROLL:600`。
5. **拖拽/选中补充验证**：左键拖拽（`input.drag` 与 batch `drag`）实测选中 `SELECTION-ALPHA SELECTION-BETA SELECTION-GAMMA` 中 45 字符（`PAGESEL:45:C`，剪贴板 `ELECTION-ALPHA SELECTION-BETA SELECTION-GAMMA`），拖拽按住/移动/松开链路正常。

### 二、v1.5.2 真机实测数据

| 项 | 结果 |
| --- | --- |
| selftest | **15/15 PASS**（原 12 项 + 键盘序列 / OCR 选中高亮灰度预处理 / 急停合成设备过滤） |
| 左键单击 | `click_text('LEFTBTN')` → 页面 `LEFT`，命中 score=0.95 |
| 右键 | 直接 `input.click(button='right')` 与 batch `click button=right` 均触发 `contextmenu` → `RIGHT:rightbtn:219,104`（未误触 click）；真实右键菜单像素差分 open=0.0418、Esc 后 close=0.0 |
| 双击 / 中键 | batch count=2 与直接 `input.click(count=2)` → `DBL`；中键 `MIDDLE` |
| 滚轮 | 直接 dy=5 向下 `SCROLL:0→480`，dy=-3 向上 `480→120`；绑定窗口 + 光标 (4,4) batch dy=4 → `120→600` |
| 输入框全选 | Ctrl+A → `INPUTSEL:0-15:15:HELLO-WORLD-123`（15/15 全选）；随后输入 `XYZ` 整段替换 → `INPUTSEL:3-3:3:XYZ` |
| 页面全选 | Ctrl+A → `PAGESEL:129:AB`（A=含顶部 `SELECTION-ALPHA`，B=含底部 `BOTTOM-MARKER`）；Ctrl+C 剪贴板 145 字符，含 `SELECTION-ALPHA` 与 `BOTTOM-MARKER`，尾部 `...BOTTOM-MARKER` |
| 全选后 OCR | `find_text('DBLBTN')` 命中 x=1321 score=0.95（修复前全盲） |
| 复制/粘贴/剪切/撤销 | Ctrl+C 剪贴板=`HELLO-WORLD-123`；外部写剪贴板 `PASTED-TEST-456` 后 Ctrl+V → `INPUTSEL:15-15:15:PASTED-TEST-456`；Ctrl+X → 输入框空、剪贴板=`XY`；Ctrl+V 恢复 `XY`；Ctrl+Z 撤销粘贴回到空 |
| 其他快捷键 | Ctrl+Shift+K → `KEY:CTRL+SHIFT+K`；Tab → `FOCUS:nextbtn`；Shift+Tab → `FOCUS:inp`；Backspace → `XY`；F5 重载 → 标题回到 `LMCP-INPUT-TEST`；Ctrl+Plus 缩放差分 0.0257；batch shortcut `['ctrl+a','ctrl+c']` 全选复制剪贴板 145 字符含首尾标记 |
| 浏览器 UI 快捷键 | 普通 Chrome 窗口：Ctrl+L → 粘贴 file URL → Enter 成功导航（标题 `LMCP-INPUT-TEST - Google Chrome`）；Ctrl+F 查找 `BOTTOM-MARKER` 滚到底部 `SCROLL:1316`，Esc 关闭后高亮 13 字符 `PAGESEL:13:B` |
| Esc 急停 | ydotool Esc armed=false；旧 Esc 排队 arm 后=false；模拟物理键盘 Esc armed=true；Esc 后 batch 双击 ok=true DBL；batch 内 `key esc` ok=true |
| 拖拽选中 | 直接 drag 与 batch drag 均 `PAGESEL:45:C`，剪贴板 45 字符 |
| 范围说明 | 输入/快捷键在临时 Chrome（Chromium + ydotool，与 Capy 同一物理输入链路）实测；未操作用户当前 Capy 窗口以免打断会话；物理 Esc 用 uinput 命名 `test-physical-keyboard` 设备模拟（无法真手指按键）；F1-F12 仅 F5 真机验证，其余按 Linux input-event-codes 表映射；滚动像素量随 Chrome 平滑滚动采样时刻有差异（约 120px/格），方向与响应已确认 |

### 三、仍存在/未覆盖

- 与 v1.5.1 相同：上游 Windows 1.5.0 的协作 HUD/自动续跑、Excel grid、UIA Invoke/ValuePattern/click_idx、batch if_text/while_not_text/invoke_text/set_value/graphic/verify_path/await_window/switch/expect/read/yield 等未移植。
- 快捷键实测集中在 Chrome/Chromium；foot/终端等其他应用的组合键兼容性未在 v1.5.2 重新回归（`--key-delay 40` 保留事件间隔，理论上兼容原 v1.4.7 foot 修复）。
- 物理 Esc 急停的真手指按键无法自动化验证，本次以独立 uinput 键盘设备模拟；真实物理键盘路径（Telink）保留在监听列表中。

## linux-v1.5.1 · 2027-01-01（准确度对齐审计：Capy 内置浏览器 / OCR 词盒 / 焦点与窗口防误点）

针对「优化程度和准确度是否达到上游 1.5.0」逐项对照上游 `custom` 分支源码，并在本机复现 Capy 内置浏览器控制问题后修复：

### 一、根因与修复

1. **Capy/Electron frame-only a11y 假结果（Capy 内置浏览器误点主因）**：Capy 是 Electron，未启用 `--force-renderer-accessibility` 时 AT-SPI 只有 1 个 `frame` 节点（标题）。旧 `a11y_find("capy","Capy")` 把标题当命中，返回整窗中心 `(943,515)` 点击；旧 `read_ocr(window="capy")` 因自动带 region 把 1 行 frame 当 OCR 结果返回（2.9ms 假结果）。
   - 修复：`a11y.py` 增加内容质量判据（`frame/window/root pane/application/...` 容器角色不计入内容；`usable` / `tree=frame-only`），`a11y_find` 只匹配内容节点、树浅时返回失败并提示；`read_ocr` 仅在 `usable` 时用 a11y，否则自动回退 OCR（新增 `source=auto|ocr|a11y` 诊断参数）。
   - 实测：`a11y_find("capy","Capy")` 旧返回 frame `(943,515)` → 新 13.9ms 返回 ok=false + hint；`read_ocr(window="capy")` 旧 1 行假结果 → 新 `source=ocr` 正常读出页面/线程文字。
2. **OCR 点击整行中心 → 匹配字词并集中心（长行点偏）**：旧 `find_text` 只返回整行 bbox 中心；一行里「删除   取消」或长句里 `desktopState` 会点偏到中间空白。现按上游 `text_finder._match_ocr_lines` 实现词盒级精确子串 + 滑窗模糊兜底（短查询不模糊）。
   - 实测：测试页 `删除` 词盒中心 x=120（整行中心 380）、`BETA` x=525；Capy 长行 `MCP 已连接` x=798（旧整行中心 1088）。
3. **暗色主题 OCR 提速与中文按钮识别**：查询含中文走 Otsu 阈值去背景/按钮边框 + 1.5x 放大 + `chi_sim`；纯英文查询走反相 + `eng`；整屏读仍反相 `chi_sim+eng`；tesserocr API 按语言常驻缓存 + 同图短缓存。
   - 实测：英文 `click_text` 3.07s→1.09s；中文 3.1s→1.4-1.6s；Chrome 暗色页中文按钮 `删除/取消/发送消息/取消操作/输入测试框` 全部识别（旧版漏掉中文按钮）；Capy 整屏 OCR 3.1-4.0s→1.98-2.61s。
4. **batch 文字/视觉/模板步骤未限定绑定窗口**：旧版 `batch(window=...)` 内 `click_text` 不带步骤 window 时会在活动窗口/全屏查找，焦点被抢时可能点到别的窗口（实测误命中 Capy 文本）。现统一用绑定窗口 address 作用域：`click_text` 走 `server.click_text(window=bound)`，`wait_text`/`visual_*`/`template` 自动裁到绑定窗口矩形。
5. **Electron/Chromium 输入自动 paste + 剪贴板确认**：`type` 默认 `auto`——活动窗口为 Capy/DSH/Chrome/Chromium/QQ 等自动走 `wl-copy + Ctrl+V`，其余走 `ydotool type`；粘贴前轮询 `wl-paste` 确认剪贴板已持有文本，避免固定 0.3s 偶发丢粘贴。
6. **多窗口歧义防误操作 `[WINDOW_AMBIGUOUS]`**：`find_windows`/`resolve_window` 按 address/精确标题/精确 class/子串排序；同优先级多个候选（如两个 Capy/Chrome 窗口）拒绝操作并列出标题，可用完整标题或 address 消歧；`ensure_window`/`maximize_window` 生效。
7. **Capy 启动器启用 renderer a11y（下次启动生效）**：在 `~/.local/bin/capy` 加 `GNOME_ACCESSIBILITY=1` + `--force-renderer-accessibility`（与 DSH/Chrome 相同双条件；原文件备份 `~/.local/bin/capy.bak-a11y-20270101-205144`）。当前运行中的 Capy 进程未重启，仍自动走 OCR 回退；下次启动后 Capy 内置浏览器页面节点可直接走 AT-SPI（毫秒级）。
8. **对齐上游 1.5.0 细节**：`visual_click` `refine` 默认改回 `True`（全屏定位后裁 360x360 复核），并新增 a11y 命中节点语义防混 `[VISUAL_MISMATCH]`（填充/字体颜色、最大化/还原、颜色词）；`verify_effect` 支持 `click_text`；`shortcut` 支持 `keys` 列表（兼容 hotkey/press）及 `double_click`/`right_click` 别名；`ensure_window` 目标已聚焦时直接返回（省 250-350ms）；`wait_text` 轮询按 OCR 耗时补齐间隔。
9. **Capy MCP 结果重复 JSON**：FastMCP 4 对 dict 返回值同时发 `TextContent` 与 `structuredContent`，Capy 适配层把两者拼接，导致同一 JSON 出现两遍（回传体量翻倍且难解析）。服务端 13 个工具统一 `output_schema=None` 并加 `_TextOnlyMiddleware` 清空 `structuredContent`；Capy 实测 `desktop_state` 返回单份 JSON（1263 字符，原两遍 2526 字符），`read_ocr(window="capy")` 经 Capy MCP 实测 `source=ocr`、单份 JSON、2.04s。

### 二、v1.5.1 真机实测数据

| 项 | 结果 |
| --- | --- |
| selftest（原 9 项 + 词盒精度 / frame-only 判据 / Batch 归一化） | **12/12 PASS** |
| Capy a11y frame-only | `a11y_texts('capy')` usable=false/tree=frame-only；`a11y_find('capy','Capy')` ok=false 14ms |
| Capy read_ocr 回退 | `source=ocr` 正常返回内容；1.98-2.61s（旧假结果 1 行 2.9ms；旧 OCR 3.1-4.0s） |
| 词盒精度 | 删除 x=120（整行 380）、BETA x=525；Capy `MCP 已连接` x=798（旧 1088） |
| Chrome 暗色测试页（无 a11y，模拟 Capy） | 中文按钮全识别；click_text 删除→STATUS:DELETE、发送消息→STATUS:发送消息、BETA→STATUS:BETA |
| type auto / shortcut | `abc123-XY` → STATUS:INPUT:abc123-XY；`shortcut ctrl+a` + type → STATUS:INPUT:SHORTCUT-OK |
| drag / maximize | canvas 拖拽 → STATUS:DRAG:8；maximize 917x1030→1886x1030，二次 already_maximized=true |
| verify_effect | 空白点击 `[CLICK_NO_EFFECT]` diff=0.0000；有变化场景通过 |
| 多窗口歧义 | 两个同标题 Chrome 窗口：`resolve_window`/`ensure_window` 返回 `[WINDOW_AMBIGUOUS]` 列出 2 候选；address 可唯一解析 |
| 焦点守卫 | 测试中焦点被切走时盲输入步返回 `[FOCUS_CHANGED]` 未派发 |
| Capy MCP v1.5.1 实测 | DSH/Capy MCP 子进程已重载；`desktop_state` 单份 JSON 1263 字符；`read_ocr(window="capy")` 单份 JSON、source=ocr、2.04s |

### 三、与上游 Windows 1.5.0 仍存在的差距（如实记录）

- 未移植：协作控制 HUD / 自动续跑 / 空闲释放（Linux 以 evdev Esc 急停 + 焦点守卫替代）；Excel 表格 `select_cell`/`paste_grid`/`read_cells`；UIA `Invoke/ValuePattern` 直调与 `click_idx`；batch 的 `if_text`/`while_not_text`/`invoke_text`/`set_value`/`graphic`/`verify_path`/`await_window`/`switch`/`expect`/`read`/`yield` 等高级步骤。
- Linux a11y 覆盖取决于应用是否启用 renderer a11y；Capy 需重启启用 `--force-renderer-accessibility` 后才走毫秒级 a11y，当前进程走 OCR。
- tesseract CPU OCR 仍慢于 Windows 系统 OCR（英文查询 ~0.8-1.1s，中文 ~1.4-1.6s，整屏 ~2s）；Windows 1.5.0 的 UIA 命中名称校验在 Linux 仅以 a11y 语义防混近似实现。

## linux-v1.5.0 · 2027-01-01（对齐上游 Windows-MCP Custom 1.5.0 + DSH 控制电脑专项优化）

上游 `custom` 分支 97e19147 / `custom-v1.5.0`（2027-01-01 发布）同步移植，并把 DSH 真实使用中暴露的控制问题一并修复。

### 一、上游 1.5.0 功能移植（Linux 等价实现）

- **精确点击**：`input.click` 从「瞬移 + ydotool 单次 click 0xC0」改为真实轨迹（5 步 mousemove）→ 悬停 40ms → 按下保持 60ms → 松开 → 收尾停留 60ms（参数可配），对自绘/Qt/菜单命中更稳。
- **真实拖拽 + drag 动作**：修正旧 `_press_and_drag` 把 `0xC0`（left down+up 完整点击）误当「按住」的 bug（实际从未拖动）；现在 down=0x40 / up=0x80，分步移动真实拖动；`batch` 新增 `drag {from,to,duration_ms}`。
- **模板匹配三件套**（`template.py`，numpy FFT 归一化互相关）：`capture_template` / `wait_template` / `click_template`；模板只存进程内存（最多 8 个、≤512×512、TTL 600s、disk=0），大图半分辨率粗搜+全分辨率细化；低分（默认阈值 0.9）不点击。
- **新 Batch 动作**：`maximize_window`（Hyprland fullscreen mode=1 铺满工作区；已最大化返回 already_maximized 不误还原）、`hover {x,y|loc|name,duration_ms}`、`state_mode`（auto/diff/full/none）。
- **步骤级 `on_error: "skip"`**：失败步跳过继续，下一步前校验前台仍属于绑定窗口（否则 `[SKIP_STATE_INVALID]` 暂停整批）；`abort`/默认中止。
- **焦点守卫 / 模态对话框拦截**：batch 顶层 `window=...` 或 `ensure_window` 绑定窗口后，盲输入步（click/type/paste/key/scroll/drag/hover/click_template）遇到活动窗口变为同应用弹窗 → `[MODAL_DIALOG]`，变为其他程序 → `[FOCUS_CHANGED]`；具名步 click_text/visual_click 可直接处理对话框；步骤 `allow_dialog:true` 或显式 `window=...` 放行。
- **`verify_effect`**：点击前后 280×200 区域灰度差分，无可见变化返回 `[CLICK_NO_EFFECT]`（不假装成功）。
- **`visual_click` refine**：`refine=true` 时全屏定位后裁 360×360 小图复核（上游 1.5.0 精确点击；Linux 默认关闭以省一次远程识图调用，按需开启）。
- **状态增量回传**：`batch` 返回的 state 默认 auto——首调全量（含 active 活动窗口），后续只回 added/removed/changed/unchanged diff，DSH 多轮调用显著省 token。

### 二、DSH 控制电脑专项优化（真实使用问题 → 根因 → 修复）

1. **DSH 继承旧 Hyprland 签名导致全部控制失效**（本机实测：DSH 进程与 MCP 子进程环境为 `efb509…`，实际存活实例是 `11cbc6c5…`，`desktop_state` 直接报 `Couldn't connect to /run/user/1000/hypr/efb509…/.socket.sock`）。
   - 修复：`dstate.hyprland_sig()` 每次校验 `$XDG_RUNTIME_DIR/hypr/<sig>/.socket.sock` 是否存在，失效自动发现存活实例（按 socket mtime 选最新）；`screen.wayland_env()` 同样校验旧 `WAYLAND_DISPLAY`，失效自动探测最新 `wayland-*`。
   - 实测：以旧签名 + 失效 `WAYLAND_DISPLAY=wayland-stale-99` 启动 MCP stdio 服务器，`desktop_state` 正常返回 10 窗口（15.5ms）。
2. **DSH 控制慢：`read_ocr`/`click_text` 无 window 时只走全屏 OCR（实测 3.8-5.5s）**。
   - 修复：活动窗口自动尝试 AT-SPI 控件树（`a11y_texts(None)` / `a11y_find(None)`），a11y 有内容即返回 `source:"a11y"`；只有 a11y 无内容（如 Capy 仅暴露标题 1 行）才回退 OCR。
   - 实测：`read_ocr(window="deepseek-ai-dsh-desktop")` a11y 190.6ms（旧全屏 OCR ~5.5s）；`read_a11y()` 活动窗口 30-65ms；Capy 活动窗口 a11y 仅 1 行时正确回退 OCR。
3. **中文 OCR 字间空格导致 click_text 漏命中 / 细体英文 conf=0 返回 0 行**。
   - 修复：OCR 与 a11y 匹配统一 NFKC+小写+去空白归一化；整图无高置信度词时降级接受低置信度结果。
   - 实测：Tk 测试窗按钮 `CLICKME-LMCP`（OCR 读成 `CLICKHE-LICP`，conf=0）修复前 0 行、修复后 score=0.833 定位并真实点击（Tk 回调日志 `BUTTON_PRESSED`）。
4. **Batch 步间零间隔**（旧文档写「已内置步间稳态节奏」，代码实际无 sleep；DSH 实测 ctrl+l 后立即 type 打偏/丢字）。
   - 修复：真实步间 `STEP_DELAY_MS=120ms`（`pause_ms` 可覆盖）；实测两步 30ms sleep 端到端 180.6ms。
5. **Esc 急停每次 batch 收尾卡 ~370ms**（disarm 要等线程打开 26 个 `/dev/input/event*`）。
   - 修复：只打开声明 KEY_ESC 能力的 4 个键盘设备，fd 跨 batch 常驻复用，设备失效自动重开；实测 arm/disarm 0.7ms（原 370ms）。
6. **屏外窗口「聚焦了但看不见」**：Hyprland scrolling 布局把窗口放到 x=2739（屏宽 1920）时 `ensure_window` 只聚焦不移动。
   - 修复：检测窗口矩形与所有显示器无交集时，自动 `float` + `window.move` 到焦点显示器中央；实测窗口 [2500,80] → [610,290]，moved=true。
7. **ydotoold 静默死亡 / ydotool type 参数错误**：`_run` 遇到 connection refused 自动尝试 `systemctl --user start ydotoold` 重试一次；`type_text` 改用官方 `--key-delay`（旧 `--delay` 是未识别参数）。
8. **tessdata 缓存断链自愈**：旧缓存目录里的软链指向失效路径时，`_merged_tessdata` / `_fast_tessdata` 现在会清掉断链重建，不再抛 FileExistsError。
9. **read_ocr/click_text 活动窗口区域裁剪**：OCR 回退路径裁到活动窗口/指定窗口区域，减少识别面积。

### 三、v1.5.0 真机实测数据（本机 2027-01-01）

| 项 | 结果 |
| --- | --- |
| selftest（只读 9 项：socket/Hyprland/旧签名自愈/grim/OCR/定位/模板/急停/节拍） | **9/9 PASS** |
| 旧 Hyprland 签名 + 失效 WAYLAND_DISPLAY 下 MCP stdio 端到端 | `desktop_state` 10 窗口 PASS；`read_a11y` 35.8ms；模板 capture+wait PASS |
| DSH 窗口 a11y 读屏 | 190.6ms / 8 行（全屏 OCR 3.8-5.5s） |
| 精确点击（Tk 按钮 OCR 定位→点击） | PASS，回调 `BUTTON_PRESSED`，score 0.833 |
| 真实拖拽（Tk 画布） | PASS，`CANVAS_DOWN → 8×CANVAS_MOVE → CANVAS_UP` 连续坐标递增 |
| hover | PASS，光标精确到目标 (650,350) |
| 模板匹配 | capture 180×80；wait_template score=1.0 / 19-24ms；click_template 命中并触发按钮回调 |
| maximize_window | PASS，fullscreen=1、尺寸 917×1030 → 1886×1030；二次调用 already_maximized=true |
| 屏外窗口拉回 | PASS，[2500,80] → [610,290] moved=true |
| verify_effect | 空白区域点击 → `[CLICK_NO_EFFECT]` diff=0.0000；有变化场景返回 effect_diff |
| 焦点守卫 | 同窗 None；切到其他程序返回 `[FOCUS_CHANGED]` |
| 步间节拍 | 两步 30ms sleep = 180.6ms（含 120ms 节拍） |
| Esc 急停 arm/disarm | 0.7ms（旧 370ms） |
| type / paste（Tk Entry） | type `abc123-XY` 完整上屏；paste `PASTE-789` 完整贴入 |

### 四、已知边界

- 上游 Windows 的「协作 HUD / 自动续跑（cooperative auto-resume）」依赖 Win32 全局输入钩子；Linux 版等价保障为 evdev Esc 急停 + 焦点守卫，未做 HUD 浮层。
- `maximize_window` 对应 Hyprland 最大化（fullscreen mode=1，铺满工作区非独占全屏）；已最大化时返回 already_maximized 不执行还原。
- 模板匹配需要 numpy（`uv sync` 已写入依赖）；未安装时返回明确提示。
- 全屏 OCR 中文仍是 tesseract CPU 推理成本（~2-5s），应优先用 `window=` 或活动窗口 a11y 快路径。

## linux-v1.4.8 · 2026-12-29（DSH 内置浏览器真机验证：a11y pid 对齐/深度修复 + scroll 方向 + batch key 别名/区域参数）

### DSH 内置浏览器（Electron 内嵌 webview）真机控制闭环

- **场景**：DSH 桌面版（Hyprland class `deepseek-ai-dsh-desktop`）右侧内置浏览器打开
  JobPilot 审阅页（`http://127.0.0.1:8000/job-reviews`，已登录），用本插件完成点击/滚动/
  地址栏导航/读屏。
- **根因 1（a11y 匹配）**：DSH 窗口 class `deepseek-ai-dsh-desktop` 与 AT-SPI 总线应用名
  `open-deepseek-harness-desktop` 名字不同，原 `_norm` 子串匹配失败 → 误报「不在 a11y 总线上」
  回退 OCR（3-6s）。修复：`match_app` / `_inproc_match_app` 先按窗口 pid 对齐
  （`app.get_process_id()`），再做归一化子串与相似度兜底（阈值 0.6）。
- **根因 2（a11y 深度）**：Electron 内置浏览器 webview 的页面节点在 AT-SPI 树深度 25-35 层，
  原 `MAXDEPTH=20` 整段漏掉页面文字/按钮（`a11y_find` 找不到「企业洞察」）。修复：深度上限
  20→40、节点上限 3000→5000；并合并父子节点同名重复行（link+static 同文同矩形）。
- **根因 3（离屏 DOM 污染）**：a11y 树包含滚动容器外 y=400..19000 的离屏节点，可能把点击
  坐标打到屏幕外。修复：按目标窗口矩形/显式 `region` 过滤可见节点（`_in_bounds`），
  `a11y_find` 同分时优先可点击 role（link/button/page tab 等）。
- **根因 4（scroll 方向反了）**：evdev `REL_WHEEL +1` 是滚轮向上，原实现 `dy>0` 发 `+1`
  导致「dy>0 向下」文档与行为相反（真机：`dy=+15` 把 JobPilot 页滚回顶部）。修复：`dy>0`
  发 `-1`；实测 `dy=+18` 向下滚到「来源核验与分组记录」区、`dy=-15` 向上回到顶部。
- **根因 5（batch key 字段）**：`batch` 的 key 动作只读 `act["name"]`，传 `key` 报
  `KeyError: 'name'`（DSH 实际踩到）。修复：`name` / `key` 等价，缺字段给出明确报错；
  `batch.click_text` / `batch.wait_text` 新增 `window` + `region` 支持；`server` 的
  `click_text` / `wait_text` / `read_a11y` 增加 `region`，`read_ocr` 增加 `limit`（默认 120）。
- **Electron 输入**：ydotool `type` 在 DSH 内置浏览器地址栏实测丢字符/串字符（输入
  `http://127.0.0.1:8000/job-reviews` 得到 `15http://127.0.0.1:8000/job-revi`）；`paste`
  （wl-copy + Ctrl+V，`_send_chord` 40ms 间隔）完整贴入并导航成功。文档/instructions 明确
  Electron 输入优先 `paste`。
- **真机验证结果（DSH 内置浏览器 · JobPilot 审阅页）**：

| 项 | 结果 | 证据 |
| --- | --- | --- |
| a11y 匹配 DSH | PASS | `open-deepseek-harness-desktop` pid=4300 对齐窗口 pid；whole 0.80s / region 0.70s |
| read_ocr（a11y + region） | PASS | 0.95-1.03s 返回 113 行，读到「另有 5 条…」「S118…」等页面文字 |
| click_text（a11y） | PASS | 「企业洞察」「岗位全景」page tab 命中，0.56-1.13s，坐标 (1192,450)/(1270,450) |
| click（恢复页面按钮） | PASS | 点击「恢复页面」后内置浏览器重新加载 JobPilot 页 |
| 地址栏导航 | PASS | click 地址栏 + key ctrl+a + paste URL + key Return → GET /job-reviews 200 |
| scroll 方向 | PASS | dy=+18 向下到页尾审计区，dy=-15 向上回顶部；候选列表独立滚动容器也可滚 |
| 保留能力 | 未破坏 | OCR 兜底、visual_click（此前 DSH 实测 found=true 点击「打开岗位审阅」成功）仍可用 |

### Capy 桌面端内置浏览器补充真机（同日）

- **场景**：Capy 桌面版（Hyprland class `capy`，Electron，内置浏览器 partition `persist:capy-browser`）用于 JobPilot 正式数据验收（用户澄清控制目标是 Capy 内置浏览器而非 DSH）。
- **结果**：`Ctrl+Shift+L` 打开右侧内置浏览器面板；a11y 仅暴露 frame，走 OCR + 点击地址栏 + `paste` 导航到 `http://localhost:8000/job-reviews` 成功；`Ctrl+A`/`Ctrl+C` + `wl-paste` 读取页面文本（46155 字符）核对 S118 候选与警告消失。证明 v1.4.8 对 Capy Electron 窗口同样可控。

### 版本位

- pyproject.toml version 1.4.7 → 1.4.8；README 工具面/Electron 控制要点同步。
- 补丁：`KEYMAP` 增 `"escape": "1"` 别名（MCP stdio 冒烟实测 `batch key {"key":"Escape"}` 报「未知键名: 'escape'」，与既有 `esc` 不一致）。

## linux-v1.4.7 · 2026-12-26（组合键零间隔连发修复：paste/key 真机闭环 + 延迟基线落盘）

### paste/key 组合键失效真根因修复（input.py · `_send_chord`）

- **根因（真机对照实验定位）**：ydotool 一次传入全部事件时**零间隔连发**，foot（很可能还有其它
  Wayland 合成器/应用）无法把这么快的合成事件识别成组合键——wl-copy 已就位（wl-paste 实证剪贴板
  内容正确）但 ctrl+shift+v 静默无效；ctrl+v 直通显示 ^V。**同一序列改逐事件发送 + ~40ms 间隔后
  立即生效**（DELAY_CLIP_OK 贴入截图实证），根因确凿是间隔而非键序。
- 修复：新增 `_send_chord(seq, gap_ms=40)`，逐事件 `_run(["key", step])` + sleep；
  `paste()` 全部 modifier 序列与 `key()` 的**多键组合**（如 "ctrl+v"）统一走它。
  `key()` 的单键 down/up 保持零间隔原样（标准形态，v1.4.6 回归实测正常，不宜画蛇添足）。
- 真机验证（foot `timeout cat` 测试窗，v1.4.7 新代码函数级直调，不依赖 MCP server 重启）：
  ① `paste("CS_CHORD_OK_123", "ctrl_shift")` 完整贴入（旧代码此步静默无效）；
  ② `key("ctrl+v")` 组合键送达——^V 被终端 LNEXT 消费并把后续 return 引用成字面 `^M`
  （若组合键未送达，此处应为换行而非 ^M，这是到达的铁证）；③ `key("return")` 生效；
  ④ 错误路径：`key("f13")`、`paste(modifier="ctrl_alt")` 均实测抛 ValueError 并列出可用键名/modifier。
- 部署说明：MCP server（pid 常驻）不重启，修复靠下次 server 自然重启加载；本次以函数级直调代替真机回归。

### 延迟基线实测落盘（benchmarks/latency-baseline-20261226.json，各 3 次取均值）

| 环节 | 均值 | 备注 |
| --- | --- | --- |
| 全屏截图 grim | 196.8ms | 187-205ms |
| 区域截图 grim(1200x400) | 67.6ms | 53-90ms |
| 全屏 OCR（168 行） | 2372.3ms | 首跑 3015ms（冷），热稳 ~2050ms |
| 区域 OCR（38 行） | 641.9ms | 597-687ms |
| visual_check 快视觉 | 2258.1ms | 含远程识图 API ~1.8s，pass=True |
| visual_locate 快视觉定位 | 2655.1ms | found=True，坐标正确 |

全屏 OCR 是延迟大头（~2.4s），优化方向明确：降采样 + psm 调整 + 预处理（后续版本）。

### 版本位补齐

- pyproject.toml version 1.4.4 → 1.4.7（v1.4.5/v1.4.6 两版漏升位，本次补齐）。

## linux-v1.4.6 · 2026-12-26（scroll uinput 能力位修复 + key/paste 防呆 + a11y 持久化收口）

### scroll 长期失效双根因修复（v1.4.2 wheel.py 的隐藏回归）

- **根因一：uinput 能力位不全**。wheel.py 只声明 REL_WHEEL/REL_HWHEEL，缺 EV_KEY/BTN（BTN_LEFT/RIGHT/MIDDLE）与 REL_X/REL_Y → udev 仅打 `ID_INPUT=1`、无 `ID_INPUT_MOUSE`，libinput 不认成鼠标，Hyprland 不拾取 → 滚轮事件无人消费。
- **根因二：ioctl 编号误用**。老代码 `UI_SET_RELBIT = 0x40045565` 实为 `UI_SET_KEYBIT`(_IOW('U',101))，正确的 `UI_SET_RELBIT = 0x40045566`(102)——即 REL_WHEEL 从未真正声明过。
- 修复：补 EV_KEY 位 + BTN 三键 + REL_X/REL_Y 声明，修正 RELBIT 编号。
- 真机验证：新建设备 sysfs 位图 EV=7 / REL=0x143 / KEY=0x70000；udevadm 打出 **ID_INPUT_MOUSE=1**；Hyprland(pid 1569) /proc fd 拾取该 event 设备 = True；Chromium 真机三向滚动（dy=5 → dy=-5 → dy=5）页面内容三次变化，修复生效。
- 坑：新进程重建设备后需 sleep ~1.5s 等 udev/libinput 拾取，否则事件丢失。

### key 防呆 + 键表补全（input.py）

- 缺口：`KEYMAP.get(name, name)` 把未知键名静默透传给 ydotool，ydotool rc=0 误报 ok、实际零按键；KEYMAP 无字母键，"Return" 别名无效。
- 新增 `_keycode()`：查 KEYMAP 命中→映射；纯数字→裸 uinput 键码透传（键码合法性由 ydotool 校验）；其余一律 ValueError 并列出可用键名。
- KEYMAP 补全：字母 a-z **按 QWERTY 物理布局查表**（内核键码按物理排列、不是字母序！曾误用 30+i 导致 26 字母错 25 个，如 z→55=KEY_KPASTERISK，已逐键对照 /usr/include/linux/input-event-codes.h 断言 26/26）、数字 0-9、`return`→28、常用符号键（minus/equal/semicolon/apostrophe/grave/backslash/comma/period/slash/brackets）。
- 真机验证：foot 逐键注入 a-z 26 字母 + paste + return，完整回显 `abcdefghijklmnopqrstuvwxyz PASTE146_CTRLSHIFT_OK`，零串键；未知键名（f13）与未知 modifier 实测抛 ValueError。

### paste modifier 参数（终端粘贴键位适配）

- `paste(text, modifier="ctrl"|"ctrl_shift")`：foot 等多数 Wayland 终端默认粘贴 = Ctrl+Shift+V，硬编码 Ctrl+V 对其无效（回归实测）；修饰键按下/释放成对。batch op 层同步透传 `paste {text, modifier?}`。
- 真机验证：ctrl_shift 粘贴上屏 → type_text 追加 MARKER → key("Return") 提交 → shell 完整回显 command not found，粘贴/打字/回车三通道全通。

### a11y 双条件持久化落地（2026-12-24 深夜复现战 → v1.4.6 收口）

Chrome 裸实例复现：双条件（`--force-renderer-accessibility` 参数 + `GNOME_ACCESSIBILITY=1` 环境变量）在裸启动下全丢，应用不上 a11y 总线。本轮把双条件持久化进四个启动面，重启后不再依赖临时会话（全部现场核验过）：

1. `~/.config/hypr/hyprland.lua`：`hl.env("GNOME_ACCESSIBILITY", "1")`（会话级环境兜底）；
2. QQ：`qq-fixed` 启动器 `export GNOME_ACCESSIBILITY=1` + `--force-renderer-accessibility`（QQ chrome-sandbox 已 4755 root:root，a11y 总线可达）；
3. ChatGPT：desktop 入口 `Exec=env GNOME_ACCESSIBILITY=1 /usr/bin/chatgpt …`；
4. DSH：systemd user unit drop-in `deepseek-harness-desktop.service.d/a11y.conf` 补 `Environment=GNOME_ACCESSIBILITY=1`（`--force-renderer-accessibility` 已由启动器传入）。

### v1.4.6 全工具真机回归九项总表（REGRESSION-v146.md，2026-12-26）

| # | 工具 | 判定 | 关键证据 |
|---|---|---|---|
| 1 | selftest.py | ✅ PASS | 5/5，整墙钟 9.8s |
| 2 | read_a11y | ✅ PASS | chrome 70 行 109ms；qq ok 78.1ms；venv warm 62.9-70.6 / 6.3-6.8ms |
| 3 | click_text | ✅ PASS | window=google-chrome，source=a11y，score=1.0，67.8ms |
| 4 | window_state | ✅ PASS | 首帧 full 9-10 窗；次帧 diff added/removed/changed 全空 |
| 5 | ensure_window | ✅ PASS | ws8→ws3 跨工作区切 Chrome（hyprctl activewindow 复核） |
| 6 | scroll | ❌→✅ 已修 | 双根因见上节；Chromium 三向位移验证 |
| 7 | paste | ✅ PASS | wl-copy 生效（wl-paste 读回）；Ctrl+Shift+V 上屏（硬编码缺陷已由 modifier 参数修复） |
| 8 | type/key | ✅ PASS | type→key(enter)→wait_text 闭环（LMCP_KEY_ENTER_OK 命中）；防呆已补 |
| 9 | visual_click | ✅ 通道健康 | fast-fail 1.53-1.64s 无 crash，hint 窗口枚举正常；found=true 样本待补 |

### 延迟复测对比（v1.4.6 实测 vs 旧基线）

| 项 | 本次实测 | 旧基线 | 判定 |
|---|---|---|---|
| OCR 区域 700×120（真实 region 路径） | 首调 513ms，warm 264-265ms | 249-300ms | ✅ 带内 |
| OCR 单行 700×40 | 168ms（SPARSE_TEXT 通用路径） | 56ms（专用 SINGLE_LINE psm） | 方法不同，记录待查 |
| read_a11y chrome | 109ms（MCP）/ 62.9-70.6ms（venv warm） | 65-73ms | ✅ |
| read_a11y qq | 78.1ms（MCP）/ 6.3-6.8ms（venv） | 261.5ms（主窗口实测） | ✅ |
| click_text（a11y 命中） | 67.8ms | 395ms | ✅ 大幅优 |
| visual_click（found=false fast-fail） | 1.53-1.64s | 4.5s（命中路径） | 通道健康，命中路径未采到样本 |

- 边界记录（主窗口裁决）：ChatGPT/Chromium 未批准重启，保持 OCR 兜底现状记录。
- 本轮 linux 代码改动 = wheel.py / input.py / batch.py 三文件；py_compile 全过，部署副本 rsync 同步后与 repo diff 为空。

## linux-v1.4.4 · 2026-12-24（AT-SPI a11y 控件树路线落地）

对齐上游 Windows UIA 控件树路线的第一期：文本读取不再只靠 OCR。

| 场景 | OCR（v1.4.3） | a11y 控件树（本版） |
|---|---|---|
| read_a11y / read_ocr(window=) 稳态 | 300ms-2.6s | **73-400ms**（Chrome 全树 45 行桥热 73ms） |
| click_text(window=) | OCR 定位 | **a11y 定位 + 点击**，Chrome 实测 395ms source=a11y score=1.0 |
| 新增 read_a11y 工具 | — | texts / clickable 两种视图（role 语义 + 逻辑坐标） |

- **双通道 a11y 层**（`a11y.py` + `a11y_worker.py`）：主进程有 PyGObject 走进程内；uv 纯 venv（无 gi）自动拉起**系统 python3 常驻桥**（JSON 行协议，进程内 gi 与 venv python 3.13 ABI 不兼容，实测踩过）。
- **Chrome/Electron 接入条件（两个都要，缺一不上总线，实测踩过）**：
  1. 启动参数 `--force-renderer-accessibility`；
  2. 环境变量 `GNOME_ACCESSIBILITY=1`（Chromium 用它决定是否初始化 a11y 平台，只给参数不上总线）。
  持久化写法（desktop 入口）：`Exec=env GNOME_ACCESSIBILITY=1 /usr/bin/google-chrome-stable --force-renderer-accessibility %U`。
- **应用名归一化匹配**：Chrome 在 a11y 总线的名字是 "google chrome"（空格），Hyprland class 是 "google-chrome"（连字符）——worker 匹配前去掉 `-`/`_`/空格再比，否则 read_a11y 返回 0 行。
- **判据链**：目标应用在 a11y 总线（GTK/Qt/Electron-with-a11y）→ 控件树（毫秒级 + 语义 role）；不在（foot 等终端）→ OCR 兜底（v1.4.3 路径）。`click_text`/`read_ocr` 带 window= 自动走 a11y 优先，返回 `source: "a11y"` 可判别。
- **两个实测坑**：①MCP server 链路（uv run）会丢 `DBUS_SESSION_BUS_ADDRESS`，worker 连不上 a11y 总线 → Popen 显式补会话环境；②a11y 应用还在总线但 Hyprland 窗口已关（如 Telegram 缩托盘）→ ensure_window 失败是防误点约束的正确行为，a11y 分支不越权点击。
- selftest 5/5 绿。

## linux-v1.4.3 · 2026-12-24（识别延迟专项优化）

真机基线与优化后实测（同机 Arch + Hyprland 0.56，2x 缩放）：

| 环节 | 优化前 | 优化后 | 手段 |
|---|---|---|---|
| OCR 区域 700×120（管道） | 1311ms (CLI best) | **249-300ms** | eng best(23MB)→fast(4MB) + tesserocr 常驻 API 免冷启动 |
| OCR 单行小区域 | — | **56ms** | 常驻 API + psm SINGLE_LINE |
| read_ocr / click_text 带 window= | 全屏 ~2.9s | **窗口裁剪后 300-600ms** | 识别面积从全屏降到窗口（hyprctl at/size → grim region） |
| 全屏 OCR（chi_sim 管道） | 2858ms | 2627ms | tesseract chi_sim 推理极限，架构级下限（见下） |
| visual_click | 3.2s(verify双帧) | **4.5s 单帧默认 / 6.3s 双帧显式** | verify 默认 False；单帧含远程识图 API RTT 2.1s |
| batch wait_text 轮询间隔 | 0.8s | 0.5s | |

- **tesserocr 常驻 API**：MCP 长驻进程内懒加载 PyTessBaseAPI 单例（线程锁保护），免掉每次 tesseract CLI 冷启动的进程+模型加载；`GetTSVText(0)` 与 CLI TSV 同构，解析代码零改动复用。坑：GetTSVText **首行是数据不是表头**，缺表头需补。
- **eng fast 入库**：`assets/tessdata-fast/eng.traineddata`（tessdata_fast 4MB），运行时组装 fast 目录（chi_sim 项目自带 + eng fast + configs 软链）；CLI 兜底路径仍在（tesserocr 不可导入时）。
- **窗口裁剪**：`dstate.window_region()` 把 OCR 识别范围从全屏裁到目标窗口；`read_ocr(window=)`、`click_text(window=)` 自动生效。
- **visual_click verify 默认 False**：单帧定位省一次远程识图调用（防误点约束不变，found=false 照常回传 hint）；verify=True 显式开双帧一致性校验。
- **type / key 组合键真机闭环**（issue #5 未验证项）：foot 终端 type 注入 + OCR 回读确认出现（`LINUXMCP-TYPE-OK-42`）；ctrl+l 组合键清屏生效。DSH/Electron 窗口对 ydotool type 静默无效是目标端已知缺口，替代通道 paste（v1.4.2）不受影响。
- **延迟架构说明**：全屏中文 OCR ~2.6s 是 tesseract chi_sim CPU 推理的物理下限（上游 Windows 用 UIA 控件树读文字所以快，Linux 等价物是 AT-SPI 树，列为后续路线）；达到 150ms 级的正确姿势是「带 window=/region 的定点识别」（已 300ms 级，单行区域 56ms）+ 后续 AT-SPI 路线。
- selftest 5/5 绿；回归：滚轮滚动、paste 注入、ensure_window 焦点竞态重试均复测通过。

## linux-v1.4.2 · 2026-12-24（滚动与粘贴修复 + 提速）

### 根因修复：scroll 完全无效（用户实测投诉）

- **ydotool 没有"滚轮"命令**：`ydotool click` 的参数是按键 bit mask
  （0x00 LEFT / 0x01 RIGHT / 0x02 MIDDLE…），不存在滚轮 code；旧实现发
  0x60/0x80 = 静默无效。这就是会话 8ef9696f 里「34 次调用滚动零生效」的根因。
- **新建 `wheel.py`**：直接 /dev/uinput 建常驻 REL_WHEEL / REL_HWHEEL 虚拟设备
  （input 组可写），`scroll(dy, dx)` 注入滚轮事件；单例 + atexit 销毁。
  ★ 结构坑：`uinput_user_dev` = name[80] + input_id(8) + ff_effects_max(2)
  + **对齐填充(2)** + abs[ABS_CNT] = **1116 字节**（写 1114 报 EINVAL，1116 才对）。
- 真机验证：Chrome 页面 batch scroll dy=8 ×2 → OCR 页面文字 新出现 6 行/消失 7 行 = 实际滚动。

### 新增：paste 粘贴注入（type 的替代通道）

- **背景**：DSH/Electron 窗口对 ydotool `type` 文本注入静默无效（已知缺口）。
- `input.paste(text)` = `wl-copy` + ydotool ctrl+v（29/47）；`batch` 新增 `paste` 动作。
- ★ wl-copy 三坑（全实测）：①需要 Wayland 环境（`wayland_env()` 补
  XDG_RUNTIME_DIR/WAYLAND_DISPLAY，宿主进程未必带）；②它会 fork 驻留作剪贴板 owner，
  **必须 fire-and-forget**（`Popen + DEVNULL + start_new_session`），用
  `subprocess.run` 会因驻留子进程继承 stdout pipe 卡到超时；③派生后 sleep 0.3
  再发 ctrl+v，给注册 owner 留时间。
- 真机验证：地址栏 ctrl+l → paste → 地址栏出现注入文本（截图确认）。

### 修复：ensure_window 焦点竞态 / region 截图几何

- `ensure_window` 的 hl.dsp.focus dispatch 是异步的，固定 0.25s 后读 activewindow
  会偶发 False → 改重试确认（3 次，0.35s）。
- `read_ocr(region=...)` 的 `x,y,w,h` 不是 grim 语法（报 invalid geometry）→
  `shoot()` 自动转换 `x,y wxh`，两种格式都收。

### 提速：MCP 冷启动不再重建

- cordis.patch.yml 的 `mcp-linux-desktop` command 从 `uv --directory ... run`
  换成直连 `.venv/bin/linux-desktop-mcp` 入口 —— 每次会话冷启动省去 uv
  重建环境（实测 5-10s/次）。YAML 严格校验（重复 key 检查）通过。

## linux-v1.4.1 · 2026-12-23（与 Windows 1.4.1 同功能代际）

### 新增

- **快视觉小脑移植**（对齐上游 1.4.1 的 `vision_cerebellum.py`）：
  `visual_click` / `visual_drag` / `visual_check` / `vision_status` 四工具 + `batch` 内
  `visual_click` / `visual_drag` 动作。逐字保留上游韧性细节：`found=false` 防误点约束、
  JSON 三级容错解析（代码块剥离 → 尾逗号/缺引号修复 → 正则兜底）、429/502 热备切换
  （魔搭 Qwen 主模型 + fallback_models）、`enable_thinking` 参数引发 400 时自动剥离重试、
  启动时自动向 MCP 全局 instructions 注入视觉优先策略。未配置 vision.toml 时
  visual_* 返回配置指引，其余工具零改动（与上游同策略）。
- 配置：`~/.config/linux-mcp/vision.toml`（兼容上游 `~/.windows-mcp/vision.toml` 路径），
  或环境变量 `LINUX_MCP_VISION_BASE_URL / API_KEY / MODEL / FALLBACK_MODELS / TIMEOUT`。
- **Batch-First 六工具面**（1.4.1 前置，2026-12-23 当日完成）：
  `batch`（批量动作 click/click_text/move/type/key/scroll/wait_text/sleep/state + 增量状态回传）、
  `click_text`、`wait_text`、`read_ocr`、`desktop_state`、`screenshot`。
- **物理输入层**：ydotool 封装，坐标缩放服务端处理（`LINUX_MCP_INPUT_SCALE`，默认 0.5
  适配 2x 缩放屏——AGENTS.md 硬事实参数化，不再每次重试）。
- **截图层**：grim（Wayland 原生），自动探测 `WAYLAND_DISPLAY` / `XDG_RUNTIME_DIR`
  （后述修复），缓存目录自动只留最近 12 张。
- **OCR 层**：tesseract chi_sim+eng（tessdata_fast 数据随仓库携带），词级行聚合、
  模糊匹配定位（difflib）。
- **DSH 注册**：cordis.patch.yml `mcp-linux-desktop`（stdio）热生效，10 工具面即时可用。

### 真机实测（2026-12-23 深夜）

| 项 | 结果 |
| --- | --- |
| 整屏 OCR（截图+识别+行聚合） | 129 行中文 / ~1.5s |
| 文字定位回查 | score=1.0 |
| **真实点击闭环**（自建测试窗口：OCR 找标记文字→真点击→焦点验证） | **PASS**：焦点由 ChatGPT 窗口转移到测试窗口；命中 0.75；click_text 端到端 ~2.0s（含 MCP 服务冷启动，常驻时更低） |
| mousemove 往返 | 精确落点，±1px（0.5 缩放取整误差） |
| 视觉小脑 mock 端点全链路 | PASS：实拍→压缩→请求→容错解析→(500,500)→(960,540) 坐标精确 |

### 修复的 bug（全部真机踩出来的，已固化进代码注释）

1. **tesseract 语言加载失败时退出码仍为 0**（错误只进 stderr）→ 必须查 stderr，
   不能只看 rc；否则 OCR 静默返回空。
2. **本机老版 tesseract 不支持 `--tessdata-dir` CLI 参数**（被当 config 文件名报
   read_params_file 错）→ 只用 `TESSDATA_PREFIX` 环境变量。
3. **outputbase=stdout 时 `tsv` 配置加载失败**（`Can't open tsv`）→ 写临时文件再读。
4. **`TESSDATA_PREFIX` 换目录后 `configs/` 也要一并合并**，否则 tsv 配置找不到。
5. **psm 11 稀疏模式不保证输出行级记录**（初版按 level=4 解析恒得 0 行）→ 改解析
   词级（level=5）自行按行聚合。
6. **DSH 子进程继承不到 Wayland 会话环境**（grim 报 `XDG_RUNTIME_DIR is invalid`）→
   screen.py 自动探测 `$XDG_RUNTIME_DIR/hypr/*/` 含 `.socket.sock` 的实例签名与
   `wayland-*.sock`，不依赖宿主进程传环境。
7. **测试脚本 `pkill -f` 自杀坑**（两次咬到自己）→ 清理一律 `[b]racket` 写法。

### 已知行为与使用须知

- OCR/screenshot 只见**当前工作区**：目标窗口在别的工作区时找不到（实测复现）。
  先 `desktop_state` 或 `hyprctl dispatch workspace` 切过去再操作。
- 点击目标 y 坐标超出屏幕时被合成器钳制到底边（实测 y=1074+30 → 1079）。
- ydotool 绝对坐标 = 逻辑坐标 × 0.5，奇数坐标有 ±1px 取整误差。

### 未完成（诚实清单）

- **真实识图模型调用未验证**：视觉链路机制全通（mock 实测），但 ModelScope 免费
  token 需用户填入 vision.toml 后才能验证真实识别精度与延迟——这是与上游效果
  对齐的最后一块。
- `type` / `key` 大段输入未做真实任务验证（与 click 同一 uinput 链路）。
- Esc 急停 watchdog 未实现（上游 1.3.x 有）。

### linux-v1.4.1 真模型实测补记（2026-12-24 00:13）

- **真识图闭环 PASS**：魔搭 Qwen/Qwen3.8-Flash-Next，`visual_click` 真实屏幕目标（聊天输入框蓝色圆形发送按钮，纯图标无文字）
  found=true、真点击落地，端到端 3.2s（模型侧 2.8s，含整屏 grim 截图+JPEG 压缩+API 往返）
- **防误点约束真机验证**：三次描述目标不在画面时（无标题栏的 Hyprland 极简窗口、不在当前工作区的 Chrome），
  模型全部诚实返回 found=false 并说明画面实况，未发生一次乱指
- **修复**：vision.py 的独立 grim 调用未走 screen 层 Wayland 环境自愈（宿主进程无 WAYLAND_DISPLAY 时失败）→ 统一复用 wayland_env()
- **精度判据（诚实）**：小图标目标落点偏移 ≤30px（大目标可用）；文字目标应优先走 OCR 的 click_text（±1px）

### linux-v1.4.1 增补（2026-12-24 00:25）—— issue #5 两块差距补齐

- **Esc 急停守望落地**（estop.py）：batch 执行期间自动布防 evdev 守望线程（非阻塞读 /dev/input/event*，
  命中 EV_KEY code=1 按下即置位），动作间检查中止整批，回传 aborted/aborted_at/abort_reason=esc_estop；
  平时无线程零开销。真机验证：batch 三步 sleep 中 0.4s 注入物理 Esc → 0.8s 中止（原需 1.8s），aborted_at=1；
  无急停时正常 batch 不受影响。依赖：用户在 input 组（/dev/input/event* 可读），不可读时自动降级照跑。
- **window_state 增量化落地**（window_state.py）：首调全量（11 窗口实测），后续返回与上一帧的
  added/removed/changed diff，地址为主键、焦点/位置/尺寸/标题任一变化即报。工具面 11 个。
- 修一个命名冲突：server.py 工具函数 window_state 遮蔽同名模块 → import 别名 winstate。

### linux-v1.4.1 增补（2026-12-24 00:31）—— 双帧一致性 + type/key 真机实测

- **小图标精度策略落地**：locate_target_verified 双帧一致性校验（默认启用于 visual_click 与 batch 的
  visual_click 动作）——独立截两帧分别定位，两帧相距 ≤25px 才点击（取均值）；不一致触发第三帧多数表决；
  仍不一致返回 found=false 拒绝点击。真机验证：DSH 输入框蓝色发送按钮 found=true/verified=True/frames=2/
  max_dev=0.0，落点 (1165,1010) 与当前画面 ground truth 精确吻合（首测的「偏移 273px」经截图核实为
  测试基准过期——屏幕布局已变，模型定位正确，教训：视觉测试基准必须当场截屏，不许拿旧图）。
- **type/key 真机实测 PASS**：真实点击 cat 终端窗口 → type「linuxmcp-键入测试-66好」→ key enter，
  端到端 2.1s；窗口回显两行（实时回显 + Enter 提交后再回显），证明按键物理到达；ASCII 逐字符吻合。
- **修**：pkill -f 自匹配误杀测试脚本自身（AGENTS.md 已记录的坑，本次换成先查 pid 再 kill / 方括号法）。

### linux-v1.4.1 增补（2026-12-24 00:41）—— 上游指令规范同步

- 同步上游 329bf20：将「同页合批、去冗余 wait、浮层先 Esc 收起、[ESC_ABORT] 后禁止重试」
  四条规范内置进 Linux 版全局 instructions（工具名换 Linux 等价物：window_state 增量/
  click_text OCR/visual_click 双帧/Esc estop）
- estop 真机闭环补验 PASS：batch 执行中物理注入 Esc → 1.0s 中止 at=1，estop_armed=True；
  无 Esc 时 batch 不受影响
- window_state 真机补验 PASS：首调 full 11 窗口，二调 diff added/removed/changed 全 0（静止桌面）

### linux-v1.4.1 补丁（2026-12-24 01:07）—— 跨工作区盲区修复

**Bug（真实使用发现）**：grim/OCR/视觉只能看到当前工作区——目标窗口在别的工作区时，
read_ocr/visual_click/click_text 必然 found=false，且调用方得不到任何提示。

**修复**（对齐上游 ensure_window 思想）：
- 新增 `ensure_window(match)` 工具：跨全部工作区按 class/title 子串找窗 →
  `hl.dsp.focus({ window = "address:..." })` 切工作区+聚焦（0.56 dispatch 裸参数
  会被当 Lua 解析报 ')' expected，且 address 必须带 `address:` 前缀，两个坑已修）
- `read_ocr / click_text / visual_click / visual_drag / visual_check` 全部新增
  `window=` 参数：先切窗聚焦再截图定位
- `batch` 新增 `ensure_window` 动作，visual_click 动作支持 `window` 字段
- found=false 时回传体附 `hint`（当前可见窗口清单），调用方拿它纠偏描述

**真机验证**：11 窗口散布 7 个工作区——read_ocr(window=QQ) 跨工作区取回 40 行；
ensure_window 切回 DSH 桌面 ws8 True；未命中目标 hint 正常回传。

---

### 历史里程碑（内部代号，对应本仓提交）

| 提交 | 内容 |
| --- | --- |
| e347cb7 | 初版移植：六工具面 + OCR 129 行自测 5/5（当时内部叫 0.1.0） |
| f71e5fa | 物理输入真机验证 + DSH 注册热生效（内部 0.2.0） |
| f3217ff | 快视觉小脑移植 + mock 链路 PASS（内部 0.3.0） |
| 本次 | 版本号与主仓库对齐为 1.4.1，真实点击闭环 PASS，撤独立版本线 |
