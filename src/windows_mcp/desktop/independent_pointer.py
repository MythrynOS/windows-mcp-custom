"""Cooperative mouse operations target visible UIA elements, never the user's cursor."""

import time
from contextvars import ContextVar
from contextlib import contextmanager

from windows_mcp.desktop.window_scope import popup_hit, menu_of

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
    # 仅在用户正按着鼠标键或修饰键时暂停（不抢控制权）；已松手静止后不再神经质拦截
    if owner._mouse_down or any(vk in owner._pressed for vk in (
        0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5
    )):
        raise PointerStop("[RECHECK_TARGET] 用户仍按着鼠标或修饰键，请稍候再定位。")


def unsupported():
    raise PointerStop("[VIRTUAL_UNSUPPORTED] 未派发鼠标输入。请查看控件，改用键盘或原生控件操作。")


def foreground():
    hwnd = win32gui.GetForegroundWindow()
    return win32gui.GetAncestor(hwnd, 2) if hwnd else 0


_hit_scope = ContextVar("virtual_popup_scope", default=None)


@contextmanager
def popup_scope(root, active, x, y):
    hit = popup_hit(root, active, x, y)
    if not hit or not menu_of(root, active):
        raise PointerStop("[FOCUS_CHANGED] 坐标未命中活动菜单或其子层，未点击。")
    surface, _ = hit
    if surface != active and not menu_of(active, surface):
        raise PointerStop("[FOCUS_CHANGED] 子层不是已确认的菜单，未点击。")
    token = _hit_scope.set((root, active, x, y, hit))
    try:
        yield
    finally:
        _hit_scope.reset(token)


def guard(owner, hwnd, x, y):
    escape_guard.check()
    owner.checkpoint_current()
    _check_selection(owner)
    fg = foreground()
    target = win32gui.WindowFromPoint((x, y))
    if not hwnd or not fg or not target:
        raise PointerStop("[FOCUS_CHANGED] 目标窗口不在前台。")
    target_root = win32gui.GetAncestor(target, 2) or target
    expected_pid = _hwnd_pid(hwnd)
    same_fg = (fg == hwnd) or (expected_pid and _hwnd_pid(fg) == expected_pid)
    same_target = (target_root == hwnd) or (expected_pid and _hwnd_pid(target_root) == expected_pid)
    if (not same_fg or not same_target
            or not win32gui.IsWindowEnabled(target) or not win32gui.IsWindowEnabled(fg)):
        raise PointerStop("[FOCUS_CHANGED] 目标被其他窗口遮挡、禁用或已失焦。")
    if target != target_root and _hwnd_pid(target) != _hwnd_pid(target_root):
        check_child_access(target)
    warning = input_warning(fg) or input_warning(target_root)
    if warning:
        raise PointerStop(warning)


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


def _is_same_or_descendant(ancestor, node, max_hops: int = 4) -> bool:
    """判断 node 是否为 ancestor 本身或其同进程有限层级的子孙控件。"""
    if ancestor is None or node is None:
        return False
    try:
        if uia.ControlsAreSame(ancestor, node):
            return True
    except Exception:
        return False
    anc_pid = getattr(ancestor, "ProcessId", None)
    cur = node
    for _ in range(max_hops):
        try:
            parent = cur.GetParentControl()
        except Exception:
            return False
        if not parent:
            return False
        if anc_pid is not None and getattr(parent, "ProcessId", anc_pid) != anc_pid:
            return False
        try:
            if uia.ControlsAreSame(ancestor, parent):
                return True
        except Exception:
            return False
        cur = parent
    return False


def _hwnd_pid(hwnd: int) -> int:
    try:
        return int(win32process.GetWindowThreadProcessId(hwnd)[1])
    except Exception:
        return 0


