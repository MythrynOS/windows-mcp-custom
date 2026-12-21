---
name: windows-desktop-fast
description: 通过 windows-mcp 操作 Windows 桌面。优先批量输入与局部读回，按需看图。
---

# 桌面操作

遵守用户的工具、权限和文件范围。纯桌面任务只用获准的桌面工具，主对话执行，不调用脚本、后台接口或子代理。

- 已知操作能合批就合批。必须分两批、同一窗口内仅需等待下一控件就绪、规划不依赖该结果时，第一批完成当前动作并保留结果校验，把下一控件的 verify 放到第二批开头，通过后才执行依赖操作。不要单独发一轮等待。需要跨批复核控件身份且工具声明支持 prefetch 时，可用首批末尾 prefetch(role,text) 和次批开头 resume(ticket)。PENDING 不能当成功。窗口变化或失败时重新观察，禁止跳过保存、提交、输入等结果验证。
- 已知表单优先一批完成。先 activate 切页，再 {"op":"fill","text":"输入框完整名称","value":"新值"} 替换非密码框并双次复核。已知按钮后紧接 {"op":"verify","role":"Text","text":"界面预期出现的完整文字"} 或 verify(role="ListItem",text=完整名称,selected=true)。按钮仅确认派发，必须根据真实业务结果验收。verify 检查当前状态，不证明状态是刚发生的。跨弹窗按步骤传 window 完整标题。只在必要时返回整树，已知路径无需逐步截图。未知页面、未授权提交、遮挡、重名或验证失败时停止当前链并核对，禁止重放已执行步骤。
- 减少模型往返。已识别的对话框、设置页和列表用同一批连续执行，例如 {"op":"activate","role":"TabItem","text":"显示"}、{"op":"activate","role":"ListItem","text":"紧凑"}。每一步实时按完整名称和类型查找，无需在中间刷新编号。也支持 RadioButton、Button。已授权且明确的按钮才执行，提交后核对状态。遇未知页面、歧义或用户输入先读取状态。不要猜名称。
- 按需加载工具说明。常规任务先用 Batch，结束时用 ControlStatus。只有需要其他工具时才看它的定义。同一会话参数已知时无需反复读取。
- 每批传公开短句 progress，禁止隐私、原文或内部推理。用完整标题绑定 window，steps 为动作数组。可把确定的连续操作合并，但弹窗、未知菜单、文件覆盖前先确认目标。
- 首次定位可用 {"op":"ensure_window","name":"Excel","launch":true}。已有多个工作簿时按完整标题选取。不得覆盖无关文件。窗口、控件不明才用 WindowState。使用最新的 click_idx(index,rev)，[STALE_INDEX] 后按新状态重选。
- 常规批次不截图。screenshot_after="auto" 在失败且目标仍在前台时尝试截图，视觉判断和最终凭证显式用 true。需要控件树才用 return_state=true，优先局部 region。像素按本次图片的原点和比例换算，控件坐标直接用。
- **质量高于速度**：绝不能为省调用而跳过格式、底色、字体颜色、小数位、指定路径或重开验证。看到 `[LOW_RES_PREVIEW]` 或 `Scale > 2` 时，**严禁用缩略糊图做文字/小数/颜色/遮挡验收**，必须传局部 `region` 看 1:1 清晰图（或 `inline_max_bytes=0` 原图）逐项确认。看到 `[MINIMIZED]` 必须先用 `switch`/`ensure_window` 恢复窗口，禁止使用最小化坐标。
- **工具栏折叠与防重插**：侧边栏或窄窗口导致顶部功能区折叠时，必须先展开对应分组或改用通用对话框（如 `Ctrl+1`）完成全部格式要求；插入图表等视觉对象后如未看清，先用局部高清图确认是否已生成，**严禁在未确认的情况下盲目重发插图快捷键导致重复叠加**。
- 优先 invoke_text、set_value。协作模式下 Click 和 Batch 默认只用原生单击，point 和 move 仅指示。遇 [VIRTUAL_UNSUPPORTED] 改用控件或快捷键，不重放。只有用户明确同意共用鼠标时才可用 Batch 的 pointer="system"。type 必须传 loc，已有焦点用 paste(text)，仅替换整栏时 clear=true。

## 通用菜单、对话框和故障恢复

- 在同一窗口内把确定的快捷键写成一组，例如 {"op":"shortcut","keys":["ctrl+home","shift+end","ctrl+b"]}。每个元素是一个组合键，最多 16 个。只在已知菜单路径连续使用。新文档、提交、覆盖、陌生菜单前先停下来读界面。
- [BACKGROUND] 或目标不在前台时，先单独调用 Batch，绑定原窗口完整标题，steps 只传 switch(name=完整标题)，return_state=true。若返回 [OWNED_POPUP]，已定位弹窗，核对最新 rev 和按钮再操作。不要向未核实的前台使用裸 Click 或 Shortcut。
- 遇无标题附属窗口，先核对弹窗内容和操作权限。若最新状态显示目标按钮 [inv]，用原窗口标题和单步 click_idx(index,rev)，填入实际编号和最新版本。不带偏移，不猜编号。操作后读回。不能自动接受许可、覆盖文件或确认未知弹窗。
- Alt 菜单键默认间隔 0.15 秒，需等菜单稳定，慢应用可用 interval=0.25。颜色面板和浮动工具栏先用局部图核对选中项，再确认并核对关闭，勿紧接下一组 Alt。按键已派发不代表操作已生效。菜单仍展开时先核对界面。单项受阻先继续其他独立步骤，保存前确认完整路径，不能为减少调用而跳过交付项。
- 系统会核对菜单归属。已知对话框可保留外层 window，在步骤里另写精确标题，例如 {"op":"shortcut","window":"另存为","keys":"alt+n"}。未识别时先查 WindowState，单独绑定已确认的弹窗，完成后回原窗口。不要为消除报错而关闭校验。
- ensure_window 可用 name、title 或已绑定的 window。shortcut 接受 shortcut 或 keys。缺失的行尾仅在确认可清空时用 pad_rows=true 补空。遇 [VIRTUAL_UNSUPPORTED] 查看新控件树改用具名操作或快捷键，未知结果禁止补点。

