# linux-desktop-mcp · Linux 版（Wayland/Hyprland）

Windows-MCP Custom（上游 `custom/`）的 Linux 移植：不搬 win32/UIA 层，搬它的
**Batch-First 架构 + 控件树/OCR 文字定位 + 精确点击/模板匹配 + 快视觉小脑**，
物理输入与截图换成 Linux 原生通道。版本号与主仓库 Windows 版对齐，当前为 **1.6.4**（对齐 Windows 1.5.0 + 多用户输入隔离根因修复 + 协作模式/隔离 AI 桌面 + 稳定性收口 + 协作接管 latch / OCR 预热与终端快路径 + 同进程多命名隔离会话 / 高级 batch 控制流 + OCR 语言快路径/多语言预热 + 会话聚焦原子化/soak + LibreOffice Calc 表格动作 + 默认隔离桌面门控/宿主 opt-in + 静默放置不抢宿主焦点/多进程并发自动隔离）。

## 架构映射（Windows → Linux）

| Windows 版 | 本版 |
| --- | --- |
| UIA a11y 树 / IA2 | **AT-SPI**（常驻桥；按窗口 pid 对齐；活动窗口自动优先，毫秒级） |
| SendInput 物理输入 | **Wayland 虚拟指针/虚拟键盘**（`zwlr_virtual_pointer_manager_v1` + `wtype`；只作用于当前用户 `WAYLAND_DISPLAY`，不再使用全局 uinput/ydotool） |
| dxcam 截屏 | **grim**（Wayland 原生；自动探测/校验 Wayland 会话环境；支持内存抓图） |
| Windows 系统 OCR | **tesserocr 常驻 API**（chi_sim+eng fast，TSV 词级行聚合、CJK 去空白归一化） |
| Batch 工具面 | 同构：一次调用串多动作 + 增量状态回传 + 真实步间节拍（120ms） |
| **快视觉小脑 1.4.x** | 同构移植（`vision.py`）：visual_click / visual_drag / visual_check |
| **1.5.0 精确点击** | 真实轨迹 5 步 + 悬停 40ms + 按下保持 60ms + 松开停留 60ms（`input.click`）；`type` 在 Electron/Chromium 自动改 paste |
| **1.5.0 模板匹配** | `capture_template` / `wait_template` / `click_template`（只存内存，numpy FFT 互相关） |
| **1.5.0 新 Batch 能力** | `maximize_window` / `hover` / `drag` / `on_error:"skip"` / `allow_dialog` / `verify_effect` / `state_mode` / `shortcut` keys 列表 |
| **1.5.0 弹窗拦截** | 绑定窗口后的焦点守卫：盲输入步遇到模态对话框/焦点切换返回 `[MODAL_DIALOG]` / `[FOCUS_CHANGED]`；多窗口歧义 `[WINDOW_AMBIGUOUS]` |
| Esc 急停 | `estop.py`：evdev 守望仅 batch 期间布防（只开物理 KEY_ESC 键盘 + arm 前清空排队旧事件 + 跳过 ydotool/lmcp 合成设备，arm/disarm <1ms） |

## 环境要求

