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
  返回 `[ESC_ABORT]`；AI 自身发送 `esc` 快捷键时自动屏蔽 0.35s 避免误触发。
- `op` 同时兼容别名 `action`，减少 LLM 拼写失误导致的重试轮次。
- `expect_window` 支持单个字符串、`"a|b"` 或字符串数组（如 `["微信", "Weixin"]`），
  解决部分软件弹窗改标题导致的误拦截，同时失焦立即中止防误点。
- `paste` 专治微信等自绘输入控件 `clear=True` 失效或输入法吞字问题（自动保存并恢复原剪贴板）。
- `screenshot_after=True` 默认启用自适应 JPEG 内联压缩（`inline_max_bytes=9200`），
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
from windows_mcp.desktop import control_overlay, recipes as recipe_store
from windows_mcp.desktop.control import ControlBlocked, get_controller
from windows_mcp.desktop.screenshot_file import save_screenshot
from windows_mcp.desktop.text_finder import (
    EscapeAbortedError,
    escape_guard,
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
    get_cached_element,
    get_window_capture_region,
    resolve_window_hwnd,
)

logger = logging.getLogger(__name__)

_MAX_BATCH_STEPS = 100
_MAX_NESTED_STEPS = 30
_MAX_CONTROL_DEPTH = 2
_MAX_WHILE_ITERS = 20
_DEFAULT_WAIT_AFTER = 0.04
_MAX_WAIT_SECONDS = 10.0
# Antigravity 宿主对超过约 10 KB 的 MCP 图片会自动落盘 offload，导致模型必须多跑一轮 read_file
_DEFAULT_INLINE_MAX_BYTES = 9200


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
        normalized.append(item)
    return normalized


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


def _foreground_title() -> str:
    """读取当前前台窗口标题，用于 expect_window 安全校验。"""
    hwnd = ctypes.windll.user32.GetForegroundWindow()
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
    actual = _foreground_title()
    actual_low = actual.lower()
    if any(p.lower() in actual_low for p in patterns):
        return None
    return (
        f"第 {step_index} 步前中止：前台窗口已变为 {actual!r}，"
        f"不包含预期的 {patterns!r}。"
    )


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
    if clicks == 0:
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


def _paste_text(desktop: Any, owner: Any, step: dict[str, Any], wait_after: float) -> str:
    """通过剪贴板粘贴文本（自动备份并恢复原剪贴板），适合微信等易吞字的自绘输入控件。"""
    loc_raw = step.get("loc")
    text = str(step.get("text", ""))
    clear_all = _as_bool(step.get("clear", step.get("clear_all", False)), "clear")
    press_enter = _as_bool(step.get("press_enter", False), "press_enter")

    if loc_raw is not None:
        x, y = _parse_point(loc_raw, "loc")
        desktop._validate_screen_point(x, y)
        uia.AbsoluteMouseEvent(0, x, y)
        uia.Click(x, y, waitTime=0.04)

    # 保存原剪贴板文本（失败不影响主流程）
    had_prev = False
    prev_text = ""
    try:
        prev_text = uia.GetClipboardText() or ""
        had_prev = True
    except Exception:
        pass

    try:
        uia.SetClipboardText(text)
        if clear_all:
            desktop.shortcut("ctrl+a")
            time.sleep(0.02)
        desktop.shortcut("ctrl+v")
        time.sleep(0.05)
        if press_enter:
            desktop.shortcut("enter")
    finally:
        if had_prev:
            try:
                time.sleep(0.03)
                uia.SetClipboardText(prev_text)
            except Exception:
                pass

    owner.record_step_current()
    if wait_after > 0:
        time.sleep(wait_after)
    return f"paste(len={len(text)}{',enter' if press_enter else ''})"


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
    end_loc = _parse_point(step.get("loc"), "loc")
    from_raw = step.get("from_loc")
    from_loc = _parse_point(from_raw, "from_loc") if from_raw is not None else uia.GetCursorPos()
    desktop._validate_screen_point(*from_loc)
    desktop._validate_screen_point(*end_loc)
    duration = float(step.get("duration", 0.08))
    duration = max(0.0, min(10.0, duration))

    cx, cy = from_loc
    ex, ey = end_loc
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
        except Exception:
            eff_hwnd = None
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
    expect_window = ctx_cfg.get("expect_window")
    for s_idx, sub in enumerate(steps, start=1):
        escape_guard.check()
        owner.checkpoint_current()
        if sub["op"] != "switch":
            err = _check_expect_window(expect_window, s_idx)
            if err:
                raise RuntimeError(f"{label}: {err}")
        summary = _run_step(desktop, owner, sub, ctx_cfg=ctx_cfg, depth=depth + 1)
        results.append(summary)
    return results


