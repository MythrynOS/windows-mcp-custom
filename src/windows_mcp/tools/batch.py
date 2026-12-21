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
- 全流程内置零开销物理 `Esc` 急停（GetAsyncKeyState）：执行途中按下 Esc 立即松开按键并中止，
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
import time
from typing import Any

from fastmcp import Context
from fastmcp.utilities.types import Image
from mcp.types import ToolAnnotations
from PIL import Image as PILImage

from windows_mcp import uia
from windows_mcp.desktop.window_scope import activation_target, menu_of, owned_by, owned_list_window, surface_title
from windows_mcp.desktop import independent_pointer as pointer_ops
from windows_mcp.desktop.independent_pointer import _check_selection, _cooperating, click as _virtual_click
from windows_mcp.tools.grid import GridUnavailable, grid_action, grid_text, pending_cells, selection_bounds, validate_grid_step, worksheet
from windows_mcp.desktop import activity, control_overlay, recipes as recipe_store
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
    capture_window_state_text,
    extract_window_section_text,
    find_matching_windows,
    get_cached_element,
    popup_action,
    popup_list_item,
    numeric_target,
    get_window_capture_region,
    resolve_window_hwnd,
)

logger = logging.getLogger(__name__)

_MAX_BATCH_STEPS = 100
_MAX_NESTED_STEPS = 30
_MAX_TOTAL_OPS = 120
_MAX_CONTROL_DEPTH = 2
_MAX_WHILE_ITERS = 20
_DEFAULT_WAIT_AFTER = 0.04
_MAX_WAIT_SECONDS = 10.0
# 按保守值 8000B 严格卡死硬上限（低于实测可内联样本 8552B），防止超限图被宿主落盘 offload
_DEFAULT_INLINE_MAX_BYTES = 8000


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
    op = item["op"]
    names = {
        "shortcut": ("shortcut", "keys", "sequence", "key"),
        "ensure_window": ("name", "title", "app"),
        "switch": ("name", "title"),
        "select_cell": ("cell", "range", "address"),
        "paste_grid": ("rows", "data"),
        "read_cells": ("cells", "addresses"),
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
    if op == "paste_grid" and "pad_rows" in item:
        pad = _as_bool(item.pop("pad_rows"), "pad_rows")
        rows = item.get("rows")
        if pad and isinstance(rows, list) and 0 < len(rows) <= 1000 and all(isinstance(r, list) for r in rows):
            width = max(map(len, rows))
            if width <= 256 and width * len(rows) <= 10000:
                item["rows"] = [r + [None] * (width - len(r)) for r in rows]
    if op in ("ensure_window", "switch") and "name" not in item and "window" in item:
        item["name"] = item["window"]


def _chords(step):
    from windows_mcp.desktop.service import _shortcut_to_vks, _MODIFIER_VKS

    value = step.get("shortcut")
    seq = value if isinstance(value, list) else [value]
    if not 1 <= len(seq) <= 16 or any(not isinstance(k, str) or not k.strip() for k in seq):
        raise ValueError("shortcut 需要快捷键字符串或 1–16 个连续组合键，如 [\"alt+f\",\"a\"]。")
    seq = [k.strip() for k in seq]
    if len(seq) > 1 and all(k.lower() in _MODIFIER_VKS for k in seq[:-1]) and seq[-1].lower() not in _MODIFIER_VKS:
        seq = ["+".join(seq)]
    for k in seq:
        if len(seq) > 1 and k.lower() in _MODIFIER_VKS:
            raise ValueError("独立修饰键不能混在连续按键中，请用 ctrl+s 形式。")
        if len(k) > 96 or k.count("+") > 7:
            raise ValueError("单个组合键过长，请用 keys 数组。")
        _shortcut_to_vks(k)
    return seq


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
        if op == "shortcut":
            _chords(step)
            if "interval" in step and not 0.025 <= _parse_wait(step["interval"]) <= 0.5:
                raise ValueError("shortcut.interval 需要 0.025 到 0.5 秒。")
        if "window" in step and not (isinstance(step["window"], str) and step["window"].strip()):
            raise ValueError("步骤 window 需要非空标题。")
        if op in ("ensure_window", "switch") and not str(step.get("name") or step.get("window") or "").strip():
            raise ValueError(f"第 {i} 步 {op} 需要 name 或 window 指定目标。")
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
            if "timeout" in step and not 0 <= _parse_wait(step["timeout"]) <= 2:
                raise ValueError("fill/verify timeout 需在 0–2 秒。")
            if any(k not in ("op","action","window","role","text","value","selected","wait_after","timeout") for k in step):
                raise ValueError("fill/verify 参数不支持，请核对字段。")
        if op == "activate":
            if (step.get("role") not in ("Button", "TabItem", "ListItem", "RadioButton")
                    or not isinstance(step.get("text"), str) or not step["text"].strip()):
                raise ValueError("activate 需要 role=Button/TabItem/ListItem/RadioButton 和完整 text。")
        if op == "graphic":
            mode = step.get("mode", "inspect")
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
            op not in ("click", "click_idx", "click_text", "drag", "move", "scroll")
            or step["pointer"] not in ("auto", "virtual", "system")
        ):
            raise ValueError("点击可选 pointer=auto/virtual/system。")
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
    if seconds < 0 or seconds > _MAX_WAIT_SECONDS:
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
        if target == fg:
            return None
        return input_warning(target) or f"[FOCUS_CHANGED] 第 {step_index} 步未执行，前台 HWND 与目标不符。"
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
            owner.record_step_current()
            cfg["default_window"] = name
            raise _BatchYield("[OWNED_POPUP] 已定位所属弹窗，后续动作未执行。核对新状态后再用 click_idx(index,rev)。")
        if time.monotonic() >= until:
            raise _BatchYield("[FOCUS_CHANGED] 未能激活指定窗口，未发送后续输入。")
        _sleep_interruptible(0.02)


