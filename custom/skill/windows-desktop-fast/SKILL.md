---
name: windows-desktop-fast
description: 通过 windows-mcp 操作 Windows 桌面。优先批量输入与局部读回，按需看图。
---

# 桌面操作

- 只把用户实体 Esc 或 ESC_ABORT 当作用户急停。模型发送的 Esc 用来关闭界面。失焦、重绘和控件暂不可用时先重新观察，按已完成的结果继续，不能把技术错误报告成用户接管。
- 交付前逐项检查用户要求。发现错误就修正并读回复验；已勾选项目后来发现错误用 review={"recheck":["样式"]} 重新列为待修。遇 [REPAIR] 或 [CHANGE_METHOD] 先确认已生效部分，换用安全的具名控件、快捷键、属性面板或局部高清观察。不要跳过可修复项，也不要盲重发。操作不确定时先查结果。
- [INCOMPLETE] 代表仍有缺口。release_after 仅交还键鼠。授权仍有效且未叫停时，检查证据后继续补缺；用户中止、实体 Esc、权限限制、用户设定的预算到期或没有安全可行方法时停止并说明。不要强抢焦点。没有用户上限就不要自行添加时间或调用上限。
- 多项交付先在首个 Batch 附 review={"items":["内容","样式","无遮挡","路径","重开"],"seconds":600}，按实际要求改标签和时间，无限时则省略 seconds。只填公开短标签。后续已有操作可附 review={"checked":["内容"]}，只能勾销上一轮已取证的项目。计时仅覆盖 Batch 起点后的墙钟，工具上限另计。不要为更新清单单独发请求。
- 完成视觉要求须真正查看高清图，若返回文件路径要打开看。样式、精度、位置、遮挡与重开各自取证；验收前清除选中框及提示浮层。图形优先 graphic inspect/place，已知弹窗优先 dialog，后台预检仅用于独立等待。
- 最后一次 Batch 设置 release_after=true，在返回截图前交还控制权；不能与 prefetch 同批。之后可用 ControlStatus 检查。已知预期显示时用 read_cells 的 expected 映射（大写地址到精确显示字符串），不符会中止后续步骤。只有核对实际值后才修正，不能覆盖正确的公式来迎合预期。
遵守用户的工具、权限和文件范围。纯桌面任务只用获准的桌面工具，主对话执行，不调用脚本、后台接口或子代理。

