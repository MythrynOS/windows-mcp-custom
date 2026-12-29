"""物理输入层：ydotool（Wayland 下唯一可靠的本机输入注入通道）。

坐标换算：本机 2x 缩放，ydotool 传参 = 逻辑坐标 × INPUT_SCALE（默认 0.5）——
这是 AGENTS.md 记录的硬事实，做成可配置而不是每次重试。
"""

import os
import subprocess
import time

from .config import INPUT_SCALE, YDOTOOL_SOCKET

# 常用键名 → ydotool key keycode（Linux uinput 键码）
# 字母键：内核键码按 QWERTY 物理布局排列，不是字母序！
# 必须查表，逐键对照 /usr/include/linux/input-event-codes.h（v1.4.6 曾误用 30+i 字母序
# 导致 26 字母错 25 个，如 z→55=KEY_KPASTERISK，已修正）。
KEY_QWERTY_LETTERS = {
    "q": "16", "w": "17", "e": "18", "r": "19", "t": "20",
    "y": "21", "u": "22", "i": "23", "o": "24", "p": "25",
    "a": "30", "s": "31", "d": "32", "f": "33", "g": "34",
    "h": "35", "j": "36", "k": "37", "l": "38",
    "z": "44", "x": "45", "c": "46", "v": "47", "b": "48",
    "n": "49", "m": "50",
}
KEYMAP = {
    "esc": "1", "escape": "1", "enter": "28", "tab": "15", "space": "57",
    "backspace": "14", "delete": "111", "up": "103", "down": "108",
    "left": "105", "right": "106", "home": "102", "end": "107",
    "pagedown": "109", "pageup": "104",
    "ctrl": "29", "alt": "56", "shift": "42", "win": "125",
    # Return 别名（v1.4.6 回归发现 "Return" 被静默透传为零按键）
    "return": "28",
    **KEY_QWERTY_LETTERS,
    # 数字键 KEY_1(2)..KEY_0(11)
    **{d: str(2 + i) for i, d in enumerate("123456789")}, "0": "11",
    # 常用符号键
    "minus": "12", "equal": "13",
    "semicolon": "39", "apostrophe": "40", "grave": "41",
    "backslash": "43", "comma": "51", "period": "52", "slash": "53",
    "bracketleft": "26", "bracketright": "27",
}


def _keycode(name: str) -> str:
    """键名解析：查 KEYMAP；纯数字按裸 uinput 键码透传；其余一律抛错。
    v1.4.6 之前 KEYMAP.get(name, name) 会把未知键名静默透传给 ydotool，
    ydotool rc=0 误报 ok 实际零按键（真机回归实证的防呆缺口）。"""
    code = KEYMAP.get(name)
    if code is not None:
        return code
    if name.isdigit():
        return name  # 裸键码（如 "29"=Ctrl）仍允许，键码合法性由 ydotool 校验
    raise ValueError(
        f"未知键名: {name!r}（可用键名: {', '.join(sorted(KEYMAP))}，"
        f"或 0-767 的裸 uinput 键码）"
    )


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


PASTE_MODIFIERS = {
    "ctrl": ["29:1", "47:1", "47:0", "29:0"],                                  # ctrl+v
    "ctrl_shift": ["29:1", "42:1", "47:1", "47:0", "42:0", "29:0"],            # ctrl+shift+v
}


def paste(text: str, modifier: str = "ctrl") -> None:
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
    seq = PASTE_MODIFIERS.get(modifier)
    if seq is None:
        raise ValueError(f"未知 modifier: {modifier!r}（可用: {', '.join(PASTE_MODIFIERS)}）")
    _send_chord(seq)


def _send_chord(seq: list[str], gap_ms: int = 40) -> None:
    """逐事件发送组合键序列，事件间留小间隔。

    v1.4.7 真机定位：ydotool 一次传入全部事件时零间隔连发，
    foot（很可能还有其它 Wayland 合成器/应用）无法把这么快的合成事件
    识别成组合键——wl-copy 已就位但 ctrl+shift+v 静默无效（实测两次）。
    事件间隔 ~40ms 后同一序列立即生效（实测 DELAY_CLIP_OK 贴入）。"""
    for i, step in enumerate(seq):
        _run(["key", step])
        if i < len(seq) - 1:
            time.sleep(gap_ms / 1000.0)


def type_text(text: str, delay_ms: int = 12) -> None:
    """ydotool type。注意：Electron/DSH 内置浏览器输入框实测会丢字符/串字符
    （2026-12-29 地址栏输入 `http://...` 变成 `15http://.../job-revi`），
    这类目标请改用 paste()（wl-copy + ctrl+v，实测完整贴入）。"""
    _run(["type", "--delay", str(delay_ms), "--", text], timeout=max(8.0, len(text) * 0.05 + 5))


def key(name: str) -> None:
    """单个按键，如 'esc' / 'enter' / 'ctrl+s'（组合键按住-点击-松开）。"""
    parts = [p.strip().lower() for p in name.split("+") if p.strip()]
    if not parts:
        return
    codes = [_keycode(p) for p in parts]
    seq = [f"{c}:1" for c in codes[:-1]]
    seq += [f"{codes[-1]}:1", f"{codes[-1]}:0"]
    seq += [f"{c}:0" for c in codes[:-1]]
    if len(codes) == 1:
        _run(["key", *seq])  # 单键 down/up 零间隔是标准形态，实测正常
    else:
        _send_chord(seq)  # 多键组合逐事件发送（v1.4.7，同 paste 的根因）


def socket_ok() -> bool:
    return os.path.exists(YDOTOOL_SOCKET)
