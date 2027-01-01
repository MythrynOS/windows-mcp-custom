"""Local cooperative HUD. Never read a client transcript or echo tool payloads."""

import os
import threading
import time
import unicodedata

ENABLED = os.getenv("WINDOWS_MCP_COOPERATIVE") == "1"
# Bridge ordinary client reasoning gaps without extending any in-flight call.
IDLE_RELEASE_SECONDS = max(5, int(os.getenv("WINDOWS_MCP_CONTROL_IDLE_RELEASE", "30")))
_lock = threading.Lock()
_task = None
_start = 0.0
_label = ""
_step = ""
_point = None
_system = False
_escaped_request = None
_sequence = 0
_READ = {"verify", "verify_path", "read", "expect", "read_cells", "WindowState",
         "Screenshot", "Snapshot", "scan", "capture", "inspect", "resume"}
_WAIT = {"wait", "wait_text", "await_window", "prefetch"}
_PHASES = {
    "blocked": "检查拦截原因", "verify_result": "核对结果","prepare": "核对目标", "scan": "读取界面", "capture": "截取画面",
           "recover": "确认原窗口", "settle": "等待菜单关闭", "inspect": "检查图形",
           "verify_path": "核实文件位置", "graphic": "操作图形", "set_number": "调整数值",
           "prefetch": "准备预检", "resume": "核对预检"}
_session = None
_phase = "prepare"
_phase_at = 0.0
_outcome = None
_name = ""
_closed = False
_last = ""
_summary = ""
_stats = {}
_observers = {}


def _fresh():
    return dict(calls=0, batches=0, completed=0, read_only=0, blocked_before_input=0,
                interrupted=0, unclassified=0, local_recoveries=0, busy_s=0.0,
                gap_s=0.0, gap_after_block_s=0.0)


def metrics(release=False):
    """Aggregate only gated calls. Gaps also include network and client time."""
    global _closed
    with _lock:
        if not ENABLED or not _stats:
            return {}
        if release and _task is None:
            _closed = True
        result = {k: round(v, 3) if isinstance(v, float) else v for k, v in _stats.items()}
        result["blocked_pct"] = round(100 * result["blocked_before_input"] / max(1, result["calls"]), 1)
        return result


def observe(marker, name):
    # Read-only calls have no lease. Do not start an overlay or override active input.
    if ENABLED:
        with _lock:
            if name is None:
                _observers.pop(marker, None)
            elif name in _READ:
                _observers[marker] = (name, time.monotonic())


def result(kind):
    global _outcome
    from windows_mcp.desktop.control_context import current_request_closed
    with _lock:
        if _task is not None and _task is current_request_closed.get():
            if kind == "recovered":
                _stats["local_recoveries"] += 1
            else:
                _outcome = kind


_ACTIONS = {
    **_PHASES, "WindowState": "读取窗口", "Screenshot": "截取画面", "Snapshot": "读取桌面",
    "point": "移动 AI 指针", "Batch": "准备操作", "Click": "点击", "Type": "输入", "Move": "移动指针",
    "Scroll": "滚动", "Shortcut": "快捷键", "App": "切换应用",
    "invoke_text": "控件操作", "expand_text": "展开控件",
    "set_value": "填写控件", "paste": "粘贴", "paste_grid": "整块录入表格",
    "select_cell": "定位单元格", "read_cells": "核对表格",
    "read": "读取界面", "expect": "核对界面", "wait_text": "等待界面",
    "click_text": "定位并点击", "fill": "填写并复核", "verify": "核对控件", "activate": "操作控件",
    "click_idx": "点击控件", "pick_item": "选择列表项", "drag": "拖动",
    "await_window": "核验新窗口", "ensure_window": "定位窗口", "switch": "切换窗口", "wait": "等待",
    "yield": "暂停本批操作", "if_text": "判断界面", "while_not_text": "检测界面",
}


