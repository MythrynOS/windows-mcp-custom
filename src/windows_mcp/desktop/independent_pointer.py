"""Cooperative mouse operations target visible UIA elements, never the user's cursor."""

import win32gui

from windows_mcp import uia
from windows_mcp.desktop import activity
from windows_mcp.desktop.text_finder import escape_guard
from windows_mcp.desktop.window_access import input_warning


class PointerStop(RuntimeError):
    """Stop the current batch even when stop_on_error is false."""


def _cooperating(owner):
    return getattr(owner, "cooperative", False) is True and owner.enabled


def _check_selection(owner):
    if not _cooperating(owner):
        return
    if owner._mouse_down or any(vk in owner._pressed for vk in (
        0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5
    )):
        raise PointerStop("[RECHECK_TARGET] 用户仍按着鼠标或修饰键，请稍候再定位。")
    if owner.interaction_epoch != owner.checked_epoch:
        raise PointerStop("[RECHECK_TARGET] 界面可能已变化，请重新确认目标控件、选区和插入点。")


def unsupported():
    raise PointerStop("[VIRTUAL_UNSUPPORTED] 未派发鼠标输入。请查看控件，改用键盘或原生控件操作。")


def foreground():
    hwnd = win32gui.GetForegroundWindow()
    return win32gui.GetAncestor(hwnd, 2) if hwnd else 0


def guard(owner, hwnd, x, y):
    escape_guard.check()
    owner.checkpoint_current()
    _check_selection(owner)
    target = win32gui.WindowFromPoint((x, y))
    if (not hwnd or foreground() != hwnd or not target or win32gui.GetAncestor(target, 2) != hwnd
            or not win32gui.IsWindowEnabled(target) or not win32gui.IsWindowEnabled(hwnd)):
        raise PointerStop("[FOCUS_CHANGED] 目标被遮挡、禁用或已失焦。")


def checked_window():
    hwnd = foreground()
    if not hwnd:
        raise PointerStop("[FOCUS_CHANGED] 无前台窗口。")
    warning = input_warning(hwnd)
    if warning:
        raise PointerStop(warning)
    return hwnd


def element(owner, hwnd, x, y):
    guard(owner, hwnd, x, y)
    ctrl = uia.ControlFromPoint(x, y)
    if ctrl is None or not ctrl.IsEnabled or ctrl.IsOffscreen:
        unsupported()
    return ctrl


def dispatch(owner, hwnd, x, y, ctrl, action, *, pulse=True):
    # Hit-testing again matters even when a popup shares the original HWND.
    current = element(owner, hwnd, x, y)
    if not uia.ControlsAreSame(ctrl, current):
        raise PointerStop("[RECHECK_TARGET] 目标控件已改变。")
    guard(owner, hwnd, x, y)
    activity.update(hit={"x": x, "y": y, "pulse": pulse})
    try:
        ok = action()
    except Exception as exc:
        raise PointerStop("[ACTION_UNCERTAIN] 已尝试操作，请先核对界面，禁止重放。") from exc
    if not ok:
        raise PointerStop("[ACTION_UNCERTAIN] 控件未确认，先核对结果，禁止重放。")
    owner.record_step_current()


def click(owner, x, y, hwnd):
    ctrl = element(owner, hwnd, x, y)
    for getter, method in (("GetInvokePattern", "Invoke"), ("GetSelectionItemPattern", "Select"),
                           ("GetTogglePattern", "Toggle"), ("GetExpandCollapsePattern", "Expand")):
        pattern = getattr(ctrl, getter, lambda: None)()
        if pattern is None:
            continue
        if method == "Expand":
            if pattern.ExpandCollapseState not in (0, 1):
                continue
            if pattern.ExpandCollapseState == 1:
                method = "Collapse"
        action = getattr(pattern, method)
        dispatch(owner, hwnd, x, y, ctrl, lambda: action(waitTime=0))
        return method
    if getattr(ctrl, "ControlType", None) == uia.ControlType.EditControl:
        dispatch(owner, hwnd, x, y, ctrl, ctrl.SetFocus)
        return "SetFocus"
    unsupported()


def focus_field(desktop, owner, hwnd, x, y):
    ctrl = element(owner, hwnd, x, y)
    if not desktop._is_text_field(ctrl):
        unsupported()
    dispatch(owner, hwnd, x, y, ctrl, ctrl.SetFocus)
    focused = desktop._focused_element_at(x, y)
    if focused is None or not uia.ControlsAreSame(focused, ctrl):
        raise PointerStop("[RECHECK_TARGET] 无法核实输入焦点，未输入。")
    guard(owner, hwnd, x, y)


def point(owner, x, y):
    owner.checkpoint_current()
    activity.update(hit={"x": x, "y": y, "pulse": False})
    owner.record_step_current()


def scroll(owner, hwnd, loc, axis, direction, count):
    if not loc:
        focused = uia.GetFocusedControl()
        if not focused or focused.IsOffscreen:
            unsupported()
        rect = focused.BoundingRectangle
        loc = ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
    x, y = loc
    hit = element(owner, hwnd, x, y)
    if (axis, direction) not in {("vertical", "up"), ("vertical", "down"),
                                           ("horizontal", "left"), ("horizontal", "right")}:
        unsupported()
    node = hit
    for _ in range(12):
        if not node or (node.ControlType == uia.ControlType.WindowControl and node.NativeWindowHandle != hwnd):
            break
        pattern = getattr(node, "GetScrollPattern", lambda: None)()
        horizontal = axis == "horizontal"
        if pattern and (pattern.HorizontallyScrollable if horizontal else pattern.VerticallyScrollable):
            amount = uia.ScrollAmount.SmallDecrement if direction in ("left", "up") else uia.ScrollAmount.SmallIncrement
            other = uia.ScrollAmount.NoAmount
            args = (amount, other) if horizontal else (other, amount)
            for _ in range(count):
                # Scrolling changes the child under the point. Keep the original scroll container.
                guard(owner, hwnd, x, y)
                if node.IsOffscreen or not node.IsEnabled:
                    raise PointerStop("[RECHECK_TARGET] 滚动容器已变化。")
                activity.update(hit={"x": x, "y": y, "pulse": False})
                try:
                    ok = pattern.Scroll(*args, waitTime=0)
                except Exception as exc:
                    raise PointerStop("[ACTION_UNCERTAIN] 请核对已滚动位置。") from exc
                if not ok:
                    raise PointerStop("[ACTION_UNCERTAIN] 请核对已滚动位置。")
                owner.record_step_current()
            return
        if node.NativeWindowHandle == hwnd:
            break
        node = node.GetParentControl()
    unsupported()
