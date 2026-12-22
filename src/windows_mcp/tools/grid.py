"""Excel input via the focused worksheet, using Windows accessibility and clipboard only."""

import ctypes
import math
import re
import time
from ctypes import wintypes


def grid_text(rows):
    if not isinstance(rows, list) or not rows or len(rows) > 1000:
        raise ValueError("paste_grid 需要 1–1000 行的二维数组 rows。")
    width = len(rows[0]) if isinstance(rows[0], list) else 0
    if not 1 <= width <= 256 or width * len(rows) > 10000:
        raise ValueError("paste_grid 每行 1–256 列，最多 10000 个单元格。")
    lines, length = [], 0
    for row in rows:
        if not isinstance(row, list) or len(row) != width:
            raise ValueError("paste_grid 的各行必须等宽。")
        cells = []
        for value in row:
            if type(value) not in (str, float, int, type(None)) or (
                type(value) is float and not math.isfinite(value)
            ):
                raise ValueError("单元格应为文字、数字或 null。")
            cell = "" if value is None else str(value)
            if len(cell) > 32767 or any(ord(c) < 32 for c in cell) or cell.startswith('"'):
                raise ValueError("单元格过长，或包含控制字符、起始双引号。")
            length += len(cell) + 2
            if length > 500000:
                raise ValueError("表格过大，请拆分区域。")
            cells.append(cell)
        lines.append("\t".join(cells))
    return "\r\n".join(lines)


class _ThreadInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("active", wintypes.HWND), ("focus", wintypes.HWND),
        ("capture", wintypes.HWND), ("menu", wintypes.HWND),
        ("move", wintypes.HWND), ("caret", wintypes.HWND),
        ("rect", wintypes.RECT),
    ]


_GRID_HOST_CLASS = "EXCEL7"


def worksheet(hwnd):
    import win32gui
    info = _ThreadInfo()
    info.size = ctypes.sizeof(info)
    if (ctypes.WinDLL("user32").GetGUIThreadInfo(0, ctypes.byref(info))
            and info.active == hwnd and info.focus and not info.menu
            and win32gui.GetClassName(hwnd) == "XLMAIN"
            and win32gui.GetClassName(info.focus) == _GRID_HOST_CLASS
            and win32gui.IsChild(hwnd, info.focus)):
        return info.focus
    return None


class GridUnavailable(RuntimeError):
    """A visible cell or sheet could not be verified. Never guess a coordinate."""