- Linux + Hyprland（其他 Wayland 合成器只需给 grim/hyprctl 的对应实现）
- `wtype`（Wayland 虚拟键盘）+ `wayland-client`/`gcc`/`wayland-scanner`（用于 `native/vptr/build.sh` 编译虚拟指针 helper；已随仓库提供编译产物 `src/linux_mcp/bin/vptr`）
- `grim`、`tesseract`（系统 tessdata 需有 eng；chi_sim 随仓库携带）
- [uv](https://docs.astral.sh/uv/)（模板匹配依赖 numpy，已在 pyproject.toml）

中文 OCR 数据已随仓库携带（`assets/tessdata/chi_sim.traineddata` 与 `assets/tessdata-fast/eng.traineddata`，
来自 [tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast)，Apache-2.0）。

## 安装与自测

~~~bash
cd linux
uv sync
uv run python selftest.py   # 只读链路 37 项：socket/Hyprland/旧签名自愈/grim/OCR/词盒/模板/急停/节拍/a11y判据/键盘序列/OCR选中灰度/急停过滤/编号折叠/a11y大表跳过/X11 socket/语义动作归一化/剪贴板读取/a11y bounds/用户活动判定/用户优先拦截/协作接管 latch/长文本分块/batch 中途让出/终端 OCR 快路径/OCR 缓存元数据与预热/OCR 语言快路径与多语言预热/高级 batch 控制流/同进程多会话接口/会话失败回切故障注入/Calc 表格解析与 TSV 校验/默认隔离桌面门控
~~~

## 作为 MCP 服务器运行

~~~bash
.venv/bin/linux-desktop-mcp     # stdio transport（比 uv run 每次重建快 5-10s）
~~~

### 注册进 DSH

在活动 profile 的 `cordis.patch.yml` 加一条 mcp-client 行（热生效，无需重启）：

~~~yaml
- insert:
    - id: mcp-linux-desktop
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: linux-desktop
        transport: stdio
        command: /path/to/windows-mcp-custom/linux/.venv/bin/linux-desktop-mcp
        args: []
        failOnStartupError: false
~~~

### 接入 Capy（MCP 服务器）

Capy 设置 → MCP & plugins → 添加服务器 → STDIO，或在会话里用 Capy 的 MCP 设置卡添加：

- **Command**：`/path/to/windows-mcp-custom/linux/.venv/bin/linux-desktop-mcp`
- **Arguments**：无
- **Working directory**：`/path/to/windows-mcp-custom/linux`
- 环境变量无需填写（Hyprland 旧签名、Wayland 环境均由服务端自愈）

## 工具面（Batch-First）

| 工具 | 用途 |
| --- | --- |
| `batch` | 批量动作 + 增量状态回传。动作：click/click_text/invoke_text/set_text/move/type/paste/key/scroll/drag/hover/ensure_window/switch/maximize_window/wait_text/sleep/state/await_window/expect/read/yield/if_text/while_not_text/select_cell/paste_grid/read_cells/visual_click/visual_drag/visual_check/capture_template/wait_template/click_template |
| `ensure_window` | 跨工作区按 class/title 聚焦目标窗口；完全在屏外的窗口自动浮动并移回可见区 |
| `click_text` | a11y 优先 / OCR 兜底，按匹配字词并集中心点击（非整行中心）；支持 `window` + `region` + `exact` + `verify_effect` |
| `wait_text` | 轮询等待文字出现（a11y 优先 / 只有 frame 时自动 OCR，支持 `window` + `region` + `exact`） |
| `read_ocr` | 读屏幕文字；a11y 有实际内容节点时走 a11y（毫秒级），只有顶层 frame 或不在总线时自动回退 OCR；终端/自绘界面跳过 a11y 探测直接 OCR；同图结果短缓存（`cache_hit=true`）；可传 `source=ocr` 强制 OCR；可传 `lang`（`eng` 纯英文快路径 / `chi_sim` 中文 / 默认 `chi_sim+eng`），返回实际 `lang` |
| `read_a11y` | 读 AT-SPI 控件树文本 / 可交互节点（`match` 省略时读当前活动窗口） |
| `a11y_invoke` | 通过 AT-SPI Action 接口触发控件默认动作（press/click/activate/select 等；QQ/DSH 按钮可用） |
| `a11y_set_text` | 通过 AT-SPI EditableText 接口直接设置文本控件（GTK/Qt 等；不支持时返回错误） |
| `clipboard_get` / `clipboard_set` | 读取/写入系统剪贴板文本（wl-paste / wl-copy，写入会确认已持有） |
| `launch_app` | 按命令或 `.desktop` 启动应用，可选 `wait_window` 等窗口出现 |
| `desktop_state` | 窗口清单 + 活动窗口 + 光标位置 + X11 socket 自愈状态 + 协作/隔离会话状态（精简回传，控 token 体量） |
| `desktop_session` | 默认自动隔离：桌面工具首次调用自动启动隔离会话；`start(name?)` 手动启动/切换（同进程可保留多个命名会话），`switch(name)` 切换，`host` 显式 opt-in 宿主桌面（仅用户明确要求时），`stop(name?/all?)` 停止，`status`/`list` 查看会话列表与 `auto_isolate`/`host_opt_in` |
| `window_state` | 窗口状态增量化（首帧全量，后续 diff） |
| `screenshot` | 截屏返回路径 |
| `visual_click` / `visual_drag` / `visual_check` | 快视觉小脑：识图模型定位/拖拽/验收（`refine` 默认开启裁剪复核；a11y 命中语义防混 `[VISUAL_MISMATCH]`） |
| `vision_status` | 快视觉配置与连通性 |
| `select_cell` | 在 LibreOffice Calc 选中单元格/连续区域（Name Box；支持 `Sheet2.A1` / `'My Sheet'.A1`；阻塞对话框 `[CALC_DIALOG]`、无效引用 `[CALC_REF_INVALID]`） |
| `paste_grid` | 把二维数组以 TSV 粘贴到 Calc 并读回校验（1000 行/256 列/10000 格；默认拒绝不等宽行，`pad_rows=true` 补齐；不一致 `[GRID_UNVERIFIED]` 不自动重贴） |
| `read_cells` | 读取 Calc 单元格/区域显示值（`cells` 最多 64 个地址或 `range='A1:D4'`；返回与请求区域同形状 `rows`，地址列表附 `cells` 映射） |

### Batch 关键语义（v1.5.0）

- **步间节拍**：默认每步之间 120ms（`LINUX_MCP_STEP_DELAY_MS` 可调），修正旧版「声明有节拍但实际零间隔」导致 DSH 里 ctrl+l 后立刻 type 丢字/打偏的问题。
- **顶层 `window=`**：自动 `ensure_window` 并绑定目标窗口；后续盲输入步若活动窗口变成别的程序/模态对话框，返回 `[MODAL_DIALOG]`/`[FOCUS_CHANGED]` 并暂停派发（具名步 click_text/visual_click 仍可操作对话框；给该步标 `allow_dialog:true` 或显式 `window=...` 放行）。
- **`state_mode`**：`auto`（默认，首调全量、后续只回 diff）/ `diff` / `full` / `none`。
- **`verify_effect: true`**：点击前后 280x200 区域灰度差分，无可见变化返回 `[CLICK_NO_EFFECT]`，不假装成功。
- **`on_error: "skip"`**：单步失败跳过并继续；下一步派发前校验前台仍属于绑定窗口（否则 `[SKIP_STATE_INVALID]` 暂停整批）。
- **`capture_template`**：`region=[left,top,right,bottom]`（4–512px，只存内存，最多 8 个 / TTL 600s）；`wait_template` / `click_template` 默认阈值 0.9、超时 3s，低分不点击。
- **别名兼容**：click/move/hover 支持 `x,y` 或 `loc:[x,y]`；key 支持 `name` 或 `key`；`shortcut` 支持 `keys` 列表（兼容 hotkey/press），`double_click`/`right_click` 自动归一；click_text/wait_text 支持 `text`/`target`；ensure_window 支持 `match`/`name`/`window`；drag 支持 `from`/`to`；sleep 支持 `ms` 或 `duration`（秒）。
- **绑定窗口作用域**：顶层 `window=...` 或 `ensure_window` 绑定后，`click_text`/`wait_text`/`visual_*`/模板步骤自动限定在绑定窗口内，焦点被抢也不会点到别的窗口；同优先级多个候选返回 `[WINDOW_AMBIGUOUS]` 不静默选第一个。

### DSH 控制电脑专项优化（v1.5.0）

- **旧 Hyprland 签名自愈**：DSH 进程继承重启前的 `HYPRLAND_INSTANCE_SIGNATURE` 时，旧版所有 hyprctl 调用直接失败（`Couldn't connect to ...socket`）；现在每次调用校验 socket，失效自动发现 `/run/user/$UID/hypr/` 下存活实例。
- **活动窗口 a11y 快路径**：`read_ocr` / `click_text` / `wait_text` 不传 `window` 时也会先试当前活动窗口的 AT-SPI 树；DSH 窗口实测 190ms（旧版全屏 OCR ~5.5s），只有 a11y 无内容（如 Capy 仅暴露标题 1 行）才回退 OCR。
- **中文 OCR 归一化 + 低置信度兜底**：OCR 结果字间空格不再导致 `click_text` 漏命中；细体/小字号英文整图 conf=0 时降级接受，不再返回 0 行。
- **真实步间节奏 + 增量状态**：降低 DSH 每轮工具调用的 token 与失败率。
- **精确点击 / 真实拖拽**：修正旧 `_press_and_drag` 把 `0xC0`（完整点击）误当按住的 bug；现在 down=0x40/up=0x80 真实拖拽（Tk 画布实测连续 B1-Motion）。
- **屏外窗口拉回**：Hyprland scrolling 布局把窗口放到 x=2739 时，`ensure_window` 自动浮动+移回焦点显示器内。
- **急停开销**：旧版每次 batch disarm 要等打开 26 个 event 设备（~370ms）；现在只开 4 个带 KEY_ESC 的键盘设备并常驻复用，实测 arm/disarm 0.7ms。
- **ydotoold 自愈 + type 参数修正**：ydotoold 静默死亡时尝试拉起已启用的用户单元；`ydotool type` 改用官方 `--key-delay`（旧 `--delay` 是未识别参数）。

### Capy 内置浏览器控制要点（v1.5.1）

- Capy 桌面版也是 Electron；未启用 renderer a11y 时 AT-SPI 只有 1 个 `frame` 标题节点。
  v1.5.1 起 `read_ocr`/`click_text`/`wait_text` 会识别 frame-only 并自动回退 OCR，
  不再把窗口标题当屏幕文字，也不会把 frame 标题当命中点击整窗中心。
- 已在 `~/.local/bin/capy` 加上 `GNOME_ACCESSIBILITY=1` 与 `--force-renderer-accessibility`
  （备份 `~/.local/bin/capy.bak-a11y-20270101-205144`）；**重启 Capy 后**内置浏览器页面节点
  可直接走 AT-SPI 毫秒级读取/定位。当前未重启的 Capy 进程自动走 OCR。
- 暗色界面 OCR：中文查询走 Otsu 阈值去背景 + 1.5x 放大 + `chi_sim`（中文按钮/标签更全），
  英文查询走反相 + `eng`（~0.8-1.1s）；`click_text` 按匹配字词并集中心点击，长行不会点偏。
- 输入框/地址栏用 `type`（默认 `auto`，Capy/DSH/Chrome 与终端自动改 `paste`；终端自动用
  Ctrl+Shift+V，其余 Ctrl+V）或显式 `paste`；`method:"type"` 可强制 wtype 逐字输入。
  粘贴前会确认 `wl-copy` 已持有剪贴板内容。
- 建议 `batch(window="capy", ...)` 绑定 Capy 窗口；多窗口时用完整标题或 address 消歧。
- 服务端只返回单份 JSON（已关闭 FastMCP structuredContent 重复拼接，Capy 端回传体量减半）。

### 输入 / 全选 / 快捷键实测与修复（v1.5.2）

- **Ctrl+A 全选后 OCR 不再空读**：full/ascii/cjk 浅色路径统一转灰度 `L` 再反相/识别。
  实测全选高亮截图修复前 `read_text=''`、`find_text` 全 False；修复后完整读出文字，
  `find_text('DBLBTN')` score=0.95。页面 Ctrl+A 实测选中 129 字符（含顶部与底部
  `BOTTOM-MARKER`），输入框 0-15:15 全选；Ctrl+C 剪贴板含首尾标记。
- **组合键原子发送**：`input.key` 改用单次 `ydotool key --key-delay 40 <整组>`，
  修饰键逆序松开；`KEYMAP` 补全 F1-F12、insert/capslock/numlock/scrolllock/print/pause/menu、
  control/option/super/meta/cmd/altgr 别名；支持 shifted 符号（`ctrl+plus`、`ctrl++` 等）。
- **Esc 急停不再误中止**：`arm()` 前 drain 已排队事件，并跳过 ydotool/lmcp 合成键盘；
  Esc 关右键菜单后下一批不再返回 `abort_reason:"esc_estop"`，batch 内 `key esc` 不会自中止。
  模拟物理键盘 Esc 仍正常触发急停。
- **绑定窗口滚轮**：`batch(window=..., scroll dy=...)` 未给 `loc/x,y` 且光标在窗口外时，
  先移到绑定窗口中心再滚（实测光标 (4,4) 仍把目标页从 `SCROLL:120` 滚到 `SCROLL:600`）。
- **真机验证**：左键/右键（真实菜单开/关像素差分 0.0418→0.0）/双击/中键/拖拽选中 45 字符；
  Ctrl+C/V/X/Z、Ctrl+Shift+K、Ctrl+L 地址栏导航、Ctrl+F 查找滚动、Ctrl+Plus 缩放、
  Tab/Shift+Tab、Backspace、F5 重载、batch `shortcut keys` 全部通过。

### Excel / 表格（LibreOffice Calc）延迟与修复（v1.5.3）

- 测试工作簿：`~/Downloads/lmcp_excel_latency_test_*.xlsx`（2 sheet、30 行数据 + 公式），用 LibreOffice Calc 26.8.3 真机打开并操作，测完删除。
- **a11y 大表卡死修复**：LibreOffice Calc 的 AT-SPI 树极大，旧版 worker 无超时且 `get_child_count` 巨大时仍逐子节点调用，实测查询卡 >90s、soffice CPU 74%。现在 worker 有 2.5s 遍历预算 + 节点上限立即中止，主进程 `select` 超时 5s 杀/重启桥；`libreoffice-calc`/`soffice` 自动跳过 a11y 并按 pid 熔断，直接走 OCR。`read_a11y` 19.6ms 返回 skipped；关闭确认框点击从 2595ms 降到 379ms。
- **OCR 编号折叠匹配（防错行）**：小字号单元格 OCR 常读成 `(ORD-1001`、`oRD-1oo5`、`JORD-1015`，旧模糊匹配把 `ORD-1001` 误配到 `JORD-1015`（matched `ORD-101`，score 0.933）。含数字查询新增形近字折叠（o→0、l/i→1、s→5、b→8、z→2、g→6）+ 等长精确子串；模糊兜底禁止短窗且要求 ≥0.9。实测 `ORD-1001`→row2 score 0.95，`JORD-1015` 不再误配 `ORD-1001`，`ORD-1001..1030` 全部可定位。
- **实测延迟（MCP stdio 端到端）**：打开 xlsx 到窗口 1.0–2.2s；`ensure_window` 18–65ms；`desktop_state` 15–33ms；`window_state` 13–17ms；`maximize_window` 331–337ms；`read_a11y`（跳过）20ms；`read_ocr` 整窗首次/刷新 2.2–3.1s、同屏缓存 122–127ms、裁到表格区域 1406ms；`wait_text` 1.1–1.2s；`click_text` 同屏缓存 375–380ms、换屏后 2.2–2.3s；`type` 12 字符 517–529ms；`key enter` 167ms；`batch` 点击+输入+回车 2.05–2.10s；`screenshot` 120ms；Ctrl+Q 关闭 298ms；不保存对话框 379ms。
- **验证方式**：输入 `LMCP-EDIT-OK`/`LMCP-BATCH-OK`/`LMCP-SHEET2-OK` 后按 Up + Ctrl+C，`wl-paste` 精确匹配三个值；切换「说明」sheet 后 OCR 命中 `TARGET-CELL`/`STATUS:READY`。
- **边界**：本机 WPS 表格（`et`）依赖 Qt xcb，当前 `DISPLAY=:3` 无可用 X socket/auth，启动即退出/段错误，未能实测 WPS；本次数据为 LibreOffice Calc。`read_ocr` 默认 `limit=120` 可能截断大表行，大表建议传 `region` + 更大 `limit`（实测区域 OCR 1.4s、213 行）。

### 多用户输入隔离根因修复（v1.5.5）

- **根因**：旧版 `input.py` 走 `ydotool`（内核 `uinput` 全局虚拟设备 `/dev/input/event*`），`wheel.py` 还自建 `/dev/uinput` 的 `lmcp-wheel`。本机多个用户 Hyprland 并存；设备默认 `group=input 660`，ACL 只在后续 open 生效，3 秒轮询的 `uu-input-guard` 赢不了 libinput 热插拔毫秒级竞争。其他账户（Elysia 在 `input` 组；Echo_Curtai 曾被旧版 guard 时间启发式误锁过 event22）的 Hyprland 持有句柄后，本会话的点击/按键/滚轮会同时送到它们桌面。
- **修复**：鼠标移动/按键/拖拽/滚轮改走 `zwlr_virtual_pointer_manager_v1`（`native/vptr` C helper），键盘/文本/粘贴改走 `wtype`（`zwp_virtual_keyboard_manager_v1`）；两者只连接当前用户的 `WAYLAND_DISPLAY`（arlune 的 `wayland-1`），事件不会离开当前 compositor，也不再创建 `/dev/uinput` 设备或启动 `ydotoold`。`wheel.py` 改为兼容转发层，旧 `ydotoold` 用户单元已停用并改名备份（`ydotoold.service.disabled-v155`）。
- **验证**：真机 Qt 测试窗口（Wayland）验证左/右/中键、拖拽、滚轮上下/左右方向、文本输入、Ctrl+A/C、粘贴；MCP stdio 新进程 `batch`（click/type/key/scroll）通过；`selftest` **21/21 PASS**；停用 `ydotoold` 后全链路仍正常，无 `ydotoold` 进程/设备。

### QQ 操作与 Ctrl+C 崩溃根因（v1.5.4）

- **崩溃根因（已定位到指令级）**：2026-12-26/29/31 的 QQ 崩溃 tombstone 全部相同：`wrapper.node+0x667676f`，`SIGSEGV fault addr=0xe8`。反汇编 `wrapper.node` 0x6676750 处：`XInitThreads()` → `XOpenDisplay(NULL)` → `mov 0xe8(%rax),%rax`；`XOpenDisplay` 返回 NULL 时直接崩在 0xe8。QQ 剪贴板仍是 X11 实现，复制/Ctrl+C 时会起这个 X11 剪贴板线程。
- **为什么链接会丢**：rootless Xwayland 只提供 `/tmp/.X11-unix/X3_`；`systemd-tmpfiles` 的 `D /tmp/.X11-unix 1777 root root 1h` 会清理超过 1 小时的条目（live socket 会跳过，**符号链接不会**）。QQ 启动时 `qq-fixed` 建的 `X3 -> X3_` 链接丢失后，运行一段时间再复制就崩；12/29、12/31 的崩溃都发生在 X11 模式启动数小时后，并非 clipbridge 的内容 bug。
- **修复**：
  - `~/.local/bin/qq-fixed`（备份 `qq-fixed.bak-x11socket-20270101-224105`）：`fix_x_socket` 修复断链；启动后每 2s 看护补齐（`exec` 后 `$$` 即 QQ 主进程 PID）；`--doctor` 修正 X11 模式“未注入”误报并新增 X11 socket 检查。
  - 用户级 systemd 服务 `xwayland-x11-socket-link.service`（`~/.local/bin/xwayland-x11-socket-link`）：每 2s 为当前用户自己的 `X*_` socket 维护 `Xn -> Xn_` 符号链接，即使 QQ 没开也保护其他 X11 应用。
  - MCP 新增 `x11socket.py`：`input.key` / `input.paste` 发送前自动 `ensure_display_socket()`；`desktop_state` 返回 `x11_socket` 并在缺失时自愈。
- **真机验证**：`qq-fixed --doctor` 19 通过 / 6 提醒 / 0 失败；删除 `/tmp/.X11-unix/X3` 后 1s 内服务重建；MCP 在 QQ 搜索框输入 `lmcp-copy-test` → Ctrl+A → Ctrl+C，剪贴板精确得到 `lmcp-copy-test`，QQ PID 135177 存活、窗口仍映射、无新 tombstone（仍为 13 条）。测试后清空搜索框、QQ 移回工作区 2、焦点恢复 Capy。
- **QQ 操作提示**：实测 QQ 主窗口按 `Esc` 会把主窗口隐藏/取消映射（不是 MCP 崩溃）；操作 QQ 时不要用 `key esc` 关弹窗；若窗口被隐藏，可用 `DISPLAY=:3 xdotool windowmap <window-id>` 恢复。QQ 的 AT-SPI 控件树可用（约 100–130 行、~300ms），`click_text` / `a11y_invoke` 均可用。

### AT-SPI 语义动作 / 剪贴板 / 应用启动（v1.5.4）

- **语义动作**：新增 `a11y_invoke(text, match?, action?, exact?)` 与 `a11y_set_text(text, value, match?)`，batch 里对应 `invoke_text` / `set_text`。worker 支持 AT-SPI `Action` / `EditableText`，优先选择 `press/click/activate/open/select/...`（跳过 `showContextMenu`）；没有 extents 的节点、bounds 过滤为空时自动回退全树；修复 `_dedupe` 误删同名可编辑节点（GTK label 与 text entry 同名重叠时保留 text entry）。
- **真机验证**：`zenity --entry` 测试：`a11y_set_text("hello", "lmcp-set-ok")` 返回 `verified: true`，随后 `a11y_invoke("OK")` 触发按钮 `click`，zenity 输出 `lmcp-set-ok`；`batch` 的 `set_text` + `invoke_text` 同样通过；QQ `a11y_invoke("搜索", action="activate")` 成功；QQ/DSH a11y 仍可用（129/255 行）。
- **剪贴板**：`clipboard_get` 读取文本（非文本时返回 types），`clipboard_set` 写入并确认（`wl-copy` 用 `start_new_session` 驻留，跨命令仍有效）。
- **启动应用**：`launch_app(command, wait_window?, timeout?)`，字符串按 `shlex` 拆分（不经 shell），单个 `.desktop` 走 `gtk-launch`；实测启动 zenity 到窗口出现 218ms。
- **浏览器说明**：当前用户 Chrome 未带 `--force-renderer-accessibility`，AT-SPI 只有 frame，`read_ocr` / `click_text` 自动走 OCR，键盘快捷键（Ctrl+L/T/W/F 等）正常；需要 Chrome 语义 a11y 时可带该参数重启或用 `launch_app` 启动带参数的实例。

### Electron / DSH 内置浏览器控制要点

- DSH 桌面版的「内置浏览器」是 Electron 内嵌 webview，不在 Hyprland 窗口列表里；
  用 `window="deepseek-ai-dsh-desktop"` 聚焦 DSH 窗口，再用 `region="x,y,w,h"` 裁到浏览器面板。
- a11y 匹配按 **窗口 pid** 对齐 AT-SPI 应用（窗口 class `deepseek-ai-dsh-desktop`
  ↔ 总线应用名 `open-deepseek-harness-desktop` 名字不同）；可用时
  `read_ocr` / `click_text` 走 a11y（~0.2-1.0s、带精确坐标），不可用时回退 OCR。
- 输入框/地址栏文本优先用 `batch` 的 `paste`（`wl-copy` + Ctrl+V）；虚拟键盘 `type`
  在 Electron 输入框仍可能丢字符/串字符（可用 `type` 的 `method:"paste"` 等价）。
- 滚轮 `dy>0` 向下、`dy<0` 向上；`batch` 里可传 `x,y` 先移过去再滚，避免滚到别的滚动容器。

### 协作模式与隔离 AI 桌面（v1.5.6）

**问题**：Wayland 单 seat 下，旧版通过当前 compositor 的 `zwlr_virtual_pointer` + `wtype` 注入输入，AI 的虚拟指针/键盘和用户的物理键鼠共享同一个光标与焦点。用户一开始使用电脑，AI 的下一步移动/点击/输入就会和用户抢鼠标、抢焦点、抢输入框，表现为「AI 一控制电脑，我就没法用电脑了」。

**解决思路（两层）**：

1. **协作模式（默认开启，用户优先）**：同一桌面内不追求「物理上不碰光标」，而是保证用户永远能随时接管。
   - `user_activity.py` 常驻只读监听物理 evdev 键鼠（不 grab、不消费事件；跳过 `ydotool`/`lmcp`/`uu-remote`/`wtype` 等合成/远程设备；跳过只有 abs 的键盘传感器节点）。
   - 用户有物理键鼠活动（按键、鼠标键、移动、滚轮、触摸）时，所有输入入口（`input.click/move/type/key/scroll/drag/paste`）、`ensure_window`/`maximize_window`、`click_text`/`a11y_invoke`/`a11y_set_text`/`visual_click`/`visual_drag`/`launch_app`/`clipboard_set` 都会立即让出；`batch` 直接中止并返回 `[USER_INTERRUPTED]`（`aborted=true, abort_reason="user_interrupted", user_interrupted=true`），不重试、不重放、不抢焦点。
   - 只读步骤（`read_ocr`/`read_a11y`/`wait_text`/`sleep`/`state`）不受影响；用户正在操作时 `ensure_window` 不会切窗/抢焦点。
   - 默认空闲阈值 350ms（`LINUX_MCP_USER_IDLE_MS`）；v1.5.8 起增加**接管 latch**：检测到用户活动后保持让出，直到用户连续安静 `LINUX_MCP_USER_RESUME_MS`（默认 1200ms）才恢复 AI 操作，避免用户短暂停顿就被抢回焦点。可设 `LINUX_MCP_COOPERATIVE=0` 关闭协作模式（自动化脚本在无人值守时也可关闭）。
   - 长文本逐字输入（`method="type"`）按约 0.5s 分块（默认 12ms/字符时每块 42 字符），每块前检查用户活动；用户中途接管会立即抛 `[USER_INTERRUPTED]`，`batch` 中止并标记 `user_interrupted=true`，不会继续打完剩余文本。
   - `desktop_state` 返回 `cooperative` 状态（`enabled`/`isolated`/`active`/`yielding`/`takeover`/`idle_ms`/`threshold_ms`/`resume_ms`/`last_device`）。

2. **隔离 AI 桌面（真正不影响用户界面）**：`desktop_session(action="start")` 在当前 Hyprland 内启动一个嵌套 Hyprland（Aquamarine Wayland backend，独立 seat/焦点/Wayland socket/Hyprland IPC/剪贴板）。
   - 启动时宿主创建一个离屏 headless 输出（v1.5.7 起按进程唯一为 `LMCP-AI-<pid>`、唯一工作区，并校验嵌套窗口确实落在离屏输出上），并恢复用户原来的显示器与窗口焦点；嵌套窗口在离屏显示器上持续渲染，因此 `grim`/OCR/视觉截图不会卡住，用户物理显示器完全不受影响。
   - 本进程环境切到嵌套会话（`XDG_RUNTIME_DIR`/`WAYLAND_DISPLAY`/`HYPRLAND_INSTANCE_SIGNATURE`），所有现有 MCP 工具（`batch`、`click_text`、`read_ocr`、`read_a11y`、`visual_*`、`clipboard_*`、`launch_app`、`screenshot`、`window_state`…）无需改动即可在隔离桌面内工作；`user_activity` 在隔离会话中自动停用，用户可在宿主桌面同时操作，互不干扰。
   - `desktop_session(action="stop")` 杀掉嵌套 Hyprland 及其应用、移除 `LMCP-AI-<pid>` 离屏输出、恢复宿主环境；`desktop_state` 返回 `session`（`mode: isolated/host`、`pid`、`session_id`、`runtime_dir`、`size`、`headless_output`、`workspace`）。
   - 真机验证：隔离会话内 `launch_app("foot ...")` → 窗口出现在嵌套 Hyprland；`batch` 的 `type`/`key`、`screen.shoot`（`grim`）、`clipboard_set/get`、`input.socket_ok`、`read_ocr(source="ocr")` 全部通过；`stop` 后宿主环境/焦点/显示器恢复，无残留进程或 `LMCP-AI` 输出。
   - 边界：需要宿主也是 Hyprland；v1.5.6 时期启动瞬间仍会短暂抢焦点约 0.3s（用户活跃时 start 返回 `[USER_INTERRUPTED]`；**v1.6.4 起已改为静默放置，不再抢宿主焦点**，见下）；v1.5.7 起每个 MCP 进程使用唯一离屏输出/工作区，可多进程并发；v1.6.0 起同一进程也支持多个命名隔离会话（共享离屏输出、各自独立 runtime/工作区/应用，见下节）；隔离会话里打开的是新应用，宿主上已打开的窗口不会自动迁移。

### 终端命令行输入实测与根因修复（v1.5.6）

按「真实案例测终端输入速度、找问题与出处」在隔离会话 foot 终端实测，发现并修复 3 个输入层缺陷：

1. **wtype 修饰键残留（根因：`input._wtype_args` / `PASTE_MODIFIERS` 只有 `-M` 没有 `-m`）**：`key("ctrl+c")` 或 `paste` 的 Ctrl+V / Ctrl+Shift+V 发送后，foot 里 Ctrl/Shift 仍处于按下状态；后续输入的空格、`>`、`/`、`.`、`-`、数字、回车变成 `;5;32~` / `;6;13~` 等 modifyOtherKeys 序列，命令不执行（实测截图可见 `echo;6;32~...`）。修复：组合键与粘贴修饰键在 key 之后按逆序显式 `-m` 释放。
2. **终端粘贴键位自动识别**：foot 默认粘贴是 Ctrl+Shift+V，旧默认 Ctrl+V 在 foot 进入 quoted-insert，`batch` 仍返回 `ok:true` 但命令没上屏（静默失败）。修复：`paste`/`type` 的 `modifier` 省略时按活动窗口自动选择——foot/kitty/alacritty/wezterm/gnome-terminal/konsole/xterm 等终端用 `ctrl_shift`，其余 GUI 用 `ctrl`；显式 `modifier` 可覆盖。
3. **终端长命令默认走粘贴快路径**：旧版终端 `type` 走 wtype 逐字 12ms/字符；现在 `type` 默认 `auto` 在终端也走剪贴板粘贴（自动 Ctrl+Shift+V），`method:"type"` 仍强制逐字。

**MCP stdio 端到端实测（隔离会话 foot 1280×720，文件落盘逐例校验；中位数）**：

| 场景 | 字符数 | 修复后默认 auto | 强制 `method:"type"` | 结果 |
| --- | --- | --- | --- | --- |
| 短命令 | 50 | **311.8ms**（5/5） | 1147.5ms（3/3） | 默认快 3.7× |
| 长命令 | 169 | **322.7ms**（3/3） | 3098.3ms（2/2） | 默认快 9.6× |
| 特殊字符 `A|B>C;D$E` | 55 | **329.4ms**（3/3） | 1232.8ms（2/2） | 默认快 3.7× |
| 中文 `中文测试-OK` | 47 | **298.9ms**（3/3） | 1094.2ms（2/2） | 默认快 3.7× |
| `ctrl+c` 后继续输入 | 46 | **337.9ms**（3/3） | — | 修复前修饰键残留导致后续全部失败 |
| 显式 `paste`（自动/ctrl_shift） | 50/52 | 297.5ms / 307.9ms（3/3） | — | 均成功 |

其他同会话延迟：`key Return` 156ms；`clipboard_set/get` 6.3/6.8ms；`desktop_state` 17.7ms；`window_state` 18.4ms；`ensure_window` 15.6ms；`screenshot` 54.5ms；`read_ocr(window="foot")` 74–2297ms（中位 1186ms）；`launch_app` foot 110–1109ms、zenity 328–435ms；`desktop_session` start 464–1252ms（3 次空启停 464/561/743ms）、stop 2.53–2.54s；协作守卫 `should_yield` 0.0016ms / `status` 0.0019ms（200 次中位）。zenity a11y：`a11y_set_text` 41ms（`verified:true`）、`a11y_invoke("OK")` 38ms，输出 `lmcp-a11y-ok`；`read_a11y` 28ms 但 zenity extents 全 0 导致树为空（已知边界，语义动作不受影响）。

**边界**：v1.5.7 起显式传 `modifier:"ctrl"` 给终端会直接报错并提示键位（不再进入 quoted-insert）；终端自动粘贴会覆盖系统剪贴板（与 Electron 自动粘贴一致）。`selftest` 新增「wtype 修饰键释放与终端粘贴自动键位」，**24/24 PASS**（v1.5.7 扩到 26/26）。

### 稳定性收口与回归基准（v1.5.7）

- **a11y 宿主 D-Bus 回退**：隔离会话的 `XDG_RUNTIME_DIR` 是 `/tmp/lmcpai...`，旧版 a11y worker 缺 DBUS 时会拼错 bus 路径直接 EOF；现在统一走 `session.host_runtime_dir()/host_dbus_address()`（宿主 `/run/user/<uid>/bus`），`launch_app` 子进程也补 `DBUS_SESSION_BUS_ADDRESS`。把 MCP env 的 DBUS 去掉实测仍能正常控制 zenity。
- **zenity/GTK4 局部/零 extents 回退**：`read_a11y` 之前对 zenity 返回空树（局部坐标 `(0,0,w,h)` 被屏幕 bounds 全过滤）。现在保留兜底节点并标 `no_extent:true` / `extent_unreliable:true`，`read_a11y` 返回 `Name?`/`OK` 且 `usable=true`；`a11y_find` 过滤无可靠坐标节点，`click_text`/`wait_text` 自动回退 OCR；`a11y_set_text`/`a11y_invoke` 语义动作正常（zenity 输出验证通过）。
- **多隔离会话与 stale 清理**：输出 `LMCP-AI-<pid>`、工作区 `1000+pid%100000`、`session_id`、registry `/tmp/lmcpai-sessions-<uid>/<pid>.json`；start/stop 用 flock 跨进程串行化；start 清理已死进程的 runtime/output（按输出名 pid 判活，不误删活跃会话），宿主显示器跳过 `LMCP-AI-*`；两进程并发 start 实测各自独立输出/工作区、host_monitor 均为 HDMI-A-1，stop 后仅 `HDMI-A-1`。
- **离屏放置校验**：start 先聚焦离屏输出/工作区并轮询校验，再启动嵌套 Hyprland；移动后校验宿主 client 的 monitor/workspace 确实在离屏输出，失败则中止清理，绝不把窗口留在用户显示器（修复竞态导致 grim 15s 超时）。
- **启停提速与协作守卫**：stop 不再把僵尸当存活并主动 reap，典型 0.07–1.1s（旧版固定 2.53s）；用户正在操作物理键鼠时 `desktop_session(start)` 返回 `[USER_INTERRUPTED]` 不抢焦点。
- **终端键位细分/防呆**：xterm/uxterm/rxvt/urxvt 自动 Shift+Insert（`shift_insert`），其余终端 Ctrl+Shift+V；终端里显式 `modifier:"ctrl"` 直接报错并提示键位，不再静默污染输入；foot 实测 `shift_insert`、多行粘贴 `M1\nM2` 通过。
- **仓库内基准/回归**：`linux/.venv/bin/python linux/bench/bench_mcp.py --quick`（13.0s）或完整模式（44.2s，12 项 checks），在隔离会话中真实走 MCP stdio，逐项校验文件/输出并检查宿主显示器与残留，失败退出码非 0。完整模式实测：终端 auto 短/长/特殊/中文 300.8/303.1/301.0/299.0ms（强制逐字 1277.9/3310.6/1448.3/1297.1ms）；`ctrl+c` 后 303.9ms；`screenshot` 38.4ms；`read_a11y` zenity 345.7ms；`click_text` OCR 429.5ms；`selftest` **26/26 PASS**。
- 边界：本机未安装 xterm，shift_insert 映射由单测 + foot 显式 shift_insert 验证；`read_ocr` 仍 1.2–2.4s（P1 已在 v1.5.8 优化）；start 瞬间曾短暂抢焦点约 0.3s（**v1.6.4 起已改为静默放置**）；同一进程同时只维护一个隔离会话（v1.6.0 起支持多命名会话）。

### OCR 语言快路径、会话聚焦原子化与 soak（v1.6.1）

**1. OCR 语言快路径与多语言预热**

- `read_ocr` 新增可选 `lang` 参数并返回实际 `lang`：纯英文/ASCII 界面传 `lang="eng"` 走单模型快路径；纯中文可传 `lang="chi_sim"`；默认仍为 `chi_sim+eng`（中英混合最稳）。`ocr.normalize_lang()` 校验语言格式与 tessdata 可用性，非法/缺失语言毫秒级返回明确错误（不再落到 tesserocr 深层异常）。
- 服务启动后台预热默认语言 + `eng`（`prewarm_langs()` → `['chi_sim+eng', 'eng']`，`prewarm_many()` 顺序预热；`LINUX_MCP_OCR_PREWARM=0` 仍可关）。为控制内存，默认不额外预热 `chi_sim`（实测冷加载仅 ~87ms / +42MB RSS，按需加载即可）。
- **真机实测（隔离 foot，MCP stdio）**：定向 dense 终端 `read_ocr` 默认 `chi_sim+eng` **1155.2ms**（27 行），`lang="eng"` **408.5ms**（27 行，约 2.8×），`lang="chi_sim"` 916.9ms（8 行，行合并/英文识别略差）；非法 `lang="bad;lang"` 1.5ms 报错，缺失 `nope_lang` 2.0ms 报错并列出可用语言。完整基准多次运行：dense foot 首次默认 1007.7–1208.7ms / 同图缓存 59.4–61.1ms / `lang="eng"` 392.9–429.1ms；区域 OCR 首次 133.1–148.6ms / 缓存 12.9ms（随宿主负载波动）。
- **边界**：`eng` 会把中文识别成拉丁乱码，只应在确认界面为纯英文/ASCII 时使用；默认 `chi_sim+eng` 仍适合中英混合。缓存仍按 PNG 字节哈希，终端光标闪烁可能导致整窗 miss（裁 `region` 避开光标更稳）。

**2. 会话聚焦原子化与失败回切验证**

- soak 首次运行暴露多会话 churn 偶发失败：`churn 1 start soak-b` 报「无法把离屏输出设为当前工作区（hyprctl focus 校验失败）」。根因：旧 `_focus_headless_workspace` 分两阶段（先 focus 离屏显示器、再 focus 工作区），阶段间无原子性，宿主焦点被抢/异步竞态时可能把工作区切到宿主显示器或校验一直失败；且没有重试。
- 修复：合并为统一轮询，每轮用单次 `hyprctl eval` 在 compositor 内原子校验当前显示器后再派发（当前显示器不是离屏输出时只聚焦离屏输出；确认是离屏输出后才用 `on_current_monitor=true` 切工作区），旧版 Hyprland 无 `eval` 时回退 `dispatch`；外层 `_focus_headless_with_retry` 再试一次；失败返回带 `focus_debug`（最后观测到的 focused/active_workspace）便于排查。
- 故障注入：selftest 新增「会话失败回切故障注入」——验证 `_restore_active_workspace` 聚焦旧会话工作区、focus 异常被吞、`switch` 失败调用回切且 `_ACTIVE_NAME`/`_STATE` 不变；另新增「OCR 语言快路径与多语言预热」测试。
- **高负载加固（`dstate.ensure_window`）**：一次宿主高负载（同时运行 Windows VM + ffmpeg，load≈10）下的完整基准中，`force_type_cjk` 偶发绑定窗口失败且只返回 `绑定窗口失败: None`（未完全定位单一根因，推测高负载下 hyprctl 响应变慢/聚焦延迟）。现改为 2.5s 截止时间、最多 30 次重试、捕获 hyprctl 异常，失败时返回当前活动窗口诊断（class/address）；bench `run_case` 也记录 batch error。高负载下复测完整基准 **44.3s / 22 checks 全 PASS**，未再复现。

**3. soak 稳定性测试（`bench/soak_mcp.py`）**

- 新增仓库内 soak 脚本：隔离会话内启动 foot，重复 `desktop_state` / `window_state` / `clipboard_set/get` / `screenshot` / 区域 OCR / 轻量输入落盘（每 5 轮）/ 整窗 OCR（每 10 轮，默认与 `lang=eng` 交替），随后做多会话 start/switch/stop churn，记录延迟分位、错误、MCP 进程 RSS/线程数、宿主显示器/进程/临时目录残留；失败退出码非 0。
- **实测**：修复后 `--iterations 60 --session-churn 4` 全部 PASS（28.0s，20 checks）：`desktop_state` p50/p95 14.2/19.6ms、`window_state` 14.2/17.8ms、`clipboard_set` 4.2/6.2ms、`clipboard_get` 3.8/6.3ms、`screenshot` 57.0/67.0ms、`read_ocr_region` 20.8/31.5ms、`input_roundtrip` 295.4/299.3ms（12 次全落盘）、整窗 OCR 默认 p50 522.5ms / `eng` 251.4ms；churn 4 轮全部通过，`foot survives churn`、宿主仅 `HDMI-A-1`、无进程/临时目录残留；MCP 线程数 4→4。RSS 在内存吃紧时被内核回收（191.9→81.3MB；另一次 184.0→220.0MB），说明 RSS 不适合单独判泄漏，但线程/句柄/残留稳定。
- **验证汇总**：`selftest` **35/35 PASS**；`bench_mcp.py --quick` 17.5s **15 checks PASS**；完整 `bench_mcp.py` 多次 **22 checks PASS**（33.9s / 高负载 44.3s；新增 `read_ocr lang=eng fast path`）；`soak_mcp.py` 60 轮 + 4 churn **PASS**。

**4. Calc/Excel 表格动作评估（未落地）**

- 本机可用：`/usr/bin/soffice`（LibreOffice 26.8.3.1）；系统 `python3`（3.14）可 `import uno`；但项目 `.venv` 是 Python 3.13，无法导入系统 3.14 的 pyuno 扩展；且当前没有带 `--accept` UNO socket 的 soffice 实例，新建隔离 profile 启动 Calc 还会弹首次启动向导（`--nofirststartwizard` 实测仍出现）。
- 结论：本轮不硬塞 `select_cell`/`paste_grid`/`read_cells`；现有 Calc 路径继续走「a11y 大表跳过/熔断 + OCR/剪贴板」且已验证可用。后续若要补表格动作，建议独立设计（例如系统 python3 UNO 子进程桥 + 明确连接/启动协议，或先验证 Calc Name Box 的可靠键盘/点击路径），避免依赖脆弱坐标。

### 零焦点抢占静默放置与并发加固（v1.6.4）

- **背景**：v1.6.3 已默认自动隔离，但 `_start_impl`/`_switch_impl` 仍需先聚焦 `LMCP-AI-*` 离屏输出/工作区，再把嵌套窗口移过去并恢复宿主焦点；实测启动期间宿主 focused monitor/activeworkspace 会短暂切到离屏输出（约 0.3–0.6s），空闲启动时用户会看到界面闪一下。
- **静默工作区切换**：`_set_headless_workspace_silent()` 通过 Hyprland Lua `mon:set_workspace(...)` 直接设置离屏输出的当前工作区并轮询校验，**不聚焦该输出/显示器、不改变宿主 activewindow/activeworkspace/focused monitor**；`_switch_impl` 只用它切换命名会话。
- **隐藏窗口规则 + 显式移动**：`_start_impl` 先在当前聚焦的真实显示器上选一个非活动隐藏工作区（`900000 + pid%100000*8 + slot`，避开已有工作区），用临时 `hl.window_rule`（匹配 `^(aquamarine|Hyprland)$`、`monitor=当前真实显示器`、`workspace=隐藏工作区`、`no_initial_focus/no_focus/focus_on_activate=false/float=true`）让嵌套 Hyprland 窗口静默落在隐藏工作区；找到宿主窗口后立即 `set_enabled(false)` 移除规则，再用显式 `window=address:...` 的 float/resize/move（`follow=false`）移到离屏输出目标工作区并校验落在离屏输出上。启动/切换/失败清理全程不再调用任何 focus/restore dispatch；失败时只杀进程/清 runtime/移除规则/移除离屏输出，并在已有活动会话时静默切回其工作区（`_restore_active_output_workspace`），绝不把窗口留在用户显示器，也绝不触碰宿主焦点。
- **兼容性**：需要 Hyprland Lua API `window_rule` 与 `mon:set_workspace`（本机 Hyprland 0.57.2 验证）；API 不可用时 fail-closed 返回错误，不退回抢焦点路径。
- **并发与测试加固**：`soak_mcp.py` 的临时 workdir 清理移入 `finally`，`temp_entries()` 覆盖 `lmcp-soak-*` / `lmcp-bench-*`；`selftest` 新增「静默放置与隐藏窗口规则（v1.6.4）」（验证 helper 不调用 focus、错误返回 False、隐藏/隔离工作区不冲突）；`bench_mcp.py` 新增 `desktop_session start keeps host focus`、`auto-isolate start keeps host focus`、`multi-session start/switch keeps host focus`、`multi-process auto-isolate concurrent`（隔离外层内 3 个 MCP 进程并发自动隔离，各自唯一 `LMCP-AI-*` 输出与工作区，外层焦点不变、结束后输出/进程清空）。
- **多进程并发与资源**：Capy 可能按线程/回合 spawn 多个 MCP 子进程（本轮重启前观察到 4 个）；空闲进程 RSS 约 5MB，未调用桌面工具不会启动嵌套 Hyprland；每个进程首次桌面调用各自启动唯一 `LMCP-AI-<pid>` 输出/工作区，跨进程 flock 串行化 start/stop；完整 bench 已验证 3 进程并发自动隔离（各自唯一输出/工作区、外层焦点不变、stop 后清空）。任务结束仍建议 `desktop_session(stop)` 释放嵌套 Hyprland。
- **实测**：`selftest` **38/38 PASS**；quick bench **60.5s / 26 checks PASS**；完整 `bench_mcp.py` **102.6s / 35 checks PASS**（含 3 进程并发自动隔离与全部焦点稳定性断言，宿主仅 `HDMI-A-1`、无残留）；`soak_mcp.py --iterations 60 --session-churn 4` **27.4s / 20 checks PASS**（宿主仅 `HDMI-A-1`、无临时目录/进程残留）；Capy 端到端：重启旧 MCP 子进程后新进程 PID 1370579，`desktop_session(status)` 返回 `auto_isolate:true, host_opt_in:false`，真实调用 `desktop_state` 自动启动隔离会话（`active:true, mode:isolated, hidden_on_host:true, headless_output:LMCP-AI-1370579, workspace:565632`），全程每 20ms 轮询宿主焦点仅见 `capy/ws 4/HDMI-A-1` 无变化，`desktop_session(stop, all=true)` 后宿主恢复仅 `HDMI-A-1`；DSH 活动 profile 仍只有 `mcp-linux-desktop` 且 `LINUX_MCP_AUTO_ISOLATE=1`，重写 profile 触发 DSH 在 22:44:18 重启 MCP 子进程（PID 1366024，晚于 22:42:56 部署代码，日志 22:44:20 启动 `linux-desktop`），同一二进制/env 的本地 stdio 验证 22 tools/instructions/status 通过（未在 DSH 会话里直接发工具调用，避免打扰用户会话）。

### 默认隔离桌面门控与宿主 opt-in（v1.6.3）

- **背景**：v1.6.2 及以前隔离桌面是显式 opt-in——只有模型主动调用 `desktop_session(action="start")` 才进入隔离会话；新线程/其他 Capy 或 DSH 会话直接调用 `desktop_state`/`batch` 等工具时默认操作宿主桌面，仍可能抢焦点/输入，这是「有时还能控制到我的界面」的根因。
- **默认门控**：新增 FastMCP 中间件 `_DefaultIsolationMiddleware`；除 `desktop_session` 与 `vision_status` 外，任何桌面工具调用前若没有活动隔离会话且未显式 opt-in 宿主桌面，则自动调用 `session.start()` 启动隔离会话，随后工具在隔离桌面执行；同一进程后续调用复用已有会话。启动失败（用户正在操作触发协作守卫、无 Hyprland 等）返回 `[ISOLATION_REQUIRED]`（`isolation:"required"`、`auto_start` 诊断，用户活动时附 `aborted/abort_reason=user_interrupted`）且**不执行**该工具，绝不回退宿主桌面。
- **宿主 opt-in**：只有 `desktop_session(action="host")`（或 `switch(name="host")`）显式选择宿主桌面，设置 `host_opt_in=true`，之后工具不再自动隔离；`desktop_session(action="start")` 或新 MCP 进程会清除 opt-in 恢复默认隔离。`stop` 回到宿主环境，但下一次桌面工具调用仍会自动启动隔离会话（避免其他会话误触宿主）。`desktop_session(status)` 返回 `auto_isolate` / `host_opt_in`。
- **配置**：`LINUX_MCP_AUTO_ISOLATE` 默认 `1`；`0/false/no/off` 关闭门控（调试/显式宿主模式）。DSH 活动 profile（`~/.config/open-deepseek-harness-desktop/dsh-home/profiles/web/cordis.patch.yml`）的 `mcp-linux-desktop` 已显式设置 `LINUX_MCP_AUTO_ISOLATE: "1"`；Capy 当前只配置一个控制 MCP（key `linux-desktop`，stdio 指向本仓库部署二进制），默认即继承服务端自动隔离，无需额外环境变量。
- **实测**：`selftest` **37/37 PASS**；定向 `test_auto_isolate`：PATH 无 Hyprland 时 fail-closed 返回 `[ISOLATION_REQUIRED]` 且未执行 `desktop_state`；在隔离外层会话内启动第二个 MCP 进程，首次 `desktop_state` 自动启动内层隔离会话（`active=true, mode=isolated, auto_isolate=true, host_opt_in=false`，第二次调用复用同一 pid）；`stop` 后显式 `host` 使 `host_opt_in=true`，后续 `desktop_state` 保持 host 不再自动启动。quick bench **48.9s / 24 checks PASS**（新增 `default auto-isolate gate` 与 `auto-isolate fail-closed`）；完整 `bench_mcp.py` **69.2s / 31 checks PASS**（宿主仅 `HDMI-A-1`、无残留）；`soak_mcp.py --iterations 60 --session-churn 4` **43.7s / 20 checks PASS**（churn 4 轮全过、宿主仅 `HDMI-A-1`、无进程/临时目录残留、RSS 收敛）。
- **边界**：首次桌面工具调用因自动启动隔离会话增加约 2–4s（冷启动）；用户正在使用电脑时自动启动会被协作守卫拒绝并返回 `[ISOLATION_REQUIRED]/[USER_INTERRUPTED]`，需稍后重试（不会抢焦点或操作宿主）；显式 `desktop_session(action="host")` 会绕过默认隔离，仅应在用户明确要求操作宿主桌面时使用。

### LibreOffice Calc 表格动作（v1.6.2）

**1. 新增工具与 batch 动作**

- `select_cell(cell, sheet?, window?)`：在 LibreOffice Calc 选中单元格/连续区域（`A1`、`A1:D4`），支持 `Sheet2.A1`、`'My Sheet'.A1`、`Sheet2!A1`；内部走 Name Box（`Ctrl+Shift+F5`）+ wtype 输入引用。
- `read_cells(cells|range, sheet?, window?)`：读取显示值。`cells` 可为最多 64 个地址的列表或单个地址/区域字符串，`range='A1:D4'` 为区域别名（与 `cells` 二选一）；返回与请求区域同形状的 `rows` 二维数组（Calc 剪贴板省略尾部空行/列或全空时用 `""` 补齐），地址列表额外返回 `cells` 映射。
- `paste_grid(start, rows, sheet?, pad_rows?, verify?, window?)`：把二维数组以 TSV 粘贴到 Calc（最多 1000 行/256 列/10000 格）；默认拒绝不等宽行，`pad_rows=true` 用空白补齐；自动处理 Text Import 对话框（默认 Tab/UTF-8）；`verify=true` 时读回显示值校验（≤500 格全量、>500 抽样 16 格），不一致返回 `[GRID_UNVERIFIED]` 且不自动重贴；公式只核对结果非空且非错误显示；保存并尽量恢复原文本剪贴板。
- `batch` 支持同名动作（`select_cell` / `paste_grid` / `read_cells`），同样受 Esc 急停与协作守卫保护。

**2. 启动竞态、焦点与校验加固**

- **就绪握手**：Calc 主窗口出现时 UI 可能尚未就绪，且启动时 `Tip of the Day` 会延迟数秒弹出并抢焦点；直接发送 Name Box 键可能把引用文本打进单元格。首次操作某 Calc 窗口先做一次无害的 `Ctrl+H`（Find and Replace）探测并自动 Escape 关闭，同时自动关闭 `Tip of the Day`（按窗口地址等待其真正消失），再保持 0.5s 安静期；超时返回 `[CALC_NOT_READY]` 且不发送任何表格输入。其他阻塞对话框返回 `[CALC_DIALOG]`。
- **粘贴校验不经 Name Box**：粘贴后活动单元格是左上角锚点，用 `Shift+Right/Down`（`input.key_repeat` 单次 wtype 调用）扩展选区再 `Ctrl+C` 读回，避免焦点竞态把引用文本写入单元格。
- **虚拟输出识别**：会话选择宿主显示器时同时排除 `LMCP-AI-*` 与 `HEADLESS-*`（修复一次测试期间宿主出现外部 `HEADLESS-1` 时被误选为 `host_monitor` 的边界）；bench 以启动前显示器清单为基线校验恢复，selftest 模板匹配按截图实际尺寸裁剪区域以兼容多显示器。

**3. 实测**

- `selftest` **36/36 PASS**（新增「Calc 表格解析/TSV/校验（v1.6.2）」：地址/区域/工作表引用、rows 校验、TSV 往返、读回形状补齐、全量/抽样比较与公式容错）。
- 定向 Calc（隔离会话 + 临时 profile + 标准库生成最小 xlsx）：`select_cell B3` 0.57s；`read_cells A1:C3` 0.42s（`Name/Qty/Formula`、`ITEM-001/20/40`、`ITEM-002/30/60`）；`paste_grid` 2×2 **1.04–1.11s**（`verified=true`，`checked=4`，原剪贴板恢复）；公式粘贴 `formula_cells=1`；带空格 sheet `My Sheet` 1×1 粘贴 **1.06s**；`pad_rows=true`、不等宽 2–4ms 报错、batch select+read+paste 2.4s 通过；无效 sheet 返回 `[CALC_REF_INVALID]`；空区域 `D1:F3` 返回 3×3 空串、`A1:C5` 补齐到 5 行。
- `bench_mcp.py --quick` **39.8s / 22 checks PASS**（新增 6 项 Calc 检查）；完整 `bench_mcp.py` **56.6s / 29 checks PASS**（宿主高负载下：`calc_read_cells` 1.72s 首次、`calc_paste_grid` 1.14s、`calc_read_pasted` 0.44s、带空格 sheet 粘贴 1.06s/读取 0.44s、`calc_batch` 0.96s；宿主显示器基线/恢复均为 `['HDMI-A-1']`）。
- `soak_mcp.py --iterations 60 --session-churn 4` **33.9s / 20 checks PASS**（多会话 churn 4 轮全过、宿主干净、线程 4→4）。

**4. 边界**

- 仅支持 LibreOffice Calc 主窗口、单区域（不支持逗号多区域）；操作会改变活动工作表/选区并尽量恢复原文本剪贴板（非文本剪贴板无法恢复）；读回为显示值，不校验公式原文；无效引用可能留下无标题错误框，需用户关闭后重试。
- 首次操作某 Calc 窗口含一次性就绪握手（高负载下实测约 1.6–4.7s；此前未握手时曾出现启动竞态把引用写进单元格），后续读取约 0.33–0.5s、粘贴约 1.0–1.2s；大表（>500 格）只抽样校验 16 格，1000 行/10000 格边界与含引号/换行单元格未做真机大样本验证。
- 首次启动向导/宏安全等阻塞对话框不会自动处理，返回 `[CALC_DIALOG]`。

### 同进程多命名会话与高级 batch 控制流（v1.6.0）

**1. 同进程多命名隔离会话**

- `desktop_session(action="start", name="work")` 启动并切换到命名会话；`name` 省略为 `default`（兼容旧行为）。同进程可保留多个命名会话，共享一个离屏 headless 输出 `LMCP-AI-<pid>`，各占独立工作区、独立 runtime 目录（`/tmp/lmcpai<uid>-<pid>-<slot>`）、独立嵌套 Hyprland/seat/剪贴板/应用。
- `desktop_session(action="switch"/"use", name="work")` 切换活动会话（约 150ms；`name="host"` 3ms 回到宿主且会话保持存活）；`stop(name="work")` 只停指定会话，`stop()` 停当前活动会话，`stop(all=true)` 全部停止并移除共享离屏输出；`status`/`list` 返回 `name` 与 `sessions` 列表（含 active/pid/session_id/workspace/runtime_dir/headless_output/size）。
- 切换时自动聚焦共享离屏输出的目标工作区并恢复宿主焦点；registry 改为按进程记录全部会话，跨进程 stale 清理兼容旧单会话格式；会话名校验 1–24 位小写字母/数字/`_`/`-`。
- 真机实测（同一 MCP 进程）：首个 `default` 启动 4.44s（冷），第二个 `work` 启动 **1.52s**；两会话 workspace 60056/60057、runtime 槽 0/1、共享输出 `LMCP-AI-1607382`；`switch default` 175ms、`switch host` 3.1ms、`switch work` 147ms；`stop default`（work 保持活动）1.07s，随后 work 仍可 `read_ocr`（293ms 命中 SESSION-BETA）；`stop all` 487ms，宿主仅 `HDMI-A-1`、无残留。

**2. 高级 batch 控制流**

- `if_text {text, then:[...], else:[...]}`：a11y 优先 / OCR 兜底判断文字存在，执行对应分支；分支步骤以 `depth:1` 平铺回传，嵌套深度上限 2、每层最多 30 步；控制类查询默认 `min_score=0.8` 降低 OCR 模糊误判。
- `while_not_text {text, steps:[...], max_iters?, check_first?, optional?, wait_between?}`：未出现目标文字时循环执行 body，每轮后复检；`max_iters` 默认 8、上限 20，达上限仍未见则 `[WHILE_TIMEOUT]`（`optional=true` 时正常结束 `found=false`）。
- `expect {text?, absent?, timeout?, exact?, window?, region?}`：等待断言成立，超时返回 `[EXPECT_TIMEOUT]`；`await_window {name, timeout?, interval?, focus?}` 只读等待窗口出现（歧义返回 `[WINDOW_AMBIGUOUS]`，超时 `[WINDOW_TIMEOUT]`，`focus=true` 可顺便聚焦绑定）；`read {window?, region?, limit?, source?, as?}` 返回 `lines`/`text`/`source`；`yield {reason?, ms?}` 主动暂停整批（`aborted=true, abort_reason="yield", yielded=true, yield_reason=...`，后续步骤不派发）；`switch {name}` 归一为 `ensure_window`。
- 真机实测（隔离 foot）：`expect` 存在 415ms / 不存在 306ms / 超时 587ms；`read` 419ms；`if_text` else 586ms / then 596ms；`while_not_text` 可选超时 2 轮 1.10s / body 生成目标后 1 轮命中 866ms；`await_window` 存在 141ms / 超时 387ms；`switch` 143ms；两层嵌套 920ms；`yield` 411ms（只执行 yield 前步骤，后一步未执行）。

**3. 边界**

- 同进程多会话是“共享离屏输出 + 独立工作区 + 活动会话切换”，同一时刻所有工具作用于当前活动会话（不是单个 batch 并发操作两个会话）；切换时目标嵌套窗口需在共享离屏输出上被选中渲染。
- `while_not_text` 控制判断使用 OCR 时受屏幕内容/光标影响；建议绑定 `window`/`region` 并配合 `min_score`/`exact`。

### 协作接管 latch 与 OCR 加速（v1.5.8）

- **接管 latch**：用户一旦有物理键鼠活动，AI 不仅立即让出（`[USER_INTERRUPTED]`），还会保持让出直到用户连续安静 `LINUX_MCP_USER_RESUME_MS`（默认 **1200ms**）才恢复；避免用户短暂停顿 350ms 就被 AI 抢回焦点。`LINUX_MCP_USER_RESUME_MS=0` 可退回旧阈值行为；`desktop_state.cooperative` 新增 `resume_ms`/`takeover`/`yielding`。
- **长输入分块可中断**：`method="type"` 的逐字输入按约 0.5s 分块（默认 12ms/字符 → 42 字符/块），每块前检查用户活动；用户中途接管立即抛 `UserActive`，`batch` 返回 `aborted=true, abort_reason=user_interrupted, user_interrupted=true`，不再继续打剩余文本（已打出的首块保留，不重试/不重放）。
- **终端 OCR 快路径**：终端/自绘界面（foot/alacritty/kitty/wezterm/ghostty/xterm/uxterm/rxvt/urxvt/termite/st）不暴露 AT-SPI 内容树，`read_ocr`/`click_text`/`wait_text` 自动路径直接跳过 a11y 走 OCR；`read_a11y(match="foot")` 立即返回 `skipped=true` 诊断（不再等 ~400ms 失败）；Capy/DSH/zenity 等不受影响。
- **OCR 预热 + 30s 同图缓存**：MCP 服务启动时后台预热 PIL/tesserocr 模型（`LINUX_MCP_OCR_PREWARM=0` 可关）；同图 OCR 结果缓存 TTL 30s，`read_ocr` 返回 `cache_hit`；`region` 裁图继续加速（避开闪烁光标时缓存更稳）。
- **实测（隔离会话 foot，MCP stdio）**：稀疏 5 行 `read_ocr(window="foot")` 首次 auto **253.1ms**（旧 992.2ms；elapsed 218.3ms），`read_a11y(match="foot")` **18.8ms**（旧 398.9ms）；换屏后强制 OCR 292.6ms；区域 `0,0,700,300` 首次 220.5ms / 二次缓存 **26.8ms**。完整基准中 dense foot 首次 1545.4ms / 同图缓存 **76.6ms** / auto 75.0ms，区域 `0,0,640,120` 145.3ms / 13.0ms；完整 `bench_mcp.py` 39.1s **15 checks PASS**，`selftest` **31/31 PASS**。
- **边界**：缓存按 PNG 字节哈希命中，终端光标闪烁会导致整窗截图变化而 miss（建议裁 `region` 避开光标）；不跨图复用缓存以免返回过期文字；自动粘贴本身 ~300ms 不可中途拆分。

## 配置（环境变量，全部可选）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `LINUX_MCP_VPTR` | `src/linux_mcp/bin/vptr` | Wayland 虚拟指针 helper 路径 |
| `LINUX_MCP_CACHE` | `~/.cache/linux-mcp` | 截图缓存（自动只留最近 12 张） |
| `LINUX_MCP_TESSDATA` | `linux/assets/tessdata` | |
| `LINUX_MCP_OCR_LANGS` | 自动（chi_sim+eng） | 默认 OCR 语言；`read_ocr(lang=...)` 可按次覆盖（`eng` 纯英文快路径） |
| `LINUX_MCP_STEP_DELAY_MS` | `120` | Batch 步间节奏 |
| `LINUX_MCP_CLICK_DWELL_MS` / `HOLD_MS` / `SETTLE_MS` | `40` / `60` / `60` | 精确点击各阶段时长 |
| `LINUX_MCP_TEMPLATE_MAX` / `TEMPLATE_TTL` | `8` / `600` | 内存模板数量 / TTL（秒） |
| `LINUX_MCP_COOPERATIVE` | `1` | 协作模式（用户优先）；`0` 关闭 |
| `LINUX_MCP_USER_IDLE_MS` | `350` | 用户最近有物理键鼠活动多少毫秒内视为「正在使用」 |
| `LINUX_MCP_USER_RESUME_MS` | `1200` | 接管 latch：用户活动后需连续安静多少毫秒才恢复 AI 操作；`0` 退回旧行为 |
| `LINUX_MCP_OCR_PREWARM` | `1` | MCP 服务启动时后台预热默认语言 + `eng` 模型；`0` 关闭 |
| `LINUX_MCP_AUTO_ISOLATE` | `1` | 默认隔离桌面门控：桌面工具首次调用自动启动隔离会话，失败返回 `[ISOLATION_REQUIRED]` 且不触碰宿主；`0/false/no/off` 关闭（调试/显式宿主模式） |
| `HYPRLAND_INSTANCE_SIGNATURE` | 自动探测 | 环境变量失效时自动发现当前存活实例 |

## 状态

- [x] 0.1.0：只读链路真机自测通过（grim / OCR / 定位 / Hyprland 状态 / socket 探测）
- [x] 0.2.0：物理输入真机验证通过；grim 自动探测 Wayland 会话环境；已注册进 DSH
- [x] 0.3.0：快视觉小脑移植（visual_click / visual_drag / visual_check / vision_status）
- [x] 1.4.x：a11y（AT-SPI + pid 对齐）、scroll 方向/能力位、组合键间隔、Batch/视觉小脑/急停全部落地；1.4.8 真机验证控制 DSH 内置浏览器
- [x] **1.5.0**：对齐上游 Windows-MCP Custom 1.5.0（精确点击/模板匹配/maximize_window/hover/on_error skip/verify_effect/焦点守卫/状态增量）+ DSH 控制电脑专项优化（旧 Hyprland 签名自愈、活动窗口 a11y 快路径、OCR 归一化/低置信兜底、真实步间节拍、拖拽修复、屏外窗口拉回、急停提速）
- [x] **1.5.1**：Capy/Electron frame-only a11y 自动回退 OCR；OCR 词盒级精确子串；暗色 Otsu 中文预处理；batch 绑定窗口作用域；`[WINDOW_AMBIGUOUS]`；Electron/Chromium type 自动 paste；visual_click refine 默认开启 + `[VISUAL_MISMATCH]`；单份 JSON middleware
- [x] **1.5.2**：全选高亮 OCR 灰度修复；组合键单次原子发送 + 键表/shifted 符号扩充；Esc 急停清旧事件 + 过滤合成设备；绑定窗口滚轮光标移入；左/右/中键、真实右键菜单、滚轮、拖拽选中、Ctrl+A/C/V/X/Z/L/F/Plus、Tab/Shift+Tab、Backspace、F5 真机实测通过
- [x] **1.5.3**：Excel/LibreOffice Calc 真机延迟测试；a11y 大表卡死修复（2.5s 预算 + 5s 桥超时 + Calc/soffice 自动跳过与 pid 熔断）；OCR 编号形近字折叠匹配防错行；打开 xlsx 1.0–2.2s、基础状态 13–65ms、OCR 1.1–3.1s、点击 0.38–2.3s、输入 0.5s、关闭确认 0.38s
- [x] **1.6.4**：静默放置不抢宿主焦点（`_set_headless_workspace_silent` 用 Lua `mon:set_workspace` 静默切离屏工作区；`_start_impl` 用临时 `hl.window_rule` 将嵌套窗口先落到宿主隐藏工作区，再显式 `window=address` move 到离屏输出并校验；`_switch_impl` 静默切换；全程不调用 focus/restore，失败 fail-closed 清理）；bench 新增启动/自动隔离/多会话切换/3 进程并发自动隔离焦点稳定性检查；soak workdir 清理移入 finally、临时残留覆盖 `lmcp-soak-*`/`lmcp-bench-*`；`selftest` **38/38 PASS**、quick **26 checks PASS**
- [x] **1.6.3**：默认隔离桌面门控 `_DefaultIsolationMiddleware`（除 `desktop_session`/`vision_status` 外首个桌面工具自动启动隔离会话；启动失败 `[ISOLATION_REQUIRED]` fail-closed 不触碰宿主；仅显式 `desktop_session(action="host")` opt-in 宿主；`stop` 后下次调用仍自动隔离；`status` 暴露 `auto_isolate`/`host_opt_in`；`LINUX_MCP_AUTO_ISOLATE` 默认 1）；DSH 活动 profile 显式设置 env；Capy 唯一控制 MCP `linux-desktop` 自动继承；模板 selftest 固定主显示器区域；`selftest` **37/37 PASS**、quick **24 checks PASS**
- [x] **1.6.2**：LibreOffice Calc 表格动作 `select_cell` / `paste_grid` / `read_cells`（Name Box + TSV + Text Import 自动接受；读回显示值校验 ≤500 全量/>500 抽样 16，不一致 `[GRID_UNVERIFIED]` 不自动重贴；batch 同名动作；首次操作 Ctrl+H 就绪握手 + 自动关闭 Tip of the Day + Shift+方向键扩选校验；空区域补齐/带空格 sheet/公式/剪贴板恢复/无效引用边界）；虚拟输出 `HEADLESS-*` 过滤与 bench 基线显示器校验；`selftest` **36/36 PASS**、quick **22 checks PASS**、完整 `bench_mcp.py` **29 checks PASS**、`soak_mcp.py` 60 轮+4 churn **PASS**
- [x] **1.6.1**：OCR 语言快路径（`read_ocr(lang="eng")` 密集终端 1155→408ms，约 2.8×；默认+`eng` 后台预热；非法/缺失语言明确报错）；多会话聚焦原子化（`hyprctl eval` 单次校验后派发 + 重试 + `focus_debug`，修复 soak 暴露的偶发 focus 校验失败）；`ensure_window` 高负载加固（2.5s 截止/30 次重试/异常捕获/活动窗口诊断）；新增 `bench/soak_mcp.py`（60 轮 + 4 churn PASS，宿主干净/线程稳定）；Calc UNO 评估完成（暂不落地表格动作）；`selftest` **35/35 PASS**、完整 `bench_mcp.py` **22 checks PASS**
- [x] **1.6.0**：同进程多命名隔离会话（start/switch/stop name/all，共享离屏输出 + 独立 runtime/工作区/应用，status.sessions）；高级 batch 控制流（if_text/while_not_text/expect/await_window/read/yield/switch，嵌套≤2、循环≤20、受 Esc/协作守卫保护）；`selftest` **33/33 PASS**
- [x] **1.5.8**：协作接管 latch（用户活动后需连续安静 1200ms 才恢复，`LINUX_MCP_USER_RESUME_MS`）+ 长文本逐字输入分块可中断（`batch` 返回 `user_interrupted`）；OCR 启动预热 + 30s 同图缓存 + 终端/自绘界面跳过 a11y 探测 + `cache_hit`；`selftest` **31/31 PASS**、完整 `bench_mcp.py` **15 checks PASS**
- [x] **1.5.7**：稳定性收口：a11y 宿主 DBUS 回退 + zenity/GTK4 局部/零 extents 回退（read_a11y 可用、click_text 自动回退 OCR）；隔离会话唯一输出/工作区 + 多进程并发 + stale 清理 + 离屏放置校验 + stop 提速（2.53s→典型 0.07–1.1s）+ start 协作守卫；终端 xterm Shift+Insert/其余 Ctrl+Shift+V 细分 + 显式 ctrl 报错防呆；仓库内 `bench/bench_mcp.py` 基准回归；selftest **26/26 PASS**
- [x] **1.5.6**：协作模式（物理键鼠活动即让出，`[USER_INTERRUPTED]`，用户优先）+ 隔离 AI 桌面（`desktop_session` 嵌套 Hyprland 离屏输出，所有工具自动切换，宿主界面不受影响）；终端输入修复（wtype 修饰键显式释放、终端粘贴自动 Ctrl+Shift+V、auto 终端走粘贴快路径，短/长命令 312/323ms，较强制逐字快 3.7×/9.6×）；selftest **24/24 PASS**
- [x] **1.5.5**：多用户输入隔离根因修复：ydotool/uinput 全局注入 → 当前 Wayland 会话内虚拟指针/虚拟键盘；停用 ydotoold，滚轮不再创建 uinput 设备；Qt 真机 + MCP stdio + selftest 21/21 验证
- [x] **1.5.4**：定位并修复 QQ Ctrl+C 崩溃根因（XOpenDisplay(NULL) 因 /tmp/.X11-unix/X3 符号链接被清理返回 NULL → wrapper.node+0x667676f 崩在 0xe8）；qq-fixed 运行期看护 + systemd 用户服务 + MCP x11socket 自愈；新增 AT-SPI `a11y_invoke` / `a11y_set_text`（batch `invoke_text` / `set_text`）、`clipboard_get` / `clipboard_set`、`launch_app`；QQ Ctrl+C 真机验证通过，selftest 21/21 PASS
- [x] 真实识图模型闭环（`~/.config/linux-mcp/vision.toml` 已配置；2027-01-02 实测 `vision_status` 返回 `ok:true`，耗时 1.02s）

## 快视觉小脑（可选，零侵入）

上游 1.4.x 同构移植：自绘界面（图标、色盘、画布、小型按钮）交给免费识图模型定位与验收，
标准控件继续走 OCR/a11y。**未配置时 visual_* 工具返回配置指引，其余工具零改动。**

配置 `~/.config/linux-mcp/vision.toml`：

~~~toml
[vision]
base_url = "https://api-inference.modelscope.cn/v1/"   # 任意 OpenAI 兼容地址
api_key = "ms-xxxx"                                    # 魔搭免费 token
model = "Qwen/Qwen3.8-Flash-Next"                      # 主模型
fallback_models = ["Qwen/Qwen4-35B-A3B"]               # 可选热备（429 自动切换）
~~~

或环境变量 `LINUX_MCP_VISION_BASE_URL / API_KEY / MODEL / FALLBACK_MODELS / TIMEOUT`。
上游韧性细节全部保留：`found=false` 防误点约束、JSON 三级容错解析、429/502 热备切换、
`enable_thinking` 400 自动剥离、启动时自动向全局 instructions 注入视觉优先策略。
验证连通：调 `vision_status`（发 64x64 测试图）。

## Credits

架构与工具面设计来自 [MythrynOS/windows-mcp-custom](https://github.com/MythrynOS/windows-mcp-custom)
（基于 CursorTouch/Windows-MCP，MIT）。本目录遵循同仓 MIT 许可。
