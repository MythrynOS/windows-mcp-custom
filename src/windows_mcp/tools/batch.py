"""Batch 工具：单次 MCP 调用按顺序执行多步桌面操作，兼顾极速、省额度与稳定性。

设计原则（个人私有增强模块，尽量零侵入上游代码）：
- 单次调用可顺序执行最多 100 步：
  基础动作：click / click_text / wait_text / click_idx / drag / move / type / paste / shortcut / scroll / wait / switch
  UIA 原生直调：invoke_text / expand_text / set_value（优先 1ms Pattern 直调，失败自动回落 click_text / paste）
  轻量流程控制：if_text / while_not_text（有界嵌套深度 2，循环上限 20，全程受 Esc 急停保护）
- 传入 `window`（如 `"设置"` 或 `"微信|Weixin"`）时：
  若未显式传 `expect_window` 则默认用 `window` 防误点；
  若 `screenshot_after=True` 且未传 `region`，自动锁定目标窗口及同进程可见弹窗/菜单矩形；
  单步文字定位也优先在该窗口 UIA 子树和矩形内查找，更快更稳。
- `click_text` 与 `wait_text` 采用“UIA 控件名优先 + Windows 自带离线中文 OCR 兜底”，
  抗窗口移动/缩放/弹窗改标题，大幅砍掉“截图→肉眼猜坐标→再点”的 LLM 往返。
- 协作模式用物理键盘事件识别 `Esc` 急停：执行途中按下 Esc 立即松开按键并中止，
  返回 `[ESC_ABORT]`；合成 Esc 释放时处理按键历史，保留实体急停。
- `op` 同时兼容别名 `action`，减少 LLM 拼写失误导致的重试轮次。
- `expect_window` 支持单个字符串、`"a|b"` 或字符串数组（如 `["微信", "Weixin"]`），
  解决部分软件弹窗改标题导致的误拦截，同时失焦立即中止防误点。
- `paste` 专治微信等自绘输入控件 `clear=True` 失效或输入法吞字问题（自动保存并恢复原剪贴板）。
- `screenshot_after=True` 默认启用自适应 JPEG 内联压缩（`inline_max_bytes=8000`），
  稳稳卡在 Antigravity 宿主 ~10 KB 图片内联阈值以下，避免图被落盘而多跑一轮 `read_file`！
  传 `inline_max_bytes=0` 或 `image_format="png"` 可关闭自适应压缩获取原图。
- 返回精简元数据文本（不再输出冗长 Desktop/Window 占位信息），进一步节省 token。
"""

from __future__ import annotations

import ctypes
import io
import json
import logging
import os
import time
from typing import Any

from fastmcp import Context
from fastmcp.utilities.types import Image
from mcp.types import ToolAnnotations
from PIL import Image as PILImage

from windows_mcp import uia
from windows_mcp.desktop.window_scope import activation_target, menu_of, owned_by, owned_list_window, surface_title
from windows_mcp.desktop import independent_pointer as pointer_ops
from windows_mcp.desktop.window_scope import dialog_parent, returned_to_owner, passive_menu
from windows_mcp.desktop.independent_pointer import _check_selection, _cooperating, click as _virtual_click
from windows_mcp.tools.grid import GridUnavailable, grid_action, grid_text, pending_cells, selection_bounds, validate_grid_step, worksheet
from windows_mcp.desktop import activity, control_overlay, recipes as recipe_store, vision_cerebellum
from windows_mcp.desktop.control import ControlBlocked, get_controller
from windows_mcp.desktop.screenshot_file import save_screenshot
from windows_mcp.desktop.window_access import input_warning, request_pointer, session_request
from windows_mcp.desktop.text_finder import (
    ActionUncertain,
    EscapeAbortedError,
    escape_guard,
    find_all_text,
    find_ocr_lines,
    find_text,
    uia_action_by_point,
    uia_action_by_text,
)
from windows_mcp.desktop.utils import as_bool as _as_bool
from windows_mcp.desktop.utils import as_int_list as _as_int_list
from windows_mcp.infrastructure import with_analytics
from windows_mcp.tools._snapshot_helpers import (
    _as_region,
    _image_origin,
    capture_desktop_state,
)
from windows_mcp.tools.window_state import (
    automatic_scan,
    capture_window_state_text,
    extract_window_section_text,
    find_matching_windows,
    get_cached_element,
    refreshed_button,
    pending_button,
    disabled_index,
    popup_action,
    popup_list_item,
    numeric_target,
    get_window_capture_region,
    resolve_window_hwnd,
)

logger = logging.getLogger(__name__)

_MAX_BATCH_STEPS = 100
_MAX_NESTED_STEPS = 30
_MAX_TOTAL_OPS = 200
_MAX_CONTROL_DEPTH = 2
_MAX_WHILE_ITERS = 20
_DEFAULT_WAIT_AFTER = 0.12
_MAX_WAIT_SECONDS = 30.0
# 默认 ~64KB 清晰预览图（优先 1920->960 即 Scale=2.0 整数倍率，坐标换算零误差），高清终审传 inline_max_bytes=0
_DEFAULT_INLINE_MAX_BYTES = 65536
_SPLASH_TITLE_MARKERS = ("正在打开", "正在启动", "opening", "starting", "loading")


def _same_app(h1: int | None, h2: int | None) -> bool:
    """判断两个顶层句柄是否属于同一应用进程（同窗口、父子附属、或同 PID 菜单/调色板/浮层）。"""
    if not h1 or not h2:
        return False
    if h1 == h2:
        return True
    try:
        if owned_by(h1, h2) or owned_by(h2, h1):
            return True
    except Exception:
        pass
    p1 = pointer_ops._hwnd_pid(h1)
    p2 = pointer_ops._hwnd_pid(h2)
    return bool(p1 and p2 and p1 == p2)


def _is_splash_title(title: str | None) -> bool:
    """识别 Office 等重型软件启动阶段的短暂闪屏窗口，避免过早绑定闪屏。"""
    low = (title or "").strip().lower()
    return bool(low and any(m in low for m in _SPLASH_TITLE_MARKERS))


def _expand_cell_range(expr: str, max_cells: int = 64) -> list[str]:
    """将 'A1:H8' 或单格 'A1' 展开为单元格地址列表，超过上限时报错提示缩小范围。"""
    from windows_mcp.tools.grid import address, _cell_name
    raw = expr.strip()
    if ":" not in raw:
        address(raw)
        return [raw.upper()]
    parts = [p.strip() for p in raw.split(":")]
    if len(parts) != 2:
        raise ValueError(f"无效单元格范围: {expr!r}")
    r1, c1 = address(parts[0])
    r2, c2 = address(parts[1])
    if r2 < r1 or c2 < c1:
        raise ValueError(f"单元格范围应从左上到右下: {expr!r}")
    total = (r2 - r1 + 1) * (c2 - c1 + 1)
    if total > max_cells:
        raise ValueError(f"read_cells 范围 {expr!r} 共 {total} 格，超过单次上限 {max_cells} 格，请缩小范围。")
    return [_cell_name(r, c) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]
_EDITABLE_CONTROL_TYPES = ("EditControl", "ComboBoxControl", "DocumentControl", "SpinnerControl")
_DECOR_READ_TOKENS = {"复制", "已复制", "已复制 ✓", "copy", "copied", "copied ✓"}
_SHELL_WINDOW_CLASSES = {
    "Shell_TrayWnd",
    "Progman",
    "WorkerW",
    "NotifyIconOverflowWindow",
    "Windows.UI.Core.CoreWindow",
    "MultitaskingViewFrame",
}


_LAUNCH_CATALOG_CACHE: dict[str, str] = {}
_LAUNCH_CATALOG_TS: float = 0.0
_LAUNCH_CATALOG_TTL = 120.0


def _fast_launch_app(desktop: Any, name: str) -> bool:
    """利用缓存的开始菜单目录 + 原生 os.startfile 极速启动应用，避开 3 次 PowerShell 与 10s UIA 阻塞。"""
    global _LAUNCH_CATALOG_TS
    if not callable(getattr(type(desktop), "_launch_catalog", None)):
        return False
    low = name.strip().lower()
    if not low:
        return False
    now = time.monotonic()
    if (now - _LAUNCH_CATALOG_TS) > _LAUNCH_CATALOG_TTL or low not in _LAUNCH_CATALOG_CACHE:
        try:
            fresh = desktop._launch_catalog(name) or {}
            if isinstance(fresh, dict) and fresh:
                _LAUNCH_CATALOG_CACHE.update(fresh)
                _LAUNCH_CATALOG_TS = now
        except Exception:
            return False
    if not _LAUNCH_CATALOG_CACHE:
        return False
    appid = _LAUNCH_CATALOG_CACHE.get(low)
    if appid is None:
        try:
            from rapidfuzz import process as rf_process
            matched = rf_process.extractOne(low, _LAUNCH_CATALOG_CACHE.keys(), score_cutoff=70)
            if matched:
                appid = _LAUNCH_CATALOG_CACHE.get(matched[0])
        except Exception:
            appid = None
    if not appid:
        return False
    try:
        if os.path.exists(appid) or "\\" in appid:
            from windows_mcp.desktop.utils import resolve_known_folder_guid_path
            target_path = resolve_known_folder_guid_path(appid)
            os.startfile(target_path)
        else:
            os.startfile(f"shell:AppsFolder\\{appid}")
        return True
    except Exception:
        return False


def _visible_top_hwnds() -> set[int]:
    """快照当前所有可见顶层窗口句柄，用于 ensure_window(launch=True) 快速识别新启动窗口。"""
    result: set[int] = set()
    try:
        gw = pointer_ops.win32gui
        def _cb(hwnd, _):
            try:
                if gw.IsWindowVisible(hwnd) and gw.GetWindowText(hwnd):
                    result.add(int(hwnd))
            except Exception:
                pass
            return True
        gw.EnumWindows(_cb, None)
    except Exception:
        pass
    return result


def _is_shell_window(hwnd: int) -> bool:
    try:
        cls = pointer_ops.win32gui.GetClassName(hwnd)
        return cls in _SHELL_WINDOW_CLASSES
    except Exception:
        return False


def _is_icon_only_line(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    has_char = False
    for ch in stripped:
        if ch.isspace():
            continue
        has_char = True
        if not (0xE000 <= ord(ch) <= 0xF8FF):
            return False
    return has_char


def _has_meaningful_section_content(lines: list[str], section: str | None) -> bool:
    """判断章节提取结果是否包含实质内容（排除纯标题、图标字形与复制按钮等噪声）。"""
    if not lines:
        return False
    if not section:
        return any(not _is_icon_only_line(ln) for ln in lines)
    sec_norm = section.strip().lower()
    for ln in lines:
        s = ln.strip()
        if not s or _is_icon_only_line(s):
            continue
        low = s.lower()
        if low == sec_norm or low in _DECOR_READ_TOKENS:
            continue
        return True
    return False


_BatchYield = pointer_ops.PointerStop


def _charge_op(ctx_cfg: dict[str, Any], count: int = 1) -> None:
    """共享总动作预算计数器，防止嵌套循环展开出海量动作。"""
    if not ctx_cfg:
        return
    used = int(ctx_cfg.get("ops_used", 0)) + count
    limit = int(ctx_cfg.get("ops_limit", _MAX_TOTAL_OPS))
    ctx_cfg["ops_used"] = used
    if used > limit:
        raise RuntimeError(f"超出单批次总动作预算上限 ({limit} 次)，已自动停止。")


def _aliases(item):
    """Normalise only unambiguous aliases. Never infer missing targets or text."""
    op_aliases = {
        "hotkey": "shortcut",
        "press": "shortcut",
        "key": "shortcut",
        "sleep": "wait",
    }
    if item["op"] in op_aliases:
        item["op"] = op_aliases[item["op"]]
    elif item["op"] in ("double_click", "dblclick"):
        item["op"] = "click"
        item.setdefault("clicks", 2)
    elif item["op"] == "right_click":
        item["op"] = "click"
        item.setdefault("button", "right")
    op = item["op"]
    # 兼容 x, y 分离写法（如 {"op":"click","x":100,"y":200}）
    if op in ("click", "move", "scroll", "type", "paste", "hover") and "loc" not in item and "x" in item and "y" in item:
        item["loc"] = [item.pop("x"), item.pop("y")]
    # drag 兼容常见自然写法：from/start -> from_loc，to/end/end_loc -> loc；若同时传 loc 和 to，自动视 loc 为起点
    if op == "drag":
        end_key = next((k for k in ("to", "end", "end_loc") if k in item), None)
        start_key = next((k for k in ("from_loc", "from", "start", "start_loc") if k in item), None)
        if end_key is not None:
            if start_key is None and "loc" in item:
                item["from_loc"] = item.pop("loc")
            item["loc"] = item.pop(end_key)
        if start_key is not None and start_key != "from_loc":
            item["from_loc"] = item.pop(start_key)
    # type 未传 loc 时平滑转为当前焦点 paste，避免弱模型频繁被“缺 loc”打回
    if op == "type" and item.get("loc") is None and "text" in item:
        item["op"] = op = "paste"
    if op == "visual_click" and "target" not in item and "text" in item:
        item["target"] = item.pop("text")
    if op == "visual_check" and "question" not in item:
        for alt_q in ("text", "prompt", "expect"):
            if alt_q in item:
                item["question"] = item.pop(alt_q)
                break
    names = {
        "shortcut": ("shortcut", "keys", "sequence", "key"),
        "ensure_window": ("name", "title", "app"),
        "switch": ("name", "title"),
        "maximize_window": ("name", "title"),
        "select_cell": ("cell", "range", "address"),
        "paste_grid": ("rows", "data"),
        "read_cells": ("cells", "addresses"),
        "wait": ("duration", "seconds"),
    }.get(op)
    if names:
        supplied = [k for k in names if k in item]
        if supplied:
            value = item[supplied[0]]
            if any(item[k] != value for k in supplied[1:]):
                raise ValueError(f"{op} 参数冲突，请仅传 {names[0]}。")
            for k in supplied:
                item.pop(k)
            item[names[0]] = value
    if op == "shortcut" and isinstance(item.get("shortcut"), str):
        raw = item["shortcut"]
        if "," in raw and raw.strip() != "," and not raw.rstrip().endswith("+,"):
            item["shortcut"] = [k.strip() for k in raw.split(",")]
    if op == "paste_grid":
        # 兼容常见无歧义别名：cell / address / range -> start（避免因字段名微差打回整批）
        if "start" not in item:
            for alt_key in ("cell", "address", "range"):
                if alt_key in item:
                    raw_start = str(item.pop(alt_key)).strip()
                    item["start"] = raw_start.split(":")[0].strip() if ":" in raw_start else raw_start
                    break
        if "pad_rows" in item:
            pad = _as_bool(item.pop("pad_rows"), "pad_rows")
            rows = item.get("rows")
            if pad and isinstance(rows, list) and 0 < len(rows) <= 1000 and all(isinstance(r, list) for r in rows):
                width = max(map(len, rows))
                if width <= 256 and width * len(rows) <= 10000:
                    item["rows"] = [r + [None] * (width - len(r)) for r in rows]
    if op == "read_cells":
        # 兼容 range="A1:H8" 或 cells="A1:H8" 自动展开（不超过 64 格）
        if "range" in item and "cells" not in item:
            rng = item.pop("range")
            if isinstance(rng, str) and rng.strip():
                item["cells"] = _expand_cell_range(rng)
        elif isinstance(item.get("cells"), str) and item["cells"].strip():
            item["cells"] = _expand_cell_range(item["cells"])
    if op in ("ensure_window", "switch", "maximize_window") and "name" not in item and "window" in item:
        item["name"] = item["window"]


def _chords(step):
    from windows_mcp.desktop.service import _shortcut_to_vks, _MODIFIER_VKS

    value = step.get("shortcut")
    seq = value if isinstance(value, list) else [value]
    if not 1 <= len(seq) <= 16 or any(not isinstance(k, str) or not k.strip() for k in seq):
        raise ValueError("shortcut 需要快捷键字符串或 1–16 个连续组合键，如 [\"alt+f\",\"a\"]。")
    seq = [k.strip() for k in seq]
    # ["alt", "h", "f", "c"] -> ["alt+h", "f", "c"]，避免单独发 alt 延迟把后续字母误打进单元格
    if len(seq) >= 2 and seq[0].lower() == "alt" and len(seq[1]) == 1 and seq[1].isalnum():
        seq = [f"alt+{seq[1]}", *seq[2:]]
    if len(seq) > 1 and all(k.lower() in _MODIFIER_VKS for k in seq[:-1]) and seq[-1].lower() not in _MODIFIER_VKS:
        seq = ["+".join(seq)]
    for k in seq:
        if len(k) > 96 or k.count("+") > 7:
            raise ValueError("单个组合键过长，请用 keys 数组。")
        _shortcut_to_vks(k)
    return seq


def _document_title(name):
    import re
    return bool(re.search(r"\s[-—–·|]\s|\.[^\s.]{1,10}$", name)) and not name.lower().endswith(".exe")


def _observe_modal(owner, parent, title):
    # Wait for proof of ownership before inspecting any dialog.
    for attempt in range(24):
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        fg = _foreground_root()
        if fg != parent and fg:
            # During creation a modal HWND may still be disabled. Poll ownership
            # only; no UIA calls against unrelated foregrounds and no input.
            if _expected_dialog(parent, title) and _foreground_root() == fg:
                return fg
        _sleep_interruptible(.025)
    return None


def _expected_dialog(parent, title):
    hwnd = _foreground_root()
    return (hwnd and hwnd != parent and owned_by(parent, hwnd)
            and not input_warning(hwnd) and surface_title(hwnd) == title
            and hwnd == _foreground_root())


def _blocking_dialog(parent):
    """Report only a confirmed owned prompt. Never choose a response."""
    if not parent:
        return None
    fg = _foreground_root()
    if not fg or fg == parent or not owned_by(parent, fg) or input_warning(fg):
        return None
    from windows_mcp.tools.window_state import _extract_window_tree
    title = surface_title(fg)
    with automatic_scan(.3):
        items, _, _ = _extract_window_tree(fg, max_nodes=24)
    labels = [e["name"][:32] for e in items.values()
              if e["type"] == "Button" and e["enabled"] and e["name"]][:5]
    escape_guard.check()
    if fg == _foreground_root() and owned_by(parent, fg):
        return (f"[COMMIT_BLOCKED] [OWNED_POPUP] 出现所属弹窗 {title!r}，按钮 {labels!r}。"
                "提交未核实。请先读取提示，勿自动确认、覆盖或重发。")
    return None


# Blind input ops must never be dispatched while a modal dialog blocks the
# bound window: the keystrokes/paste land in the dialog instead (sparkline
# incident). Named-control ops (click_text/visual_click/invoke_text/fill/
# activate/verify) search the foreground surface and fail cleanly when the
# target is not in the dialog, so they stay allowed for handling the dialog.
_BLIND_INPUT_OPS = frozenset({
    "shortcut", "type", "paste", "paste_grid", "select_cell", "read_cells",
    "click", "click_idx", "drag", "scroll", "move", "set_value", "set_number",
    "point", "graphic", "hover", "click_template",
})


def _modal_dialog(parent, fg):
    """Return the modal dialog title blocking `parent`, or None.

    Modal proof: fg is an owned popup of parent and either parent is
    disabled (classic modal) or fg is a #32770 dialog class. Menus, color
    palettes and dropdowns never disable the parent and are not #32770,
    so they are not reported.
    """
    if not parent or not fg or fg == parent:
        return None
    try:
        if not owned_by(parent, fg) or menu_of(parent, fg):
            return None
        api = ctypes.windll.user32
        cls_buf = ctypes.create_unicode_buffer(256)
        api.GetClassNameW(fg, cls_buf, 256)
        if api.IsWindowEnabled(parent) and cls_buf.value != "#32770":
            return None
        return surface_title(fg) or cls_buf.value or "(无标题对话框)"
    except Exception:
        return None


def _modal_block(cfg, step, idx, parent, fg):
    """[MODAL_DIALOG] reason if this step must not dispatch, else None."""
    if step["op"] not in _BLIND_INPUT_OPS:
        return None
    if step.get("allow_dialog") is True:
        return None
    title = _modal_dialog(parent, fg)
    if title is None:
        return None
    child = step.get("window")
    if child and child == title:
        return None
    bound = cfg.get("bound_dialog")
    if bound and bound[1] == fg:
        return None
    return (f"[MODAL_DIALOG] 第 {idx} 步 ({step['op']}) 未派发：模态对话框 {title!r} "
            f"正在阻塞绑定窗口，已完成 {idx - 1} 步。先处理对话框：具名控件步"
            f"(click_text/visual_click/invoke_text)可直接点对话框内控件；盲输入步"
            f"(shortcut/type/paste/select_cell 等)需标 allow_dialog=true 或 "
            f"window={title!r} 才放行。勿继续向主窗口派发输入。")


def _skip_state_invalid(cfg, step):
    """After an on_error=skip, verify foreground still belongs to the bound
    app before dispatching the next step; return a reason or None."""
    if not cfg.pop("skip_pending_state_check", None):
        return None
    if step["op"] in ("switch", "ensure_window", "await_window",
                      "maximize_window", "wait"):
        return None
    bound = cfg.get("last_input_hwnd")
    if not bound:
        root = cfg.get("default_window")
        if root:
            matches = find_matching_windows(root)
            if len(matches) == 1:
                bound = matches[0]["hwnd"]
    if not bound:
        return None
    fg = _foreground_root()
    if fg and not _same_app(bound, fg):
        return (f"[SKIP_STATE_INVALID] 上一步 on_error=skip 后前台已切至其他程序"
                f"({surface_title(fg)!r})，与绑定窗口不一致，整批暂停未派发本步。"
                f"先核对最新状态再决定，不要在错误状态下继续。")
    return None


def _await_window(owner, name, timeout, check=None, parent=None, *, owned=False):
    """Read-only. Never launch a window title, steal focus or replay an open."""
    deadline = time.monotonic() + min(_MAX_WAIT_SECONDS, timeout)
    epoch = getattr(owner, "interaction_epoch", None)
    for attempt in range(110):
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        if getattr(owner, "interaction_epoch", None) != epoch:
            raise _BatchYield("[RECHECK_TARGET] 等待时发生用户交互，未发输入。")
        matches = find_matching_windows(name)
        if len(matches) > 1:
            raise _BatchYield("[WINDOW_AMBIGUOUS] 多个匹配，请用完整标题。未发输入。")
        if matches:
            m = matches[0]
            hwnd = m["hwnd"]
            if not m.get("iconic") and hwnd == _foreground_root():
                if owned and not owned_by(parent, hwnd):
                    if time.monotonic() >= deadline:
                        raise _BatchYield("[WINDOW_UNVERIFIED] 无法确认弹窗归属，未输入。")
                    _sleep_interruptible(.025)
                    continue
                if check and m["title"] != name:
                    raise _BatchYield("[WINDOW_UNVERIFIED] 完整标题不符，未读取控件。先查准确标题。")
                warning = input_warning(hwnd)
                if warning:
                    raise _BatchYield(warning)
                owner.checkpoint_current()
                if _foreground_root() == hwnd:
                    if check:
                        # A cross-window assertion is strictly read-only and shares
                        # the original deadline. Never infer intent from a substring.
                        probe = dict(check, op="verify", timeout=min(5., max(0., deadline-time.monotonic())))
                        try:
                            pointer_ops.field_action(owner, hwnd, probe, _sleep_interruptible)
                        except pointer_ops.PointerStop as exc:
                            raise _BatchYield(f"[WINDOW_UNVERIFIED] 已见目标，控件未核实。{exc}") from exc
                        current = find_matching_windows(name)
                        if (len(current) != 1 or current[0]["hwnd"] != hwnd
                                or current[0]["title"] != name or _foreground_root() != hwnd
                                or input_warning(hwnd)):
                            raise _BatchYield("[WINDOW_UNVERIFIED] 核对时窗口发生变化，勿重复打开。")
                    escape_guard.check()
                    owner.checkpoint_current()
                    if getattr(owner, "interaction_epoch", None) != epoch:
                        raise _BatchYield("[RECHECK_TARGET] 观察期间发生交互，请重新确认。")
                    if owned:
                        if not owned_by(parent, hwnd):
                            raise _BatchYield("[WINDOW_UNVERIFIED] 弹窗归属已变化。")
                        return m["title"], hwnd
                    return m["title"]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        _sleep_interruptible(min(remaining, .04 if attempt < 5 else .1))
    if owned:
        raise _BatchYield("[WINDOW_UNVERIFIED] 未确认预期所属窗口。只检查当前弹窗，不要重复打开。")
    if message := _blocking_dialog(parent):
        raise _BatchYield(message)
    raise _BatchYield("[WINDOW_NOT_READY] 目标未成为唯一可见前台。未启动或再次打开。"
                      "先查窗口和弹窗；若仅选中文件，核对后使用打开命令。")


def _parse_steps(
    value: list[dict[str, Any]] | str,
    *,
    allow_empty: bool = False,
    max_steps: int = _MAX_BATCH_STEPS,
) -> list[dict[str, Any]]:
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, list) or (not allow_empty and not parsed):
        raise ValueError("steps 必须是非空数组，每项为包含 'op'（或别名 'action'）的对象。")
    if len(parsed) > max_steps:
        raise ValueError(f"steps 数量不能超过 {max_steps} 步，当前为 {len(parsed)} 步。")
    normalized: list[dict[str, Any]] = []
    for idx, step in enumerate(parsed):
        if not isinstance(step, dict):
            raise ValueError(f"第 {idx + 1} 步格式无效：必须是对象。")
        op_raw = step.get("op")
        if op_raw is None:
            op_raw = step.get("action")
        if not isinstance(op_raw, str) or not op_raw.strip():
            raise ValueError(f"第 {idx + 1} 步格式无效：缺少字符串 'op'（或 'action'）。")
        item = dict(step)
        item["op"] = op_raw.strip().lower()
        _aliases(item)
        normalized.append(item)
    return normalized


