"""Excel input via the focused worksheet, without workbook or COM access."""

import ctypes
import math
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