def _step_guard(cfg, step, idx, owner):
    """Only the implicit window guard follows a verified owned surface."""
    expected = cfg.get("expect_window")
    root = cfg.get("default_window")
    cfg.pop("transition", None)
    cfg.pop("dialog_scope", None)
    if not root or cfg.get("explicit_expect") or expected != root:
        return _check_expect_window(expected, idx)
    child = step.get("window")
    matches = find_matching_windows(root)
    if not matches:
        return f"[FOCUS_CHANGED] 第 {idx} 步原窗口暂不可见，重新读取窗口状态。"
    if len(matches) != 1:
        return f"[WINDOW_AMBIGUOUS] 第 {idx} 步前中止，请指定完整窗口标题。"
    parent = matches[0]["hwnd"]
    fg = _foreground_root()
    if not fg:
        for _ in range(4):
            owner.checkpoint_current()
            _sleep_interruptible(0.015)
            fg = _foreground_root()
            if fg:
                break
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
    if (fg != parent and not child and not _popup_index(step)
            and (cfg.get("last_shortcut") or (
                cfg.get("last_button") and step["op"] in ("verify", "fill", "activate")
            )) and owned_by(parent, fg)):
        # After a menu shortcut an owned window can survive briefly. Only wait
        # for it to close; never send Esc, refocus, or replay the shortcut.
        for _ in range(18):
            escape_guard.check()
            owner.checkpoint_current()
            _check_selection(owner)
            _sleep_interruptible(0.025)
            current = _foreground_root()
            if current != fg:
                if current != parent:
                    return "[FOCUS_CHANGED] 附属窗口已切换，先核对新窗口。"
                fg = current
                break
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
            fg = _foreground_root()
        if parent == fg:
            return "[FOCUS_CHANGED] 尚未进入指定对话框，先读取窗口状态。"
    if parent == fg:
        return None
    if (cfg.get("menu_confirmed") and step["op"] == "shortcut" and not child
            and "alt" in _chords(step)[0].lower().split("+") and menu_of(parent, fg)):
        return "[FOCUS_CHANGED] 上一菜单确认后仍处于前台，未打开下一菜单，请先核对当前选项。"
    allowed = False
    if child and child != root:
        # Explicit full dialog title. A similarly named sibling still fails.
        windows = find_matching_windows(child)
        if len(windows) == 1 and windows[0]["title"] == child:
            dialog = windows[0]["hwnd"]
            if owned_by(parent, dialog):
                allowed = dialog == fg
                if step["op"] == "shortcut" or _popup_index(step):
                    if not allowed and _step_menu(step, dialog, fg):
                        allowed = True
                    if allowed:
                        cfg["dialog_scope"] = (parent, dialog)
    elif _popup_index(step):
        allowed = owned_by(parent, fg)
    elif step["op"] in ("shortcut", "click", "wait"):
        allowed = menu_of(parent, fg)
    if not allowed:
        if owned_by(parent, fg) and not input_warning(fg):
            title = surface_title(fg)
            hint = (f"已确认所属弹窗，核对后将步骤 window 设为 {title!r}。" if title
                    else "无标题附属窗口。先核对当前界面，用原窗口和最新 click_idx(index,rev) 单击已确认的 [inv] 按钮或 [inv]/[sel] 列表项。不要用坐标或向未确认的弹窗粘贴。")
            return f"[FOCUS_CHANGED] 第 {idx} 步未执行。{hint}"
        return input_warning(parent) or (
            f"[FOCUS_CHANGED] 第 {idx} 步未执行。目标不在前台或无法核验归属。"
            "单独用 switch(name=原窗口完整标题) 并读回新状态，勿对未知前台使用裸 Click 或 Shortcut。"
        )
    warning = input_warning(parent) or input_warning(fg)
    if cfg.get("dialog_scope"):
        warning = warning or input_warning(cfg["dialog_scope"][1])
    if warning:
        return warning
    cfg["transition"] = (parent, fg)
    return None


