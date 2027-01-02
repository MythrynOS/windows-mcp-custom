"""物理输入层：当前 Wayland 会话内的虚拟指针/虚拟键盘（v1.5.5）。

v1.5.5 根因修复：旧版走 ydotool/uinput 全局虚拟设备，本机多用户 Hyprland 并存时，
其他用户的合成器可在设备热插拔/ACL 生效前抢开同一 /dev/input/event* 句柄，
导致本会话的点击/按键串到其他账户桌面（2027-01-02 已实证）。
现在：
- 鼠标移动/按键/拖拽/滚轮 → zwlr_virtual_pointer_manager_v1（native/vptr helper）
- 键盘/文本 → wtype（zwp_virtual_keyboard_manager_v1）
两者都只绑定当前用户的 WAYLAND_DISPLAY（arlune_insersea 的 wayland-1），
事件不会离开当前 compositor，也不再创建 /dev/uinput 设备。

坐标换算：Wayland 虚拟指针使用当前 compositor 的逻辑坐标（本机 1920×1080，scale=1），
不再使用 ydotool 的 0.5 缩放。

v1.5.0 精确点击（对齐上游 1.5.0 transient_click）：
- 分步真实光标轨迹（5 步，产生连续 mousemove 事件，菜单/Qt/自绘控件才认命中）
- 到达后悬停 dwell → 按下保持 hold → 松开 → 收尾停留
- 拖拽：down → 分步移动 → up。
"""

import os
import shutil
import subprocess
import time

from .config import (
    CLICK_DWELL_MS,
    CLICK_HOLD_MS,
    CLICK_SETTLE_MS,
    CLICK_STEP_GAP_MS,
    CLICK_TRAJECTORY_STEPS,
    VPTR_BIN,
)

# 常用键名 → uinput 键码（保留给 _key_sequence 纯函数与自测；实际发送走 wtype keysym）
# 字母键：内核键码按 QWERTY 物理布局排列，不是字母序。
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
    # Return 别名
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
    "left": "0x110",
    "right": "0x111",
    "middle": "0x112",
}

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

# wtype -M 接受的修饰名 → 单独按键时使用的 keysym
_WTYPE_MODIFIERS = {
    "ctrl": ("ctrl", "Control_L"), "control": ("ctrl", "Control_L"),
    "alt": ("alt", "Alt_L"), "option": ("alt", "Alt_L"),
    "shift": ("shift", "Shift_L"),
    "win": ("win", "Super_L"), "super": ("win", "Super_L"),
    "meta": ("win", "Super_L"), "cmd": ("win", "Super_L"),
    "altgr": ("altgr", "ISO_Level3_Shift"),
}

