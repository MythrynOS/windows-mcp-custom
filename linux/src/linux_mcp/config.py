"""环境配置：全部可用环境变量覆盖，零硬编码路径。"""

import os
from pathlib import Path

# ydotool 坐标缩放：本机实测 ydotool 传参 = 目标屏幕逻辑坐标 × SCALE（默认 0.5，即 2x 缩放屏）
INPUT_SCALE = float(os.environ.get("LINUX_MCP_INPUT_SCALE", "0.5"))
YDOTOOL_SOCKET = os.environ.get(
    "YDOTOOL_SOCKET", f"/run/user/{os.getuid()}/.ydotool_socket"
)

# 截图缓存目录 + 保留张数（自动清理，不留垃圾）
CACHE_DIR = Path(os.environ.get("LINUX_MCP_CACHE", Path.home() / ".cache/linux-mcp"))
CACHE_KEEP = int(os.environ.get("LINUX_MCP_CACHE_KEEP", "12"))

# tessdata：项目自带 chi_sim 优先，其次系统目录
PROJECT_TESSDATA = Path(__file__).resolve().parent.parent.parent / "assets" / "tessdata"
TESSDATA = Path(os.environ.get("LINUX_MCP_TESSDATA", PROJECT_TESSDATA))
OCR_LANGS = os.environ.get("LINUX_MCP_OCR_LANGS", "")  # 空则自动检测

# Hyprland socket 签名（留空自动探测）
HYPRLAND_SIG = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
XDG_RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")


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
