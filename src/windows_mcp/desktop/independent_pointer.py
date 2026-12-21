"""Cooperative mouse operations target visible UIA elements, never the user's cursor."""

import time

import win32gui
import win32con
import win32process

from windows_mcp.uia.enums import PatternId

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


def dispatch(owner, hwnd, x, y, ctrl, action, *, pulse=True, parent=None):
    # Hit-testing again matters even when a popup shares the original HWND.
    current = element(owner, hwnd, x, y)
    if parent is not None:
        live = current.GetParentControl()
        if not live or not live.IsEnabled or live.IsOffscreen or not uia.ControlsAreSame(parent, live):
            raise PointerStop("[RECHECK_TARGET] 父控件已改变。")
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


def _try_node(owner, hwnd, x, y, hit, ctrl, *, parent=False):
    for getter, method in (("GetInvokePattern", "Invoke"), ("GetSelectionItemPattern", "Select"),
                           ("GetTogglePattern", "Toggle"), ("GetExpandCollapsePattern", "Expand")):
        try:
            get = getattr(ctrl, getter, None)
            # Custom controls sometimes expose patterns without typed wrappers.
            pattern = (get() if get else ctrl.GetPattern(getattr(PatternId, getter[3:])))
            if pattern is None:
                continue
            if method == "Expand":
                state = pattern.ExpandCollapseState
                if state not in (0, 1):
                    continue
                method = "Collapse" if state == 1 else "Expand"
            action = getattr(pattern, method)
        except Exception:
            continue  # capability discovery only
        dispatch(owner, hwnd, x, y, hit, lambda: action(waitTime=0), parent=ctrl if parent else None)
        return method
    if not parent and getattr(ctrl, "ControlType", None) == uia.ControlType.EditControl:
        dispatch(owner, hwnd, x, y, hit, ctrl.SetFocus)
        return "SetFocus"
    try:
        legacy = ctrl.GetLegacyIAccessiblePattern()
        # Only actionable MSAA roles: menu item, link, list item, tab, button,
        # check box, radio button. Avoid document, window and edit defaults.
        if (not legacy or legacy.Role not in {12, 30, 34, 37, 43, 44, 45}
                or not (legacy.DefaultAction or "").strip()):
            return None
    except Exception:
        return None
    dispatch(owner, hwnd, x, y, hit, lambda: legacy.DoDefaultAction(waitTime=0),
             parent=ctrl if parent else None)
    return "LegacyDefault"


def _button_at(hwnd, x, y):
    try:
        child = win32gui.WindowFromPoint((x, y))
        if (child and win32gui.IsChild(hwnd, child)
                and win32gui.GetClassName(child).lower() == "button"
                and win32gui.GetWindowLong(child, win32con.GWL_STYLE) & 15 in (0, 1)
                and win32gui.IsWindowEnabled(child) and win32gui.IsWindowVisible(child)
                and win32process.GetWindowThreadProcessId(hwnd) == win32process.GetWindowThreadProcessId(child)):
            return child
    except Exception:
        pass
    return None


def _native_button(owner, hwnd, x, y):
    child = _button_at(hwnd, x, y)
    if not child:
        unsupported()
    guard(owner, hwnd, x, y)
    if _button_at(hwnd, x, y) != child:
        raise PointerStop("[RECHECK_TARGET] 原生按钮已变。")
    activity.update(hit={"x": x, "y": y, "pulse": True})
    try:
        # BM_CLICK has no success value. Do not retry a timed out dispatch.
        result = win32gui.SendMessageTimeout(child, win32con.BM_CLICK, 0, 0, 0x22, 400)
        if not result or not result[0]:
            raise RuntimeError("no acknowledgement")
    except Exception as exc:
        raise PointerStop("[ACTION_UNCERTAIN] 原生按钮可能已触发，核对结果，禁止重放。") from exc
    owner.record_step_current()
    return "BM_CLICK:sent"


