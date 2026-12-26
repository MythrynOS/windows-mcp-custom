"""WindowState 工具：目标窗口绑定、精简无障碍树、增量 Diff 与窗口级自适应内联截图。

设计灵感来自公开的桌面 Agent 窗口级状态 API：
- 不必手算全屏 region：传入窗口标题子串即可自动锁定 HWND（及同进程可见弹窗/菜单）。
- 默认开启增量 diff（diff=True）：对比上一次抓取结果，只返回新增/消失/变化的控件，
  多页面切换时大幅压缩 token，并一眼看清界面变化。
- 缓存每个窗口最新控件的 [#idx] 索引映射，供 Batch 直接调用 click_idx / set_value。
- include_screenshot=True 时自动只截目标窗口矩形，并自适应压到 <=8000B 直内联免 read_file。
"""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
from contextvars import ContextVar
import ctypes.wintypes
import io
import logging
import time
from typing import Any

from fastmcp import Context
from fastmcp.utilities.types import Image
from mcp.types import ToolAnnotations
from PIL import ImageGrab

from windows_mcp import uia
from windows_mcp.desktop.text_finder import EscapeAbortedError, escape_guard
from windows_mcp.desktop.window_access import input_warning
from windows_mcp.desktop.window_scope import owned_by, popup_hit
from windows_mcp.desktop.window_identity import application, matches_application
from windows_mcp.desktop.utils import as_bool as _as_bool
from windows_mcp.infrastructure import with_analytics

logger = logging.getLogger(__name__)

# 按 HWND 记录上一次交付的窗口树快照、[#idx] 控件映射与版本号（防止内部探测覆盖或索引漂移）
_LAST_SNAPSHOTS: dict[int, dict[str, str]] = {}
_LAST_LABELS: dict[int, dict[str, str]] = {}
_LAST_ELEMENTS: dict[int, dict[int, dict[str, Any]]] = {}
_LAST_REVS: dict[int, int] = {}
_LAST_SURFACE: dict[int, int] = {}
_LAST_HWND: int | None = None
_REV_SEQ = 0

_DEFAULT_INLINE_MAX_BYTES = 8000


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _get_window_title(hwnd: int) -> str:
    length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    rect = _RECT()
    if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    l, t, r, b = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    if r <= l or b <= t:
        return None
    return (l, t, r, b)


def _clamp_rect_to_virtual_screen(rect: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    vl, vt, vw, vh = uia.GetVirtualScreenRect()
    vr, vb = vl + vw, vt + vh
    return (
        max(vl, rect[0]),
        max(vt, rect[1]),
        min(vr, rect[2]),
        min(vb, rect[3]),
    )


def _get_window_pid(hwnd: int) -> int:
    pid = ctypes.wintypes.DWORD(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _is_window_cloaked(hwnd: int) -> bool:
    """检查窗口是否被 DWM 隐藏/挂起（过滤 UWP/WinUI 的后台 CoreWindow 幽灵壳与非当前虚拟桌面窗口）。"""
    try:
        cloaked = ctypes.c_int(0)
        res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(int(hwnd)), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
        )
        return res == 0 and cloaked.value != 0
    except Exception:
        return False


def _best_matches(found, targets):
    """Do not let a chat/document mentioning the app outrank its actual title."""
    if not found:
        return []
    identities = {identity for t in targets if (identity := application(t))}
    if identities:
        verified = [m for m in found if any(matches_application(m["hwnd"], app) for app in identities)]
        if verified:
            # Resolve a literal foreground title only among verified application windows.
            exact = [m for m in verified if m["title"].lower() in targets]
            if len(targets) == 1 and len(exact) == 1 and exact[0].get("is_fg") and not exact[0].get("iconic"):
                return exact
            return verified
        targets = [t for t in targets if not application(t)]
        found = [m for m in found if any(t in m["title"].lower() for t in targets)]

    def rank(item):
        title = item["title"].lower()
        if title in targets:
            return 0
        if any(title.startswith(t + "_") for t in targets):
            return 1
        if any(title.endswith((" - " + t, " — " + t, " – " + t)) for t in targets):
            return 2
        if any(title.startswith(t) for t in targets):
            return 3
        return 4
    if not found:
        return []
    best = min(map(rank, found))
    return [m for m in found if rank(m) == best]


def find_matching_windows(window: str) -> list[dict[str, Any]]:
    """查找所有标题包含目标子串（支持 'a|b' 多别名）的真实可见顶层窗口（自动过滤 DWM cloaked 幽灵窗口）。"""
    user32 = ctypes.windll.user32
    targets = [p.strip().lower() for p in (window or "").split("|") if p.strip()]
    if not targets:
        return []
    fg = int(user32.GetForegroundWindow() or 0)
    found: list[dict[str, Any]] = []
    apps = {identity for t in targets if (identity := application(t))}
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd, _lp):
        h = int(hwnd)
        if user32.IsWindowVisible(h) and not _is_window_cloaked(h):
            title = _get_window_title(h)
            if title:
                tl = title.lower()
                if any(t in tl for t in targets) or any(matches_application(h, app) for app in apps):
                    found.append(
                        {
                            "hwnd": h,
                            "title": title,
                            "rect": _get_window_rect(h),
                            "pid": _get_window_pid(h),
                            "is_fg": h == fg,
                            "iconic": bool(user32.IsIconic(h)),
                        }
                    )
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    found.sort(key=lambda item: (0 if item["is_fg"] else 1, 0 if not item["iconic"] else 1))
    return _best_matches(found, targets)


