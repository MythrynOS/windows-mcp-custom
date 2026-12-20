"""WindowState 工具：目标窗口绑定、精简无障碍树、增量 Diff 与窗口级自适应内联截图。

设计灵感来自公开的桌面 Agent 窗口级状态 API：
- 不必手算全屏 region：传入窗口标题子串即可自动锁定 HWND（及同进程可见弹窗/菜单）。
- 默认开启增量 diff（diff=True）：对比上一次抓取结果，只返回新增/消失/变化的控件，
  多页面切换时大幅压缩 token，并一眼看清界面变化。
- 缓存每个窗口最新控件的 [#idx] 索引映射，供 Batch 直接调用 click_idx / set_value。
- include_screenshot=True 时自动只截目标窗口矩形，并自适应压到 <=9.2KB 直内联免 read_file。
"""

from __future__ import annotations

import ctypes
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
from windows_mcp.desktop.utils import as_bool as _as_bool
from windows_mcp.infrastructure import with_analytics

logger = logging.getLogger(__name__)

# 按 HWND 记录上一次窗口树快照与 [#idx] 控件映射
_LAST_SNAPSHOTS: dict[int, dict[str, str]] = {}
_LAST_ELEMENTS: dict[int, dict[int, dict[str, Any]]] = {}
_LAST_HWND: int | None = None

_DEFAULT_INLINE_MAX_BYTES = 9200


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


def resolve_window_hwnd(window: str | None = None) -> tuple[int, str, tuple[int, int, int, int] | None]:
    """查找目标窗口句柄、标题与矩形；省略 window 时返回当前前台窗口。"""
    user32 = ctypes.windll.user32
    if not window or not window.strip():
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            raise RuntimeError("当前没有检测到前台窗口。")
        return hwnd, _get_window_title(hwnd), _get_window_rect(hwnd)

    targets = [p.strip().lower() for p in window.split("|") if p.strip()]
    found: list[tuple[int, str, bool]] = []
    fg = int(user32.GetForegroundWindow() or 0)

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd, _lp):
        h = int(hwnd)
        if user32.IsWindowVisible(h):
            title = _get_window_title(h)
            if title:
                tl = title.lower()
                if any(t in tl for t in targets):
                    found.append((h, title, h == fg))
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    if not found:
        raise RuntimeError(f"未找到标题包含 {window!r} 的可见窗口。")
    # 优先选当前前台窗口，其次选非最小化窗口
    found.sort(key=lambda item: (0 if item[2] else 1, 0 if not user32.IsIconic(item[0]) else 1))
    hwnd, title, _ = found[0]
    return hwnd, title, _get_window_rect(hwnd)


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


def get_cached_element(index: int, window: str | None = None) -> dict[str, Any] | None:
    """获取最近一次 WindowState 缓存的 [#index] 控件信息（供 Batch click_idx/set_value 使用）。"""
    hwnd = _LAST_HWND
    if window:
        try:
            hwnd, _, _ = resolve_window_hwnd(window)
        except Exception:
            pass
    if hwnd is None:
        return None
    table = _LAST_ELEMENTS.get(hwnd)
    if not table:
        return None
    return table.get(int(index))


def _detect_patterns(ctrl: Any) -> list[str]:
    tags: list[str] = []
    for attr, label in (
        ("GetInvokePattern", "inv"),
        ("GetValuePattern", "val"),
        ("GetExpandCollapsePattern", "exp"),
        ("GetTogglePattern", "tog"),
    ):
        try:
            fn = getattr(ctrl, attr, None)
            if fn and fn() is not None:
                tags.append(label)
        except Exception:
            continue
    return tags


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
    "TextControl",
}


