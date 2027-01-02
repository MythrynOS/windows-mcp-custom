"""环境配置：全部可用环境变量覆盖，零硬编码路径。"""

import os
from pathlib import Path


def _uid() -> int:
    return os.getuid()


def _runtime_dir() -> str:
    cand = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{_uid()}"
    if os.path.isdir(cand):
        return cand
    fallback = f"/run/user/{_uid()}"
    return fallback if os.path.isdir(fallback) else cand


# 旧版 ydotool 坐标缩放（保留兼容；v1.5.5 起输入走 Wayland 虚拟指针，直接使用逻辑坐标）
INPUT_SCALE = float(os.environ.get("LINUX_MCP_INPUT_SCALE", "0.5"))
YDOTOOL_SOCKET = os.environ.get(
    "YDOTOOL_SOCKET", f"/run/user/{_uid()}/.ydotool_socket"
)

# Wayland 虚拟指针 helper（native/vptr 编译产物；不创建 /dev/uinput 设备）
VPTR_BIN = os.environ.get(
    "LINUX_MCP_VPTR", str(Path(__file__).resolve().parent / "bin" / "vptr")
)

# 截图缓存目录 + 保留张数（自动清理，不留垃圾）
CACHE_DIR = Path(os.environ.get("LINUX_MCP_CACHE", Path.home() / ".cache/linux-mcp"))
CACHE_KEEP = int(os.environ.get("LINUX_MCP_CACHE_KEEP", "12"))

# tessdata：项目自带 chi_sim 优先，其次系统目录
PROJECT_TESSDATA = Path(__file__).resolve().parent.parent.parent / "assets" / "tessdata"
TESSDATA = Path(os.environ.get("LINUX_MCP_TESSDATA", PROJECT_TESSDATA))
OCR_LANGS = os.environ.get("LINUX_MCP_OCR_LANGS", "")  # 空则自动检测

# Hyprland socket 签名：环境变量可能来自重启前的旧会话（实测 DSH 进程继承旧签名导致
# hyprctl 全部连不上）；dstate 每次调用会校验环境变量对应 socket 是否存在，失效时自动
# 发现 /run/user/$UID/hypr/ 下当前存活的实例。这里保留配置项兼容旧代码。
HYPRLAND_SIG = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
XDG_RUNTIME_DIR = _runtime_dir()

# Batch 步间稳态节奏（v1.5.0）：上游 Windows 默认 120ms；Linux 之前声明「已内置步间节奏」
# 但实际零间隔，DSH 实测 ctrl+l 后立刻 type 会丢字/打偏，这里补上真实节拍。
STEP_DELAY_MS = int(os.environ.get("LINUX_MCP_STEP_DELAY_MS", "120"))

# 精确点击：真实轨迹 + 悬停 + 按下保持 + 松开停留（上游 1.5.0 transient_click 同构）
CLICK_TRAJECTORY_STEPS = int(os.environ.get("LINUX_MCP_CLICK_TRAJECTORY_STEPS", "5"))
CLICK_STEP_GAP_MS = int(os.environ.get("LINUX_MCP_CLICK_STEP_GAP_MS", "8"))
CLICK_DWELL_MS = int(os.environ.get("LINUX_MCP_CLICK_DWELL_MS", "40"))
CLICK_HOLD_MS = int(os.environ.get("LINUX_MCP_CLICK_HOLD_MS", "60"))
CLICK_SETTLE_MS = int(os.environ.get("LINUX_MCP_CLICK_SETTLE_MS", "60"))

# 模板匹配（只存进程内存，不落盘；对齐上游 1.5.0）
TEMPLATE_MAX = int(os.environ.get("LINUX_MCP_TEMPLATE_MAX", "8"))
TEMPLATE_TTL = float(os.environ.get("LINUX_MCP_TEMPLATE_TTL", "600"))

# 协作模式（v1.5.6）：用户优先。检测到物理键鼠活动时停止 AI 输入并让出控制权，
# 不和用户抢光标/焦点/输入框。设置 LINUX_MCP_COOPERATIVE=0 可关闭。
COOPERATIVE = os.environ.get("LINUX_MCP_COOPERATIVE", "1").strip().lower() not in (
    "0", "false", "off", "no", "disabled")
USER_IDLE_MS = int(os.environ.get("LINUX_MCP_USER_IDLE_MS", "350"))
# 接管 latch（v1.5.8）：用户一旦有物理键鼠活动，AI 需等待用户连续安静
# USER_RESUME_MS 后才恢复操作（默认 1200ms），避免用户短暂停顿时 AI 立刻抢回焦点。
USER_RESUME_MS = max(0, int(os.environ.get("LINUX_MCP_USER_RESUME_MS", "1200")))

# OCR 预热（v1.5.8）：服务启动时后台加载 PIL/tesserocr 模型并做一次极小识别，
# 避免首次 read_ocr 冷启动 1-2.5s；LINUX_MCP_OCR_PREWARM=0 可关闭。
OCR_PREWARM = os.environ.get("LINUX_MCP_OCR_PREWARM", "1").strip().lower() not in (
    "0", "false", "off", "no", "disabled")


def ensure_cache() -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    # 只保留最近 CACHE_KEEP 张，防垃圾堆积
    shots = sorted(CACHE_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime)
    for old in shots[:-CACHE_KEEP] if len(shots) > CACHE_KEEP else []:
        try:
            old.unlink()
        except OSError:
            pass
    return CACHE_DIR
