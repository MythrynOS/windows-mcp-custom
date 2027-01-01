[Windows-MCP Custom · 最新安装包 / Latest ZIP](https://github.com/MythrynOS/windows-mcp-custom/releases/latest/download/Windows-MCP-Custom.zip) · [使用说明 / Guide](../README.md) · [Credits](../NOTICE.md)

# 多客户端桌面配置

每台 Windows 电脑在本地生成配置。以下命令从仓库根目录执行，选择一个新的导出目录。使用 -ExportClients 时只准备运行环境和导出配置，不写入 Antigravity、DSH 或其他客户端。已有环境可追加 -SkipInstall。

~~~powershell
# 默认在连接时申请管理员权限
.\custom\setup.ps1 -ExportClients .\local-admin

# 继承客户端当前权限，无需 gsudo
.\custom\setup.ps1 -ExportClients .\local-standard -StandardDesktop

# 指定已有的 gsudo。旧参数 -AdminDesktop 仍可使用
.\custom\setup.ps1 -ExportClients .\local-explicit -AdminDesktop -GsudoPath 'C:\Tools\gsudo.exe'
~~~

## 管理员模式

默认通过 [gsudo](https://github.com/gerardog/gsudo/releases/tag/v2.6.1) 请求管理员权限。请使用 PowerShell 7 和只有可信用户能修改的本机目录。先检查 -GsudoPath 指定的文件或 PATH 中的 gsudo.exe 并核验发布者签名。没有现成程序时从官方 GitHub 下载 2.6.1 便携 ZIP，核对 ZIP 与对应架构程序的 SHA-256 及签名，缓存到 %LOCALAPPDATA%\Windows-MCP-Custom\gsudo\2.6.1 下。校验失败时停止。离线环境可提前准备好官方签名程序。安装器不启动 gsudo，不启用权限缓存，不修改 UAC。

双击 Install.cmd 生成管理员配置。运行 Install.cmd --standard 可生成普通配置，此时服务器继承宿主分配的权限。重新生成后须替换已有的 Windows-MCP 条目并重连，旧条目不会自动变更。

| 片段 | 合并位置 |
| --- | --- |
| mcp.json | Antigravity、Cursor、Claude Desktop 等使用 mcpServers 的客户端 |
| vscode.mcp.json | VS Code 的 servers 条目 |
| codex.toml | Codex 的 mcp_servers.windows-mcp 段 |
| dsh.cordis.patch.yml | 已装 dsh-windows-mcp 的 DSH，在活动 profile 的 cordis.patch.yml 找到 windows-mcp-bridge，按原缩进合并到该行，不重复增加同名桥。原桥有 name 或其他限制时保留。插件更新可能重写此行。 |

备份已有配置，只合并一个条目。不要把带本机绝对路径的文件发给其他用户。保留客户端自身的工具许可与桌面授权。DSH 已禁用的桥应由用户决定是否启用。管理员配置在每次启动服务器时正常请求提升权限，UAC 或管理员凭据由本人确认，取消后停止。DSH 片段关闭自动重连以免重复弹窗，其他客户端请按需设置启动超时与重连。恢复普通模式时替换为普通片段，结束旧连接并重启客户端。

这四份片段均面向允许启动本机 stdio 子进程的客户端。仅 HTTP/SSE、远程沙盒、WSL 或云端客户端不能直接使用。没有开放网络端口或设置自启动。受限客户端可能禁止申请管理员权限。DSH 普通配置使用独立临时目录，能启动不代表能控制桌面。遇到 SetCursorPos、[UIPI] 或授权被拒时停止重试，检查宿主是否允许本地进程进行桌面操作。使用 gsudo 默认通信模式，避免强制 --piped，本机实测后者在初始化时超时。

导出器只列入桌面操作工具，保留 WindowState、Batch、键盘鼠标和截图，ControlStatus 由服务自动提供。不直接开放 App、PowerShell、FileSystem、Registry、Process。工具筛选不构成安全隔离，Batch 与键鼠仍能操作管理员桌面。只用可信仓库、插件和客户端，避免多个客户端同时控制桌面。若不需要控制高权限窗口，优先普通模式。使用后断开 MCP，操作中按 Esc 急停。

验收时先查 tools/list，再用 WindowState 读取已知管理员窗口的完整标题。出现 [UIPI] 或 [ACCESS_UNKNOWN] 时检查客户端实际调用的路径与进程权限。不要仅凭工具能列出或截图可见判断输入已成功。


## 其他安装选项

直接调用 setup.ps1 且省略 -ExportClients 时会沿用旧模式，写入 Antigravity 配置和技能，默认也申请管理员权限。只使用导出片段时请保留 -ExportClients。已有虚拟环境可直接运行 export-clients.ps1 并指定 -OutputDir。开发者同步脚本 sync-upstream.ps1 仅限维护者在 Git 工作区使用。

## 协作指针（1.5.0 起默认开启）

`custom/settings.json` 默认带 WINDOWS_MCP_CONTROL=true 和 WINDOWS_MCP_COOPERATIVE=1，Install.cmd 生成的配置片段会自动带上，装好即是新版协作界面（顶部浮条 + 6 工具）。不要裸启动 serve，那是旧版 23 工具界面。旧配置需重新导出、替换条目并重连。可选 WINDOWS_MCP_CONTROL_IDLE_TIMEOUT=4（用户活动判定）、WINDOWS_MCP_CONTROL_IDLE_RELEASE=120（空闲释放秒数）、WINDOWS_MCP_AUTO_RESUME_WAIT=25（中断自动续跑等待）。不想要浮条时把 CONTROL 改回 false 并删除 COOPERATIVE 后重连。

协作时，顶部浮条显示操作、等待、共用鼠标与本次状态计时。工具可通过 Batch 的 progress 参数提供公开短句。不会读取聊天记录。协作模式中，调用间隔显示“AI 等待下一步”，连续 120 秒（WINDOWS_MCP_CONTROL_IDLE_RELEASE 可调）没有受控调用后自动释放。任务结束仍应立即 release。单纯观察截图不占用控制权。浮条不出现在 MCP 的截图里。

蓝色 AI 指针独立绘制。原生单击和表格输入允许用户继续移动鼠标。协作模式只把实体 Esc 作为用户急停。移动、点击、滚轮、普通按键都正常传给应用，不触发接管。用户仍能改变选区、输入焦点或窗口，焦点或选区可能变化时，Batch 可返回 [AUTO_RECOVER]、步骤号和可用的原窗口状态，供模型重新定位并继续。不会自动重放已发送的输入。协作模式下，Click 与 Batch 的默认单击仅对前台可见控件执行原生操作。动画从上次 AI 位置或首次目标附近起步。move 和 point 仅移动 AI 标记，不会悬停。带坐标的文本输入要求可核实的编辑焦点，不能靠坐标设置插入点。滚动需要可用的 ScrollPattern。缺少对应能力、双击、右击、拖动或多选时会提示 [VIRTUAL_UNSUPPORTED]，不会自动切换到系统鼠标。优先用键盘或原生控件。经用户明确同意才可在 Batch 的 click、click_text、click_idx、move、drag、scroll 中显式传 pointer="system" 共用鼠标，此时系统指针可能被用户移动干扰。独立授权的高权限指针通道也使用系统鼠标。动画与输入异步，快速操作会合并中间动画。

paste_grid 接受最多 1000 行、256 列、共 10000 格的矩形数据，通过 Excel 当前工作表焦点粘贴，沿用原有纯文本剪贴板恢复方式。请先确认选区，避免覆盖已有内容。它不读取或修改工作簿文件。具体用法见随附技能。

## 窗口识别和按需截图（dev）

裸应用名 Excel、Word、PowerPoint、Notepad、Explorer 需要匹配主窗口类名及实际进程。即使聊天标题以应用名开头也不会被当作目标。多份文档请给出完整标题。显式标题仍按标题和别名查找。

Batch 默认不附图。screenshot_after="auto" 在失败且目标仍为唯一、可访问的前台窗口时尝试窗口截图，失焦恢复、急停等优先返回状态。需要视觉核验或凭证时传 true。不要把省略截图理解为已验证结果。

Excel 使用当前前台工作表的 UI Automation 接口，无需 Excel 自动化对象。绑定窗口后，用 select_cell 指定 cell，用 paste_grid 的 start 指定起始地址，用 read_cells 的 cells 数组读取最多 16 个可见值。传入 sheet 可核对目标表名。示例见随包技能。切换工作表后核对表名再更改内容。不可见、错表、地址无法核验时停止本批后续输入。读回值不等同于公式原文，样式仍需看图确认。

### Excel 连续粘贴核对（dev）

paste_grid 在 Ctrl+V 前确认活动表、起点和可读范围，发送一次后等待两次一致的读回。可见区域不超过 32 格时逐格检查，更大的可见区域抽查 16 格。display 表示核对了整块显示值，sample 表示只核对了部分单元格。公式仅检查结果从原值变为非空、非错误显示，无法验证公式原文。相同结果、空结果或特殊数字格式可能触发保守暂停。读回与预期不符时只重读，不自动重贴。收到 GRID_UNVERIFIED 时先核对已写入的区域，再决定是否补录缺项。

## 跨应用批处理（dev）

`{"op":"shortcut","keys":["ctrl+home","shift+end","ctrl+b"]}` 表示连续三组按键。每组计入动作预算，最多 16 组。窗口、Esc、用户交互在各组之间重新检查。快捷键名和别名冲突在执行前校验，单键仍可写 shortcut。ensure_window 支持 name、title、app 或批次绑定的 window。显式 expect_window 保持严格校验。

默认绑定只跟随已核实归属的前台菜单。对话框需要指定完整步骤 window，窗口必须属于原窗口且进程相同。弹出期间只在原窗口前台时短暂等候。无效索引需依据新 rev 重新定位。输入结果不确定时不重放，可能已执行的操作须先核对。

协作模式的 click_text 对已绑定窗口内唯一精确匹配的按钮，单次左击且无偏移时优先核实原控件并调用 Invoke。普通粘贴和表格粘贴在发送前会校验剪贴板内容。图表获得焦点时，指定 sheet 的 read_cells 可从当前工作表的唯一可见网格读取，不改变选区，写入仍要求单元格焦点。

虚拟单击优先使用可访问性接口，可识别自定义控件模式、旧式默认动作、标签或图标的直接按钮父控件和原生 Win32 按钮。只要已派发就不会换另一种方式再次触发。原生按钮的 sent 仅表示已发送。未暴露动作的自绘画布仍需使用应用提供的快捷键等方式。

表格 select_cell 可用 cell 或 range 表示可见矩形，如 A1:D4。先核实端点，向右和向下扩选合计最多 32 步，之后核对两端。paste_grid 默认拒绝不等宽输入，仅在明确指定 pad_rows=true 时用空白补齐短行，可能清空已有内容。

无标题附属窗口可沿用绑定的主窗口标题，以最新 click_idx(index,rev) 单击有 Invoke 的按钮或菜单项。仅当快照与实时前台一致，且所有权、进程、命中窗口、控件名称、边界和 RuntimeId 均可确认时派发一次。禁止向无标题弹窗盲发文字。显式 expect_window 仍严格匹配。Alt 菜单序列默认间隔 150 毫秒，后续按键前需连续确认前台稳定。普通按键间隔默认 25 毫秒，Ctrl 切页默认停留至少 180 毫秒，Ctrl+V 后默认停留至少 350 毫秒。shortcut.interval 可指定 0.025–0.5 秒。菜单收起时短暂等待原窗口恢复，不自动重放。

同一 Batch 中的 Ctrl+C 或 Ctrl+X 会观察剪贴板序号是否变化并稳定，Ctrl+V 前再次核对。序号未更新、不可用或再次变化时停止粘贴。该检查不读取剪贴板内容，不能证明对象已落在预期位置。分开调用的快捷键不共享序号。

独立 Shortcut 和 Batch 在合成 Esc 释放时处理按键历史。独立 WindowState 在新请求开始时初始化检测，批次内的读回不会清除急停。实体 Esc 仍须立即停止，禁止自动重试。WindowState 的 [BACKGROUND] 代表只能观察，不能直接按键。显式 switch 或 ensure_window 定位到所属弹窗后返回 [OWNED_POPUP] 及新状态，不执行余下输入。核对按钮和新 rev 后再继续。

### 嵌入图形与对话框

绑定当前窗口，使用屏幕坐标。先用 `{"op":"graphic","mode":"inspect","loc":[x,y]}` 查看点上的图形候选、名称、边界、能力和 token。检查具体对象，避免选中容器。取返回的 token 和原 loc，传入相同 op，按以下模式操作。

- `place` 使用 `to:[左,上]` 屏幕坐标。若 loc 命中已选中且有键盘焦点的唯一图形，可省略 token。优先使用原生 Transform.Move。无原生移动时，仅对可验证选中与焦点的对象进行闭环方向键定位，单轴误差不超过 2 像素。受 Batch 总动作预算限制。越界、对象变形、焦点变化或移动未确认时停下并核对，部分位移可能已生效。
- `select` 仅调用原生选择接口并读回，不能确认时禁止重试或继续发键。
- `move` 需要 can_move，增加 `to:[左,上]` 指定窗口范围内的屏幕坐标。
- `nudge` 要求对象已选中且有键盘焦点，提供 direction（left/right/up/down）与 count（1–16）。每次只发一个方向键，检查边界位移。不具备上述能力时改用应用的布局属性。移动后重新 inspect，旧 token 包含旧位置。

graphic 不移动系统鼠标，不使用剪贴板或回落为坐标点击。它仅处理公开可见 UIA 对象的应用，无法控制纯像素画布。普通 click 仍按命中测试工作，不用于选图。

打开二级下拉面板时，显式绑定对话框完整标题，使用该标题下最新的 click_idx(index,rev) 选择带 inv 或 sel 的 ListItem。也可以绑定文档，给步骤设置完整对话框 window。不同窗口不可混用 rev。数字设置先选择类别，刷新控件后用 `{"op":"set_number","index":5,"rev":12,"value":2}`（示例编号），仅操作有稳定标识、可读写且原值为整数的输入框。读回确认后再提交，最终显示单独核验。

### 已知界面的连续操作

绑定窗口后，Batch 内可组合 `{"op":"activate","role":"TabItem","text":"显示"}` 等步骤。支持 TabItem、RadioButton、ListItem 和 Button。每步重新定位唯一完整名称，检查命中和焦点。前三项读回选中结果，Button 只确认派发，业务结果仍需核对。

### 表单填写和局部验证

在 Batch 中绑定完整窗口标题，先观察可用的控件名。已知路径可以连续执行以下步骤。

```json
[{"op":"activate","role":"TabItem","text":"高级"},
 {"op":"fill","text":"显示名称","value":"示例"},
 {"op":"verify","role":"ListItem","text":"默认","selected":true}]
```

fill 仅写入可命中且完整名称唯一的普通 Edit，通过 ValuePattern 一次替换全部内容并两次读回，已有相同值时不写入。verify 只读检查当前窗口内唯一、可见、启用的指定控件，可核对 Edit 的 value 或选项的 selected=true。timeout 单位为秒，默认 1.2，每次等待最多 2 秒，不含系统调用本身。重绘只重复查询，遇到身份不明、输入不确定或验证失败即停。只确认按钮派发并不能证明文件已经保存。跨窗口操作仍需验证归属和完整标题。成功的连续核对步骤精简返回，必要时显式请求 return_state。