def _selected(ctrl, pattern):
    if pattern.IsSelected:
        return True
    # Some providers expose selection only on the container. Focus alone is
    # insufficient: compare the actual selected UIA element identities.
    try:
        group = ctrl.GetParentControl().GetPattern(PatternId.SelectionPattern)
        return bool(group and any(uia.ControlsAreSame(ctrl, c) for c in group.GetSelection()))
    except Exception:
        return False


def _local_target(owner, hwnd, role, name, wait, timeout, predicate=None):
    """Poll exact UIA matches only. Never retry input, adopt another HWND or pick a duplicate."""
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError

    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    condition = uia.CreatePropertyCondition(uia.PropertyId.NameProperty, name)
    deadline = time.monotonic() + timeout
    for delay in (0, .015, .035, .07, .12, .18, .25, .3, .4, .5, .6):
        wait(min(delay, max(0, deadline-time.monotonic())))
        owner.checkpoint_current()
        _check_selection(owner)
        if foreground() != hwnd or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            raise PointerStop("[FOCUS_CHANGED] 绑定窗口已变化。")
        try:
            root = uia.ControlFromHandle(hwnd)
            matches = [c for c in root.FindAll(uia.TreeScope.TreeScope_Descendants, condition)
                       if c.ControlTypeName == role+"Control" and c.Name == name and not c.IsOffscreen]
            if len(matches) > 1:
                raise PointerStop(f"[ITEM_UNRESOLVED] 存在多个同名 {role}，未选择。")
            if matches:
                ctrl = matches[0]
                if ctrl.ProcessId != pid:
                    raise PointerStop("[RECHECK_TARGET] 控件不属于指定进程。")
                if ctrl.IsEnabled and (predicate is None or predicate(ctrl)):
                    owner.checkpoint_current()
                    _check_selection(owner)
                    if foreground() != hwnd:
                        raise PointerStop("[FOCUS_CHANGED] 查询期间目标失焦。")
                    return root, condition, ctrl
        except (PointerStop, ControlBlocked, EscapeAbortedError):
            raise
        except Exception:
            pass  # A read-only query can race a UIA subtree replacement.
        if time.monotonic() >= deadline:
            break
    raise PointerStop(f"[ITEM_UNRESOLVED] 未确认指定 {role} 的可用状态。")


def field_action(owner, hwnd, step, wait):
    """One optional ValuePattern write. Verify locally, including after provider errors."""
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError
    write = step["op"] == "fill"
    role, name = step.get("role", "Edit"), step["text"]
    timeout = min(2.0, float(step.get("timeout", 1.2)))
    value = step.get("value")
    sent = False
    identity = None

    def pattern(ctrl):
        if ctrl.IsPassword:
            raise PointerStop("[FIELD_PROTECTED] 禁止读取或写入密码框。")
        vp = ctrl.GetPattern(PatternId.ValuePattern)
        if vp is None:
            raise PointerStop("[ITEM_UNRESOLVED] 无法原生核对输入框。")
        return vp

    def satisfied(ctrl):
        if identity is not None and not uia.ControlsAreSame(identity, ctrl):
            raise PointerStop("[ACTION_UNCERTAIN] 输入框已替换，禁止自动重放。")
        if value is not None:
            return pattern(ctrl).Value == value
        if step.get("selected"):
            return _selected(ctrl, ctrl.GetPattern(PatternId.SelectionItemPattern))
        return True

    def locate(test):
        return _local_target(owner, hwnd, role, name, wait, timeout, test)[2]

    try:
        if not write:
            locate(satisfied)
            return "verify(ok)"
        identity = locate(None)
        vp = pattern(identity)
        if vp.Value == value:
            wait(.035)
            locate(satisfied)
            return "fill(unchanged,verified)"
        if vp.IsReadOnly:
            raise PointerStop("[FIELD_READONLY] 输入框只读。")
        l,t,r,b = _box(identity)
        x,y = (l+r)//2, (t+b)//2
        if (l>=r or t>=b or not uia.ControlsAreSame(element(owner, hwnd, x, y), identity)
                or identity.Name != name or identity.IsPassword or _box(identity) != (l,t,r,b)):
            raise PointerStop("[RECHECK_TARGET] 输入框已变化或被遮挡。")
        guard(owner, hwnd, x, y)
        activity.update(hit={"x":x, "y":y, "pulse":True})
        sent = True
        try:
            vp.SetValue(value, waitTime=0)
        except (ControlBlocked, EscapeAbortedError, PointerStop):
            raise
        except Exception:
            pass  # Some providers return failure after applying the edit.
        owner.record_step_current()
        locate(satisfied)
        wait(.035)
        locate(satisfied)
        return "fill(verified)"
    except (ControlBlocked, EscapeAbortedError):
        raise
    except Exception as exc:
        if sent:
            raise PointerStop("[ACTION_UNCERTAIN] 已尝试填写，未通过两次读回，禁止重复写入。") from exc
        if isinstance(exc, PointerStop):
            raise
        raise PointerStop("[ITEM_UNRESOLVED] 无法验证控件。") from exc


