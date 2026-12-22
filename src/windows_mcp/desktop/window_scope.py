"""Recognise transient windows by ownership, never by process name alone."""
import win32con
import win32gui
import win32process

from windows_mcp import uia


def owned_by(root, child):
    if not root or not child or root == child:
        return False
    try:
        pid = win32process.GetWindowThreadProcessId(root)[1]
        if (not pid or not win32gui.IsWindowVisible(root)
                or not win32gui.IsWindowVisible(child) or not win32gui.IsWindowEnabled(child)):
            return False
        for _ in range(8):
            if win32process.GetWindowThreadProcessId(child)[1] != pid:
                return False
            child = win32gui.GetWindow(child, win32con.GW_OWNER)
            if not child:
                return False
            if child == root:
                return True
    except Exception:
        pass
    return False


def menu_of(root, child):
    """No implicit transition into a dialog, a sibling document or a tool window."""
    if not owned_by(root, child):
        return False
    try:
        if not win32gui.IsWindowEnabled(root):
            return False
        if win32process.GetWindowThreadProcessId(root) != win32process.GetWindowThreadProcessId(child):
            return False
        cls = win32gui.GetClassName(child)
        if cls == "#32768":
            return True
        style = win32gui.GetWindowLong(child, win32con.GWL_STYLE)
        if cls == "#32770" or not style & win32con.WS_POPUP or style & win32con.WS_CAPTION:
            return False
        # 复杂菜单、颜色选择器、浮动工具栏在 Office/WinUI/Qt 中可能表现为无标题弹出 Pane/List/Custom/DataGrid
        if (win32gui.GetWindowText(child) or "").strip():
            return False
        node = uia.ControlFromHandle(child)
        return bool(node and node.ControlType in (
            uia.ControlType.MenuControl,
            uia.ControlType.ToolBarControl,
            uia.ControlType.PaneControl,
            uia.ControlType.ListControl,
            uia.ControlType.DataGridControl,
            uia.ControlType.TableControl,
            uia.ControlType.CustomControl,
        ))
    except Exception:
        return False


def owned_list_window(root, child):
    """Borderless list hosts without WS_POPUP. Never authorize keyboard input."""
    if not owned_by(root, child):
        return False
    try:
        if (not win32gui.IsWindowEnabled(root)
                or win32gui.GetWindow(child, win32con.GW_OWNER) != root
                or win32process.GetWindowThreadProcessId(root) != win32process.GetWindowThreadProcessId(child)
                or win32gui.GetWindowLong(child, win32con.GWL_STYLE) & win32con.WS_CAPTION
                or win32gui.GetWindowText(child) or win32gui.GetClassName(child) == "#32770"):
            return False
        node = uia.ControlFromHandle(child)
        if node.ControlTypeName != "WindowControl":
            return False
        children = node.GetChildren()
        return len(children) == 1 and children[0].ControlTypeName == "ListControl"
    except Exception:
        return False


def surface_title(hwnd):
    try:
        return win32gui.GetWindowText(hwnd)[:100]
    except Exception:
        return ""


def popup_hit(root, active, x, y):
    """Only the active owned popup or a popup it owns, never the underlying document."""
    try:
        if not owned_by(root, active) or win32gui.GetForegroundWindow() != active:
            return None
        hit = win32gui.WindowFromPoint((x, y))
        if not hit or not win32gui.IsWindowEnabled(hit):
            return None
        surface = win32gui.GetAncestor(hit, win32con.GA_ROOT)
        if surface != active and not owned_by(active, surface):
            return None
        pid = win32process.GetWindowThreadProcessId(hit)[1]
        if pid != win32process.GetWindowThreadProcessId(root)[1]:
            return None
        return surface, pid
    except Exception:
        return None


def activation_target(root):
    """Choose the last active owned modal only when a disabled root cannot activate."""
    try:
        if win32gui.IsWindowEnabled(root):
            return root
        import ctypes
        from ctypes import wintypes

        last = ctypes.WinDLL("user32").GetLastActivePopup
        last.argtypes = [wintypes.HWND]
        last.restype = wintypes.HWND
        # GW_ENABLEDPOPUP may be a non-activating tip above the actual
        # modal. Walk back to the enabled dialog blocking its owner.
        for child in (last(root), win32gui.GetWindow(root, 6)):
            for _ in range(8):
                if not child or child == root:
                    break
                parent = win32gui.GetWindow(child, win32con.GW_OWNER)
                if not parent:
                    break
                if (not win32gui.IsWindowEnabled(parent) and owned_by(root, child)
                        and not win32gui.GetWindowLong(child, win32con.GWL_EXSTYLE) & 0x08000000):
                    return child
                child = parent
    except Exception:
        pass
    return root


def dialog_parent(hwnd):
    """Remember the direct owner before invoking a button that can close a dialog."""
    try:
        owner = win32gui.GetWindow(hwnd, win32con.GW_OWNER)
        if (owner and owned_by(owner, hwnd) and not win32gui.IsWindowEnabled(owner)
                and win32process.GetWindowThreadProcessId(owner) == win32process.GetWindowThreadProcessId(hwnd)):
            title = surface_title(owner)
            if title and title == win32gui.GetWindowText(owner):
                return hwnd, owner, title, win32process.GetWindowThreadProcessId(owner)
    except Exception:
        pass
    return None


def returned_to_owner(saved, active):
    child, owner, title, identity = saved
    try:
        return (active == owner and not win32gui.IsWindow(child)
                and win32process.GetWindowThreadProcessId(owner) == identity
                and win32gui.IsWindowEnabled(owner) and win32gui.IsWindowVisible(owner)
                and not win32gui.IsIconic(owner) and win32gui.GetWindowText(owner) == title)
    except Exception:
        return False


def passive_menu(root, hwnd):
    """Only dismiss a verified, untitled menu or floating toolbar after selection."""
    if not menu_of(root, hwnd) or surface_title(hwnd):
        return False
    try:
        node = uia.ControlFromHandle(hwnd)
        focus = uia.GetFocusedControl()
        if (not node or not focus or focus.ProcessId != win32process.GetWindowThreadProcessId(root)[1]
                or focus.ControlTypeName in ("EditControl", "ComboBoxControl", "DocumentControl", "SpinnerControl")):
            return False
        if node.ControlTypeName in ("MenuControl", "ToolBarControl"):
            return True
        if node.ControlTypeName not in ("PaneControl", "CustomControl"):
            return False
        return any(c.ControlTypeName in ("ToolBarControl", "MenuControl") and not c.IsOffscreen
                   for c in node.GetChildren()[:16])
    except Exception:
        return False