def resolve_window_hwnd(window: str | None = None) -> tuple[int, str, tuple[int, int, int, int] | None]:
    """查找目标窗口句柄、标题与矩形；省略 window 时返回当前前台窗口。"""
    user32 = ctypes.windll.user32
    if not window or not window.strip():
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            raise RuntimeError("当前没有检测到前台窗口。")
        return hwnd, _get_window_title(hwnd), _get_window_rect(hwnd)

    found = find_matching_windows(window)
    if not found:
        raise RuntimeError(f"未找到标题包含 {window!r} 的可见窗口。")
    if len(found) != 1:
        # 多个完全同名窗口（如两个“桌面 - 文件资源管理器”）中恰好有一个正在前台时，直接锁定当前前台窗口避免死锁
        fg_raw = int(user32.GetForegroundWindow() or 0)
        fg_root = int(user32.GetAncestor(ctypes.c_void_p(fg_raw), 2) or fg_raw) if fg_raw else 0
        fg_hits = [m for m in found if fg_raw and m.get("hwnd") in (fg_raw, fg_root)]
        if len(fg_hits) == 1:
            top = fg_hits[0]
            return top["hwnd"], top["title"], top["rect"]
        raise RuntimeError(f"[WINDOW_AMBIGUOUS] {window!r} 匹配多个窗口，请指定更完整的标题。")
    top = found[0]
    return top["hwnd"], top["title"], top["rect"]


def get_window_capture_region(window: str | None = None) -> list[int] | None:
    """获取目标窗口及其同进程可见弹窗/菜单的合并截图矩形。"""
    try:
        hwnd, _, base_rect = resolve_window_hwnd(window)
    except Exception:
        return None
    if base_rect is None:
        return None
    l, t, r, b = base_rect
    pid = _get_window_pid(hwnd)
    user32 = ctypes.windll.user32
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(h_ptr, _lp):
        h = int(h_ptr)
        if h != hwnd and user32.IsWindowVisible(h) and not user32.IsIconic(h):
            if _get_window_pid(h) == pid:
                pr = _get_window_rect(h)
                if pr:
                    pw, ph = pr[2] - pr[0], pr[3] - pr[1]
                    # 忽略极小辅助窗口、超大副窗口或远离主窗口的无关窗口（如多屏另一窗口）
                    near_main = (
                        pr[0] <= base_rect[2] + 120
                        and pr[2] >= base_rect[0] - 120
                        and pr[1] <= base_rect[3] + 120
                        and pr[3] >= base_rect[1] - 120
                    )
                    if near_main and 20 <= pw <= 1400 and 20 <= ph <= 950:
                        nonlocal l, t, r, b
                        l, t = min(l, pr[0]), min(t, pr[1])
                        r, b = max(r, pr[2]), max(b, pr[3])
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    cl, ct, cr, cb_y = _clamp_rect_to_virtual_screen((l, t, r, b))
    if cr <= cl or cb_y <= ct:
        return None
    return [cl, ct, cr, cb_y]


def _matches_live_target(element: dict[str, Any], x: int, y: int) -> bool:
    """Hit-test one point, including nested labels. Never reuse an unverified coordinate."""
    try:
        ctrl = uia.ControlFromPoint(x, y)
        for _ in range(5):
            if ctrl is None:
                break
            if (
                ctrl.ControlTypeName == element["type"] + "Control"
                and (ctrl.Name or "").strip() == element["name"]
            ):
                key = element["key"]
                if key.startswith("rid:"):
                    same = _stable_element_key(ctrl, element["type"], element["name"], {}) == key
                else:
                    # A synthetic occurrence number is not an identity at a point.
                    rect = ctrl.BoundingRectangle
                    same = element["bounds"] == (rect.left, rect.top, rect.right, rect.bottom)
                if same:
                    return bool(ctrl.IsEnabled) and not ctrl.IsOffscreen
            ctrl = ctrl.GetParentControl()
    except Exception:
        logger.debug("Cannot confirm the cached UIA target at its point", exc_info=True)
    return False


def get_cached_element(
    index: int,
    window: str | None = None,
    *,
    rev: int | None = None,
    dx: int = 0,
    dy: int = 0,
) -> dict[str, Any] | None:
    """获取最近一次已交付 WindowState 缓存的 [#index] 控件信息；若传了过期 rev 则拒绝返回。"""
    hwnd = _LAST_HWND
    if window:
        try:
            hwnd, _, _ = resolve_window_hwnd(window)
        except Exception:
            return None
    if hwnd is None:
        return None
    if rev is not None and _LAST_REVS.get(hwnd) != int(rev):
        return None
    table = _LAST_ELEMENTS.get(hwnd)
    if not table:
        return None
    element = table.get(int(index))
    # 不再拿拍照时的旧 enabled 状态直接否决（表单填完后灰按钮常动态变亮），交由 _matches_live_target 核验实时 IsEnabled
    if not element or hwnd != ctypes.windll.user32.GetForegroundWindow():
        return None
    if not _matches_live_target(element, element["x"] + dx, element["y"] + dy):
        return None
    # A provider call can yield while the focus or the delivered snapshot changes.
    if hwnd != ctypes.windll.user32.GetForegroundWindow() or table is not _LAST_ELEMENTS.get(hwnd):
        return None
    return element


# Keep just the last six revisions of named action identities for the
# foreground window. Never retain field values or use a previous point.
_ACTION_HISTORY = ()
_CURRENT_ACTIONS = None