## 定位、批处理与验证
- 按需加载工具说明。常规任务先用 Batch，结束时用 ControlStatus。只有需要其他工具时才看它的定义。同一会话参数已知时无需反复读取。
- 每批传公开短句 progress，禁止隐私、原文或内部推理。用完整标题绑定 window，steps 为动作数组。可把确定的连续操作合并，但弹窗、未知菜单、文件覆盖前先确认目标。
- 首次定位用 ensure_window(name,launch=true)，多个窗口用完整标题。用最新 click_idx(index,rev)，页面变化后刷新索引。
- 支持 Short Batch 时可混用 ["key ctrl+tab","see Button 应用","go Button 应用"] 与 JSON。key alt+f,a 是依次发送，go 是 activate，see 是 verify。普通步骤与 JSON 共用窗口检查，优先绑定完整标题。最新 click_idx(index,rev) 和 pick_item 可混用。切窗用单独 JSON，跨窗票据和所属弹窗要精确标题。
- 根据界面风险分段。稳定页面一段约 6–8 步，打开弹窗或切页约 2–5 步，未知界面只规划到下一处可观察结果。插件会在段间复核用户交互与窗口，已知流程可合批。安全提示、覆盖或提交先核对授权，禁止盲目启用或反复粘贴。只补未完成步骤。
- 等待具体状态优先 verify 或 fill（timeout 最多 5 秒），窗口用 await_window（最多 10 秒）。固定 wait 只在无可观察信号时用 duration 或 seconds。差异视图缺少必要控件时用 WindowState(diff=false) 查完整列表。
- 已知表单优先一批完成。先 activate 切页，再 {"op":"fill","text":"输入框完整名称","value":"新值"} 替换非密码框并双次复核。已知按钮后紧接 {"op":"verify","role":"Text","text":"界面预期出现的完整文字"} 或 verify(role="ListItem",text=完整名称,selected=true)。按钮仅确认派发，必须根据真实业务结果验收。verify 检查当前状态，不证明状态是刚发生的。跨弹窗按步骤传 window 完整标题。只在必要时返回整树，已知路径无需逐步截图。未知页面、未授权提交、遮挡、重名或验证失败时停止当前链并核对，禁止重放已执行步骤。
- 已确认弹窗和控件名称时，把打开、核对、操作和返回验证合成一个 Batch。示例（名称按当前软件替换） `["key ctrl+o","dialog 打开 | Edit 文件名:",{"op":"fill","text":"文件名:","value":"报告.txt"},"key enter",{"op":"await_window","name":"报告.txt"}]`。必须绑定原窗口完整标题，首步仅一个快捷键，第二步等价于 `{"op":"await_window","name":"打开","owned":true,"check":{"role":"Edit","text":"文件名:"}}`。之后仅用具名 fill/verify/activate、末尾 enter 或 esc、最终只读 await_window。未知弹窗、重名项、覆盖提示先观察，不假定或重发。已知完整流程不额外拆成预检和恢复。
- 已知新窗口完整标题和控件时，合并打开、等待、核对。例如绑定原窗口完整标题 steps=["key enter",{"op":"await_window","name":"目标完整标题","check":{"role":"TabItem","text":"目标选项卡","selected":true}}]。只用已观察或明确指定的目标，check 只读，不能推断其他内容。窗口已出现但控件未核实就只查目标，不再打开。PARTIAL_SCAN 不能证明控件不存在。
- 需要跨调用核验时，shortcut、activate、fill、verify 可在末尾接 "next Button 应用" 或 {"op":"prefetch","window":"已知所属弹窗完整标题","role":"Button","text":"应用"}。下一批 window 绑定目标完整标题，第一步 "resume 返回的ticket"。不要混入截图、表格、粘贴或其他操作。仅等待就绪时优先下一批开头 see。
- 改名或替换完整编辑框用 {"op":"paste","method":"direct","clear":true,"text":"新名称","press_enter":true}，或对已知标签用 fill。普通 paste 加 press_enter 会核对编辑框全文两次再回车，局部插入请先 paste 再读回。剪贴板有待粘贴对象时用 direct。
- fill 仅核验输入框。提交类任务把 fill、回车、await_window(预期目标) 放在同一批，随后核对实际内容和位置。剪切待粘贴时具名 fill 可用原生值或短文字键入，不要用 paste 覆盖剪贴板。COMMIT_BLOCKED 时先读提示，禁止自动覆盖；COMMIT_UNVERIFIED 只复查，不重发。控件文字正确不代表已经保存。
- 保存本地文件时尽量先核实唯一目标目录，在具名输入框填完整绝对路径。新建和改名后读回精确名称再进入。初始 review 可附 path 和 path_item（如“路径”，须在 items 内），目标确定后在该目录的资源管理器窗口确认无重命名或编辑进行，先用 "key ctrl+l,esc" 刷新地址，再同批执行 {"op":"verify_path","path":"完整绝对文件名"}。仅接受未编辑的地址栏、普通目录和列表内唯一完整文件名。offscreen 仅证实目录项存在，视觉验收须另行定位并看图。未通过时核实实际位置，只修正本次创建的文件，不能覆盖或移动已有文件。标题栏不能证明路径。
- 对刚核实的列表项，用 click_idx(index,rev,clicks=2) 同批接 await_window；协作模式仅执行一次默认打开动作，不发送物理双击。多个同名关闭按钮先核对所属区域。图形必须精确到指定位置时用 fit=false；adjusted 表示实际位置已避让，核对偏差和遮挡再验收。
- 常规批次不截图。screenshot_after="auto" 在失败且目标仍在前台时尝试截图，视觉判断和最终凭证显式用 true。需要控件树才用 return_state=true，优先局部 region。像素按本次图片的原点和比例换算，控件坐标直接用。