def _extract_window_tree(hwnd: int, max_nodes: int = 260, max_depth: int = 9) -> tuple[dict[int, dict[str, Any]], dict[str, str]]:
    """只遍历目标窗口 UIA 子树，提取精简可交互控件及文本摘要。"""
    elements: dict[int, dict[str, Any]] = {}
    sig_map: dict[str, str] = {}
    try:
        root = uia.ControlFromHandle(hwnd)
    except Exception:
        return elements, sig_map

    visited = 0
    idx = 0
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack and visited < max_nodes:
        ctrl, depth = stack.pop()
        visited += 1
        try:
            ctype = ctrl.ControlTypeName or ""
            name = (ctrl.Name or "").strip()
            rect = ctrl.BoundingRectangle
            w = int(rect.right - rect.left)
            h = int(rect.bottom - rect.top)
            visible = w > 0 and h > 0
            if visible and (ctype in _KEEP_TYPES) and (name or ctype in ("EditControl", "ComboBoxControl")):
                cx = int(rect.left + rect.right) // 2
                cy = int(rect.top + rect.bottom) // 2
                short_type = ctype.replace("Control", "")
                val_str = ""
                if ctype in ("EditControl", "ComboBoxControl"):
                    try:
                        vp = ctrl.GetValuePattern()
                        if vp is not None:
                            val_str = (vp.Value or "").strip()[:60]
                    except Exception:
                        pass
                # 签名按 类型+名称+粗略位置，避免微小抖动造成假 diff
                key = f"{short_type}|{name}|{cx // 16}|{cy // 16}"
                line_val = f" val={val_str!r}" if val_str else ""
                patterns = _detect_patterns(ctrl)
                pat_str = f" [{','.join(patterns)}]" if patterns else ""
                desc = f"[#{idx}] {short_type} {name!r} ({cx},{cy}){line_val}{pat_str}"
                elements[idx] = {
                    "index": idx,
                    "type": short_type,
                    "name": name,
                    "x": cx,
                    "y": cy,
                    "value": val_str,
                    "patterns": patterns,
                    "key": key,
                    "desc": desc,
                }
                sig_map[key] = f"{short_type}|{name}|{val_str}"
                idx += 1
            if depth < max_depth:
                children = ctrl.GetChildren()
                for child in reversed(children[:60]):
                    stack.append((child, depth + 1))
        except Exception:
            continue
    return elements, sig_map


def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="WindowState",
        description=(
            "按窗口获取精简 UIA 控件树（支持增量 diff，类似 Codex Window API），"
            "可选同时截该窗口局部自适应 <=9.2KB 内联图（免 read_file、免手算全屏 region）。"
            "返回的 [#idx] 可直接在 Batch 的 click_idx / set_value 中按编号调用。"
        ),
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
        max_nodes: int = 240,
        ctx: Context = None,
    ):
        global _LAST_HWND
        use_diff = _as_bool(diff, "diff")
        want_text = _as_bool(include_text, "include_text")
        want_shot = _as_bool(include_screenshot, "include_screenshot")

        t0 = time.perf_counter()
        hwnd, title, _ = resolve_window_hwnd(window)
        _LAST_HWND = hwnd

        lines: list[str] = []
        region = get_window_capture_region(window) if (want_shot or want_text) else None

        if want_text:
            elements, sig_map = _extract_window_tree(hwnd, max_nodes=max(20, min(500, int(max_nodes))))
            prev = _LAST_SNAPSHOTS.get(hwnd)
            _LAST_SNAPSHOTS[hwnd] = sig_map
            _LAST_ELEMENTS[hwnd] = elements

            if use_diff and prev is not None:
                added = [e for e in elements.values() if e["key"] not in prev]
                changed = [
                    e for e in elements.values() if e["key"] in prev and prev[e["key"]] != sig_map[e["key"]]
                ]
                removed_keys = [k for k in prev if k not in sig_map]
                if not added and not changed and not removed_keys:
                    lines.append(f"Window={title!r} hwnd={hwnd} Diff=无变化 (共 {len(elements)} 项)")
                else:
                    lines.append(
                        f"Window={title!r} hwnd={hwnd} Diff: +{len(added)} ~{len(changed)} -{len(removed_keys)} (共 {len(elements)} 项)"
                    )
                    for e in added[:80]:
                        lines.append(f"+ {e['desc']}")
                    for e in changed[:40]:
                        lines.append(f"~ {e['desc']}")
                    for rk in removed_keys[:25]:
                        parts = rk.split("|")
                        lines.append(f"- {parts[0]} {parts[1]!r}")
            else:
                lines.append(f"Window={title!r} hwnd={hwnd} Full ({len(elements)} 项)")
                for e in list(elements.values())[:120]:
                    lines.append(e["desc"])
        else:
            lines.append(f"Window={title!r} hwnd={hwnd}")

        dt_ms = (time.perf_counter() - t0) * 1000
        lines.append(f"Elapsed={dt_ms:.0f}ms Region={region}")
        text_out = "\n".join(lines)

        if not want_shot or not region:
            return text_out

        # 复用 Batch 的自适应 <=9.2KB 内联压缩器
        from windows_mcp.tools.batch import _encode_image_bytes

        bbox = tuple(region)
        img = ImageGrab.grab(bbox=bbox)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        raw_png = buf.getvalue()
        encoded, out_fmt, scale_factor, out_size = _encode_image_bytes(
            raw_png, image_format="jpeg", jpeg_quality=75, inline_max_bytes=_DEFAULT_INLINE_MAX_BYTES
        )
        meta = (
            f"\nOrigin=({region[0]},{region[1]}) "
            f"Img={out_fmt.upper()} {out_size[0]}x{out_size[1]} ({len(encoded)}B) "
            f"Scale={scale_factor}"
        )
        return [text_out + meta, Image(data=encoded, format=out_fmt)]