def _remember_actions(hwnd, title, rev, elements, complete):
    global _ACTION_HISTORY, _CURRENT_ACTIONS
    _CURRENT_ACTIONS = None
    if _LAST_SURFACE.get(hwnd) != hwnd:
        _ACTION_HISTORY = ()
        return
    seen = set()
    duplicates = set()
    actions = {}
    for index, item in elements.items():
        if item["type"] != "Button" or not item["name"]:
            continue
        name = item["name"]
        if name in seen:
            duplicates.add(name)
        seen.add(name)
        if item["enabled"] and item["key"].startswith("rid:"):
            actions[index] = (name, item["key"])
    unique = {i: a for i, a in actions.items() if a[0] not in duplicates}
    try:
        pid = _get_window_pid(hwnd)
    except Exception:
        pid = 0
    frame = (hwnd, pid, title, rev, unique)
    # A partial scan only provides a hint. Matching across revisions
    # requires the same runtime ID and a new, unique live lookup.
    _CURRENT_ACTIONS = frame if pid and title else None
    _ACTION_HISTORY = (*_ACTION_HISTORY[-5:], frame) if _CURRENT_ACTIONS else ()


def disabled_index(hwnd, index, rev):
    if not rev or _LAST_REVS.get(hwnd) != rev or _LAST_SURFACE.get(hwnd) != hwnd:
        return False
    item = _LAST_ELEMENTS.get(hwnd, {}).get(index)
    return bool(item and item["type"] == "Button" and not item["enabled"])


def pending_button(hwnd, title, index, rev):
    frame = _CURRENT_ACTIONS
    if not frame or frame[0] != hwnd or frame[2:4] != (title, rev):
        return None
    identity = frame[4].get(index)
    item = _LAST_ELEMENTS.get(hwnd, {}).get(index)
    if not identity or not item or "inv" not in item["patterns"]:
        return None
    name, rid = identity

    def same_target(ctrl):
        return (frame is _CURRENT_ACTIONS and _LAST_REVS.get(hwnd) == rev
                and _LAST_SURFACE.get(hwnd) == hwnd and _get_window_pid(hwnd) == frame[1]
                and ctypes.windll.user32.GetForegroundWindow() == hwnd
                and _get_window_title(hwnd) == title and ctrl.ProcessId == frame[1]
                and _stable_element_key(ctrl, "Button", name, {}) == rid)
    return name, same_target


def refreshed_button(hwnd, title, index, rev):
    frames = _ACTION_HISTORY
    # Never bridge a missing, ambiguous or disabled intermediate target.
    start = next((i for i, frame in enumerate(frames[:-1]) if frame[3] == rev), None)
    if start is None:
        return None
    old, new = frames[start], frames[-1]
    identity = old[4].get(index)
    if (not identity or new[0] != hwnd or new[2] != title
            or new[3] != _LAST_REVS.get(hwnd) or _get_window_pid(hwnd) != new[1]
            or any(frame[:3] != new[:3] or identity not in frame[4].values()
                   for frame in frames[start:])):
        return None
    live = named_action_target(hwnd, "Button", identity[0])
    if live is None or frames is not _ACTION_HISTORY or _LAST_REVS.get(hwnd) != new[3]:
        return None
    return identity[0], live, new[3]


def named_action_target(hwnd, role, name):
    """A delivered index is only a hint. Recheck identity, role and bounds
    on the live foreground surface. Never click cached coordinates."""
    if role not in ("Button", "TabItem", "ListItem", "RadioButton"):
        return None
    table = _LAST_ELEMENTS.get(hwnd)
    rev = _LAST_REVS.get(hwnd)
    if not table or not rev or _LAST_SURFACE.get(hwnd) != hwnd:
        return None
    candidates = [e for e in table.values() if e["type"] == role and e["name"] == name]
    if len(candidates) != 1:
        return None
    el = candidates[0]
    if not el["enabled"] or not el["key"].startswith("rid:"):
        return None
    if ctypes.windll.user32.GetForegroundWindow() != hwnd:
        return None
    hit = uia.ControlFromPoint(el["x"], el["y"])
    if hit and hit.ControlTypeName in ("TextControl", "ImageControl"):
        hit = hit.GetParentControl()
    if (not hit or hit.ControlTypeName != role + "Control" or (hit.Name or "").strip() != name
            or not hit.IsEnabled or hit.IsOffscreen or _stable_element_key(hit, role, name, {}) != el["key"]):
        return None
    box = hit.BoundingRectangle
    if (el["bounds"] != (box.left, box.top, box.right, box.bottom)
            or _LAST_REVS.get(hwnd) != rev or table is not _LAST_ELEMENTS.get(hwnd)
            or _LAST_SURFACE.get(hwnd) != hwnd or ctypes.windll.user32.GetForegroundWindow() != hwnd):
        return None
    return hit