# 键名 → XKB keysym（wtype -k 使用）
_KEYSYM = {
    **{c: c for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
    "esc": "Escape", "escape": "Escape",
    "enter": "Return", "return": "Return",
    "tab": "Tab", "space": "space", "backspace": "BackSpace", "delete": "Delete",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "home": "Home", "end": "End", "pagedown": "Page_Down", "pageup": "Page_Up",
    "insert": "Insert", "capslock": "Caps_Lock", "numlock": "Num_Lock",
    "scrolllock": "Scroll_Lock", "print": "Print", "sysrq": "Sys_Req",
    "pause": "Pause", "menu": "Menu",
    "f1": "F1", "f2": "F2", "f3": "F3", "f4": "F4", "f5": "F5", "f6": "F6",
    "f7": "F7", "f8": "F8", "f9": "F9", "f10": "F10", "f11": "F11", "f12": "F12",
    "minus": "minus", "equal": "equal",
    "semicolon": "semicolon", "apostrophe": "apostrophe", "grave": "grave",
    "backslash": "backslash", "comma": "comma", "period": "period", "slash": "slash",
    "bracketleft": "bracketleft", "bracketright": "bracketright",
    "ctrl": "Control_L", "control": "Control_L",
    "alt": "Alt_L", "option": "Alt_L", "shift": "Shift_L",
    "win": "Super_L", "super": "Super_L", "meta": "Super_L", "cmd": "Super_L",
    "altgr": "ISO_Level3_Shift",
}

_EVDEV_TO_KEYSYM: dict[str, str] = {}
for _n, _c in KEYMAP.items():
    if _n in _KEYSYM:
        _EVDEV_TO_KEYSYM.setdefault(_c, _KEYSYM[_n])


def _keycode(name: str) -> str:
    """键名解析：查 KEYMAP；纯数字按裸 uinput 键码透传；其余一律抛错。"""
    code = KEYMAP.get(name)
    if code is not None:
        return code
    if name.isdigit():
        return name
    raise ValueError(
        f"未知键名: {name!r}（可用键名: {', '.join(sorted(KEYMAP))}，"
        f"或 0-767 的裸 uinput 键码）"
    )


def _runtime_dir() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


def _wayland_display() -> str | None:
    """当前用户的 Wayland socket：环境变量有效则用，失效时自动发现 wayland-*。"""
    rt = _runtime_dir()
    env_disp = (os.environ.get("WAYLAND_DISPLAY") or "").strip()
    if env_disp:
        path = env_disp if os.path.isabs(env_disp) else os.path.join(rt, env_disp)
        if os.path.exists(path):
            return env_disp
    cands = []
    try:
        for name in os.listdir(rt):
            if not name.startswith("wayland-") or name.endswith(".lock"):
                continue
            path = os.path.join(rt, name)
            if os.path.exists(path):
                try:
                    cands.append((os.path.getmtime(path), name))
                except OSError:
                    cands.append((0, name))
    except OSError:
        pass
    if cands:
        cands.sort(reverse=True)
        return cands[0][1]
    return None


def _wayland_env() -> dict:
    disp = _wayland_display()
    if not disp:
        raise RuntimeError("未找到当前用户的 Wayland socket（WAYLAND_DISPLAY）")
    env = dict(os.environ)
    env["WAYLAND_DISPLAY"] = disp
    env["XDG_RUNTIME_DIR"] = _runtime_dir()
    return env


def _screen_extent() -> tuple[int, int, int, int]:
    """返回当前布局逻辑尺寸与原点：width, height, min_x, min_y。"""
    try:
        from . import dstate
        mons = dstate.monitors()
    except Exception:
        mons = []
    if not mons:
        return 1920, 1080, 0, 0
    min_x = min(int(m.get("x", 0)) for m in mons)
    min_y = min(int(m.get("y", 0)) for m in mons)
    max_x = max(int(m.get("x", 0)) + int(m.get("width", 0)) for m in mons)
    max_y = max(int(m.get("y", 0)) + int(m.get("height", 0)) for m in mons)
    return max(1, max_x - min_x), max(1, max_y - min_y), min_x, min_y


def _vptr(*args: str, timeout: float = 5.0) -> None:
    if not os.path.exists(VPTR_BIN):
        raise RuntimeError(f"Wayland 虚拟指针 helper 不存在: {VPTR_BIN}（运行 native/vptr/build.sh）")
    r = subprocess.run(
        [VPTR_BIN, *args],
        capture_output=True, text=True, timeout=timeout, env=_wayland_env(),
    )
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()[:200]
        raise RuntimeError(f"Wayland 虚拟指针 {args[0]} 失败: {err}")


def _wtype(args: list[str], timeout: float = 8.0) -> None:
    if not shutil.which("wtype"):
        raise RuntimeError("未安装 wtype（Wayland 虚拟键盘）")
    r = subprocess.run(
        ["wtype", *args],
        capture_output=True, text=True, timeout=timeout, env=_wayland_env(),
    )
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()[:200]
        raise RuntimeError(f"wtype {' '.join(args[:2])}… 失败: {err}")


def _guard_user() -> None:
    """协作模式：用户最近有物理键鼠操作时，AI 立即让出控制权。"""
    from . import user_activity
    if user_activity.watcher.should_yield():
        raise user_activity.UserActive(
            "[USER_INTERRUPTED] 检测到用户正在使用物理键鼠，已停止 AI 输入并让出控制权；"
            "不要重试/重放，先让用户操作，等用户空闲后再继续。")


def _move_abs_logical(x: int, y: int) -> None:
    w, h, min_x, min_y = _screen_extent()
    _vptr("abs", str(int(x - min_x)), str(int(y - min_y)), str(w), str(h))


def _cursor_logical() -> tuple[int, int] | None:
    try:
        from . import dstate
        c = dstate.cursor()
        if "x" in c and "y" in c:
            return int(c["x"]), int(c["y"])
    except Exception:
        pass
    return None


def move(x: int, y: int) -> None:
    _guard_user()
    _move_abs_logical(x, y)


def move_trajectory(x: int, y: int, steps: int | None = None, gap_ms: int | None = None) -> None:
    """分步移动产生连续 mousemove 事件；瞬移+立即按下会被部分控件当合成点击丢弃。"""
    _guard_user()
    steps = max(1, CLICK_TRAJECTORY_STEPS if steps is None else int(steps))
    gap_ms = CLICK_STEP_GAP_MS if gap_ms is None else int(gap_ms)
    start = _cursor_logical()
    if not start or steps <= 1:
        _move_abs_logical(x, y)
        return
    sx0, sy0 = start
    for k in range(1, steps + 1):
        _guard_user()
        mx = sx0 + round((x - sx0) * k / steps)
        my = sy0 + round((y - sy0) * k / steps)
        _move_abs_logical(mx, my)
        if k < steps and gap_ms > 0:
            time.sleep(gap_ms / 1000.0)


def hover(x: int, y: int, duration_ms: int = 300) -> None:
    _guard_user()
    move_trajectory(x, y)
    if duration_ms > 0:
        time.sleep(min(5000, duration_ms) / 1000.0)


def click(x: int, y: int, button: str = "left", count: int = 1,
          dwell_ms: int | None = None, hold_ms: int | None = None,
          trajectory: bool = True) -> None:
    """精确点击：轨迹移动 → 悬停 → 按下保持 → 松开 → 收尾停留。"""
    _guard_user()
    if button not in _BUTTONS:
        raise ValueError(f"未知鼠标按键: {button!r}（可用: left/right/middle）")
    btn = _BUTTONS[button]
    dwell = CLICK_DWELL_MS if dwell_ms is None else max(0, int(dwell_ms))
    hold = CLICK_HOLD_MS if hold_ms is None else max(0, int(hold_ms))
    if trajectory:
        move_trajectory(x, y)
    else:
        move(x, y)
    if dwell:
        time.sleep(dwell / 1000.0)
    _guard_user()
    for i in range(max(1, int(count))):
        _vptr("click", btn, str(hold))
        if i < max(1, int(count)) - 1:
            time.sleep(0.08)
    if CLICK_SETTLE_MS > 0:
        time.sleep(CLICK_SETTLE_MS / 1000.0)


def drag(from_x: int, from_y: int, to_x: int, to_y: int, button: str = "left",
         duration_ms: int = 250, steps: int = 8) -> None:
    """真实拖拽：移动到起点 → 悬停 → 按下 → 分步移动 → 松开。"""
    _guard_user()
    if button not in _BUTTONS:
        raise ValueError(f"未知鼠标按键: {button!r}（可用: left/right/middle）")
    btn = _BUTTONS[button]
    steps = max(2, int(steps))
    move_trajectory(from_x, from_y)
    time.sleep(max(0.04, CLICK_DWELL_MS / 1000.0))
    _guard_user()
    _vptr(
        "drag",
        str(int(to_x - from_x)), str(int(to_y - from_y)),
        str(steps), str(max(80, int(duration_ms))), btn,
    )
    if CLICK_SETTLE_MS > 0:
        time.sleep(CLICK_SETTLE_MS / 1000.0)


def scroll(dy: int, dx: int = 0) -> None:
    """滚轮：Wayland 虚拟指针 axis_discrete（dy>0 向下，dx>0 向右）。"""
    _guard_user()
    dy, dx = int(dy), int(dx)
    if dy == 0 and dx == 0:
        return
    _vptr("scroll", str(dy), str(dx))


PASTE_MODIFIERS = {
    "ctrl": ["-M", "ctrl", "-k", "v", "-m", "ctrl"],
    "ctrl_shift": ["-M", "ctrl", "-M", "shift", "-k", "v", "-m", "shift", "-m", "ctrl"],
    "shift_insert": ["-M", "shift", "-k", "Insert", "-m", "shift"],
}


def paste(text: str, modifier: str | None = None) -> None:
    """粘贴注入：系统剪贴板 wl-copy + Wayland 虚拟键盘粘贴。

    modifier=None/auto 时按活动窗口自动选择：终端 Ctrl+Shift+V（xterm/rxvt 类用
    Shift+Insert），其余 GUI 用 Ctrl+V。显式传 ctrl / ctrl_shift / shift_insert 可覆盖；
    在终端里显式传 ctrl 会直接报错，避免 Ctrl+V 进入 quoted-insert 静默污染输入。
    """
    _guard_user()
    modifier = _resolve_paste_modifier(modifier)
    args = PASTE_MODIFIERS.get(modifier)
    if args is None:
        raise ValueError(f"未知 modifier: {modifier!r}（可用: {', '.join(PASTE_MODIFIERS)}）")
    from . import clipboard
    from .x11socket import ensure_display_socket
    ensure_display_socket()
    res = clipboard.set_text(text)
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "wl-copy 写入剪贴板失败")
    if not res.get("confirmed"):
        time.sleep(0.15)
    _guard_user()
    _wtype(args)