def activate(owner, hwnd, role, name, wait):
    """Fresh, exact UIA lookup between dialog steps. No stale index, OCR or click fallback."""
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError
    if role not in ("Button", "TabItem", "ListItem", "RadioButton") or not name:
        raise PointerStop("[ITEM_UNRESOLVED] 需要完整控件名称和类型。")
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    try:
        root, condition, ctrl = _local_target(owner, hwnd, role, name, wait, .8)
        left, top, right, bottom = bounds = _box(ctrl)
        if not ctrl.IsEnabled or ctrl.ProcessId != pid or left >= right or top >= bottom:
            raise PointerStop("[RECHECK_TARGET] 控件已不可用。")
        x, y = (left+right)//2, (top+bottom)//2
        hit = element(owner, hwnd, x, y)
        parent = None
        if not uia.ControlsAreSame(ctrl, hit):
            if (hit.ControlTypeName not in ("TextControl", "ImageControl")
                    or not uia.ControlsAreSame(ctrl, hit.GetParentControl())):
                raise PointerStop("[RECHECK_TARGET] 目标中心被遮挡。")
            parent = ctrl
        pattern = ctrl.GetPattern(PatternId.InvokePattern if role=="Button" else PatternId.SelectionItemPattern)
        if not pattern:
            raise PointerStop("[ITEM_UNRESOLVED] 控件不支持指定操作。")
        if ctrl.Name != name or _box(ctrl) != bounds or not ctrl.IsEnabled:
            raise PointerStop("[RECHECK_TARGET] 控件已变化。")
        if role != "Button" and _selected(ctrl, pattern):
            return "already_selected"
    except (PointerStop, ControlBlocked, EscapeAbortedError):
        raise
    except Exception as exc:
        raise PointerStop("[ITEM_UNRESOLVED] 无法核对当前控件。") from exc
    if role == "Button":
        dispatch(owner, hwnd, x, y, hit, lambda: pattern.Invoke(waitTime=0), parent=parent)
        return "invoked"
    try:
        dispatch(owner, hwnd, x, y, hit, lambda: pattern.Select(waitTime=0), parent=parent)
    except PointerStop as exc:
        if not str(exc).startswith("[ACTION_UNCERTAIN]"):
            raise
        # Confirm an ambiguous selection by reading only, never by dispatching twice.
        owner.record_step_current()
    for delay in (0.015, 0.04, 0.10, 0.18, 0.25):
        wait(delay)
        guard(owner, hwnd, x, y)
        try:
            if (_selected(ctrl, pattern) and ctrl.Name == name and not ctrl.IsOffscreen
                    and _box(ctrl) == bounds and ctrl.IsEnabled):
                return "selected"
        except Exception:
            pass
        # Selecting can recreate a list. Re-query the same role, label and
        # bounds for confirmation only, without sending another action.
        try:
            current = [c for c in root.FindAll(uia.TreeScope.TreeScope_Descendants, condition)
                       if c.ControlTypeName == role+"Control" and c.Name == name and not c.IsOffscreen]
            if (len(current) == 1 and current[0].ProcessId == pid and _box(current[0]) == bounds
                    and _selected(current[0], current[0].GetPattern(PatternId.SelectionItemPattern))):
                return "selected"
        except Exception:
            pass
    raise PointerStop("[ACTION_UNCERTAIN] 已派发选中操作但未确认，禁止重放。")