def begin(request, name, args):
    global _task, _start, _label, _step, _system, _point, _sequence
    global _session, _stats, _phase, _phase_at, _name, _closed, _outcome, _last, _summary
    if not ENABLED:
        return
    raw = args.get("progress") if name == "Batch" and isinstance(args, dict) else None
    words = "".join(c for c in raw[:96] if not unicodedata.category(c).startswith("C")) if isinstance(raw, str) else ""
    with _lock:
        now = time.monotonic()
        if _session is None or _closed or now - _start >= IDLE_RELEASE_SECONDS:
            _session, _stats, _last = now, _fresh(), ""
            _point, _sequence = None, 0
        else:
            _stats["gap_s"] += now - _start
            if _last == "blocked_before_input":
                _stats["gap_after_block_s"] += now - _start
        _task, _start, _phase_at = request, now, now
        _phase = "prepare" if name == "Batch" else name
        _name, _outcome, _closed = name, None, False
        _summary = "" if name == "Batch" else _ACTIONS.get(name, "桌面请求")
        _label, _step = " ".join(words.split())[:36], _ACTIONS.get(name, "桌面操作")
        _system = False


def update(op=None, index=0, total=0, hit=None):
    global _step, _point, _system, _sequence, _phase, _phase_at, _summary
    if not ENABLED:
        return
    from windows_mcp.desktop.control_context import current_request_closed
    with _lock:
        if _task is None or _task is not current_request_closed.get():
            return
        if op:
            action = _ACTIONS.get(op, _ACTIONS.get(op.title(), "桌面操作"))
            _step = f"{index}/{total}  {action}" if total else action
            if op not in ("prepare", "recover", "settle", "blocked", "capture", "scan", "verify_result"):
                _summary = action
            _phase, _phase_at = op, time.monotonic()
            _system = False
        if hit and "x" in hit and "y" in hit:
            _point = int(hit["x"]), int(hit["y"])
            if hit.get("pulse", True):
                _sequence += 1


def finish(request, *, steps=0, release=False, failed=False):
    global _task, _start, _system, _closed, _last
    with _lock:
        if _task is request and request is not None:
            now = time.monotonic()
            _last = _outcome or ("unclassified" if _name == "Batch" else
                                 "read_only" if _name in _READ else "completed")
            # StepCounter also includes successful waits. It is not a count of injected inputs.
            if failed or (steps and _last == "blocked_before_input"):
                _last = "interrupted"
            _stats["calls"] += 1
            _stats["batches"] += int(_name == "Batch")
            _stats[_last] += 1
            _stats["busy_s"] += now - _start
            _task, _start, _closed = None, now, release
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
        now = time.monotonic()
        age = max(0, int(now - (_session if _session is not None else now)))
        if _task is not None:
            title = ("共用鼠标" if _system else "核对目标" if _phase == "prepare" else
                     "重新核对" if _phase in ("recover", "blocked") else "读取验证" if _phase in _READ or _phase == "verify_result" else
                     "等待界面" if _phase in _WAIT or _phase == "settle" else "AI 正在操作")
            return title, _label, f"{_step} · {int(now - _phase_at)}秒", age, _sequence, _point
        if _observers:
            name, since = next(reversed(_observers.values()))
            return "读取验证", "", f"{_ACTIONS.get(name, '读取界面')} · {int(now-since)}秒", age, _sequence, _point
        detail = {"blocked_before_input": "拦截 · 未派发", "interrupted": "中断 · 需核对",
                  "read_only": "只读或等待", "unclassified": "请求返回"}.get(_last, "本批返回")
        if _summary and _last in ("completed", "read_only"):
            detail = "上步 " + _summary
        return "等待客户端", "", f"{detail} · 等待 {int(now - _start)}秒", age, _sequence, _point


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
    timer = f"总 {age // 60:02d}:{age % 60:02d}"
    draw.text((width - 15, 17), timer, font=small, fill="#cbd5e1", anchor="rm")
    words = step + (" · " + label if label else "")
    room = width - 148 - draw.textlength(timer, font=small)
    if draw.textlength(words, font=small) > room:
        while words and draw.textlength(words + "…", font=small) > room:
            words = words[:-1]
        words += "…"
    draw.text((120, 17), words, font=small, fill="#f1f5f9", anchor="lm")
    return img