def _validate_input_steps(steps: list[dict[str, Any]], depth: int = 0) -> None:
    """Validate after recipe substitution, before a preceding click or shortcut can run."""
    for i, step in enumerate(steps, 1):
        op = step["op"]
        if op in ("if_text", "while_not_text"):
            if depth >= _MAX_CONTROL_DEPTH:
                raise ValueError(f"流程控制嵌套深度超过上限 {_MAX_CONTROL_DEPTH}。")
            for key in (("then", "else") if op == "if_text" else ("steps",)):
                if step.get(key):
                    nested = _parse_steps(step[key], max_steps=_MAX_NESTED_STEPS)
                    _validate_input_steps(nested, depth + 1)
        if op == "await_window":
            bridge = step.get("owned") is True
            if bridge:
                tail = steps[i:]
                if (depth or i != 2 or steps[0]["op"] != "shortcut" or "window" in steps[0]
                        or steps[0].get("close_menu")
                        or len(_chords(steps[0])) != 1
                        or not step.get("check") or not tail or len(tail) > 12
                        or any("window" in action for action in tail)):
                    raise ValueError("owned 需要窗口快捷键、完整弹窗名和 check，后接具名操作。")
                for pos, action in enumerate(tail):
                    if action["op"] in ("verify", "fill", "activate"):
                        continue
                    if action["op"] == "await_window" and pos == len(tail)-1 and pos:
                        continue
                    if (action["op"] == "shortcut" and _chords(action) in (["enter"], ["esc"])
                            and (pos == len(tail)-1 or
                                 (pos == len(tail)-2 and tail[-1]["op"] == "await_window"))):
                        continue
                    raise ValueError("owned 弹窗只允许具名表单操作、末尾 enter/esc 或最终窗口核验。")
            if (depth or (i != len(steps) and not bridge) or not isinstance(step.get("name"), str)
                    or not step["name"].strip() or "|" in step["name"]
                    or set(step) - ({"op","name","timeout","check","owned"} if bridge
                                    else {"op","name","timeout","check"})):
                raise ValueError("await_window(name) 放在批末；跨入所属弹窗需 owned=true 和 check。")
            _parse_wait(step.get("timeout"), 2.5)
            if "check" in step:
                check = step["check"]
                if (not isinstance(check, dict) or not check
                        or set(check) - {"role","text","selected","value"}):
                    raise ValueError("await_window.check 只接受只读 verify 字段。")
                _validate_input_steps([dict(check, op="verify")], depth+1)
        if op in ("capture_template", "click_template", "wait_template", "hover"):
            _validate_template_step(step, i)
        if op == "wait":
            _parse_wait(step.get("duration"), 0.2)
        if op == "ensure_window" and "timeout" in step:
            _parse_wait(step["timeout"])
        if op == "shortcut":
            keys = _chords(step)
            if "close_menu" in step and (type(step["close_menu"]) is not bool
                    or keys[-1].lower() not in ("enter", "return")):
                raise ValueError("close_menu 仅支持以 Enter 结束的菜单序列和布尔值。")
            if "interval" in step and not 0.025 <= _parse_wait(step["interval"]) <= 0.5:
                raise ValueError("shortcut.interval 需要 0.025 到 0.5 秒。")
        if "on_error" in step and step["on_error"] not in ("skip", "abort"):
            raise ValueError(f"第 {i} 步 on_error 仅支持 'skip' 或 'abort'。")
        if "allow_dialog" in step and type(step["allow_dialog"]) is not bool:
            raise ValueError(f"第 {i} 步 allow_dialog 仅支持布尔值。")
        if "window" in step and not (isinstance(step["window"], str) and step["window"].strip()):
            raise ValueError("步骤 window 需要非空标题。")
        if op in ("ensure_window", "switch") and not str(step.get("name") or step.get("window") or "").strip():
            raise ValueError(f"第 {i} 步 {op} 需要 name 或 window 指定目标。")
        if op == "verify_path":
            from windows_mcp.tools.location import split_path
            split_path(step.get("path"))
            if set(step) - {"op", "action", "path", "window"}:
                raise ValueError("verify_path only accepts path and window")
        if op in ("paste_grid", "select_cell", "read_cells"):
            validate_grid_step(step)
        if op in ("fill", "verify"):
            if "wait_after" in step:
                _parse_wait(step["wait_after"])
            role = step.get("role", "Edit")
            if not isinstance(step.get("text"), str) or not step["text"].strip():
                raise ValueError("fill/verify 需要完整控件名称 text。")
            if role not in ("Edit", "TabItem", "ListItem", "RadioButton", "Button", "Text", "CheckBox"):
                raise ValueError("verify 不支持该 role。")
            if op == "fill" or "value" in step:
                if role != "Edit" or not isinstance(step.get("value"), str):
                    raise ValueError("输入框需要字符串 value。")
            if "selected" in step and (step["selected"] is not True or role not in ("TabItem","ListItem","RadioButton")):
                raise ValueError("selected=true 仅适用于选项控件。")
            if "timeout" in step and not 0 <= _parse_wait(step["timeout"]) <= 5:
                raise ValueError("fill/verify timeout 需在 0–5 秒。")
            if any(k not in ("op","action","window","role","text","value","selected","wait_after","timeout") for k in step):
                raise ValueError("fill/verify 参数不支持，请核对字段。")
        if op == "activate":
            if (step.get("role") not in ("Button", "TabItem", "ListItem", "RadioButton")
                    or not isinstance(step.get("text"), str) or not step["text"].strip()):
                raise ValueError("activate 需要 role=Button/TabItem/ListItem/RadioButton 和完整 text。")
        if "fallback_key" in step or ("confirm" in step and op == "activate"):
            key = step.get("fallback_key")
            check = step.get("confirm")
            if (op != "activate" or step.get("role") != "Button" or not isinstance(key, str)
                    or not isinstance(check, dict) or check.get("role") not in ("TabItem", "RadioButton", "ListItem")
                    or set(check) != {"role", "text", "selected"} or check["selected"] is not True
                    or not isinstance(check["text"], str) or not check["text"].strip()):
                raise ValueError("fallback_key 仅限具名 Button，并需 confirm={role,text,selected:true} 验证目标选项。")
            import re
            if not re.fullmatch(r"(?i)(?:(?:ctrl|shift|alt)\+){1,3}(?:[a-z0-9]|f(?:[1-9]|1[0-9]|2[0-4]))", key):
                raise ValueError("fallback_key 需要一个带修饰键的应用快捷键。")
            if key.lower() in {"alt+f4", "ctrl+v", "ctrl+x", "ctrl+c", "ctrl+w", "ctrl+q", "ctrl+s"}:
                raise ValueError("fallback_key 不支持剪贴板、关闭或保存操作。")
            _chords({"shortcut": key})
        if op == "graphic":
            from windows_mcp.desktop.placement import validate
            validate(step)
            mode = step.get("mode", "inspect")
            if "part" in step and (mode != "select" or not isinstance(step["part"], str)
                                   or not step["part"].strip() or len(step["part"]) > 128):
                raise ValueError("graphic.part 需要 select 模式和完整的子项名称。")
            if mode not in ("inspect", "select", "move", "nudge", "place"):
                raise ValueError("graphic.mode 仅支持 inspect、select、move、nudge、place。")
            if mode == "nudge":
                if (step.get("direction") not in ("left", "right", "up", "down")
                        or type(step.get("count", 1)) is not int or not 1 <= step.get("count", 1) <= 16):
                    raise ValueError("nudge 需要方向和 1–16 次移动。")
            if mode != "inspect" and (mode != "place" or "token" in step) and not (
                    isinstance(step.get("token"), str) and step["token"]):
                raise ValueError("先用 graphic inspect 获取对象 token。")
            if mode in ("move", "place"):
                _parse_point(step.get("to"), "to")
        if op == "set_number":
            if (type(step.get("value")) is not int or type(step.get("index")) is not int
                    or type(step.get("rev")) is not int or step["index"] < 0 or step["rev"] < 1):
                raise ValueError("set_number 需要整数 value 和最新 index、rev。")
        if op in ("point", "click", "graphic"):
            _parse_point(step.get("loc"), "loc")
        if "pointer" in step and (
            op not in ("click", "click_idx", "click_text", "visual_click", "visual_drag", "drag", "move", "scroll", "click_template")
            or step["pointer"] not in ("auto", "virtual", "transient", "system")
        ):
            raise ValueError("点击可选 pointer=auto/virtual/transient/system。")
        if op == "click_idx" and step.get("index") is None:
            raise ValueError(f"第 {i} 步 click_idx 需要当前 WindowState 的 index 和对应的 rev。")
        if op in ("click_idx", "set_value") and step.get("index") is not None:
            for key in ("index", "rev"):
                value = step.get(key)
                if value is not None and not (
                    (type(value) is int and value >= 0)
                    or (isinstance(value, str) and value.isdecimal())
                ):
                    raise ValueError(f"第 {i} 步 {op}.{key} 需要非负整数。")
        if op not in ("type", "paste"):
            continue
        if op == "type" and step.get("loc") is None:
            raise ValueError(f"第 {i} 步 type 需要 loc=[x,y]。若已确认输入框有焦点，请改用 paste(text)。")
        if step.get("loc") is not None:
            _parse_point(step["loc"], f"第 {i} 步 {op}.loc")
        if "method" in step:
            if (op != "paste" or step["method"] not in ("clipboard", "direct")):
                raise ValueError("paste.method 需要 clipboard 或 direct。")
            if step["method"] == "direct" and (not _as_bool(step.get("clear", False), "clear")
                    or not isinstance(step.get("text"), str) or not step["text"] or not step["text"].isprintable()
                    or len(step["text"]) > 128 or step.get("loc") is not None):
                raise ValueError("direct paste 要求已聚焦编辑框、clear=true 和 1–128 个可打印字符。")
        if step.get("text") is None and not (op == "type" and _as_bool(step.get("clear", False), "clear")):
            raise ValueError(f"第 {i} 步 {op} 缺少 text。")
        for name in ("clear", "clear_all", "press_enter"):
            if name in step:
                _as_bool(step[name], name)


def _parse_point(value: Any, name: str) -> tuple[int, int]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{name} 必须是包含 2 个整数的 [x, y]。")
    x, y = value
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (x, y)):
        raise ValueError(f"{name} 坐标必须是整数 [x, y]。")
    return x, y


def _parse_wait(value: Any, default: float = _DEFAULT_WAIT_AFTER) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError("wait_after / duration 必须是数字。")
    seconds = float(value)
    if not 0 <= seconds <= _MAX_WAIT_SECONDS:
        raise ValueError(f"等待时间必须在 0 到 {_MAX_WAIT_SECONDS} 秒之间。")
    return seconds


def _parse_expect_windows(expect_window: str | list[str] | None) -> list[str]:
    if expect_window is None:
        return []
    if isinstance(expect_window, str):
        raw = expect_window.strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except json.JSONDecodeError:
                pass
        return [part.strip() for part in raw.split("|") if part.strip()]
    if isinstance(expect_window, list):
        return [str(x).strip() for x in expect_window if str(x).strip()]
    return [str(expect_window).strip()]


def _foreground_root() -> int:
    """UIA can activate a child HWND. GA_ROOT never follows a modal owner."""
    api = ctypes.windll.user32
    hwnd = int(api.GetForegroundWindow() or 0)
    for _ in range(5):  # snap/focus transitions briefly report NULL
        if hwnd:
            break
        time.sleep(0.04)
        hwnd = int(api.GetForegroundWindow() or 0)
    if hwnd and hasattr(api, "GetAncestor"):
        root = api.GetAncestor(hwnd, 2)
        if type(root) is int and root:
            return root
    return hwnd


def _foreground_title() -> str:
    """读取当前前台窗口标题，用于 expect_window 安全校验。"""
    hwnd = _foreground_root()
    if not hwnd:
        return ""
    length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _check_expect_window(
    expect_window: str | list[str] | None, step_index: int
) -> str | None:
    """支持多个允许的窗口标题子串；只要命中任意一个即放行。"""
    patterns = _parse_expect_windows(expect_window)
    if not patterns:
        return None
    fg = _foreground_root()
    candidates = find_matching_windows("|".join(patterns))
    if len(candidates) > 1:
        return f"[WINDOW_AMBIGUOUS] 第 {step_index} 步前中止，请指定完整窗口标题。"
    if candidates:
        target = candidates[0]["hwnd"]
        if _same_app(target, fg):
            return None
        return input_warning(target) or f"[FOCUS_CHANGED] 第 {step_index} 步未执行，前台已切至其他程序。"
    return (
        f"[FOCUS_CHANGED] 第 {step_index} 步未执行，未定位到预期窗口 {patterns!r}。"
    )


def _step_menu(step, root, active):
    return menu_of(root, active) or (step["op"] == "pick_item" and owned_list_window(root, active))


def _invoke_popup(owner, step, root, active, wait_after):
    named = step["op"] == "pick_item"
    if named:
        name = step.get("text")
        if not isinstance(name, str) or not name.strip() or not _step_menu(step, root, active):
            raise _BatchYield("[FOCUS_CHANGED] 仅可选择所属菜单内的完整列表项名。")
        resolved = popup_list_item(root, active, name.strip())
        for delay in (.04, .09, .16):
            if resolved:
                break
            _sleep_interruptible(delay)
            escape_guard.check()
            owner.checkpoint_current()
            _check_selection(owner)
            if _foreground_root() != active or not _step_menu(step, root, active):
                raise _BatchYield("[FOCUS_CHANGED] 列表已切换，未派发。")
            resolved = popup_list_item(root, active, name.strip())
        if not resolved:
            raise _BatchYield("[ITEM_UNRESOLVED] 未确认唯一的可见列表项，请核对最新状态。")
    else:
        idx, rev = int(step["index"]), int(step["rev"])
        resolved = popup_action(root, active, idx, rev)
    if not resolved:
        raise _BatchYield("[STALE_INDEX] 附属窗口按钮、位置或版本已变，未派发。按最新状态重新定位。")
    el, action, method = resolved
    escape_guard.check()
    owner.checkpoint_current()
    _check_selection(owner)
    if (_foreground_root() != active or not owned_by(root, active)
            or (el["type"] == "ListItem" and not _step_menu(step, root, active))):
        raise _BatchYield("[FOCUS_CHANGED] 附属窗口已变化，未派发。")
    activity.update(hit={"x": el["x"], "y": el["y"], "pulse": True})
    try:
        confirmed = action(waitTime=0)
    except Exception as exc:
        raise _BatchYield("[ACTION_UNCERTAIN] 附属控件可能已触发，先核对结果，禁止重放。") from exc
    if not confirmed:
        raise _BatchYield("[ACTION_UNCERTAIN] 附属控件未确认，先核对结果，禁止重放。")
    owner.record_step_current()
    _sleep_interruptible(wait_after)
    if named:
        return f"pick_item(owned {method})"
    return f"click_idx(#{idx} owned {method}, rev={rev})"


def _state_target(window):
    """Return indices for the actual titled dialog, never authorize input here."""
    if not window:
        return window
    matches = find_matching_windows(window)
    if len(matches) != 1:
        return window
    parent = matches[0]["hwnd"]
    fg = _foreground_root()
    if not owned_by(parent, fg) or input_warning(fg) or menu_of(parent, fg):
        return window
    title = surface_title(fg)
    targets = find_matching_windows(title) if title else []
    if (len(targets) == 1 and targets[0]["hwnd"] == fg and targets[0]["title"] == title
            and _foreground_root() == fg and owned_by(parent, fg)):
        return title
    return window


def _popup_index(step):
    if step["op"] == "pick_item":
        return True
    return (step["op"] == "click_idx" and step.get("rev") is not None
            and step.get("pointer", "auto") in ("auto", "virtual")
            and step.get("button", "left") == "left" and step.get("clicks", 1) == 1
            and not step.get("dx") and not step.get("dy"))


def _activate_document(desktop, owner, root, name, cfg, timeout):
    """Switch explicitly. Never pass subsequent input through a modal transition."""
    active = _foreground_root()
    target = active if owned_by(root, active) else activation_target(root)
    warning = input_warning(root) or (target != root and input_warning(target))
    if warning:
        raise _BatchYield(warning)
    owner.checkpoint_current()
    escape_guard.check()
    if target != root and not owned_by(root, target):
        raise _BatchYield("[FOCUS_CHANGED] 附属窗口已关闭，请刷新窗口状态。")
    if active != target:
        desktop.bring_window_to_top(target)
    until = time.monotonic() + timeout
    while True:
        escape_guard.check()
        owner.checkpoint_current()
        current = _foreground_root()
        if current == root and target == root:
            return
        if owned_by(root, current):
            warning = input_warning(current)
            if warning:
                raise _BatchYield(warning)
            child = cfg.pop("planned_child", None)
            if (child and child != name and current == target and _expected_dialog(root, child)):
                # Only the next explicitly named child step may proceed.
                # Recheck its owner and handle again at the dispatch boundary.
                cfg["planned_surface"] = (root, current, child)
                activity.result("recovered")
                return
            owner.record_step_current()
            # 所属弹窗已在前台且已通过 UIPI 底线校验，直接更新绑定并放行，不再无故打断整批流程
            cfg["default_window"] = surface_title(current) or name
            cfg["last_input_hwnd"] = current
            return
        if time.monotonic() >= until:
            raise _BatchYield("[FOCUS_CHANGED] 未能激活指定窗口，未发送后续输入。")
        _sleep_interruptible(0.02)


_PAGE_KEYS = {"ctrl+pageup", "ctrl+pagedown", "ctrl+pgup", "ctrl+pgdn", "ctrl+tab", "ctrl+shift+tab"}


def _page_change(step):
    return (step["op"] == "shortcut"
            and _chords(step)[0].lower().replace(" ", "").replace("control+", "ctrl+") in _PAGE_KEYS)


def _entry_matches(owner, title):
    """Ticket and owned-dialog plans perform an extra entry check.
    Tolerate registration lag but never adopt a different foreground."""
    matches = find_matching_windows(title)
    if not _cooperating(owner) or len(matches) > 1:
        return matches
    anchor = matches[0]["hwnd"] if matches else None
    epoch = owner.interaction_epoch
    for delay in (0, .015, .03, .06, .1, .16):
        if delay:
            _sleep_interruptible(delay)
            escape_guard.check()
            owner.checkpoint_current()
            if owner.interaction_epoch != epoch:
                return []
            matches = find_matching_windows(title)
        active = _foreground_root()
        if len(matches) > 1 or (matches and matches[0]["title"] != title):
            return []
        if not anchor:
            anchor = matches[0]["hwnd"] if matches else active
        if (active and active != anchor) or (matches and matches[0]["hwnd"] != anchor):
            return []
        if active and matches:
            if delay:
                activity.result("recovered")
            return matches
        if active and surface_title(active) not in ("", title):
            return []
    return []


def _settled_front(owner):
    """A missing foreground during handoff is not evidence of a different app."""
    active = _foreground_root()
    if active:
        return active
    activity.update("settle")
    for delay in (.01, .02, .04, .06, .08, .1):
        _sleep_interruptible(delay)
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        active = _foreground_root()
        if active:
            activity.result("recovered")
            break
    return active


def _step_guard(cfg, step, idx, owner):
    """Only the implicit window guard follows a verified owned surface."""
    expected = cfg.get("expect_window")
    root = cfg.get("default_window")
    cfg.pop("transition", None)
    cfg.pop("dialog_scope", None)
    if not root or cfg.get("explicit_expect") or expected != root:
        return _check_expect_window(expected, idx)
    child = step.get("window")
    # An unscoped pause sends no input. A dialog can open or close while
    # waiting; the next action must still prove its own foreground target.
    if step["op"] == "wait" and not child:
        escape_guard.check()
        owner.checkpoint_current()
        return None
    saved = cfg.pop("return_owner", None)
    if saved and cfg.get("last_button") and (not child or child == saved[2]):
        old, target, title, _ = saved
        safe = step["op"] in {"verify", "read_cells", "read", "read_ocr", "visual_check", "expect", "wait", "wait_text"}
        if safe or child == title:
            for delay in (0, .025, .05, .10, .18, .25):
                if delay:
                    _sleep_interruptible(delay)
                escape_guard.check()
                owner.checkpoint_current()
                _check_selection(owner)
                active = _foreground_root()
                if active not in (0, old, target):
                    return "[FOCUS_CHANGED] 关闭对话框后前台不属于原窗口。"
                if returned_to_owner(saved, active):
                    windows = find_matching_windows(title)
                    if (len(windows) != 1 or windows[0]["hwnd"] != target
                            or input_warning(target) or not returned_to_owner(saved, _foreground_root())):
                        return "[FOCUS_CHANGED] 原所属窗口未唯一确认。"
                    cfg.pop("bound_dialog", None)
                    cfg.pop("opening_hwnd", None)
                    cfg["default_window"] = cfg["expect_window"] = title
                    if "pipeline_hwnd" in cfg:
                        cfg["pipeline_hwnd"] = target
                    cfg["last_input_hwnd"] = target
                    activity.result("recovered")
                    return None
    matches = find_matching_windows(root)
    prior = cfg.get("last_input_hwnd")
    if not matches and not prior and not child and _cooperating(owner):
        # Handle a newly shown exact window before EnumWindows catches up.
        active = _settled_front(owner)
        if active and surface_title(active) == root:
            prior = active
    if not matches and prior and not child and _foreground_root() == prior:
        # Repaint can briefly remove the title from enumeration, or the same HWND
        # may legitimately rename its title (e.g. new tab, dirty '*', Save As).
        activity.update("recover")
        for delay in (.02, .04, .08, .12):
            owner.checkpoint_current()
            _check_selection(owner)
            _sleep_interruptible(delay)
            if _settled_front(owner) != prior or input_warning(prior):
                return "[FOCUS_CHANGED] 重新核对期间前台变化，未派发。"
            matches = find_matching_windows(root)
            if matches:
                if (len(matches) != 1 or matches[0]["hwnd"] != prior
                        or matches[0]["title"] != root or _foreground_root() != prior):
                    return "[FOCUS_CHANGED] 重绘后原窗口不唯一或身份变化，未派发。"
                _check_selection(owner)
                activity.result("recovered")
                break
        if (not matches and not cfg.get("explicit_expect")
                and not cfg.get("bound_dialog") and not cfg.get("opening_hwnd")
                and _settled_front(owner) == prior and not input_warning(prior)):
            live_title = surface_title(prior)
            if live_title and live_title != root:
                live_matches = find_matching_windows(live_title)
                if (len(live_matches) == 1 and live_matches[0]["hwnd"] == prior
                        and _foreground_root() == prior):
                    _check_selection(owner)
                    cfg["default_window"] = cfg["expect_window"] = live_title
                    matches = live_matches
                    activity.result("recovered")
    if not matches:
        return f"[FOCUS_CHANGED] 第 {idx} 步原窗口暂不可见，重新读取窗口状态。"
    if len(matches) != 1:
        return f"[WINDOW_AMBIGUOUS] 第 {idx} 步前中止，请指定完整窗口标题。"
    parent = matches[0]["hwnd"]
    fg = _settled_front(owner)
    if step["op"] == "pick_item" and cfg.get("last_shortcut"):
        source = parent
        if child and child != root:
            titles = find_matching_windows(child)
            if len(titles) == 1 and titles[0]["title"] == child and owned_by(parent, titles[0]["hwnd"]):
                source = titles[0]["hwnd"]
        for _ in range(16):
            if fg != source:
                break
            escape_guard.check()
            owner.checkpoint_current()
            _check_selection(owner)
            _sleep_interruptible(0.025)
            fg = _foreground_root()
    if parent == fg and child and child != root and step["op"] not in ("if_text", "while_not_text"):
        aliases = find_matching_windows(child)
        if len(aliases) == 1 and aliases[0]["hwnd"] == parent:
            return None
        # Wait only while the original document stays active. No reactivation,
        # no retry after dispatch, no waiting through an unrelated foreground.
        local_step = step["op"] in ("activate", "fill", "verify")
        deadline = time.monotonic() + (1.2 if local_step else 0.45)
        while parent == fg and time.monotonic() < deadline:
            if _cooperating(owner) and owner.interaction_epoch != owner.checked_epoch:
                return "[FOCUS_CHANGED] 等待弹窗时有用户输入，重新检查目标。"
            owner.checkpoint_current()
            _sleep_interruptible(0.02)
            fg = _settled_front(owner)
        if parent == fg:
            return "[FOCUS_CHANGED] 尚未进入指定对话框，先读取窗口状态。"
    if parent == fg:
        if (not child or child == root) and matches[0].get("title") == root:
            # One-shot binding to this exact step. Never cache across a dispatch.
            cfg["_resolved_step"] = (step, parent, root)
        return None
    modal_err = _modal_block(cfg, step, idx, parent, fg)
    if modal_err:
        return modal_err
    allowed = False
    if child and child != root:
        # 显式指定了子弹窗标题时，确认该子弹窗已出现
        windows = find_matching_windows(child)
        if not windows and _same_app(parent, fg) and surface_title(fg) in ("", child):
            for delay in (.02, .04, .075, .12, .18, .24):
                _sleep_interruptible(delay)
                escape_guard.check()
                owner.checkpoint_current()
                _check_selection(owner)
                if not _same_app(parent, _foreground_root()) or input_warning(fg):
                    return "[FOCUS_CHANGED] 等待弹窗期间切换到了其他程序。"
                windows = find_matching_windows(child)
                if windows:
                    break
        if len(windows) == 1 and windows[0]["title"] == child:
            dialog = windows[0]["hwnd"]
            if _same_app(parent, dialog):
                allowed = (dialog == fg) or _same_app(dialog, fg)
                if allowed:
                    cfg["dialog_scope"] = (parent, dialog)
    elif _same_app(parent, fg) and not input_warning(fg):
        # 核心松绑：只要前台仍是同一应用进程（含菜单、颜色面板、无标题浮层、工具栏等），
        # 且无 UIPI 权限警告，一律放行交由模型自行判断，不再做保姆式 FOCUS_CHANGED 拦截！
        allowed = True
    if not allowed:
        return input_warning(parent) or input_warning(fg) or (
            f"[FOCUS_CHANGED] 第 {idx} 步未执行。前台已切至其他程序，请用 switch 切回原窗口。"
        )
    warning = input_warning(parent) or input_warning(fg)
    if cfg.get("dialog_scope"):
        warning = warning or input_warning(cfg["dialog_scope"][1])
    if warning:
        return warning
    cfg["transition"] = (parent, fg)
    return None


def _sequence_target(owner, step, cfg, dest, fg, pos, total, settle):
    """连发快捷键时仅守住 4 条底线：Esc、用户未按着键鼠、无 UIPI、前台仍在同一应用进程。"""
    prefix = f"[FOCUS_CHANGED] 已派发 {pos}/{total} 个键，"
    for _ in range(10):
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        current = _foreground_root()
        if not current:
            _sleep_interruptible(0.025)
            continue
        if not _same_app(dest, current):
            raise _BatchYield(prefix + "前台已切至其他程序，请核对后只补余下按键。")
        if warning := input_warning(current):
            raise _BatchYield(warning)
        return current
    raise _BatchYield(prefix + "未检测到前台窗口。")


def _clipboard_after_transfer(owner, hwnd, before):
    """Observe only a sequence number. Do not read copied files, pictures or text."""
    previous = None
    for _ in range(14):
        _sleep_interruptible(0.05)
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        if _foreground_root() != hwnd:
            raise _BatchYield("[FOCUS_CHANGED] 复制或剪切已发出，窗口已变化，请核对，勿重放。")
        current = _clipboard_seq()
        if before > 0 and current > 0 and current != before and previous == current:
            return current
        previous = current
    return None


def _send_sequence(desktop, owner, step, cfg, dest, fg, wait_after):
    seq = _chords(step)
    _charge_op(cfg, len(seq) - 1)
    menu_sequence = any("alt" in k.lower().split("+") for k in seq)
    page_keys = _PAGE_KEYS
    interval = _parse_wait(step.get("interval"), 0.15 if menu_sequence else 0.025)
    for pos, chord in enumerate(seq):
        key = chord.lower().replace(" ", "").replace("control+", "ctrl+")
        current = _sequence_target(owner, step, cfg, dest, fg, pos, len(seq), bool(pos and menu_sequence))
        try:
            desktop.shortcut(chord)
        except (ControlBlocked, EscapeAbortedError):
            raise
        except Exception as exc:
            raise _BatchYield(f"[ACTION_UNCERTAIN] 第 {pos+1}/{len(seq)} 个键可能已发出，核对结果，禁止重放。") from exc
        pause = 0.35 if key == "ctrl+v" else 0.18 if key in page_keys else 0
        if pos + 1 < len(seq):
            # The next menu chord already includes a 40ms stability probe.
            delay = interval if "interval" in step else max(interval, pause)
            if pos and menu_sequence and "interval" not in step:
                delay = max(0.0, delay - 0.04)
            _sleep_interruptible(delay)
        elif "wait_after" not in step:
            wait_after = max(wait_after, pause, 0.2 if menu_sequence else 0)
    if wait_after:
        _sleep_interruptible(wait_after)
    return f"shortcut({', '.join(seq)})"