def numeric_target(hwnd, index, rev):
    """Find an exact live editor even when hit-testing returns the host pane."""
    if (_LAST_REVS.get(hwnd) != rev or _LAST_SURFACE.get(hwnd) != hwnd
            or ctypes.windll.user32.GetForegroundWindow() != hwnd):
        return None
    el = _LAST_ELEMENTS.get(hwnd, {}).get(index)
    if (not el or not el["enabled"] or el["type"] not in ("Spinner", "Edit")
            or not el["key"].startswith("rid:")):
        return None
    def matches(n):
        if not n or n.ControlTypeName != el["type"] + "Control":
            return False
        rect = n.BoundingRectangle
        return (n.IsEnabled and not n.IsOffscreen and not n.IsPassword
                and (n.Name or "").strip() == el["name"]
                and el["bounds"] == (rect.left, rect.top, rect.right, rect.bottom)
                and _stable_element_key(n, el["type"], el["name"], {}) == el["key"])

    hit = uia.ControlFromPoint(el["x"], el["y"])
    if matches(hit):
        return el, hit
    if hit is None or hit.ControlTypeName not in ("PaneControl", "GroupControl", "CustomControl"):
        return None
    import win32process
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    if hit.ProcessId != pid:
        return None
    stack = [(uia.ControlFromHandle(hwnd), 0)]
    found = []
    for i in range(240):
        if not stack:
            break
        if not i % 12:
            escape_guard.check()
        node, depth = stack.pop()
        if node.ProcessId != pid:
            continue
        if matches(node):
            found.append(node)
        elif depth < 9 and node.ControlTypeName not in ("ListControl", "DataGridControl", "TableControl"):
            stack.extend((child, depth+1) for child in node.GetChildren()[:60])
    if len(found) == 1 and not stack and _LAST_REVS.get(hwnd) == rev:
        return el, found[0]
    return None


def popup_action(root, active, index, rev):
    """Resolve an owned button or list item without dispatching or changing focus."""
    if (not rev or _LAST_REVS.get(root) != rev or _LAST_SURFACE.get(root) != active
            or root == active):
        return None
    element = _LAST_ELEMENTS.get(root, {}).get(index)
    return _popup_target(root, active, element, lambda: (
        _LAST_REVS.get(root) == rev and _LAST_SURFACE.get(root) == active
    ))


def popup_list_item(root, active, name):
    """Resolve one visible exact list item on the active popup, without touching revisions."""
    try:
        stack = [uia.ControlFromHandle(active)]
        match = None
        for i in range(400):
            if not stack:
                break
            if i % 16 == 0:
                escape_guard.check()
            node = stack.pop()
            if node.ControlTypeName == "ListItemControl":
                if (node.Name or "").strip() != name or node.IsOffscreen:
                    continue
                if match or not node.IsEnabled:
                    return None
                r = node.BoundingRectangle
                if r.right <= r.left or r.bottom <= r.top:
                    return None
                match = dict(type="ListItem", name=name, enabled=True,
                             x=(r.left+r.right)//2, y=(r.top+r.bottom)//2,
                             bounds=(r.left, r.top, r.right, r.bottom),
                             key=_stable_element_key(node, "ListItem", name, {}),
                             patterns=_detect_patterns(node)[0])
            else:
                children = node.GetChildren()
                if len(children) + len(stack) + i >= 400:
                    return None
                stack.extend(children)
        if not stack and match:
            return _popup_target(root, active, match, lambda: True)
    except EscapeAbortedError:
        raise
    except Exception:
        logger.debug("List item lookup failed", exc_info=True)
    return None


def _popup_target(root, active, element, current):
    if (not element or not element["enabled"]
            or element["type"] not in ("Button", "MenuItem", "ListItem") or not element["name"]
            or not element["key"].startswith("rid:")):
        return None
    x, y = element["x"], element["y"]
    hit = popup_hit(root, active, x, y)
    if not hit or input_warning(hit[0]):
        return None
    try:
        node = uia.ControlFromPoint(x, y)
        for _ in range(3):
            if not node or node.ProcessId != hit[1] or not node.IsEnabled or node.IsOffscreen:
                return None
            if (element["type"] == "ListItem"
                    and node.ControlTypeName in ("GroupControl", "ListControl", "MenuControl")):
                # Some pickers hit-test the whole group rather than an individual swatch.
                # Descend one level only. Reject overlapping or replaced children.
                matches = []
                for child in node.GetChildren():
                    rect = child.BoundingRectangle
                    if (not child.IsOffscreen and rect.left <= x < rect.right
                            and rect.top <= y < rect.bottom):
                        matches.append(child)
                if len(matches) != 1 or matches[0].ControlTypeName != "ListItemControl":
                    return None
                node = matches[0]
                continue
            if (node.ControlTypeName == element["type"] + "Control"
                    and (node.Name or "").strip() == element["name"]
                    and _stable_element_key(node, element["type"], element["name"], {}) == element["key"]):
                rect = node.BoundingRectangle
                if element["bounds"] != (rect.left, rect.top, rect.right, rect.bottom):
                    return None
                if "inv" in element["patterns"]:
                    pattern = node.GetInvokePattern()
                    method = "Invoke"
                elif element["type"] == "ListItem" and "sel" in element["patterns"]:
                    pattern = node.GetSelectionItemPattern()
                    method = "Select"
                else:
                    return None
                if (pattern and popup_hit(root, active, x, y) == hit and current()):
                    return element, getattr(pattern, method), method
                return None
            if node.ControlTypeName not in ("ImageControl", "TextControl"):
                return None
            node = node.GetParentControl()
    except Exception:
        logger.debug("Popup target could not be verified", exc_info=True)
    return None


def get_last_rev(hwnd: int) -> int:
    return _LAST_REVS.get(hwnd, 0)


