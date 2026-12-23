---
name: windows-desktop-fast
description: 通过 windows-mcp 操作 Windows 桌面。优先语义定位与批量执行，兼顾速度、零光标干扰与视觉验收质量。
---

# Windows 桌面控制规范

## 一、核心原则
- **质量与速度并重**：不靠降标、跳过或模糊预览图猜结果提速；偏差立即修正复验，缺口如实单列。
- **尊重任务边界**：纯桌面任务只用桌面控制工具，在主对话执行，禁用脚本/COM/文件系统/子代理，不改无关文件。
- **实体 Esc 急停优先**：遇实体 `Esc` 或 `[ESC_ABORT]` 立即停手不重试；其他失焦/重绘暂停先核对进度再补未完成步。
- **收尾交还控制权**：最后一次 `Batch` 设 `release_after=true`（或调用 `ControlStatus(release=true)`）。

## 二、高效批处理与定位策略
- **统一走 `Batch`（禁散装单步）**：开局直接读 `Batch.json`；任何 2 步以上连续操作（按键/填表/切页/多笔绘制）必须在单次 `Batch` 中合并执行，绝不逐个单步点击。
- **绑定 `window`**：首次切入用 `ensure_window(name, launch=true)`；后续尽量绑定完整标题 `window` 与简短公开进度 `progress`。
- **语义优先、按需看图**：
  - 每次截图会多一轮读图，尽量将 4–12 步确定操作合在单批，勿每点一步就截图。
  - 常规交互用 `return_state=true, wait_settled=true`；纯读终端/日志/弹窗文字优先用 `read_ocr`（免落盘轮次），绝不拿 OCR 替代纯图标/精细坐标/颜色排版核验。
  - 需定位图标/画布或看画面时用 `screenshot_after=true`（预览自带真实屏幕坐标标尺 `Ruler=ScreenCoords`，可直接按刻度一次点准）；终审细小文字/小数位/颜色传 `inline_max_bytes=0` 或局部 `region` 看无标尺 1:1 高清图。
- **禁止盲重放**：遇 `[ACTION_UNCERTAIN]` 先核实当前状态，只补缺项。

## 三、分层鼠标与高权限窗口
- **第一层（零光标干扰，默认优先）**：标准按钮、列表、输入框、滚动容器优先走原生 UIA 动作，不移动用户物理鼠标。
- **第二层（受控瞬时借用，自动兜底）**：对画布、自绘控件、拖拽与无 `ScrollPattern` 区域，默认协作模式在确认前台归属、同进程启用且无用户按键后，毫秒级借用光标完成动作并立即原位归还；若需严禁触碰物理光标可显式传 `pointer="virtual"`。
- **第三层（管理员/UIPI 窗口）**：遇 `[UIPI]` 或 `[ACCESS_UNKNOWN]` 立即停手，严禁自行提权或代点授权。仅当用户明确要求操作该高权限窗口时，先 `WindowState` 核实 `hwnd` 与标题，再单独调用 `reviewed_pointer` 或 `pointer_begin` / `pointer_send` / `pointer_end` 请用户本人确认。

## 四、通用表单、文件与复杂界面要点
- **文本输入与替换**：已知具名输入框优先 `fill(text, value)`（双次读回核验）；普通焦点整框替换用 `paste(text, clear=true)`；带 `press_enter=true` 时确保输入值准确可读后再提交。
- **动态窗口与弹窗**：同窗口新建标签页、标脏（`*`）或保存改名后会自动追踪最新标题；弹窗关闭返回主窗口后，下一步请绑定主窗口标题。
- **保存与重开验证**：保存文件优先填绝对路径并核对真实路径，不得仅凭标题栏判断；若任务要求关闭并重开验证，严格按指定路径重开并逐页复核。
- **表格与图表**：表格类软件批量读写优先 `select_cell(cell, sheet)` / `paste_grid(start, rows, sheet)` / `read_cells(cells/range, sheet)`；连续组合键用 `shortcut(keys=["alt","h","b","a"])` 一次发送而非拆成多步；图形对象避免遮挡数据，位置与样式均须高清图复验。