def _recovery_report(owner, target, idx, total, reason, prior, *, dispatched):
    """Give the client a continuation point, without replaying a partial step."""
    escape_guard.check()
    owner.checkpoint_current()
    epoch = owner.interaction_epoch
    stage = "可能部分执行，请先核对结果" if dispatched else "尚未派发"
    summary = (
        f"[AUTO_RECOVER] step={idx}/{total} {stage}。{reason}\n"
        "任务继续，无需询问用户。核对原任务窗口，必要时用 switch 切回并获取新状态。"
        "重新定位目标和选区，只补做未完成动作，不得整批重放。若用户按 Esc 则立即停手。"
    )
    if "所属弹窗" in reason or "附属窗口" in reason or "菜单" in reason:
        summary = summary.split("任务继续")[0] + "保留弹窗，按任务核对目标，只补未完成动作，勿重放。"
    if prior:
        summary += "\n先前步骤记录：\n" + "\n".join(prior)
    # Never capture an unrelated foreground window or an occluded screenshot.
    if target:
        try:
            matches = find_matching_windows(target)
            if len(matches) == 1 and not input_warning(matches[0]["hwnd"]):
                expected = matches[0]["hwnd"]
                if "所属弹窗" in reason or "附属窗口" in reason:
                    dialog = _state_target(target)
                    if dialog != target:
                        expected = _foreground_root()
                        if (not owned_by(matches[0]["hwnd"], expected)
                                or surface_title(expected) != dialog or input_warning(expected)):
                            raise RuntimeError("Dialog changed")
                        target = dialog
                with automatic_scan():
                    text, hwnd, _ = capture_window_state_text(target, diff=False, max_nodes=180)
                if hwnd == expected and (expected == matches[0]["hwnd"] or (
                        expected == _foreground_root() and owned_by(matches[0]["hwnd"], expected))):
                    summary += "\n---\n" + text
        except (EscapeAbortedError, ControlBlocked):
            raise
        except Exception:
            summary += "\n请用 WindowState 重新定位原窗口。"
    escape_guard.check()
    owner.checkpoint_current()
    owner.checked_epoch = epoch
    return summary


def _shared(owner):
    if activity.ENABLED and activity.system_pointer():
        owner.checkpoint_current()


def _fresh_target(owner, cfg, step):
    """Only a fresh exact target may supersede a stale idle selection."""
    if not _cooperating(owner) or owner.checked_epoch == owner.interaction_epoch:
        return
    name = cfg.get("default_window")
    if (not name or cfg.get("explicit_expect") or step.get("window", name) != name
            or cfg.get("pending_edit") or cfg.get("transfer_seq") or cfg.get("bound_dialog")):
        return
    op = step["op"]
    named = op in ("verify", "activate", "fill", "click_text", "invoke_text", "expand_text", "set_value", "read", "expect") and (
        step.get("text") or step.get("section") or step.get("as")
    )
    # A bound write with a named sheet and an absolute origin always
    # reselects that cell and verifies its focus before any text is sent.
    # A paste at the current cursor has no such independent target.
    addressed = step.get("sheet") and (op in ("read_cells", "select_cell")
                or (op == "paste_grid" and step.get("start") and "transfer_seq" not in cfg))
    indexed = op == "click_idx" and _popup_index(step) and not step.get("optional")
    pointed = op in ("click", "drag", "scroll") and step.get("loc") is not None
    if not (named or addressed or indexed or pointed):
        return
    epoch = owner.interaction_epoch
    hwnd = _foreground_root()
    if not hwnd or surface_title(hwnd) != name:
        return
    for delay in (.015, .03, .06, .1, .15):
        if not owner._mouse_down and not owner._pressed:
            break
        _sleep_interruptible(delay)
        escape_guard.check()
        owner.checkpoint_current()
        if _foreground_root() != hwnd or owner.interaction_epoch != epoch:
            return
    if owner._mouse_down or owner._pressed:
        return
    _sleep_interruptible(.04)
    escape_guard.check()
    owner.checkpoint_current()
    matches = find_matching_windows(name)
    if (len(matches) == 1 and matches[0]["hwnd"] == hwnd and not input_warning(hwnd)
            and surface_title(hwnd) == name
            and _foreground_root() == hwnd and not owner._mouse_down and not owner._pressed
            and owner.interaction_epoch == epoch):
        owner.checked_epoch = epoch
        return True



def _click_effect_check(step, x, y, do_click):
    """Optional generic post-click verification: diff a small region around
    the point before/after; report [CLICK_NO_EFFECT] instead of fake success."""
    if not step.get("verify_effect"):
        return do_click()
    region = (max(0, x - 140), max(0, y - 100), x + 140, y + 100)
    before, _, _ = _grab_gray(region)
    out = do_click()
    _sleep_interruptible(0.25)
    after, _, _ = _grab_gray(region)
    import numpy as np
    ratio = float((np.abs(after - before) > 12).mean()) if before.shape == after.shape else 1.0
    if ratio < 0.001:
        raise RuntimeError(
            f"[CLICK_NO_EFFECT] 点击 ({x},{y}) 后目标区域无可见变化 "
            f"(diff={ratio:.4f})，可能未命中或目标不响应合成点击；"
            "换 pointer='system'、hover 后再点、或核对坐标后重试，勿盲目重放。")
    return f"{out}, effect_diff={ratio:.3f}"

def _fast_click(desktop: Any, owner: Any, step: dict[str, Any], wait_after: float) -> str:
    """低延迟点击实现：保留边界校验、移动对齐与控制权检查，支持自定义 wait_after。"""
    x, y = _parse_point(step.get("loc"), "loc")
    button = str(step.get("button", "left")).lower()
    clicks = int(step.get("clicks", 1))
    if button not in ("left", "right", "middle"):
        raise ValueError(f"无效 button: {button}")
    if clicks < 0 or clicks > 3:
        raise ValueError(f"clicks 必须在 0~3 之间: {clicks}")
    desktop._validate_screen_point(x, y)
    pointer = step.get("pointer", "auto")
    if pointer == "transient":
        bound_hwnd = step.get("_bound_hwnd") or pointer_ops.checked_window()
        used = pointer_ops.transient_click(
            owner, bound_hwnd, x, y, button=button, clicks=clicks, wait_after=wait_after
        )
        return f"click({x},{y},{used})"
    if pointer == "virtual" or (pointer == "auto" and _cooperating(owner)):
        allow_transient = pointer != "virtual"
        bound_hwnd = step.get("_bound_hwnd") or pointer_ops.checked_window()
        if button == "left" and clicks == 2 and step.get("op") == "click":
            try:
                pointer_ops.default_item(owner, bound_hwnd, x, y, None, from_point=True)
                used = "default=Invoke, verify result; may only select, check before continuing"
            except pointer_ops.PointerStop as exc:
                if allow_transient and str(exc).startswith("[VIRTUAL_UNSUPPORTED]"):
                    # 资源管理器文件名称行本身为 EditControl，统一走瞬时真实双击兜底（显式 pointer="virtual" 才拦截）
                    used = pointer_ops.transient_click(
                        owner, bound_hwnd, x, y, button="left", clicks=2, wait_after=wait_after
                    )
                    return f"click({x},{y},{used})"
                raise
        elif button == "left" and clicks == 1:
            used = _virtual_click(owner, x, y, bound_hwnd, allow_transient=allow_transient)
        elif allow_transient and clicks >= 1:
            used = pointer_ops.transient_click(
                owner, bound_hwnd, x, y, button=button, clicks=clicks, wait_after=wait_after
            )
            return f"click({x},{y},{used})"
        else:
            pointer_ops.unsupported()
        if not used:
            pointer_ops.unsupported()
        if wait_after > 0:
            _sleep_interruptible(wait_after)
        return f"virtual({x},{y},{used})"
    _shared(owner)
    _check_selection(owner)
    if clicks == 0:
        activity.update(hit={"x": x, "y": y, "pulse": False})
        owner.checkpoint_current()
        uia.SetCursorPos(x, y)
        uia.AbsoluteMouseEvent(0, x, y)
        owner.record_step_current()
        return f"hover({x},{y})"

    uia.AbsoluteMouseEvent(0, x, y)
    control_overlay.ripple(x, y)
    dbl_wait = uia.GetDoubleClickTime() / 2000.0
    for i in range(clicks):
        owner.checkpoint_current()
        pause = dbl_wait if i < clicks - 1 else wait_after
        if button == "left":
            uia.Click(x, y, waitTime=pause)
        elif button == "right":
            uia.RightClick(x, y, waitTime=pause)
        else:
            uia.MiddleClick(x, y, waitTime=pause)
        owner.record_step_current()
    return f"click({x},{y},{button}x{clicks})"


def _clipboard_seq() -> int:
    try:
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())
    except Exception:
        return -1


def _fast_scroll(
    desktop: Any,
    owner: Any,
    *,
    loc: tuple[int, int] | None = None,
    scroll_type: str = "vertical",
    direction: str = "down",
    wheel_times: int = 3,
    interval: float = 0.04,
    pointer: str = "auto",
    hwnd: int | None = None,
) -> str:
    """低延迟滚动封装：显式传 waitTime=0 避开上游 uia.WheelDown 每格 500ms 隐藏睡眠，保留逐格急停检查。"""
    st = (scroll_type or "vertical").strip().lower()
    dr = (direction or "down").strip().lower()
    n = max(1, min(30, int(wheel_times)))
    if pointer == "virtual" or (_cooperating(owner) and pointer != "system"):
        allow_transient = pointer != "virtual"
        pointer_ops.scroll(
            owner,
            hwnd or pointer_ops.checked_window(),
            loc,
            st,
            dr,
            n,
            allow_transient=allow_transient,
        )
        return f"virtual-scroll({dr},{n})"
    _shared(owner)
    if loc is not None:
        desktop._validate_screen_point(*loc)
        uia.SetCursorPos(*loc)
        uia.AbsoluteMouseEvent(0, *loc)

    if st == "vertical":
        if dr not in ("up", "down"):
            raise ValueError(f"垂直滚动 direction 仅支持 'up'/'down'，收到 {direction!r}")
        fn = uia.WheelUp if dr == "up" else uia.WheelDown
        for _ in range(n):
            escape_guard.check()
            owner.checkpoint_current()
            fn(1, interval=max(0.01, interval), waitTime=0)
            owner.record_step_current()
        return f"scroll(vertical,{dr}x{n})"

    # 水平滚动走 Desktop.scroll 复用 Shift 键账本管理
    desktop.scroll(loc=None, type=st, direction=dr, wheel_times=n)
    return f"scroll({st},{dr}x{n})"


def _grid_confirmation(hwnd, sheet, expected, before):
    def confirm(check):
        # Keep clipboard data available until Excel consumes it. Never resend Ctrl+V.
        until = time.monotonic() + 1.2
        request = {"op": "read_cells", "sheet": sheet, "cells": list(expected)}
        # One short-lived match can precede another clipboard update or recalculation.
        matched = None
        extended = False
        while True:
            check()
            try:
                _, actual = grid_action(request, hwnd, check, None)
                pending = pending_cells(expected, before, actual)
            except (EscapeAbortedError, ControlBlocked, _BatchYield):
                raise
            except GridUnavailable as exc:
                matched = None
                if time.monotonic() < until:
                    _sleep_interruptible(0.05)
                    continue
                raise _BatchYield("[GRID_UNVERIFIED] 已发送，未能读回原表区域，请核对，勿重放。") from exc
            except Exception as exc:
                raise _BatchYield("[GRID_UNVERIFIED] 已发送，无法核对目标区域，请查看结果，勿重放。") from exc
            check()
            if not pending and actual == matched:
                return
            if not pending and matched is None and not extended:
                # 首次已成功读回匹配结果，动态宽限 0.8s 完成二次复核（防公式重算误报）
                until = max(until, time.monotonic() + 0.8)
                extended = True
            matched = None if pending else dict(actual)
            if time.monotonic() >= until:
                # 宽限期满仍未完成双次 UIA 读回时不强行中断整批，交由模型后续 read_cells 自行核验
                return
            _sleep_interruptible(0.12 if matched is not None else 0.035)
    return confirm


def _paste_around_transfer(desktop, owner, cfg, step, hwnd, bound, delay):
    """Type into the verified editor without accessing the clipboard."""
    text = step.get("text")
    explicit = step.get("method") == "direct"
    transfer_seq = cfg.get("transfer_seq")
    press_enter = _as_bool(step.get("press_enter", False), "press_enter")
    clear = _as_bool(step.get("clear", step.get("clear_all", False)), "clear")
    unavailable = ("[FIELD_UNAVAILABLE] 需要已聚焦可读写的文本框，未发送。"
                   if explicit else "[CLIPBOARD_PENDING] 保留未粘贴对象。用 fill 定位或先完成移动。")
    if (not bound or not _cooperating(owner) or not isinstance(text, str)
            or not text or len(text) > 128 or not text.isprintable()
            or step.get("loc") is not None or (press_enter and not explicit)
            or (explicit and not clear)):
        raise _BatchYield(unavailable)
    # Newly opened inline editors can lag their shortcut. Do not wait past
    # an interaction, a protected field, or loss of the original foreground.
    for delay_s in ((0, .03, .06, .12, .2) if explicit else (0,)):
        if delay_s:
            _sleep_interruptible(delay_s)
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        if hwnd != _foreground_root() or input_warning(hwnd):
            raise _BatchYield(unavailable)
        field = desktop._focused_control()
        if field is not None and desktop._is_password(field):
            raise _BatchYield(unavailable)
        if (field is not None and desktop._is_text_field(field) and field.IsEnabled
                and not field.IsOffscreen and field.HasKeyboardFocus):
            if explicit and (desktop._read_value(field) is None or not desktop._field_accepts_input(field)):
                raise _BatchYield(unavailable)
            break
    else:
        raise _BatchYield(unavailable)

    def check():
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        if (hwnd != _foreground_root() or input_warning(hwnd) or not field.HasKeyboardFocus
                or not uia.ControlsAreSame(field, desktop._focused_control())
                or (transfer_seq is not None and _clipboard_seq() != transfer_seq)):
            raise _BatchYield("[RECHECK_TARGET] 输入目标或剪切对象变化。")
    check()
    if clear:
        _charge_op(cfg)
        desktop.shortcut("ctrl+a")
        check()
    try:
        # Long single SendInput arrays can monopolize the input queue. Bound
        # latency for physical Esc and validate the same editor between groups.
        # Split code points, never UTF-16 halves or a down/up pair.
        for start in range(0, len(text), 12):
            data = text[start:start+12].encode("utf-16-le")
            events = [uia.KeyboardInput(0, int.from_bytes(data[n:n+2], "little"), flag)
                      for n in range(0, len(data), 2) for flag in (4, 6)]
            check()
            if uia.SendInput(*events) != len(events):
                raise RuntimeError("partial input")
            owner.record_step_current()
            if start+12 < len(text):
                _sleep_interruptible(.008)
        if explicit:
            previous_match = False
            for retry_delay in (.025, .045, .065, .1, .15, .2, .25):
                _sleep_interruptible(.04 if previous_match else retry_delay)
                check()
                matches = desktop._read_value(field) == text
                check()
                if matches and previous_match:
                    break
                previous_match = matches
            else:
                raise RuntimeError("unverified")
            if press_enter:
                _charge_op(cfg)
                check()
                desktop.shortcut("enter")
                owner.record_step_current()
            if delay:
                _sleep_interruptible(delay)
        else:
            _sleep_interruptible(max(.04, delay))
            check()
            if clear and desktop._read_value(field) != text:
                raise RuntimeError("unverified")
    except (EscapeAbortedError, ControlBlocked):
        raise
    except Exception as exc:
        raise _BatchYield("[ACTION_UNCERTAIN] 文本已尝试直输，请核对，勿重放。") from exc
    return "paste(direct,clipboard_preserved," + ("verified" if clear else "unverified") + (
        ",enter)" if press_enter else ")")


def _foreground_root_stable(retries: int = 5, interval: float = 0.03) -> int:
    """获取前台顶层窗口句柄；切窗/关弹窗瞬间短暂为 0 时短等恢复，避免误报失焦。"""
    fg = _foreground_root()
    if fg:
        return fg
    for _ in range(max(0, retries)):
        _sleep_interruptible(interval)
        fg = _foreground_root()
        if fg:
            return fg
    return 0


def _send_text_without_clipboard(
    desktop: Any,
    owner: Any,
    text: str,
    *,
    hwnd: int,
    clear: bool = True,
    press_enter: bool = True,
    wait_after: float = 0.08,
) -> None:
    """通过原生 Unicode SendInput 直接键入文本，完全不触碰系统剪贴板（保护已剪切的图表/富对象）。"""
    def _check_fg() -> None:
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        fg_cur = _foreground_root_stable()
        if not hwnd or not _same_app(hwnd, fg_cur):
            raise _BatchYield("[FOCUS_CHANGED] 直输定位期间前台切至其他程序，已停止输入。")

    _check_fg()
    if clear:
        desktop.shortcut("ctrl+a")
        _sleep_interruptible(0.02)
    for start in range(0, len(text), 12):
        _check_fg()
        data = text[start:start + 12].encode("utf-16-le")
        events = [
            uia.KeyboardInput(0, int.from_bytes(data[n:n + 2], "little"), flag)
            for n in range(0, len(data), 2)
            for flag in (4, 6)
        ]
        if events and uia.SendInput(*events) != len(events):
            raise RuntimeError("SendInput 直输未完整发送。")
        owner.record_step_current()
        if start + 12 < len(text):
            _sleep_interruptible(0.008)
    if press_enter:
        _sleep_interruptible(0.03)
        _check_fg()
        desktop.shortcut("enter")
        owner.record_step_current()
    if wait_after > 0:
        _sleep_interruptible(wait_after)


def _paste_text(
    desktop: Any, owner: Any, step: dict[str, Any], wait_after: float, *, hwnd: int, confirm_grid=None, expected_field=None
) -> str:
    """通过剪贴板粘贴文本（按序列号谨慎恢复原纯文本剪贴板），适合自绘输入控件。"""
    loc_raw = step.get("loc")
    text = str(step.get("text", ""))
    clear_all = _as_bool(step.get("clear", step.get("clear_all", False)), "clear")
    press_enter = _as_bool(step.get("press_enter", False), "press_enter")

    grid_focus = step.get("_grid_focus") if step.get("op") == "paste_grid" else None

    def check_target(*, settling=False) -> None:
        # After Ctrl+V Excel may briefly stop exposing EXCEL7. Wait only when the
        # same top-level window is still active. Never wait through a user action.
        deadline = None
        while True:
            escape_guard.check()
            owner.checkpoint_current()
            _check_selection(owner)
            fg_cur = _foreground_root_stable()
            if not hwnd or not _same_app(hwnd, fg_cur):
                raise _BatchYield("[FOCUS_CHANGED] 粘贴期间前台切至其他程序，已停止后续输入。")
            current = worksheet(hwnd) if grid_focus else None
            if not grid_focus or current == grid_focus:
                return
            if settling and current is None:
                if deadline is None:
                    deadline = time.monotonic() + 0.35
                if time.monotonic() < deadline:
                    _sleep_interruptible(0.025)
                    continue
            raise _BatchYield("[FOCUS_CHANGED] 工作表焦点已变化，停止输入。")

    check_target()
    if loc_raw is not None:
        x, y = _parse_point(loc_raw, "loc")
        desktop._validate_screen_point(x, y)
        if _cooperating(owner):
            pointer_ops.focus_field(desktop, owner, hwnd, x, y)
        else:
            _shared(owner)
            activity.update(hit={"x": x, "y": y})
            uia.AbsoluteMouseEvent(0, x, y)
            uia.Click(x, y, waitTime=0.04)
        check_target()

    # An Enter can commit a rename or submit a form even without Ctrl+A.
    # Preserve the existing selection, but verify the actual edit before Enter.
    require_field = clear_all or press_enter
    want_verify = _as_bool(step.get("verify", True), "verify")
    field = desktop._focused_control() if require_field else None
    is_password = bool(field is not None and desktop._is_password(field))
    # 当显式 verify=false 且非密码框、非受限编辑框时，跳过瞬态焦点绑定（兼容标签重命名/自绘黑框等无持久 UIA 焦点的输入态）
    track_field = field is not None and desktop._is_text_field(field) and (want_verify or is_password or expected_field is not None)
    verify = track_field and not is_password and (want_verify or expected_field is not None)
    if expected_field is not None and (not verify or not uia.ControlsAreSame(expected_field, field)):
        raise _BatchYield("[RECHECK_TARGET] 输入焦点不在已核对的编辑框，未粘贴。")
    status = ",unverified" if require_field else ""
    if (is_password or expected_field is not None) and press_enter and not clear_all and not verify:
        raise _BatchYield("[PASTE_UNVERIFIED] 密码框或受限编辑框未核对，未发送文本或回车。")

    def check_field() -> None:
        check_target()
        if track_field:
            now = desktop._focused_control()
            for delay in (.015, .03, .06, .09):
                if now is not None:
                    break
                _sleep_interruptible(delay)
                check_target()
                now = desktop._focused_control()
            try:
                if now is not None and verify and desktop._is_password(now):
                    raise _BatchYield("[FOCUS_CHANGED] 输入焦点切入密码框，已停止后续输入。")
                same = now is not None and uia.ControlsAreSame(field, now)
            except _BatchYield:
                raise
            except Exception:
                same = False
            # 仅对受限编辑框或密码框严格卡死 ControlsAreSame；普通编辑框只要同软件前台仍在，不因弹窗/补全列表短暂抖动误杀
            if not same and (expected_field is not None or is_password):
                raise _BatchYield("[FOCUS_CHANGED] 输入框焦点变化，已停止后续输入。")

    is_grid_cell = bool(
        field is not None
        and (
            getattr(field, "ClassName", "") == "XLSpreadsheetCell"
            or getattr(field, "ControlTypeName", "") == "DataItemControl"
        )
    )
    before_norm: str | None = None
    if verify and not clear_all and expected_field is None and not is_password:
        try:
            raw_before = desktop._read_value(field)
            if raw_before is not None:
                before_norm = raw_before.replace("\r\n", "\n").replace("\r", "\n")
        except Exception:
            before_norm = None

    had_prev = False
    prev_text = ""
    try:
        prev_text = uia.GetClipboardText() or ""
        had_prev = True
    except Exception:
        pass

    seq_after_write = -1
    try:
        if uia.SetClipboardText(text) is False:
            raise _BatchYield("[CLIPBOARD_WRITE_FAILED] 剪贴板写入失败，未发送粘贴。")
        seq_after_write = _clipboard_seq()
        # A clipboard manager can replace our text before the first sequence sample.
        try:
            same_text = uia.GetClipboardText() == text
        except Exception:
            same_text = False
        if not same_text:
            seq_after_write = -1  # never restore over someone else's data
            raise _BatchYield("[CLIPBOARD_CHANGED] 剪贴板内容无法确认，未粘贴。")
        # The clipboard data can be readable to the producer before the
        # foreground application processes its clipboard update notification.
        _sleep_interruptible(0.05)
        check_field()
        if clear_all:
            # 表格单元格处于非编辑态时 Ctrl+A 会全选整个数据表导致粘贴大小不匹配，改发 Delete 清空当前格
            desktop.shortcut("delete" if is_grid_cell else "ctrl+a")
            _sleep_interruptible(0.02)
        check_field()
        if seq_after_write > 0 and _clipboard_seq() != seq_after_write:
            raise _BatchYield("[CLIPBOARD_CHANGED] 剪贴板已变化，未粘贴。")
        try:
            desktop.shortcut("ctrl+v")
        except (EscapeAbortedError, ControlBlocked, _BatchYield):
            raise
        except Exception as exc:
            raise _BatchYield("[ACTION_UNCERTAIN] 粘贴可能已发送，请核对目标，勿重复粘贴。") from exc
        if confirm_grid is not None:
            confirm_grid(lambda: check_target(settling=True))
        elif not verify:
            # No readable destination: never infer success from elapsed time.
            _sleep_interruptible(0.28)
        if verify:
            # Retain the clipboard while the provider is catching up. A single
            # transient match must never authorize a submit.
            expected = text.replace("\r\n", "\n").replace("\r", "\n")
            matched = observed = observed_nonempty = False
            deadline = time.monotonic() + 1.25
            for delay in (.025, .035, .055, .08, .10, .12, .15, .18, .20, .22, .08):
                _sleep_interruptible(.045 if matched else delay)
                check_field()
                actual = desktop._read_value(field)
                check_field()
                observed |= actual is not None
                actual_norm = actual.replace("\r\n", "\n").replace("\r", "\n") if actual is not None else None
                if actual_norm:
                    observed_nonempty = True
                if actual_norm is None:
                    same = False
                elif clear_all:
                    same = actual_norm == expected
                else:
                    # 追加型输入框/命令行终端/编辑器保留原有提示符或历史文本，包含或末尾命中即算通过
                    same = (actual_norm == expected) or (bool(expected) and (actual_norm.endswith(expected) or expected in actual_norm))
                if same and matched:
                    status = ",verified"
                    break
                matched = same
                if time.monotonic() >= deadline:
                    break
            if status != ",verified":
                # 自绘终端/黑框暴露了空 ValuePattern（始终读回 ""）或只读静态值（粘贴前后纹丝未变），且非密码框/非受限框时，视为不可读自绘输入，不误报 MISMATCH 阻断回车
                unchanged_static = (
                    not clear_all
                    and before_norm is not None
                    and actual_norm is not None
                    and actual_norm == before_norm
                    and expected_field is None
                    and not is_password
                )
                unreadable_custom = (
                    (not observed_nonempty or unchanged_static)
                    and expected != ""
                    and expected_field is None
                    and not is_password
                )
                if unreadable_custom:
                    status = ",unreadable"
                elif matched or not observed:
                    if observed or expected_field is not None:
                        raise _BatchYield("[PASTE_UNVERIFIED] 未取得两次一致读回，未提交。先核对结果，勿重复粘贴。")
                else:
                    raise _BatchYield("[PASTE_MISMATCH] 读回内容与预期不符，未发 Enter。请检查输入框，勿重复粘贴。")
        if press_enter:
            check_field()
            if (is_password or expected_field is not None) and status != ",verified":
                raise _BatchYield("[PASTE_UNVERIFIED] 无法读回替换结果，未发 Enter。请核对后再提交，勿重复粘贴。")
            desktop.shortcut("enter")
    finally:
        # 仅在剪贴板未被用户外部改写时才恢复原纯文本，避免覆盖用户刚复制的新内容
        if had_prev and seq_after_write > 0 and _clipboard_seq() == seq_after_write:
            try:
                uia.SetClipboardText(prev_text)
            except Exception:
                pass

    owner.record_step_current()
    if wait_after > 0:
        _sleep_interruptible(wait_after)
    return f"paste(len={len(text)}{status}{',enter' if press_enter else ''})"