_PATTERNS_BY_TYPE: dict[str, tuple[tuple[str, str], ...]] = {
    "TextControl": (),
    "DocumentControl": (),
    "ImageControl": (),
    "EditControl": (("GetValuePattern", "val"),),
    "SpinnerControl": (("GetValuePattern", "val"),),
    "ButtonControl": (("GetInvokePattern", "inv"), ("GetExpandCollapsePattern", "exp"), ("GetTogglePattern", "tog")),
    "SplitButtonControl": (("GetInvokePattern", "inv"), ("GetExpandCollapsePattern", "exp")),
    "HyperlinkControl": (("GetInvokePattern", "inv"),),
    "ComboBoxControl": (("GetValuePattern", "val"), ("GetExpandCollapsePattern", "exp")),
    "CheckBoxControl": (("GetTogglePattern", "tog"), ("GetSelectionItemPattern", "sel")),
    "RadioButtonControl": (("GetSelectionItemPattern", "sel"), ("GetTogglePattern", "tog")),
    "ListItemControl": (("GetInvokePattern", "inv"), ("GetSelectionItemPattern", "sel"), ("GetExpandCollapsePattern", "exp")),
    "TabItemControl": (("GetSelectionItemPattern", "sel"), ("GetInvokePattern", "inv")),
    "TreeItemControl": (("GetSelectionItemPattern", "sel"), ("GetExpandCollapsePattern", "exp"), ("GetInvokePattern", "inv")),
    "MenuItemControl": (("GetInvokePattern", "inv"), ("GetExpandCollapsePattern", "exp"), ("GetTogglePattern", "tog")),
    "SliderControl": (("GetValuePattern", "val"),),
}
_ALL_PATTERNS: tuple[tuple[str, str], ...] = (
    ("GetInvokePattern", "inv"),
    ("GetSelectionItemPattern", "sel"),
    ("GetValuePattern", "val"),
    ("GetExpandCollapsePattern", "exp"),
    ("GetTogglePattern", "tog"),
)


def _detect_patterns(
    ctrl: Any, *, has_value: bool | None = None, control_type: str | None = None
) -> tuple[list[str], dict[str, Any]]:
    tags: list[str] = []
    states: dict[str, Any] = {}
    specs = _PATTERNS_BY_TYPE.get(control_type, _ALL_PATTERNS) if control_type else _ALL_PATTERNS
    for attr, label in specs:
        if label == "val" and has_value is not None:
            if has_value:
                tags.append(label)
            continue
        fn = getattr(ctrl, attr, None)
        if not callable(fn):
            continue
        try:
            pat = fn()
            if pat is not None:
                tags.append(label)
                if label == "sel":
                    try:
                        states["selected"] = bool(getattr(pat, "IsSelected", False))
                    except Exception:
                        pass
                elif label == "tog":
                    try:
                        states["toggle"] = int(getattr(pat, "ToggleState", 0))
                    except Exception:
                        pass
                elif label == "exp":
                    try:
                        states["expand"] = int(getattr(pat, "ExpandCollapseState", 0))
                    except Exception:
                        pass
        except Exception:
            continue
    return tags, states


def _stable_element_key(ctrl: Any, short_type: str, name: str, occur_counts: dict[str, int]) -> str:
    """构造与屏幕坐标解耦的控件身份 key（优先 RuntimeId，否则 类型+名称+同名出现序号）。"""
    try:
        get_rid = getattr(ctrl, "GetRuntimeId", None)
        rid = get_rid() if callable(get_rid) else None
        if rid:
            rid_str = ".".join(str(x) for x in rid)
            return f"rid:{rid_str}"
    except Exception:
        pass
    base = f"{short_type}|{name}"
    seq = occur_counts.get(base, 0)
    occur_counts[base] = seq + 1
    return f"{base}#{seq}"


_KEEP_TYPES = {
    "ButtonControl",
    "EditControl",
    "DocumentControl",
    "ComboBoxControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "ListItemControl",
    "MenuItemControl",
    "TabItemControl",
    "TreeItemControl",
    "HyperlinkControl",
    "SplitButtonControl",
    "SliderControl",
    "SpinnerControl",
    "TextControl",
}


_scan_limit = ContextVar("automatic_scan_deadline", default=None)


@contextmanager
def automatic_scan(seconds=.65):
    """Bound opportunistic scans between UIA calls. Explicit reads stay unrestricted."""
    until = time.monotonic() + seconds
    outer = _scan_limit.get()
    token = _scan_limit.set(min(outer, until) if outer is not None else until)
    try:
        yield
    finally:
        _scan_limit.reset(token)


def _out_of_time():
    until = _scan_limit.get()
    return until is not None and time.monotonic() >= until


def _is_icon_glyph(text: str) -> bool:
    """过滤 WinUI/Fluent 私有区图标字体（如 \\ue711），避免占满控件树配额与噪声。"""
    s = (text or "").strip()
    if not s:
        return True
    return all(0xE000 <= ord(ch) <= 0xF8FF or ch.isspace() for ch in s)


