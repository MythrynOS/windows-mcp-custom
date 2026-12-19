"""Batch 工具：单次 MCP 调用按顺序执行多步桌面操作，大幅降低 LLM 往返耗时与 token 消耗。

设计原则（个人私有增强模块，尽量零侵入上游代码）：
- 完全受 windows-mcp 控制权协调层约束：每步执行前调用 checkpoint_current()，
  执行后调用 record_step_current()，支持随时动鼠标打断并显示控制边框。
- 支持 expect_window 前台窗口标题硬校验，失焦立即中止，防止误点其他软件。
- 对 click 使用可配置的 wait_after（默认 0.04s），绕开上游单步 click 默认 0.5s 固定等待。
- 可选 screenshot_after=True 与 region 局部截图，完成后直接带回结果画面，再省一轮往返。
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
from windows_mcp.desktop.utils import as_bool as _as_bool
from windows_mcp.desktop.utils import as_int_list as _as_int_list
from windows_mcp.infrastructure import with_analytics
from windows_mcp.tools._snapshot_helpers import (
    _as_region,
    build_snapshot_response,
    capture_desktop_state,
)

logger = logging.getLogger(__name__)

_MAX_BATCH_STEPS = 100
_DEFAULT_WAIT_AFTER = 0.04
_MAX_WAIT_SECONDS = 10.0


def _parse_steps(value: list[dict[str, Any]] | str) -> list[dict[str, Any]]:
    if isinstance(value, str):
        parsed = json.loads(value)
    else:
        parsed = value
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("steps 必须是非空数组，每项为包含 'op' 字段的对象。")
    if len(parsed) > _MAX_BATCH_STEPS:
        raise ValueError(f"steps 数量不能超过 {_MAX_BATCH_STEPS} 步，当前为 {len(parsed)} 步。")
    for idx, step in enumerate(parsed):
        if not isinstance(step, dict) or not isinstance(step.get("op"), str):
            raise ValueError(f"第 {idx + 1} 步格式无效：必须是包含字符串 'op' 的对象。")
    return parsed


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


def _check_expect_window(expect_window: str | None, step_index: int) -> str | None:
    """如指定 expect_window 且当前前台标题不包含它，返回错误信息。"""
    if not expect_window:
        return None
    actual = _foreground_title()
    if expect_window.lower() not in actual.lower():
        return (
            f"第 {step_index} 步前中止：前台窗口已变为 {actual!r}，"
            f"不包含预期的 {expect_window!r}。"
        )
    return None


def _fast_click(desktop: Any, owner: Any, step: dict[str, Any], wait_after: float) -> str:
    """低延迟点击实现：保留边界校验、波纹提示和控制权检查，但支持自定义 wait_after。"""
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

    # 同样先对齐真实移动事件，防止部分应用在高速连点时未更新悬停目标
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


def _run_step(desktop: Any, owner: Any, step: dict[str, Any]) -> str:
    op = step["op"].strip().lower()
    wait_after = _parse_wait(step.get("wait_after"), _DEFAULT_WAIT_AFTER)

    if op == "click":
        return _fast_click(desktop, owner, step, wait_after)

    if op == "drag":
        end_loc = _parse_point(step.get("loc"), "loc")
        from_raw = step.get("from_loc")
        from_loc = _parse_point(from_raw, "from_loc") if from_raw is not None else None
        duration = step.get("duration", 0.08)
        desktop.drag(loc=list(end_loc), from_loc=list(from_loc) if from_loc else None, duration=duration)
        if wait_after > 0:
            time.sleep(wait_after)
        return f"drag({from_loc}->{end_loc})"

    if op == "move":
        loc = _parse_point(step.get("loc"), "loc")
        owner.checkpoint_current()
        desktop._validate_screen_point(*loc)
        uia.SetCursorPos(*loc)
        uia.AbsoluteMouseEvent(0, *loc)
        owner.record_step_current()
        if wait_after > 0:
            time.sleep(wait_after)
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
            time.sleep(wait_after)
        return f"type({loc},len={len(text)})"

    if op == "shortcut":
        shortcut = str(step.get("shortcut", "")).strip()
        if not shortcut:
            raise ValueError("shortcut 操作缺少 'shortcut' 字段。")
        desktop.shortcut(shortcut)
        if wait_after > 0:
            time.sleep(wait_after)
        return f"shortcut({shortcut})"

    if op == "scroll":
        loc_raw = step.get("loc")
        loc = _parse_point(loc_raw, "loc") if loc_raw is not None else None
        scroll_type = str(step.get("type", "vertical"))
        direction = str(step.get("direction", "down"))
        wheel_times = int(step.get("wheel_times", 3))
        desktop.scroll(loc=loc, type=scroll_type, direction=direction, wheel_times=wheel_times)
        if wait_after > 0:
            time.sleep(wait_after)
        return f"scroll({scroll_type},{direction}x{wheel_times})"

    if op == "wait":
        duration = _parse_wait(step.get("duration"), 0.2)
        owner.checkpoint_current()
        time.sleep(duration)
        owner.record_step_current()
        return f"wait({duration:.2f}s)"

    if op == "switch":
        name = str(step.get("name", "")).strip()
        if not name:
            raise ValueError("switch 操作缺少 'name' 字段。")
        owner.checkpoint_current()
        desktop.app(mode="switch", name=name)
        # 轮询确认目标窗口已进入前台（最多 0.5s），一旦切换完成立刻继续，既稳又快
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            if name.lower() in _foreground_title().lower():
                break
            time.sleep(0.02)
        owner.record_step_current()
        if wait_after > 0:
            time.sleep(wait_after)
        return f"switch({name})"

    raise ValueError(
        f"不支持的操作类型 op={op!r}，可选: click/drag/move/type/shortcut/scroll/wait/switch。"
    )


def _encode_image_bytes(
    png_bytes: bytes,
    *,
    image_format: str = "jpeg",
    jpeg_quality: int = 82,
    max_width: int | None = None,
) -> tuple[bytes, str, float, tuple[int, int]]:
    """将截图压缩为紧凑 JPEG（或 PNG），可选按 max_width 等比缩放并返回换算系数。"""
    fmt = (image_format or "jpeg").strip().lower()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in ("jpeg", "png"):
        raise ValueError(f"image_format 仅支持 'jpeg' 或 'png'，收到 {image_format!r}")

    with PILImage.open(io.BytesIO(png_bytes)) as img:
        orig_w, orig_h = img.size
        scale = 1.0
        if max_width is not None and max_width > 0 and orig_w > max_width:
            scale = max_width / orig_w
            new_h = max(1, round(orig_h * scale))
            img = img.resize((max_width, new_h), PILImage.Resampling.LANCZOS)
        out_size = img.size
        if fmt == "png" and scale == 1.0:
            return png_bytes, "png", 1.0, out_size
        buf = io.BytesIO()
        if fmt == "jpeg":
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        else:
            img.save(buf, format="PNG")
        return buf.getvalue(), fmt, round(1.0 / scale, 6) if scale < 1.0 else 1.0, out_size


def register(mcp, *, get_desktop, get_analytics):
    @mcp.tool(
        name="Batch",
        description=(
            "在一次 MCP 调用中按顺序执行多步桌面操作（click/drag/move/type/shortcut/scroll/wait/switch），"
            "用来显著减少多步任务（如画图、填表、连续菜单点击）的 LLM 往返耗时与 token 消耗。"
            "强烈建议传入 expect_window（目标窗口标题子串），失焦立即中止以防误点其他软件。"
            "可设 screenshot_after=True 并配合 region=[l,t,r,b] 在执行结束后直接返回结果截图（默认 JPEG 压缩省流量和 token，可改 png），再省一轮往返。"
            "不传 max_width 时保持 1:1 屏幕坐标；如传 max_width，响应文本会给出像素换算系数。"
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
        expect_window: str | None = None,
        stop_on_error: bool | str = True,
        screenshot_after: bool | str = False,
        region: list[int] | str | None = None,
        display: list[int] | str | None = None,
        save_path: str | None = None,
        image_format: str = "jpeg",
        jpeg_quality: int = 82,
        max_width: int | None = None,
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

        for idx, step in enumerate(parsed_steps, start=1):
            owner.checkpoint_current()
            op = step["op"].strip().lower()
            # switch 操作本身用于切换目标窗口，因此在 switch 之前不校验 expect_window
            if op != "switch":
                err = _check_expect_window(expect_window, idx)
                if err:
                    aborted_reason = err
                    break
            try:
                summary = _run_step(desktop, owner, step)
                done_summaries.append(f"{idx}. {summary}")
            except ControlBlocked:
                raise
            except Exception as exc:
                msg = f"第 {idx} 步 ({op}) 失败: {exc}"
                done_summaries.append(f"{idx}. FAILED({op}): {exc}")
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

        # 仅在未失焦或明确保存时截图；若因失焦中止也带上当前图便于排查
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
            if save_path:
                saved_path = save_screenshot(capture_result["screenshot_bytes"], save_path)
            raw_png = capture_result["screenshot_bytes"]
            # 返回给模型的图默认转紧凑 JPEG，明显减少传输耗时和视觉 token；save_path 仍保留无损 PNG
            encoded_bytes, out_fmt, coord_factor, out_size = _encode_image_bytes(
                raw_png,
                image_format=image_format,
                jpeg_quality=max(30, min(95, int(jpeg_quality))),
                max_width=max_width,
            )
            capture_result["screenshot_bytes"] = None
            resp = build_snapshot_response(
                capture_result,
                include_ui_details=False,
                saved_path=saved_path,
                ui_detail_note="UI Tree: Skipped for fast Batch result screenshot.",
            )
            extra = (
                f"\nImage: {out_fmt.upper()} {out_size[0]}x{out_size[1]} "
                f"({len(encoded_bytes) // 1024} KB vs PNG {len(raw_png) // 1024} KB)"
            )
            if coord_factor != 1.0:
                extra += f"\nBatch Image Scale: 乘以 {coord_factor} 再加 Origin 得到屏幕坐标"
            return [report + extra, *resp, Image(data=encoded_bytes, format=out_fmt)]
        except Exception as exc:
            logger.warning("Batch 后置截图失败", exc_info=True)
            return f"{report}\n后置截图失败: {exc}"
