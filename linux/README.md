# linux-desktop-mcp · Linux 版（Wayland/Hyprland）

Windows-MCP Custom（上游 `custom/`）的 Linux 移植：不搬 win32/UIA 层，搬它的
**Batch-First 架构 + OCR 文字定位**，物理输入与截图换成 Linux 原生通道。

## 架构映射（Windows → Linux）

| Windows 版 | 本版 |
| --- | --- |
| UIA a11y 树 / IA2 | AT-SPI（走 agent-desktop）+ Hyprland 窗口状态（hyprctl） |
| SendInput 物理输入 | **ydotool**（uinput；坐标缩放服务端处理，默认 ÷2 适配 2x 缩放屏） |
| dxcam 截屏 | **grim**（Wayland 原生） |
| Windows 系统 OCR | **tesseract**（chi_sim+eng，TSV 行级定位，模糊匹配） |
| Batch 工具面 | 同构：一次调用串多动作 + 增量状态回传（`batch.py`） |
| Esc 急停 | `batch` 支持 `key: esc`；后续加 watchdog |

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
- [ ] click/type/key 真实任务验证（与 move 同链路，待首个真实操作闭环）
- [ ] 视觉小脑移植（visual_click，OpenAI 兼容接口，对齐上游 1.4.x）
- [ ] Esc 急停 watchdog

## Credits

架构与工具面设计来自 [MythrynOS/windows-mcp-custom](https://github.com/MythrynOS/windows-mcp-custom)
（基于 CursorTouch/Windows-MCP，MIT）。本目录遵循同仓 MIT 许可。
