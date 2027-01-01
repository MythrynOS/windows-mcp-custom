"""物理输入层：ydotool（Wayland 下唯一可靠的本机输入注入通道）+ uinput 滚轮。

坐标换算：本机 2x 缩放，ydotool 传参 = 逻辑坐标 × INPUT_SCALE（默认 0.5）——
这是 AGENTS.md 记录的硬事实，做成可配置而不是每次重试。

v1.5.0 精确点击（对齐上游 1.5.0 transient_click）：
- 分步真实光标轨迹（5 步，产生连续 mousemove 事件，菜单/Qt/自绘控件才认命中）
- 到达后悬停 dwell → 按下保持 hold → 松开 → 收尾停留（替代 ydotool 单次 click 0xC0 瞬发）
- 拖拽修正：旧实现把 0xC0（left down+up 完整点击）误当按住，实际从未拖动；
  现在 down=0x40/up=0x80，分步移动真实拖动。
"""

import os
import subprocess
import time

from .config import (
    CLICK_DWELL_MS,
    CLICK_HOLD_MS,
    CLICK_SETTLE_MS,
    CLICK_STEP_GAP_MS,
    CLICK_TRAJECTORY_STEPS,
    INPUT_SCALE,
    YDOTOOL_SOCKET,
)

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
    "ctrl": "29", "control": "29", "alt": "56", "option": "56",
    "shift": "42", "win": "125", "super": "125", "meta": "125", "cmd": "125",
    "altgr": "100",
    # Return 别名（v1.4.6 回归发现 "Return" 被静默透传为零按键）
    "return": "28",
    # 功能键/编辑键（快捷键对齐）
    "insert": "110", "capslock": "58", "numlock": "69", "scrolllock": "70",
    "print": "99", "sysrq": "99", "pause": "119", "menu": "127",
    "f1": "59", "f2": "60", "f3": "61", "f4": "62", "f5": "63", "f6": "64",
    "f7": "65", "f8": "66", "f9": "67", "f10": "68", "f11": "87", "f12": "88",
    **KEY_QWERTY_LETTERS,
    # 数字键 KEY_1(2)..KEY_0(11)
    **{d: str(2 + i) for i, d in enumerate("123456789")}, "0": "11",
    # 常用符号键
    "minus": "12", "equal": "13",
    "semicolon": "39", "apostrophe": "40", "grave": "41",
    "backslash": "43", "comma": "51", "period": "52", "slash": "53",
    "bracketleft": "26", "bracketright": "27",
}

_BUTTONS = {
    "left": (0x40, 0x80),
    "right": (0x41, 0x81),
    "middle": (0x42, 0x82),
}


def _keycode(name: str) -> str:
    """键名解析：查 KEYMAP；纯数字按裸 uinput 键码透传；其余一律抛错。"""
    code = KEYMAP.get(name)
    if code is not None:
        return code
    if name.isdigit():
        return name  # 裸键码（如 "29"=Ctrl）仍允许，键码合法性由 ydotool 校验
    raise ValueError(
        f"未知键名: {name!r}（可用键名: {', '.join(sorted(KEYMAP))}，"
        f"或 0-767 的裸 uinput 键码）"
    )


def _start_ydotoold() -> bool:
    """ydotoold 静默死亡时尝试拉起已启用的用户级单元（自愈，不触碰其他服务）。"""
    try:
        subprocess.run(["systemctl", "--user", "start", "ydotoold"],
                       capture_output=True, timeout=5)
        time.sleep(0.4)
        return os.path.exists(YDOTOOL_SOCKET)
    except Exception:
        return False


def _run(args: list[str], timeout: float = 8.0) -> None:
    env = dict(os.environ, YDOTOOL_SOCKET=YDOTOOL_SOCKET)
    r = subprocess.run(["ydotool", *args], capture_output=True, text=True, timeout=timeout, env=env)
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()[:200]
        low = err.lower()
        if "connection refused" in low or "no such file" in low or "connect" in low:
            if _start_ydotoold():
                r = subprocess.run(["ydotool", *args], capture_output=True, text=True,
                                   timeout=timeout, env=env)
                if r.returncode == 0:
                    return
                err = (r.stderr or r.stdout).strip()[:200]
        raise RuntimeError(f"ydotool {' '.join(args[:2])}… 失败: {err}")


def _scaled(x: int, y: int) -> tuple[int, int]:
    return round(x * INPUT_SCALE), round(y * INPUT_SCALE)