def _extract_window_tree(
    hwnd: int, max_nodes: int = 260, max_depth: int = 9
) -> tuple[dict[int, dict[str, Any]], dict[str, str], bool]:
    """只遍历目标窗口 UIA 子树，提取精简可交互控件及文本摘要；返回 (elements, sig_map, partial)。"""
    elements: dict[int, dict[str, Any]] = {}
    sig_map: dict[str, str] = {}
    occur_counts: dict[str, int] = {}
    try:
        root = uia.ControlFromHandle(hwnd)
    except Exception:
        return elements, sig_map, True

    visited = 0
    truncated = False
    idx = 0
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        if visited >= max_nodes or _out_of_time():
            truncated = True
            break
        if visited % 16 == 0:
            escape_guard.check()
        ctrl, depth = stack.pop()
        visited += 1
        try:
            ctype = ctrl.ControlTypeName or ""
            name = (ctrl.Name or "").strip()
            rect = ctrl.BoundingRectangle
            w = int(rect.right - rect.left)
            h = int(rect.bottom - rect.top)
            visible = w > 0 and h > 0
            # 跳过纯私有区图标字符的静态文本（保留交互控件与有意义的标签文本）
            if ctype == "TextControl" and _is_icon_glyph(name):
                visible = False
            if visible and (ctype in _KEEP_TYPES) and (name or ctype in ("EditControl", "ComboBoxControl", "SpinnerControl")):
                cx = int(rect.left + rect.right) // 2
                cy = int(rect.top + rect.bottom) // 2
                short_type = ctype.replace("Control", "")
                val_str = ""
                value_len = 0
                value_signature = None
                has_value = None
                if ctype in ("EditControl", "ComboBoxControl", "SpinnerControl"):
                    try:
                        has_value = False
                        vp = None if getattr(ctrl, "IsPassword", False) else ctrl.GetValuePattern()
                        has_value = vp is not None
                        if vp is not None:
                            value = vp.Value or ""
                            val_str = value[:60]
                            value_len = len(value)
                            if value_len > len(val_str):
                                # Local diff key only. Never retain or emit the hidden suffix.
                                value_signature = hash(value)
                    except Exception:
                        pass
                is_enabled = True
                try:
                    raw_en = getattr(ctrl, "IsEnabled", True)
                    if raw_en is not None:
                        is_enabled = bool(raw_en)
                except Exception:
                    pass
                # 身份键不随位置变化，另把编号与中心点纳入签名，避免换页后返回“无变化”。
                key = _stable_element_key(ctrl, short_type, name, occur_counts)
                patterns, states = _detect_patterns(ctrl, has_value=has_value, control_type=ctype)
                is_selected = bool(states.get("selected", False))
                tog_state = states.get("toggle")
                exp_state = states.get("expand")
                flags: list[str] = []
                if value_signature is not None:
                    flags.append(f"val_preview={val_str!r} [TRUNCATED 60/{value_len}; verify full value]")
                elif val_str:
                    flags.append(f"val={val_str!r}")
                if is_selected:
                    flags.append("selected")
                if tog_state == 1:
                    flags.append("checked")
                if not is_enabled:
                    flags.append("disabled")
                flag_str = (" " + " ".join(flags)) if flags else ""
                pat_str = f" [{','.join(patterns)}]" if patterns else ""
                desc = f"[#{idx}] {short_type} {name!r} ({cx},{cy}){flag_str}{pat_str}"
                elements[idx] = {
                    "index": idx,
                    "type": short_type,
                    "name": name,
                    "bounds": (rect.left, rect.top, rect.right, rect.bottom),
                    "x": cx,
                    "y": cy,
                    "value": val_str,
                    "value_truncated": value_signature is not None,
                    "selected": is_selected,
                    "enabled": is_enabled,
                    "toggle": tog_state,
                    "expand": exp_state,
                    "patterns": patterns,
                    "key": key,
                    "desc": desc,
                }
                # 仅以语义属性参与 Diff（不再把瞬态 idx 和细微像素坐标放进签名，彻底消除插入项引起的假 ~50 噪声）
                sig_map[key] = f"{short_type}|{name}|{val_str}|{value_signature}|{1 if is_selected else 0}|{tog_state}|{exp_state}|{1 if is_enabled else 0}"
                idx += 1
            if depth < max_depth:
                if _out_of_time():
                    truncated = True
                    break
                children = ctrl.GetChildren()
                if len(children) > 60:
                    truncated = True
                for child in reversed(children[:60]):
                    stack.append((child, depth + 1))
        except Exception:
            truncated = True
            continue
    return elements, sig_map, truncated