def _sleep_interruptible(seconds: float) -> None:
    """支持物理 Esc 毫秒级打断的睡眠。"""
    if seconds <= 0:
        escape_guard.check()
        return
    deadline = time.monotonic() + seconds
    while True:
        escape_guard.check()
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(0.025, rem))


def _fast_drag(desktop: Any, owner: Any, step: dict[str, Any], wait_after: float) -> str:
    """支持物理 Esc 急停的拖拽实现（补发真实 MOUSEEVENTF_MOVE，协作模式支持瞬时借用并归位光标）。"""
    pointer = step.get("pointer", "auto")
    if pointer == "virtual":
        pointer_ops.unsupported()
    end_loc = _parse_point(step.get("loc"), "loc")
    from_raw = step.get("from_loc")
    from_loc = _parse_point(from_raw, "from_loc") if from_raw is not None else uia.GetCursorPos()
    desktop._validate_screen_point(*from_loc)
    desktop._validate_screen_point(*end_loc)
    duration = float(step.get("duration", 0.20))
    duration = max(0.0, min(10.0, duration))
    if pointer == "transient" or (_cooperating(owner) and pointer != "system"):
        bound_hwnd = step.get("_bound_hwnd") or pointer_ops.checked_window()
        return pointer_ops.transient_drag(
            owner, bound_hwnd, from_loc, end_loc, duration=duration, wait_after=wait_after
        )
    _shared(owner)

    cx, cy = from_loc
    ex, ey = end_loc
    activity.update(hit={"x": cx, "y": cy, "pulse": False})
    eff_dur = max(0.16, duration) if duration > 0 else 0.16
    steps_n = max(12, min(120, round(eff_dur / 0.012)))
    interval = eff_dur / steps_n

    escape_guard.check()
    owner.checkpoint_current()
    uia.SetCursorPos(cx, cy)
    uia.AbsoluteMouseEvent(0, cx, cy)
    _sleep_interruptible(0.05)
    uia.mouse_event(uia.MouseEventFlag.LeftDown, 0, 0, 0, 0)
    _sleep_interruptible(0.05)
    try:
        for i in range(1, steps_n + 1):
            escape_guard.check()
            owner.checkpoint_current()
            tx = cx + round((ex - cx) * i / steps_n)
            ty = cy + round((ey - cy) * i / steps_n)
            activity.update(hit={"x": tx, "y": ty, "pulse": False})
            uia.AbsoluteMouseEvent(0, tx, ty)
            owner.record_step_current()
            if interval > 0:
                _sleep_interruptible(interval)
        _sleep_interruptible(0.05)
    finally:
        # 无论正常结束还是被 Esc 急停，都保证立刻松开左键！
        uia.mouse_event(uia.MouseEventFlag.LeftUp, 0, 0, 0, 0)
        _sleep_interruptible(0.04)
    if wait_after > 0:
        _sleep_interruptible(wait_after)
    return f"drag({from_loc}->{end_loc})"


def _resolve_step_scope(
    step: dict[str, Any], ctx_cfg: dict[str, Any]
) -> tuple[str | None, int | None, list[int] | None]:
    """解析当前步骤生效的窗口名、HWND 与查找区域（步内字段优先于 Batch 级默认值）。"""
    step_window_raw = step.get("window")
    eff_window = str(step_window_raw).strip() if step_window_raw is not None and str(step_window_raw).strip() else ctx_cfg.get("default_window")
    region_raw = step.get("region")
    eff_region = _as_region(region_raw) if region_raw is not None else ctx_cfg.get("default_region")
    eff_hwnd: int | None = None
    if eff_window:
        try:
            eff_hwnd, _, _ = resolve_window_hwnd(eff_window)
            if region_raw is None and eff_region is None:
                eff_region = get_window_capture_region(eff_window)
        except Exception as exc:
            raise RuntimeError(f"无法绑定目标窗口 {eff_window!r}，拒绝回退前台。") from exc
    return eff_window, eff_hwnd, eff_region


def _run_nested_steps(
    desktop: Any,
    owner: Any,
    steps: list[dict[str, Any]],
    ctx_cfg: dict[str, Any],
    depth: int,
    label: str,
) -> list[str]:
    """执行 if_text / while_not_text 内部的子步骤，全程受 Esc 急停与 expect_window 约束。"""
    results: list[str] = []
    for s_idx, sub in enumerate(steps, start=1):
        escape_guard.check()
        owner.checkpoint_current()
        skip_err = _skip_state_invalid(ctx_cfg, sub)
        if skip_err:
            raise _BatchYield(f"{skip_err} ({label})")
        if sub["op"] != "switch":
            err = _step_guard(ctx_cfg, sub, s_idx, owner)
            if err:
                if _cooperating(owner) and err.startswith("[FOCUS_CHANGED]"):
                    raise _BatchYield(f"{err} ({label})")
                raise RuntimeError(f"{label}: {err}")
        try:
            summary = _run_step(desktop, owner, sub, ctx_cfg=ctx_cfg, depth=depth + 1)
        except (EscapeAbortedError, ControlBlocked, _BatchYield):
            raise
        except Exception as exc:
            if sub.get("on_error") != "skip":
                raise
            ctx_cfg["skip_pending_state_check"] = s_idx
            summary = f"SKIPPED({sub['op']}, on_error=skip): {exc}（下一步派发前校验前台状态）"
        ctx_cfg["last_shortcut"] = sub["op"] == "shortcut"
        results.append(summary)
    return results


def _spinner_keys(desktop, owner, hwnd, node, hit, el, value):
    """Some native spinners expose a separate focused editing pane."""
    from win32process import GetWindowThreadProcessId
    pid = GetWindowThreadProcessId(hwnd)[1]
    x, y = el["x"], el["y"]
    if not value.isdecimal() or len(value) > 8:
        raise _BatchYield("[NUMBER_UNAVAILABLE] 复合数字框仅支持 1–8 位非负整数。")
    for key in ["ctrl+a", *value]:
        focus = uia.GetFocusedControl()
        left, top, right, bottom = el["bounds"]
        if (not focus or not node.HasKeyboardFocus or focus.ProcessId != pid
                or not uia.ControlsAreSame(focus, hit) or not focus.IsEnabled
                or focus.IsPassword or focus.IsOffscreen):
            raise _BatchYield("[NUMBER_FOCUS] 先用该控件的访问键或 Tab 聚焦数字框，核对当前值后再设置。")
        r = focus.BoundingRectangle
        if not (left <= r.left < r.right <= right and top <= r.top < r.bottom <= bottom):
            raise _BatchYield("[RECHECK_TARGET] 数字框位置已变化。")
        pointer_ops.guard(owner, hwnd, x, y)
        desktop.shortcut(key)
        _sleep_interruptible(0.06)


def _set_number(desktop, owner, hwnd, step):
    """Set a visible integer field by live identity; never type into a guessed focus."""
    index, rev, value = step["index"], step["rev"], str(step["value"])
    target = numeric_target(hwnd, index, rev)
    if not target:
        raise _BatchYield("[STALE_INDEX] 需最新可见数字输入框。")
    el, node = target
    x, y = el["x"], el["y"]
    pointer_ops.guard(owner, hwnd, x, y)
    vp = node.GetPattern(pointer_ops.PatternId.ValuePattern)
    if not vp or vp.IsReadOnly or not str(vp.Value).strip().lstrip("+-").isdecimal():
        raise _BatchYield("[NUMBER_UNAVAILABLE] 需要可写且显示整数的输入框。")
    live = numeric_target(hwnd, index, rev)
    if not live or live[0] is not el or not uia.ControlsAreSame(node, live[1]):
        raise _BatchYield("[STALE_INDEX] 数字输入框已更新。")
    pointer_ops.guard(owner, hwnd, x, y)
    activity.update(hit={"x": x, "y": y, "pulse": True})
    try:
        hit = uia.ControlFromPoint(x, y)
        if el["type"] == "Spinner" and hit and hit.ControlTypeName == "PaneControl":
            _spinner_keys(desktop, owner, hwnd, node, hit, el, value)
        else:
            vp.SetValue(value, waitTime=0)
    except (EscapeAbortedError, ControlBlocked, _BatchYield):
        raise
    except Exception as exc:
        raise _BatchYield("[ACTION_UNCERTAIN] 数字设置结果未知，勿重放。") from exc
    owner.record_step_current()
    for _ in range(8):
        _sleep_interruptible(0.05)
        pointer_ops.guard(owner, hwnd, x, y)
        try:
            if str(vp.Value).strip() == value:
                live = numeric_target(hwnd, index, rev)
                if live and uia.ControlsAreSame(node, live[1]):
                    return f"set_number(#{index},verified={value})"
        except Exception:
            break
    raise _BatchYield("[ACTION_UNCERTAIN] 数字未确认，未提交对话框。")



# --- Local template matching (self-drawn canvases: eNSP etc.) -------------
# Templates live ONLY in process memory: max 8, each <=512x512, TTL 600s,
# purged on access. Nothing is written to disk, so no local space is used.
_TEMPLATE_STORE: dict[str, tuple[Any, float]] = {}
_TEMPLATE_TTL = 600.0
_TEMPLATE_MAX = 8


def _template_purge() -> None:
    now = time.monotonic()
    for k in [k for k, (_, exp) in _TEMPLATE_STORE.items() if exp <= now]:
        _TEMPLATE_STORE.pop(k, None)
    while len(_TEMPLATE_STORE) > _TEMPLATE_MAX:
        _TEMPLATE_STORE.pop(next(iter(_TEMPLATE_STORE)), None)


def _parse_region4(value: Any, name: str = "region") -> tuple[int, int, int, int]:
    if isinstance(value, str):
        value = json.loads(value)
    if (not isinstance(value, (list, tuple)) or len(value) != 4
            or any(isinstance(v, bool) or not isinstance(v, int) for v in value)):
        raise ValueError(f"{name} 必须是 [left, top, right, bottom] 整数。")
    l, t, r, b = value
    if r <= l or b <= t:
        raise ValueError(f"{name} 右下角必须大于左上角。")
    return l, t, r, b


def _validate_template_step(step: dict[str, Any], i: int) -> None:
    op = step["op"]
    if "region" in step:
        _parse_region4(step["region"], f"第 {i} 步 {op}.region")
    if op == "capture_template":
        l, t, r, b = _parse_region4(step.get("region"), f"第 {i} 步 capture_template.region")
        if r - l > 512 or b - t > 512 or r - l < 4 or b - t < 4:
            raise ValueError("capture_template.region 宽高需在 4–512px（模板只存内存）。")
        if not str(step.get("name") or "template").strip():
            raise ValueError("capture_template.name 不能为空。")
    if op in ("click_template", "wait_template", "hover"):
        if "threshold" in step:
            th = step["threshold"]
            if isinstance(th, bool) or not isinstance(th, (int, float)) or not 0.5 <= th <= 1.0:
                raise ValueError(f"第 {i} 步 {op}.threshold 需在 0.5–1.0。")
        if "timeout" in step and not 0 <= _parse_wait(step["timeout"]) <= 10:
            raise ValueError(f"第 {i} 步 {op}.timeout 需在 0–10 秒。")
        b64 = step.get("template_b64")
        if b64 is not None and (not isinstance(b64, str) or len(b64) > 350_000):
            raise ValueError("template_b64 需为 ≤256KB 的 base64 图片字符串。")
    if op == "hover":
        if step.get("loc") is not None:
            _parse_point(step["loc"], f"第 {i} 步 hover.loc")
        elif not (step.get("name") or step.get("template_b64")):
            raise ValueError("hover 需要 loc=[x,y] 或模板 name/template_b64。")
        ms = step.get("duration_ms", 300)
        if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not 0 <= ms <= 5000:
            raise ValueError("hover.duration_ms 需在 0–5000。")
    if op in ("click_template", "wait_template") and not (step.get("name") or step.get("template_b64")):
        raise ValueError(f"{op} 需要模板 name（先 capture_template）或 template_b64。")


def _grab_gray(region: tuple[int, int, int, int] | None):
    """In-memory screen grab -> (float32 gray array, origin_x, origin_y)."""
    import numpy as np
    from PIL import ImageGrab
    escape_guard.check()
    if region is not None:
        img = ImageGrab.grab(bbox=region)
        ox, oy = region[0], region[1]
    else:
        img = ImageGrab.grab()
        ox, oy = 0, 0
    return np.asarray(img.convert("L"), dtype=np.float32), ox, oy


def _template_array(step: dict[str, Any]):
    """Resolve template pixels from memory store or inline base64 (no disk)."""
    import numpy as np
    b64 = step.get("template_b64")
    if b64:
        import base64
        raw = base64.b64decode(b64, validate=True)
        if len(raw) > 262_144:
            raise ValueError("template_b64 解码后超过 256KB。")
        img = PILImage.open(io.BytesIO(raw))
        img.load()
        if img.width > 512 or img.height > 512 or img.width < 4 or img.height < 4:
            raise ValueError("模板图片宽高需在 4–512px。")
        return np.asarray(img.convert("L"), dtype=np.float32)
    _template_purge()
    name = str(step.get("name") or "template")
    hit = _TEMPLATE_STORE.get(name)
    if hit is None:
        raise RuntimeError(
            f"[TEMPLATE_MISSING] 内存中没有模板 {name!r}（未 capture 或已过期清理）。"
            "先 capture_template(name, region=[l,t,r,b]) 再匹配；模板不落盘。")
    return hit[0]


def _match_template(img, tpl) -> tuple[float, int, int]:
    """Normalized cross-correlation via FFT; returns (score, x, y) top-left.

    Local numpy only, no vision model: full-screen typically tens of ms.
    """
    import numpy as np
    ih, iw = img.shape
    th, tw = tpl.shape
    if th > ih or tw > iw:
        raise ValueError(f"模板 {tw}x{th} 大于搜索区域 {iw}x{ih}。")
    if iw * ih > 600_000 and th >= 16 and tw >= 16:
        # Coarse-to-fine: half-res FFT search, then exact full-res refine
        # in a +-4px window. Keeps full-screen matching in tens of ms.
        import numpy as np
        def _half(a):
            h, w = a.shape[0] // 2 * 2, a.shape[1] // 2 * 2
            return a[:h, :w].reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3)).astype(np.float32)
        small_img = _half(img)
        small_tpl = _half(tpl)
        coarse_score, sx, sy = _match_template(small_img, small_tpl)
        if coarse_score < 0.7:
            pass  # fall through to exact full-res FFT below
        else:
            best = (-1.0, min(iw - tw, sx * 2), min(ih - th, sy * 2))
            t = tpl - tpl.mean()
            t_norm = float(np.sqrt((t * t).sum())) or 1.0
            for yy in range(max(0, sy * 2 - 4), min(ih - th, sy * 2 + 4) + 1):
                for xx in range(max(0, sx * 2 - 4), min(iw - tw, sx * 2 + 4) + 1):
                    patch = img[yy:yy + th, xx:xx + tw]
                    pc = patch - patch.mean()
                    denom = float(np.sqrt((pc * pc).sum())) * t_norm
                    score = float((pc * t).sum() / denom) if denom > 1e-6 else 0.0
                    if score > best[0]:
                        best = (score, xx, yy)
            return best
    t = tpl - tpl.mean()
    t_norm = float(np.sqrt((t * t).sum()))
    if t_norm < 1.0:
        raise ValueError("模板近乎纯色，无法可靠匹配；请框选带纹理/文字的区域。")
    fh, fw = ih + th, iw + tw
    corr = np.fft.irfft2(
        np.fft.rfft2(img, (fh, fw)) * np.fft.rfft2(t[::-1, ::-1], (fh, fw)), (fh, fw)
    )[th - 1:ih, tw - 1:iw]
    # Local window sums via integral image for per-window variance.
    integ = np.zeros((ih + 1, iw + 1), dtype=np.float64)
    integ[1:, 1:] = np.cumsum(np.cumsum(img, 0, dtype=np.float64), 1, dtype=np.float64)
    integ2 = np.zeros((ih + 1, iw + 1), dtype=np.float64)
    integ2[1:, 1:] = np.cumsum(np.cumsum(img.astype(np.float64) ** 2, 0), 1)
    def _win(ii):
        return (ii[th:, tw:] - ii[:-th, tw:] - ii[th:, :-tw] + ii[:-th, :-tw])
    n = float(th * tw)
    local_var = _win(integ2) - _win(integ) ** 2 / n
    np.maximum(local_var, 0.0, out=local_var)
    denom = np.sqrt(local_var) * t_norm
    score = np.divide(corr, denom, out=np.zeros_like(corr, dtype=np.float64),
                      where=denom > 1e-6)
    idx = int(np.argmax(score))
    y, x = divmod(idx, score.shape[1])
    return float(score[y, x]), int(x), int(y)


def _wait_template_match(step: dict[str, Any], owner: Any):
    """Poll local matching until threshold or timeout (default 3s, cap 10s).

    Returns (score, cx, cy, elapsed_ms, tpl_w, tpl_h); raises on timeout
    with the best score seen so the model can tell 'absent' from 'close'.
    """
    tpl = _template_array(step)
    th, tw = tpl.shape
    region = _parse_region4(step["region"]) if step.get("region") is not None else None
    threshold = float(step.get("threshold", 0.9))
    timeout = min(10.0, _parse_wait(step.get("timeout"), 3.0))
    start = time.monotonic()
    deadline = start + timeout
    best = -1.0
    while True:
        escape_guard.check()
        owner.checkpoint_current()
        img, ox, oy = _grab_gray(region)
        score, x, y = _match_template(img, tpl)
        best = max(best, score)
        if score >= threshold:
            return (score, ox + x + tw // 2, oy + y + th // 2,
                    (time.monotonic() - start) * 1000.0, tw, th)
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"[TEMPLATE_NOT_FOUND] {timeout:.1f}s 内未匹配到模板"
                f"（最佳分数 {best:.3f} < 阈值 {threshold}）。"
                "目标可能未出现/已变化；可 hover 触发菜单后重试、缩小 region、"
                "或重新 capture_template。低分不点击。")
        _sleep_interruptible(0.03)