def invoke_named_button(owner, hwnd, hit):
    """Prefer the actual UIA button over a coordinate that may hit its container."""
    ctrl = hit.get("ctrl")
    if (ctrl is None or hit.get("control_type") != "Button" or not hit.get("exact")
            or hit.get("total_hits") != 1 or hit.get("source") != "uia"):
        return False
    x, y = hit["x"], hit["y"]
    guard(owner, hwnd, x, y)
    try:
        pattern = ctrl.GetPattern(PatternId.InvokePattern)
        if not pattern:
            return False
        rect = ctrl.BoundingRectangle
        if (ctrl.ProcessId != win32process.GetWindowThreadProcessId(hwnd)[1]
                or not ctrl.IsEnabled or ctrl.IsOffscreen or ctrl.ControlTypeName != "ButtonControl"
                or ctrl.Name.strip() != hit["text"]
                or [rect.left, rect.top, rect.right, rect.bottom] != hit["rect"]):
            raise PointerStop("[RECHECK_TARGET] 按钮状态或位置已变化，未派发。")
    except PointerStop:
        raise
    except Exception as exc:
        raise PointerStop("[RECHECK_TARGET] 无法核实按钮，未派发。") from exc
    guard(owner, hwnd, x, y)
    activity.update(hit={"x": x, "y": y, "pulse": True})
    try:
        ok = pattern.Invoke(waitTime=0)
    except Exception as exc:
        raise PointerStop("[ACTION_UNCERTAIN] 按钮操作结果未知，禁止重放。") from exc
    if not ok:
        raise PointerStop("[ACTION_UNCERTAIN] 按钮未确认，禁止重放。")
    owner.record_step_current()
    return True


def click(owner, x, y, hwnd):
    guard(owner, hwnd, x, y)
    try:
        ctrl = uia.ControlFromPoint(x, y)
    except Exception:
        ctrl = None
    if ctrl is None:
        return _native_button(owner, hwnd, x, y)
    if not ctrl.IsEnabled or ctrl.IsOffscreen:
        unsupported()
    used = _try_node(owner, hwnd, x, y, ctrl, ctrl)
    if used:
        return used
    # A label or icon may cover its button. Never explore arbitrary ancestors.
    if getattr(ctrl, "ControlTypeName", "") in ("TextControl", "ImageControl"):
        parent = ctrl.GetParentControl()
        if (parent and parent.ControlTypeName in {"ButtonControl", "MenuItemControl", "TabItemControl",
                                                   "CheckBoxControl", "RadioButtonControl", "HyperlinkControl"}
                and parent.IsEnabled and not parent.IsOffscreen and parent.ProcessId == ctrl.ProcessId
                and parent.ProcessId == win32process.GetWindowThreadProcessId(hwnd)[1]):
            rect = parent.BoundingRectangle
            if rect.left <= x < rect.right and rect.top <= y < rect.bottom:
                used = _try_node(owner, hwnd, x, y, ctrl, parent, parent=True)
                if used:
                    return "Parent." + used
    return _native_button(owner, hwnd, x, y)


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


def _box(node):
    r = node.BoundingRectangle
    return (int(r.left), int(r.top), int(r.right), int(r.bottom))