def _parts(name: str) -> list[str]:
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
    seen: set[str] = set()
    return [p for p in expanded if not (p in seen or seen.add(p))]


def _key_sequence(name: str) -> list[str]:
    """键名 → uinput 键码事件序列（纯函数，保留供自测/兼容复用）。"""
    parts = _parts(name)
    if not parts:
        return []
    codes = [_keycode(p) for p in parts]
    seq = [f"{c}:1" for c in codes[:-1]]
    seq += [f"{codes[-1]}:1", f"{codes[-1]}:0"]
    seq += [f"{c}:0" for c in reversed(codes[:-1])]
    return seq


def _keysym(name: str) -> str:
    ks = _KEYSYM.get(name)
    if ks:
        return ks
    if name.isdigit():
        ks = _EVDEV_TO_KEYSYM.get(name)
        if ks:
            return ks
    raise ValueError(f"未知键名或裸键码: {name!r}")


def _wtype_args(name: str) -> list[str]:
    parts = _parts(name)
    if not parts:
        return []
    mods: list[str] = []
    mod_keysyms: list[str] = []
    keys: list[str] = []
    for p in parts:
        mod = _WTYPE_MODIFIERS.get(p)
        if mod:
            mods.append(mod[0])
            mod_keysyms.append(mod[1])
        else:
            keys.append(_keysym(p))
    args: list[str] = []
    for m in mods:
        args += ["-M", m]
    if not keys:
        if mod_keysyms:
            args += ["-k", mod_keysyms[0]]
        for m in reversed(mods):
            args += ["-m", m]
        return args
    if len(keys) == 1:
        args += ["-k", keys[0]]
        for m in reversed(mods):
            args += ["-m", m]
        return args
    for k in keys[:-1]:
        args += ["-P", k]
    args += ["-k", keys[-1]]
    for k in reversed(keys[:-1]):
        args += ["-p", k]
    for m in reversed(mods):
        args += ["-m", m]
    return args