def _window_client_center(hwnd: int) -> tuple[int, int] | None:
    """返回绑定窗口客户区的屏幕中心坐标，用于无 loc 滚动探测。"""
    if not hwnd:
        return None
    try:
        cl, ct, cr, cb = win32gui.GetClientRect(hwnd)
        if cr > cl and cb > ct:
            sx, sy = win32gui.ClientToScreen(hwnd, ((cl + cr) // 2, (ct + cb) // 2))
            return (int(sx), int(sy))
    except Exception:
        pass
    try:
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        if r > l and b > t:
            return ((l + r) // 2, (t + b) // 2)
    except Exception:
        pass
    return None


def _sleep_guard(seconds: float) -> None:
    if seconds <= 0:
        return
    deadline = time.monotonic() + seconds
    while True:
        escape_guard.check()
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(0.02, rem))


def _is_xaml_island_bleedthrough(target, hit, pid: int) -> bool:
    """识别 WinUI3 / XAML Island 浮层控件被 ControlFromPoint 穿透至同进程底层大画布的场景。

    仅在同时满足以下严格条件时放行：
    1. hit 与 target 同进程（且此前 guard() 已证实坐标归属前台根窗口，无外部弹窗遮挡）；
    2. hit 为底层容器/文档画布类控件（绝非按钮/菜单项/可点击覆盖物）；
    3. hit 的屏幕矩形完全包裹 target 且面积显著更大（说明 hit 是背后的底层画布而非前景遮挡物）。
    """
    if target is None or hit is None:
        return False
    if getattr(hit, "ProcessId", None) != pid or getattr(target, "ProcessId", None) != pid:
        return False
    if getattr(hit, "ControlTypeName", "") not in (
        "DocumentControl", "PaneControl", "WindowControl", "GroupControl", "CustomControl"
    ):
        return False
    try:
        tl, tt, tr, tb = _box(target)
        hl, ht, hr, hb = _box(hit)
    except Exception:
        return False
    if tl >= tr or tt >= tb or hl >= hr or ht >= hb:
        return False
    t_area = (tr - tl) * (tb - tt)
    h_area = (hr - hl) * (hb - ht)
    return hl <= tl and ht <= tt and hr >= tr and hb >= tb and h_area > t_area * 1.5


def dispatch(owner, hwnd, x, y, ctrl, action, *, pulse=True, parent=None):
    # Hit-testing again matters even when a popup shares the original HWND.
    current = element(owner, hwnd, x, y)
    if parent is not None:
        if not parent.IsEnabled or parent.IsOffscreen or not _is_same_or_descendant(parent, current, max_hops=4):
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
    actions = [("GetInvokePattern", "Invoke"), ("GetSelectionItemPattern", "Select"),
               ("GetTogglePattern", "Toggle"), ("GetExpandCollapsePattern", "Expand")]
    # Single click selects a list/tab item. Opening its default action belongs
    # to the explicit invoke/double-click path, including in file pickers.
    selectable = getattr(ctrl, "ControlTypeName", None) in ("ListItemControl", "TabItemControl")
    if selectable:
        actions[0], actions[1] = actions[1], actions[0]
    for getter, method in actions:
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
        verify_selection = selectable and method == "Select"
        if verify_selection:
            name, bounds = ctrl.Name, _box(ctrl)
        try:
            dispatch(owner, hwnd, x, y, hit, lambda: action(waitTime=0), parent=ctrl if parent else None)
        except PointerStop as exc:
            if not verify_selection or not str(exc).startswith("[ACTION_UNCERTAIN]"):
                raise
            owner.record_step_current()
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


def _edit_names(role, name):
    """Only strip a menu mnemonic on a colon-terminated field label."""
    import re
    if role == "Edit":
        match = re.fullmatch(r"(.+?)\s*[(（]&?[A-Za-z][)）]([:：])", name)
        if match:
            return (name, match[1] + match[2])
    return (name,)


class DisabledButton(PointerStop):
    """Positive, pre-dispatch observation. Never raised by an Invoke attempt."""


def _walk_named(owner, hwnd, role, name, pid):
    # Last read-only fallback for providers whose FindAll misses the same
    # surface that the native GetChildren walker reports in WindowState.
    stack = [(uia.ControlFromHandle(hwnd), 0)]
    deadline = time.monotonic() + .55
    found = None
    for count in range(360):
        if not stack:
            break
        if count % 8 == 0:
            escape_guard.check()
            owner.checkpoint_current()
            _check_selection(owner)
            if foreground() != hwnd or time.monotonic() >= deadline:
                return None
        node, depth = stack.pop()
        if (node.ControlTypeName == role + "Control" and (node.Name or "").strip() == name
                and not node.IsOffscreen and node.ProcessId == pid):
            if found is not None:
                return None
            found = node
        if depth < 9:
            children = node.GetChildren()
            stack.extend((v, depth + 1) for v in reversed(children[:60]))
    if stack or not found or foreground() != hwnd:
        return None
    return found


def _local_target(owner, hwnd, role, name, wait, timeout, predicate=None, *, reflow=False, verify_only=False):
    """Poll exact UIA matches only. Never retry input, adopt another HWND or pick a duplicate."""
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError

    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    names = _edit_names(role, name)
    condition = uia.CreatePropertyCondition(uia.PropertyId.NameProperty, name)
    if len(names) > 1:
        other = uia.CreatePropertyCondition(uia.PropertyId.NameProperty, names[1])
        condition = uia.CreateOrCondition(condition, other)
    deadline = time.monotonic() + timeout
    # Cap the long tail only when the provider is cheap. Keep the same deadline
    # and re-query the whole match set to detect replacements and duplicates.
    cost = 0.0
    alternatives = set()
    diagnosis = "not_found"
    role_budget = 4 if reflow else 1
    next_role_query = 0.0
    for delay in (0, .015, .035, .07, .12, .18, .25, .3, .4, .5) + (.6,) * 40:
        if cost < .025:
            delay = min(delay, .125)
        wait(min(delay, max(0, deadline-time.monotonic())))
        query_start = time.monotonic()
        owner.checkpoint_current()
        _check_selection(owner)
        if foreground() != hwnd or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            raise PointerStop("[FOCUS_CHANGED] 绑定窗口已变化。")
        try:
            root = uia.ControlFromHandle(hwnd)
            matches = []
            alternatives.clear()
            nodes = root.FindAll(uia.TreeScope.TreeScope_Descendants, condition)
            # Some providers expose the control in the native walker but not
            # in a NameProperty query. Query by role before consulting a hit.
            actionable = role in ("Button", "TabItem", "ListItem", "RadioButton")
            if not nodes and actionable and role_budget and query_start >= next_role_query:
                # During reflow a provider may expose the button only by role.
                # Bound expensive subtree queries independently of name polls.
                role_budget -= 1
                next_role_query = query_start + .20
                by_role = uia.CreatePropertyCondition(uia.PropertyId.ControlTypeProperty,
                                                       getattr(uia.ControlType, role + "Control"))
                peers = root.FindAll(uia.TreeScope.TreeScope_Descendants, by_role)
                if len(peers) > 96:
                    raise PointerStop("[ITEM_UNRESOLVED] 同类型控件过多，请使用最新编号。")
                nodes = [c for c in peers if (c.Name or "").strip() == name]
                if not nodes and not reflow:
                    from windows_mcp.tools.window_state import named_action_target
                    candidate = named_action_target(hwnd, role, name)
                    if candidate is not None:
                        nodes = [candidate]
            for c in nodes:
                kind = c.ControlTypeName
                label = (c.Name or "").strip() if actionable else c.Name
                if label not in names or c.IsOffscreen:
                    if label in names:
                        diagnosis = "offscreen"
                    continue
                if kind == role+"Control":
                    matches.append(c)
                elif kind in ("ButtonControl", "ComboBoxControl", "EditControl", "TextControl",
                              "TabItemControl", "ListItemControl", "CheckBoxControl", "RadioButtonControl"):
                    alternatives.add(kind[:-7])
            if len(matches) == 2 and role == "Edit" and matches[0].Name == matches[1].Name:
                # Some providers (e.g. WinUI3 AutoSuggestBox) expose both a wrapper
                # Edit and its inner Edit. Safely fold only a direct same-PID parent-child pair.
                for outer, inner in (matches, matches[::-1]):
                    if (outer.ProcessId == inner.ProcessId == pid and outer.IsEnabled
                            and inner.IsEnabled and not outer.IsPassword and not inner.IsPassword
                            and (parent := inner.GetParentControl()) is not None
                            and uia.ControlsAreSame(outer, parent)):
                        inner_vp = inner.GetPattern(PatternId.ValuePattern)
                        outer_vp = outer.GetPattern(PatternId.ValuePattern)
                        if inner_vp is not None and not inner_vp.IsReadOnly and (
                            outer_vp is None or outer_vp.IsReadOnly or _box(outer) == _box(inner)
                        ):
                            matches = [inner]
                            break
            if len(matches) > 1:
                raise PointerStop(f"[ITEM_UNRESOLVED] 存在多个同名 {role}，未选择。")
            if matches:
                ctrl = matches[0]
                if ctrl.ProcessId != pid:
                    raise PointerStop("[RECHECK_TARGET] 控件不属于指定进程。")
                diagnosis = "not_ready" if ctrl.IsEnabled else "disabled"
                if ctrl.IsEnabled and (predicate is None or predicate(ctrl)):
                    owner.checkpoint_current()
                    _check_selection(owner)
                    if foreground() != hwnd:
                        raise PointerStop("[FOCUS_CHANGED] 查询期间目标失焦。")
                    return root, condition, ctrl
        except (PointerStop, ControlBlocked, EscapeAbortedError):
            raise
        except Exception:
            diagnosis = "provider_error"  # No control data in diagnostic output.
        cost = time.monotonic() - query_start
        if time.monotonic() >= deadline:
            break
    if (role == "Button" or (verify_only and role in ("TabItem", "RadioButton", "ListItem"))) and diagnosis in ("not_found", "disabled"):
        try:
            node = _walk_named(owner, hwnd, role, name, pid)
            if node is not None and foreground() == hwnd and win32process.GetWindowThreadProcessId(hwnd)[1] == pid:
                escape_guard.check()
                owner.checkpoint_current()
                _check_selection(owner)
                if role == "Button" and not node.IsEnabled:
                    raise DisabledButton("[CONTROL_DISABLED] 找到目标按钮但仍禁用，未点击。不要重发 Enter 或换编号试点；核对编辑结果，优先用已知等效快捷键并验证结果。")
                if verify_only and role != "Button" and node.IsEnabled and predicate and predicate(node):
                    return root, condition, node
        except (PointerStop, ControlBlocked, EscapeAbortedError):
            raise
        except Exception:
            pass
    hint = (" 同名控件类型：" + ", ".join(sorted(alternatives)) + "。") if alternatives else ""
    raise PointerStop(f"[ITEM_UNRESOLVED] 未确认指定 {role} 的可用状态。原因={diagnosis}。{hint}先用完整 WindowState 查当前编号和角色，勿重复同一请求。")


def _composite_edit(ctrl):
    try:
        return ctrl.GetParentControl().ControlTypeName == "ComboBoxControl"
    except Exception:
        return False


def field_action(owner, hwnd, step, wait, replace=None):
    """One optional ValuePattern write. Verify locally, including after provider errors."""
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError
    write = step["op"] == "fill"
    role, name = step.get("role", "Edit"), step["text"]
    timeout = min(5.0, float(step.get("timeout", 1.2)))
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

    def editor(ctrl):
        # A composite accessibility provider may expose a read-only label
        # wrapping one real editor. Never search siblings or type into a label.
        if not write or role != "Edit" or not pattern(ctrl).IsReadOnly:
            return ctrl
        try:
            children = [c for c in ctrl.GetChildren()
                        if c.ControlTypeName == "EditControl" and not c.IsOffscreen]
            if len(children) == 1:
                c = children[0]
                if (c.IsEnabled and c.ProcessId == ctrl.ProcessId and not c.IsPassword
                        and c.Name in _edit_names(role, name) and not pattern(c).IsReadOnly):
                    return c
        except (PointerStop, ControlBlocked, EscapeAbortedError):
            raise
        except Exception:
            pass
        return ctrl

    def satisfied(ctrl):
        ctrl = editor(ctrl)
        if identity is not None and not uia.ControlsAreSame(identity, ctrl):
            raise PointerStop("[ACTION_UNCERTAIN] 输入框已替换，禁止自动重放。")
        if value is not None:
            return pattern(ctrl).Value == value
        if step.get("selected"):
            return _selected(ctrl, ctrl.GetPattern(PatternId.SelectionItemPattern))
        return True

    def locate(test):
        return _local_target(owner, hwnd, role, name, wait, timeout, test, verify_only=not write)[2]

    try:
        if not write:
            locate(satisfied)
            return "verify(ok)"
        identity = editor(locate(None))
        vp = pattern(identity)
        if vp.Value == value:
            wait(.035)
            locate(satisfied)
            return "fill(unchanged,field_verified)"
        if vp.IsReadOnly:
            raise PointerStop("[FIELD_READONLY] 输入框只读。")
        l,t,r,b = _box(identity)
        x,y = (l+r)//2, (t+b)//2
        hit = element(owner, hwnd, x, y)
        pid = _hwnd_pid(hwnd) or getattr(identity, "ProcessId", 0)
        hit_kind = getattr(hit, "ControlTypeName", "")
        # 同进程内部静态文本提示/占位符/自绘容器叠在输入框中心时，并非外部遮挡（如 Office 颜色对话框等）
        in_same_process_overlay = bool(
            hit is not None
            and pid
            and getattr(hit, "ProcessId", 0) == pid
            and hit_kind in ("TextControl", "PaneControl", "GroupControl", "CustomControl")
        )
        same_field = (
            _is_same_or_descendant(identity, hit, max_hops=4)
            or _is_same_or_descendant(hit, identity, max_hops=2)
            or _is_xaml_island_bleedthrough(identity, hit, pid)
            or in_same_process_overlay
        )
        if (l>=r or t>=b or not same_field
                or identity.Name not in _edit_names(role, name) or identity.IsPassword):
            raise PointerStop("[RECHECK_TARGET] 输入框已变化或被遮挡。")
        guard(owner, hwnd, x, y)
        activity.update(hit={"x":x, "y":y, "pulse":True})
        if replace and _composite_edit(identity) and value and value.isprintable():
            # Editable combos may display a new ValuePattern value while their
            # selection still commits the previous entry. Send a single real edit.
            replace(identity, value)
            sent = True
            locate(satisfied)
            wait(.035)
            locate(satisfied)
            return "fill(field_verified,keyboard)"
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
        return "fill(field_verified)"
    except (ControlBlocked, EscapeAbortedError):
        raise
    except Exception as exc:
        if sent:
            raise PointerStop("[ACTION_UNCERTAIN] 已尝试填写，未通过两次读回，禁止重复写入。") from exc
        if isinstance(exc, PointerStop):
            raise
        raise PointerStop("[ITEM_UNRESOLVED] 无法验证控件。") from exc


def _dialog_button(hwnd, ctrl, x, y):
    """Only real push-button HWNDs, never a shared drawing surface."""
    try:
        child = ctrl.NativeWindowHandle
        if not child or child != win32gui.WindowFromPoint((x, y)):
            return None
        cls = win32gui.GetClassName(child).lower()
        if (cls == "button" or cls.startswith("windowsforms10.button.")) and (
                win32gui.IsChild(hwnd, child) and win32gui.IsWindowVisible(child)
                and win32gui.IsWindowEnabled(child)
                and win32gui.GetWindowLong(child, win32con.GWL_STYLE) & 15 in (0, 1, 11)
                and win32process.GetWindowThreadProcessId(child) == win32process.GetWindowThreadProcessId(hwnd)):
            return child
    except Exception:
        return None


def activate(owner, hwnd, role, name, wait, *, expected=None, identity=None):
    """Fresh, exact UIA lookup between dialog steps. No stale index, OCR or click fallback."""
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError
    if role not in ("Button", "TabItem", "ListItem", "RadioButton") or not name:
        raise PointerStop("[ITEM_UNRESOLVED] 需要完整控件名称和类型。")
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    try:
        # Some providers expose a named placeholder before its layout and
        # action pattern. Keep polling the exact match, never invoke to probe.
        action_id = PatternId.InvokePattern if role == "Button" else PatternId.SelectionItemPattern
        def ready(node):
            l, t, r, b = _box(node)
            return l < r and t < b and node.GetPattern(action_id) is not None

        root, condition, ctrl = _local_target(owner, hwnd, role, name, wait, 1.2, ready,
                                              reflow=identity is not None or expected is not None)
        if expected is not None and not uia.ControlsAreSame(ctrl, expected):
            raise PointerStop("[RECHECK_TARGET] 自动定位的控件身份变化，未派发。")
        left, top, right, bottom = bounds = _box(ctrl)
        if not ctrl.IsEnabled or ctrl.ProcessId != pid or left >= right or top >= bottom:
            raise PointerStop("[RECHECK_TARGET] 控件已不可用。")
        x, y = (left+right)//2, (top+bottom)//2
        hit = element(owner, hwnd, x, y)
        parent = None
        if not uia.ControlsAreSame(ctrl, hit):
            decor_types = ("TextControl", "ImageControl", "PaneControl", "GroupControl", "CustomControl")
            if (hit.ControlTypeName in decor_types
                    and hit.ProcessId == pid
                    and _is_same_or_descendant(ctrl, hit, max_hops=4)):
                parent = ctrl
            elif _is_xaml_island_bleedthrough(ctrl, hit, pid):
                # WinUI3/XAML Island 浮层按钮被 ControlFromPoint 穿透到底层画布，走原生 Pattern 直调
                parent = None
            else:
                raise PointerStop("[RECHECK_TARGET] 目标中心被遮挡。")
        pattern = ctrl.GetPattern(action_id)
        if not pattern:
            raise PointerStop("[ITEM_UNRESOLVED] 控件不支持指定操作。")
        if (ctrl.Name or "").strip() != name or _box(ctrl) != bounds or not ctrl.IsEnabled:
            raise PointerStop("[RECHECK_TARGET] 控件已变化。")
        if identity is not None and not identity(ctrl):
            raise PointerStop("[RECHECK_TARGET] 重绘后按钮身份或窗口已变化，未派发。")
        if role != "Button" and _selected(ctrl, pattern):
            return "already_selected"
    except (PointerStop, ControlBlocked, EscapeAbortedError):
        raise
    except Exception as exc:
        raise PointerStop("[ITEM_UNRESOLVED] 无法核对当前控件。") from exc
    if role == "Button":
        child = _dialog_button(hwnd, ctrl, x, y)
        if child:
            def click_once():
                if _dialog_button(hwnd, ctrl, x, y) != child:
                    return False
                result = win32gui.SendMessageTimeout(child, win32con.BM_CLICK, 0, 0, 0x22, 350)
                return result and result[0]
            dispatch(owner, hwnd, x, y, hit, click_once, parent=parent)
        else:
            dispatch(owner, hwnd, x, y, hit, lambda: pattern.Invoke(waitTime=0), parent=parent)
        return "invoked"
    try:
        dispatch(owner, hwnd, x, y, hit, lambda: pattern.Select(waitTime=0), parent=parent)
    except PointerStop as exc:
        if not str(exc).startswith("[ACTION_UNCERTAIN]"):
            raise
        # Confirm an ambiguous selection by reading only, never by dispatching twice.
        owner.record_step_current()
    for delay in (0.015, 0.04, 0.10, 0.18, 0.25, 0.28, 0.32):
        wait(delay)
        guard(owner, hwnd, x, y)
        try:
            if (_selected(ctrl, pattern) and (ctrl.Name or "").strip() == name and not ctrl.IsOffscreen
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


def default_item(owner, hwnd, x, y, name, *, from_point=False):
    """Invoke a revalidated item's default action once. Never synthesize two clicks."""
    if not hwnd or (not from_point and not name):
        unsupported()
    hit = element(owner, hwnd, x, y)
    def display_label():
        if hit.ControlTypeName != "EditControl":
            return True
        try:
            return (not hit.IsPassword and not hit.HasKeyboardFocus
                    and hit.GetPattern(PatternId.ValuePattern).IsReadOnly is True)
        except (AttributeError, OSError):
            return False

    if from_point and not display_label():
        unsupported()
    item = hit
    if hit.ControlTypeName in {"TextControl", "ImageControl", "EditControl"}:
        item = hit.GetParentControl()
    if from_point and item:
        name = item.Name
        if not name or not name.strip():
            unsupported()
    if (not item or item.ControlTypeName not in {"ListItemControl", "TreeItemControl", "DataItemControl"}
            or item.Name != name or not item.IsEnabled or item.IsOffscreen
            or item.ProcessId != hit.ProcessId
            or item.ProcessId != win32process.GetWindowThreadProcessId(hwnd)[1]):
        unsupported()
    pattern = item.GetPattern(PatternId.InvokePattern)
    if not pattern:
        unsupported()

    def invoke():
        if from_point and not display_label():
            return False
        if item.Name != name or not item.IsEnabled or item.IsOffscreen:
            return False
        return pattern.Invoke(waitTime=0)

    dispatch(owner, hwnd, x, y, hit, invoke, parent=item if item is not hit else None)


def _assert_transient_safe(owner, hwnd, x, y) -> None:
    """瞬时借用系统光标前的严格安全门禁：前景、同窗无遮挡、无高权限警告、无用户按键、无 Esc。"""
    guard(owner, hwnd, x, y)
    warning = input_warning(hwnd)
    if warning:
        raise PointerStop(warning)


def transient_click(owner, hwnd, x, y, *, button: str = "left", clicks: int = 1, wait_after: float = 0.08) -> str:
    """自绘/无 UIA Pattern 控件的受控兜底：瞬时借用光标、留出单帧悬停与松手确认后原位归还。"""
    _assert_transient_safe(owner, hwnd, x, y)
    saved = uia.GetCursorPos()
    activity.update(hit={"x": x, "y": y, "pulse": True})
    try:
        from windows_mcp.desktop import control_overlay
        control_overlay.ripple(x, y)
    except Exception:
        pass
    dbl_wait = uia.GetDoubleClickTime() / 2000.0
    try:
        # 悬停 20ms 覆盖 60Hz 一帧，确保目标软件捕获悬停与命中态再按下，避免首击落空
        uia.SetCursorPos(x, y)
        uia.AbsoluteMouseEvent(0, x, y)
        _sleep_guard(0.02)
        for i in range(clicks):
            _assert_transient_safe(owner, hwnd, x, y)
            if button == "left":
                uia.Click(x, y, waitTime=0)
            elif button == "right":
                uia.RightClick(x, y, waitTime=0)
            else:
                uia.MiddleClick(x, y, waitTime=0)
            owner.record_step_current()
            if i < clicks - 1:
                _sleep_guard(dbl_wait)
        # 松手后停 25ms 再抽走光标，避免目标软件在 WM_LBUTTONUP 回调里读不到目标坐标
        _sleep_guard(0.025)
    finally:
        # 无论成功还是急停，立即将物理光标归还给用户原位置
        try:
            uia.SetCursorPos(saved[0], saved[1])
        except Exception:
            pass
    if wait_after > 0:
        _sleep_guard(wait_after)
    return f"transient({button}x{clicks})"


def transient_drag(
    owner,
    hwnd,
    from_loc: tuple[int, int],
    end_loc: tuple[int, int],
    *,
    duration: float = 0.20,
    wait_after: float = 0.04,
) -> str:
    """自绘画布/滑块/选区/图表的受控拖拽：瞬时借用光标、逐帧检查 Esc 与前台、松键后立即归还原位。"""
    cx, cy = from_loc
    ex, ey = end_loc
    _assert_transient_safe(owner, hwnd, cx, cy)
    # 校验终点也在合法前台或同窗范围内（避免误拖到无关窗口），但允许终点贴近窗口内边界
    escape_guard.check()
    saved = uia.GetCursorPos()
    eff_dur = max(0.16, float(duration)) if duration > 0 else 0.16
    steps_n = max(12, min(120, round(eff_dur / 0.012)))
    interval = eff_dur / steps_n
    activity.update(hit={"x": cx, "y": cy, "pulse": True})
    pressed = False
    try:
        # 仅在起点就位后发纯 LeftDown；拖拽循环中严禁混调 SetCursorPos，否则 Win32 会把后续同坐标 AbsoluteMouseEvent 当成 0 位移吞掉，导致 Excel 图表等拖拽不动
        uia.SetCursorPos(cx, cy)
        uia.AbsoluteMouseEvent(0, cx, cy)
        _sleep_guard(0.05)
        _assert_transient_safe(owner, hwnd, cx, cy)
        uia.mouse_event(uia.MouseEventFlag.LeftDown, 0, 0, 0, 0)
        pressed = True
        _sleep_guard(0.05)
        bound_pid = _hwnd_pid(hwnd)
        for i in range(1, steps_n + 1):
            escape_guard.check()
            owner.checkpoint_current()
            fg_now = foreground()
            if fg_now != hwnd and not (bound_pid and fg_now and _hwnd_pid(fg_now) == bound_pid):
                raise PointerStop("[FOCUS_CHANGED] 拖拽期间前台切至其他程序，已立即释放鼠标。")
            tx = cx + round((ex - cx) * i / steps_n)
            ty = cy + round((ey - cy) * i / steps_n)
            activity.update(hit={"x": tx, "y": ty, "pulse": False})
            uia.AbsoluteMouseEvent(0, tx, ty)
            owner.record_step_current()
            if interval > 0:
                _sleep_guard(interval)
        _sleep_guard(0.05)
    finally:
        if pressed:
            try:
                uia.mouse_event(uia.MouseEventFlag.LeftUp, 0, 0, 0, 0)
                _sleep_guard(0.04)
            except Exception:
                pass
        try:
            uia.SetCursorPos(saved[0], saved[1])
        except Exception:
            pass
    if wait_after > 0:
        _sleep_guard(wait_after)
    return f"transient-drag({from_loc}->{end_loc})"


def transient_scroll(owner, hwnd, x, y, axis: str, direction: str, count: int) -> str:
    """无 ScrollPattern 的自绘区域兜底滚轮：瞬时借用滚轮并在毫秒内归还用户光标。"""
    if (axis, direction) not in {
        ("vertical", "up"), ("vertical", "down"),
        ("horizontal", "left"), ("horizontal", "right"),
    }:
        unsupported()
    _assert_transient_safe(owner, hwnd, x, y)
    saved = uia.GetCursorPos()
    activity.update(hit={"x": x, "y": y, "pulse": False})
    try:
        uia.SetCursorPos(x, y)
        uia.AbsoluteMouseEvent(0, x, y)
        if axis == "vertical":
            fn = uia.WheelUp if direction == "up" else uia.WheelDown
            for _ in range(max(1, count)):
                _assert_transient_safe(owner, hwnd, x, y)
                fn(1, interval=0.02, waitTime=0)
                owner.record_step_current()
        else:
            # 水平滚轮使用 Shift + 滚轮（通过原生键位瞬时切换，异常必释放）
            fn = uia.WheelUp if direction == "left" else uia.WheelDown
            uia.PressKey(uia.Keys.VK_SHIFT, waitTime=0)
            try:
                for _ in range(max(1, count)):
                    _assert_transient_safe(owner, hwnd, x, y)
                    fn(1, interval=0.02, waitTime=0)
                    owner.record_step_current()
            finally:
                try:
                    uia.ReleaseKey(uia.Keys.VK_SHIFT, waitTime=0)
                except Exception:
                    pass
    finally:
        try:
            uia.SetCursorPos(saved[0], saved[1])
        except Exception:
            pass
    return f"transient-scroll({axis},{direction}x{count})"


def click(owner, x, y, hwnd, *, allow_transient: bool = False):
    guard(owner, hwnd, x, y)
    try:
        ctrl = uia.ControlFromPoint(x, y)
    except Exception:
        ctrl = None
    hwnd_pid = _hwnd_pid(hwnd)
    if ctrl is None:
        try:
            return _native_button(owner, hwnd, x, y)
        except PointerStop as exc:
            if allow_transient and str(exc).startswith("[VIRTUAL_UNSUPPORTED]"):
                return transient_click(owner, hwnd, x, y, wait_after=0.0)
            raise
    if not ctrl.IsEnabled or ctrl.IsOffscreen:
        if allow_transient:
            # 已通过 guard() 的 4 条安全底线（Esc/UIPI/同进程/用户未按键），UIA 误报离屏/不可用时自动走瞬时点击
            return transient_click(owner, hwnd, x, y, wait_after=0.0)
        unsupported()
    # 显式坐标点击时，仅对纯按钮/开关/菜单/超链接走 UIA 零光标直调；
    # ListItem/TabItem/TreeItem（Qt/eNSP 图标栏、Office 模板卡片、Electron 侧栏等）的 SelectionItem.Select 往往只改高亮不触发业务回调，
    # 与画布/自绘/图形控件统一走 transient_click（悬停+真点击+收尾+原位归还光标），既不抢鼠标又确保 100% 触发回调！
    safe_uia_types = {
        "ButtonControl", "MenuItemControl",
        "CheckBoxControl", "RadioButtonControl", "HyperlinkControl",
        "SplitButtonControl",
    }
    ctrl_kind = getattr(ctrl, "ControlTypeName", "")
    if allow_transient and ctrl_kind not in safe_uia_types:
        # 若命中按钮内部文字/图标子层，先检查直属父控件是否为明确交互按钮；否则走真实坐标瞬时点击防穿透
        parent_ok = False
        if ctrl_kind in ("TextControl", "ImageControl"):
            try:
                p = ctrl.GetParentControl()
                parent_ok = bool(p and getattr(p, "ControlTypeName", "") in safe_uia_types)
            except Exception:
                parent_ok = False
        if not parent_ok:
            return transient_click(owner, hwnd, x, y, wait_after=0.0)
    ctrl_pid = getattr(ctrl, "ProcessId", None)
    same_pid = not hwnd_pid or ctrl_pid in (None, hwnd_pid)
    used = _try_node(owner, hwnd, x, y, ctrl, ctrl)
    if used:
        return used
    # A label or icon may cover its button. Never explore arbitrary ancestors.
    if getattr(ctrl, "ControlTypeName", "") in ("TextControl", "ImageControl"):
        parent = ctrl.GetParentControl()
        if (parent and parent.ControlTypeName in {"ButtonControl", "MenuItemControl", "TabItemControl",
                                                   "CheckBoxControl", "RadioButtonControl", "HyperlinkControl",
                                                   "ListItemControl", "TreeItemControl", "SplitButtonControl"}
                and parent.IsEnabled and not parent.IsOffscreen and parent.ProcessId == ctrl.ProcessId
                and parent.ProcessId == win32process.GetWindowThreadProcessId(hwnd)[1]):
            rect = parent.BoundingRectangle
            if rect.left <= x < rect.right and rect.top <= y < rect.bottom:
                used = _try_node(owner, hwnd, x, y, ctrl, parent, parent=True)
                if used:
                    return "Parent." + used
    try:
        return _native_button(owner, hwnd, x, y)
    except PointerStop as exc:
        if allow_transient and same_pid and str(exc).startswith("[VIRTUAL_UNSUPPORTED]"):
            return transient_click(owner, hwnd, x, y, wait_after=0.0)
        raise


def focus_field(desktop, owner, hwnd, x, y):
    ctrl = element(owner, hwnd, x, y)
    if not desktop._is_text_field(ctrl):
        unsupported()
    dispatch(owner, hwnd, x, y, ctrl, ctrl.SetFocus)
    for delay in (0, .015, .025, .04, .06, .09, .12):
        if delay:
            time.sleep(delay)
        guard(owner, hwnd, x, y)
        focused = desktop._focused_element_at(x, y)
        if focused is not None:
            if uia.ControlsAreSame(focused, ctrl):
                guard(owner, hwnd, x, y)
                return
            break
    raise PointerStop("[RECHECK_TARGET] 无法核实输入焦点，未输入。")


def point(owner, x, y):
    owner.checkpoint_current()
    activity.update(hit={"x": x, "y": y, "pulse": False})
    owner.record_step_current()


def _find_scroll_container(owner, hwnd, x, y, horizontal: bool):
    hit = element(owner, hwnd, x, y)
    node = hit
    for _ in range(12):
        if not node or (node.ControlType == uia.ControlType.WindowControl and node.NativeWindowHandle != hwnd):
            break
        pattern = getattr(node, "GetScrollPattern", lambda: None)()
        if pattern and (pattern.HorizontallyScrollable if horizontal else pattern.VerticallyScrollable):
            return node, pattern
        if node.NativeWindowHandle == hwnd:
            break
        node = node.GetParentControl()
    return None, None


def scroll(owner, hwnd, loc, axis, direction, count, *, allow_transient: bool = False):
    if (axis, direction) not in {("vertical", "up"), ("vertical", "down"),
                                 ("horizontal", "left"), ("horizontal", "right")}:
        unsupported()
    horizontal = axis == "horizontal"
    candidates: list[tuple[int, int]] = []
    if loc:
        candidates.append((int(loc[0]), int(loc[1])))
    else:
        focused = uia.GetFocusedControl()
        if focused and not focused.IsOffscreen:
            rect = focused.BoundingRectangle
            if rect.right > rect.left and rect.bottom > rect.top:
                candidates.append(((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2))
        center = _window_client_center(hwnd)
        if center and center not in candidates:
            candidates.append(center)
    if not candidates:
        unsupported()

    node = pattern = None
    x, y = candidates[0]
    last_err: PointerStop | None = None
    for cx, cy in candidates:
        try:
            node, pattern = _find_scroll_container(owner, hwnd, cx, cy, horizontal)
            if pattern is not None:
                x, y = cx, cy
                break
        except PointerStop as exc:
            last_err = exc
            if not str(exc).startswith("[VIRTUAL_UNSUPPORTED]"):
                raise

    if pattern is not None and node is not None:
        other = uia.ScrollAmount.NoAmount
        small_amt = uia.ScrollAmount.SmallDecrement if direction in ("left", "up") else uia.ScrollAmount.SmallIncrement
        large_amt = uia.ScrollAmount.LargeDecrement if direction in ("left", "up") else uia.ScrollAmount.LargeIncrement
        # 步数 >= 3 时自动使用 LargeIncrement/LargeDecrement 提速，避免单格慢滚
        if count >= 3:
            steps_plan = [large_amt] * (count // 3) + [small_amt] * (count % 3)
        else:
            steps_plan = [small_amt] * count
        for amt in steps_plan:
            args = (amt, other) if horizontal else (other, amt)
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

    if allow_transient:
        # 整窗无可用 UIA ScrollPattern（如自绘画布/网页容器）时，瞬时借用滚轮并毫秒归位
        tx, ty = candidates[-1]
        transient_scroll(owner, hwnd, tx, ty, axis, direction, count)
        return
    if last_err is not None:
        raise last_err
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


def _focused_image(hwnd, x, y, token):
    """Prove the focused image belongs to the bound tree, without walking siblings."""
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    node = uia.GetFocusedControl()
    if not node or node.ControlTypeName != "ImageControl" or node.NativeWindowHandle:
        return None
    rid = node.GetRuntimeId()
    bounds = _box(node)
    identity = ".".join(map(str, (hwnd, pid, *rid, *bounds))) if rid else None
    if not identity or (token and identity != token):
        return None
    parent = node
    for _ in range(14):
        if (not parent or parent.ProcessId != pid or parent.IsOffscreen
                or not parent.IsEnabled or parent.ControlTypeName in (
                    "DataGridControl", "TableControl", "DataItemControl", "EditControl",
                    "ButtonControl", "TextControl")):
            return None
        l, t, r, b = _box(parent)
        if not (l <= x < r and t <= y < b):
            return None
        parent = parent.GetParentControl()
        if parent and parent.NativeWindowHandle == hwnd:
            if (parent.ProcessId == pid and uia.ControlsAreSame(parent, uia.ControlFromHandle(hwnd))
                    and _box(node) == bounds and uia.ControlsAreSame(node, uia.GetFocusedControl())):
                return {identity: node}
            return None
    return None


def _graphic_lookup(owner, hwnd, x, y, mode, token, wait):
    """Retry only provider reads before dispatch. Never retry input or policy failures."""
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError
    from _ctypes import COMError
    for attempt, delay in enumerate((0, .045, .115)):
        if delay:
            wait(delay)
        guard(owner, hwnd, x, y)
        try:
            if mode == "place":
                try:
                    hit = _focused_image(hwnd, x, y, token)
                except (PointerStop, ControlBlocked, EscapeAbortedError):
                    raise
                except (COMError, OSError, AttributeError, ValueError):
                    hit = None
                if hit:
                    guard(owner, hwnd, x, y)
                    return hit
            return _graphics(owner, hwnd, x, y)
        except (PointerStop, ControlBlocked, EscapeAbortedError):
            raise
        except (COMError, OSError) as exc:
            if attempt == 2:
                raise PointerStop(f"[OBJECT_UNAVAILABLE] lookup={type(exc).__name__} 未派发。") from exc


def _graphic_patterns(node):
    move = node.GetPattern(PatternId.TransformPattern)
    selection = node.GetPattern(PatternId.SelectionItemPattern)
    legacy = None if selection else node.GetPattern(PatternId.LegacyIAccessiblePattern)
    if legacy and legacy.Role not in (40, 20):  # graphic, grouping
        legacy = None
    return move if move and move.CanMove else None, selection, legacy


def _graphic_parts(node, check):
    """List visible named, selectable sub-elements without point hit-testing."""
    left, top, right, bottom = _box(node)
    stack = [(node, 0)]
    result = []
    remaining = 96
    while stack:
        parent, depth = stack.pop()
        check()
        children = parent.GetChildren()
        remaining -= len(children)
        if remaining < 0:
            raise PointerStop("[OBJECT_UNAVAILABLE] 子控件过多，无法确认唯一对象。")
        for child in children:
            kind = child.ControlTypeName
            if kind not in ("EditControl", "GroupControl", "TextControl", "ImageControl", "CustomControl", "PaneControl"):
                continue
            if child.IsOffscreen or not child.IsEnabled or child.ProcessId != node.ProcessId:
                continue
            l, t, r, b = _box(child)
            if not (left <= l < r <= right and top <= t < b <= bottom):
                continue
            if kind in ("GroupControl", "CustomControl", "PaneControl"):
                if depth >= 4:
                    raise PointerStop("[OBJECT_UNAVAILABLE] 子控件层级过深。")
                stack.append((child, depth + 1))
            if not child.IsPassword and child.Name and child.GetPattern(PatternId.SelectionItemPattern):
                result.append(child)
    return result


def _select_part(owner, hwnd, node, name, wait):
    """Select one unique, named child of an already identified graphic."""
    original = _box(node)
    def check():
        guard(owner, hwnd, (original[0]+original[2])//2, (original[1]+original[3])//2)
        if not node.IsEnabled or node.IsOffscreen or _box(node) != original:
            raise PointerStop("[RECHECK_TARGET] 图形位置变化。")
    matches = [item for item in _graphic_parts(node, check) if item.Name == name]
    if len(matches) != 1:
        raise PointerStop("[OBJECT_UNAVAILABLE] 未找到唯一可选择的图形子项。")
    item = matches[0]
    rect = _box(item)
    x, y = (rect[0]+rect[2])//2, (rect[1]+rect[3])//2
    selection = item.GetPattern(PatternId.SelectionItemPattern)
    check()
    if (not selection or item.Name != name or item.IsOffscreen or not item.IsEnabled
            or item.IsPassword or _box(item) != rect or item.ProcessId != node.ProcessId):
        raise PointerStop("[RECHECK_TARGET] 图形子项已变化。")
    guard(owner, hwnd, x, y)
    activity.update(hit={"x": x, "y": y, "pulse": True})
    selection.Select(waitTime=0)
    owner.record_step_current()
    for delay in (.035, .065, .1, .15, .2, .25, .3):
        wait(delay)
        check()
        if (not selection.IsSelected or item.Name != name or item.IsOffscreen
                or not item.IsEnabled or item.IsPassword or item.ProcessId != node.ProcessId):
            continue
        focused = uia.GetFocusedControl()
        if focused and uia.ControlsAreSame(item, focused):
            return dict(verified="select", part=name, bounds=_box(item))
        # Some providers select a sub-element but keep focus on its
        # container. Request focus once, only within this same selection.
        if (delay == .2 and focused and uia.ControlsAreSame(node, focused)
                and _box(item) == rect and getattr(item, "IsKeyboardFocusable", False)):
            guard(owner, hwnd, x, y)
            item.SetFocus()
            owner.record_step_current()
    raise PointerStop("[ACTION_UNCERTAIN] 已尝试选择子项，无法确认子项焦点，勿继续输入。")


def graphic(owner, hwnd, point, mode, token, destination, wait, *, shortcut=None, part=None,
            direction=None, count=1, charge=None, fit=False, avoid=()):
    from windows_mcp.desktop.placement import nearest, clear
    """Only act on an observed object. No coordinate clicks or clipboard fallback."""
    from windows_mcp.uia.enums import AccessibleSelection
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.text_finder import EscapeAbortedError
    x, y = point
    try:
        candidates = _graphic_lookup(owner, hwnd, x, y, mode, token, wait)
        if mode == "inspect":
            items = []
            for identity, node in candidates.items():
                move, selection, legacy = _graphic_patterns(node)
                items.append(dict(token=identity, name=(node.Name or "")[:80],
                                  type=node.ControlTypeName, bounds=_box(node),
                                  can_move=bool(move), can_select=bool(selection or legacy),
                                  placement=("place:transform" if move else "place:arrows" if selection
                                             else "properties")))
                if avoid:
                    bounds = items[-1]["bounds"]
                    view = _viewport(node, bounds, win32gui.GetWindowRect(hwnd))
                    items[-1].update(viewport=view, clear=clear(bounds, view, avoid),
                                     nearest=nearest(view, bounds, bounds[:2], avoid))
            return items
        focused_only = mode == "place" and not token
        if focused_only:
            # The selected surface may appear before the provider reports focus.
            # Poll only identity; never infer focus from a single candidate.
            for delay in (0, .03, .06, .12, .18):
                if delay:
                    wait(delay)
                    guard(owner, hwnd, x, y)
                focused = uia.GetFocusedControl()
                matches = [key for key, obj in candidates.items()
                           if focused is not None and uia.ControlsAreSame(obj, focused)]
                if matches:
                    break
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
            if not selection or shortcut is None:
                raise PointerStop("[OBJECT_UNAVAILABLE] 请先选中对象并核对焦点。")
            for delay in (0, .025, .05, .1, .16, .24):
                if delay:
                    wait(delay)
                    guard(owner, hwnd, x, y)
                if selection.IsSelected and uia.ControlsAreSame(node, uia.GetFocusedControl()):
                    break
            else:
                raise PointerStop("[RECHECK_TARGET] 图形未聚焦，未移动。请 inspect 核对当前选中项。")
        elif mode == "place" or (mode == "move" and move):
            if mode == "place":
                view = _viewport(node, bounds, win32gui.GetWindowRect(hwnd))
                best = nearest(view, bounds, destination, avoid)
                if best is None:
                    raise PointerStop(f"[NO_SPACE] bounds={bounds} viewport={view} 无可行位置。"
                                      "先收起遮挡面板或调整布局，再重新测量。未移动。")
                if best != tuple(destination):
                    if not fit:
                        raise PointerStop(f"[OBJECT_UNAVAILABLE] bounds={bounds} viewport={view} "
                                          f"nearest={best} 仅为几何建议，核对避让区后再定位。未移动。")
                    destination = best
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
        live = _graphic_lookup(owner, hwnd, x, y, mode, token, wait).get(token)
        if (not live or not uia.ControlsAreSame(node, live) or _box(live) != bounds
                or not live.IsEnabled or live.IsOffscreen):
            raise PointerStop("[RECHECK_TARGET] 图形对象已变化。")
    except (PointerStop, EscapeAbortedError, ControlBlocked):
        raise
    except Exception as exc:
        raise PointerStop(f"[OBJECT_UNAVAILABLE] preflight={type(exc).__name__} 未派发。") from exc
    if part is not None:
        if mode != "select":
            raise PointerStop("[OBJECT_UNAVAILABLE] part 仅用于选择。")
        try:
            return _select_part(owner, hwnd, live, part, wait)
        except (PointerStop, ControlBlocked, EscapeAbortedError):
            raise
        except Exception as exc:
            raise PointerStop("[ACTION_UNCERTAIN] 未能确认子项，请核对图形。") from exc
    # Selecting an already focused object can toggle its selection, move
    # focus to a child or open a property pane. Never send a redundant Select.
    if mode == "select" and selection and selection.IsSelected:
        guard(owner, hwnd, x, y)
        if uia.ControlsAreSame(live, uia.GetFocusedControl()) and _box(live) == bounds:
            return dict(verified="select", bounds=bounds, already_selected=True)
    if focused_only and (not selection.IsSelected or not uia.ControlsAreSame(node, uia.GetFocusedControl())):
        raise PointerStop("[RECHECK_TARGET] 已选图形失焦，未移动。")
    if mode == "place" and not move:
        try:
            result = _place(owner, hwnd, node, bounds, destination, selection, shortcut, wait, charge)
            if avoid:
                result["clear"] = _confirm_layout(node, hwnd, bounds, result["bounds"], avoid)
            return result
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
                    result = dict(verified=mode, bounds=box, method="transform")
                    if avoid:
                        result["clear"] = _confirm_layout(node, hwnd, bounds, box, avoid)
                    return result
                return dict(verified=mode, bounds=box)
        except (PointerStop, EscapeAbortedError, ControlBlocked):
            raise
        except Exception:
            break
    raise PointerStop("[ACTION_UNCERTAIN] 无法核实选中状态或位置，先核对界面，禁止重放。")


def _confirm_layout(node, hwnd, original, actual, avoid):
    from windows_mcp.desktop.placement import clear

    view = _viewport(node, original, win32gui.GetWindowRect(hwnd))
    if _box(node) != actual or not clear(actual, view, avoid):
        raise PointerStop(f"[RECHECK_TARGET] 已移动，边界 {actual} 未通过避让复核。核对后再调整。")
    return True


def _check_viewport(node, original, target):
    view = _viewport(node, original, (-10**9, -10**9, 10**9, 10**9))
    if not (view[0] <= target[0] and view[1] <= target[1]
            and target[2] <= view[2] and target[3] <= view[3]):
        raise PointerStop(f"[OBJECT_UNAVAILABLE] 目标超出可见区域 {view}，未移动。")


def _viewport(node, original, view):
    """Intersect all visible containing surfaces before dispatch."""
    for _ in range(10):
        node = node.GetParentControl()
        if not node:
            break
        left, top, right, bottom = _box(node)
        if (left <= original[0] and top <= original[1] and right >= original[2]
                and bottom >= original[3] and (left, top, right, bottom) != original):
            view = (max(view[0], left), max(view[1], top),
                    min(view[2], right), min(view[3], bottom))
        if node.NativeWindowHandle:
            break
    return view


def _at_target(box, original, target):
    return (all(abs(a-b) <= 2 for a, b in zip(box[:2], target))
            and all(abs((box[i+2]-box[i]) - (original[i+2]-original[i])) <= 2 for i in (0, 1)))


def _settle_graphic_hit(owner, hwnd, point, wait):
    """Wait out a repaint at one point. Never send input while it is covered."""
    for delay in (0, .015, .03, .06, .10, .16):
        if delay:
            wait(delay)
        try:
            guard(owner, hwnd, *point)
            return bool(delay)
        except PointerStop as exc:
            if (not str(exc).startswith("[FOCUS_CHANGED]") or _hit_scope.get() is not None
                    or foreground() != hwnd or not win32gui.IsWindowEnabled(hwnd)):
                raise
    raise PointerStop(f"[FOCUS_CHANGED] 图形操作点 {point} 仍被遮挡，未继续发送按键。")


def _place(owner, hwnd, node, original, target, selection, shortcut, wait, charge):
    """Use closed-loop positioning for selected graphics lacking Transform.Move."""
    box = original

    def check():
        _settle_graphic_hit(owner, hwnd, ((box[0]+box[2])//2, (box[1]+box[3])//2), wait)
        for delay in (0, .016, .032, .064, .09):
            if delay:
                wait(delay)
                guard(owner, hwnd, (box[0]+box[2])//2, (box[1]+box[3])//2)
            current = _box(node)
            if current != box:
                raise PointerStop(f"[RECHECK_TARGET] 图形位置变化 {box} -> {current}，请重新 inspect。")
            if (node.IsEnabled and not node.IsOffscreen and selection.IsSelected
                    and uia.ControlsAreSame(node, uia.GetFocusedControl())):
                return
        raise PointerStop(f"[RECHECK_TARGET] 图形仍未聚焦，最后确认 {box}。")

    refocused = not selection.IsSelected or not uia.ControlsAreSame(node, uia.GetFocusedControl())
    if refocused:
        guard(owner, hwnd, (box[0]+box[2])//2, (box[1]+box[3])//2)
        if not selection.Select(waitTime=0):
            raise PointerStop("[ACTION_UNCERTAIN] 图形选择未确认，未移动。")
        owner.record_step_current()
    for _ in range(20):
        if selection.IsSelected and uia.ControlsAreSame(node, uia.GetFocusedControl()):
            break
        wait(0.015)
    if refocused:
        # A provider may report selection before focus settles, or open a pane.
        check()
        wait(.12)
        check()
        _check_viewport(node, original, (*target, target[0] + box[2] - box[0], target[1] + box[3] - box[1]))
    corrections = [0, 0]
    # Native controls may advance by a single screen pixel. This limit
    # applies only to verified movement, not arbitrary keyboard input.
    limit = min(480, sum(abs(a - b) for a, b in zip(original[:2], target)) + 32)
    for sent in range(limit + 1):
        check()
        if _at_target(box, original, target):
            wait(0.045)
            check()
            activity.update(hit={"x": box[0], "y": box[1], "pulse": False})
            return dict(verified="place", bounds=box, count=sent, method="arrows")
        if sent == limit:
            break
        axis = 0 if abs(target[0]-box[0]) > 2 else 1
        delta = target[axis] - box[axis]
        direction = (("left", "right"), ("up", "down"))[axis][delta > 0]
        if charge:
            charge(box)
        if _settle_graphic_hit(owner, hwnd, target, wait):
            check()
            guard(owner, hwnd, *target)
        activity.update(hit={"x": box[0], "y": box[1], "pulse": False})
        shortcut(direction)
        owner.record_step_current()
        for delay in (0, 0.004, 0.008, 0.016, 0.032, 0.05, 0.08, 0.12, 0.18):
            wait(delay)
            _settle_graphic_hit(owner, hwnd, target, wait)
            new = _box(node)
            if new != box:
                break
        shift = new[axis]-box[axis]
        if (shift * delta <= 0 or abs(shift) > abs(delta)+16
                or new[1-axis] != box[1-axis] or new[3-axis] != box[3-axis]
                # Each scaled edge may round independently. Bound the drift
                # against the original size, not only the previous frame.
                or abs(new[axis+2]-box[axis+2]-shift) > 2
                or abs(new[axis+2]-new[axis] - (original[axis+2]-original[axis])) > 2):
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
    initial = box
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
            # At fractional DPI the two moving edges can round independently.
            axis = 0 if dx else 1
            if (dist <= 0 or delta[1-axis] or delta[3-axis]
                    or abs(delta[axis+2] - delta[axis]) > 1
                    or abs((new[axis+2]-new[axis]) - (initial[axis+2]-initial[axis])) > 1
                    or not selection.IsSelected
                    or not uia.ControlsAreSame(node, uia.GetFocusedControl())):
                raise PointerStop(f"[ACTION_UNCERTAIN] 已发 {i+1} 次方向键，位移或焦点不符，停止并核对。")
            box = new
        except (PointerStop, EscapeAbortedError, ControlBlocked):
            raise
        except Exception as exc:
            raise PointerStop(f"[ACTION_UNCERTAIN] 第 {i+1} 次移动结果未知，禁止重放。") from exc
    return dict(verified="nudge", count=count, bounds=box)


def check_child_access(child):
    warning = input_warning(child)
    if warning:
        detail = warning.split("高权限窗口")[0].strip()
        raise PointerStop(f"[CHILD_ACCESS] {detail} 实际输入区域由其他权限进程管理。"
                          "未发送输入。不要重复点击、切窗、改用命令或自行提权。请用户检查目标会话。")


def console_at(hwnd, x, y):
    """Only route confirmed guest display children. Never infer a VM from its title."""
    if not hwnd:
        return 0
    try:
        child = win32gui.WindowFromPoint((x, y))
        if not child or win32gui.GetAncestor(child, 2) != hwnd:
            return 0
        cur = child
        for _ in range(8):
            cls = win32gui.GetClassName(cur).lower()
            if cls.startswith(("mksembedded", "mkswindow", "vmwaremks", "vmware-mks", "vboxconsole", "virtualconsole", "opwindow", "uimachineview")):
                import psutil
                if psutil.Process(_hwnd_pid(hwnd)).name().lower() in {
                    "vmware.exe", "vmplayer.exe", "virtualboxvm.exe", "vmconnect.exe"
                }:
                    return cur
            if cur == hwnd or cls in ("edit", "richedit20w", "combobox"):
                break
            cur = win32gui.GetParent(cur)
    except Exception:
        return 0
    return 0


def _guest_focus(console):
    import ctypes as ct
    from ctypes import wintypes as wt
    class Info(ct.Structure):
        _fields_ = [("size", wt.DWORD), ("flags", wt.DWORD), ("active", wt.HWND),
                    ("focus", wt.HWND), ("rest", wt.HWND * 4), ("rect", wt.RECT)]
    info = Info()
    info.size = ct.sizeof(info)
    if not ct.windll.user32.GetGUIThreadInfo(0, ct.byref(info)):
        return False
    return bool(info.focus and (info.focus == console or win32gui.IsChild(console, info.focus)))


def console_text(desktop, owner, hwnd, console, x, y, text, wait):
    # Guest clipboard integration may be disabled. Use the standard key ledger.
    from windows_mcp.desktop.service import _shortcut_to_vks
    if not isinstance(text, str) or not 1 <= len(text) <= 256 or not text.isascii() or not text.isprintable():
        raise PointerStop("[GUEST] Use 1-256 printable US ASCII characters. No keys sent.")
    shifted = dict(zip('~!@#$%^&*()_+{}|:"<>?', "`" + "1234567890-=[]\\;',./"))
    keys = [('shift+' + c.lower() if c.isupper() else 'shift+' + shifted[c] if c in shifted
             else 'space' if c == ' ' else c) for c in text]
    for key in keys:
        _shortcut_to_vks(key)
    if foreground() != hwnd or console_at(hwnd, x, y) != console:
        raise PointerStop("[FOCUS_CHANGED] VM surface changed.")
    transient_click(owner, hwnd, x, y, wait_after=0.12)
    for index, key in enumerate(keys):
        guard(owner, hwnd, x, y)
        if foreground() != hwnd or console_at(hwnd, x, y) != console or not _guest_focus(console):
            raise PointerStop(f"[GUEST_UNVERIFIED] Focus changed after {index} keys. Inspect before retry.")
        desktop.shortcut(key)
    _sleep_guard(wait)
    return f"[GUEST_UNVERIFIED] {len(keys)} keys sent. Check screenshot before continuing."