## Excel

- 只在目标工作表和可覆盖范围已确认后录入。示例为 {"window":"实际工作簿标题","progress":"录入并核对金额","steps":[{"op":"paste_grid","sheet":"Sheet1","start":"A1","rows":[["单价","数量","金额"],[12,3,"=A2*B2"]]},{"op":"read_cells","sheet":"Sheet1","cells":["C2"]}]}。仅运行用户授权的公式。display 仅核对显示值，sample 仅抽查，公式只检查结果变化。遇 GRID_UNVERIFIED 先读回，只补缺项，勿整块重贴。
- select_cell(cell,sheet) 可选可见单格或矩形（如 A1:D1），横纵合计最多扩选 32 步，核对后再应用格式。read_cells 每次核对 1–16 格界面值。切表用 shortcut 的 ctrl+pageup 或 ctrl+pagedown，紧接带目标 sheet 的 read_cells 验证，可在同批执行。地址或工作表不符时会停止后续输入。离屏、合并单元格或格式颜色用定位后局部核验。
- 图表等对象被选中时，先用带 sheet 的 read_cells 读取可见区域，不要直接发按键恢复。读取不会切回单元格。写入前必须确认单元格选区，优先传 sheet 和 start。连续粘贴只有两次显示读回一致才继续。出现 [CLIPBOARD_CHANGED] 先核对焦点与内容。
- 移动图表或其他对象优先使用布局控件。必须剪切时，先核实选中对象和目标位置，在同一批内用 Ctrl+X、可靠定位、Ctrl+V，勿猜坐标。遇 CLIPBOARD_UNVERIFIED 或 CLIPBOARD_CHANGED 先检查原对象与目标，不再剪切。粘贴后核对对象已在目标位置，缺失时禁止保存或关闭。
- 图表应避开已有数据（含辅助数据表）。要求颜色、小数位、标题、布局时，必须用局部 1:1 清晰图或原图逐项核对（不能凭快捷键或 `[LOW_RES_PREVIEW]` 缩略图认定成功），发现遮挡、缺色、缺小数或重复对象立即修正。未验证项在结果中单列。
- 完成前根据原始数据复算。用户要求保存时核对完整路径，并严格按要求的方式（如要求资源管理器双击则走资源管理器，不擅自用最近文件替代）重开复验。模型推算、读值、公式和样式证据应区分。

- 打开对话框的批次用 return_state=true，已返回实际对话框完整标题与 rev 时直接使用，不必再查 WindowState。已核对的同类表单按焦点顺序合并定位、填写、切换和读回，遇到未知界面、提交、覆盖提示先停下核对。不要每点一下都等模型。
- 二级菜单首次查看完整列表项名。再次操作可在同一 Batch 绑定实际对话框，依次发送已核实的展开快捷键和 {"op":"pick_item","text":"列表项完整名称"}，只匹配所属弹层的唯一可见 ListItem。找不到时核对返回状态。ListItem [inv] 或 [sel] 可用 click_idx(index,rev)。主窗口与对话框的 rev 不通用，遇重绘或换页先刷新。
- 要求固定小数位时，先选数值或百分比类别。复合 Spinner 需先用可见访问键或 Tab 聚焦，核对数字输入框后用 set_number(index,rev,value=2)。verified 仅表示输入框已回读，确认对话框后再核对实际显示。
- 移动图形优先一次定位。绑定完整标题，已选中且聚焦的图形直接 {"op":"graphic","mode":"place","loc":[对象内部屏幕X,对象内部屏幕Y],"to":[目标左边X,目标上边Y]}，坐标取原始屏幕像素，避开侧栏并留边距。未选中时先 graphic(mode="inspect",loc=[x,y])，确认对象后在 place 加 token。读回 verified 和 bounds。不要反复发方向键、截图猜距离、盲剪切或重插。无法验证时用属性面板。

## 接管与权限

- [AUTO_RECOVER] 或 [FOCUS_CHANGED] 时自行核对已执行步骤，切回原窗口、重选目标，只补未完成操作。[ACTION_UNCERTAIN] 不得重放。目标不明确时不能猜。
- 实体 Esc、[ESC_ABORT]、USER_CONTROL 或 CONTROL_PREEMPTED 时立即停止并告知，禁止自动重试。操作结束或等待用户时调用 ControlStatus(release=true)。发送、删除、提交前先核对授权和对象。
- [UIPI]、[ACCESS_UNKNOWN] 或输入拒绝时停止盲点。禁止代点授权、关闭焦点校验或自行提权。只有用户明确要求控制该管理员窗口才可申请受控指针。按需查看 Batch 的授权参数。先用 WindowState 核实完整标题、hwnd 和截图，用户本人确认。单批 reviewed_pointer，连续操作依次 pointer_begin、pointer_send、pointer_end。每次单独一条非配方请求，开始和发送均绑定完整 window，不混用截图或其他步骤。只限左击和拖动，失焦、独立弹窗、错误、拒绝或超时后不重放。