def _cursor_logical() -> tuple[int, int] | None:
    try:
        from . import dstate
        c = dstate.cursor()
        if "x" in c and "y" in c:
            return int(c["x"]), int(c["y"])
    except Exception:
        pass
    return None


def _move_abs_logical(x: int, y: int) -> None:
    sx, sy = _scaled(x, y)
    _run(["mousemove", "--absolute", "-a", "-x", str(sx), "-y", str(sy)])


def move(x: int, y: int) -> None:
    _move_abs_logical(x, y)


def move_trajectory(x: int, y: int, steps: int | None = None, gap_ms: int | None = None) -> None:
    """分步移动产生连续 mousemove 事件；瞬移+立即按下会被部分控件当合成点击丢弃。"""
    steps = max(1, CLICK_TRAJECTORY_STEPS if steps is None else int(steps))
    gap_ms = CLICK_STEP_GAP_MS if gap_ms is None else int(gap_ms)
    start = _cursor_logical()
    if not start or steps <= 1:
        _move_abs_logical(x, y)
        return
    sx0, sy0 = start
    for k in range(1, steps + 1):
        mx = sx0 + round((x - sx0) * k / steps)
        my = sy0 + round((y - sy0) * k / steps)
        _move_abs_logical(mx, my)
        if k < steps and gap_ms > 0:
            time.sleep(gap_ms / 1000.0)


def hover(x: int, y: int, duration_ms: int = 300) -> None:
    move_trajectory(x, y)
    if duration_ms > 0:
        time.sleep(min(5000, duration_ms) / 1000.0)


def click(x: int, y: int, button: str = "left", count: int = 1,
          dwell_ms: int | None = None, hold_ms: int | None = None,
          trajectory: bool = True) -> None:
    """精确点击：轨迹移动 → 悬停 → 按下保持 → 松开 → 收尾停留。"""
    if button not in _BUTTONS:
        raise ValueError(f"未知鼠标按键: {button!r}（可用: left/right/middle）")
    down, up = _BUTTONS[button]
    dwell = CLICK_DWELL_MS if dwell_ms is None else max(0, int(dwell_ms))
    hold = CLICK_HOLD_MS if hold_ms is None else max(0, int(hold_ms))
    if trajectory:
        move_trajectory(x, y)
    else:
        move(x, y)
    if dwell:
        time.sleep(dwell / 1000.0)
    for i in range(max(1, int(count))):
        _run(["click", hex(down)])
        if hold:
            time.sleep(hold / 1000.0)
        _run(["click", hex(up)])
        if i < max(1, int(count)) - 1:
            time.sleep(0.08)
    if CLICK_SETTLE_MS > 0:
        time.sleep(CLICK_SETTLE_MS / 1000.0)


def drag(from_x: int, from_y: int, to_x: int, to_y: int, button: str = "left",
         duration_ms: int = 250, steps: int = 8) -> None:
    """真实拖拽：移动到起点 → 悬停 → 按下 → 分步移动 → 松开。"""
    if button not in _BUTTONS:
        raise ValueError(f"未知鼠标按键: {button!r}（可用: left/right/middle）")
    down, up = _BUTTONS[button]
    steps = max(2, int(steps))
    move_trajectory(from_x, from_y)
    time.sleep(max(0.04, CLICK_DWELL_MS / 1000.0))
    _run(["click", hex(down)])
    time.sleep(0.06)
    gap = max(0.01, (max(80, int(duration_ms)) / 1000.0) / steps)
    for i in range(1, steps + 1):
        mx = from_x + round((to_x - from_x) * i / steps)
        my = from_y + round((to_y - from_y) * i / steps)
        _move_abs_logical(mx, my)
        time.sleep(gap)
    time.sleep(0.06)
    _run(["click", hex(up)])
    if CLICK_SETTLE_MS > 0:
        time.sleep(CLICK_SETTLE_MS / 1000.0)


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
    wenv = wayland_env()
    subprocess.Popen(
        ["wl-copy", text],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, env=wenv, start_new_session=True,
    )
    # 轮询确认剪贴板已真正持有文本再发 Ctrl+V（固定 0.3s 在 Chrome/Electron 忙时偶发丢粘贴）
    confirmed = False
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        try:
            r = subprocess.run(["wl-paste", "--no-newline"], capture_output=True,
                               text=True, timeout=0.35, env=wenv)
            if r.returncode == 0 and r.stdout == text:
                confirmed = True
                break
        except Exception:
            pass
        time.sleep(0.05)
    if not confirmed:
        time.sleep(0.15)
    seq = PASTE_MODIFIERS.get(modifier)
    if seq is None:
        raise ValueError(f"未知 modifier: {modifier!r}（可用: {', '.join(PASTE_MODIFIERS)}）")
    _send_chord(seq)


