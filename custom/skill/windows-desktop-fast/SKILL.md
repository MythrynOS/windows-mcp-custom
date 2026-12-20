---
name: windows-desktop-fast
description: >-
  当需要通过 windows-mcp 操作 Windows 原生桌面软件时按需激活：直接在当前对话使用
  WindowState（窗口绑定+增量 UI 树 Diff+[#idx] 索引）、Batch 批量动作（含 UIA 原生直调、
  if_text/while_not_text 轻量控制流、window 自动绑定矩形）、click_text/wait_text 离线文字定位、
  Esc 急停与自适应 默认上限 8000B 内联 JPEG 截图（免额外 read_file）。
---

# Windows 桌面极速操作规范

## 协作指针与表格

- 先看 Batch 描述，只有列出 paste_grid 的版本才支持本节新参数。每批用顶层 progress 描述当前目的，例如「核对本月销售合计」。说明会公开展示，禁止放入隐私、剪贴板内容或内部推理。
- ControlStatus 返回 interrupt_key=Esc 时，仅实体 Esc 触发用户急停。用户点击、滚动、打字可能改变焦点或选区。收到 [AUTO_RECOVER] 或 [FOCUS_CHANGED] 时任务继续，不要询问用户。按返回步骤号和最新状态核对结果，必要时 switch 切回原窗口，重新定位原控件或 Excel 工作表与单元格，只补做未完成动作。不得整批重放，若目标不明确不得猜测。
- 协作模式优先使用 Batch 的原生控件操作。click、click_idx、click_text 单击默认先尝试原生控件。需要严格保留用户鼠标位置时指定 pointer="virtual"，不支持则停。point(loc) 只做指示，不能触发悬停菜单。常规 move、拖动、右键、双击或明确指定 pointer="system" 可能使用系统指针。收到 USER_CONTROL、CONTROL_PREEMPTED 或 ACTION_UNCERTAIN 后停止并核对状态，禁止盲目重放。每个任务完成或需要等用户时调用 ControlStatus(release=true)。
- 在 Excel 先确认工作簿、工作表、左上角起始单元格和允许覆盖的范围。退出编辑状态后在同一窗口用一次 Batch 输入整块数据和公式。只使用用户授权的公式，不要执行外部数据里的公式。示例为 {"window":"实际工作簿标题","progress":"录入明细与公式","steps":[{"op":"paste_grid","rows":[["单价","数量","小计"],[12,3,"=A2*B2"]]}],"screenshot_after":true}。每行等宽，空单元格填 null。不要逐格输入或先按 Ctrl+A。收到 GRID_FOCUS 时重新定位，不能假定已经粘贴。
- 连续区域一次应用格式。优先用 Ctrl+PageUp、Ctrl+PageDown 切换工作表。右键菜单出现后先用本次局部截图或控件树定位。截图只按本张图的原点和比例换算，控件树里的屏幕坐标直接使用。
- sent 仅表示已发出输入。核对公式、关键数值和实际保存路径。任务要求复验时从资源管理器重开文件再检查。

## 1. 通道优先级
1. 先确认任务允许使用的工具。用户要求纯桌面操作时，只用获准的桌面工具。
2. 在用户允许的范围内选择操作通道。桌面任务先看目标窗口，合并有把握的步骤，切换页面或出现弹窗时先确认当前目标。
3. **原生桌面软件**才使用 `windows-mcp`，且**直接在当前主对话执行，不要派发子代理**。

## 2. WindowState（多页面 / 复杂窗口状态工具）
- `WindowState(window="设置", diff=True, include_text=True, include_screenshot=False, wait_settled=False)`：
  - 按窗口标题子串自动锁定目标窗口（支持 `"微信|Weixin"` 多别名），免手算全屏 `region`。
  - 默认 `diff=True`：返回 `rev=<N>`（快照版本）、`partial=True`（若截断）及控件变化 Diff（包括编号和中心点变化），带 `selected`/`checked`/`disabled` 状态和 `[inv,sel,val,exp,tog]` 标记。
  - 返回的 `[#idx]` 可直接传给 `Batch` 的 `click_idx` / `set_value(index=..., rev=<N>)`。收到 [STALE_INDEX] 后优先检查同次返回的完整状态，必要时用 WindowState(diff=false) 重新定位。遇到 [DIFF_TRUNCATED] 不要沿用未显示的旧编号。
  - 需要看视觉画面时设 `include_screenshot=True`：保守硬上限 **`8000B`** 直内联（超限明确返回 `ImgOmitted`）。
  - 页面刚跳转怕还在加载时设 `wait_settled=True`（空树快速返回 `Settled=Empty`，不再白等超时）。

## 3. Batch 速查（动作 + 状态合一 + 跨页读数，压缩到 2~3 轮）
直接调用 `windows-mcp` 的 `Batch`，把确定连贯的步骤合并进 1 次调用：
- 顶层常用开关：
  - `window`: 传入窗口名（如 `"设置"` 或 `"微信|Weixin"`）自动绑定窗口及弹窗矩形截图、默认失焦中止并缩小定位范围。
  - **`return_state: true`**：执行完直接在同一轮返回目标窗口的增量 `Diff` 与最新 `[#idx]`/`rev`。
  - **`wait_settled: true`**（可配 `settle_timeout: 1.5`）：切换页面后自动等异步控件加载稳定再抓 `Diff` / 截图（内部等待不污染基线 `rev`）。
  - 真实分阶段计时：返回头自动拆解 `total=...s (act=..., state=..., shot=..., ops=...)`。
  - **可覆盖本地配方（绝不锁死）**：
    - `save_recipe: "名称"`（可配 `recipe_description`）：仅在**零失败、零中止、零暂停**时保存为通用配方，支持 `{{var}}` 占位符；软件改版后同名保存自动覆盖（`version+1`）。
    - `recipe: "名称"` + `recipe_vars: {"query": "蓝牙"}`：1 轮跑完；失败自动记 `fail_count` 并强制附带最新 `Diff` 供接管修复。
    - `recipe_action: "list" | "get" | "delete"`：随时查看、检查或删除旧配方。
- `steps`: 数组，每项含 `op`（或别名 `action`）：
  - **跨页高杠杆原语（确定性多步请合并进同 1 次 Batch，目标 2~3 轮完成）**：
    - `{"op": "ensure_window", "name": "设置", "launch": true}`（自动过滤 UWP 幽灵窗口并恢复最小化；多窗口歧义暂停报候选、无匹配才启动）
    - `{"op": "expect", "text": "Windows 规格", "absent": "加载中", "timeout": 3.0}`（只读断言）
    - `{"op": "read", "section": "Windows 规格", "until": "相关", "as": "specs", "scroll_if_missing": true}`（**离开页面前采集中间读数**，UIA 空时自动退回 OCR，结束统一在 `[Collected]` 返回）
    - `{"op": "yield", "reason": "发现多个候选需确认"}`（优雅暂停并附带 `[Collected]` 与最新 `Diff`）
    - *合并范例*：把 `invoke_text("系统")` → `while_not_text("关于")` → `invoke_text("关于")` → `expect` → `read(as="specs")` → `set_value` 搜索 全部放进 **1 次 Batch**（带 `return_state: true`），无需每翻一页拆一轮。
  - **基础定位与输入**：
    - `{"op": "switch", "name": "设置"}`（自动轮询切前台）
    - `{"op": "click_idx", "index": 12, "rev": 3, "button": "left", "clicks": 1}`（带 `rev` 防索引漂移）
    - `{"op": "click_text", "text": "发送", "mode": "auto", "button": "left", "region": [l,t,r,b], "timeout": 2.0, "optional": false, "index": 0, "dx": 0, "dy": 0}`
    - `{"op": "wait_text", "text": "确认", "region": [l,t,r,b], "timeout": 3.0, "optional": false}`
    - `{"op": "click", "loc": [x, y], "button": "left", "clicks": 1, "wait_after": 0.04}`
    - `{"op": "drag", "from_loc": [x1, y1], "loc": [x2, y2], "duration": 0.08}`
    - `{"op": "paste", "loc": [x, y], "text": "中文内容", "clear": false, "press_enter": false}`（只恢复原纯文本，剪贴板被其他程序改写时停止恢复）。已确认输入框聚焦时可省略 loc。整栏替换用 clear=true，仅读回结果匹配才自动按 Enter。遇到 [PASTE_MISMATCH]、[PASTE_UNVERIFIED] 或 unverified 时先检查实际内容，不要重复粘贴。
    - type 需要 loc。示例 `{"op": "type", "loc": [x, y], "text": "...", "clear": false, "press_enter": false}`
    - `{"op": "shortcut", "shortcut": "ctrl+f"}`
    - `{"op": "scroll", "loc": [x, y], "direction": "down", "wheel_times": 3}`（已去除底层每格 500ms 隐藏等待）
    - `{"op": "wait", "duration": 0.2}`
  - **UIA 原生直调（`waitTime=0` 零额外睡眠，严格校验成败，不跨同名控件重放）**：
    - `{"op": "invoke_text", "text": "系统", "fallback_click": true}`（自动探测 `InvokePattern` 与 `SelectionItemPattern`）
    - `{"op": "expand_text", "text": "更多选项", "state": "expand", "fallback_click": true}`
    - `{"op": "set_value", "index": 5, "rev": 3, "value": "蓝牙", "press_enter": true}`（发 Enter 前复核窗口焦点）
  - **有界轻量控制流（嵌套 ≤2，循环 ≤20，共享总动作预算 120，全程 Esc 急停）**：
    - `{"op": "if_text", "text": "允许", "then": [{"op": "click_text", "text": "允许"}], "else": []}`
    - `{"op": "while_not_text", "text": "关于", "steps": [{"op": "scroll", "direction": "down", "wheel_times": 5}], "max_iters": 8, "safe_margin_bottom": 120}`
- `expect_window`: 允许的标题子串，支持 `"微信|Weixin"` 或 `["微信", "Weixin"]`，失焦立即中止防误点（未传时默认继承 `window`）。
- `screenshot_after: true`（配合 `window` 或 `region`）：**默认自适应压到 ≤ 9.2KB JPEG**（若原 PNG 更小则直返无损 PNG），宿主直接内联显示图片，**不需要再调 `read_file`！**
  - 按返回文本 `Origin=(ox,oy)` 和 `Scale=s` 换算坐标：`屏幕坐标 = 图片像素 * s + Origin`。
  - 只有极小文字实在看不清时，才传 `inline_max_bytes: 0` 或 `image_format: "png"`。

## 4. 安全急停（Esc）与隐私
- 用户在执行过程中按下物理 **`Esc`** 会立即中止操作并返回 **`[ESC_ABORT]`**。**一旦看到 `[ESC_ABORT]`，必须立刻停手并向用户汇报，严禁自动重试或继续操作屏幕。**
- 涉及发消息、删除、提交等操作，必须先核对目标窗口/收件人标题正确；结束后清理含隐私内容的临时截图文件（如使用了 `save_path`）。

## 结果核对

报告完成前，根据原始输入独立核对关键结果。重新打开文件能验证保存是否成功，金额等派生数据还要用原始明细复核。保持用户规定的工具范围。

## 高权限窗口

默认导出配置在连接时申请管理员权限。系统提示由用户本人确认。若 Click 或 Move 返回 SetCursorPos 失败，停止重复尝试，检查连接权限和宿主限制。以下单窗口授权仅用于普通模式。

先用 WindowState 核对完整标题、hwnd 与截图。窗口重名、[ACCESS_UNKNOWN] 或控件缺失时，禁止盲点、最小化其他窗口或关闭焦点检查。普通窗口继续用原有工具。遇到 [UIPI] 时，只有用户已经明确要求控制该管理员窗口才可发起授权。不要提升整个宿主权限或代点系统 / 本机授权框。

用户要求连续操作时，保持同一个 MCP 连接。以下每项是单独一次 Batch 的 steps，开始和发送须传 window=完整标题，12345 替换为刚读取的 hwnd。不要用配方、其他步骤、screenshot_after 或 return_state 混用。
1. [{"op":"pointer_begin","hwnd":12345}]。仅一次，用户核对本机弹窗。收到 [SESSION_READY] 后再读 WindowState 截图。
2. [{"op":"pointer_send","hwnd":12345,"points":[[x,y],[x1,y1,x2,y2]]}]。替换为实测物理屏幕坐标。每批 1 到 4 组左击或左键拖拽。根据每次截图自动继续发后续批次，不必逐步向用户确认。收到 [INPUT_SENT] 仅表示已派发，随后读 WindowState 或截图核对结果。普通 Click 和 Drag 不走此通道。
3. [{"op":"pointer_end"}]。任务一结束就关闭，不需要传 window。上限 20 分钟或 128 批。失焦、窗口移位、切换到独立弹窗、Esc、超时、MCP 断开会终止会话。出错或拒绝后停手，不重放，不自动重新申请。不能输入文字、触发外部命令或控制其他窗口。
只做一批时也可用 [{"op":"reviewed_pointer","hwnd":12345,"points":[[x,y]]}]，指定完整标题，由用户确认该批坐标。
