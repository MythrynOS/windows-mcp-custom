---
name: windows-desktop-fast
description: >-
  当需要通过 windows-mcp 操作 Windows 原生桌面软件时按需激活：直接在当前对话使用
  Batch 批量动作、click_text/wait_text 离线文字定位、Esc 急停、自适应 <=9.2KB
  内联 JPEG 截图（免额外 read_file）、expect_window 多别名与 paste 防吞字。
---

# Windows 桌面极速操作规范

## 1. 通道优先级
1. **能用终端 / 文件 / API 完成的**，绝不走 GUI。
2. **网页操作**优先使用内置 Browser 工具，不要截屏点浏览器。
3. **原生桌面软件**才使用 `windows-mcp`，且**直接在当前主对话执行，不要派发子代理**。

## 2. Batch 速查（无需先读多个 schema）
直接调用 `windows-mcp` 的 `Batch`，把确定连贯的步骤合并进 1 次调用：
- `steps`: 数组，每项含 `op`（或别名 `action`）：
  - `{"op": "switch", "name": "微信"}`（自动轮询切前台）
  - `{"op": "click_text", "text": "发送", "mode": "auto", "button": "left", "region": [l,t,r,b], "timeout": 2.0, "optional": false, "index": 0, "dx": 0, "dy": 0}`（**优先用它点按钮/菜单/弹窗**，走 UIA 优先 + Windows 离线中文 OCR 兜底，免看图猜坐标）
  - `{"op": "wait_text", "text": "确认", "region": [l,t,r,b], "timeout": 3.0, "optional": false}`（等文字出现立即继续，不再死等）
  - `{"op": "click", "loc": [x, y], "button": "left", "clicks": 1, "wait_after": 0.04}`
  - `{"op": "drag", "from_loc": [x1, y1], "loc": [x2, y2], "duration": 0.08}`
  - `{"op": "paste", "loc": [x, y], "text": "中文内容", "clear": false, "press_enter": false}`（**微信等自绘输入控件首选**，自动恢复原剪贴板）
  - `{"op": "type", "loc": [x, y], "text": "...", "clear": false, "press_enter": false}`
  - `{"op": "shortcut", "shortcut": "ctrl+f"}`
  - `{"op": "scroll", "loc": [x, y], "direction": "down", "wheel_times": 3}`
  - `{"op": "wait", "duration": 0.2}`
- `expect_window`: 允许的标题子串，支持 `"微信|Weixin"` 或 `["微信", "Weixin"]`，失焦立即中止防误点。
- `screenshot_after: true` + `region: [l, t, r, b]`：**默认自适应压到 ≤ 9.2KB JPEG**（若原 PNG 更小则直返无损 PNG），宿主直接内联显示图片，**不需要再调 `read_file`！**
  - 按返回文本 `Origin=(ox,oy)` 和 `Scale=s` 换算坐标：`屏幕坐标 = 图片像素 * s + Origin`。
  - 只有极小文字实在看不清时，才传 `inline_max_bytes: 0` 或 `image_format: "png"`。

## 3. 安全急停（Esc）与隐私
- 用户在执行过程中按下物理 **`Esc`** 会立即中止操作并返回 **`[ESC_ABORT]`**。**一旦看到 `[ESC_ABORT]`，必须立刻停手并向用户汇报，严禁自动重试或继续操作屏幕。**
- 涉及发消息、删除、提交等操作，必须先核对目标窗口/收件人标题正确；结束后清理含隐私内容的临时截图文件（如使用了 `save_path`）。