def address(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{1,3}[1-9][0-9]{0,6}", value):
        raise ValueError("使用单个 A1 格式单元格地址，例如 B3。")
    letters = value.upper().rstrip("0123456789")
    col = 0
    for char in letters:
        col = col * 26 + ord(char) - 64
    row = int(value[len(letters):])
    if row > 1048576 or col > 16384:
        raise ValueError("Excel 单元格地址超出范围。")
    return row, col


def selection_bounds(cell):
    parts = cell.split(":") if isinstance(cell, str) else [cell]
    if len(parts) > 2:
        raise ValueError("单元格区域应为 A1:D4。")
    top, left = address(parts[0])
    bottom, right = address(parts[-1])
    if bottom < top or right < left or bottom - top + right - left > 32:
        raise ValueError("单元格区域请从左上到右下，横纵合计最多扩选 32 步。")
    return bottom - top, right - left


def validate_select_target(cell):
    """校验 select_cell 目标：支持单格(A1)、单区域(A1:H50)以及逗号分隔多区域(A1:A7,G1:G7)。"""
    if not isinstance(cell, str) or not cell.strip():
        raise ValueError("select_cell 需要非空单元格地址或区域，例如 A1、A1:D4 或 A1:A7,G1:G7。")
    segments = [seg.strip() for seg in cell.split(",")]
    if not 1 <= len(segments) <= 8 or any(not seg for seg in segments):
        raise ValueError("多区域选区请用逗号分隔 1–8 段合法 A1 地址，例如 A1:A7,G1:G7。")
    for seg in segments:
        parts = seg.split(":")
        if len(parts) > 2:
            raise ValueError(f"单元格区域格式无效: {seg!r}。")
        top, left = address(parts[0])
        bottom, right = address(parts[-1])
        if bottom < top or right < left:
            raise ValueError("单元格区域请从左上到右下。")


def validate_grid_step(step):
    op = step["op"]
    common = {"op", "action", "window", "wait_after", "sheet"}
    if "sheet" in step and (not isinstance(step["sheet"], str) or not step["sheet"].strip()):
        raise ValueError("sheet 必须是非空的工作表名。")
    if op == "read_cells":
        cells = step.get("cells")
        if not isinstance(cells, list) or not 1 <= len(cells) <= 64:
            raise ValueError("read_cells 需要 1–64 个 cells 地址。")
        for cell in cells:
            address(cell)
        if len({c.upper() for c in cells}) != len(cells):
            raise ValueError("read_cells 地址重复，请去重。")
        common.update(("cells", "expected", "trim_display"))
        if "trim_display" in step and (type(step["trim_display"]) is not bool or "expected" not in step):
            raise ValueError("trim_display requires expected and a boolean")
        if "expected" in step:
            expected = step["expected"]
            if (not isinstance(expected, dict) or not expected or any(
                    not isinstance(k, str) or k not in {c.upper() for c in cells}
                    or not isinstance(v, str) or len(v) > 512 for k, v in expected.items())):
                raise ValueError("expected 需要已请求的大写地址和显示文本。")
    elif op == "select_cell":
        validate_select_target(step.get("cell"))
        common.add("cell")
    else:
        common.update(("rows", "start"))
        rows = step.get("rows")
        grid_text(rows)
        if "start" in step:
            r, c = address(step["start"])
            if r + len(rows) - 1 > 1048576 or c + len(rows[0]) - 1 > 16384:
                raise ValueError("粘贴区域超出工作表。")
    if set(step) - common:
        raise ValueError(f"{op} 含不支持的参数，请核对工具说明。")


def _locate(focused, expected, pattern):
    if focused is None or focused.ClassName != "XLSpreadsheetCell":
        raise GridUnavailable("未聚焦 Excel 单元格。")
    item = focused.GetPattern(pattern.GridItemPattern)
    grid = focused.GetParentControl()
    if not item or grid is None or grid.ClassName != "XLSpreadsheetGrid":
        raise GridUnavailable("无法确认表格。")
    parent = grid.GetParentControl()
    # ExcelGrid.Name can stay "Sheet1" after a rename or tab change.
    # The direct worksheet pane exposes the active tab as AutomationId.
    sheet = parent.AutomationId if parent is not None and parent.ClassName != "ExcelGrid" else None
    for _ in range(3):
        if parent is None or parent.ClassName == "ExcelGrid":
            break
        parent = parent.GetParentControl()
    if parent is None or parent.ClassName != "ExcelGrid":
        raise GridUnavailable("无法读取工作表名。")
    if not sheet or (expected and sheet.casefold() != expected.casefold()):
        raise GridUnavailable("工作表名称与预期不符。")
    plane = grid.GetPattern(pattern.GridPattern)
    if not plane:
        raise GridUnavailable("缺少 GridPattern。")
    try:
        row, col = address(focused.Name)
    except ValueError as exc:
        raise GridUnavailable("光标地址不可用。") from exc
    # Excel exposes the visible viewport, often including row and column headers.
    return sheet, plane, item.Row - row, item.Column - col


def _cell_name(row, column):
    letters = ""
    while column:
        column, offset = divmod(column - 1, 26)
        letters = chr(65 + offset) + letters
    return f"{letters}{row}"


def paste_targets(start, rows, last_row, last_col):
    """Read small blocks fully. For larger ones sample 16 cells including both ends."""
    top, left = address(start)
    if top + len(rows) > 1048577 or left + len(rows[0]) > 16385:
        raise GridUnavailable("粘贴区域超出工作表。")
    height = min(len(rows), last_row - top + 1)
    width = min(len(rows[0]), last_col - left + 1)
    if min(height, width) < 1:
        raise GridUnavailable("起始单元格不可见。")
    size = height * width
    complete = size == len(rows) * len(rows[0])
    offsets = range(size) if size <= (64 if complete else 32) else (i * (size - 1) // 15 for i in range(16))
    result = {}
    for offset in offsets:
        r, c = divmod(offset, width)
        result[_cell_name(top + r, left + c)] = rows[r][c]
    return result


def pending_cells(expected, before, after):
    """Only compare visible content. An unchanged formula result cannot prove a new formula."""
    from decimal import Decimal

    pending = []
    for cell, value in expected.items():
        actual = after.get(cell)
        text = "" if value is None else str(value)
        if text.startswith("="):
            if actual and actual != before[cell] and actual != text and not actual.startswith("#"):
                continue
        elif actual == text:
            continue
        elif type(value) in (float, int) and actual and re.fullmatch(r"[+-]?[0-9]+(?:[.][0-9]+)?", actual):
            if Decimal(actual) == Decimal(text):
                continue
        pending.append(cell)
    return pending


def _visible_anchor(focus, pid, sheet, check):
    """Resolve a visible worksheet without moving focus or clicking through drawings."""
    from windows_mcp import uia
    from windows_mcp.uia.enums import PatternId as P

    def children(node, cls):
        check()
        return [child for child in node.GetChildren()
                if child.ProcessId == pid and child.ClassName == cls and not child.IsOffscreen]

    root = uia.ControlFromHandle(focus)
    if root is None or root.ProcessId != pid or root.IsOffscreen:
        raise GridUnavailable("无法核实工作表窗口。")
    grids = []
    for book in children(root, "ExcelGrid"):
        for pane in children(book, ""):
            if not sheet or (pane.AutomationId or "").casefold() == sheet.casefold():
                grids.extend(children(pane, "XLSpreadsheetGrid"))
    if len(grids) != 1:
        raise GridUnavailable("未找到唯一的可见工作表区域。")
    plane = grids[0].GetPattern(P.GridPattern)
    if not plane or min(plane.RowCount, plane.ColumnCount) < 2:
        raise GridUnavailable("工作表可见区域不可用。")
    check()
    # Index 0 can be a header. Use the actual item address to resolve scrolling.
    anchor = plane.GetItem(1, 1)
    if (anchor is None or anchor.ProcessId != pid or anchor.ClassName != "XLSpreadsheetCell"
            or anchor.IsOffscreen or anchor.IsPassword
            or not uia.ControlsAreSame(anchor.GetParentControl(), grids[0])):
        raise GridUnavailable("无法确认工作表可见单元格。")
    return anchor


def _drawing_group(node, drawing, same):
    """Recognize the direct non-editable group of the original drawing only."""
    if (getattr(node, "ControlTypeName", None) != "GroupControl"
            or node.NativeWindowHandle or node.IsOffscreen or node.IsPassword
            or not node.IsEnabled or node.ProcessId != drawing.ProcessId):
        return False
    parent = node.GetParentControl()
    return bool(parent and same(parent, drawing))


def _focus_container(node, host, root):
    """A provider may briefly report the native parent of the active host.
    Only accept a non-editable container on its verified ancestor chain.
    This is never evidence for typing, only for resolving a fresh selection.
    """
    import win32gui
    handle = getattr(node, "NativeWindowHandle", 0)
    return bool(handle and handle != root
                and node.ControlTypeName in ("PaneControl", "CustomControl", "GroupControl")
                and node.IsEnabled and not node.IsOffscreen and not node.IsPassword
                and win32gui.IsChild(root, handle)
                and (handle == host or win32gui.IsChild(handle, host)))


def _visible_host(hwnd, pid):
    """Only a unique, visible, enabled child of the active root; no focus change."""
    import win32gui
    import win32process

    info = _ThreadInfo()
    info.size = ctypes.sizeof(info)
    if (not ctypes.WinDLL("user32").GetGUIThreadInfo(0, ctypes.byref(info))
            or info.active != hwnd or info.menu or info.capture
            or not win32gui.IsWindowEnabled(hwnd)):
        return None
    hits = []

    def collect(child, _):
        if (win32gui.GetClassName(child) == _GRID_HOST_CLASS and win32gui.IsWindowVisible(child)
                and win32gui.IsWindowEnabled(child)
                and win32process.GetWindowThreadProcessId(child)[1] == pid):
            hits.append(child)
        return True

    try:
        win32gui.EnumChildWindows(hwnd, collect, None)
    except Exception:
        return None
    return hits[0] if len(hits) == 1 else None


def grid_action(step, hwnd, check, mark, *, probe_rows=None, extend=None, leave_graphic=None):
    """Read displayed cell values or select a visible cell, without the system pointer."""
    import win32process
    from windows_mcp import uia
    from windows_mcp.uia.enums import PatternId as P

    expected = step.get("sheet")
    select = probe_rows is None and step["op"] != "read_cells"
    cell = step.get("cell") or step.get("start")
    end_cell = None
    if select and cell and ":" in cell:
        down, right = selection_bounds(cell)
        cell, end_cell = cell.upper().split(":")
        if not extend:
            raise GridUnavailable("缺少扩选操作。")
    targets = ([cell] if cell else []) if select else step.get("cells", [])
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    focus = None
    passive = None
    confirmed_sheet = expected

    def guard():
        check()
        cur = worksheet(hwnd)
        if passive:
            if cur not in (None, passive) or _visible_host(hwnd, pid) != passive:
                raise GridUnavailable("只读区域已变化。")
            return
        if cur == focus:
            return
        # A redraw can also interrupt selection confirmation. Only wait for
        # the original host, checking the foreground and interaction on every poll.
        if cur is None and focus:
            grace_until = time.monotonic() + 0.25
            while time.monotonic() < grace_until:
                time.sleep(0.025)
                check()
                cur = worksheet(hwnd)
                if cur == focus:
                    live = uia.GetFocusedControl()
                    if live is None or live.ProcessId != pid:
                        break
                    _locate(live, confirmed_sheet, P)
                    return
                if cur is not None:
                    break
        raise GridUnavailable("工作表焦点已变化。")

    def current():
        guard()
        node = uia.GetFocusedControl()
        if node is None or node.ProcessId != pid:
            raise GridUnavailable("焦点不属于目标 Excel。")
        return node

    def selected_graphic(node):
        # Only an explicit selection can leave a selected drawing. Never
        # use an arbitrary focused child to authorize data entry.
        if (not select or step["op"] != "select_cell" or not expected
                or getattr(node, "ControlTypeName", None) != "ImageControl"
                or node.IsPassword or node.IsOffscreen or not node.IsEnabled):
            return False
        selection = node.GetPattern(P.SelectionItemPattern)
        if not selection or not selection.IsSelected:
            return False
        parent = node
        for _ in range(12):
            parent = parent.GetParentControl()
            if not parent or parent.ProcessId != pid or parent.IsOffscreen:
                return False
            if parent.NativeWindowHandle:
                return parent.NativeWindowHandle == focus
        return False

    drawing = None

    def read_anchor():
        nonlocal drawing
        drawing = None
        if passive:
            guard()
            return _visible_anchor(passive, pid, expected, guard)
        node = current()
        if selected_graphic(node):
            drawing = node
            node = _visible_anchor(focus, pid, expected, guard)
        elif (step["op"] == "read_cells" and probe_rows is None
                and node.ClassName != "XLSpreadsheetCell"):
            node = _visible_anchor(focus, pid, expected, guard)
        return node

    # Poll only the read-only precondition during a page/menu change, never a sent action.
    # Also wait briefly for worksheet(hwnd) itself instead of failing at 0ms during focus recovery.
    deadline = time.monotonic() + (0.65 if expected else 0.45)
    while True:
        check()
        try:
            focus = worksheet(hwnd)
            passive = None
            if not focus and step["op"] == "read_cells" and probe_rows is None:
                passive = _visible_host(hwnd, pid)
            if not focus and not passive:
                raise GridUnavailable("需要 Excel 工作表焦点。")
            active = read_anchor()
            sheet, plane, dr, dc = _locate(active, expected, P)
            confirmed_sheet = sheet
            break
        except GridUnavailable:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.035)
    if probe_rows is not None:
        anchor = active.Name.upper()
        if cell and anchor != cell.upper():
            raise GridUnavailable("粘贴前选区已变。")
        selection = active.GetPattern(P.SelectionItemPattern)
        if not selection or not selection.IsSelected:
            raise GridUnavailable("无法确认起点处于选中状态。")
        targets = paste_targets(anchor, probe_rows, plane.RowCount - dr - 1, plane.ColumnCount - dc - 1)
    def visible(name):
        guard()
        row, col = address(name)
        if not (0 <= row + dr < plane.RowCount and 0 <= col + dc < plane.ColumnCount):
            raise GridUnavailable(f"{name} 不在可见区域，请先定位。")
        node = plane.GetItem(row + dr, col + dc)
        if (node is None or node.ProcessId != pid or node.ClassName != "XLSpreadsheetCell"
                or node.Name.upper() != name or node.IsOffscreen or node.IsPassword):
            raise GridUnavailable(f"{name} 的可见地址无法核实。")
        return node

    if end_cell and not visible(end_cell).GetPattern(P.SelectionItemPattern):
        raise GridUnavailable("无法确认区域终点。")
    values = {}
    for offset, name in enumerate(targets):
        if offset and offset % 16 == 0 and not select:
            guard()
            _, _, row_offset, col_offset = _locate(read_anchor(), sheet, P)
            if (row_offset, col_offset) != (dr, dc):
                raise GridUnavailable("分段读取时区域已变化，结果作废。")
        name = name.upper()
        node = visible(name)
        if select:
            action = node.GetPattern(P.SelectionItemPattern)
            if not action:
                raise GridUnavailable("单元格不支持原生选择。")

            from_drawing = drawing is not None
            # Some hosts update SelectionItem while keeping keyboard focus
            # on the drawing. Exit only a confirmed non-editing selection,
            # once, and rebuild the grid from live focus before selecting.
            if drawing is not None and leave_graphic is not None:
                live = current()
                if not uia.ControlsAreSame(drawing, live) or not selected_graphic(live):
                    raise GridUnavailable("图形焦点已变化，未切换选区。")
                leave_graphic()
                left_group = None
                changed_at = time.monotonic()
                until = changed_at + 0.5
                while True:
                    live = current()
                    if live.ClassName == "XLSpreadsheetCell":
                        _, plane, dr, dc = _locate(live, sheet, P)
                        break
                    if not uia.ControlsAreSame(live, drawing):
                        # Leaving a selected subpart can reveal the container
                        # group inside the same image. Exit that distinct level
                        # once, never repeat Escape on an unchanged target.
                        if left_group is None and _drawing_group(live, drawing, uia.ControlsAreSame):
                            # A transient subpart is not sufficient evidence
                            # for sending a second key. Sample it after redraw.
                            if time.monotonic() - changed_at < 0.18:
                                time.sleep(0.025)
                                continue
                            again = current()
                            if (not uia.ControlsAreSame(again, live)
                                    or not _drawing_group(again, drawing, uia.ControlsAreSame)):
                                raise GridUnavailable("图形子层焦点不稳定，未输入。")
                            left_group = again
                            leave_graphic()
                            changed_at = time.monotonic()
                            until = changed_at + 0.5
                            continue
                        # Selection and focus can disagree after a group is
                        # dismissed. Re-resolve exactly one native selection.
                        # No further keys until its final focus is confirmed.
                        def authorized_container(node):
                            return (_focus_container(node, focus, hwnd)
                                    or (left_group is not None
                                        and uia.ControlsAreSame(node, left_group)
                                        and _drawing_group(node, drawing, uia.ControlsAreSame)))

                        if not authorized_container(live):
                            raise GridUnavailable("退出图形选择后焦点变化，未输入。")
                        if left_group is not None and time.monotonic() - changed_at < 0.32:
                            time.sleep(0.025)
                            continue
                        # Reacquire the named sheet from the original host.
                        # Do not send a second shortcut, click, or text.
                        anchor = _visible_anchor(focus, pid, sheet, guard)
                        _, plane, dr, dc = _locate(anchor, sheet, P)
                        now = current()
                        if now.ClassName == "XLSpreadsheetCell":
                            _, plane, dr, dc = _locate(now, sheet, P)
                        elif not uia.ControlsAreSame(live, now) or not authorized_container(now):
                            raise GridUnavailable("退出图形选择后焦点再次变化，未输入。")
                        break
                    # Some providers keep the drawing as the focused object
                    # until a cell is explicitly selected. Re-resolve only
                    # the named visible grid. Nothing is typed or replayed.
                    if time.monotonic() >= until:
                        anchor = _visible_anchor(focus, pid, sheet, guard)
                        _, plane, dr, dc = _locate(anchor, sheet, P)
                        if not uia.ControlsAreSame(current(), drawing):
                            raise GridUnavailable("退出图形选择后焦点变化，未输入。")
                        break
                    time.sleep(0.025)
                drawing = None
                node = visible(name)
                action = node.GetPattern(P.SelectionItemPattern)
                if not action or (end_cell and not visible(end_cell).GetPattern(P.SelectionItemPattern)):
                    raise GridUnavailable("退出图形后无法确认目标区域。")

            def select_anchor():
                nonlocal drawing
                guard()
                if drawing is not None:
                    live = current()
                    if not uia.ControlsAreSame(drawing, live) or not selected_graphic(live):
                        raise GridUnavailable("图形焦点已变化，未切换选区。")
                    drawing = None
                mark(node)
                if not action.Select(waitTime=0):
                    raise GridUnavailable("选择结果不确定，请核对。")
                until = time.monotonic() + (0.95 if from_drawing else 0.35)
                while True:
                    active = current()
                    if (active.ClassName == "XLSpreadsheetCell"
                            and active.Name.upper() == name and action.IsSelected):
                        if from_drawing and not uia.ControlsAreSame(active, node):
                            raise GridUnavailable("选区地址相同但焦点对象不同，未输入。")
                        return
                    if time.monotonic() >= until:
                        raise GridUnavailable("无法确认选择，未继续输入。")
                    time.sleep(0.025)

            select_anchor()
            if end_cell:
                # Rebuild only a confirmed short selection, once. Never extend
                # an uncertain selection, repeat a write, or cross a changed view.
                for attempt in range(2):
                    for direction in ["right"] * right + ["down"] * down:
                        guard()
                        extend("shift+" + direction)
                    confirmed = False
                    until = time.monotonic() + 0.4
                    while True:
                        focused = current()
                        _, _, live_dr, live_dc = _locate(focused, sheet, P)
                        if (live_dr, live_dc) != (dr, dc):
                            raise GridUnavailable("扩选期间视区变化。")
                        first = visible(name).GetPattern(P.SelectionItemPattern)
                        last = visible(end_cell).GetPattern(P.SelectionItemPattern)
                        if first.IsSelected and last.IsSelected:
                            confirmed = True
                            break
                        if time.monotonic() >= until:
                            if (attempt or focused.Name.upper() != name or not first.IsSelected
                                    or last.IsSelected or not uia.ControlsAreSame(node, visible(name))):
                                raise GridUnavailable("无法确认区域两端已选中，请先检查选区，勿重复扩选。")
                            select_anchor()
                            guard()
                            if visible(end_cell).GetPattern(P.SelectionItemPattern).IsSelected:
                                raise GridUnavailable("无法确认重置选区。")
                            break
                        time.sleep(0.025)
                    if confirmed:
                        break
        else:
            value = node.GetPattern(P.ValuePattern)
            if not value:
                raise GridUnavailable(f"无法读取 {name}。")
            raw = value.Value
            if raw is None or len(raw) > 512:
                raise GridUnavailable(f"{name} 无值或内容过长，请局部核对。")
            values[name] = raw
    active = read_anchor()
    _, _, end_dr, end_dc = _locate(active, sheet, P)
    guard()
    if not select and (end_dr, end_dc) != (dr, dc):
        raise GridUnavailable("读取期间可见区域变化，请重新核对。")
    if probe_rows is not None:
        if active.Name.upper() != anchor or not selection.IsSelected:
            raise GridUnavailable("粘贴前选区已变。")
        return sheet, targets, values
    return sheet, values
