# linux-desktop-mcp · Linux 版（Wayland/Hyprland）

Windows-MCP Custom（上游 `custom/`）的 Linux 移植：不搬 win32/UIA 层，搬它的
**Batch-First 架构 + OCR 文字定位**，物理输入与截图换成 Linux 原生通道。

## 架构映射（Windows → Linux）

| Windows 版 | 本版 |
| --- | --- |
| UIA a11y 树 / IA2 | AT-SPI（走 agent-desktop）+ Hyprland 窗口状态（hyprctl） |
| SendInput 物理输入 | **ydotool**（uinput；坐标缩放服务端处理，默认 ÷2 适配 2x 缩放屏） |
| dxcam 截屏 | **grim**（Wayland 原生，自动探测 Wayland 会话环境） |
| Windows 系统 OCR | **tesseract**（chi_sim+eng，TSV 词级行聚合，模糊匹配） |
| Batch 工具面 | 同构：一次调用串多动作 + 增量状态回传（`batch.py`） |
| **快视觉小脑 1.4.x** | **同构移植（`vision.py`）**：visual_click / visual_drag / visual_check |
| Esc 急停 | `batch` 支持 `key: esc`；watchdog 规划中 |

## 环境要求

- Linux + Hyprland（其他 Wayland 合成器只需给 grim/hyprctl 的对应实现）
- `ydotool` + 运行中的 `ydotoold`（socket 默认 `/run/user/$UID/.ydotool_socket`）
- `grim`、`tesseract`
- [uv](https://docs.astral.sh/uv/)

中文 OCR 数据已随仓库携带（`assets/tessdata/chi_sim.traineddata`，
来自 [tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast)，Apache-2.0）。

## 安装与自测

~~~bash
cd linux
uv sync
uv run python selftest.py   # 只读链路：socket/Hyprland/grim/OCR/定位回查
~~~

## 作为 MCP 服务器运行

~~~bash
uv run linux-desktop-mcp     # stdio transport
~~~

### 注册进 DSH

在活动 profile 的 `cordis.patch.yml` 加一条 mcp-client 行（热生效，无需重启）：

~~~yaml
- insert:
    - id: linux-desktop-bridge
      config:
        command: uv
        args:
          - --directory
          - /path/to/windows-mcp-custom/linux
          - run
          - linux-desktop-mcp
~~~

## 工具面（6 个，Batch-First）

| 工具 | 用途 |
| --- | --- |
| `batch` | 批量动作（click/click_text/move/type/key/scroll/wait_text/sleep/state）+ 增量状态回传 |
| `click_text` | OCR 定位屏幕文字并点击中心 —— 对治 a11y 读不到的自绘界面 |
| `wait_text` | 轮询 OCR 等待文字出现（动作生效验证） |
| `read_ocr` | 读屏幕文字（可指定区域 `x,y,w,h`） |
| `desktop_state` | 窗口清单 + 光标位置（精简回传，控 token 体量） |
| `screenshot` | 截屏返回路径 |

## 配置（环境变量，全部可选）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `LINUX_MCP_INPUT_SCALE` | `0.5` | ydotool 坐标 = 逻辑坐标 × scale（2x 缩放屏实测值） |
| `YDOTOOL_SOCKET` | `/run/user/$UID/.ydotool_socket` | |
| `LINUX_MCP_CACHE` | `~/.cache/linux-mcp` | 截图缓存（自动只留最近 12 张） |
| `LINUX_MCP_TESSDATA` | `linux/assets/tessdata` | |
| `LINUX_MCP_OCR_LANGS` | 自动（chi_sim+eng） | |
| `HYPRLAND_INSTANCE_SIGNATURE` | 自动探测 | |

## 状态

- [x] 0.1.0：只读链路真机自测通过（grim / OCR / 定位 / Hyprland 状态 / socket 探测）
- [x] 0.2.0：物理输入真机验证通过（mousemove 精确落点与往返 ±1px）；grim 自动探测 Wayland 会话环境（WAYLAND_DISPLAY / XDG_RUNTIME_DIR），不依赖宿主进程环境；已注册进 DSH（mcp-client 热生效）
- [x] 0.3.0：快视觉小脑移植（visual_click / visual_drag / visual_check / vision_status，对齐上游 1.4.1）；mock 端点全链路 PASS（grim 实拍→压缩→请求→三级容错解析→坐标换算 (500,500)→(960,540) 分毫不差）
- [ ] 真实识图模型闭环（等用户在 vision.toml 填入魔搭免费 token；见下方「快视觉小脑」）
- [ ] click/type/key 真实任务验证（与 move 同链路，待首个真实操作闭环）
- [ ] Esc 急停 watchdog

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
上游韧性细节全部保留：`found=false` 防误点约束、JSON 三级容错解析（代码块 / 尾逗号 /
无引号键名 / 正则兜底）、429/502 热备切换、`enable_thinking` 400 自动剥离、启动时自动
向全局 instructions 注入视觉优先策略。验证连通：调 `vision_status`（发 64x64 测试图）。

## Credits

架构与工具面设计来自 [MythrynOS/windows-mcp-custom](https://github.com/MythrynOS/windows-mcp-custom)
（基于 CursorTouch/Windows-MCP，MIT）。本目录遵循同仓 MIT 许可。