def _graphics(owner, hwnd, x, y):
    """Spatial UIA search: ElementFromPoint may report a cell beneath a drawing."""
    guard(owner, hwnd, x, y)
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    stack = [(uia.ControlFromHandle(hwnd), 0)]
    result = {}
    budget = 320
    while stack:
        node, depth = stack.pop()
        if not node or node.ProcessId != pid:
            continue
        if depth:
            left, top, right, bottom = _box(node)
            if not (left <= x < right and top <= y < bottom) or node.IsOffscreen:
                continue
            kind = node.ControlTypeName
            if kind in ("DataGridControl", "TableControl", "DataItemControl", "EditControl",
                        "ButtonControl", "TextControl"):
                continue
            if kind in ("ImageControl", "GroupControl", "CustomControl") and node.IsEnabled:
                rid = node.GetRuntimeId()
                if rid and not getattr(node, 'NativeWindowHandle', 0):
                    token = ".".join(map(str, (hwnd, pid, *rid, left, top, right, bottom)))
                    result[token] = node
                    if kind == "ImageControl":
                        continue
        if depth >= 14:
            continue
        child = node.GetFirstChildControl()
        while child:
            budget -= 1
            if budget < 0:
                raise PointerStop("[OBJECT_UNAVAILABLE] 控件过多，无法确认图形目标。")
            if budget % 16 == 0:
                guard(owner, hwnd, x, y)
            stack.append((child, depth + 1))
            child = child.GetNextSiblingControl()
    guard(owner, hwnd, x, y)
    return result


def _graphic_patterns(node):
    move = node.GetPattern(PatternId.TransformPattern)
    selection = node.GetPattern(PatternId.SelectionItemPattern)
    legacy = None if selection else node.GetPattern(PatternId.LegacyIAccessiblePattern)
    if legacy and legacy.Role not in (40, 20):  # graphic, grouping
        legacy = None
    return move if move and move.CanMove else None, selection, legacy


def graphic(owner, hwnd, point, mode, token, destination, wait, *, shortcut=None, direction=None, count=1, charge=None):
    """Only act on an observed object. No coordinate clicks or clipboard fallback."""
    from windows_mcp.uia.enums import AccessibleSelection
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError
    x, y = point
    try:
        candidates = _graphics(owner, hwnd, x, y)
        if mode == "inspect":
            items = []
            for identity, node in candidates.items():
                move, selection, legacy = _graphic_patterns(node)
                items.append(dict(token=identity, name=(node.Name or "")[:80],
                                  type=node.ControlTypeName, bounds=_box(node),
                                  can_move=bool(move), can_select=bool(selection or legacy)))
            return items
        focused_only = mode == "place" and not token
        if focused_only:
            focused = uia.GetFocusedControl()
            matches = [key for key, obj in candidates.items() if uia.ControlsAreSame(obj, focused)]
            if len(matches) != 1:
                raise PointerStop("[OBJECT_UNAVAILABLE] 需要唯一已聚焦图形，或先 inspect 并给出 token。")
            token = matches[0]
            selected = _graphic_patterns(candidates[token])[1]
            if not selected or not selected.IsSelected:
                raise PointerStop("[OBJECT_UNAVAILABLE] 无法确认选中状态，请先 inspect。")
        node = candidates.get(token)
        if node is None:
            raise PointerStop("[OBJECT_UNAVAILABLE] 未命中已核实对象，未点击底层控件。")
        move, selection, legacy = _graphic_patterns(node)
        bounds = _box(node)
        if mode == "nudge":
            if not selection or shortcut is None or not selection.IsSelected:
                raise PointerStop("[OBJECT_UNAVAILABLE] 请先选中对象并核对焦点。")
        elif mode == "place" or (mode == "move" and move):
            tx, ty = destination
            end = tx + bounds[2] - bounds[0], ty + bounds[3] - bounds[1]
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if not (left <= tx < end[0] <= right and top <= ty < end[1] <= bottom):
                raise PointerStop("[OBJECT_UNAVAILABLE] 移动范围超出绑定窗口。")
            guard(owner, hwnd, tx, ty)
            guard(owner, hwnd, end[0]-1, end[1]-1)
            if mode == "place":
                _check_viewport(node, bounds, (tx, ty, *end))
            if move:
                perform = lambda: move.Move(tx, ty, waitTime=0)
            elif not selection or not shortcut:
                raise PointerStop("[OBJECT_UNAVAILABLE] 无原生移动能力，且无法验证选择。")
        elif mode == "select" and selection:
            perform = lambda: selection.Select(waitTime=0)
        elif mode == "select" and legacy:
            flags = AccessibleSelection.TakeFocus | AccessibleSelection.TakeSelection
            perform = lambda: legacy.Select(flags, waitTime=0)
        else:
            raise PointerStop("[OBJECT_UNAVAILABLE] 不支持原生操作，改用应用的选择窗格或位置属性。")
        live = _graphics(owner, hwnd, x, y).get(token)
        if (not live or not uia.ControlsAreSame(node, live) or _box(live) != bounds
                or not live.IsEnabled or live.IsOffscreen):
            raise PointerStop("[RECHECK_TARGET] 图形对象已变化。")
    except (PointerStop, EscapeAbortedError, ControlBlocked):
        raise
    except Exception as exc:
        raise PointerStop("[OBJECT_UNAVAILABLE] 无法确认图形对象，未派发。") from exc
    if focused_only and (not selection.IsSelected or not uia.ControlsAreSame(node, uia.GetFocusedControl())):
        raise PointerStop("[RECHECK_TARGET] 已选图形失焦，未移动。")
    if mode == "place" and not move:
        try:
            return _place(owner, hwnd, node, bounds, destination, selection, shortcut, wait, charge)
        except (PointerStop, ControlBlocked, EscapeAbortedError):
            raise
        except Exception as exc:
            raise PointerStop("[ACTION_UNCERTAIN] 定位中断，请核对当前位置，禁止重放。") from exc
    if mode == "nudge":
        return _nudge(owner, hwnd, node, bounds, selection, shortcut, direction, count, wait)
    guard(owner, hwnd, x, y)
    activity.update(hit={"x": x, "y": y, "pulse": True})
    try:
        perform()
    except Exception as exc:
        raise PointerStop("[ACTION_UNCERTAIN] 图形操作可能已执行，禁止重放。") from exc
    owner.record_step_current()
    for _ in range(18):
        wait(0.05)
        guard(owner, hwnd, x, y)
        try:
            box = _box(node)
            if mode in ("move", "place"):
                verified = _at_target(box, bounds, destination)
            else:
                verified = selection.IsSelected if selection else bool(legacy.State & 2)
            if verified:
                if mode in ("move", "place"):
                    activity.update(hit={"x": box[0], "y": box[1], "pulse": False})
                    return dict(verified=mode, bounds=box, method="transform")
                return dict(verified=mode, bounds=box)
        except Exception:
            break
    raise PointerStop("[ACTION_UNCERTAIN] 无法核实选中状态或位置，先核对界面，禁止重放。")