## 通用菜单、对话框和故障恢复
- 轻量实验版：普通点击不会结束任务，带完整窗口名的具名操作和可核实索引会自动重新定位。相对输入前仍需确认焦点。任务清单仅反馈，不能据此声称已完成。可修正的缺口直接修正并核验，无需询问是否继续。
- 完整窗口标题下的可逆操作，若确定等效按键和预期选项，可用 {"op":"activate","role":"Button","text":"按钮名","fallback_key":"ctrl+t","confirm":{"role":"TabItem","text":"预期标签名","selected":true}}（按应用实际替换）。仅确认按钮禁用且未点击时改用该键，任一路径都校验选中结果。禁止猜键或用于权限、提交、删除等操作。
- 提交编辑后若按钮仍禁用，先核对编辑框是否仍在、提交是否生效。不要盲补 Enter。跨布局变化优先用完整窗口标题和具名 activate，已派发或结果不确定时先读回。
- 已自动恢复或 revalidated 的步骤按返回结果继续，不重放。短暂失焦、已知弹窗交接和控件重排由插件先行核对。若仍有拦截，先读当前状态，仅补未完成动作，禁止对未知前台发送按键。实体 Esc 立即停，不得自动重连或重试。
- [ITEM_UNRESOLVED] 未派发时，优先用当前窗口最新状态中的唯一同名可用控件及新 rev 执行 click_idx，或改用已确认的原生快捷键。遇到派发结果不确定先核对效果，禁止盲目重发。
- 选项已生效而父工具栏仍在前台时，只退出残留层，禁止重复应用选项。若已确认回到原窗口，不要额外发 Esc。对话框确定后若还要输入，将下一步 window 明确绑定原主窗口完整标题，不沿用已关闭的对话框。
- 替换普通表单字段优先 fill 或 paste(clear=true)。未确认、内容不符或剪贴板变化时先核对当前值，只修正有差异的字段，不重放整批。
- [BACKGROUND] 或目标不在前台时，先单独调用 Batch，绑定原窗口完整标题，steps 只传 switch(name=完整标题)，return_state=true。若返回 [OWNED_POPUP]，已定位弹窗，核对最新 rev 和按钮再操作。不要向未核实的前台使用裸 Click 或 Shortcut。
- 遇无标题附属窗口，先核对弹窗内容和操作权限。若最新状态显示目标按钮 [inv]，用原窗口标题和单步 click_idx(index,rev)，填入实际编号和最新版本。不带偏移，不猜编号。操作后读回。不能自动接受许可、覆盖文件或确认未知弹窗。
- Alt 菜单键默认间隔 0.15 秒，需等菜单稳定，慢应用可用 interval=0.25。颜色面板和浮动工具栏先用局部图核对选中项，再确认并核对关闭，勿紧接下一组 Alt。按键已派发不代表操作已生效。菜单仍展开时先核对界面。单项受阻先继续其他独立步骤，保存前确认完整路径，不能为减少调用而跳过交付项。
- 系统会核对菜单归属。已知对话框可保留外层 window，在步骤里另写精确标题，例如 {"op":"shortcut","window":"另存为","keys":"alt+n"}。未识别时先查 WindowState，单独绑定已确认的弹窗，完成后回原窗口。不要为消除报错而关闭校验。
- ensure_window 可用 name、title 或已绑定的 window。shortcut 接受 shortcut 或 keys。缺失的行尾仅在确认可清空时用 pad_rows=true 补空。遇 [VIRTUAL_UNSUPPORTED] 查看新控件树改用具名操作或快捷键，未知结果禁止补点。
- 打开对话框的批次用 return_state=true，已返回实际对话框完整标题与 rev 时直接使用，不必再查 WindowState。已核对的同类表单按焦点顺序合并定位、填写、切换和读回，遇到未知界面、提交、覆盖提示先停下核对。不要每点一下都等模型。
- 二级菜单首次查看完整列表项名。再次操作可在同一 Batch 绑定实际对话框，依次发送已核实的展开快捷键和 {"op":"pick_item","text":"列表项完整名称"}，只匹配所属弹层的唯一可见 ListItem。找不到时核对返回状态。ListItem [inv] 或 [sel] 可用 click_idx(index,rev)。主窗口与对话框的 rev 不通用，遇重绘或换页先刷新。
- 要求固定小数位时，先选数值或百分比类别。复合 Spinner 需先用可见访问键或 Tab 聚焦，核对数字输入框后用 set_number(index,rev,value=2)。verified 仅表示输入框已回读，确认对话框后再核对实际显示。

## 图形和遮挡
- graphic inspect 的 can_move 只表示原生 Move。placement=place:arrows 时即便 can_move=false 仍可 place。用相同 loc 和最新 token，to 为目标左上角。只有确知选中并聚焦才可省略 token。移动后按 bounds 和 clear 核对。
- 图形定位：先从高清图取得必须避让的屏幕矩形，含文字、表格和面板。用户允许就近放置时，graphic(mode="place",loc=[x,y],to=[x,y],fit=true,avoid=[[左,上,右,下]]) 自动选最近可行落点并读回 clear。精确位置不加 fit。inspect 加 avoid 可复核。NO_SPACE 时先收起非必要侧栏或按授权调整布局后重测，勿重插。clear 仅核验所给矩形，仍需高清复核。
- 未到位先 inspect 看实际位置和剩余空间。can_select=true 时可 select，再用 nudge(direction="right",count=2) 小步试移并读回。优先用位置属性或一次 place 完成剩余位移。视区放不下时先调整布局、缩放或收起非必要侧栏，重新测量。不要重插、盲剪切或猜距离。
- 图形内文字先定位外层对象，再根据新状态中可见的子项名称用 graphic(mode="select",token=当前对象标识,loc=[x,y],part="完整子项名称")。只有 verified=select 才确认子项焦点，按应用的编辑操作修改并读回最终文字。移动会改变 token，先排版再编辑。键盘对齐失败先读回位置。
- **工具栏折叠与防重插**：侧边栏或窄窗口导致顶部功能区折叠时，必须先展开对应分组或改用通用对话框（如 `Ctrl+1`）完成全部格式要求；插入图表等视觉对象后如未看清，先用局部高清图确认是否已生成，**严禁在未确认的情况下盲目重发插图快捷键导致重复叠加**。