def _sequence_target(owner, step, cfg, dest, fg, pos, total, settle):
    """Wait for a stable authorized menu *before* sending the next key."""
    root = cfg.get("default_window")
    dialog = cfg.get("dialog_scope")
    follow = (pos and root and not cfg.get("explicit_expect")
              and (step.get("window", root) == root or (dialog and dest == dialog[1])))
    prefix = f"[FOCUS_CHANGED] 已派发 {pos}/{total} 个键，"
    previous = None
    for _ in range(12):
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        current = _foreground_root()
        if not current and pos:
            previous = None
            _sleep_interruptible(0.025)
            continue
        if dialog and (not owned_by(*dialog) or dest != dialog[1]
                       or (current != dest and not menu_of(dest, current))):
            raise _BatchYield(prefix + "对话框或下拉菜单归属已变化。")
        if not current or not (current == (dest if pos else fg)
                               or (follow and menu_of(dest, current))):
            raise _BatchYield(prefix + "核对前台后只补余下按键。")
        if pos and (warning := input_warning(current)):
            raise _BatchYield(warning)
        if settle and current != previous:
            previous = current
            _sleep_interruptible(0.04)
            continue
        escape_guard.check()
        owner.checkpoint_current()
        _check_selection(owner)
        observed = _foreground_root()
        if observed == current:
            return current
        if not settle or (observed and observed != dest and not (follow and menu_of(dest, observed))):
            raise _BatchYield(prefix + "前台再次变化。")
        previous = None
    raise _BatchYield(prefix + "菜单尚未稳定，未发送下一键。")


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
    page_keys = {"ctrl+pageup", "ctrl+pagedown", "ctrl+pgup", "ctrl+pgdn", "ctrl+tab", "ctrl+shift+tab"}
    interval = _parse_wait(step.get("interval"), 0.15 if menu_sequence else 0.025)
    for pos, chord in enumerate(seq):
        key = chord.lower().replace(" ", "").replace("control+", "ctrl+")
        current = _sequence_target(owner, step, cfg, dest, fg, pos, len(seq), bool(pos and menu_sequence))
        if key == "ctrl+v" and "transfer_seq" in cfg:
            expected = cfg["transfer_seq"]
            if not expected or _clipboard_seq() != expected:
                raise _BatchYield("[CLIPBOARD_CHANGED] 复制或剪切后剪贴板未就绪或已变化。未发粘贴，请先核对原对象，勿重复剪切。")
        transfer = key in ("ctrl+x", "ctrl+c")
        if transfer:
            before = _clipboard_seq()
        try:
            desktop.shortcut(chord)
        except (ControlBlocked, EscapeAbortedError):
            raise
        except Exception as exc:
            raise _BatchYield(f"[ACTION_UNCERTAIN] 第 {pos+1}/{len(seq)} 个键可能已发出，核对结果，禁止重放。") from exc
        if key == "ctrl+v":
            # 本次复制/剪切已完成粘贴派发，清理旧序号避免后续合法操作被过期状态误拦
            cfg.pop("transfer_seq", None)
        if transfer:
            cfg["transfer_seq"] = _clipboard_after_transfer(owner, current, before)
            if cfg["transfer_seq"] is None:
                raise _BatchYield("[CLIPBOARD_UNVERIFIED] 复制或剪切已派发，未确认剪贴板更新，核对原对象，勿重复剪切。")
        pause = 0.35 if key == "ctrl+v" else 0.18 if key in page_keys else 0
        if pos + 1 < len(seq):
            _sleep_interruptible(interval if "interval" in step else max(interval, pause))
        elif "wait_after" not in step:
            wait_after = max(wait_after, pause, 0.2 if menu_sequence else 0)
    if wait_after:
        _sleep_interruptible(wait_after)
    cfg["menu_confirmed"] = menu_sequence and key in ("enter", "return")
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
    if "所属弹窗" in reason or "附属窗口" in reason:
        summary = summary.split("任务继续")[0] + "保留弹窗，按任务核对目标，只补未完成动作，勿重放。"
    if prior:
        summary += "\n先前步骤记录：\n" + "\n".join(prior)
    # Never capture an unrelated foreground window or an occluded screenshot.
    if target:
        try:
            matches = find_matching_windows(target)
            if len(matches) == 1 and not input_warning(matches[0]["hwnd"]):
                text, hwnd, _ = capture_window_state_text(target, diff=False, max_nodes=90)
                if hwnd == matches[0]["hwnd"]:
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
    if pointer == "virtual" or (pointer == "auto" and _cooperating(owner)):
        if button != "left" or clicks != 1:
            pointer_ops.unsupported()
        used = _virtual_click(owner, x, y, step.get("_bound_hwnd"))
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
        pointer_ops.scroll(owner, hwnd or pointer_ops.checked_window(), loc, st, dr, n)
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
                if matched:
                    raise _BatchYield("[GRID_UNVERIFIED] 仅成功读回一次，请复核，勿重复粘贴。")
                raise _BatchYield(f"[GRID_UNVERIFIED] 已发送，未确认 {','.join(pending)}，"
                                  "请读回核对，仅补缺失项，勿整批重放。")
            _sleep_interruptible(0.12 if matched is not None else 0.035)
    return confirm


