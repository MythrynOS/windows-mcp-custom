"""物理输入层：ydotool（Wayland 下唯一可靠的本机输入注入通道）。

坐标换算：本机 2x 缩放，ydotool 传参 = 逻辑坐标 × INPUT_SCALE（默认 0.5）——
这是 AGENTS.md 记录的硬事实，做成可配置而不是每次重试。
"""

import os
import subprocess
import time

from .config import INPUT_SCALE, YDOTOOL_SOCKET

# 常用键名 → ydotool key keycode（Linux uinput 键码）
KEYMAP = {
    "esc": "1", "enter": "28", "tab": "15", "space": "57",
    "backspace": "14", "delete": "111", "up": "103", "down": "108",
    "left": "105", "right": "106", "home": "102", "end": "107",
    "pagedown": "109", "pageup": "104",
    "ctrl": "29", "alt": "56", "shift": "42", "win": "125",
}


def _run(args: list[str], timeout: float = 8.0) -> None:
    env = dict(os.environ, YDOTOOL_SOCKET=YDOTOOL_SOCKET)
    r = subprocess.run(["ydotool", *args], capture_output=True, text=True, timeout=timeout, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"ydotool {' '.join(args[:2])}… 失败: {(r.stderr or r.stdout).strip()[:200]}")


def _scaled(x: int, y: int) -> tuple[int, int]:
    return round(x * INPUT_SCALE), round(y * INPUT_SCALE)


def move(x: int, y: int) -> None:
    sx, sy = _scaled(x, y)
    _run(["mousemove", "--absolute", "-a", "-x", str(sx), "-y", str(sy)])


def click(x: int, y: int, button: str = "left", count: int = 1) -> None:
    move(x, y)
    code = {"left": "0xC0", "right": "0xC1", "middle": "0xC2"}[button]
    for _ in range(max(1, count)):
        _run(["click", code])


def scroll(dy: int, dx: int = 0) -> None:
    """滚轮：ydotool 无滚轮命令（click 只支持按键 bit mask），
    必须走自建 uinput REL_WHEEL 设备（wheel.py）。"""
    from . import wheel
    wheel.scroll(dy=dy, dx=dx)


def paste(text: str) -> None:
    """粘贴注入：DSH/Electron 对 ydotool type 静默无效（实测），
    走系统剪贴板 wl-copy + ctrl+v。wl-copy 需要 Wayland 环境。
    ★ wl-copy 会 fork 驻留（作为剪贴板 owner），父进程必须 fire-and-forget：
    用 subprocess.run 会因驻留子进程继承 pipe 而卡到超时（实测踩过）。"""
    import subprocess
    from .screen import wayland_env
    subprocess.Popen(
        ["wl-copy", text],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, env=wayland_env(), start_new_session=True,
    )
    time.sleep(0.3)  # 给 wl-copy 注册剪贴板 owner 的时间
    _run(["key", "29:1", "47:1", "47:0", "29:0"])  # ctrl+v


def type_text(text: str, delay_ms: int = 12) -> None:
    _run(["type", "--delay", str(delay_ms), "--", text], timeout=max(8.0, len(text) * 0.05 + 5))


def key(name: str) -> None:
    """单个按键，如 'esc' / 'enter' / 'ctrl+s'（组合键按住-点击-松开）。"""
    parts = [p.strip().lower() for p in name.split("+") if p.strip()]
    if not parts:
        return
    seq: list[str] = []
    for p in parts[:-1]:
        seq.append(f"{KEYMAP.get(p, p)}:1")
    last = parts[-1]
    seq += [f"{KEYMAP.get(last, last)}:1", f"{KEYMAP.get(last, last)}:0"]
    for p in parts[:-1]:
        seq.append(f"{KEYMAP.get(p, p)}:0")
    _run(["key", *seq])


def socket_ok() -> bool:
    return os.path.exists(YDOTOOL_SOCKET)