def _run_step(
    desktop: Any,
    owner: Any,
    step: dict[str, Any],
    *,
    ctx_cfg: dict[str, Any] | None = None,
    depth: int = 0,
) -> str:
    cfg = ctx_cfg if ctx_cfg is not None else {}
    op = step["op"]
    cfg.pop("menu_confirmed", None)
    pending_edit = cfg.get("pending_edit") if op == "verify" else cfg.pop("pending_edit", None)
    audit = cfg.get("audit")
    if audit and audit.cut is not None and op in ("paste", "paste_grid", "type", "set_value", "fill"):
        if _clipboard_seq() != audit.cut:
            audit.cut = None
            cfg.pop("transfer_seq", None)
            raise _BatchYield("[CLIPBOARD_CHANGED] 剪切后剪贴板变化，核对源和目标后再操作。")
        if op not in ("fill", "paste"):
            raise _BatchYield("[CLIPBOARD_PENDING] 仍有剪切对象。可用 fill 或聚焦文本框的短文本 paste。")
    wait_after = _parse_wait(step.get("wait_after"), _DEFAULT_WAIT_AFTER)
    escape_guard.check()
    _charge_op(cfg, 1)

    if op in {"click", "click_idx", "pick_item", "click_text", "invoke_text", "expand_text", "set_value",
              "verify_path", "verify", "fill", "activate", "graphic", "set_number", "point", "select_cell", "read_cells", "paste_grid", "paste", "type", "shortcut", "scroll", "drag", "move", "hover", "click_template"}:
        bound = step.get("window") or cfg.get("default_window")
        fg = _settled_front(owner) if bound else _foreground_root()
        resolved = cfg.pop("_resolved_step", None)
        if resolved and resolved[0] is step and resolved[2] == bound:
            dest = resolved[1]
            if dest != fg:
                raise _BatchYield("[FOCUS_CHANGED] 派发前窗口已切换，未操作。")
            if surface_title(fg) != bound:
                # Long captions and providers with no accessible title still
                # use the full resolver. Never switch to a new handle.
                if resolve_window_hwnd(bound)[0] != dest:
                    raise _BatchYield("[RECHECK_TARGET] 派发前窗口身份变化，未操作。")
        else:
            dest = resolve_window_hwnd(bound)[0] if bound else fg
        planned = cfg.pop("planned_surface", None)
        if planned:
            parent, handle, title = planned
            if (dest != handle or fg != handle or bound != title or not _expected_dialog(parent, title)
                    or cfg.get("transition") != (parent, handle)):
                raise _BatchYield("[WINDOW_UNVERIFIED] 指定所属弹窗已改变，未派发。")
        if "opening_hwnd" in cfg and "bound_dialog" not in cfg and (
                fg != cfg["opening_hwnd"] or dest != fg):
            raise _BatchYield("[WINDOW_UNVERIFIED] 原窗口已变化，未打开弹窗。")
        if "bound_dialog" in cfg:
            parent, handle, title = cfg["bound_dialog"]
            if (fg != handle or dest != handle or not owned_by(parent, handle)
                    or surface_title(handle) != title or input_warning(handle)):
                raise _BatchYield("[WINDOW_UNVERIFIED] 弹窗或所有者变化，停止后续输入。")
        if "pipeline_hwnd" in cfg and (fg != dest or dest != cfg["pipeline_hwnd"]):
            raise _BatchYield("[PIPELINE_WINDOW] 前台已变化。")
        transition = cfg.pop("transition", None)
        if transition:
            parent, active = transition
            if dest == parent and _popup_index(step) and fg == active and owned_by(parent, fg):
                warning = input_warning(parent) or input_warning(active)
                if warning:
                    raise _BatchYield(warning)
                return _invoke_popup(owner, step, parent, active, wait_after)
            if not _same_app(parent, fg):
                raise _BatchYield("[FOCUS_CHANGED] 前台已切至其他程序，未派发输入。")
        if op == "pick_item":
            raise _BatchYield("[FOCUS_CHANGED] 未检测到所属列表菜单，未派发。")
        warning = input_warning(dest) or input_warning(fg)
        if warning or not fg or not _same_app(dest, fg):
            raise _BatchYield(warning or "[FOCUS_CHANGED] 目标程序未在前台，未派发输入。")
        if op != "point" and not (op == "read_cells" and step.get("sheet") and _cooperating(owner)):
            try:
                _check_selection(owner)
            except pointer_ops.PointerStop:
                cfg["blocked_before_input"] = True
                raise
        if pending_edit is not None and op == "shortcut" and _chords(step)[0].lower() in ("enter", "return"):
            previous, control, value = pending_edit
            live = desktop._focused_control()
            if (fg != previous or live is None or not uia.ControlsAreSame(control, live)
                    or desktop._is_password(live) or desktop._read_value(live) != value):
                raise _BatchYield("[COMMIT_UNVERIFIED] 字段内容或焦点已变化，未提交。")
        cfg["last_input_hwnd"] = fg

    if op == "await_window":
        name = step["name"].strip()
        parent = cfg.get("last_input_hwnd")
        if step.get("owned") is True:
            title, handle = _await_window(owner, name, _parse_wait(step.get("timeout"), 2.5),
                                          step["check"], parent, owned=True)
            cfg["bound_dialog"] = (parent, handle, title)
            if "pipeline_hwnd" in cfg:
                cfg["pipeline_hwnd"] = handle
            cfg["expect_window"] = title
        else:
            title = _await_window(owner, name, _parse_wait(step.get("timeout"), 2.5), step.get("check"),
                                  parent)
        if "observed_dialog" in cfg:
            parent, observed = cfg["observed_dialog"]
            if observed != _foreground_root() or not _expected_dialog(parent, title):
                raise _BatchYield("[WINDOW_UNVERIFIED] 所属弹窗已变化，未重复派发。")
        if cfg.pop("submitted_hwnd", None) is not None:
            cfg["submission_observed"] = True
        cfg["default_window"] = title
        return f"await_window(foreground={title!r})" + (" [CONTROL_VERIFIED]" if step.get("check") else "")

    if op == "ensure_window":
        name = str(step.get("name") or step.get("window") or "").strip()
        if not name:
            raise ValueError("ensure_window 操作缺少 'name' 字段。")
        allow_launch = _as_bool(step.get("launch", True), "launch")
        timeout = _parse_wait(step.get("timeout"), 12.0 if allow_launch else 8.0)
        matches = find_matching_windows(name)
        if not matches and not allow_launch:
            # launch=False 时按 timeout 轮询等待目标窗口出现（如双击打开文件或应用启动过程）
            poll_deadline = time.monotonic() + max(0.2, timeout)
            while time.monotonic() < poll_deadline:
                escape_guard.check()
                owner.checkpoint_current()
                _sleep_interruptible(0.06)
                matches = find_matching_windows(name)
                if matches:
                    break
        if len(matches) > 1:
            # 若多个同名候选窗口中恰好有一个正是当前前台窗口，优先锁定前台窗口不无故暂停
            fg_cur = _foreground_root()
            fg_hits = [m for m in matches if m["hwnd"] == fg_cur]
            if len(fg_hits) == 1:
                matches = fg_hits
            else:
                cands = [{"hwnd": m["hwnd"], "title": m["title"]} for m in matches[:6]]
                raise _BatchYield(f"[WINDOW_AMBIGUOUS] ensure_window({name!r}) 匹配到 {len(matches)} 个窗口存在歧义: {cands}")
        if len(matches) == 1:
            target_hwnd = matches[0]["hwnd"]
            target_title = matches[0]["title"]
            warning = input_warning(target_hwnd)
            if warning:
                raise _BatchYield(warning)
            owner.checkpoint_current()
            if matches[0].get("iconic"):
                ctypes.windll.user32.ShowWindow(ctypes.c_void_p(int(target_hwnd)), 9)  # SW_RESTORE
            _activate_document(desktop, owner, target_hwnd, name, cfg, min(1.0, timeout))
            owner.record_step_current()
            cfg["default_window"] = target_title
            if cfg.get("expect_window") is None or not cfg.get("explicit_expect"):
                cfg["expect_window"] = target_title
            cfg["last_input_hwnd"] = target_hwnd
            return f"ensure_window(switch:{target_title!r})"
        if allow_launch and "launch" not in step and _document_title(name):
            title = _await_window(owner, name, timeout)
            cfg["default_window"] = name
            cfg["expect_window"] = name
            return f"ensure_window(foreground={title!r})"
        if not allow_launch:
            raise RuntimeError(f"ensure_window 在 {timeout:.1f}s 内未找到窗口 {name!r} (launch=False)。")
        owner.checkpoint_current()
        before_fg = _foreground_root()
        before_hwnds = _visible_top_hwnds()
        if before_fg:
            before_hwnds.add(before_fg)
        if not _fast_launch_app(desktop, name):
            desktop.app(mode="launch", name=name)
        def _wait_launch_ready(target_hwnd: int, title: str) -> str:
            """确保新启动窗口已激活到前台，并等待 UWP/WinUI3 闪屏壳加载出基础内容树（最多 1.2s）。"""
            if _foreground_root() != target_hwnd:
                try:
                    desktop.bring_window_to_top(target_hwnd)
                except Exception:
                    pass
                _sleep_interruptible(0.12)
            # 若窗口刚亮出仅有标题栏 3~5 个系统按钮（如 Win11 设置闪屏壳），短等其正文控件就绪（普通软件立即通过）
            ready_deadline = time.monotonic() + 3.0
            while time.monotonic() < ready_deadline:
                escape_guard.check()
                try:
                    root_ctrl = uia.ControlFromHandle(target_hwnd)
                    if root_ctrl is not None:
                        kids = root_ctrl.GetChildren()
                        if len(kids) >= 2:
                            grand = sum(len(c.GetChildren()) for c in kids[:4])
                            if len(kids) + grand >= 8:
                                break
                except Exception:
                    break
                _sleep_interruptible(0.1)
            live_t = surface_title(target_hwnd) or title
            cfg["default_window"] = live_t
            if cfg.get("expect_window") is None or not cfg.get("explicit_expect"):
                cfg["expect_window"] = live_t
            cfg["last_input_hwnd"] = target_hwnd
            owner.record_step_current()
            return live_t

        deadline = time.monotonic() + max(0.5, timeout)
        while time.monotonic() < deadline:
            escape_guard.check()
            found = [m for m in find_matching_windows(name) if not _is_splash_title(m.get("title"))]
            if len(found) > 1:
                raise _BatchYield("[WINDOW_AMBIGUOUS] 启动后发现多个候选。")
            if found:
                warning = input_warning(found[0]["hwnd"])
                if warning:
                    raise _BatchYield(warning)
                if _foreground_root() != found[0]["hwnd"]:
                    try:
                        desktop.bring_window_to_top(found[0]["hwnd"])
                    except Exception:
                        pass
                    _sleep_interruptible(0.08)
                    if _foreground_root() != found[0]["hwnd"]:
                        continue
                actual_title = _wait_launch_ready(found[0]["hwnd"], found[0]["title"] or name)
                if _is_splash_title(actual_title):
                    _sleep_interruptible(0.12)
                    continue
                return f"ensure_window(launch:{actual_title!r})"
            # 若输入名与实际窗口标题语言不同或带后缀（如 "eNSP" -> "eNSP_Client"，"记事本" -> "无标题 - Notepad"），
            # 优先识别新进入前台的窗口，或当前前台标题直接子串命中目标名的窗口，其次识别唯一新出现的普通顶层窗口。
            cand_hwnd = 0
            fg_now = _foreground_root()
            fg_title_now = surface_title(fg_now) if fg_now else ""
            if (
                fg_now
                and not _is_shell_window(fg_now)
                and fg_title_now
                and not _is_splash_title(fg_title_now)
                and (fg_now not in before_hwnds or name.casefold() in fg_title_now.casefold())
            ):
                cand_hwnd = fg_now
            else:
                new_tops = [
                    h for h in (_visible_top_hwnds() - before_hwnds)
                    if not _is_shell_window(h) and surface_title(h) and not _is_splash_title(surface_title(h))
                ]
                if len(new_tops) == 1:
                    cand_hwnd = new_tops[0]
            if cand_hwnd:
                actual_title = surface_title(cand_hwnd)
                if actual_title and not _is_splash_title(actual_title):
                    warning = input_warning(cand_hwnd)
                    if warning:
                        raise _BatchYield(warning)
                    _sleep_interruptible(0.06)
                    actual_title = _wait_launch_ready(cand_hwnd, actual_title)
                    if _is_splash_title(actual_title):
                        _sleep_interruptible(0.12)
                        continue
                    if _foreground_root() == cand_hwnd:
                        return f"ensure_window(launch:{actual_title!r})"
            _sleep_interruptible(0.06)
        # 超时收尾兜底：若目标软件刚好在最后一刻落到前台且标题命中，绝不误报超时
        fg_end = _foreground_root()
        fg_end_title = surface_title(fg_end) if fg_end else ""
        if fg_end and fg_end_title and not _is_splash_title(fg_end_title) and name.casefold() in fg_end_title.casefold():
            warning = input_warning(fg_end)
            if warning:
                raise _BatchYield(warning)
            actual_title = _wait_launch_ready(fg_end, fg_end_title)
            return f"ensure_window(launch:{actual_title!r})"
        raise RuntimeError(f"ensure_window 启动 {name!r} 后在 {timeout:.1f}s 内未检测到窗口。")

    if op == "expect":
        query = str(step.get("text", "")).strip()
        absent = str(step.get("absent", "")).strip()
        if not query and not absent:
            raise ValueError("expect 操作至少需要 'text' 或 'absent' 字段。")
        mode = str(step.get("mode", "auto"))
        exact = _as_bool(step.get("exact", False), "exact")
        timeout = _parse_wait(step.get("timeout"), 3.0)
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        deadline = time.monotonic() + timeout
        while True:
            escape_guard.check()
            ok = True
            reason = ""
            if query:
                hit = find_text(query, hwnd=eff_hwnd, region=eff_region, mode=mode, exact=exact, timeout=0.0)
                if not hit:
                    ok = False
                    reason = f"未出现 {query!r}"
            if ok and absent:
                ahit = find_text(absent, hwnd=eff_hwnd, region=eff_region, mode=mode, exact=exact, timeout=0.0)
                if ahit:
                    ok = False
                    reason = f"仍存在 {absent!r}"
            if ok:
                return f"expect(ok:{query or '!'+absent})"
            if time.monotonic() >= deadline:
                raise RuntimeError(f"expect 断言超时 ({timeout:.1f}s): {reason}")
            end_sleep = min(deadline, time.monotonic() + 0.08)
            while time.monotonic() < end_sleep:
                escape_guard.check()
                time.sleep(0.025)

    if op == "capture_template":
        region = _parse_region4(step.get("region"), "capture_template.region")
        arr, _, _ = _grab_gray(region)
        if float(arr.std()) < 1.0:
            raise ValueError("capture_template 框选区域近乎纯色，无法可靠匹配；请框带纹理/文字处。")
        _template_purge()
        name = str(step.get("name") or "template")
        _TEMPLATE_STORE[name] = (arr, time.monotonic() + _TEMPLATE_TTL)
        _template_purge()
        return (f"capture_template({name!r}, {arr.shape[1]}x{arr.shape[0]}, "
                f"memory={arr.nbytes // 1024}KB, ttl={int(_TEMPLATE_TTL)}s, disk=0)")

    if op == "wait_template":
        score, cx, cy, ms, tw, th = _wait_template_match(step, owner)
        return f"wait_template(found@({cx},{cy}), score={score:.3f}, {ms:.0f}ms, tpl={tw}x{th})"

    if op == "click_template":
        score, cx, cy, ms, tw, th = _wait_template_match(step, owner)
        off = step.get("offset")
        if off is not None:
            dx, dy = _parse_point(off, "click_template.offset")
            cx, cy = cx + dx, cy + dy
        click_step = {
            "op": "click", "loc": [cx, cy],
            "button": step.get("button", "left"),
            "clicks": step.get("clicks", 1),
            "pointer": step.get("pointer", "transient"),
            "_bound_hwnd": _foreground_root_stable(),
        }
        out = _click_effect_check(step, cx, cy, lambda: _fast_click(desktop, owner, click_step, wait_after))
        return f"click_template(@({cx},{cy}), score={score:.3f}, match={ms:.0f}ms, {out})"

    if op == "hover":
        if step.get("loc") is not None:
            hx, hy = _parse_point(step["loc"], "hover.loc")
            note = ""
        else:
            score, hx, hy, ms, tw, th = _wait_template_match(step, owner)
            note = f", score={score:.3f}, match={ms:.0f}ms"
        desktop._validate_screen_point(hx, hy)
        _shared(owner)
        owner.checkpoint_current()
        activity.update(hit={"x": hx, "y": hy, "pulse": False})
        uia.SetCursorPos(hx, hy)
        uia.AbsoluteMouseEvent(0, hx, hy)
        owner.record_step_current()
        dwell = min(5000.0, max(0.0, float(step.get("duration_ms", 300)))) / 1000.0
        if dwell > 0:
            _sleep_interruptible(dwell)
        owner.checkpoint_current()
        return f"hover({hx},{hy}, dwell={int(dwell * 1000)}ms{note})"

    if op == "visual_click":
        target = str(step.get("target") or "").strip()
        if not target:
            raise ValueError("visual_click 操作缺少 'target' 目标描述。")
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        active_hwnd = eff_hwnd or _foreground_root_stable()
        warning = input_warning(active_hwnd) if active_hwnd else ""
        if warning:
            raise _BatchYield(warning)
        res = vision_cerebellum.locate_target(target, region=eff_region)
        if not res["found"]:
            raise RuntimeError(
                f"visual_click 未在画面中找到 {target!r} ({res['note']}, {res['elapsed']}s)。"
                "[VISUAL_RECOVERY] 目标可能在折叠的功能区组/下拉面板里：先 click_text 点开折叠组"
                "（如 Excel 字体组折叠成单个'字体'按钮）再找；广告/侧边面板遮挡时先关闭；"
                "或给本步设 on_error='skip' 让整批继续。")
        _refine_note = ""
        if eff_region is None and step.get("refine", True):
            # 全屏截图被压到 1280 宽送视觉模型，坐标误差可达数十像素；
            # 对首次定位点裁 360x360 小图复核（不降采样），用复核坐标点击。
            _cx, _cy = res["x"], res["y"]
            _crop = [max(0, _cx - 180), max(0, _cy - 180), _cx + 180, _cy + 180]
            try:
                _r2 = vision_cerebellum.locate_target(target, region=_crop)
            except Exception:
                _r2 = None
            if _r2 and _r2.get("found"):
                _dx, _dy = _r2["x"] - _cx, _r2["y"] - _cy
                if abs(_dx) <= 180 and abs(_dy) <= 180:
                    _refine_note = f", refined=({_cx},{_cy})->({_r2['x']},{_r2['y']})"
                    res = dict(res, x=_r2["x"], y=_r2["y"])
        click_step = {
            "op": "click",
            "loc": [res["x"], res["y"]],
            "button": step.get("button", "left"),
            "clicks": step.get("clicks", 1),
            "pointer": step.get("pointer", "transient"),
            "_bound_hwnd": active_hwnd,
        }
        # UIA name check: similar icons (fill vs font color) get confused by
        # vision; report the hit control's name and warn on semantic clash.
        hit_name = ""
        try:
            _hit = uia.ControlFromPoint(res["x"], res["y"])
            if _hit is not None:
                hit_name = str(getattr(_hit, "Name", "") or "").strip()
                _parent = _hit.GetParentControl()
                if not hit_name and _parent is not None:
                    hit_name = str(getattr(_parent, "Name", "") or "").strip()
        except Exception:
            hit_name = ""
        _pairs = (("填充", "字体颜色"), ("字体颜色", "填充"), ("fill", "font color"), ("font color", "fill"),
                  ("最大化", "还原"), ("maximize", "restore"))
        _clash = next((b for a, b in _pairs if a in target.lower() and b in hit_name.lower()), "")
        if not _clash:
            # Palette cells are dense; vision can be off by one cell
            # (blue -> yellow). If target names a color and the hit UIA
            # control names a different color, refuse the click.
            _colors = {"蓝": "blue", "绿": "green", "橙": "orange", "黄": "yellow",
                       "红": "red", "白": "white", "黑": "black", "紫": "purple",
                       "粉": "pink", "灰": "gray", "棕": "brown", "青": "cyan"}
            _want = {c for c in _colors if c in target} | {c for c, e in _colors.items() if e in target.lower()}
            _got = {c for c in _colors if c in hit_name} | {c for c, e in _colors.items() if e in hit_name.lower()}
            if _want and _got and not (_want & _got):
                _clash = "/".join(sorted(_got))
        if _clash:
            raise RuntimeError(
                f"[VISUAL_MISMATCH] visual_click 目标 {target!r} 命中的 UIA 控件名为 {hit_name!r}，"
                f"含 {_clash!r}，疑似点混相近图标，已取消点击。核对坐标/改用 click_text 后重试。")
        out = _click_effect_check(step, res["x"], res["y"], lambda: _fast_click(desktop, owner, click_step, wait_after))
        _hit_note = f", uia_hit={hit_name!r}" if hit_name else ""
        return f"visual_click({target!r}@{res['x']},{res['y']}, {res['elapsed']}s{_refine_note}{_hit_note}, {out})"

    if op == "visual_drag":
        from_target = str(step.get("from_target") or "").strip()
        to_target = str(step.get("to_target") or "").strip()
        from_loc_raw = step.get("from_loc") or step.get("from")
        to_loc_raw = step.get("loc") or step.get("to")
        if not (from_target or from_loc_raw) or not (to_target or to_loc_raw):
            raise ValueError("visual_drag 需要起点(from_target/from_loc)与终点(to_target/loc)。")
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        active_hwnd = eff_hwnd or _foreground_root_stable()
        warning = input_warning(active_hwnd) if active_hwnd else ""
        if warning:
            raise _BatchYield(warning)
        elapsed_v = 0.0
        if from_target and to_target:
            pair = vision_cerebellum.locate_pair(from_target, to_target, region=eff_region)
            elapsed_v = pair["elapsed"]
            if not pair["found"]:
                raise RuntimeError(f"visual_drag 定位失败 ({pair['note']}, {elapsed_v}s)。")
            src_pt, dst_pt = pair["from_loc"], pair["to_loc"]
        else:
            if from_target:
                r1 = vision_cerebellum.locate_target(from_target, region=eff_region)
                elapsed_v += r1["elapsed"]
                if not r1["found"]:
                    raise RuntimeError(f"visual_drag 未找到起点 {from_target!r} ({r1['note']})。")
                src_pt = [r1["x"], r1["y"]]
            else:
                src_pt = list(_parse_point(from_loc_raw, "from_loc"))
            if to_target:
                r2 = vision_cerebellum.locate_target(to_target, region=eff_region)
                elapsed_v += r2["elapsed"]
                if not r2["found"]:
                    raise RuntimeError(f"visual_drag 未找到终点 {to_target!r} ({r2['note']})。")
                dst_pt = [r2["x"], r2["y"]]
            else:
                dst_pt = list(_parse_point(to_loc_raw, "loc"))
        drag_step = {
            "op": "drag",
            "from_loc": src_pt,
            "loc": dst_pt,
            "duration": step.get("duration", 0.22),
            "pointer": step.get("pointer", "transient"),
            "_bound_hwnd": active_hwnd,
        }
        out = _fast_drag(desktop, owner, drag_step, wait_after)
        return f"visual_drag({src_pt}->{dst_pt}, {elapsed_v:.2f}s, {out})"

    if op == "visual_check":
        question = str(step.get("question") or "").strip()
        if not question:
            raise ValueError("visual_check 操作缺少 'question' 检查内容。")
        key = str(step.get("as") or step.get("name") or "").strip()
        must_pass = _as_bool(step.get("must_pass", False), "must_pass")
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        active_hwnd = eff_hwnd or _foreground_root_stable()
        warning = input_warning(active_hwnd) if active_hwnd else ""
        if warning:
            raise _BatchYield(warning)
        res = vision_cerebellum.check_visual(question, region=eff_region)
        verdict = "PASS" if res["pass"] else "FAIL"
        if key:
            cfg.setdefault("collected", {})[key] = {"pass": res["pass"], "answer": res["answer"]}
        if must_pass and not res["pass"]:
            raise _BatchYield(f"[VISUAL_CHECK_FAILED] {res['answer']} ({res['elapsed']}s)")
        return f"visual_check({verdict}, {res['elapsed']}s): {res['answer']}"

    if op == "read_ocr":
        key = str(step.get("as") or step.get("name") or "").strip()
        with_coords = _as_bool(step.get("with_coords", False), "with_coords")
        max_lines = max(5, min(150, int(step.get("max_lines", 60))))
        _, _, eff_region = _resolve_step_scope(step, cfg)
        escape_guard.check()
        ocr_rows = find_ocr_lines(region=eff_region)
        out_lines: list[str] = []
        for row in ocr_rows[:max_lines]:
            txt = (row.get("text") or "").strip()
            if not txt:
                continue
            if with_coords and row.get("rect"):
                r = row["rect"]
                cx = (int(r[0]) + int(r[2])) // 2
                cy = (int(r[1]) + int(r[3])) // 2
                out_lines.append(f"{txt} @({cx},{cy})")
            else:
                out_lines.append(txt)
        if key:
            cfg.setdefault("collected", {})[key] = out_lines
        if not out_lines:
            return "read_ocr(0 行)"
        joined = "\n  ".join(out_lines)
        return f"read_ocr({len(out_lines)} 行):\n  {joined}"

    if op == "read":
        key = str(step.get("as") or step.get("name") or "data").strip()
        section = step.get("section")
        until = step.get("until")
        scroll_if_missing = _as_bool(step.get("scroll_if_missing", False), "scroll_if_missing")
        max_scrolls = max(0, min(10, int(step.get("max_scrolls", 4))))
        max_lines = max(5, min(120, int(step.get("max_lines", 40))))
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        if eff_hwnd is None:
            eff_hwnd, _, _ = resolve_window_hwnd(None)

        lines: list[str] = []
        source = "uia"
        for attempt in range(max_scrolls + 1):
            escape_guard.check()
            lines = extract_window_section_text(
                eff_hwnd,
                section=str(section) if section else None,
                until=str(until) if until else None,
                region=eff_region if step.get("region") is not None else None,
            )
            if not lines:
                # UIA 树为空/无匹配章节时自动退回 OCR 行读取
                ocr_rows = find_ocr_lines(region=eff_region)
                sec_low = str(section or "").strip().lower()
                until_low = str(until or "").strip().lower()
                collecting = not sec_low
                tmp_lines: list[str] = []
                for row in ocr_rows:
                    txt = row["text"]
                    low = txt.lower()
                    if not collecting:
                        if sec_low in low:
                            collecting = True
                        else:
                            continue
                    elif until_low and until_low in low and tmp_lines:
                        break
                    tmp_lines.append(txt)
                if tmp_lines:
                    lines = tmp_lines
                    source = "ocr"
            if _has_meaningful_section_content(lines, str(section) if section else None):
                break
            if not scroll_if_missing or attempt >= max_scrolls:
                break
            _fast_scroll(desktop, owner, direction="down", wheel_times=4, interval=0.04, hwnd=eff_hwnd)
            _sleep_interruptible(0.06)

        collected = cfg.setdefault("collected", {})
        collected[key] = {"source": source, "lines": lines[:max_lines], "truncated": len(lines) > max_lines}
        return f"read({key!r},{source},{len(lines)} lines)"

    if op == "yield":
        reason = str(step.get("reason") or "主动暂停等待主模型决策").strip()
        raise _BatchYield(reason)

    if op == "click":
        res = _fast_click(desktop, owner, dict(step, _bound_hwnd=fg), wait_after)
        return res

    if op == "click_idx":
        raw_idx = step.get("index")
        if raw_idx is None or isinstance(raw_idx, bool):
            raise ValueError("click_idx 操作缺少整数 'index' 字段。")
        idx = int(raw_idx)
        rev_raw = step.get("rev")
        rev_val = int(rev_raw) if rev_raw is not None and not isinstance(rev_raw, bool) else None
        optional = _as_bool(step.get("optional", False), "optional")
        dx = int(step.get("dx", 0))
        dy = int(step.get("dy", 0))
        el = get_cached_element(idx, window=bound, rev=rev_val, dx=dx, dy=dy)
        if (not el and bound and rev_val and not dx and not dy and not optional
                and step.get("button", "left") == "left" and step.get("clicks", 1) == 1
                and step.get("pointer", "auto") in ("auto", "virtual")
                and _cooperating(owner) and fg == dest and not transition):
            # A layout change can precede the next snapshot. Resolve the
            # original runtime ID live, waiting only before the first invoke.
            pending = pending_button(fg, bound, idx, rev_val)
            target = None if pending else refreshed_button(fg, bound, idx, rev_val)
            if pending or target:
                if pending:
                    name, identity = pending
                    live, current = None, rev_val
                else:
                    name, live, current = target
                    identity = None
                escape_guard.check()
                owner.checkpoint_current()
                _check_selection(owner)
                result = pointer_ops.activate(owner, fg, "Button", name, _sleep_interruptible,
                                              expected=live, identity=identity)
                activity.result("recovered")
                if wait_after:
                    _sleep_interruptible(wait_after)
                return f"click_idx(#{idx} revalidated rev={rev_val}->{current}, {result})"
        rev_relaxed = False
        if not el and rev_val is not None:
            # 忽略过期 rev 直接取最新缓存坐标，由模型自行判断是否需要刷新界面
            el = get_cached_element(idx, window=bound, rev=None, dx=dx, dy=dy)
            rev_relaxed = bool(el)
        if not el and fg:
            # 主窗缓存未命中时，若当前前台为同进程弹窗/浮层（如“颜色”“另存为”），自动补查前台弹窗缓存
            fg_live = _foreground_root_stable(retries=2, interval=0.02)
            if fg_live and _same_app(fg, fg_live):
                fg_title = surface_title(fg_live)
                if fg_title and fg_title != bound:
                    el = get_cached_element(idx, window=fg_title, rev=rev_val, dx=dx, dy=dy)
                    if not el and rev_val is not None:
                        el = get_cached_element(idx, window=fg_title, rev=None, dx=dx, dy=dy)
                        rev_relaxed = bool(el)
        if not el:
            if optional:
                return f"click_idx(#{idx}): skipped(not cached)"
            raise RuntimeError(f"click_idx 未找到缓存编号 [#{idx}]，请先刷新窗口状态。")
        click_step = {
            "loc": [int(el["x"]) + dx, int(el["y"]) + dy],
            "button": step.get("button", "left"),
            "clicks": step.get("clicks", 1),
        }
        click_step.update(pointer=step.get("pointer", "auto"), _bound_hwnd=fg)
        _fast_click(desktop, owner, click_step, wait_after)
        tag = ",rev_relaxed" if rev_relaxed else ""
        return f"click_idx(#{idx} {el.get('name', '')!r}@{el['x']+dx},{el['y']+dy}{tag})"

    if op == "click_text":
        query = str(step.get("text", "")).strip()
        if not query:
            raise ValueError("click_text 操作缺少 'text' 字段。")
        mode = str(step.get("mode", "auto"))
        exact = _as_bool(step.get("exact", False), "exact")
        index = int(step.get("index", 0))
        timeout = _parse_wait(step.get("timeout"), 2.0)
        optional = _as_bool(step.get("optional", False), "optional")
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        use_native = (eff_hwnd == fg and step.get("button", "left") == "left"
                      and int(step.get("clicks", 1)) == 1
                      and not int(step.get("dx", 0)) and not int(step.get("dy", 0))
                      and (step.get("pointer") == "virtual"
                           or (step.get("pointer", "auto") == "auto" and _cooperating(owner))))
        hit = find_text(
            query,
            hwnd=eff_hwnd,
            region=eff_region,
            mode=mode,
            exact=exact,
            index=index,
            timeout=timeout,
            keep_control=use_native,
        )
        if not hit:
            if optional:
                return f"click_text({query!r}): skipped(not found)"
            raise RuntimeError(f"未找到文字 {query!r} (mode={mode}, timeout={timeout:.1f}s)")
        if use_native and pointer_ops.invoke_named_button(owner, fg, hit):
            if wait_after > 0:
                _sleep_interruptible(wait_after)
            return f"click_text({query!r},uia_invoke)"
        dx = int(step.get("dx", 0))
        dy = int(step.get("dy", 0))
        click_step = {
            "loc": [hit["x"] + dx, hit["y"] + dy],
            "button": step.get("button", "left"),
            "clicks": step.get("clicks", 1),
        }
        click_step.update(pointer=step.get("pointer", "auto"), _bound_hwnd=fg)
        _fast_click(desktop, owner, click_step, wait_after)
        return f"click_text({query!r}@{hit['x']+dx},{hit['y']+dy},{hit['source']})"

    if op == "invoke_text":
        query = str(step.get("text", "")).strip()
        if not query:
            raise ValueError("invoke_text 操作缺少 'text' 字段。")
        exact = _as_bool(step.get("exact", False), "exact")
        index = int(step.get("index", 0))
        fallback_click = _as_bool(step.get("fallback_click", True), "fallback_click")
        optional = _as_bool(step.get("optional", False), "optional")
        mode = str(step.get("mode", "auto"))
        timeout = _parse_wait(step.get("timeout"), 1.5 if fallback_click else 0.0)
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        hit = uia_action_by_text(
            query, action="invoke", hwnd=eff_hwnd, region=eff_region, exact=exact, index=index
        )
        if hit:
            activity.update(hit=hit)
            owner.record_step_current()
            if wait_after > 0:
                _sleep_interruptible(wait_after)
            return f"invoke_text({query!r},{hit['source']})"
        if fallback_click:
            fhit = find_text(
                query,
                hwnd=eff_hwnd,
                region=eff_region,
                mode=mode,
                exact=exact,
                index=index,
                timeout=timeout,
            )
            if fhit:
                dx = int(step.get("dx", 0))
                dy = int(step.get("dy", 0))
                _fast_click(
                    desktop,
                    owner,
                    {
                        "loc": [fhit["x"] + dx, fhit["y"] + dy], "_bound_hwnd": fg,
                        "button": step.get("button", "left"),
                        "clicks": step.get("clicks", 1),
                    },
                    wait_after,
                )
                return f"invoke_text({query!r}->click@{fhit['x']+dx},{fhit['y']+dy},{fhit['source']})"
        if optional:
            return f"invoke_text({query!r}): skipped(not found)"
        raise RuntimeError(f"invoke_text 未命中控件 {query!r}。")

    if op == "expand_text":
        query = str(step.get("text", "")).strip()
        if not query:
            raise ValueError("expand_text 操作缺少 'text' 字段。")
        collapse_flag = _as_bool(step.get("collapse", False), "collapse")
        state = str(step.get("state", "collapse" if collapse_flag else "expand")).strip().lower()
        if state not in ("expand", "collapse"):
            raise ValueError(f"expand_text 的 state 仅支持 'expand'/'collapse'，收到 {state!r}")
        exact = _as_bool(step.get("exact", False), "exact")
        index = int(step.get("index", 0))
        fallback_click = _as_bool(step.get("fallback_click", True), "fallback_click")
        optional = _as_bool(step.get("optional", False), "optional")
        mode = str(step.get("mode", "auto"))
        timeout = _parse_wait(step.get("timeout"), 1.5 if fallback_click else 0.0)
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        hit = uia_action_by_text(
            query, action=state, hwnd=eff_hwnd, region=eff_region, exact=exact, index=index
        )
        if hit:
            activity.update(hit=hit)
            owner.record_step_current()
            if wait_after > 0:
                _sleep_interruptible(wait_after)
            return f"expand_text({query!r},uia_{state})"
        if fallback_click:
            fhit = find_text(
                query,
                hwnd=eff_hwnd,
                region=eff_region,
                mode=mode,
                exact=exact,
                index=index,
                timeout=timeout,
            )
            if fhit:
                _fast_click(
                    desktop, owner, {"loc": [fhit["x"], fhit["y"]], "_bound_hwnd": fg}, wait_after
                )
                return f"expand_text({query!r}->click@{fhit['x']},{fhit['y']},{fhit['source']})"
        if optional:
            return f"expand_text({query!r}): skipped(not found)"
        raise RuntimeError(f"expand_text 未命中控件 {query!r}。")

    if op == "set_value":
        if "value" not in step:
            raise ValueError("set_value 操作缺少 'value' 字段。")
        val = "" if step["value"] is None else str(step["value"])
        fallback_paste = _as_bool(step.get("fallback_paste", True), "fallback_paste")
        press_enter = _as_bool(step.get("press_enter", False), "press_enter")
        clear_on_paste = _as_bool(step.get("clear", True), "clear")
        exact = _as_bool(step.get("exact", False), "exact")
        optional = _as_bool(step.get("optional", False), "optional")
        mode = str(step.get("mode", "auto"))
        timeout = _parse_wait(step.get("timeout"), 1.5 if fallback_paste else 0.0)
        eff_window, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)

        def _safe_press_enter() -> None:
            if not press_enter:
                return
            escape_guard.check()
            err = _check_expect_window(cfg.get("expect_window"), 0)
            if err:
                raise RuntimeError(f"set_value 后拒绝盲发 Enter：{err}")
            desktop.shortcut("enter")

        # 定位方式 1：按 WindowState 缓存的 [#index]
        raw_idx = step.get("index")
        rev_raw = step.get("rev")
        rev_val = int(rev_raw) if rev_raw is not None and not isinstance(rev_raw, bool) else None
        target_text = str(step.get("target") or step.get("name") or step.get("text") or "").strip()
        loc_raw = step.get("loc")

        if raw_idx is not None and not isinstance(raw_idx, bool) and not target_text:
            idx = int(raw_idx)
            el = get_cached_element(idx, window=eff_window, rev=rev_val)
            if not el:
                if optional:
                    return f"set_value(#{idx}): skipped(not cached/stale)"
                raise _BatchYield(f"[STALE_INDEX] 无法确认 [#{idx}] rev={rev_val} 的当前目标，未操作。请先核对返回的窗口状态，使用新的编号与 rev。")
            pt_x, pt_y = int(el["x"]), int(el["y"])
            hit = uia_action_by_point(pt_x, pt_y, action="set_value", value=val)
            if hit:
                activity.update(hit=hit)
                _safe_press_enter()
                owner.record_step_current()
                if wait_after > 0:
                    _sleep_interruptible(wait_after)
                return f"set_value(#{idx},uia,len={len(val)}{',enter' if press_enter else ''})"
            if fallback_paste:
                _paste_text(
                    desktop,
                    owner,
                    {"loc": [pt_x, pt_y], "text": val, "clear": clear_on_paste, "press_enter": press_enter},
                    wait_after,
                    hwnd=fg,
                )
                return f"set_value(#{idx}->paste,len={len(val)}{',enter' if press_enter else ''})"
            if optional:
                return f"set_value(#{idx}): skipped(no ValuePattern)"
            raise RuntimeError(f"控件 [#{idx}] 不支持 ValuePattern。")

        # 定位方式 2：按文字名称
        if target_text:
            text_idx = int(step.get("match_index", step.get("index", 0)))
            hit = uia_action_by_text(
                target_text,
                action="set_value",
                value=val,
                hwnd=eff_hwnd,
                region=eff_region,
                exact=exact,
                index=text_idx,
            )
            if hit:
                activity.update(hit=hit)
                _safe_press_enter()
                owner.record_step_current()
                if wait_after > 0:
                    _sleep_interruptible(wait_after)
                return f"set_value({target_text!r},uia,len={len(val)}{',enter' if press_enter else ''})"
            if fallback_paste:
                # 仅允许回落到可编辑控件类型，严禁点中同名按钮后 Ctrl+A 覆盖正文
                fhit = find_text(
                    target_text,
                    hwnd=eff_hwnd,
                    region=eff_region,
                    mode="uia" if mode == "auto" else mode,
                    exact=exact,
                    index=text_idx,
                    timeout=timeout,
                    control_types=_EDITABLE_CONTROL_TYPES,
                )
                if fhit:
                    _paste_text(
                        desktop,
                        owner,
                        {
                            "loc": [fhit["x"], fhit["y"]],
                            "text": val,
                            "clear": clear_on_paste,
                            "press_enter": press_enter,
                        },
                        wait_after,
                        hwnd=fg,
                    )
                    return f"set_value({target_text!r}->paste@{fhit['x']},{fhit['y']},len={len(val)}{',enter' if press_enter else ''})"
            if optional:
                return f"set_value({target_text!r}): skipped(not found)"
            raise RuntimeError(f"set_value 未找到可写控件 {target_text!r}。")

        # 定位方式 3：按坐标 loc
        if loc_raw is not None:
            px, py = _parse_point(loc_raw, "loc")
            hit = uia_action_by_point(px, py, action="set_value", value=val)
            if hit:
                activity.update(hit=hit)
                _safe_press_enter()
                owner.record_step_current()
                if wait_after > 0:
                    _sleep_interruptible(wait_after)
                return f"set_value(({px},{py}),uia,len={len(val)}{',enter' if press_enter else ''})"
            if fallback_paste:
                _paste_text(
                    desktop,
                    owner,
                    {"loc": [px, py], "text": val, "clear": clear_on_paste, "press_enter": press_enter},
                    wait_after,
                    hwnd=fg,
                )
                return f"set_value(({px},{py})->paste,len={len(val)}{',enter' if press_enter else ''})"
            if optional:
                return f"set_value(({px},{py})): skipped(no ValuePattern)"
            raise RuntimeError(f"坐标 ({px},{py}) 控件不支持 ValuePattern。")

        raise ValueError("set_value 必须提供 'index'、'target'/'name'/'text' 或 'loc' 之一。")

    if op == "if_text":
        if depth >= _MAX_CONTROL_DEPTH:
            raise ValueError(f"流程控制嵌套深度超过上限 {_MAX_CONTROL_DEPTH}。")
        query = str(step.get("text", "")).strip()
        if not query:
            raise ValueError("if_text 操作缺少 'text' 字段。")
        mode = str(step.get("mode", "auto"))
        exact = _as_bool(step.get("exact", False), "exact")
        timeout = _parse_wait(step.get("timeout"), 0.0)
        then_raw = step.get("then", [])
        else_raw = step.get("else", [])
        then_steps = _parse_steps(then_raw, allow_empty=True, max_steps=_MAX_NESTED_STEPS) if then_raw else []
        else_steps = _parse_steps(else_raw, allow_empty=True, max_steps=_MAX_NESTED_STEPS) if else_raw else []
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        hit = find_text(query, hwnd=eff_hwnd, region=eff_region, mode=mode, exact=exact, timeout=timeout)
        branch_name = "then" if hit else "else"
        chosen = then_steps if hit else else_steps
        sub_logs = _run_nested_steps(desktop, owner, chosen, cfg, depth, f"if_text({branch_name})")
        if not sub_logs:
            return f"if_text({query!r}->{branch_name}: empty)"
        return f"if_text({query!r}->{branch_name}[{'; '.join(sub_logs)}])"

    if op == "while_not_text":
        if depth >= _MAX_CONTROL_DEPTH:
            raise ValueError(f"流程控制嵌套深度超过上限 {_MAX_CONTROL_DEPTH}。")
        query = str(step.get("text", "")).strip()
        if not query:
            raise ValueError("while_not_text 操作缺少 'text' 字段。")
        body_raw = step.get("steps")
        body_steps = _parse_steps(body_raw, allow_empty=False, max_steps=_MAX_NESTED_STEPS)
        max_iters = int(step.get("max_iters", 8))
        if max_iters < 1 or max_iters > _MAX_WHILE_ITERS:
            raise ValueError(f"while_not_text 的 max_iters 必须在 1~{_MAX_WHILE_ITERS} 之间。")
        mode = str(step.get("mode", "auto"))
        exact = _as_bool(step.get("exact", False), "exact")
        check_first = _as_bool(step.get("check_first", True), "check_first")
        optional = _as_bool(step.get("optional", False), "optional")
        wait_between = _parse_wait(step.get("wait_between"), 0.08)
        safe_margin_bottom = max(0, int(step.get("safe_margin_bottom", 0)))
        margin_scroll_wheels = max(1, min(10, int(step.get("margin_scroll_wheels", 3))))
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)

        def _maybe_margin_scroll(hit_item: dict[str, Any]) -> str:
            if safe_margin_bottom <= 0:
                return ""
            bottom_edge = eff_region[3] if eff_region else uia.GetVirtualScreenRect()[3]
            if int(hit_item["y"]) > bottom_edge - safe_margin_bottom:
                _fast_scroll(
                    desktop,
                    owner,
                    scroll_type="vertical",
                    direction="down",
                    wheel_times=margin_scroll_wheels,
                    interval=0.04,
                )
                _sleep_interruptible(0.05)
                return f",margin_scroll({margin_scroll_wheels})"
            return ""

        for i in range(1, max_iters + 1):
            escape_guard.check()
            if check_first or i > 1:
                hit = find_text(query, hwnd=eff_hwnd, region=eff_region, mode=mode, exact=exact, timeout=0.0)
                if hit:
                    extra = _maybe_margin_scroll(hit)
                    return f"while_not_text({query!r}: found@{hit['x']},{hit['y']} after {i-1} iters{extra})"
            _run_nested_steps(desktop, owner, body_steps, cfg, depth, f"while_not_text#{i}")
            if wait_between > 0:
                _sleep_interruptible(wait_between)

        # 循环结束后再复检一次，避免最后一步恰好把目标翻出来却误报超时
        hit = find_text(query, hwnd=eff_hwnd, region=eff_region, mode=mode, exact=exact, timeout=0.0)
        if hit:
            extra = _maybe_margin_scroll(hit)
            return f"while_not_text({query!r}: found@{hit['x']},{hit['y']} after {max_iters} iters{extra})"
        if optional:
            return f"while_not_text({query!r}): not found after {max_iters} iters (optional)"
        raise RuntimeError(f"while_not_text({query!r}) 达最大轮数 {max_iters} 仍未出现。")

    if op == "wait_text":
        query = str(step.get("text", "")).strip()
        if not query:
            raise ValueError("wait_text 操作缺少 'text' 字段。")
        mode = str(step.get("mode", "auto"))
        exact = _as_bool(step.get("exact", False), "exact")
        timeout = _parse_wait(step.get("timeout"), 3.0)
        optional = _as_bool(step.get("optional", False), "optional")
        _, eff_hwnd, eff_region = _resolve_step_scope(step, cfg)
        hit = find_text(query, hwnd=eff_hwnd, region=eff_region, mode=mode, exact=exact, timeout=timeout)
        if not hit:
            if optional:
                return f"wait_text({query!r}): skipped(timeout)"
            raise RuntimeError(f"等待文字 {query!r} 超时 ({timeout:.1f}s)")
        return f"wait_text({query!r}@{hit['x']},{hit['y']},{hit['source']})"

    if op in ("graphic", "set_number", "activate", "fill", "verify") and (not bound or dest != fg):
        raise _BatchYield("[FOCUS_CHANGED] 需绑定当前前台窗口。")
    if op in ("fill", "verify"):
        def replace_field(identity, value):
            if "transfer_seq" in cfg or (audit and audit.cut is not None):
                seq = cfg.get("transfer_seq")
                if seq is None or not value or len(value) > 128 or not value.isprintable():
                    raise _BatchYield("[CLIPBOARD_PENDING] 请用短的可打印文字或原生控件定位。")
                def ensure_edit():
                    escape_guard.check()
                    owner.checkpoint_current()
                    _check_selection(owner)
                    if (_foreground_root() != fg or _clipboard_seq() != seq
                            or not identity.HasKeyboardFocus or desktop._is_password(identity)
                            or not uia.ControlsAreSame(identity, desktop._focused_control())):
                        raise _BatchYield("[RECHECK_TARGET] 选择或剪贴板变化，核对字段后再操作。")
                _charge_op(cfg, 2)
                if not identity.HasKeyboardFocus:
                    identity.SetFocus()
                    _sleep_interruptible(.04)
                ensure_edit()
                desktop.shortcut("ctrl+a")
                owner.record_step_current()
                ensure_edit()
                encoded = value.encode("utf-16-le")
                events = [uia.KeyboardInput(0, int.from_bytes(encoded[j:j+2], "little"), flag)
                          for j in range(0, len(encoded), 2) for flag in (4, 6)]
                if uia.SendInput(*events) != len(events):
                    raise _BatchYield("[ACTION_UNCERTAIN] 字段可能部分写入，重新读取，禁止重放。")
                owner.record_step_current()
                ensure_edit()
                cfg["pending_edit"] = (fg, identity, value)
                return
            _charge_op(cfg, 2)
            if not identity.HasKeyboardFocus:
                identity.SetFocus()
                _sleep_interruptible(.04)
            _paste_text(desktop, owner, dict(op="paste", text=value, clear=True),
                        0, hwnd=fg, expected_field=identity)
            cfg["pending_edit"] = (fg, identity, value)

        if op == "fill":
            result = pointer_ops.field_action(owner, fg, step, _sleep_interruptible, replace_field)
            if "transfer_seq" in cfg and _clipboard_seq() != cfg["transfer_seq"]:
                raise _BatchYield("[CLIPBOARD_CHANGED] 字段操作后剪贴板变化，核对源和目标，勿继续粘贴。")
        else:
            result = pointer_ops.field_action(owner, fg, step, _sleep_interruptible)
        if op == "fill":
            cfg["field_written"] = True
        if "wait_after" in step:
            _sleep_interruptible(wait_after)
        return result
    if op == "activate":
        if cfg.get("opens_dialog"):
            cfg["invoke_parent"] = fg
        parent_record = dialog_parent(fg) if step["role"] == "Button" else None
        alternative = step.get("fallback_key")
        try:
            state = pointer_ops.activate(owner, fg, step["role"], step["text"], _sleep_interruptible)
        except pointer_ops.DisabledButton:
            if (not alternative or not _cooperating(owner) or transition or pending_edit or parent_record
                    or cfg.get("transfer_seq") or cfg.get("bound_dialog") or cfg.get("opens_dialog")
                    or cfg.get("explicit_expect") or cfg.get("field_written") or cfg.get("submitted_hwnd")
                    or fg != _foreground_root() or surface_title(fg) != bound or input_warning(fg)):
                raise
            matches = find_matching_windows(bound)
            if len(matches) != 1 or matches[0]["hwnd"] != fg or matches[0]["title"] != bound:
                raise
            escape_guard.check()
            owner.checkpoint_current()
            _check_selection(owner)
            _send_sequence(desktop, owner, {"op": "shortcut", "shortcut": alternative}, cfg, dest, fg, 0)
            state = "alternate_key"
        if alternative:
            try:
                escape_guard.check()
                owner.checkpoint_current()
                _check_selection(owner)
                pointer_ops.field_action(owner, fg, dict(step["confirm"], op="verify"), _sleep_interruptible)
                if fg != _foreground_root() or surface_title(fg) != bound:
                    raise _BatchYield("[FOCUS_CHANGED]")
            except (ControlBlocked, EscapeAbortedError):
                raise
            except Exception as exc:
                raise _BatchYield("[ACTION_UNCERTAIN] 已派发但目标选项未确认，核对结果，禁止重发。") from exc
            if state == "alternate_key":
                activity.result("recovered")
            if wait_after:
                _sleep_interruptible(wait_after)
            return f"activate(Button,{state},selection_verified)"
        if state == "invoked" and parent_record and not cfg.get("explicit_expect"):
            cfg["return_owner"] = parent_record
        if state == "invoked" or "wait_after" in step:
            _sleep_interruptible(wait_after)
        return f"activate({step['role']},{state})"
    if op == "verify_path":
        from windows_mcp.tools.location import split_path, visible_entry
        from win32gui import GetClassName
        directory, filename = split_path(step["path"])

        if audit and audit.path and step["path"] != audit.path:
            raise _BatchYield("[PATH_UNVERIFIED] 与任务清单中的目标路径不符，未核销。")

        def check_location():
            escape_guard.check()
            owner.checkpoint_current()
            if (not bound or fg != dest or fg != _foreground_root()
                    or input_warning(fg) or GetClassName(fg) != "CabinetWClass"):
                raise _BatchYield("[PATH_UNVERIFIED] 需绑定前台资源管理器普通文件夹窗口。")

        try:
            check_location()
            first = visible_entry(uia.ControlFromHandle(fg), directory, filename, check_location)
            if first:
                _sleep_interruptible(.08)
                check_location()
                if first == visible_entry(uia.ControlFromHandle(fg), directory, filename, check_location):
                    check_location()
                    cfg["path_verified"] = step["path"]
                    visibility = "offscreen" if first[1] else "onscreen"
                    return (f"verify_path(folder + filename listed twice, {visibility}) "
                            "仅证实目录列表，不证明文件内容、图像或重开。")
        except (ControlBlocked, EscapeAbortedError, _BatchYield):
            raise
        except Exception as exc:
            raise _BatchYield("[PATH_UNVERIFIED] 目录读取失败，检查地址栏及文件名。") from exc
        raise _BatchYield("[PATH_UNVERIFIED] 未同时确认目录和唯一完整文件名。打开目标普通目录，显示扩展名。文件未载入时滚动列表再核对。")
    if op == "graphic":
        point = _parse_point(step["loc"], "loc")
        desktop._validate_screen_point(*point)
        mode = step.get("mode", "inspect")
        target = _parse_point(step["to"], "to") if mode in ("move", "place") else None
        if target:
            desktop._validate_screen_point(*target)
        if mode == "nudge":
            _charge_op(cfg, step.get("count", 1) - 1)
        def charge(box):
            # Charge one operation per four closed-loop pixel adjustments.
            # Each key still requires a separate focus and geometry check.
            ticks = cfg.get("placement_ticks", 0)
            if ticks % 4 == 0:
                if cfg.get("ops_used", 0) >= cfg.get("ops_limit", _MAX_TOTAL_OPS):
                    raise _BatchYield(f"[RECHECK_TARGET] 本批动作预算已用完，当前边界 {box}。请重新核对目标。")
                _charge_op(cfg)
            cfg["placement_ticks"] = ticks + 1

        arrow = desktop.graphic_arrow if mode == "place" else desktop.shortcut
        outcome = pointer_ops.graphic(owner, fg, point, mode, step.get("token"), target,
                                      _sleep_interruptible, shortcut=arrow, charge=charge, part=step.get("part"),
                                      direction=step.get("direction"), count=step.get("count", 1),
                                      fit=step.get("fit", False), avoid=step.get("avoid", ()))
        if mode == "place" and isinstance(outcome, dict) and "bounds" in outcome:
            delta = [actual - desired for actual, desired in zip(outcome["bounds"][:2], target)]
            if max(map(abs, delta)) > 2:
                outcome.update(requested=target, offset=delta, adjusted=True)
        return "graphic=" + json.dumps(outcome, ensure_ascii=False)
    if op == "set_number":
        try:
            _charge_op(cfg, len(str(step["value"])))
            return _set_number(desktop, owner, fg, step)
        except (EscapeAbortedError, ControlBlocked, _BatchYield):
            raise
        except Exception as exc:
            raise _BatchYield("[NUMBER_UNAVAILABLE] 无法核对数值，请检查输入框。") from exc
    if op == "point":
        x, y = _parse_point(step.get("loc"), "loc")
        desktop._validate_screen_point(x, y)
        owner.checkpoint_current()
        if not (activity.ENABLED and owner.enabled):
            raise _BatchYield("[NO_INDICATOR] 需要启用协作指针。")
        activity.update(hit={"x": x, "y": y, "pulse": False})
        return f"point({x},{y})"

    if op in {"select_cell", "read_cells"} or (op == "paste_grid" and "start" in step):
        if not bound:
            # 前台本身就是 Excel 主窗时自动绑定，不再因漏传 window 而硬拦整批
            fg_auto = _foreground_root_stable()
            fg_cls = ""
            if fg_auto:
                try:
                    fg_cls = pointer_ops.win32gui.GetClassName(fg_auto) or ""
                except Exception:
                    fg_cls = ""
            if fg_auto and fg_cls == "XLMAIN" and not input_warning(fg_auto):
                fg = fg_auto
                bound = surface_title(fg_auto) or "Excel"
                cfg["default_window"] = bound
                cfg["last_input_hwnd"] = fg_auto
            else:
                raise _BatchYield("[GRID_FOCUS] 需要绑定 Excel 窗口。")

        # A read of an explicitly named sheet can establish fresh evidence even
        # after a user interaction. Never authorize a write on a stale epoch.
        observing = op == "read_cells" and step.get("sheet") and _cooperating(owner)
        epoch = owner.interaction_epoch if observing else None

        def check_grid():
            escape_guard.check()
            owner.checkpoint_current()
            if observing:
                if epoch != owner.interaction_epoch or owner._mouse_down or owner._pressed:
                    raise _BatchYield("[RECHECK_TARGET] 只读期间发生交互。")
            else:
                _check_selection(owner)
            if not _same_app(fg, _foreground_root_stable()):
                raise _BatchYield("[FOCUS_CHANGED] 前台已切至其他程序。")

        def mark_cell(node):
            rect = node.BoundingRectangle
            activity.update(hit={"x": (rect.left + rect.right) // 2, "y": (rect.top + rect.bottom) // 2})

        def leave_graphic():
            check_grid()
            if ("transfer_seq" in cfg or (audit and audit.cut is not None)
                    or pending_edit is not None):
                raise _BatchYield("[GRID_FOCUS] 有挂起的编辑或剪贴板传输，未退出图形选择。")
            _charge_op(cfg)
            desktop.shortcut("escape")

        def _format_goto_addr(raw_addr: str, sheet_name: str) -> str:
            if not sheet_name:
                return raw_addr
            safe_sheet = sheet_name.replace("'", "''")
            return ",".join(
                f"'{safe_sheet}'!{seg.strip()}" if "!" not in seg else seg.strip()
                for seg in raw_addr.split(",")
            )

        options = {"leave_graphic": leave_graphic} if op == "select_cell" and step.get("sheet") else {}
        try:
            if op == "select_cell" and ("," in step["cell"] or ":" in step["cell"]):
                use_goto = "," in step["cell"]
                if not use_goto:
                    try:
                        count = sum(selection_bounds(step["cell"]))
                    except ValueError:
                        use_goto = True
                if use_goto:
                    # 逗号分隔不连续多区域（如 A1:A7,G1:G7）或超大选区直接走 Ctrl+G 无剪贴板直输一步选中；带 sheet 时拼接原生 '表名'!区域 自动切表
                    check_grid()
                    target_addr = _format_goto_addr(str(step["cell"]).strip(), str(step.get("sheet") or "").strip())
                    desktop.shortcut("ctrl+g")
                    _sleep_interruptible(0.18)
                    _send_text_without_clipboard(desktop, owner, target_addr, hwnd=fg, clear=True, press_enter=True, wait_after=0.08)
                    owner.record_step_current()
                    return f"select_cell(goto:{target_addr})"
                _charge_op(cfg, count)
                remaining = count

                def extend_selection(key):
                    nonlocal remaining
                    if not remaining:
                        _charge_op(cfg, count)
                        remaining = count
                    remaining -= 1
                    desktop.shortcut(key)

                sheet, values = grid_action(step, fg, check_grid, mark_cell, extend=extend_selection, **options)
            else:
                if op == "read_cells":
                    last_exc = None
                    for _retry in range(8):
                        try:
                            sheet, values = grid_action(step, fg, check_grid, mark_cell, **options)
                            last_exc = None
                            break
                        except GridUnavailable as exc:
                            last_exc = exc
                            _sleep_interruptible(0.06)
                    if last_exc is not None:
                        raise last_exc
                else:
                    sheet, values = grid_action(step, fg, check_grid, mark_cell, **options)
        except (ControlBlocked, EscapeAbortedError, _BatchYield):
            raise
        except Exception as exc:
            if op in ("select_cell", "paste_grid"):
                # UIA 表格焦点暂不可用或目标在另一张工作表时，改用 Ctrl+G 直输定位（带 sheet 自动拼 '表名'!地址 一步切表且不碰剪贴板，保护已剪切图表）
                check_grid()
                target_addr = _format_goto_addr(
                    str(step.get("cell") or step.get("start")).strip(),
                    str(step.get("sheet") or "").strip(),
                )
                desktop.shortcut("ctrl+g")
                _sleep_interruptible(0.18)
                _send_text_without_clipboard(desktop, owner, target_addr, hwnd=fg, clear=True, press_enter=True, wait_after=0.08)
                owner.record_step_current()
                if op == "select_cell":
                    return f"select_cell(goto:{target_addr})"
                # paste_grid 定位完毕后继续落入下方 paste_grid 粘贴逻辑
            else:
                raise RuntimeError(f"read_cells 暂未读到单元格 ({exc})，请核对当前焦点后重试。") from exc
        if op == "read_cells":
            activity.update("verify_result")
            if observing:
                # A read never acknowledges a stale target for subsequent input.
                check_grid()
            def displayed(key):
                raw = values.get(key)
                return raw.strip() if isinstance(raw, str) and step.get("trim_display") else raw
            mismatch = [key for key, wanted in step.get("expected", {}).items() if displayed(key) != wanted]
            if mismatch:
                if all(isinstance(values.get(k), str) and values[k].strip() == step["expected"][k]
                       for k in mismatch):
                    raise _BatchYield("[DISPLAY_MISMATCH] 仅首尾空白不同；只验显示时可设 trim_display=true。原值 " +
                                      json.dumps({k: values[k] for k in mismatch}, ensure_ascii=False))
                raise _BatchYield("[DISPLAY_MISMATCH] 显示未通过，已停止后续动作。实际值 " +
                                  json.dumps({key: values.get(key) for key in mismatch}, ensure_ascii=False))
            return "read_cells=" + json.dumps({"sheet": sheet, "values": values}, ensure_ascii=False)
        owner.record_step_current()
        if op == "select_cell":
            return f"select_cell({sheet!r},{step['cell']})"

    if op == "paste_grid":
        rows = step.get("rows")
        text = grid_text(rows)
        focus = worksheet(fg) if bound else None
        if bound and not focus:
            wait_deadline = time.monotonic() + 0.4
            while True:
                escape_guard.check()
                owner.checkpoint_current()
                _check_selection(owner)
                if not _same_app(fg, _foreground_root_stable()):
                    raise _BatchYield("[FOCUS_CHANGED] 粘贴前已切至其他程序，未发送。")
                focus = worksheet(fg)
                if focus or time.monotonic() >= wait_deadline:
                    break
                _sleep_interruptible(0.03)
        if not focus:
            # 即使 UIA 未返回单元格焦点，只要在同程序且通过 4 条底线，有 start 就 Ctrl+G 直输跳转后直接粘贴（不冲剪贴板）
            if step.get("start"):
                desktop.shortcut("ctrl+g")
                _sleep_interruptible(0.18)
                _send_text_without_clipboard(desktop, owner, str(step["start"]).strip(), hwnd=fg, clear=True, press_enter=True, wait_after=0.08)
            _paste_text(desktop, owner, {"op": "paste", "text": text}, wait_after, hwnd=fg)
            return f"paste_grid({len(rows)}x{len(rows[0])},sent,unverified)"
        def preflight():
            escape_guard.check()
            owner.checkpoint_current()
            _check_selection(owner)
            if not _same_app(fg, _foreground_root()):
                raise _BatchYield("[FOCUS_CHANGED] 粘贴前已切至其他程序，未发送。")

        preflight()
        try:
            sheet, expected, before = grid_action(step, fg, preflight, None, probe_rows=rows)
            confirm = _grid_confirmation(fg, sheet, expected, before)
            _paste_text(desktop, owner, {"op": op, "_grid_focus": focus, "text": text},
                        wait_after, hwnd=fg, confirm_grid=confirm)
            size = len(rows) * len(rows[0])
            checked = len(expected)
            mode = "display" if checked == size else "sample"
            formulas = sum(str(v).startswith("=") for v in expected.values())
            return (f"paste_grid({len(rows)}x{len(rows[0])},sent,{mode}={checked}/{size},"
                    f"formula_results_changed={formulas})")
        except (EscapeAbortedError, ControlBlocked, _BatchYield):
            raise
        except Exception:
            # UIA 校验回落：有 start 就 Ctrl+G 定位后直接粘贴，绝不因 UIA 波动强行中断
            preflight()
            if step.get("start"):
                desktop.shortcut("ctrl+g")
                _sleep_interruptible(0.18)
                _paste_text(desktop, owner, {"op": "paste", "text": str(step["start"]).strip(), "clear": True, "press_enter": True}, 0.08, hwnd=fg)
            _paste_text(desktop, owner, {"op": "paste", "text": text}, wait_after, hwnd=fg)
            return f"paste_grid({len(rows)}x{len(rows[0])},sent,unverified)"

    if op == "paste":
        if cfg.get("transfer_seq") is not None or step.get("method") == "direct":
            return _paste_around_transfer(desktop, owner, cfg, step, fg, bound, wait_after)
        return _paste_text(desktop, owner, step, wait_after, hwnd=fg)

    if op == "drag":
        return _fast_drag(desktop, owner, dict(step, _bound_hwnd=fg), wait_after)

    if op == "move":
        if step.get("pointer") == "virtual" or (_cooperating(owner) and step.get("pointer") != "system"):
            loc = _parse_point(step.get("loc"), "loc")
            desktop._validate_screen_point(*loc)
            pointer_ops.point(owner, *loc)
            if wait_after > 0:
                _sleep_interruptible(wait_after)
            return f"point({loc},visual only)"
        _shared(owner)
        loc = _parse_point(step.get("loc"), "loc")
        activity.update(hit={"x": loc[0], "y": loc[1], "pulse": False})
        owner.checkpoint_current()
        desktop._validate_screen_point(*loc)
        uia.SetCursorPos(*loc)
        uia.AbsoluteMouseEvent(0, *loc)
        owner.record_step_current()
        if wait_after > 0:
            _sleep_interruptible(wait_after)
        return f"move({loc})"

    if op == "type":
        loc = _parse_point(step.get("loc"), "loc")
        text = str(step.get("text", ""))
        clear = _as_bool(step.get("clear", False), "clear")
        press_enter = _as_bool(step.get("press_enter", False), "press_enter")
        caret_position = str(step.get("caret_position", "idle"))
        desktop.type(
            loc=loc,
            text=text,
            caret_position=caret_position,
            clear=clear,
            press_enter=press_enter,
        )
        if wait_after > 0:
            _sleep_interruptible(wait_after)
        return f"type({loc},len={len(text)})"

    if op == "shortcut":
        if (_chords(step)[-1].lower() in ("enter", "return", "esc", "escape")
                and not cfg.get("explicit_expect")):
            cfg["state_parent"] = dialog_parent(fg)
        result = _send_sequence(desktop, owner, step, cfg, dest, fg, wait_after)
        if cfg.pop("field_written", False) and _chords(step)[0].lower() in ("enter", "return"):
            cfg["submitted_hwnd"] = fg
        return result

    if op == "scroll":
        loc_raw = step.get("loc")
        loc = _parse_point(loc_raw, "loc") if loc_raw is not None else None
        scroll_type = str(step.get("type", "vertical"))
        direction = str(step.get("direction", "down"))
        wheel_times = int(step.get("wheel_times", 3))
        res = _fast_scroll(
            desktop,
            owner,
            loc=loc,
            scroll_type=scroll_type,
            direction=direction,
            wheel_times=wheel_times,
            pointer=step.get("pointer", "auto"), hwnd=fg,
        )
        if wait_after > 0:
            _sleep_interruptible(wait_after)
        return res

    if op == "wait":
        duration = _parse_wait(step.get("duration"), 0.2)
        owner.checkpoint_current()
        _sleep_interruptible(duration)
        owner.checkpoint_current()
        return f"wait({duration:.2f}s)"

    if op == "switch":
        name = str(step.get("name", "")).strip()
        if not name:
            raise ValueError("switch 操作缺少 'name' 字段。")
        owner.checkpoint_current()
        switch_hwnd, switch_title, _ = resolve_window_hwnd(name)
        _activate_document(desktop, owner, switch_hwnd, name, cfg, 0.5)
        owner.record_step_current()
        # 显式切换窗口成功后，同步更新本批后续步骤的目标绑定，避免关闭旧窗切新窗后被旧绑定误拦
        live_title = surface_title(switch_hwnd) or switch_title or name
        cfg["default_window"] = live_title
        cfg["last_input_hwnd"] = switch_hwnd
        if cfg.get("expect_window") is not None and not cfg.get("explicit_expect"):
            cfg["expect_window"] = live_title
        if wait_after > 0:
            _sleep_interruptible(wait_after)
        return f"switch({live_title})"

    if op == "maximize_window":
        # State-aware maximize: clicking the caption button toggles
        # restore when already maximized, and win+arrow triggers Snap
        # Assist. Check IsZoomed first; ShowWindow(SW_MAXIMIZE) otherwise.
        name = str(step.get("name") or step.get("window") or cfg.get("default_window") or "").strip()
        owner.checkpoint_current()
        if name:
            hwnd, title, _ = resolve_window_hwnd(name)
        else:
            hwnd = _foreground_root_stable()
            title = surface_title(hwnd) if hwnd else ""
        if not hwnd:
            raise RuntimeError("maximize_window 未找到目标窗口。")
        user32 = ctypes.windll.user32
        if user32.IsZoomed(ctypes.c_void_p(int(hwnd))):
            owner.record_step_current()
            return f"maximize_window({title or name}, already_maximized)"
        _activate_document(desktop, owner, hwnd, name or title, cfg, 0.5)
        user32.ShowWindow(ctypes.c_void_p(int(hwnd)), 3)  # SW_MAXIMIZE
        _sleep_interruptible(0.3)
        owner.record_step_current()
        live_title = surface_title(hwnd) or title or name
        cfg["default_window"] = live_title
        cfg["last_input_hwnd"] = hwnd
        zoomed = bool(user32.IsZoomed(ctypes.c_void_p(int(hwnd))))
        return f"maximize_window({live_title}, maximized={zoomed})"

    raise ValueError(
        f"不支持的操作类型 op={op!r}，可选: ensure_window/maximize_window/expect/read/yield/click/click_idx/click_text/"
        "wait_text/invoke_text/expand_text/set_value/if_text/while_not_text/drag/move/point/type/paste/paste_grid/select_cell/read_cells/shortcut/scroll/wait/switch/capture_template/wait_template/click_template/hover。"
    )


def _apply_coord_ruler(
    img: PILImage.Image,
    *,
    origin_x: int,
    origin_y: int,
    orig_w: int,
    orig_h: int,
) -> PILImage.Image:
    """在预览图上叠加极细半透明屏幕坐标网格与边缘刻度标尺，帮助视觉模型一次点准图标/画布坐标。"""
    from PIL import ImageDraw

    w, h = img.size
    if w < 120 or h < 80 or orig_w <= 0 or orig_h <= 0:
        return img
    sx = w / orig_w
    sy = h / orig_h
    max_span = max(orig_w, orig_h)
    # 主刻度每 100px 标清晰数字（小图 50px），副线每 50px（小图 25px），减少弱模型心算插值点偏
    major = 100 if max_span >= 450 else 50
    minor = major // 2

    base = img.convert("RGBA")
    overlay = PILImage.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # 极淡辅助细线（不遮挡界面文字）
    first_x = ((origin_x + minor - 1) // minor) * minor
    last_label_px = -999
    for gx in range(first_x, origin_x + orig_w, minor):
        px = round((gx - origin_x) * sx)
        if px <= 0 or px >= w:
            continue
        is_major = (gx % major == 0)
        color = (0, 145, 255, 70) if is_major else (0, 145, 255, 30)
        draw.line([(px, 0), (px, h)], fill=color, width=1)
        if is_major and 18 <= px <= w - 34 and (px - last_label_px) >= 34:
            label = str(gx)
            tw = len(label) * 6 + 4
            draw.rectangle([(px - tw // 2, 0), (px + tw // 2, 13)], fill=(15, 23, 42, 195))
            draw.text((px - tw // 2 + 2, 1), label, fill=(255, 255, 255, 240))
            last_label_px = px

    first_y = ((origin_y + minor - 1) // minor) * minor
    last_label_py = -999
    for gy in range(first_y, origin_y + orig_h, minor):
        py = round((gy - origin_y) * sy)
        if py <= 0 or py >= h:
            continue
        is_major = (gy % major == 0)
        color = (0, 145, 255, 70) if is_major else (0, 145, 255, 30)
        draw.line([(0, py), (w, py)], fill=color, width=1)
        if is_major and 16 <= py <= h - 14 and (py - last_label_py) >= 18:
            label = str(gy)
            tw = len(label) * 6 + 4
            draw.rectangle([(0, py - 6), (tw, py + 7)], fill=(15, 23, 42, 195))
            draw.text((2, py - 5), label, fill=(255, 255, 255, 240))
            last_label_py = py

    return PILImage.alpha_composite(base, overlay).convert("RGB")


def _encode_jpeg_with_target(
    rgb_img: PILImage.Image, quality: int
) -> bytes:
    buf = io.BytesIO()
    rgb_img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _encode_image_bytes(
    png_bytes: bytes,
    *,
    image_format: str = "jpeg",
    jpeg_quality: int = 75,
    max_width: int | None = None,
    inline_max_bytes: int = _DEFAULT_INLINE_MAX_BYTES,
    ruler_info: tuple[int, int, int, int] | None = None,
) -> tuple[bytes, str, float, tuple[int, int]]:
    """压缩截图；当 inline_max_bytes > 0 且为 jpeg 时，自适应控制在宿主内联阈值以内；可选叠加屏幕坐标标尺。"""
    fmt = (image_format or "jpeg").strip().lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in ("jpeg", "png"):
        raise ValueError(f"image_format 仅支持 'jpeg' 或 'png'，收到 {image_format!r}")

    with PILImage.open(io.BytesIO(png_bytes)) as src:
        orig_w, orig_h = src.size
        # 如果原图 PNG 本身已低于宿主内联阈值且无需叠加标尺，直接返回 1:1 无损 PNG（更清晰且不反膨胀）
        if ruler_info is None and inline_max_bytes > 0 and len(png_bytes) <= inline_max_bytes and (
            max_width is None or max_width <= 0 or orig_w <= max_width
        ):
            return png_bytes, "png", 1.0, (orig_w, orig_h)
        img = src
        if max_width is not None and max_width > 0 and orig_w > max_width:
            scale = max_width / orig_w
            img = src.resize((max_width, max(1, round(orig_h * scale))), PILImage.Resampling.LANCZOS)

        if fmt == "png":
            if ruler_info is not None:
                img = _apply_coord_ruler(img, origin_x=ruler_info[0], origin_y=ruler_info[1], orig_w=ruler_info[2], orig_h=ruler_info[3])
            elif img.size == src.size:
                return png_bytes, "png", 1.0, img.size
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            out_scale = orig_w / img.size[0]
            return buf.getvalue(), "png", round(out_scale, 6), img.size

        rgb = img.convert("RGB") if img.mode != "RGB" else img
        if ruler_info is not None:
            rgb = _apply_coord_ruler(rgb, origin_x=ruler_info[0], origin_y=ruler_info[1], orig_w=ruler_info[2], orig_h=ruler_info[3])
        q = max(25, min(95, int(jpeg_quality)))
        data = _encode_jpeg_with_target(rgb, q)

        # 自适应压到 inline_max_bytes 硬上限以内，限制编码尝试次数，绝不静默返回超额大图
        if inline_max_bytes > 0 and len(data) > inline_max_bytes:
            found = False
            # 第一阶段：先尝试不缩小仅适度降画质
            for try_q in (60, 46, 34):
                if try_q >= q:
                    continue
                cand = _encode_jpeg_with_target(rgb, try_q)
                if len(cand) <= inline_max_bytes:
                    data = cand
                    found = True
                    break
            if not found:
                # 第二阶段：逐档缩小并配合中等画质（有限尝试次数控制延迟）
                cur_w = rgb.size[0]
                best_rgb = rgb
                best_data = data
                for ratio, try_q in (
                    (0.50, 62),
                    (0.50, 45),
                    (0.40, 40),
                    (0.35, 34),
                    (0.25, 30),
                    (0.20, 26),
                    (0.15, 22),
                    (0.11, 20),
                ):
                    new_w = max(120, round(cur_w * ratio))
                    new_h = max(1, round(rgb.size[1] * (new_w / rgb.size[0])))
                    resized = rgb.resize((new_w, new_h), PILImage.Resampling.LANCZOS)
                    cand = _encode_jpeg_with_target(resized, try_q)
                    best_rgb = resized
                    best_data = cand
                    if len(cand) <= inline_max_bytes:
                        found = True
                        break
                rgb = best_rgb
                data = best_data

        final_w, final_h = rgb.size
        # 防止锐边纯色 UI 图转 JPEG 后反而比原 PNG 更大
        if len(data) > len(png_bytes):
            return png_bytes, "png", 1.0, (orig_w, orig_h)
        coord_factor = round(orig_w / final_w, 6) if final_w != orig_w else 1.0
        return data, "jpeg", coord_factor, (final_w, final_h)


def register(mcp, *, get_desktop, get_analytics):
    from windows_mcp.tools import compact, pipeline
    from windows_mcp.tools.review import Review
    lane = pipeline.Pipeline()
    audit = Review()
    mcp._desktop_review = audit

    @mcp.tool(
        name="Batch",
        description=(
            "Run ordered Windows desktop steps in one call with low latency and semantic verification. "
            "Bind the full window title via window, use return_state=True and wait_settled=True for UIA diffs, "
            "and use screenshot_after=True on demand (~64KB 2x preview by default; pass inline_max_bytes=0 or region=[l,t,r,b] for full-res inspection).\n"
            "Core steps=[{\"op\": ...}]:\n"
            "- Window & wait: ensure_window(name,launch=True), switch(name), maximize_window(name) [state-aware: skips if already maximized; never click the caption maximize button or use win+arrow], await_window(name,owned,check), wait_text(text), expect(text/absent), wait(duration)\n"
            "- Semantic UIA: invoke_text(text), click_idx(index,rev), click_text(text), activate(role,text), fill(text,value), verify(role,text[,value,selected]), set_value(text/index,value), pick_item(text)\n"
            "- Tiered pointer & input (UIA-first zero cursor interference; safe transient cursor with instant restore for canvases/drags; pointer='virtual' forbids physical cursor): "
            "click(loc,button,clicks), drag(from_loc,loc,duration), scroll(loc,direction,wheel_times), move(loc), paste(text,clear,press_enter), shortcut(keys='ctrl+s' or ['alt','h','b','a']), type(loc,text)\n"
            "- Read & flow: read(as,section,scroll_if_missing), read_ocr(region,with_coords,as) for plain-text readout, visual_click(target)/visual_drag(from_target,to_target)/visual_check(question) (optional vision API); any step may set on_error=skip to continue past its failure (default abort; foreground state is re-validated before the next step), blind-input steps (shortcut/type/paste/select_cell) are blocked with [MODAL_DIALOG] while a modal dialog blocks the bound window - handle the dialog with named-control steps or mark the step allow_dialog=true, if_text, while_not_text, yield; tables: select_cell(cell,sheet), paste_grid(start,rows,sheet), read_cells(cells/range,sheet); graphics: graphic.\n"
            "- Safety: elevated/UIPI windows require human approval via reviewed_pointer or pointer_begin/pointer_send/pointer_end. "
            "Set release_after=True on the final Batch. Stop immediately on [ESC_ABORT]; verify state before retrying on [ACTION_UNCERTAIN]."
        ),
        annotations=ToolAnnotations(
            title="Batch",
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    @with_analytics(get_analytics(), "Batch-Tool", run_sync_in_thread=False)
    def batch_tool(
        steps: list[dict[str, Any] | str] | str | None = None,
        expect_window: str | list[str] | None = None,
        window: str | None = None,
        stop_on_error: bool | str = True,
        return_state: bool | str = "auto",
        wait_settled: bool | str = False,
        settle_timeout: float = 1.5,
        screenshot_after: bool | str = False,
        region: list[int] | str | None = None,
        display: list[int] | str | None = None,
        save_path: str | None = None,
        image_format: str = "auto",
        jpeg_quality: int = 75,
        max_width: int | None = None,
        inline_max_bytes: int = _DEFAULT_INLINE_MAX_BYTES,
        grid_overlay: bool | str | None = None,
        recipe: str | None = None,
        recipe_vars: dict[str, Any] | str | None = None,
        save_recipe: str | None = None,
        recipe_description: str | None = None,
        recipe_action: str | None = None,
        progress: str | None = None,
        release_after: bool = False,
        review: dict[str, Any] | None = None,
        ctx: Context = None,
    ):
        # 轻量配方管理模式（list / get / delete）
        if recipe_action:
            ract = recipe_action.strip().lower()
            if ract == "list":
                items = recipe_store.list_recipes()
                if not items:
                    return f"当前没有已保存的配方（目录: {recipe_store.get_recipe_dir()}）。"
                lines = [f"配方列表 ({len(items)} 项, 目录: {recipe_store.get_recipe_dir()}):"]
                for it in items:
                    lines.append(
                        f"- {it['name']} v{it['version']} ({it['steps']} 步, window={it['window']!r}, "
                        f"ok={it['success_count']}, fail={it['fail_count']}) {it['description']}"
                    )
                return "\n".join(lines)
            if ract == "get":
                if not recipe:
                    raise ValueError("recipe_action='get' 需要传入 recipe 名称。")
                return json.dumps(recipe_store.load_recipe(recipe), ensure_ascii=False, indent=2)
            if ract == "delete":
                if not recipe:
                    raise ValueError("recipe_action='delete' 需要传入 recipe 名称。")
                removed = recipe_store.delete_recipe(recipe)
                return f"已删除配方 {recipe!r}。" if removed else f"未找到配方 {recipe!r}。"
            raise ValueError(f"不支持的 recipe_action={recipe_action!r}，可选: list/get/delete。")

        # 加载配方或解析直接传入的 steps
        short = False
        loaded_recipe_name: str | None = None
        raw_steps_template: list[dict[str, Any]] | None = None
        if recipe and steps is None:
            rec = recipe_store.load_recipe(recipe)
            loaded_recipe_name = rec["name"]
            if window is None and rec.get("window"):
                window = str(rec["window"])
            vars_dict: dict[str, Any] | None = None
            if recipe_vars is not None:
                vars_dict = json.loads(recipe_vars) if isinstance(recipe_vars, str) else dict(recipe_vars)
            raw_steps_template = rec["steps"]
            parsed_steps = _parse_steps(recipe_store.apply_recipe_vars(rec["steps"], vars_dict))
        elif steps is not None:
            raw_parsed = json.loads(steps) if isinstance(steps, str) else steps
            if isinstance(raw_parsed, list) and any(isinstance(s, str) for s in raw_parsed):
                if (not pipeline.enabled or recipe or save_recipe or recipe_vars is not None
                        or not isinstance(window, str) or not window.strip()
                        or len(raw_parsed) > _MAX_BATCH_STEPS):
                    return "[SHORT_INVALID] 需要实验模式、完整 window 和直接 steps，本批未执行。"
                short = True
                raw_parsed = [compact.expand(s) if isinstance(s, str) else s for s in raw_parsed]
            raw_steps_template = raw_parsed
            if recipe_vars is not None:
                vars_dict = json.loads(recipe_vars) if isinstance(recipe_vars, str) else dict(recipe_vars)
                parsed_steps = _parse_steps(recipe_store.apply_recipe_vars(raw_parsed, vars_dict))
            else:
                parsed_steps = _parse_steps(raw_parsed)
        else:
            raise ValueError("请提供 steps 或 recipe（或使用 recipe_action='list'/'get'/'delete'）。")

        if isinstance(window, str) and window.strip():
            parsed_steps = [
                dict(s, name=window.strip()) if s["op"] == "ensure_window" and "name" not in s else s
                for s in parsed_steps
            ]
        _validate_input_steps(parsed_steps)
        if release_after and any(s["op"] == "prefetch" for s in parsed_steps):
            return "[PIPELINE_INVALID] 最终释放与后台预检冲突，本批未执行。"
        stop_flag = _as_bool(stop_on_error, "stop_on_error")
        auto_state = isinstance(return_state, str) and return_state.strip().lower() == "auto"
        want_state = False if auto_state else _as_bool(return_state, "return_state")
        use_settle = _as_bool(wait_settled, "wait_settled")
        auto_shot = isinstance(screenshot_after, str) and screenshot_after.strip().lower() == "auto"
        want_shot = False if auto_shot else _as_bool(screenshot_after, "screenshot_after")
        parsed_region = _as_region(region) if region is not None else None
        if parsed_region is not None and (want_shot or auto_shot or save_path):
            if (not isinstance(parsed_region, (list, tuple)) or len(parsed_region) != 4
                    or any(type(n) is not int for n in parsed_region)
                    or parsed_region[2] <= parsed_region[0] or parsed_region[3] <= parsed_region[1]):
                return "[INVALID_REGION] region=[left,top,right,bottom]，右下角需大于左上角。本批未执行。"
        parsed_display = _as_int_list(display, "display") if display is not None else None
        win_bind = window.strip() if isinstance(window, str) and window.strip() else None
        eff_expect_window = expect_window if expect_window is not None else win_bind
        ctx_cfg: dict[str, Any] = {
            "expect_window": eff_expect_window,
            "explicit_expect": expect_window is not None,
            "default_window": win_bind,
            "default_region": parsed_region,
            "ops_used": 0,
            "ops_limit": _MAX_TOTAL_OPS,
            "collected": {},
        }

        desktop = get_desktop()
        owner = get_controller()

        started = time.perf_counter()
        done_summaries: list[str] = []
        aborted_reason: str | None = None
        yielded_reason: str | None = None
        failed_count = 0
        skipped_steps: list[int] = []
        esc_aborted = False

        # 清理历史 Esc 低位状态与粘性取消标志；如当前正按住 Esc 则直接退出控制
        if escape_guard.reset():
            return "[ESC_ABORT] 检测到你正按住 Esc，已中止本次屏幕控制 (0/0 步)。"

        if short and (not stop_flag or not _cooperating(owner) or expect_window is not None
                      or any(s["op"] not in ("shortcut", "activate", "fill", "verify", "prefetch", "click_idx", "pick_item",
                          "resume", "paste", "select_cell", "paste_grid", "read_cells", "set_number", "await_window", "graphic", "wait", "verify_path")
                             or ("window" in s and s["op"] != "prefetch") for s in parsed_steps)):
            return "[SHORT_INVALID] 该组合请全部使用 JSON，索引点击需 index 和 rev。本批未执行。"
        # Ordinary shorthand is syntax only. Use the same target resolver,
        # per-step foreground/owner checks and stale-index checks as JSON.
        # An asynchronous ticket must still match the exact original HWND.
        if pipeline.enabled and win_bind and any(
            s["op"] in ("prefetch", "resume") for s in parsed_steps
        ):
            matches = _entry_matches(owner, win_bind)
            if (len(matches) != 1 or matches[0]["title"] != win_bind
                    or matches[0]["hwnd"] != _foreground_root()):
                return "[PIPELINE_WINDOW] 需要唯一、完整的前台窗口标题，本批未执行。"
            ctx_cfg["pipeline_hwnd"] = matches[0]["hwnd"]
        if any(s["op"] == "await_window" and s.get("owned") is True for s in parsed_steps):
            if (not win_bind or expect_window is not None or not stop_flag or recipe or save_recipe):
                return "[WINDOW_UNVERIFIED] owned 需要绑定完整前台窗口并开启出错即停。"
            matches = _entry_matches(owner, win_bind)
            if (len(matches) != 1 or matches[0]["title"] != win_bind
                    or matches[0]["hwnd"] != _foreground_root()):
                return "[WINDOW_UNVERIFIED] 原窗口不唯一或不在前台，本批未执行。"
            ctx_cfg["opening_hwnd"] = matches[0]["hwnd"]
        reason = lane.check(owner, win_bind, parsed_steps, bool(
            recipe or save_recipe or recipe_vars or expect_window is not None
            or want_state or want_shot or auto_shot or save_path or not stop_flag
        ), ctx_cfg.get("pipeline_hwnd"))
        if reason:
            return reason

        privileged_ops = {"reviewed_pointer", "pointer_begin", "pointer_send", "pointer_end"}
        if any(s["op"] in privileged_ops for s in parsed_steps):
            if (len(parsed_steps) != 1 or recipe or save_recipe or recipe_vars
                    or expect_window is not None or want_shot or want_state or save_path):
                raise ValueError("管理员窗口操作仅支持独立、非配方请求。")
            step = parsed_steps[0]
            op = step["op"]
            if op == "pointer_end" and set(step) == {"op"}:
                return session_request(op, None)
            keys = {"op", "hwnd"} if op == "pointer_begin" else {"op", "hwnd", "points"}
            if op == "pointer_end" or not win_bind or set(step) != keys or type(step.get("hwnd")) is not int:
                raise ValueError("请检查 window、hwnd 和操作参数。")
            hwnd, title, _ = resolve_window_hwnd(win_bind)
            if title != win_bind or hwnd != step["hwnd"]:
                return "[TARGET_CHANGED] 标题或 HWND 不符，未操作。"
            owner.checkpoint_current()
            if escape_guard.pressed():
                return "[ESC_ABORT] 用户急停。"
            try:
                if op == "reviewed_pointer":
                    return request_pointer(hwnd, step["points"])
                return session_request(op, hwnd, step.get("points"))
            except Exception as exc:
                return f"[REVIEW_FAILED] {exc}。检查现场，禁止自动重试。"

        review_note = ""
        if review is not None and not pipeline.enabled:
            review_note = "[REVIEW_DISABLED] 未记录清单。"
        if pipeline.enabled:
            try:
                pending_checks = audit.update(review, defer=True)
            except ValueError:
                # Review metadata is feedback only. Never drop a valid action.
                pending_checks = audit.update(None, defer=True)
                review_note = "[CHECK_PENDING] 清单字段或证据不完整，未核销。"
            ctx_cfg["audit"] = audit
            if audit.cut is not None:
                ctx_cfg["transfer_seq"] = audit.cut
        # 若批次开始时绑定窗口已唯一匹配前台窗口，提前记入 last_input_hwnd 以支持同窗动态改标题
        if win_bind:
            try:
                _init_matches = find_matching_windows(win_bind)
                if len(_init_matches) == 1 and _init_matches[0]["hwnd"] == _foreground_root():
                    ctx_cfg["last_input_hwnd"] = _init_matches[0]["hwnd"]
            except Exception:
                pass
        recover = None
        for idx, step in enumerate(parsed_steps, start=1):
            try:
                escape_guard.check()
            except EscapeAbortedError as exc:
                aborted_reason = str(exc)
                esc_aborted = True
                break
            owner.checkpoint_current()
            try:
                # Re-resolve absolute targets at use, not at arbitrary segment boundaries.
                _fresh_target(owner, ctx_cfg, step)
                activity.update("prepare", idx, len(parsed_steps))
                dialog_probe = step["op"] == "prefetch" and step.get("window")
                # 系统全局 Win 组合键（如 win+e / win+r）面向桌面外壳，不受刚关闭的旧窗口绑定拦截
                raw_sc = step.get("shortcut") or step.get("keys")
                is_win_global_shortcut = (
                    step["op"] == "shortcut"
                    and isinstance(raw_sc, str)
                    and raw_sc.strip().lower().startswith("win+")
                )
                skip_err = _skip_state_invalid(ctx_cfg, step)
                if skip_err:
                    aborted_reason = skip_err
                    break
                if not dialog_probe and not is_win_global_shortcut and step["op"] not in ("switch", "ensure_window", "await_window", "maximize_window"):
                    try:
                        err = _step_guard(ctx_cfg, step, idx, owner)
                    except (EscapeAbortedError, ControlBlocked, _BatchYield):
                        raise
                    except Exception as exc:
                        raise _BatchYield("[FOCUS_CHANGED] 无法核实前台归属，未派发。") from exc
                    if err:
                        if _cooperating(owner) and err.startswith("[FOCUS_CHANGED]"):
                            recover = (idx, err, False)
                        aborted_reason = err
                        break
                inspecting = step["op"] == "graphic" and step.get("mode", "inspect") == "inspect"
                activity.update("inspect" if inspecting else step["op"], idx, len(parsed_steps))
                if step["op"] == "resume":
                    done_summaries.append(f"{idx}. resume(verified)")
                    continue
                if step["op"] == "prefetch":
                    escape_guard.check()
                    if ctx_cfg.get("transfer_seq"):
                        raise _BatchYield("[CLIPBOARD_PENDING] 请先核对未完成的复制或剪切。")
                    if not dialog_probe and _foreground_root() != ctx_cfg["pipeline_hwnd"]:
                        raise _BatchYield("[PIPELINE_WINDOW] 前台已变化。")
                    ticket = lane.start(owner, win_bind, step, ctx_cfg["pipeline_hwnd"])
                    activity.result("completed")
                    return "\n".join(done_summaries + [
                        f"[PIPELINE_PENDING] ticket={ticket} 后台只读检查尚未确认。"
                        "下一批绑定目标完整标题，先 resume(ticket)，勿重放已完成步骤。" + audit.note()
                    ])
                ctx_cfg.pop("planned_child", None)
                if (step["op"] in ("ensure_window", "switch") and idx < len(parsed_steps)
                        and stop_flag and _cooperating(owner) and not ctx_cfg.get("explicit_expect")
                        and win_bind == step.get("name") and win_bind):
                    planned = parsed_steps[idx]
                    if planned["op"] in ("verify", "activate", "fill") and planned.get("text"):
                        ctx_cfg["planned_child"] = planned.get("window")
                following = parsed_steps[idx] if idx == len(parsed_steps)-1 else {}
                ctx_cfg["opens_dialog"] = (step["op"] == "activate" and step.get("role") == "Button"
                                           and following.get("op") == "await_window" and bool(following.get("check")))
                fg_before_step = _foreground_root()
                # Popup hygiene: a leftover dropdown/palette eats the next
                # click (first click only closes it). For steps that clearly
                # target the main window, close a verified owned menu first.
                popup_note = ""
                try:
                    bound_hwnd = ctx_cfg.get("last_input_hwnd")
                    if (bound_hwnd and fg_before_step and fg_before_step != bound_hwnd
                            and menu_of(bound_hwnd, fg_before_step)
                            and step["op"] in ("select_cell", "paste_grid", "read_cells")):
                        desktop.shortcut("escape")
                        _sleep_interruptible(0.15)
                        popup_note = " [popup_closed_first]"
                except Exception:
                    pass
                # Bare-letter shortcut guard: alt,h,f,c split across steps
                # gets typed into the cell when focus is an editor and no
                # keytip/menu is active. Refuse instead of corrupting data.
                if step["op"] == "shortcut":
                    _keys = step.get("keys") or step.get("shortcut") or ""
                    if isinstance(_keys, str) and len(_keys.strip()) == 1 and _keys.strip().isalpha():
                        try:
                            _focus = uia.GetFocusedControl()
                            _ftype = _focus.ControlTypeName if _focus else ""
                        except Exception:
                            _ftype = ""
                        _menu_open = bool(fg_before_step and ctx_cfg.get("last_input_hwnd")
                                          and fg_before_step != ctx_cfg.get("last_input_hwnd")
                                          and menu_of(ctx_cfg["last_input_hwnd"], fg_before_step))
                        if _ftype in ("EditControl", "DocumentControl") and not _menu_open:
                            raise _BatchYield(
                                "[BARE_KEY_GUARD] 焦点在编辑控件且无菜单/keytip 激活，"
                                f"裸字母快捷键 {_keys!r} 会被打进内容，已拦截。"
                                "改用 invoke_text/click_text，或先确认功能区 keytip 已激活再发序列。")
                if not ctx_cfg.get("default_window"):
                    modal_err = _modal_block(ctx_cfg, step, idx,
                                             ctx_cfg.get("last_input_hwnd"),
                                             _foreground_root())
                    if modal_err:
                        raise _BatchYield(modal_err)
                try:
                    summary = _run_step(desktop, owner, step, ctx_cfg=ctx_cfg, depth=0) + popup_note
                except _BatchYield as exc:
                    # Some native providers block Invoke until a modal is dismissed.
                    # Only advance to a final, explicitly requested read-only assertion.
                    parent = ctx_cfg.pop("invoke_parent", None)
                    if (not str(exc).startswith("[ACTION_UNCERTAIN]") or not parent
                            or not ctx_cfg["opens_dialog"]):
                        raise
                    observed = _observe_modal(owner, parent, following["name"])
                    if not observed:
                        raise
                    ctx_cfg["observed_dialog"] = (parent, observed)
                    summary = "invoke unconfirmed; verifying owned dialog only (no retry)"
                # 交互动作后若检测到同进程弹出新窗口/菜单/对话框且后续还有步骤，自动短等新界面渲染落稳（平时 0 开销）
                if (idx < len(parsed_steps)
                        and step["op"] in ("click", "click_idx", "click_text", "invoke_text", "expand_text", "activate", "shortcut", "paste")):
                    fg_after_step = _foreground_root()
                    if fg_before_step and fg_after_step and fg_after_step != fg_before_step and _same_app(fg_before_step, fg_after_step):
                        _sleep_interruptible(0.18)
                ctx_cfg["last_shortcut"] = step["op"] == "shortcut"
                ctx_cfg["last_button"] = step["op"] == "activate" and step.get("role") == "Button"
                done_summaries.append(f"{idx}. {summary}")
            except EscapeAbortedError as exc:
                done_summaries.append(f"{idx}. ABORTED(esc)")
                aborted_reason = str(exc)
                esc_aborted = True
                break
            except ActionUncertain as exc:
                yielded_reason = f"[ACTION_UNCERTAIN] {exc}"
                done_summaries.append(f"{idx}. YIELD: {yielded_reason}")
                break
            except _BatchYield as exc:
                yielded_reason = str(exc)
                if yielded_reason.startswith("[VIRTUAL_UNSUPPORTED]"):
                    yielded_reason += (f" step={idx}/{len(parsed_steps)}。核对最新控件名后用 invoke_text，"
                                       "或检查焦点后用 shortcut 的 keys 序列。无需重放已完成步骤。")
                if _cooperating(owner) and yielded_reason.startswith(
                    ("[FOCUS_CHANGED]", "[RECHECK_TARGET]", "[GRID_FOCUS]")
                ):
                    # A changed target may be detected mid-action. Do not advise
                    # replay of this step even if the tool has no result yet.
                    dispatched = not ctx_cfg.pop("blocked_before_input", False)
                    recover = (idx, yielded_reason, dispatched)
                    break
                done_summaries.append(f"{idx}. YIELD: {yielded_reason}")
                break
            except ControlBlocked:
                raise
            except Exception as exc:
                if step.get("on_error") == "skip":
                    skipped_steps.append(idx)
                    ctx_cfg["skip_pending_state_check"] = idx
                    done_summaries.append(f"{idx}. SKIPPED({step['op']}, on_error=skip): {exc}（下一步派发前校验前台状态）")
                    continue
                failed_count += 1
                msg = f"第 {idx} 步 ({step['op']}) 失败: {exc}"
                done_summaries.append(f"{idx}. FAILED({step['op']}): {exc}")
                if stop_flag or step["op"] in ("fill", "verify", "activate"):
                    aborted_reason = msg
                    break

        t_act = time.perf_counter() - started
        if escape_guard.is_aborted():
            esc_aborted = True

        # 只有零中止、零失败、零暂停且无 Esc 急停才算真正成功（严禁部分失败误覆盖好配方！）
        succeeded = (aborted_reason is None) and (failed_count == 0) and (not skipped_steps) and (yielded_reason is None) and (not esc_aborted)

        # 若触发物理 Esc 急停，跳过一切后续状态抓取、截图和配方写入，立即返回
        if esc_aborted:
            activity.result("interrupted")
            t_total = time.perf_counter() - started
            esc_header = (
                f"[ESC_ABORT] Batch 急停 ({len(done_summaries)}/{len(parsed_steps)} 步, "
                f"total={t_total:.2f}s): {aborted_reason or '检测到按下 Esc，已立即停止屏幕控制。'}"
            )
            detail = "\n".join(done_summaries)
            return f"{esc_header}\n{detail}" if detail else esc_header

        if succeeded and ctx_cfg.get("submitted_hwnd"):
            blocked = _blocking_dialog(ctx_cfg["submitted_hwnd"])
            if blocked:
                yielded_reason, succeeded = blocked, False
        win_bind = ctx_cfg.get("default_window") or win_bind
        eff_expect_window = ctx_cfg.get("expect_window")
        # Only count provable zero-dispatch stops. An unknown result is never safe to replay.
        if succeeded:
            observations = {"read", "read_ocr", "visual_check", "expect", "read_cells", "verify", "verify_path", "wait_text",
                            "wait", "await_window", "resume"}
            reading = all(s["op"] in observations or (
                s["op"] == "graphic" and s.get("mode", "inspect") == "inspect") for s in parsed_steps)
            activity.result("read_only" if reading else "completed")
        else:
            before_input = bool((recover and recover[0] == 1 and not recover[2])
                                or (idx == 1 and not done_summaries and aborted_reason
                                    and aborted_reason.startswith(("[WINDOW_AMBIGUOUS]", "[FOCUS_CHANGED]"))))
            activity.result("blocked_before_input" if before_input else "interrupted")
            activity.update("blocked")
        hint = audit.advice(step["op"], yielded_reason or aborted_reason) if pipeline.enabled else ""
        if recover:
            idx, reason, dispatched = recover
            if pipeline.enabled and pending_checks:
                reason += " [CHECK_PENDING] 保留未核项目。"
            if hint:
                reason += " " + hint
            target = parsed_steps[idx - 1].get("window") or win_bind
            if not target and isinstance(eff_expect_window, str):
                target = eff_expect_window
            try:
                report = _recovery_report(owner, target, idx, len(parsed_steps), reason,
                                          done_summaries, dispatched=dispatched)
                note = audit.note() if pipeline.enabled else ""
                if pipeline.enabled and (unfinished := audit.finish(releasing=release_after)):
                    report = unfinished + "\n" + report
                return report + ("\n" + note if note else "")
            except EscapeAbortedError as exc:
                return f"[ESC_ABORT] {exc}"

        # Auto captures only a failed, still-foreground, unambiguous target.
        # Explicit True and save_path retain their original evidence semantics.
        handle = None
        missing_window = (yielded_reason or aborted_reason or "").startswith(("[WINDOW_NOT_READY]", "[WINDOW_AMBIGUOUS]", "[COMMIT_BLOCKED]"))
        if (step["op"] == "await_window" or (ctx_cfg.get("bound_dialog") and
                (yielded_reason or "").startswith("[WINDOW_UNVERIFIED]"))) and not succeeded:
            missing_window = True
        if missing_window:
            # Never turn a missing target into a full desktop capture.
            want_shot = want_state = False
            save_path = None
        local_reason = missing_window or bool(yielded_reason and (
            yielded_reason.startswith(("[NO_SPACE]", "[CLIPBOARD_PENDING]"))
            or (yielded_reason.startswith("[OBJECT_UNAVAILABLE]") and "nearest=" in yielded_reason)
        ))
        if ((yielded_reason or "").startswith("[ITEM_UNRESOLVED]") and "同名控件类型" in yielded_reason):
            local_reason = True
        if (yielded_reason or "").startswith("[FIELD_READONLY]"):
            hint = ("[CHANGE_METHOD] 控件接口只读，未写入。先查原生编辑入口或属性面板，"
                    "确认编辑焦点后再改并读回。不要重复 fill 或强制写入。")
            local_reason = True
        if auto_shot and win_bind and not succeeded and not save_path and not local_reason:
            try:
                handle, _, _ = resolve_window_hwnd(win_bind)
                if handle == _foreground_root() and not input_warning(handle):
                    want_shot = bool(get_window_capture_region(win_bind))
            except Exception:
                want_shot = False

        # 配方记账与保存
        recipe_saved_note = ""
        if loaded_recipe_name and not yielded_reason:
            recipe_store.record_recipe_outcome(loaded_recipe_name, succeeded=succeeded)
        if save_recipe and succeeded and raw_steps_template is not None:
            saved_rec = recipe_store.save_recipe(
                save_recipe,
                raw_steps_template,
                window=win_bind,
                description=recipe_description,
                overwrite=True,
            )
            recipe_saved_note = (
                f"\n[RecipeSaved] {saved_rec['name']} v{saved_rec['version']} "
                f"({len(saved_rec['steps'])} 步, 可随时覆盖更新)"
            )

        # 收集到的跨页中间读数（read 原语）
        collected_block = ""
        collected = ctx_cfg.get("collected") or {}
        if collected:
            collected_block = "\n[Collected] " + json.dumps(collected, ensure_ascii=False)

        # 智能默认状态回传：auto 模式下未附截图或发生失败时，自动在限时预算内附带精简前台状态 Diff，防止模型“闭眼盲猜”
        need_state_text = (
            want_state
            or (auto_state and (not want_shot or not succeeded))
            or (bool(yielded_reason) and not (auto_shot and want_shot))
            or (bool(loaded_recipe_name) and not succeeded)
            or (yielded_reason or "").startswith(("[STALE_INDEX]", "[OWNED_POPUP]"))
        )
        # New local checks don't need a full potentially sensitive form dump on failure.
        if (yielded_reason and step["op"] in ("fill", "verify") and not want_state
                and not loaded_recipe_name):
            need_state_text = False
        if missing_window or (local_reason and not want_state and not loaded_recipe_name):
            need_state_text = False
        state_block = ""
        state_reg: list[int] | None = None
        t_state = 0.0
        state_t0 = time.perf_counter()
        if need_state_text:
            activity.update("scan" if succeeded else "blocked")
            try:
                state_window = ctx_cfg.get("default_window") or win_bind
                if state_window is None:
                    ew = _parse_expect_windows(eff_expect_window)
                    state_window = "|".join(ew) if ew else None
                if (want_state or auto_state) and not yielded_reason and not aborted_reason:
                    if step["op"] in ("shortcut", "activate", "click_idx", "invoke_text") and state_window:
                        _sleep_interruptible(.075)
                    saved = ctx_cfg.get("return_owner") or ctx_cfg.get("state_parent")
                    if saved and returned_to_owner(saved, _foreground_root()):
                        owner_windows = find_matching_windows(saved[2])
                        if (len(owner_windows) == 1 and owner_windows[0]["hwnd"] == saved[1]
                                and not input_warning(saved[1]) and returned_to_owner(saved, _foreground_root())):
                            state_window = saved[2]
                    state_window = _state_target(state_window)
                from contextlib import nullcontext
                eff_settle = use_settle if want_state else False
                scan_ctx = nullcontext() if want_state else automatic_scan(0.25 if auto_state else 0.55)
                try:
                    with scan_ctx:
                        state_txt, _hwnd, state_reg = capture_window_state_text(
                            state_window,
                            diff=not (yielded_reason or "").startswith(("[STALE_INDEX]", "[OWNED_POPUP]", "[ITEM_UNRESOLVED]")),
                            wait_settled=eff_settle,
                            settle_timeout=settle_timeout,
                            update_cache=True,
                        )
                except Exception:
                    # 原标题因动态改名（保存后换文件名）或子弹窗关闭（如另存为关掉）消失时，自动续抓当前合法前台主窗
                    fg_now = _foreground_root_stable()
                    fg_cls = ""
                    if fg_now:
                        try:
                            fg_cls = pointer_ops.win32gui.GetClassName(fg_now) or ""
                        except Exception:
                            fg_cls = ""
                    is_shell_surface = fg_cls in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW")
                    fallback_title = (
                        surface_title(fg_now)
                        if fg_now and not is_shell_surface and not input_warning(fg_now)
                        else ""
                    )
                    if not fallback_title:
                        raise
                    with nullcontext() if want_state else automatic_scan(0.25 if auto_state else 0.55):
                        state_txt, _hwnd, state_reg = capture_window_state_text(
                            fallback_title,
                            diff=False,
                            wait_settled=eff_settle,
                            settle_timeout=settle_timeout,
                            update_cache=True,
                        )
                # A dialog may materialize while UIA is still scanning its owner.
                # Re-read only a proven foreground descendant, never repeat the input.
                if (want_state and win_bind and not aborted_reason and not yielded_reason
                        and ("[FOCUS_CHANGED]" in state_txt or "[OWNED_POPUP]" in state_txt)):
                    new_target = _state_target(win_bind)
                    if new_target != state_window and new_target != win_bind:
                        fg_now = _foreground_root()
                        updated, live_hwnd, _ = capture_window_state_text(
                            new_target, diff=False, wait_settled=False,
                            settle_timeout=settle_timeout, update_cache=True)
                        if (live_hwnd == fg_now == _foreground_root() and
                                _state_target(win_bind) == new_target):
                            state_txt = "[OWNED_DIALOG] " + updated
                state_block = f"\n---\n{state_txt}"
            except EscapeAbortedError as exc:
                return f"[ESC_ABORT] Batch 急停（状态抓取阶段）: {exc}"
            except Exception as exc:
                state_block = f"\n[State 抓取失败: {exc}]"
            t_state = time.perf_counter() - state_t0
        elif use_settle and want_shot:
            # 纯截图模式不再为等画面而白扫两遍完整 UIA 树（原耗 0.8~1.6s），改为轻量落稳即拍
            try:
                _sleep_interruptible(0.06)
            except EscapeAbortedError as exc:
                return f"[ESC_ABORT] Batch 急停（截图等待阶段）: {exc}"
            t_state = time.perf_counter() - state_t0

        def _make_header(t_shot: float = 0.0, *, evidence=True) -> str:
            t_total = time.perf_counter() - started
            timing = f"total={t_total:.2f}s (act={t_act:.2f}s"
            if t_state > 0:
                timing += f", state={t_state:.2f}s"
            if t_shot > 0:
                timing += f", shot={t_shot:.2f}s"
            timing += f", ops={ctx_cfg.get('ops_used', 0)})"
            if aborted_reason:
                base = f"Batch 中止 ({len(done_summaries)}/{len(parsed_steps)} 步, {timing}): {aborted_reason}"
            elif yielded_reason:
                base = f"Batch 暂停 ({len(done_summaries)}/{len(parsed_steps)} 步, {timing}): {yielded_reason}"
            elif failed_count > 0:
                base = f"Batch 部分失败 ({failed_count} 步失败, {len(done_summaries)}/{len(parsed_steps)} 步, {timing})"
            else:
                base = f"Batch 完成 ({len(done_summaries)}/{len(parsed_steps)} 步, {timing})"
            if skipped_steps:
                base += f" [skipped_steps={skipped_steps}]"
            if ctx_cfg.get("submission_observed"):
                base += "\n[VERIFY_RESULT] 已见目标窗口，仍需核对实际内容。保存时用 verify_path 验证目录与文件名，勿重复提交。"
            if succeeded and ctx_cfg.get("submitted_hwnd"):
                base += "\n[COMMIT_UNVERIFIED] 仅核对字段并发送回车。先检查提交结果，不要重复提交。"
                evidence = False
            if review_note:
                base += "\n" + review_note
            if hint:
                base += "\n" + hint
            if pipeline.enabled:
                audit.location(ctx_cfg.get("path_verified"), succeeded and evidence,
                               failed=(yielded_reason or "").startswith("[PATH_UNVERIFIED]"))
            if pipeline.enabled and pending_checks:
                if succeeded and evidence and not any(flag in state_block for flag in (
                    "[State 抓取失败", "[稳定等待失败", "[MINIMIZED]", "[FOCUS_CHANGED]",
                    "[PARTIAL_SCAN]", "[DIFF_TRUNCATED]", "Settled=Timeout", "[SCAN_BUDGET]",
                )):
                    audit.confirm(pending_checks)
                else:
                    base += "\n[CHECK_PENDING] 本批失败或证据不足，保留待核项。先核对已完成部分，只修缺项。"
            if pipeline.enabled and (notice := audit.note()):
                base += "\n" + notice
                if unfinished := audit.finish(releasing=release_after):
                    base = unfinished + "\n" + base
            return (f"[Recipe={loaded_recipe_name}] " + base) if loaded_recipe_name else base

        detail = "\n".join(done_summaries)
        if (succeeded and len(parsed_steps) >= 3 and len(done_summaries) == len(parsed_steps)
                and all(s["op"] in ("activate", "verify", "fill") for s in parsed_steps)
                and all("invoked" not in line for line in done_summaries)):
            detail = f"已核对 {len(parsed_steps)} 步，填写 {sum(s['op']=='fill' for s in parsed_steps)} 项。"
        tail = recipe_saved_note + collected_block + state_block

        vision_tag = " [Vision=ON]" if vision_cerebellum.is_configured() else ""
        if not want_shot and not save_path:
            header = _make_header(0.0)
            # 无论是否附带完整控件树，始终返回当前前台窗口标题 Fg，杜绝模型在错误窗口里盲打
            if "Window=" not in state_block:
                fg_line = f"\nFg={_foreground_title()!r}{vision_tag}"
            else:
                fg_line = f"\n{vision_tag.strip()}" if vision_tag else ""
            return (f"{header}\n{detail}" if detail else header) + tail + fg_line

        # 若未显式传 region 但绑定了 window，优先复用状态扫描已取得的窗口矩形，避免重复枚举窗口
        shot_region = parsed_region
        if shot_region is None and win_bind:
            shot_region = state_reg if state_reg is not None else get_window_capture_region(win_bind)

        if auto_shot and not save_path and (
            not shot_region or _foreground_root() != handle
        ):
            return _make_header(0.0, evidence=False) + "\n" + detail + tail

        activity.update("capture")
        shot_t0 = time.perf_counter()
        try:
            escape_guard.check()
            capture_result = capture_desktop_state(
                desktop,
                use_vision=True,
                use_dom=False,
                use_annotation=False,
                use_ui_tree=False,
                width_reference_line=None,
                height_reference_line=None,
                display=parsed_display,
                region=shot_region,
                tool_name="Batch tool",
            )
            saved_path = None
            raw_png = capture_result["screenshot_bytes"]
            if save_path:
                saved_path = save_screenshot(raw_png, save_path)

            hard_limit = max(0, int(inline_max_bytes))
            desktop_state = capture_result["desktop_state"]
            origin_x, origin_y = _image_origin(desktop_state)
            orig_size = desktop_state.screenshot_original_size
            orig_w_pre = orig_size.width if orig_size else 0
            orig_h_pre = orig_size.height if orig_size else 0
            # 默认对非终审预览图叠加极细屏幕坐标标尺（高清终审 inline_max_bytes=0 / save_path / release_after 保持原图纯净）
            use_ruler = (
                _as_bool(grid_overlay, "grid_overlay")
                if grid_overlay is not None
                else (hard_limit > 0 and not save_path and not release_after)
            )
            ruler_info = (origin_x, origin_y, orig_w_pre, orig_h_pre) if (use_ruler and orig_w_pre > 0 and orig_h_pre > 0) else None
            # Lossless for small regions within the caller's cap, respecting explicit formats.
            if image_format == "auto":
                image_format = "png" if not hard_limit or len(raw_png) <= hard_limit else "jpeg"
            encoded_bytes, out_fmt, coord_factor, out_size = _encode_image_bytes(
                raw_png,
                image_format=image_format,
                jpeg_quality=jpeg_quality,
                max_width=max_width,
                inline_max_bytes=hard_limit,
                ruler_info=ruler_info,
            )
            t_shot = time.perf_counter() - shot_t0
            # 硬上限最终校验：超过预算且开启内联限额时，显式返回省略标志而非静默塞回超额图
            if hard_limit > 0 and len(encoded_bytes) > hard_limit:
                report = _make_header(t_shot, evidence=False) + "\n" + detail + tail
                return f"{report}\nImgOmitted(编码后 {len(encoded_bytes)}B 超过硬上限 {hard_limit}B，请缩小 region 后重试)"

            orig_w = orig_size.width if orig_size else out_size[0]
            orig_h = orig_size.height if orig_size else out_size[1]
            base_scale = (desktop_state.screenshot_scale or 1.0)
            total_factor = round((1.0 / base_scale) * coord_factor, 6)

            low_res_warn = (
                f"\n[LOW_RES_PREVIEW] 当前图已缩小 {total_factor:g} 倍，仅作粗略布局参考，禁止用于文字/数字/颜色/排版验收；"
                "验收细节请传局部 region 或 inline_max_bytes=0 查看高清原图。"
                if total_factor > 2.0
                else ""
            )
            meta = (
                f"\nOrigin=({origin_x},{origin_y}) "
                f"Region={orig_w}x{orig_h} "
                f"Img={out_fmt.upper()} {out_size[0]}x{out_size[1]} ({len(encoded_bytes)}B) "
                f"Scale={total_factor} Screen=Origin+Pixel*({orig_w/out_size[0]:.6g},{orig_h/out_size[1]:.6g}) [this image only]"
                + (" Ruler=ScreenCoords" if ruler_info else "")
                + (f" Saved={saved_path}" if saved_path else "")
                + low_res_warn
                + f"\nFg={_foreground_title()!r}{vision_tag}"
            )
            image = Image(data=encoded_bytes, format=out_fmt)
            report = _make_header(t_shot, evidence=total_factor <= 2) + "\n" + detail + tail
            if release_after and pipeline.enabled:
                meta += "\n[VISUAL_CHECK] 请查看高清原图确认文字、样式、数值与无遮挡细节。"
            return [report + meta, image]
        except EscapeAbortedError as exc:
            return f"[ESC_ABORT] Batch 急停（截图阶段）: {exc}"
        except Exception as exc:
            logger.warning("Batch 后置截图失败", exc_info=True)
            t_shot = time.perf_counter() - shot_t0
            header = _make_header(t_shot, evidence=False)
            report = (f"{header}\n{detail}" if detail else header) + tail
            report = report.replace("Batch 完成 (", "Batch 证据缺失 (", 1)
            return f"[SCREENSHOT_FAILED] 只补截图，勿重放操作。\n{report}\n后置截图失败: {exc}"