def _check_viewport(node, original, target):
    """Reject moves outside a visible containing surface before dispatch."""
    for _ in range(10):
        node = node.GetParentControl()
        if not node:
            break
        left, top, right, bottom = _box(node)
        if (left <= original[0] and top <= original[1] and right >= original[2]
                and bottom >= original[3] and (left, top, right, bottom) != original):
            if not (left <= target[0] and top <= target[1] and target[2] <= right
                    and target[3] <= bottom):
                raise PointerStop(f"[OBJECT_UNAVAILABLE] 目标超出可见区域 {(left, top, right, bottom)}，未移动。")
        if node.NativeWindowHandle:
            break


def _at_target(box, original, target):
    return (all(abs(a-b) <= 2 for a, b in zip(box[:2], target))
            and all(abs((box[i+2]-box[i]) - (original[i+2]-original[i])) <= 1 for i in (0, 1)))


def _place(owner, hwnd, node, original, target, selection, shortcut, wait, charge):
    """Use closed-loop positioning for selected graphics lacking Transform.Move."""
    box = original

    def check():
        guard(owner, hwnd, (box[0]+box[2])//2, (box[1]+box[3])//2)
        if (not node.IsEnabled or node.IsOffscreen or not selection.IsSelected
                or not uia.ControlsAreSame(node, uia.GetFocusedControl()) or _box(node) != box):
            raise PointerStop(f"[RECHECK_TARGET] 图形焦点或位置已改变。最后确认 {box}")

    if not selection.IsSelected:
        guard(owner, hwnd, (box[0]+box[2])//2, (box[1]+box[3])//2)
        selection.Select(waitTime=0)
        owner.record_step_current()
    for _ in range(20):
        if selection.IsSelected and uia.ControlsAreSame(node, uia.GetFocusedControl()):
            break
        wait(0.015)
    corrections = [0, 0]
    for sent in range(121):
        check()
        if _at_target(box, original, target):
            wait(0.045)
            check()
            activity.update(hit={"x": box[0], "y": box[1], "pulse": False})
            return dict(verified="place", bounds=box, count=sent, method="arrows")
        if sent == 120:
            break
        axis = 0 if abs(target[0]-box[0]) > 2 else 1
        delta = target[axis] - box[axis]
        direction = (("left", "right"), ("up", "down"))[axis][delta > 0]
        if charge:
            charge(box)
        guard(owner, hwnd, *target)
        activity.update(hit={"x": box[0], "y": box[1], "pulse": False})
        shortcut(direction)
        owner.record_step_current()
        for delay in (0.004, 0.008, 0.016, 0.032, 0.05, 0.08, 0.12, 0.18):
            wait(delay)
            guard(owner, hwnd, *target)
            new = _box(node)
            if new != box:
                break
        shift = new[axis]-box[axis]
        if (shift * delta <= 0 or abs(shift) > abs(delta)+16
                or new[1-axis] != box[1-axis] or new[3-axis] != box[3-axis]
                or abs(new[axis+2]-box[axis+2]-shift) > 1
                or abs(new[axis+2]-new[axis] - (original[axis+2]-original[axis])) > 1):
            raise PointerStop(f"[ACTION_UNCERTAIN] 位移不符，已发 {sent+1} 次。最新边界 {new}，禁止重放。")
        box = new
        # Some applications accelerate successive presses. Let acceleration decay
        # before a bounded correction. Never repeat an unconfirmed press.
        if abs(shift) > abs(delta)+2:
            corrections[axis] += 1
            if corrections[axis] > 2:
                raise PointerStop(f"[RECHECK_TARGET] 无法精确对齐，当前边界 {box}。")
            wait(0.35)
    raise PointerStop(f"[RECHECK_TARGET] 已达移动上限，当前位置 {box}。")


def _nudge(owner, hwnd, node, box, selection, shortcut, direction, count, wait):
    """One unmodified arrow at a time, checking selection, focus and displacement."""
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError
    dx, dy = {"left": (-1, 0), "right": (1, 0), "up": (0, -1), "down": (0, 1)}[direction]
    for i in range(count):
        x, y = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
        guard(owner, hwnd, x, y)
        try:
            if (not node.IsEnabled or node.IsOffscreen or not selection.IsSelected
                    or not uia.ControlsAreSame(node, uia.GetFocusedControl()) or _box(node) != box):
                raise PointerStop(f"[RECHECK_TARGET] 已移动 {i} 次，对象焦点、选中状态或位置变化。")
            guard(owner, hwnd, x, y)
            activity.update(hit={"x": x, "y": y, "pulse": True})
            shortcut(direction)
            owner.record_step_current()
            for _ in range(12):
                wait(0.05)
                guard(owner, hwnd, x, y)
                new = _box(node)
                if new != box:
                    break
            delta = tuple(b - a for a, b in zip(box, new))
            dist = delta[0] * dx + delta[1] * dy
            if (dist <= 0 or delta != (dx * dist, dy * dist) * 2 or not selection.IsSelected
                    or not uia.ControlsAreSame(node, uia.GetFocusedControl())):
                raise PointerStop(f"[ACTION_UNCERTAIN] 已发 {i+1} 次方向键，位移或焦点不符，停止并核对。")
            box = new
        except (PointerStop, EscapeAbortedError, ControlBlocked):
            raise
        except Exception as exc:
            raise PointerStop(f"[ACTION_UNCERTAIN] 第 {i+1} 次移动结果未知，禁止重放。") from exc
    return dict(verified="nudge", count=count, bounds=box)