_TERMINAL_LIKE = (
    "foot", "kitty", "alacritty", "wezterm", "gnome-terminal", "konsole",
    "xterm", "uxterm", "urxvt", "rxvt", "st", "st-256color", "terminator",
    "tilix", "sakura", "qterminal", "lxterminal", "deepin-terminal",
    "ghostty", "com.mitchellh.ghostty", "rio", "contour", "kgx", "ptyxis",
    "hyper", "tabby", "terminology", "blackbox",
)

# 各终端默认粘贴键位不同：xterm/rxvt 默认 Shift+Insert，其余主流 Wayland 终端
# （foot/kitty/alacritty/wezterm/gnome-terminal/konsole）默认 Ctrl+Shift+V。
_TERMINAL_PASTE_OVERRIDES = {
    "xterm": "shift_insert", "uxterm": "shift_insert",
    "rxvt": "shift_insert", "urxvt": "shift_insert",
    "urxvt-unicode": "shift_insert",
}


def _active_window_class() -> str:
    try:
        from . import dstate
        aw = dstate.active_window() or {}
        return (aw.get("class") or "").strip().lower()
    except Exception:
        return ""


def _is_terminal_class(cls: str) -> bool:
    return bool(cls) and any(cls == k or cls.startswith(k + "-") for k in _TERMINAL_LIKE)


