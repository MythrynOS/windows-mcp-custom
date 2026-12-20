"""Batch 工具：单次 MCP 调用按顺序执行多步桌面操作，兼顾极速、省额度与稳定性。

设计原则（个人私有增强模块，尽量零侵入上游代码）：
- 单次调用可顺序执行最多 100 步：
  click / click_text / wait_text / drag / move / type / paste / shortcut / scroll / wait / switch。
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
from windows_mcp.desktop import control_overlay
from windows_mcp.desktop.control import ControlBlocked, get_controller
from windows_mcp.desktop.screenshot_file import save_screenshot
from windows_mcp.desktop.text_finder import EscapeAbortedError, escape_guard, find_text
from windows_mcp.desktop.utils import as_bool as _as_bool
from windows_mcp.desktop.utils import as_int_list as _as_int_list
from windows_mcp.infrastructure import with_analytics
from windows_mcp.tools._snapshot_helpers import (
    _as_region,
    _image_origin,
    capture_desktop_state,
)

logger = logging.getLogger(__name__)

_MAX_BATCH_STEPS = 100
_DEFAULT_WAIT_AFTER = 0.04
_MAX_WAIT_SECONDS = 10.0
# Antigravity 宿主对超过约 10 KB 的 MCP 图片会自动落盘 offload，导致模型必须多跑一轮 read_file
_DEFAULT_INLINE_MAX_BYTES = 9200


def _parse_steps(value: list[dict[str, Any]] | str) -> list[dict[str, Any]]:
    parsed = json.loads(value) if isinstance(value, str) else value
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("steps 必须是非空数组，每项为包含 'op'（或别名 'action'）的对象。")
    if len(parsed) > _MAX_BATCH_STEPS:
        raise ValueError(f"steps 数量不能超过 {_MAX_BATCH_STEPS} 步，当前为 {len(parsed)} 步。")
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


def _run_step(desktop: Any, owner: Any, step: dict[str, Any]) -> str:
    op = step["op"]
    wait_after = _parse_wait(step.get("wait_after"), _DEFAULT_WAIT_AFTER)
    escape_guard.check()

    if op == "click":
        res = _fast_click(desktop, owner, step, wait_after)
        return res

    if op == "click_text":
        query = str(step.get("text", "")).strip()
        if not query:
            raise ValueError("click_text 操作缺少 'text' 字段。")
        mode = str(step.get("mode", "auto"))
        exact = _as_bool(step.get("exact", False), "exact")
        index = int(step.get("index", 0))
        timeout = _parse_wait(step.get("timeout"), 2.0)
        optional = _as_bool(step.get("optional", False), "optional")
        region_raw = step.get("region")
        region = _as_region(region_raw) if region_raw is not None else None
        hit = find_text(query, region=region, mode=mode, exact=exact, index=index, timeout=timeout)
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

    if op == "wait_text":
        query = str(step.get("text", "")).strip()
        if not query:
            raise ValueError("wait_text 操作缺少 'text' 字段。")
        mode = str(step.get("mode", "auto"))
        exact = _as_bool(step.get("exact", False), "exact")
        timeout = _parse_wait(step.get("timeout"), 3.0)
        optional = _as_bool(step.get("optional", False), "optional")
        region_raw = step.get("region")
        region = _as_region(region_raw) if region_raw is not None else None
        hit = find_text(query, region=region, mode=mode, exact=exact, timeout=timeout)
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
        f"不支持的操作类型 op={op!r}，可选: click/click_text/wait_text/drag/move/type/paste/shortcut/scroll/wait/switch。"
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
                for ratio in (0.78, 0.62, 0.50, 0.40, 0.32, 0.25):
                    new_w = max(220, round(cur_w * ratio))
                    new_h = max(1, round(rgb.size[1] * (new_w / rgb.size[0])))
                    resized = rgb.resize((new_w, new_h), PILImage.Resampling.LANCZOS)
                    for try_q in (48, 38, 30):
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
            "单次 MCP 调用按顺序执行多步桌面操作（click/click_text/wait_text/drag/move/type/paste/shortcut/scroll/wait/switch；"
            "`op` 兼容别名 `action`）。"
            "`click_text` 与 `wait_text` 支持 UIA 优先 + Windows 离线中文 OCR 兜底，可带 `region`/`mode`/`index`/`timeout`/`optional`。"
            "执行途中用户按下物理 Esc 会立即急停并返回 `[ESC_ABORT]`，收到后应立刻停止并告知用户，不要自动重试。"
            "强烈建议传入 `expect_window`（支持字符串、`'微信|Weixin'` 或数组），失焦立即中止防误点。"
            "输入中文到自绘控件优先用 `op:'paste'`（自动恢复原剪贴板）。"
            "设 `screenshot_after=True` 可带回自适应 <=9.2KB 内联图，无需再调 `read_file`。"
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
        steps: list[dict[str, Any]] | str,
        expect_window: str | list[str] | None = None,
        stop_on_error: bool | str = True,
        screenshot_after: bool | str = False,
        region: list[int] | str | None = None,
        display: list[int] | str | None = None,
        save_path: str | None = None,
        image_format: str = "jpeg",
        jpeg_quality: int = 75,
        max_width: int | None = None,
        inline_max_bytes: int = _DEFAULT_INLINE_MAX_BYTES,
        ctx: Context = None,
    ):
        parsed_steps = _parse_steps(steps)
        stop_flag = _as_bool(stop_on_error, "stop_on_error")
        want_shot = _as_bool(screenshot_after, "screenshot_after")
        parsed_region = _as_region(region) if region is not None else None
        parsed_display = _as_int_list(display, "display") if display is not None else None

        desktop = get_desktop()
        owner = get_controller()

        started = time.perf_counter()
        done_summaries: list[str] = []
        aborted_reason: str | None = None

        # 清理历史 Esc 低位状态；如当前正按住 Esc 则直接退出控制
        if escape_guard.reset():
            return "[ESC_ABORT] 检测到你正按住 Esc，已中止本次屏幕控制 (0/0 步)。"

        for idx, step in enumerate(parsed_steps, start=1):
            try:
                escape_guard.check()
            except EscapeAbortedError as exc:
                aborted_reason = str(exc)
                break
            owner.checkpoint_current()
            if step["op"] != "switch":
                err = _check_expect_window(expect_window, idx)
                if err:
                    aborted_reason = err
                    break
            try:
                summary = _run_step(desktop, owner, step)
                done_summaries.append(f"{idx}. {summary}")
            except EscapeAbortedError as exc:
                done_summaries.append(f"{idx}. ABORTED(esc)")
                aborted_reason = str(exc)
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
        header = (
            f"Batch 中止 ({len(done_summaries)}/{len(parsed_steps)} 步, 耗时 {elapsed:.2f}s): {aborted_reason}"
            if aborted_reason
            else f"Batch 完成 ({len(done_summaries)}/{len(parsed_steps)} 步, 耗时 {elapsed:.2f}s)"
        )
        detail = "\n".join(done_summaries)
        report = f"{header}\n{detail}" if detail else header

        if not want_shot and not save_path:
            return report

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
                region=parsed_region,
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
