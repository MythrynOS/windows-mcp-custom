---
name: windows-desktop-fast
description: 通过 windows-mcp 操作 Windows 桌面。优先语义定位与批量执行，兼顾速度、零光标干扰与视觉验收质量。
---

# Windows 桌面控制规范

## 一、核心原则
- **质量与速度并重**：不通过降低验收标准、跳过未完成项或靠模糊预览图猜结果来换速度；发现偏差立即修正并复验，无法安全修正的缺口如实单列。
- **尊重任务边界**：纯桌面任务仅使用获准的桌面控制工具，在主对话执行，不调用脚本、COM、文件系统接口或子代理；不修改无关文件。
- **实体 Esc 急停绝对优先**：只有用户实体按 `Esc` 或返回 `[ESC_ABORT]` 才代表用户急停——立即终止任务，不轮询、不切窗、不重试。短暂失焦、控件重排或重绘拦截属于技术事件，先核对已完成步骤与当前状态，只补做未完成项。
- **收尾交还控制权**：最后一次 `Batch` 设置 `release_after=true`（或在结束时调用 `ControlStatus(release=true)`），交还键鼠。

## 二、高效批处理与定位策略
- **按需读工具定义**：常规任务只需读 `Batch.json`（结束时用 `ControlStatus`），不要开局把所有无关工具 JSON 全读一遍。
- **首选 `Batch` + 绑定 `window`**：首次切入用 `ensure_window(name, launch=true)`；后续每批尽量绑定目标窗口完整标题 `window` 与简短公开进度 `progress`（禁止隐私或正文）。
- **语义优先、按需看图**：
  - 常规翻页与控件交互用 `return_state=true, wait_settled=true`，优先用 `invoke_text`、`activate`、`fill`、`click_idx(index, rev)`、`set_value`、`while_not_text`、`read` 完成连续动作，不要每点一步就截图。
  - 常规快速核对用 `screenshot_after=true`（默认 ~36KB 清晰预览图）；涉及细小文字/小数位/精确颜色终审传 `inline_max_bytes=0` 或局部 `region` 1:1 高清图，切勿凭模糊缩略图下结论。
- **合理分段、禁止盲重放**：
  - 确定性流程（约 4–8 步）合并成单批；弹窗、文件覆盖、不可逆提交前先观察确认。
  - 遇 `[ACTION_UNCERTAIN]` 先读取当前窗口状态/内容核实是否已生效，绝不盲目整批重放。

## 三、分层鼠标与高权限窗口
- **第一层（零光标干扰，默认优先）**：标准按钮、列表、输入框、滚动容器优先走原生 UIA 动作，不移动用户物理鼠标。
- **第二层（受控瞬时借用，自动兜底）**：对画布、自绘控件、拖拽与无 `ScrollPattern` 区域，默认协作模式在确认前台归属、同进程启用且无用户按键后，毫秒级借用光标完成动作并立即原位归还；若需严禁触碰物理光标可显式传 `pointer="virtual"`。
- **第三层（管理员/UIPI 窗口）**：遇 `[UIPI]` 或 `[ACCESS_UNKNOWN]` 立即停手，严禁自行提权或代点授权。仅当用户明确要求操作该高权限窗口时，先 `WindowState` 核实 `hwnd` 与标题，再单独调用 `reviewed_pointer` 或 `pointer_begin` / `pointer_send` / `pointer_end` 请用户本人确认。

## 四、通用表单、文件与复杂界面要点
- **文本输入与替换**：已知具名输入框优先 `fill(text, value)`（双次读回核验）；普通焦点整框替换用 `paste(text, clear=true)`；带 `press_enter=true` 时确保输入值准确可读后再提交。
- **动态窗口与弹窗**：同窗口新建标签页、标脏（`*`）或保存改名后会自动追踪最新标题；弹窗关闭返回主窗口后，下一步请绑定主窗口标题。
- **保存与重开验证**：保存文件优先填绝对路径并核对真实路径，不得仅凭标题栏判断；若任务要求关闭并重开验证，严格按指定路径重开并逐页复核。
- **表格与图表**：表格类软件批量读写优先 `select_cell(cell, sheet)` / `paste_grid(start, rows, sheet)` / `read_cells(cells/range, sheet)`；连续组合键用 `shortcut(keys=["alt","h","b","a"])` 一次发送而非拆成多步；图形对象避免遮挡数据，位置与样式均须高清图复验。