def _terminal_paste_modifier(cls: str) -> str:
    for key, mod in _TERMINAL_PASTE_OVERRIDES.items():
        if cls == key or cls.startswith(key + "-"):
            return mod
    return "ctrl_shift"


def _active_is_terminal() -> bool:
    return _is_terminal_class(_active_window_class())


def _resolve_paste_modifier(modifier: str | None) -> str:
    cls = _active_window_class()
    terminal = _is_terminal_class(cls)
    explicit = modifier not in (None, "", "auto")
    if not explicit:
        return _terminal_paste_modifier(cls) if terminal else "ctrl"
    if terminal and modifier == "ctrl":
        raise ValueError(
            "终端粘贴键位不是 Ctrl+V（foot/kitty/alacritty/wezterm/gnome-terminal/konsole "
            "等用 Ctrl+Shift+V，xterm/rxvt 用 Shift+Insert）；请省略 modifier 使用自动选择，"
            "或显式传 ctrl_shift/shift_insert。")
    return modifier


def _default_paste_modifier() -> str:
    return _resolve_paste_modifier(None)


def _active_prefers_paste() -> bool:
    """Electron/Chromium 输入框虚拟键盘输入可能丢字，自动改走剪贴板粘贴。"""
    cls = _active_window_class()
    return bool(cls) and any(k in cls for k in _ELECTRON_LIKE)


_ELECTRON_LIKE = (
    "capy", "deepseek-ai-dsh-desktop", "google-chrome", "chromium", "chrome",
    "electron", "qq", "chatgpt", "code",
)


def _type_chunks(text: str, delay_ms: int) -> list[str]:
    """把逐字输入切成约 0.5s 一块，块间检查用户活动以支持中途让出。"""
    if not text:
        return []
    delay = max(0, int(delay_ms))
    target_ms = 500.0
    size = max(8, min(128, int(round(target_ms / max(1, delay)))))
    return [text[i:i + size] for i in range(0, len(text), size)]


def type_text(text: str, delay_ms: int = 12, method: str = "auto",
              modifier: str | None = None) -> None:
    """文本输入：method='auto'（默认，Electron/Chromium/终端自动走 paste；
    终端自动用 Ctrl+Shift+V，xterm/rxvt 用 Shift+Insert，其余 Ctrl+V）/
    'type' 强制 wtype type / 'paste' 强制剪贴板粘贴。
    逐字输入按约 0.5s 分块，每块前检查用户活动；用户中途接管会立即抛
    UserActive（[USER_INTERRUPTED]），不会继续打完剩余文本。"""
    if not text:
        return
    _guard_user()
    if method == "paste" or (method in ("auto", "", None)
                             and (_active_prefers_paste() or _active_is_terminal())):
        paste(text, modifier)
        return
    delay = max(0, int(delay_ms))
    chunks = _type_chunks(text, delay)
    for idx, chunk in enumerate(chunks):
        if idx:
            _guard_user()
        _wtype(["-d", str(delay), "--", chunk],
               timeout=max(8.0, len(chunk) * 0.05 + 5))


def key_repeat(name: str, count: int) -> None:
    """重复同一按键/组合键 count 次（单次 wtype 调用，用于 Calc 扩展选区）。"""
    n = int(count)
    if n <= 0:
        return
    _guard_user()
    args = _wtype_args(name)
    if not args:
        return
    from .x11socket import ensure_display_socket
    ensure_display_socket()
    _wtype(args * n, timeout=max(8.0, n * 0.02 + 5.0))


def key(name: str) -> None:
    """单个按键，如 'esc' / 'enter' / 'ctrl+s' / 'ctrl+shift+plus'（组合键按住-点击-松开）。"""
    _guard_user()
    args = _wtype_args(name)
    if not args:
        return
    # QQ 的剪贴板仍是 X11 实现：复制/Ctrl+C 前保证 rootless Xwayland 的 Xn
    # 符号链接可用，否则 XOpenDisplay(NULL) 返回 NULL，QQ wrapper.node 在 0xe8 崩溃。
    from .x11socket import ensure_display_socket
    ensure_display_socket()
    _wtype(args)


def socket_ok() -> bool:
    return bool(
        _wayland_display()
        and os.path.exists(VPTR_BIN)
        and os.access(VPTR_BIN, os.X_OK)
        and shutil.which("wtype")
    )