## Excel
- 只在目标工作表和可覆盖范围已确认后录入。示例为 {"window":"实际工作簿标题","progress":"录入并核对金额","steps":[{"op":"paste_grid","sheet":"Sheet1","start":"A1","rows":[["单价","数量","金额"],[12,3,"=A2*B2"]]},{"op":"read_cells","sheet":"Sheet1","cells":["C2"]}]}。仅运行用户授权的公式。display 仅核对显示值，sample 仅抽查，公式只检查结果变化。遇 GRID_UNVERIFIED 先读回，只补缺项，勿整块重贴。
- select_cell(cell,sheet) 可选可见单格或矩形（如 A1:D1），横纵合计最多扩选 32 步，核对后再应用格式。read_cells 默认精确比较。只验显示格式时用 trim_display=true 忽略首尾空白，返回值仍保留原文。支持 1–64 个不同地址，每 16 个复核视区。sheet 是防写错页的断言，先切换并验证。金额和百分比要核对显示位数，格式不对改属性面板而非公式。切表用 shortcut 的 ctrl+pageup 或 ctrl+pagedown，紧接带目标 sheet 的 read_cells 验证，可在同批执行。地址或工作表不符时会停止后续输入。离屏、合并单元格或格式颜色用定位后局部核验。
- 图表等对象被选中时，先用带 sheet 的 read_cells 读取可见区域，不要直接发按键恢复。读取不会切回单元格。写入前必须确认单元格选区，优先传 sheet 和 start。连续粘贴只有两次显示读回一致才继续。出现 [CLIPBOARD_CHANGED] 先核对焦点与内容。
- 移动图表或其他对象优先使用布局控件。必须剪切时，先核实选中对象和目标位置，在同一批内用 Ctrl+X、可靠定位、Ctrl+V，勿猜坐标。遇 CLIPBOARD_UNVERIFIED 或 CLIPBOARD_CHANGED 先检查原对象与目标，不再剪切。粘贴后核对对象已在目标位置，缺失时禁止保存或关闭。
- 图表应避开已有数据（含辅助数据表）。要求颜色、小数位、标题、布局时，必须用局部 1:1 清晰图或原图逐项核对（不能凭快捷键或 `[LOW_RES_PREVIEW]` 缩略图认定成功），发现遮挡、缺色、缺小数或重复对象立即修正。未验证项在结果中单列。
- 完成前根据原始数据复算。用户要求保存时核对完整路径，并严格按要求的方式（如要求资源管理器双击则走资源管理器，不擅自用最近文件替代）重开复验。模型推算、读值、公式和样式证据应区分。

## 接管与权限
- [AUTO_RECOVER] 或 [FOCUS_CHANGED] 时自行核对已执行步骤，切回原窗口、重选目标，只补未完成操作。[ACTION_UNCERTAIN] 不得重放。目标不明确时不能猜。
- [ESC_ABORT] 或 esc_paused=true 立即结束本次任务，不轮询、不切回窗口、不重载服务、不自行恢复。无需单独恢复键。用户另发新任务再开始。
- USER_CONTROL 或 CONTROL_PREEMPTED 时禁止盲重试，先确认原因。收到明确接管、权限拒绝或请求取消立即停止。正常结束用 release_after=true 或 ControlStatus(release=true)。
- [UIPI]、[ACCESS_UNKNOWN] 或输入拒绝时停止盲点。禁止代点授权、关闭焦点校验或自行提权。只有用户明确要求控制该管理员窗口才可申请受控指针。按需查看 Batch 的授权参数。先用 WindowState 核实完整标题、hwnd 和截图，用户本人确认。单批 reviewed_pointer，连续操作依次 pointer_begin、pointer_send、pointer_end。每次单独一条非配方请求，开始和发送均绑定完整 window，不混用截图或其他步骤。只限左击和拖动，失焦、独立弹窗、错误、拒绝或超时后不重放。