def _send_chord(seq: list[str], gap_ms: int = 40) -> None:
    """一次 ydotool 调用发送整组组合键，事件间用 --key-delay 留间隔。

    v1.5.2 修复：旧实现把每个事件拆成独立 ydotool 子进程（进程间 40ms），
    不但慢，而且任一次调用失败/被中断会把修饰键（Ctrl/Shift）留在按下状态，
    后续按键会串成别的组合键；整组交给 ydotoold 一次处理，键序与释放都原子化。
    """
    if not seq:
        return
    if len(seq) == 1:
        _run(["key", seq[0]])
        return
    _run(["key", "--key-delay", str(max(0, int(gap_ms))), *seq])


_ELECTRON_LIKE = (
    "capy", "deepseek-ai-dsh-desktop", "google-chrome", "chromium", "chrome",
    "electron", "qq", "chatgpt", "code",
)


def _active_prefers_paste() -> bool:
    """Electron/Chromium 输入框 ydotool type 会丢字/串字，自动改走剪贴板粘贴。"""
    try:
        from . import dstate
        aw = dstate.active_window() or {}
        cls = (aw.get("class") or "").lower()
        return any(k in cls for k in _ELECTRON_LIKE)
    except Exception:
        return False


def type_text(text: str, delay_ms: int = 12, method: str = "auto",
              modifier: str = "ctrl") -> None:
    """文本输入：method='auto'（默认，Electron/Chromium 自动走 paste，其余 ydotool type）
    / 'type' 强制 ydotool type / 'paste' 强制剪贴板粘贴。

    实测：Electron/DSH/Capy 内置浏览器输入框 ydotool type 会丢字符/串字符，
    paste()（wl-copy + ctrl+v）可完整贴入；普通终端/GTK 输入用 type 更自然。
    """
    if method == "paste" or (method in ("auto", "", None) and _active_prefers_paste()):
        paste(text, modifier)
        return
    _run(["type", "--key-delay", str(delay_ms), "--", text], timeout=max(8.0, len(text) * 0.05 + 5))


_SHIFTED_KEYS = {
    "plus": ("shift", "equal"), "underscore": ("shift", "minus"),
    "colon": ("shift", "semicolon"), "question": ("shift", "slash"),
    "exclam": ("shift", "1"), "at": ("shift", "2"), "hash": ("shift", "3"),
    "dollar": ("shift", "4"), "percent": ("shift", "5"), "caret": ("shift", "6"),
    "ampersand": ("shift", "7"), "asterisk": ("shift", "8"),
    "parenleft": ("shift", "9"), "parenright": ("shift", "0"),
    "less": ("shift", "comma"), "greater": ("shift", "period"),
    "bar": ("shift", "backslash"), "quotedbl": ("shift", "apostrophe"),
}


def _key_sequence(name: str) -> list[str]:
    """键名 → ydotool key 事件序列（纯函数，供 key() 与自测复用）。"""
    raw = (name or "").strip().lower()
    if raw.endswith("++"):
        raw = raw[:-2] + "+plus"
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if not parts:
        return []
    expanded: list[str] = []
    for p in parts:
        if p in _SHIFTED_KEYS:
            expanded.extend(_SHIFTED_KEYS[p])
        else:
            expanded.append(p)
    # 去重但保持顺序（如 ctrl+plus 展开成 ctrl+shift+equal，重复 shift 只按一次）
    seen: set[str] = set()
    parts = [p for p in expanded if not (p in seen or seen.add(p))]
    codes = [_keycode(p) for p in parts]
    seq = [f"{c}:1" for c in codes[:-1]]
    seq += [f"{codes[-1]}:1", f"{codes[-1]}:0"]
    # 修饰键逆序松开（Ctrl+Shift+K：先松 Shift 再松 Ctrl），与 paste 序列一致
    seq += [f"{c}:0" for c in reversed(codes[:-1])]
    return seq


def key(name: str) -> None:
    """单个按键，如 'esc' / 'enter' / 'ctrl+s' / 'ctrl+shift+plus'（组合键按住-点击-松开）。"""
    seq = _key_sequence(name)
    if not seq:
        return
    if len(seq) == 2:
        _run(["key", *seq])  # 单键 down/up 零间隔是标准形态，实测正常
    else:
        _send_chord(seq)  # 多键组合整组原子发送（v1.5.2）


def socket_ok() -> bool:
    return os.path.exists(YDOTOOL_SOCKET)