def _paste_text(
    desktop: Any, owner: Any, step: dict[str, Any], wait_after: float, *, hwnd: int, confirm_grid=None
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
            if not hwnd or hwnd != _foreground_root():
                raise _BatchYield("[FOCUS_CHANGED] 粘贴期间前台窗口变化，已停止后续输入。")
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

    field = desktop._focused_control() if clear_all else None
    track_field = field is not None and desktop._is_text_field(field)
    verify = track_field and not desktop._is_password(field)
    status = ",unverified" if clear_all else ""

    def check_field() -> None:
        check_target()
        if track_field:
            now = desktop._focused_control()
            try:
                same = now is not None and uia.ControlsAreSame(field, now)
            except Exception:
                same = False
            if not same:
                raise _BatchYield("[FOCUS_CHANGED] 输入框焦点变化，已停止后续输入。")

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
        if clear_all:
            check_field()
            desktop.shortcut("ctrl+a")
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
        else:
            _sleep_interruptible(0.28)
        if verify:
            # Compare in memory only. Never include field contents in batch diagnostics.
            expected = text.replace("\r\n", "\n")
            for attempt in range(4):
                check_field()
                actual = desktop._read_value(field)
                if actual is None:
                    if attempt:
                        raise _BatchYield("[PASTE_UNVERIFIED] 无法确认替换结果，已停止后续输入。")
                    break
                if actual.replace("\r\n", "\n") == expected:
                    status = ",verified"
                    break
                if attempt < 3:
                    _sleep_interruptible(0.06)
            else:
                raise _BatchYield("[PASTE_MISMATCH] 读回内容与预期不符，未发 Enter。请检查输入框，勿重复粘贴。")
        if press_enter:
            check_field()
            if clear_all and status != ",verified":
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
    """支持物理 Esc 急停的拖拽实现（补发真实 MOUSEEVENTF_MOVE，兼容 Win11 画图/WinUI）。"""
    if step.get("pointer") == "virtual" or (_cooperating(owner) and step.get("pointer") != "system"):
        pointer_ops.unsupported()
    _shared(owner)
    end_loc = _parse_point(step.get("loc"), "loc")
    from_raw = step.get("from_loc")
    from_loc = _parse_point(from_raw, "from_loc") if from_raw is not None else uia.GetCursorPos()
    desktop._validate_screen_point(*from_loc)
    desktop._validate_screen_point(*end_loc)
    duration = float(step.get("duration", 0.08))
    duration = max(0.0, min(10.0, duration))

    cx, cy = from_loc
    ex, ey = end_loc
    activity.update(hit={"x": cx, "y": cy, "pulse": False})
    steps_n = max(2, min(120, max(1, round(duration / 0.01)))) if duration > 0 else max(
        2, min(40, max(abs(ex - cx), abs(ey - cy)) // 25)
    )
    interval = (duration / steps_n) if duration > 0 else 0.008

    escape_guard.check()
    owner.checkpoint_current()
    uia.AbsoluteMouseEvent(0, cx, cy)
    _sleep_interruptible(0.02)
    uia.PressMouse(cx, cy, waitTime=0.03)
    try:
        for i in range(1, steps_n + 1):
            escape_guard.check()
            owner.checkpoint_current()
            tx = cx + round((ex - cx) * i / steps_n)
            ty = cy + round((ey - cy) * i / steps_n)
            uia.SetCursorPos(tx, ty)
            activity.update(hit={"x": tx, "y": ty, "pulse": False})
            uia.AbsoluteMouseEvent(0, tx, ty)
            owner.record_step_current()
            if interval > 0:
                _sleep_interruptible(interval)
    finally:
        # 无论正常结束还是被 Esc 急停，都保证立刻松开左键！
        uia.ReleaseMouse(waitTime=0.04)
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
        if sub["op"] != "switch":
            err = _step_guard(ctx_cfg, sub, s_idx, owner)
            if err:
                if _cooperating(owner) and err.startswith("[FOCUS_CHANGED]"):
                    raise _BatchYield(f"{err} ({label})")
                raise RuntimeError(f"{label}: {err}")
        summary = _run_step(desktop, owner, sub, ctx_cfg=ctx_cfg, depth=depth + 1)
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
    wait_after = _parse_wait(step.get("wait_after"), _DEFAULT_WAIT_AFTER)
    escape_guard.check()
    _charge_op(cfg, 1)

    if op in {"click", "click_idx", "pick_item", "click_text", "invoke_text", "expand_text", "set_value",
              "verify", "fill", "activate", "graphic", "set_number", "point", "select_cell", "read_cells", "paste_grid", "paste", "type", "shortcut", "scroll", "drag", "move"}:
        fg = _foreground_root()
        bound = step.get("window") or cfg.get("default_window")
        dest = resolve_window_hwnd(bound)[0] if bound else fg
        if "pipeline_hwnd" in cfg and (fg != dest or dest != cfg["pipeline_hwnd"]):
            raise _BatchYield("[PIPELINE_WINDOW] 前台已变化。")
        transition = cfg.pop("transition", None)
        if transition:
            parent, active = transition
            dialog = cfg.get("dialog_scope")
            if dialog:
                if (dialog != (parent, dest) or not owned_by(parent, dest) or fg != active
                        or (fg != dest and not _step_menu(step, dest, fg))):
                    raise _BatchYield("[FOCUS_CHANGED] 二级菜单归属变化，未派发。")
                if fg != dest:
                    parent = dest
            if dest == parent and _popup_index(step):
                if fg != active or not owned_by(parent, fg):
                    raise _BatchYield("[FOCUS_CHANGED] 附属窗口已变化，未派发。")
                warning = input_warning(parent) or input_warning(active)
                if warning:
                    raise _BatchYield(warning)
                return _invoke_popup(owner, step, parent, active, wait_after)
            if (fg != active or (dest == parent and not menu_of(parent, fg))
                    or (dest != parent and (dest != fg or not owned_by(parent, fg)))):
                raise _BatchYield("[FOCUS_CHANGED] 菜单或对话框已变化。")
        if op == "pick_item":
            raise _BatchYield("[FOCUS_CHANGED] 未检测到所属列表菜单，未派发。")
        warning = input_warning(dest)
        if warning or not fg or (fg != dest and not transition):
            raise _BatchYield(warning or "[FOCUS_CHANGED] 目标窗口未在前台，未派发输入。")
        if op != "point":
            _check_selection(owner)

    if op == "ensure_window":
        name = str(step.get("name") or step.get("window") or "").strip()
        if not name:
            raise ValueError("ensure_window 操作缺少 'name' 字段。")
        allow_launch = _as_bool(step.get("launch", True), "launch")
        timeout = _parse_wait(step.get("timeout"), 4.0)
        matches = find_matching_windows(name)
        if len(matches) > 1:
            cands = [{"hwnd": m["hwnd"], "title": m["title"]} for m in matches[:6]]
            raise _BatchYield(f"ensure_window({name!r}) 匹配到 {len(matches)} 个窗口存在歧义: {cands}")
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
            cfg["default_window"] = cfg.get("default_window") or name
            if cfg.get("expect_window") is None:
                cfg["expect_window"] = name
            return f"ensure_window(switch:{target_title!r})"
        if not allow_launch:
            raise RuntimeError(f"ensure_window 未找到窗口 {name!r} (launch=False)。")
        owner.checkpoint_current()
        desktop.app(mode="launch", name=name)
        deadline = time.monotonic() + max(0.5, timeout)
        while time.monotonic() < deadline:
            escape_guard.check()
            found = find_matching_windows(name)
            if len(found) > 1:
                raise _BatchYield("[WINDOW_AMBIGUOUS] 启动后发现多个候选。")
            if found:
                warning = input_warning(found[0]["hwnd"])
                if warning:
                    raise _BatchYield(warning)
                if _foreground_root() != found[0]["hwnd"]:
                    _sleep_interruptible(0.08)
                    continue
                cfg["default_window"] = cfg.get("default_window") or name
                if cfg.get("expect_window") is None:
                    cfg["expect_window"] = name
                owner.record_step_current()
                return f"ensure_window(launch:{found[0]['title']!r})"
            time.sleep(0.08)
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
            if lines or not scroll_if_missing or attempt >= max_scrolls:
                break
            _fast_scroll(desktop, owner, direction="down", wheel_times=4, interval=0.04)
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
        if not el:
            if optional:
                return f"click_idx(#{idx}): skipped(not cached/stale)"
            raise _BatchYield(f"[STALE_INDEX] 无法确认 [#{idx}] rev={rev_val} 的当前目标，未操作。请先核对返回的窗口状态，使用新的编号与 rev。")
        click_step = {
            "loc": [int(el["x"]) + dx, int(el["y"]) + dy],
            "button": step.get("button", "left"),
            "clicks": step.get("clicks", 1),
        }
        click_step.update(pointer=step.get("pointer", "auto"), _bound_hwnd=fg)
        _fast_click(desktop, owner, click_step, wait_after)
        return f"click_idx(#{idx} {el.get('name', '')!r}@{el['x']+dx},{el['y']+dy})"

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
                fhit = find_text(
                    target_text,
                    hwnd=eff_hwnd,
                    region=eff_region,
                    mode=mode,
                    exact=exact,
                    index=text_idx,
                    timeout=timeout,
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
        result = pointer_ops.field_action(owner, fg, step, _sleep_interruptible)
        if "wait_after" in step:
            _sleep_interruptible(wait_after)
        return result
    if op == "activate":
        state = pointer_ops.activate(owner, fg, step["role"], step["text"], _sleep_interruptible)
        if state == "invoked" or "wait_after" in step:
            _sleep_interruptible(wait_after)
        return f"activate({step['role']},{state})"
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
            if cfg.get("ops_used", 0) >= cfg.get("ops_limit", _MAX_TOTAL_OPS):
                raise _BatchYield(f"[RECHECK_TARGET] 本批动作预算已用完，当前边界 {box}。请重新核对目标。")
            _charge_op(cfg)

        arrow = desktop.graphic_arrow if mode == "place" else desktop.shortcut
        outcome = pointer_ops.graphic(owner, fg, point, mode, step.get("token"), target,
                                      _sleep_interruptible, shortcut=arrow, charge=charge,
                                      direction=step.get("direction"), count=step.get("count", 1))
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
            raise _BatchYield("[GRID_FOCUS] 需要绑定 Excel 窗口。")

        def check_grid():
            escape_guard.check()
            owner.checkpoint_current()
            _check_selection(owner)
            if _foreground_root() != fg:
                raise _BatchYield("[FOCUS_CHANGED] Excel 窗口失焦。")

        def mark_cell(node):
            rect = node.BoundingRectangle
            activity.update(hit={"x": (rect.left + rect.right) // 2, "y": (rect.top + rect.bottom) // 2})

        try:
            if op == "select_cell" and ":" in step["cell"]:
                _charge_op(cfg, sum(selection_bounds(step["cell"])))
                sheet, values = grid_action(step, fg, check_grid, mark_cell, extend=desktop.shortcut)
            else:
                sheet, values = grid_action(step, fg, check_grid, mark_cell)
        except (ControlBlocked, EscapeAbortedError, _BatchYield):
            raise
        except GridUnavailable as exc:
            raise _BatchYield(f"[GRID_UNAVAILABLE] {exc}") from exc
        except Exception as exc:
            raise _BatchYield("[GRID_UNAVAILABLE] 单元格状态不确定，请重新核对。") from exc
        if op == "read_cells":
            return "read_cells=" + json.dumps({"sheet": sheet, "values": values}, ensure_ascii=False)
        owner.record_step_current()
        if op == "select_cell":
            return f"select_cell({sheet!r},{step['cell']})"

    if op == "paste_grid":
        if cfg.get("transfer_seq") is not None:
            raise _BatchYield("[CLIPBOARD_PENDING] 前一步复制或剪切的对象尚未粘贴，为防止图表/对象丢失未覆盖剪贴板。")
        rows = step.get("rows")
        text = grid_text(rows)
        focus = worksheet(fg) if bound else None
        if bound and not focus:
            # 仅在瞬态失去工作表焦点时动态等待恢复（避免切页/关菜单后 0ms 秒抛 GRID_FOCUS）
            wait_deadline = time.monotonic() + 0.6
            while True:
                escape_guard.check()
                owner.checkpoint_current()
                _check_selection(owner)
                if _foreground_root() != fg:
                    raise _BatchYield("[FOCUS_CHANGED] 粘贴前窗口已变化，未发送。")
                focus = worksheet(fg)
                if focus or time.monotonic() >= wait_deadline:
                    break
                _sleep_interruptible(0.03)
        if not focus:
            raise _BatchYield("[GRID_FOCUS] 需要绑定 Excel 窗口并选中起始单元格，请退出编辑状态。")
        def preflight():
            escape_guard.check()
            owner.checkpoint_current()
            _check_selection(owner)
            if _foreground_root() != fg or worksheet(fg) != focus:
                raise _BatchYield("[FOCUS_CHANGED] 粘贴前目标变化，未发送。")

        preflight()
        # Selection can become visible while the previous command is still settling.
        _sleep_interruptible(0.08)
        preflight()
        try:
            sheet, expected, before = grid_action(step, fg, preflight, None, probe_rows=rows)
        except (EscapeAbortedError, ControlBlocked, _BatchYield):
            raise
        except Exception as exc:
            raise _BatchYield("[GRID_UNAVAILABLE] 粘贴前无法确认目标单元格，未发送。") from exc
        confirm = _grid_confirmation(fg, sheet, expected, before)
        _paste_text(desktop, owner, {"op": op, "_grid_focus": focus, "text": text},
                    wait_after, hwnd=fg, confirm_grid=confirm)
        size = len(rows) * len(rows[0])
        checked = len(expected)
        mode = "display" if checked == size else "sample"
        formulas = sum(str(v).startswith("=") for v in expected.values())
        return (f"paste_grid({len(rows)}x{len(rows[0])},sent,{mode}={checked}/{size},"
                f"formula_results_changed={formulas})")

    if op == "paste":
        if cfg.get("transfer_seq") is not None:
            raise _BatchYield("[CLIPBOARD_PENDING] 前一步复制或剪切的对象尚未粘贴，为防止图表/对象丢失未覆盖剪贴板。")
        return _paste_text(desktop, owner, step, wait_after, hwnd=fg)

    if op == "drag":
        return _fast_drag(desktop, owner, step, wait_after)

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
        return _send_sequence(desktop, owner, step, cfg, dest, fg, wait_after)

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
        owner.record_step_current()
        return f"wait({duration:.2f}s)"

    if op == "switch":
        name = str(step.get("name", "")).strip()
        if not name:
            raise ValueError("switch 操作缺少 'name' 字段。")
        owner.checkpoint_current()
        switch_hwnd = resolve_window_hwnd(name)[0]
        _activate_document(desktop, owner, switch_hwnd, name, cfg, 0.5)
        owner.record_step_current()
        if wait_after > 0:
            _sleep_interruptible(wait_after)
        return f"switch({name})"

    raise ValueError(
        f"不支持的操作类型 op={op!r}，可选: ensure_window/expect/read/yield/click/click_idx/click_text/"
        "wait_text/invoke_text/expand_text/set_value/if_text/while_not_text/drag/move/point/type/paste/paste_grid/select_cell/read_cells/shortcut/scroll/wait/switch。"
    )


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
) -> tuple[bytes, str, float, tuple[int, int]]:
    """压缩截图；当 inline_max_bytes > 0 且为 jpeg 时，自适应控制在宿主内联阈值以内。"""
    fmt = (image_format or "jpeg").strip().lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in ("jpeg", "png"):
        raise ValueError(f"image_format 仅支持 'jpeg' 或 'png'，收到 {image_format!r}")

    with PILImage.open(io.BytesIO(png_bytes)) as src:
        orig_w, orig_h = src.size
        # 如果原图 PNG 本身已低于宿主内联阈值，直接返回 1:1 无损 PNG（更清晰且不反膨胀）
        if inline_max_bytes > 0 and len(png_bytes) <= inline_max_bytes and (
            max_width is None or max_width <= 0 or orig_w <= max_width
        ):
            return png_bytes, "png", 1.0, (orig_w, orig_h)
        img = src
        if max_width is not None and max_width > 0 and orig_w > max_width:
            scale = max_width / orig_w
            img = src.resize((max_width, max(1, round(orig_h * scale))), PILImage.Resampling.LANCZOS)

        if fmt == "png":
            if inline_max_bytes > 0 and len(png_bytes) <= inline_max_bytes and img.size == src.size:
                return png_bytes, "png", 1.0, img.size
            if img.size == src.size:
                return png_bytes, "png", 1.0, img.size
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            out_scale = orig_w / img.size[0]
            return buf.getvalue(), "png", round(out_scale, 6), img.size

        rgb = img.convert("RGB") if img.mode != "RGB" else img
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
                    (0.75, 48),
                    (0.58, 42),
                    (0.45, 38),
                    (0.35, 34),
                    (0.26, 30),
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
    from windows_mcp.tools import pipeline
    lane = pipeline.Pipeline()

    @mcp.tool(
        name="Batch",
        description='Run ordered desktop steps in one call. Bind the title, check state changes, and stop immediately on [ESC_ABORT]. Elevated pointer requests require explicit human approval. window, steps=[{"op":"click","loc":[x,y]}], return_state=True, wait_settled=True, WindowState, click_idx, click_text, wait_text, type(loc,text), paste(text,clear=True), click_idx(index,rev), shortcut, move, drag, scroll, switch, ensure_window, expect, read, yield, invoke_text, expand_text, set_value, if_text, while_not_text, save_recipe, recipe, recipe_vars, recipe_action. Esc. reviewed_pointer, pointer_begin(hwnd), pointer_send(hwnd,points), pointer_end. The paste step uses keyboard focus when loc is omitted. Use clear=True only to replace the full field. Optional progress is a public, short, non-sensitive task label. Use point(loc) for the AI cursor, click(pointer="virtual") for a native single click without moving the system mouse. For a selected Excel cell, bind window and use paste_grid(rows) once with a rectangular array. Verify totals and save location. Excel: select_cell(cell,sheet), paste_grid(rows,start,sheet), read_cells(cells,sheet). screenshot_after="auto". Use shortcut(keys=["alt+f","a"]) for up to 16 chords. Use exact step.window for an owned dialog. select_cell accepts visible ranges. Use read_cells with explicit sheet when a chart is selected. paste_grid checks two consecutive displays. Never replay ACTION_UNCERTAIN. Prefer graphic(mode=place,loc=[x,y],to=[left,top]) for an already focused selected graphic, else inspect then place with token. Avoid repeated arrow batches. graphic(loc,mode=inspect|select|place|move|nudge,token,to,direction,count). Group activate(role=TabItem|ListItem|RadioButton|Button,text=exact label) steps in one Batch. Use the full window title, set_number(index,rev,value). Batch known dialog steps together. fill(text=exact Edit name,value=string) verifies twice. verify(role,text[,value or selected=true]) waits for a unique enabled target. Chain these after activate without intermediate snapshots. Never replay uncertain input. return_state follows unique owned dialogs. After opening a menu, pick_item(text) selects one exact visible ListItem within the same batch.',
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
        steps: list[dict[str, Any]] | str | None = None,
        expect_window: str | list[str] | None = None,
        window: str | None = None,
        stop_on_error: bool | str = True,
        return_state: bool | str = False,
        wait_settled: bool | str = False,
        settle_timeout: float = 1.5,
        screenshot_after: bool | str = False,
        region: list[int] | str | None = None,
        display: list[int] | str | None = None,
        save_path: str | None = None,
        image_format: str = "jpeg",
        jpeg_quality: int = 75,
        max_width: int | None = None,
        inline_max_bytes: int = _DEFAULT_INLINE_MAX_BYTES,
        recipe: str | None = None,
        recipe_vars: dict[str, Any] | str | None = None,
        save_recipe: str | None = None,
        recipe_description: str | None = None,
        recipe_action: str | None = None,
        progress: str | None = None,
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
        stop_flag = _as_bool(stop_on_error, "stop_on_error")
        want_state = _as_bool(return_state, "return_state")
        use_settle = _as_bool(wait_settled, "wait_settled")
        auto_shot = isinstance(screenshot_after, str) and screenshot_after.strip().lower() == "auto"
        want_shot = False if auto_shot else _as_bool(screenshot_after, "screenshot_after")
        parsed_region = _as_region(region) if region is not None else None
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
        esc_aborted = False

        # 清理历史 Esc 低位状态与粘性取消标志；如当前正按住 Esc 则直接退出控制
        if escape_guard.reset():
            return "[ESC_ABORT] 检测到你正按住 Esc，已中止本次屏幕控制 (0/0 步)。"

        if pipeline.enabled and win_bind and any(
            s["op"] in ("prefetch", "resume") for s in parsed_steps
        ):
            matches = find_matching_windows(win_bind)
            if (len(matches) != 1 or matches[0]["title"] != win_bind
                    or matches[0]["hwnd"] != _foreground_root()):
                return "[PIPELINE_WINDOW] 需要唯一、完整的前台窗口标题，本批未执行。"
            ctx_cfg["pipeline_hwnd"] = matches[0]["hwnd"]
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
                if step["op"] not in ("switch", "ensure_window"):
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
                activity.update(step["op"], idx, len(parsed_steps))
                if step["op"] == "resume":
                    done_summaries.append(f"{idx}. resume(verified)")
                    continue
                if step["op"] == "prefetch":
                    escape_guard.check()
                    if _foreground_root() != ctx_cfg["pipeline_hwnd"]:
                        raise _BatchYield("[PIPELINE_WINDOW] 前台已变化。")
                    ticket = lane.start(owner, win_bind, step, ctx_cfg["pipeline_hwnd"])
                    return "\n".join(done_summaries + [
                        f"[PIPELINE_PENDING] ticket={ticket} 后台只读检查尚未确认。"
                        "下一批先 resume(ticket)，勿重放已完成步骤。"
                    ])
                summary = _run_step(desktop, owner, step, ctx_cfg=ctx_cfg, depth=0)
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
                    recover = (idx, yielded_reason, True)
                    break
                done_summaries.append(f"{idx}. YIELD: {yielded_reason}")
                break
            except ControlBlocked:
                raise
            except Exception as exc:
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
        succeeded = (aborted_reason is None) and (failed_count == 0) and (yielded_reason is None) and (not esc_aborted)

        # 若触发物理 Esc 急停，跳过一切后续状态抓取、截图和配方写入，立即返回
        if esc_aborted:
            t_total = time.perf_counter() - started
            esc_header = (
                f"[ESC_ABORT] Batch 急停 ({len(done_summaries)}/{len(parsed_steps)} 步, "
                f"total={t_total:.2f}s): {aborted_reason or '检测到按下 Esc，已立即停止屏幕控制。'}"
            )
            detail = "\n".join(done_summaries)
            return f"{esc_header}\n{detail}" if detail else esc_header

        win_bind = ctx_cfg.get("default_window") or win_bind
        eff_expect_window = ctx_cfg.get("expect_window")
        if recover:
            idx, reason, dispatched = recover
            target = parsed_steps[idx - 1].get("window") or win_bind
            if not target and isinstance(eff_expect_window, str):
                target = eff_expect_window
            try:
                return _recovery_report(owner, target, idx, len(parsed_steps), reason,
                                        done_summaries, dispatched=dispatched)
            except EscapeAbortedError as exc:
                return f"[ESC_ABORT] {exc}"

        # Auto captures only a failed, still-foreground, unambiguous target.
        # Explicit True and save_path retain their original evidence semantics.
        handle = None
        if auto_shot and win_bind and not succeeded and not save_path:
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

        # 配方失败或 yield 暂停时自动附带目标窗口最新 Diff，便于主模型当场接管
        need_state_text = (want_state or (bool(yielded_reason) and not (auto_shot and want_shot))
                           or (bool(loaded_recipe_name) and not succeeded)
                           or (yielded_reason or "").startswith(("[STALE_INDEX]", "[OWNED_POPUP]")))
        # New local checks don't need a full potentially sensitive form dump on failure.
        if (yielded_reason and step["op"] in ("fill", "verify") and not want_state
                and not loaded_recipe_name):
            need_state_text = False
        state_block = ""
        t_state = 0.0
        state_t0 = time.perf_counter()
        if need_state_text:
            try:
                state_window = win_bind
                if state_window is None:
                    ew = _parse_expect_windows(eff_expect_window)
                    state_window = "|".join(ew) if ew else None
                if want_state and not yielded_reason and not aborted_reason:
                    state_window = _state_target(state_window)
                state_txt, _hwnd, _reg = capture_window_state_text(
                    state_window,
                    diff=not (yielded_reason or "").startswith(("[STALE_INDEX]", "[OWNED_POPUP]")),
                    wait_settled=use_settle,
                    settle_timeout=settle_timeout,
                    update_cache=True,
                )
                state_block = f"\n---\n{state_txt}"
            except EscapeAbortedError as exc:
                return f"[ESC_ABORT] Batch 急停（状态抓取阶段）: {exc}"
            except Exception as exc:
                state_block = f"\n[State 抓取失败: {exc}]"
            t_state = time.perf_counter() - state_t0
        elif use_settle and want_shot:
            # 仅为截图等待画面稳定时 update_cache=False，绝不污染模型持有的 Diff 基线和 [#idx]！
            try:
                capture_window_state_text(
                    win_bind,
                    diff=True,
                    wait_settled=True,
                    settle_timeout=settle_timeout,
                    update_cache=False,
                )
            except EscapeAbortedError as exc:
                return f"[ESC_ABORT] Batch 急停（稳定等待阶段）: {exc}"
            except Exception:
                pass
            t_state = time.perf_counter() - state_t0

        def _make_header(t_shot: float = 0.0) -> str:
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
            return (f"[Recipe={loaded_recipe_name}] " + base) if loaded_recipe_name else base

        detail = "\n".join(done_summaries)
        if (succeeded and len(parsed_steps) >= 3 and len(done_summaries) == len(parsed_steps)
                and all(s["op"] in ("activate", "verify", "fill") for s in parsed_steps)
                and all("invoked" not in line for line in done_summaries)):
            detail = f"已核对 {len(parsed_steps)} 步，填写 {sum(s['op']=='fill' for s in parsed_steps)} 项。"
        tail = recipe_saved_note + collected_block + state_block

        if not want_shot and not save_path:
            header = _make_header(0.0)
            return (f"{header}\n{detail}" if detail else header) + tail

        # 若未显式传 region 但绑定了 window，自动抓取该窗口及同进程可见弹窗/菜单的合并矩形
        shot_region = parsed_region
        if shot_region is None and win_bind:
            shot_region = get_window_capture_region(win_bind)

        if auto_shot and not save_path and (
            not shot_region or _foreground_root() != handle
        ):
            return _make_header(0.0) + "\n" + detail + tail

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
            encoded_bytes, out_fmt, coord_factor, out_size = _encode_image_bytes(
                raw_png,
                image_format=image_format,
                jpeg_quality=jpeg_quality,
                max_width=max_width,
                inline_max_bytes=hard_limit,
            )
            t_shot = time.perf_counter() - shot_t0
            header = _make_header(t_shot)
            report = (f"{header}\n{detail}" if detail else header) + tail

            # 硬上限最终校验：超过预算且开启内联限额时，显式返回省略标志而非静默塞回超额图
            if hard_limit > 0 and len(encoded_bytes) > hard_limit:
                return f"{report}\nImgOmitted(编码后 {len(encoded_bytes)}B 超过硬上限 {hard_limit}B，请缩小 region 后重试)"

            desktop_state = capture_result["desktop_state"]
            origin_x, origin_y = _image_origin(desktop_state)
            orig_size = desktop_state.screenshot_original_size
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
                + (f" Saved={saved_path}" if saved_path else "")
                + low_res_warn
                + f"\nFg={_foreground_title()!r}"
            )
            return [report + meta, Image(data=encoded_bytes, format=out_fmt)]
        except EscapeAbortedError as exc:
            return f"[ESC_ABORT] Batch 急停（截图阶段）: {exc}"
        except Exception as exc:
            logger.warning("Batch 后置截图失败", exc_info=True)
            t_shot = time.perf_counter() - shot_t0
            header = _make_header(t_shot)
            report = (f"{header}\n{detail}" if detail else header) + tail
            return f"{report}\n后置截图失败: {exc}"