def extract_window_section_text(
    hwnd: int,
    *,
    section: str | None = None,
    until: str | None = None,
    max_nodes: int = 350,
    region: list[int] | None = None,
) -> list[str]:
    """按 UIA 遍历顺序提取目标窗口（或某个章节标题起）的去重可见文本，供 Batch read 原语使用。"""
    elements, _sig, _partial = _extract_window_tree(hwnd, max_nodes=max_nodes, max_depth=11)
    ordered = sorted(elements.values(), key=lambda e: (e["y"] // 8, e["x"]))
    if region is not None:
        rl, rt, rr, rb = region
        ordered = [e for e in ordered if rl <= e["x"] <= rr and rt <= e["y"] <= rb]

    sec_low = (section or "").strip().lower()
    until_low = (until or "").strip().lower()
    collecting = not sec_low
    lines: list[str] = []
    seen: set[str] = set()
    for e in ordered:
        name = (e.get("name") or "").strip()
        val = (e.get("value") or "").strip()
        txt = f"{name}: {val}" if (name and val and val != name) else (name or val)
        if not txt:
            continue
        low = txt.lower()
        if not collecting:
            if sec_low in low:
                collecting = True
            else:
                continue
        elif until_low and until_low in low and lines:
            break
        if txt not in seen:
            seen.add(txt)
            lines.append(txt)
    return lines


def _extract_settled_tree(
    hwnd: int,
    *,
    max_nodes: int = 240,
    wait_settled: bool = False,
    settle_timeout: float = 1.5,
) -> tuple[dict[int, dict[str, Any]], dict[str, str], str, bool]:
    """提取窗口 UIA 树；开启 wait_settled 时按 ~80ms 轮询至连续两帧一致（含空树快速判定）。"""
    elements, sig_map, partial = _extract_window_tree(hwnd, max_nodes=max_nodes)
    if not wait_settled:
        return elements, sig_map, "", partial
    timeout = max(0.0, min(5.0, float(settle_timeout)))
    deadline = time.monotonic() + timeout
    prev_sig = sig_map
    status = "Timeout"
    while time.monotonic() < deadline:
        escape_guard.check()
        end_sleep = min(deadline, time.monotonic() + 0.05)
        while time.monotonic() < end_sleep:
            escape_guard.check()
            time.sleep(0.02)
        if _out_of_time():
            break
        elements, sig_map, partial = _extract_window_tree(hwnd, max_nodes=max_nodes)
        if sig_map == prev_sig and not _out_of_time():
            status = "Empty" if not sig_map else "True"
            break
        prev_sig = sig_map
    return elements, sig_map, status, partial


def capture_window_state_text(
    window: str | None = None,
    *,
    diff: bool = True,
    max_nodes: int = 240,
    wait_settled: bool = False,
    settle_timeout: float = 1.5,
    compact: bool = False,
    update_cache: bool = True,
) -> tuple[str, int, list[int] | None]:
    """抓取目标窗口精简 UIA 树；update_cache=True 时才更新交付给模型的基线与 rev。"""
    global _LAST_HWND, _REV_SEQ
    t0 = time.perf_counter()
    hwnd, title, _ = resolve_window_hwnd(window)
    # 拦截最小化窗口，避免耗时遍历 UIA 树并吐出 (-32000,-32000) 不可点假坐标
    try:
        is_minimized = bool(ctypes.windll.user32.IsIconic(ctypes.c_void_p(int(hwnd))))
    except Exception:
        is_minimized = False
    if is_minimized:
        rev = _LAST_REVS.get(hwnd, 0)
        if update_cache:
            _REV_SEQ += 1
            rev = _REV_SEQ
            _LAST_HWND = hwnd
            _LAST_SURFACE[hwnd] = 0
            _LAST_REVS[hwnd] = rev
            _LAST_ELEMENTS[hwnd] = {}
            _remember_actions(hwnd, title, rev, {}, False)
        dt_ms = (time.perf_counter() - t0) * 1000
        return (
            f"Window={title!r} hwnd={hwnd} rev={rev} [MINIMIZED]\n"
            "[MINIMIZED] 窗口已最小化（坐标不可点击），请先用 Batch ensure_window 或 switch 恢复到前台后再读取。\n"
            f"Elapsed={dt_ms:.0f}ms Region=None",
            hwnd,
            None,
        )
    region = get_window_capture_region(window)
    clamped_max = max(20, min(500, int(max_nodes)))

    active = ctypes.windll.user32.GetForegroundWindow() if update_cache else None
    elements, sig_map, settle_status, partial = _extract_settled_tree(
        hwnd, max_nodes=clamped_max, wait_settled=wait_settled, settle_timeout=settle_timeout
    )
    prev = _LAST_SNAPSHOTS.get(hwnd)
    prev_labels = _LAST_LABELS.get(hwnd, {})
    rev = _LAST_REVS.get(hwnd, 0)
    if update_cache:
        _REV_SEQ += 1
        rev = _REV_SEQ
        _LAST_HWND = hwnd
        _LAST_SURFACE[hwnd] = active if active == ctypes.windll.user32.GetForegroundWindow() else 0
        _LAST_REVS[hwnd] = rev
        _LAST_SNAPSHOTS[hwnd] = sig_map
        _LAST_LABELS[hwnd] = {e["key"]: f"{e['type']} {e['name']!r}" for e in elements.values()}
        _LAST_ELEMENTS[hwnd] = elements
        _remember_actions(hwnd, title, rev, elements, not partial)

    lines: list[str] = []
    partial_tag = " partial=True" if partial else ""
    def priority(e):
        return (not e.get("selected"), e.get("type") not in
                ("Edit", "Spinner", "ComboBox", "TabItem", "ListItem", "MenuItem"))

    if diff and prev is not None:
        added = [e for e in elements.values() if e["key"] not in prev]
        changed = [
            e for e in elements.values() if e["key"] in prev and prev[e["key"]] != sig_map[e["key"]]
        ]
        # Missing from a partial tree is not evidence of removal.
        removed_keys = [] if partial else [k for k in prev if k not in sig_map]
        if partial and not added and not changed:
            lines.append(f"Window={title!r} hwnd={hwnd} rev={rev}{partial_tag} 已扫描部分无新增或修改")
        elif not added and not changed and not removed_keys:
            lines.append(f"Window={title!r} hwnd={hwnd} rev={rev}{partial_tag} Diff=无变化 (共 {len(elements)} 项)")
        else:
            lines.append(
                f"Window={title!r} hwnd={hwnd} rev={rev}{partial_tag} Diff: +{len(added)} ~{len(changed)} -{len(removed_keys)} (共 {len(elements)} 项)"
            )
            if len(added) > 80 or len(changed) > 40 or len(removed_keys) > 25:
                lines.append("[DIFF_TRUNCATED] 部分编号或位置变化未列出，请重新定位或用 WindowState(diff=false)。")
            if len(added) > 80:
                added.sort(key=priority)
            if len(changed) > 40:
                changed.sort(key=priority)
            for e in added[:80]:
                lines.append(f"+ {e['desc']}")
            for e in changed[:40]:
                lines.append(f"~ {e['desc']}")
            for rk in removed_keys[:25]:
                label = prev_labels.get(rk) or rk.split("#")[0].replace("|", " ")
                lines.append(f"- {label}")
    else:
        lines.append(f"Window={title!r} hwnd={hwnd} rev={rev}{partial_tag} Full ({len(elements)} 项)")
        ordered = list(elements.values())
        if len(ordered) > 120:
            ordered.sort(key=priority)
            lines.append("[DIFF_TRUNCATED] 优先列出选中项和编辑控件，剩余项请用具名核对。")
        for e in ordered[:120]:
            lines.append(e["desc"])

    if compact and update_cache and _LAST_SURFACE.get(hwnd) == hwnd and len(lines) > 17:
        # Limit only the rendered list. Keep the full cache and all warnings.
        notices = [line for line in lines[1:] if line.startswith("[DIFF_TRUNCATED]")]
        rows = [line for line in lines[1:] if not line.startswith("[DIFF_TRUNCATED]")]
        if len(rows) > 16:
            if not (diff and prev is not None):
                rows = [e["desc"] for e in sorted(elements.values(), key=priority)]
            lines = [lines[0], *notices, *rows[:16],
                     "[COMPACT] 仅列部分控件，按名称操作。需要完整列表用 WindowState(diff=false)。"]
    if partial:
        lines.append("[PARTIAL_SCAN] 只核对已读到的项目，不能据此判定缺失或全部完成。")
    if _out_of_time():
        lines.append("[SCAN_BUDGET] 自动扫描到时，按需用具名 verify 或 WindowState。")
    if update_cache:
        front = _LAST_SURFACE[hwnd]
        if not front:
            lines.append("[FOCUS_CHANGED] 读取期间前台变化，重新定位后再操作。")
        elif front != hwnd and owned_by(hwnd, front):
            lines.append("[OWNED_POPUP] 所属弹窗在前台，核对后使用最新 click_idx(index,rev)。")
        elif front != hwnd:
            fg_title_hint = _get_window_title(front) if front else ""
            fg_extra = f" 当前前台={fg_title_hint!r} (hwnd={front})。" if fg_title_hint else ""
            lines.append(f"[BACKGROUND] 仅观察。{fg_extra}下一步单独用 switch(name=完整标题) 和 return_state=true，核对新 rev，勿直接按键。")
    dt_ms = (time.perf_counter() - t0) * 1000
    settle_tag = f" Settled={settle_status}" if settle_status else ""
    warning = input_warning(hwnd)
    if warning:
        lines.append(warning)
    lines.append(f"Elapsed={dt_ms:.0f}ms{settle_tag} Region={region}")
    return "\n".join(lines), hwnd, region


def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="WindowState",
        description='Read a window by title, with incremental controls, selected state, revisioned indices and optional inline screenshot. window, diff, wait_settled, include_screenshot, [#idx], rev, Batch.',
        annotations=ToolAnnotations(
            title="WindowState",
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "WindowState-Tool", run_sync_in_thread=False)
    def window_state_tool(
        window: str | None = None,
        diff: bool | str = True,
        include_text: bool | str = True,
        include_screenshot: bool | str = False,
        wait_settled: bool | str = False,
        settle_timeout: float = 1.5,
        max_nodes: int = 240,
        ctx: Context = None,
    ):
        global _LAST_HWND
        # Only the standalone tool starts a new request. Batch snapshot
        # helpers must never clear a stop received during the batch.
        if escape_guard.reset():
            return "[ESC_ABORT] 检测到实体 Esc 急停，本次读取已停止。"
        use_diff = _as_bool(diff, "diff")
        want_text = _as_bool(include_text, "include_text")
        want_shot = _as_bool(include_screenshot, "include_screenshot")
        use_settle = _as_bool(wait_settled, "wait_settled")

        if want_text:
            with automatic_scan(3.25):
                text_out, _hwnd, region = capture_window_state_text(
                    window,
                    diff=use_diff,
                    max_nodes=max_nodes,
                    wait_settled=use_settle,
                    settle_timeout=settle_timeout,
                )
        else:
            t0 = time.perf_counter()
            hwnd, title, _ = resolve_window_hwnd(window)
            _LAST_HWND = hwnd
            region = get_window_capture_region(window) if want_shot else None
            dt_ms = (time.perf_counter() - t0) * 1000
            text_out = f"Window={title!r} hwnd={hwnd}\nElapsed={dt_ms:.0f}ms Region={region}"

            warning = input_warning(hwnd)
            if warning:
                text_out += "\n" + warning
        if not want_shot or not region:
            return text_out

        # 复用 Batch 的自适应 <=8000B 内联压缩器
        from windows_mcp.tools.batch import _encode_image_bytes

        bbox = tuple(region)
        img = ImageGrab.grab(bbox=bbox)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw_png = buf.getvalue()
        encoded, out_fmt, scale_factor, out_size = _encode_image_bytes(
            raw_png, image_format="jpeg", jpeg_quality=75, inline_max_bytes=_DEFAULT_INLINE_MAX_BYTES
        )
        if len(encoded) > _DEFAULT_INLINE_MAX_BYTES:
            return f"{text_out}\nImgOmitted(编码后 {len(encoded)}B 超过硬上限 {_DEFAULT_INLINE_MAX_BYTES}B，请缩小窗口或用局部 region)"
        low_res_warn = (
            f"\n[LOW_RES_PREVIEW] 当前图已缩小 {scale_factor:g} 倍，仅作粗略布局参考，禁止用于文字/数字/颜色/排版验收；"
            "验收细节请传局部 region 或用 Batch(inline_max_bytes=0) 看高清原图。"
            if scale_factor > 2.0
            else ""
        )
        meta = (
            f"\nOrigin=({region[0]},{region[1]}) "
            f"Img={out_fmt.upper()} {out_size[0]}x{out_size[1]} ({len(encoded)}B) "
            f"Scale={scale_factor} Screen=Origin+Pixel*({img.width/out_size[0]:.6g},{img.height/out_size[1]:.6g}) [this image only]"
            + low_res_warn
        )
        return [text_out + meta, Image(data=encoded, format=out_fmt)]
