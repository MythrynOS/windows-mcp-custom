"""Local cooperative HUD. Never read a client transcript or echo tool payloads."""

import os
import threading
import time
import unicodedata

ENABLED = os.getenv("WINDOWS_MCP_COOPERATIVE") == "1"
_lock = threading.Lock()
_task = None
_start = 0.0
_label = ""
_step = ""
_point = None
_system = False
_escaped_request = None
_sequence = 0
_ACTIONS = {
    "point": "移动 AI 指针", "Batch": "准备操作", "Click": "点击", "Type": "输入", "Move": "移动指针",
    "Scroll": "滚动", "Shortcut": "快捷键", "App": "切换应用",
    "invoke_text": "控件操作", "expand_text": "展开控件",
    "set_value": "填写控件", "paste": "粘贴", "paste_grid": "整块录入表格",
    "select_cell": "定位单元格", "read_cells": "核对表格",
    "read": "读取界面", "expect": "核对界面", "wait_text": "等待界面",
    "click_text": "定位并点击", "click_idx": "点击控件", "drag": "拖动",
    "ensure_window": "定位窗口", "switch": "切换窗口", "wait": "等待",
    "yield": "暂停本批操作",
}


def begin(request, name, args):
    global _task, _start, _label, _step, _system, _point, _sequence
    if not ENABLED:
        return
    raw = args.get("progress") if name == "Batch" and isinstance(args, dict) else None
    words = "".join(c for c in raw[:96] if not unicodedata.category(c).startswith("C")) if isinstance(raw, str) else ""
    with _lock:
        if time.monotonic() - _start >= 12:
            _point, _sequence = None, 0
        _task, _start = request, time.monotonic()
        _label, _step = " ".join(words.split())[:36], _ACTIONS.get(name, "桌面操作")
        _system = name not in ("Batch", "Shortcut")
        if isinstance(args, dict):
            loc = args.get("loc")
            if (isinstance(loc, (tuple, list)) and len(loc) == 2
                    and all(type(x) is int and abs(x) <= 100000 for x in loc)):
                _point = tuple(loc)


def update(op=None, index=0, total=0, hit=None):
    global _step, _point, _system, _sequence
    if not ENABLED:
        return
    from windows_mcp.desktop.control_context import current_request_closed
    with _lock:
        if _task is None or _task is not current_request_closed.get():
            return
        if op:
            action = _ACTIONS.get(op, _ACTIONS.get(op.title(), "桌面操作"))
            _step = f"{index}/{total}  {action}"
            _system = False
        if hit and "x" in hit and "y" in hit:
            _point = int(hit["x"]), int(hit["y"])
            if hit.get("pulse", True):
                _sequence += 1


def finish(request):
    global _task, _start, _system
    with _lock:
        if _task is request:
            _task, _start = None, time.monotonic()
            _system = False


def physical_escape():
    """Called from the physical key hook only. Never wait on the renderer."""
    global _escaped_request
    _escaped_request = _task


def request_aborted():
    """None selects the original polling fallback for unmonitored calls."""
    if not ENABLED:
        return None
    from windows_mcp.desktop.control_context import current_request_closed
    request = current_request_closed.get()
    if request is None:
        return None
    return request is _escaped_request


def system_pointer():
    global _system
    from windows_mcp.desktop.control_context import current_request_closed
    with _lock:
        if _task is None or _task is not current_request_closed.get():
            return False
        _system = True
        return True


class Flight:
    """One coalescing animation on the compositor thread. Never queue input."""
    def __init__(self):
        self.goal = self.source = None
        self.start = self.duration = self.sequence = 0

    def sample(self, now):
        t = min(1.0, max(0.0, (now - self.start) / self.duration))
        ease = t * t * (3 - 2 * t)
        return tuple(round(a + (b - a) * ease) for a, b in zip(self.source, self.goal))

    def frame(self, now, origin, target, sequence):
        if target != self.goal:
            self.source = self.sample(now) if self.goal else origin
            self.goal, self.start = target, now
            self.duration = 0.16 if self.source == origin else 0.115
        xy = self.sample(now)
        pulse = now >= self.start + self.duration and self.sequence != sequence
        if pulse:
            self.sequence = sequence
        return xy, pulse


def view():
    with _lock:
        age = max(0, int(time.monotonic() - _start))
        if _task is not None:
            return ("共用鼠标" if _system else "AI 正在操作"), _label, _step, age, _sequence, _point
        return "AI 等待下一步", _label if age < 4 else "", "当前无输入", age, _sequence, _point


def banner(width, state):
    from PIL import Image, ImageDraw
    from windows_mcp.desktop.control_overlay_art import _load_font
    title, label, step, age, _, _ = state
    img = Image.new("RGBA", (width, 36))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((0, 0, width - 1, 35), 17, fill=(27, 33, 46, 232))
    accent = "#85ded0" if title == "AI 正在操作" else "#bfccdf"
    if title == "共用鼠标":
        accent = "#ffc488"
    draw.ellipse((13, 15, 19, 21), fill=accent)
    bold = _load_font("msyhbd.ttc", 13)
    small = _load_font("msyh.ttc", 13)
    draw.text((27, 17), title, fill=accent, font=bold, anchor="lm")
    count = step.split("  ")[0] if "/" in step and label else ""
    timer = f"{count}   {age // 60:02d}:{age % 60:02d}".strip()
    draw.text((width - 15, 17), timer, font=small, fill="#cbd5e1", anchor="rm")
    words = label or step
    room = width - 148 - draw.textlength(timer, font=small)
    if draw.textlength(words, font=small) > room:
        while words and draw.textlength(words + "…", font=small) > room:
            words = words[:-1]
        words += "…"
    draw.text((120, 17), words, font=small, fill="#f1f5f9", anchor="lm")
    return img
