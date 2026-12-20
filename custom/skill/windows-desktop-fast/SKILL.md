---
name: windows-desktop-fast
description: >-
  当需要通过 windows-mcp 操作 Windows 原生桌面软件时按需激活：直接在当前对话使用
  WindowState（窗口绑定+增量 UI 树 Diff+[#idx] 索引）、Batch 批量动作（含 UIA 原生直调、
  if_text/while_not_text 轻量控制流、window 自动绑定矩形）、click_text/wait_text 离线文字定位、
  Esc 急停与自适应 <=9.2KB 内联 JPEG 截图（免额外 read_file）。
---

# Windows 桌面极速操作规范

## 1. 通道优先级
1. **能用终端 / 文件 / API 完成的**，绝不走 GUI。
2. **网页操作**优先使用内置 Browser 工具，不要截屏点浏览器。
3. **原生桌面软件**才使用 `windows-mcp`，且**直接在当前主对话执行，不要派发子代理**。

## 2. WindowState（多页面 / 复杂窗口首选状态工具）
- `WindowState(window="设置", diff=True, include_text=True, include_screenshot=False)`：
  - 按窗口标题子串自动锁定目标窗口（支持 `"微信|Weixin"` 多别名），免手算全屏 `region`。
  - 默认 `diff=True`：首次返回精简 `Full` 控件树，后续只返回 `+新增 / ~变化 / -消失`，多页面切换极省 token。
  - 返回的 `[#idx]`（及 `[inv,val,exp,tog]` Pattern 标记）可直接传给 `Batch` 的 `click_idx` / `set_value(index=...)`。
  - 需要看视觉画面时设 `include_screenshot=True`：自动合并同进程可见弹窗/菜单矩形并压到 `≤9.2KB` 直内联。

## 3. Batch 速查（无需先读多个 schema）
直接调用 `windows-mcp` 的 `Batch`，把确定连贯的步骤合并进 1 次调用：
- 顶层 `window`: 传入窗口名（如 `"设置"` 或 `"微信|Weixin"`）即可自动绑定窗口及弹窗矩形截图、默认失焦中止（同 `expect_window`）并缩小文字定位范围。
- `steps`: 数组，每项含 `op`（或别名 `action`）：
  - **基础定位与输入**：
    - `{"op": "switch", "name": "设置"}`（自动轮询切前台）
    - `{"op": "click_idx", "index": 12, "button": "left", "clicks": 1}`（直消费 `WindowState` 的 `[#idx]`）
    - `{"op": "click_text", "text": "发送", "mode": "auto", "button": "left", "region": [l,t,r,b], "timeout": 2.0, "optional": false, "index": 0, "dx": 0, "dy": 0}`（UIA 优先 + Windows 离线中文 OCR 兜底）
    - `{"op": "wait_text", "text": "确认", "region": [l,t,r,b], "timeout": 3.0, "optional": false}`
    - `{"op": "click", "loc": [x, y], "button": "left", "clicks": 1, "wait_after": 0.04}`
    - `{"op": "drag", "from_loc": [x1, y1], "loc": [x2, y2], "duration": 0.08}`
    - `{"op": "paste", "loc": [x, y], "text": "中文内容", "clear": false, "press_enter": false}`（自绘输入控件首选，自动恢复原剪贴板）
    - `{"op": "type", "loc": [x, y], "text": "...", "clear": false, "press_enter": false}`
    - `{"op": "shortcut", "shortcut": "ctrl+f"}`
    - `{"op": "scroll", "loc": [x, y], "direction": "down", "wheel_times": 3}`
    - `{"op": "wait", "duration": 0.2}`
  - **UIA 原生直调（1ms Pattern 优先，失败自动回落 click_text/paste）**：
    - `{"op": "invoke_text", "text": "系统", "fallback_click": true}`
    - `{"op": "expand_text", "text": "更多选项", "state": "expand", "fallback_click": true}`（支持 `"expand"`/`"collapse"`）
    - `{"op": "set_value", "index": 5, "value": "蓝牙", "press_enter": true}`（也支持 `"target"`/`"name"`/`"text"` 或 `"loc"` 定位）
  - **有界轻量控制流（最大嵌套深度 2，循环上限 20，全程受 Esc 急停）**：
    - `{"op": "if_text", "text": "允许", "then": [{"op": "click_text", "text": "允许"}], "else": []}`
    - `{"op": "while_not_text", "text": "关于", "steps": [{"op": "scroll", "direction": "down", "wheel_times": 5}], "max_iters": 8}`
- `expect_window`: 允许的标题子串，支持 `"微信|Weixin"` 或 `["微信", "Weixin"]`，失焦立即中止防误点（未传时默认继承 `window`）。
- `screenshot_after: true`（配合 `window` 或 `region`）：**默认自适应压到 ≤ 9.2KB JPEG**（若原 PNG 更小则直返无损 PNG），宿主直接内联显示图片，**不需要再调 `read_file`！**
  - 按返回文本 `Origin=(ox,oy)` 和 `Scale=s` 换算坐标：`屏幕坐标 = 图片像素 * s + Origin`。
  - 只有极小文字实在看不清时，才传 `inline_max_bytes: 0` 或 `image_format: "png"`。

## 4. 安全急停（Esc）与隐私
- 用户在执行过程中按下物理 **`Esc`** 会立即中止操作并返回 **`[ESC_ABORT]`**。**一旦看到 `[ESC_ABORT]`，必须立刻停手并向用户汇报，严禁自动重试或继续操作屏幕。**
- 涉及发消息、删除、提交等操作，必须先核对目标窗口/收件人标题正确；结束后清理含隐私内容的临时截图文件（如使用了 `save_path`）。