def _run_step(
    desktop: Any,
    owner: Any,
    step: dict[str, Any],
    *,
    ctx_cfg: dict[str, Any] | None = None,
    depth: int = 0,
) -> str:
    cfg = ctx_cfg or {}
    op = step["op"]
    wait_after = _parse_wait(step.get("wait_after"), _DEFAULT_WAIT_AFTER)
    escape_guard.check()

    if op == "click":
        res = _fast_click(desktop, owner, step, wait_after)
        return res

    if op == "click_idx":
        raw_idx = step.get("index")
        if raw_idx is None or isinstance(raw_idx, bool):
            raise ValueError("click_idx 操作缺少整数 'index' 字段。")
        idx = int(raw_idx)
        optional = _as_bool(step.get("optional", False), "optional")
        eff_window, _, _ = _resolve_step_scope(step, cfg)
        el = get_cached_element(idx, window=eff_window)
        if not el:
            if optional:
                return f"click_idx(#{idx}): skipped(not cached)"
            raise RuntimeError(f"未找到缓存控件 [#{idx}]，请先调用 WindowState。")
        dx = int(step.get("dx", 0))
        dy = int(step.get("dy", 0))
        click_step = {
            "loc": [int(el["x"]) + dx, int(el["y"]) + dy],
            "button": step.get("button", "left"),
            "clicks": step.get("clicks", 1),
        }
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
        hit = find_text(
            query,
            hwnd=eff_hwnd,
            region=eff_region,
            mode=mode,
            exact=exact,
            index=index,
            timeout=timeout,
        )
        if not hit:
            if optional:
                return f"click_text({query!r}): skipped(not found)"
            raise RuntimeError(f"未找到文字 {query!r} (mode={mode}, timeout={timeout:.1f}s)")
        dx = int(step.get("dx", 0))
        dy = int(step.get("dy", 0))
        click_step = {
            "loc": [hit["x"] + dx, hit["y"] + dy],
            "button": step.get("button", "left"),
            "clicks": step.get("clicks", 1),
        }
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
                        "loc": [fhit["x"] + dx, fhit["y"] + dy],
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
                    desktop, owner, {"loc": [fhit["x"], fhit["y"]], "button": "left", "clicks": 1}, wait_after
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

        # 定位方式 1：按 WindowState 缓存的 [#index]
        raw_idx = step.get("index")
        target_text = str(step.get("target") or step.get("name") or step.get("text") or "").strip()
        loc_raw = step.get("loc")

        if raw_idx is not None and not isinstance(raw_idx, bool) and not target_text:
            idx = int(raw_idx)
            el = get_cached_element(idx, window=eff_window)
            if not el:
                if optional:
                    return f"set_value(#{idx}): skipped(not cached)"
                raise RuntimeError(f"未找到缓存控件 [#{idx}]，请先调用 WindowState。")
            pt_x, pt_y = int(el["x"]), int(el["y"])
            hit = uia_action_by_point(pt_x, pt_y, action="set_value", value=val)
            if hit:
                if press_enter:
                    desktop.shortcut("enter")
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
                if press_enter:
                    desktop.shortcut("enter")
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
                if press_enter:
                    desktop.shortcut("enter")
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
                desktop.scroll(loc=None, type="vertical", direction="down", wheel_times=margin_scroll_wheels)
                _sleep_interruptible(0.06)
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

    if op == "paste":
        return _paste_text(desktop, owner, step, wait_after)

    if op == "drag":
        return _fast_drag(desktop, owner, step, wait_after)

    if op == "move":
        loc = _parse_point(step.get("loc"), "loc")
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
        shortcut = str(step.get("shortcut", "")).strip()
        if not shortcut:
            raise ValueError("shortcut 操作缺少 'shortcut' 字段。")
        # 避免 AI 自己发的 Esc 被急停器误判为用户按下 Esc
        is_esc = "esc" in [part.strip().lower() for part in shortcut.split("+")]
        if is_esc:
            escape_guard.mark_ai_esc(0.35)
        desktop.shortcut(shortcut)
        if is_esc:
            escape_guard.flush_after_ai_esc()
        if wait_after > 0:
            _sleep_interruptible(wait_after)
        return f"shortcut({shortcut})"

    if op == "scroll":
        loc_raw = step.get("loc")
        loc = _parse_point(loc_raw, "loc") if loc_raw is not None else None
        scroll_type = str(step.get("type", "vertical"))
        direction = str(step.get("direction", "down"))
        wheel_times = int(step.get("wheel_times", 3))
        desktop.scroll(loc=loc, type=scroll_type, direction=direction, wheel_times=wheel_times)
        if wait_after > 0:
            _sleep_interruptible(wait_after)
        return f"scroll({scroll_type},{direction}x{wheel_times})"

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
        desktop.app(mode="switch", name=name)
        # 轮询确认目标窗口进入前台（最多 0.5s），切完立刻进入下一步
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            escape_guard.check()
            if name.lower() in _foreground_title().lower():
                break
            time.sleep(0.02)
        owner.record_step_current()
        if wait_after > 0:
            _sleep_interruptible(wait_after)
        return f"switch({name})"

    raise ValueError(
        f"不支持的操作类型 op={op!r}，可选: click/click_idx/click_text/wait_text/invoke_text/expand_text/"
        "set_value/if_text/while_not_text/drag/move/type/paste/shortcut/scroll/wait/switch。"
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

        # 自适应压到 inline_max_bytes 以内，尽量保留更大尺寸与可辨文字
        if inline_max_bytes > 0 and len(data) > inline_max_bytes:
            # 第一阶段：先尝试在不缩放（或当前 max_width）下适度降 quality
            for try_q in (65, 55, 45, 38, 32):
                if try_q >= q:
                    continue
                cand = _encode_jpeg_with_target(rgb, try_q)
                if len(cand) <= inline_max_bytes:
                    data = cand
                    break
            else:
                # 第二阶段：逐档缩小宽度并配合中等画质，直至稳稳低于内联阈值
                cur_w = rgb.size[0]
                best_rgb = rgb
                best_data = data
                found = False
                for ratio in (0.78, 0.62, 0.50, 0.40, 0.32, 0.25, 0.20, 0.16):
                    new_w = max(160, round(cur_w * ratio))
                    new_h = max(1, round(rgb.size[1] * (new_w / rgb.size[0])))
                    resized = rgb.resize((new_w, new_h), PILImage.Resampling.LANCZOS)
                    for try_q in (48, 38, 30, 24):
                        cand = _encode_jpeg_with_target(resized, try_q)
                        best_rgb = resized
                        best_data = cand
                        if len(cand) <= inline_max_bytes:
                            found = True
                            break
                    if found:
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
    @mcp.tool(
        name="Batch",
        description=(
            "单次 MCP 调用按顺序执行多步桌面操作（`op` 兼容别名 `action`）："
            "基础 click/click_idx/click_text/wait_text/drag/move/type/paste/shortcut/scroll/wait/switch；"
            "UIA 原生直调 invoke_text（含 SelectionItemPattern 侧边栏/Tab 直切）/expand_text/set_value；"
            "有界流程控制 if_text/while_not_text（支持 safe_margin_bottom 底部安全边距，嵌套<=2，循环<=20，全程 Esc 急停）。"
            "传 `window` 可自动绑定窗口及弹窗矩形、默认失焦中止并缩小定位范围。"
            "设 `return_state=True`（可配 `wait_settled=True`）可在同一次返回里直接带回最新增量 Diff 和 [#idx]，免多跑一轮 WindowState。"
            "支持可随时覆盖的本地配方：`save_recipe`（成功自动保存/覆盖，version+1）、`recipe` + `recipe_vars`（{{var}} 替换；失败自动附带最新 Diff 便于接管修复）以及 `recipe_action`（list/get/delete）。"
            "收到 `[ESC_ABORT]` 必须立刻停止并告知用户，不要自动重试。"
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
            raw_parsed = _parse_steps(steps)
            raw_steps_template = raw_parsed
            if recipe_vars is not None:
                vars_dict = json.loads(recipe_vars) if isinstance(recipe_vars, str) else dict(recipe_vars)
                parsed_steps = _parse_steps(recipe_store.apply_recipe_vars(raw_parsed, vars_dict))
            else:
                parsed_steps = raw_parsed
        else:
            raise ValueError("请提供 steps 或 recipe（或使用 recipe_action='list'/'get'/'delete'）。")

        stop_flag = _as_bool(stop_on_error, "stop_on_error")
        want_state = _as_bool(return_state, "return_state")
        use_settle = _as_bool(wait_settled, "wait_settled")
        want_shot = _as_bool(screenshot_after, "screenshot_after")
        parsed_region = _as_region(region) if region is not None else None
        parsed_display = _as_int_list(display, "display") if display is not None else None
        win_bind = window.strip() if isinstance(window, str) and window.strip() else None
        eff_expect_window = expect_window if expect_window is not None else win_bind
        ctx_cfg = {
            "expect_window": eff_expect_window,
            "default_window": win_bind,
            "default_region": parsed_region,
        }

        desktop = get_desktop()
        owner = get_controller()

        started = time.perf_counter()
        done_summaries: list[str] = []
        aborted_reason: str | None = None
        esc_aborted = False

        # 清理历史 Esc 低位状态；如当前正按住 Esc 则直接退出控制
        if escape_guard.reset():
            return "[ESC_ABORT] 检测到你正按住 Esc，已中止本次屏幕控制 (0/0 步)。"

        for idx, step in enumerate(parsed_steps, start=1):
            try:
                escape_guard.check()
            except EscapeAbortedError as exc:
                aborted_reason = str(exc)
                esc_aborted = True
                break
            owner.checkpoint_current()
            if step["op"] != "switch":
                err = _check_expect_window(eff_expect_window, idx)
                if err:
                    aborted_reason = err
                    break
            try:
                summary = _run_step(desktop, owner, step, ctx_cfg=ctx_cfg, depth=0)
                done_summaries.append(f"{idx}. {summary}")
            except EscapeAbortedError as exc:
                done_summaries.append(f"{idx}. ABORTED(esc)")
                aborted_reason = str(exc)
                esc_aborted = True
                break
            except ControlBlocked:
                raise
            except Exception as exc:
                msg = f"第 {idx} 步 ({step['op']}) 失败: {exc}"
                done_summaries.append(f"{idx}. FAILED({step['op']}): {exc}")
                if stop_flag:
                    aborted_reason = msg
                    break

        elapsed = time.perf_counter() - started
        succeeded = aborted_reason is None
        header = (
            f"Batch 中止 ({len(done_summaries)}/{len(parsed_steps)} 步, 耗时 {elapsed:.2f}s): {aborted_reason}"
            if aborted_reason
            else f"Batch 完成 ({len(done_summaries)}/{len(parsed_steps)} 步, 耗时 {elapsed:.2f}s)"
        )
        if loaded_recipe_name:
            header = f"[Recipe={loaded_recipe_name}] " + header
            if not esc_aborted:
                recipe_store.record_recipe_outcome(loaded_recipe_name, succeeded=succeeded)

        # 保存/覆盖配方（仅在执行成功且未中止时落盘，避免把半截失败步骤覆盖掉好配方）
        recipe_saved_note = ""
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

        detail = "\n".join(done_summaries)
        report = (f"{header}\n{detail}" if detail else header) + recipe_saved_note

        # 配方失败时自动附带目标窗口最新 Diff，让主模型无缝接管修复并原地覆盖旧配方
        need_state_text = want_state or (bool(loaded_recipe_name) and not succeeded and not esc_aborted)
        state_block = ""
        if need_state_text:
            try:
                state_window = win_bind
                if state_window is None:
                    ew = _parse_expect_windows(eff_expect_window)
                    state_window = "|".join(ew) if ew else None
                state_txt, _hwnd, _reg = capture_window_state_text(
                    state_window,
                    diff=True,
                    wait_settled=use_settle and not esc_aborted,
                    settle_timeout=settle_timeout,
                )
                state_block = f"\n---\n{state_txt}"
            except EscapeAbortedError as exc:
                state_block = f"\n{exc}"
            except Exception as exc:
                state_block = f"\n[State 抓取失败: {exc}]"
        elif use_settle and want_shot and not esc_aborted:
            try:
                state_window = win_bind
                capture_window_state_text(
                    state_window, diff=True, wait_settled=True, settle_timeout=settle_timeout
                )
            except Exception:
                pass

        report = report + state_block

        if not want_shot and not save_path:
            return report

        # 若未显式传 region 但绑定了 window，自动抓取该窗口及同进程可见弹窗/菜单的合并矩形
        shot_region = parsed_region
        if shot_region is None and win_bind:
            shot_region = get_window_capture_region(win_bind)

        try:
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

            encoded_bytes, out_fmt, coord_factor, out_size = _encode_image_bytes(
                raw_png,
                image_format=image_format,
                jpeg_quality=jpeg_quality,
                max_width=max_width,
                inline_max_bytes=max(0, int(inline_max_bytes)),
            )
            desktop_state = capture_result["desktop_state"]
            origin_x, origin_y = _image_origin(desktop_state)
            orig_size = desktop_state.screenshot_original_size
            orig_w = orig_size.width if orig_size else out_size[0]
            orig_h = orig_size.height if orig_size else out_size[1]
            # 综合截图自带缩放和 Batch 二次缩放，给出一步到位的换算公式
            base_scale = (desktop_state.screenshot_scale or 1.0)
            total_factor = round((1.0 / base_scale) * coord_factor, 6)

            meta = (
                f"\nOrigin=({origin_x},{origin_y}) "
                f"Region={orig_w}x{orig_h} "
                f"Img={out_fmt.upper()} {out_size[0]}x{out_size[1]} ({len(encoded_bytes)}B) "
                f"Scale={total_factor}"
                + (f" Saved={saved_path}" if saved_path else "")
                + f"\nFg={_foreground_title()!r}"
            )
            return [report + meta, Image(data=encoded_bytes, format=out_fmt)]
        except Exception as exc:
            logger.warning("Batch 后置截图失败", exc_info=True)
            return f"{report}\n后置截图失败: {exc}"
