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


def worksheet(hwnd):
    import win32gui
    info = _ThreadInfo()
    info.size = ctypes.sizeof(info)
    if (ctypes.WinDLL("user32").GetGUIThreadInfo(0, ctypes.byref(info))
            and info.active == hwnd and info.focus and not info.menu
            and win32gui.GetClassName(hwnd) == "XLMAIN"
            and win32gui.GetClassName(info.focus) == "EXCEL7"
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


def validate_grid_step(step):
    op = step["op"]
    common = {"op", "action", "window", "wait_after", "sheet"}
    if "sheet" in step and (not isinstance(step["sheet"], str) or not step["sheet"].strip()):
        raise ValueError("sheet 必须是非空的工作表名。")
    if op == "read_cells":
        cells = step.get("cells")
        if not isinstance(cells, list) or not 1 <= len(cells) <= 16:
            raise ValueError("read_cells 需要 1–16 个 cells 地址。")
        for cell in cells:
            address(cell)
        common.add("cells")
    elif op == "select_cell":
        selection_bounds(step.get("cell"))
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
    offsets = range(size) if size <= 32 else (i * (size - 1) // 15 for i in range(16))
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
    """Resolve a visible worksheet independently of chart selection, for reads only."""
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
            if (pane.AutomationId or "").casefold() == sheet.casefold():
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


def grid_action(step, hwnd, check, mark, *, probe_rows=None, extend=None):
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

    def guard(*, settle: bool = False):
        check()
        cur = worksheet(hwnd)
        if cur == focus:
            return
        # 仅在纯只读校验阶段对瞬态重绘（cur 为 None）做极短容错；换到其他非空焦点仍立刻中止
        if settle and cur is None:
            grace_until = time.monotonic() + 0.25
            while time.monotonic() < grace_until:
                time.sleep(0.025)
                check()
                cur = worksheet(hwnd)
                if cur == focus:
                    return
                if cur is not None:
                    break
        raise GridUnavailable("工作表焦点已变化。")

    def current():
        guard(settle=not select)
        node = uia.GetFocusedControl()
        if node is None or node.ProcessId != pid:
            raise GridUnavailable("焦点不属于目标 Excel。")
        return node

    def read_anchor():
        node = current()
        if (step["op"] == "read_cells" and expected and probe_rows is None
                and node.ClassName != "XLSpreadsheetCell"):
            node = _visible_anchor(focus, pid, expected, guard)
        return node

    # Poll only the read-only precondition during a page/menu change, never a sent action.
    # Also wait briefly for worksheet(hwnd) itself instead of failing at 0ms during focus recovery.
    deadline = time.monotonic() + (0.65 if expected else 0.35)
    while True:
        check()
        try:
            focus = worksheet(hwnd)
            if not focus:
                raise GridUnavailable("需要 Excel 工作表焦点。")
            active = read_anchor()
            sheet, plane, dr, dc = _locate(active, expected, P)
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
        guard(settle=not select)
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
    for name in targets:
        name = name.upper()
        node = visible(name)
        if select:
            action = node.GetPattern(P.SelectionItemPattern)
            if not action:
                raise GridUnavailable("单元格不支持原生选择。")
            guard()
            mark(node)
            if not action.Select(waitTime=0):
                raise GridUnavailable("选择结果不确定，请核对。")
            until = time.monotonic() + 0.35
            while True:
                active = current()
                if active.Name.upper() == name and action.IsSelected:
                    break
                if time.monotonic() >= until:
                    raise GridUnavailable("无法确认选择，未继续输入。")
                time.sleep(0.025)
            if end_cell:
                for direction in ["right"] * right + ["down"] * down:
                    guard()
                    extend("shift+" + direction)
                # Re-read the live endpoints, not a cached selection.
                until = time.monotonic() + 0.35
                while True:
                    _locate(current(), sheet, P)
                    if all(visible(key).GetPattern(P.SelectionItemPattern).IsSelected
                           for key in (name, end_cell)):
                        break
                    if time.monotonic() >= until:
                        raise GridUnavailable("无法确认区域两端已选中，请先检查选区，勿重复扩选。")
                    time.sleep(0.025)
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
    guard(settle=not select)
    if not select and (end_dr, end_dc) != (dr, dc):
        raise GridUnavailable("读取期间可见区域变化，请重新核对。")
    if probe_rows is not None:
        if active.Name.upper() != anchor or not selection.IsSelected:
            raise GridUnavailable("粘贴前选区已变。")
        return sheet, targets, values
    return sheet, values
