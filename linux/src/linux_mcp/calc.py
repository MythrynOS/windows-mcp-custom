"""LibreOffice Calc 表格动作（Linux 版，v1.6.2）。

通过 Calc 的 Name Box（Ctrl+Shift+F5）定位单元格/区域，用系统剪贴板读写
TSV 数据；不依赖 UNO 或文件格式解析，直接操作当前可见工作簿。

边界：
- 仅支持 LibreOffice Calc 主窗口；需要窗口已打开且无阻塞模态对话框
  （首次操作某窗口会做一次无害的 Ctrl+H 就绪探测并自动关闭 Find and Replace，
  同时关闭启动时可能延迟出现的 Tip of the Day 非模态提示，避免抢焦点）。
- 单区域（A1 或 A1:D4），不支持逗号分隔的多区域；sheet 名支持空格/引号
  （自动使用 'Sheet Name'.A1 语法）。
- read_cells 返回与请求区域同形状的二维数组（缺失的空单元格用 "" 补齐）。
- paste_grid 会通过 Ctrl+V 粘贴 TSV；若 Calc 弹出 Text Import 对话框，
  自动按 Return 接受默认选项（Tab 分隔/UTF-8）。读回值为显示值，不校验公式原文。
- 会保存并尽量恢复原文本剪贴板；非文本剪贴板无法恢复。
"""

from __future__ import annotations

import builtins
import csv
import io
import os
import re
import time

from . import clipboard, dstate, input as inp, user_activity

_MAX_ROWS = 1000
_MAX_COLS = 256
_MAX_CELLS = 10000
_MAX_READ_BBOX = 2000
_MAX_VERIFY_FULL = 500
_CELL_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})$")
_RANGE_RE = re.compile(
    r"^\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})"
    r"(?::\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6}))?$")
_SHEET_REF_RE = re.compile(r"^\$?('(?:[^']|'')*'|[^.:$]+)\.(.+)$")
_PREPARED_WINDOWS: set[str] = set()
_STARTUP_TIMEOUT_S = 10.0


def _coop_error() -> dict | None:
    try:
        if user_activity.watcher.should_yield():
            return {
                "ok": False,
                "error": "[USER_INTERRUPTED] 检测到用户正在使用物理键鼠，已停止表格操作并让出控制权；"
                         "不要重试/重放，等用户空闲后再继续。",
                "aborted": True, "abort_reason": "user_interrupted",
                "user_interrupted": True,
            }
    except Exception:
        pass
    return None


def _user_interrupted(msg: str) -> dict:
    return {"ok": False, "error": msg or "[USER_INTERRUPTED]", "aborted": True,
            "abort_reason": "user_interrupted", "user_interrupted": True}


def _col_num(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n


def _col_letters(n: int) -> str:
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def _parse_cell(spec: str) -> tuple[int, int, str]:
    m = _CELL_RE.match(str(spec or "").strip())
    if not m:
        raise ValueError(f"无效单元格地址: {spec!r}（示例 A1）")
    col = _col_num(m.group(1))
    row = int(m.group(2))
    if col > 16384 or row > 1048576:
        raise ValueError(f"单元格地址超出范围: {spec!r}")
    return row, col, f"{_col_letters(col)}{row}"


def _parse_range(spec: str) -> tuple[int, int, int, int, str]:
    m = _RANGE_RE.match(str(spec or "").strip())
    if not m:
        raise ValueError(f"无效单元格地址/区域: {spec!r}（示例 A1、A1:D4）")
    c1, r1 = _col_num(m.group(1)), int(m.group(2))
    if m.group(3):
        c2, r2 = _col_num(m.group(3)), int(m.group(4))
    else:
        c2, r2 = c1, r1
    if max(c1, c2) > 16384 or max(r1, r2) > 1048576:
        raise ValueError(f"区域超出范围: {spec!r}")
    r1, r2 = min(r1, r2), max(r1, r2)
    c1, c2 = min(c1, c2), max(c1, c2)
    norm = f"{_col_letters(c1)}{r1}"
    if (r1, c1) != (r2, c2):
        norm += f":{_col_letters(c2)}{r2}"
    return r1, c1, r2, c2, norm


def _clean_sheet(sheet: str) -> str:
    s = str(sheet or "").strip()
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        s = s[1:-1].replace("''", "'")
    if not s:
        raise ValueError("sheet 名称不能为空")
    if len(s) > 100:
        raise ValueError("sheet 名称过长")
    if any(ord(ch) < 32 for ch in s):
        raise ValueError("sheet 名称含控制字符")
    return s


def _quote_sheet(sheet: str) -> str:
    s = _clean_sheet(sheet)
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s):
        return s
    return "'" + s.replace("'", "''") + "'"


def _split_sheet(spec: str, sheet: str | None) -> tuple[str | None, str]:
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("需要非空单元格地址或区域")
    if sheet is not None:
        return _clean_sheet(sheet), raw
    if "!" in raw:
        left, right = raw.rsplit("!", 1)
        return _clean_sheet(left), right.strip()
    m = _SHEET_REF_RE.match(raw)
    if m and _RANGE_RE.match(m.group(2).strip()):
        return _clean_sheet(m.group(1)), m.group(2).strip()
    return None, raw


def normalize_ref(spec: str, sheet: str | None = None) -> dict:
    """解析 A1 / A1:D4 / Sheet2.A1 / 'My Sheet'.A1，返回归一化引用。"""
    sh, raw = _split_sheet(spec, sheet)
    r1, c1, r2, c2, norm = _parse_range(raw)
    full = f"{_quote_sheet(sh)}.{norm}" if sh else norm
    return {"sheet": sh, "range": norm, "full": full,
            "r1": r1, "c1": c1, "r2": r2, "c2": c2,
            "rows": r2 - r1 + 1, "cols": c2 - c1 + 1}


def normalize_cell(spec: str, sheet: str | None = None) -> dict:
    info = normalize_ref(spec, sheet)
    if info["rows"] != 1 or info["cols"] != 1:
        raise ValueError(f"需要单个单元格地址（收到区域 {info['range']!r}）")
    info["cell"] = info["range"]
    return info


def _format_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    raise ValueError(f"rows 单元格只支持 str/int/float/bool/None，收到 {type(value).__name__}")


def _validate_rows(rows, pad_rows: bool = False) -> tuple[list[list[str]], int, int]:
    if not isinstance(rows, (list, tuple)) or not rows:
        raise ValueError("paste_grid 需要 1–1000 行的二维数组 rows")
    if len(rows) > _MAX_ROWS:
        raise ValueError(f"paste_grid 最多 {_MAX_ROWS} 行（当前 {len(rows)} 行）")
    parsed: list[list[str]] = []
    widths = set()
    for i, row in enumerate(rows):
        if not isinstance(row, (list, tuple)):
            raise ValueError(f"rows[{i}] 必须是数组")
        if not row or len(row) > _MAX_COLS:
            raise ValueError(f"rows[{i}] 需要 1–{_MAX_COLS} 列")
        vals = []
        for j, v in enumerate(row):
            s = _format_cell(v)
            if any(ch in s for ch in ("\t", "\r", "\n", "\x00")):
                raise ValueError(f"rows[{i}][{j}] 含制表符/换行/NUL，无法安全写入 TSV")
            vals.append(s)
        widths.add(len(vals))
        parsed.append(vals)
    if len(widths) > 1:
        if not pad_rows:
            raise ValueError("paste_grid 的各行必须等宽；如需空白补齐请传 pad_rows=true")
        width = max(widths)
        parsed = [r + [""] * (width - len(r)) for r in parsed]
    else:
        width = len(parsed[0])
    total = len(parsed) * width
    if total > _MAX_CELLS:
        raise ValueError(f"paste_grid 最多 {_MAX_CELLS} 个单元格（当前 {total}）")
    return parsed, len(parsed), width


def _build_tsv(rows: list[list[str]]) -> str:
    return "\n".join("\t".join(r) for r in rows)


def _parse_tsv(text: str) -> list[list[str]]:
    if text is None:
        return [[""]]
    if text == "":
        return [[""]]
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter="\t"))
    except Exception:
        rows = [ln.split("\t") for ln in text.splitlines()]
    if not rows:
        return [[""]]
    if len(rows) > 1 and rows[-1] == [""]:
        rows.pop()
    return rows


def _fit_grid(rows: list[list[str]], nrows: int, ncols: int) -> list[list[str]]:
    """把 Calc 剪贴板读回的 TSV 网格补齐/裁剪到请求区域形状（空单元格为 ""）。"""
    return [[(rows[r][c] if r < len(rows) and c < len(rows[r]) else "")
             for c in builtins.range(ncols)] for r in builtins.range(nrows)]


def _cell_match(expected: str, actual: str) -> bool:
    exp = str(expected)
    act = str(actual)
    if exp.startswith("="):
        return bool(act.strip()) and not act.lstrip().startswith("#")
    if exp == act:
        return True
    if exp.strip().upper() in ("TRUE", "FALSE") and act.strip().upper() == exp.strip().upper():
        return True
    if exp.strip() and act.strip():
        try:
            if abs(float(exp) - float(act)) < 1e-9:
                return True
        except ValueError:
            pass
    return False


def compare_grid(expected: list[list[str]], actual: list[list[str]],
                 full_limit: int = _MAX_VERIFY_FULL) -> dict:
    """比较期望与读回网格；大表抽样 16 格；公式只核对非空且非错误显示。"""
    nrows = len(expected)
    ncols = len(expected[0]) if nrows else 0
    total = nrows * ncols
    if total <= full_limit:
        coords = [(r, c) for r in range(nrows) for c in range(ncols)]
        mode = "display"
    else:
        n = 16
        idxs = sorted({round(i * (total - 1) / (n - 1)) for i in range(n)})
        coords = [divmod(k, ncols) for k in idxs]
        mode = "sample"
    mismatches: list[dict] = []
    formula_cells = 0
    for r, c in coords:
        exp = expected[r][c]
        row = actual[r] if r < len(actual) else []
        act = row[c] if c < len(row) else ""
        if exp.startswith("="):
            formula_cells += 1
        if not _cell_match(exp, act):
            mismatches.append({
                "cell": f"{_col_letters(c + 1)}{r + 1}",
                "expected": exp[:120], "actual": act[:120],
            })
    return {"ok": not mismatches, "mode": mode, "checked": len(coords),
            "total": total, "formula_cells": formula_cells,
            "mismatches": mismatches[:20]}


def _dialog_titles() -> list[str]:
    try:
        st = dstate.state(max_windows=30)
    except Exception:
        return []
    out: list[str] = []
    for w in st.get("windows", []):
        cls = (w.get("class") or "").lower()
        title = (w.get("title") or "").strip()
        if cls == "soffice":
            if title.lower().startswith("tip of the day"):
                continue
            out.append(title or "(无标题对话框)")
    return out


def _tip_windows() -> list[dict]:
    try:
        return [w for w in dstate.find_windows("Tip of the Day")
                if "tip of the day" in (w.get("title") or "").lower()
                or "soffice" in (w.get("class") or "").lower()]
    except Exception:
        return []


def _mapped_client(addr: str) -> dict | None:
    try:
        for w in dstate.find_windows(addr):
            if w.get("mapped") and not w.get("hidden"):
                return w
    except Exception:
        pass
    return None


def _soffice_dialogs() -> list[dict]:
    try:
        return [w for w in dstate.find_windows("soffice")
                if "soffice" in (w.get("class") or "").lower()]
    except Exception:
        return []


def _find_replace_dialogs() -> list[dict]:
    return [w for w in _soffice_dialogs()
            if "find and replace" in (w.get("title") or "").lower()]


def _dismiss_tip(timeout: float = 0.8) -> bool:
    """关闭 LibreOffice 的 Tip of the Day 非模态提示窗（默认按钮 Return，可重试）。"""
    wins = _tip_windows()
    if not wins:
        return False
    w = wins[0]
    addr = w.get("address") or ""
    ens = dstate.ensure_window(addr or "Tip of the Day")
    if not ens.get("ok"):
        return False
    deadline = time.monotonic() + timeout
    next_press = 0.0
    while time.monotonic() < deadline:
        if addr:
            if not _mapped_client(addr):
                return True
        elif not _tip_windows():
            return True
        if time.monotonic() >= next_press:
            try:
                inp.key("Return")
            except Exception:
                pass
            next_press = time.monotonic() + 0.35
        time.sleep(0.04)
    return False


def _close_find_replace(timeout: float = 1.0) -> bool:
    wins = _find_replace_dialogs()
    if not wins:
        return False
    ens = dstate.ensure_window(wins[0].get("address") or "Find and Replace")
    if ens.get("ok"):
        try:
            inp.key("Escape")
        except Exception:
            return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _find_replace_dialogs():
            return True
        time.sleep(0.04)
    return False


def _prepare_calc_startup(ens: dict, timeout: float = _STARTUP_TIMEOUT_S) -> bool:
    """首次操作某 Calc 窗口时用无害的 Ctrl+H（查找替换）握手确认 UI 已就绪，
    并关闭启动时可能延迟出现的 Tip of the Day。"""
    target = ens.get("address") or ens.get("title") or "libreoffice-calc"
    deadline = time.monotonic() + timeout
    last_probe = 0.0
    while time.monotonic() < deadline:
        if _dismiss_tip():
            continue
        if _find_replace_dialogs():
            _close_find_replace()
            # 安静期：连续 0.5s 无查找框/Tip 才认为就绪；期间若有延迟弹窗继续清理。
            quiet_until = time.monotonic() + 0.5
            hard_end = time.monotonic() + 2.5
            while time.monotonic() < min(quiet_until, hard_end):
                acted = False
                if _find_replace_dialogs():
                    _close_find_replace()
                    acted = True
                if _tip_windows():
                    _dismiss_tip()
                    acted = True
                if acted:
                    quiet_until = time.monotonic() + 0.5
                time.sleep(0.05)
            if _find_replace_dialogs() or _tip_windows():
                continue
            dstate.ensure_window(target)
            return True
        others = [w for w in _soffice_dialogs()
                  if "tip of the day" not in (w.get("title") or "").lower()
                  and "find and replace" not in (w.get("title") or "").lower()]
        if others:
            # 其他阻塞对话框（首次向导/错误框等）交给 _calc_main 报错
            return False
        if time.monotonic() - last_probe >= 1.2:
            dstate.ensure_window(target)
            try:
                inp.key("ctrl+h")
            except Exception:
                pass
            last_probe = time.monotonic()
        end = time.monotonic() + 0.2
        while time.monotonic() < end:
            if _find_replace_dialogs() or _tip_windows():
                break
            time.sleep(0.04)
    _dismiss_tip()
    return False


def _guard_active_main(ens: dict) -> dict | None:
    active = dstate.active_window()
    if active.get("address") and ens.get("address") and active["address"] == ens["address"]:
        return None
    return _ensure_active_main(ens)


def _calc_main(window: str | None = None) -> tuple[dict | None, dict | None]:
    if window:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return None, {"ok": False, "error": ens.get("error") or "无法聚焦 Calc 窗口"}
        cls = (ens.get("class") or "").lower()
        if not any(k in cls for k in ("libreoffice", "soffice")):
            return None, {"ok": False,
                          "error": f"目标窗口不是 LibreOffice Calc: class={ens.get('class')!r}"}
    else:
        aw = dstate.active_window()
        if aw and "libreoffice-calc" in (aw.get("class") or "").lower():
            ens = dstate.ensure_window(aw.get("address") or "libreoffice-calc")
        else:
            c, err = dstate.resolve_window("libreoffice-calc")
            if not c:
                return None, {"ok": False,
                              "error": "未找到 LibreOffice Calc 窗口（请先打开表格；当前仅支持 LibreOffice Calc）"}
            ens = dstate.ensure_window(c.get("address") or "libreoffice-calc")
        if not ens.get("ok"):
            return None, {"ok": False,
                          "error": ens.get("error") or "无法聚焦 LibreOffice Calc 窗口"}
    if ens.get("ok"):
        addr = ens.get("address") or ens.get("title") or ""
        if addr and addr not in _PREPARED_WINDOWS:
            if not _prepare_calc_startup(ens):
                dialogs = _dialog_titles()
                if dialogs:
                    return None, {"ok": False,
                                  "error": f"[CALC_DIALOG] LibreOffice 有阻塞对话框：{dialogs}；请先关闭后再操作",
                                  "dialogs": dialogs}
                return None, {"ok": False,
                              "error": "[CALC_NOT_READY] LibreOffice Calc 尚未就绪（启动/加载超时），"
                                       "未发送表格输入；请稍后重试"}
            _PREPARED_WINDOWS.add(addr)
            ens = dstate.ensure_window(addr)
        elif _tip_windows():
            _dismiss_tip()
            ens = dstate.ensure_window(addr)
    dialogs = _dialog_titles()
    if dialogs:
        return None, {"ok": False,
                      "error": f"[CALC_DIALOG] LibreOffice 有阻塞对话框：{dialogs}；请先关闭后再操作",
                      "dialogs": dialogs}
    active = dstate.active_window()
    if (active.get("address") and ens.get("address")
            and active.get("address") != ens.get("address")):
        return None, {"ok": False,
                      "error": f"[CALC_DIALOG] 当前活动窗口不是 Calc 主窗口："
                               f"{active.get('class')!r} {active.get('title')!r}"}
    return ens, None


def _ensure_active_main(ens: dict) -> dict | None:
    active = dstate.active_window()
    if "tip of the day" in (active.get("title") or "").lower():
        _dismiss_tip()
    target = ens.get("address") or ens.get("title") or "libreoffice-calc"
    res = dstate.ensure_window(target)
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "无法重新聚焦 Calc 主窗口"}
    active = dstate.active_window()
    if active.get("address") and res.get("address") and active.get("address") != res.get("address"):
        return {"ok": False,
                "error": f"[CALC_DIALOG] Calc 主窗口未获得焦点（active={active.get('title')!r}）"}
    return None


def _select_ref(ens: dict, full_ref: str) -> dict | None:
    err = _ensure_active_main(ens)
    if err:
        return err
    try:
        inp.key("ctrl+shift+F5")
        time.sleep(0.06)
        err = _guard_active_main(ens)
        if err:
            return err
        inp.type_text(full_ref, delay_ms=2, method="type")
        time.sleep(0.05)
        err = _guard_active_main(ens)
        if err:
            return err
        inp.key("Return")
    except user_activity.UserActive as exc:
        return _user_interrupted(str(exc))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"Calc 选区失败: {type(exc).__name__}: {exc}"}
    deadline = time.monotonic() + 0.8
    last_active: dict = {}
    while time.monotonic() < deadline:
        dialogs = _dialog_titles()
        if dialogs:
            return {"ok": False,
                    "error": f"[CALC_REF_INVALID] 无法选择 {full_ref!r}：LibreOffice 弹出对话框 "
                             f"{dialogs}（可能是无效地址或不存在的工作表）；请关闭对话框后重试",
                    "dialogs": dialogs}
        last_active = dstate.active_window()
        if last_active.get("address") == ens.get("address"):
            time.sleep(0.08)
            return None
        time.sleep(0.05)
    return {"ok": False,
            "error": f"[CALC_REF_INVALID] 选择 {full_ref!r} 后 Calc 主窗口未重新聚焦"
                     f"（active={last_active.get('class')!r}/{last_active.get('title')!r}）"}


def _extend_selection(ens: dict, nrows: int, ncols: int) -> dict | None:
    """粘贴后锚点在左上角：用 Shift+方向键扩展出 nrows x ncols 选区（不经 Name Box）。"""
    err = _guard_active_main(ens)
    if err:
        return err
    try:
        if ncols > 1:
            inp.key_repeat("shift+right", ncols - 1)
        if nrows > 1:
            inp.key_repeat("shift+down", nrows - 1)
    except user_activity.UserActive as exc:
        return _user_interrupted(str(exc))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"扩展粘贴选区失败: {type(exc).__name__}: {exc}"}
    time.sleep(0.05)
    return _guard_active_main(ens)


def _copy_selection(timeout: float = 2.0) -> tuple[str | None, dict | None]:
    sentinel = f"__LMCP_CALC_SENTINEL_{os.getpid()}_{time.monotonic_ns()}__"
    res = clipboard.set_text(sentinel)
    if not res.get("ok"):
        return None, {"ok": False, "error": res.get("error") or "写入剪贴板失败"}
    try:
        inp.key("ctrl+c")
    except user_activity.UserActive as exc:
        return None, _user_interrupted(str(exc))
    except Exception as exc:  # noqa: BLE001
        return None, {"ok": False, "error": f"Calc 复制失败: {type(exc).__name__}: {exc}"}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = clipboard.get_text(max_chars=200000)
        if got.get("ok") and got.get("text") != sentinel:
            return got["text"], None
        time.sleep(0.04)
    return None, {"ok": False, "error": "Calc 复制未生效（剪贴板未更新）"}


def _save_clipboard() -> str | None:
    try:
        old = clipboard.get_text(max_chars=200000)
        if old.get("ok") and not old.get("truncated"):
            return old.get("text")
    except Exception:
        pass
    return None


def _restore_clipboard(old: str | None) -> bool:
    if old is None:
        return False
    try:
        r = clipboard.set_text(old)
        return bool(r.get("ok") and r.get("confirmed"))
    except Exception:
        return False


def _wait_text_import_dialog(timeout: float = 2.0) -> dict | None:
    """Ctrl+V 后处理 Calc 的 Text Import 对话框；返回错误 dict 或 None。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        titles = _dialog_titles()
        if any("text import" in t.lower() for t in titles):
            ens = dstate.ensure_window("Text Import")
            if not ens.get("ok"):
                return {"ok": False, "error": ens.get("error") or "无法聚焦 Text Import 对话框"}
            try:
                inp.key("Return")
            except user_activity.UserActive as exc:
                return _user_interrupted(str(exc))
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"接受 Text Import 失败: {exc}"}
            end = time.monotonic() + 2.0
            while time.monotonic() < end:
                if not any("text import" in t.lower() for t in _dialog_titles()):
                    return None
                time.sleep(0.05)
            return {"ok": False, "error": "[CALC_PASTE_DIALOG] Text Import 对话框未关闭"}
        others = titles
        if others:
            return {"ok": False,
                    "error": f"[CALC_PASTE_DIALOG] 粘贴后出现未处理对话框：{others}",
                    "dialogs": others}
        time.sleep(0.05)
    return None


def select_cell(cell: str, sheet: str | None = None,
                window: str | None = None) -> dict:
    """在 LibreOffice Calc 中选中单元格/区域（A1 或 A1:D4；可带 sheet）。"""
    blocked = _coop_error()
    if blocked:
        return blocked
    try:
        info = normalize_ref(cell, sheet)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    ens, err = _calc_main(window)
    if err:
        return err
    err = _select_ref(ens, info["full"])
    if err:
        return err
    return {"ok": True, "action": "select_cell", "cell": info["range"],
            "sheet": info["sheet"], "reference": info["full"],
            "window": ens.get("title")}


def read_cells(cells: list[str] | str | None = None, range: str | None = None,
               sheet: str | None = None, window: str | None = None) -> dict:
    """读取 Calc 单元格/区域显示值。cells 可为地址列表（最多 64 格）或地址/区域字符串；
    range='A1:D4' 为区域别名。返回 rows 二维数组；cells 列表输入额外返回 cells 映射。
    注意：通过 Name Box 选中并 Ctrl+C 复制，会改变当前选区/活动工作表；会尽量恢复文本剪贴板。"""
    blocked = _coop_error()
    if blocked:
        return blocked
    if range is not None and cells is not None:
        return {"ok": False, "error": "cells 与 range 只能传一个"}
    spec = range if range is not None else cells
    if spec is None or (isinstance(spec, str) and not spec.strip()) or (
            isinstance(spec, (list, tuple)) and not spec):
        return {"ok": False, "error": "read_cells 需要 cells（1–64 个地址）或 range='A1:D4'"}
    list_mode = isinstance(spec, (list, tuple))
    requested: list[str] = []
    if list_mode:
        if len(spec) > 64:
            return {"ok": False, "error": "read_cells 的 cells 最多 64 个地址"}
        for item in spec:
            try:
                ci = normalize_cell(str(item), sheet)
            except ValueError as exc:
                return {"ok": False, "error": f"cells 项无效: {item!r}: {exc}"}
            if ci["range"] in requested:
                return {"ok": False, "error": f"read_cells 地址重复: {ci['range']}"}
            requested.append(ci["range"])
        parsed = [normalize_cell(x, sheet) for x in requested]
        sheets = {p["sheet"] for p in parsed}
        if len(sheets) > 1:
            return {"ok": False,
                    "error": "read_cells 的 cells 列表暂不支持跨工作表混用；请分次读取或统一传 sheet"}
        r1 = min(p["r1"] for p in parsed)
        r2 = max(p["r2"] for p in parsed)
        c1 = min(p["c1"] for p in parsed)
        c2 = max(p["c2"] for p in parsed)
        if (r2 - r1 + 1) * (c2 - c1 + 1) > _MAX_READ_BBOX:
            return {"ok": False,
                    "error": f"cells 覆盖的包围区域过大（>{_MAX_READ_BBOX} 格），请改用连续 range 分批读取"}
        norm = f"{_col_letters(c1)}{r1}"
        if (r1, c1) != (r2, c2):
            norm += f":{_col_letters(c2)}{r2}"
        sh = parsed[0]["sheet"]
        full = f"{_quote_sheet(sh)}.{norm}" if sh else norm
        info = {"sheet": sh, "range": norm, "full": full,
                "r1": r1, "c1": c1, "r2": r2, "c2": c2}
    else:
        try:
            info = normalize_ref(str(spec), sheet)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if info["rows"] * info["cols"] > _MAX_READ_BBOX:
            return {"ok": False,
                    "error": f"read_cells 区域过大（>{_MAX_READ_BBOX} 格），请缩小范围分批读取"}
    ens, err = _calc_main(window)
    if err:
        return err
    old_clip = _save_clipboard()
    try:
        err = _select_ref(ens, info["full"])
        if err:
            return err
        text, err = _copy_selection()
        if err:
            return err
        rows = _parse_tsv(text)
        rows = _fit_grid(rows, info["r2"] - info["r1"] + 1, info["c2"] - info["c1"] + 1)
        out = {"ok": True, "action": "read_cells", "source": "calc",
               "range": info["range"], "sheet": info["sheet"],
               "rows": rows, "window": ens.get("title")}
        if list_mode:
            vals = {}
            for addr in requested:
                p = normalize_cell(addr, sheet)
                rr, cc = p["r1"] - info["r1"], p["c1"] - info["c1"]
                row = rows[rr] if rr < len(rows) else []
                vals[p["range"]] = row[cc] if cc < len(row) else ""
            out["cells"] = vals
        return out
    finally:
        out_clip_restored = _restore_clipboard(old_clip)
        if isinstance(locals().get("out"), dict):
            out["clipboard_restored"] = out_clip_restored


def paste_grid(start: str, rows: list[list[object]], sheet: str | None = None,
               pad_rows: bool = False, window: str | None = None,
               verify: bool = True) -> dict:
    """把二维数组粘贴到 Calc 当前工作表（从 start 开始，自动处理 Text Import 对话框）。
    默认拒绝不等宽行（pad_rows=true 用空白补齐）；粘贴后读回显示值核对，不匹配返回
    [GRID_UNVERIFIED] 且不自动重贴。会保存并尽量恢复原文本剪贴板。"""
    blocked = _coop_error()
    if blocked:
        return blocked
    try:
        info = normalize_cell(start, sheet)
        grid, nrows, ncols = _validate_rows(rows, pad_rows=bool(pad_rows))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    end_row = info["r1"] + nrows - 1
    end_col = info["c1"] + ncols - 1
    if end_row > 1048576 or end_col > 16384:
        return {"ok": False, "error": "paste_grid 目标区域超出工作表范围"}
    ens, err = _calc_main(window)
    if err:
        return err
    old_clip = _save_clipboard()
    result: dict = {"ok": False, "action": "paste_grid", "start": info["cell"],
                    "sheet": info["sheet"], "rows": nrows, "cols": ncols,
                    "window": ens.get("title")}
    try:
        err = _select_ref(ens, info["full"])
        if err:
            result.update(err)
            return result
        tsv = _build_tsv(grid)
        cset = clipboard.set_text(tsv)
        if not cset.get("ok"):
            result.update({"error": cset.get("error") or "写入剪贴板失败"})
            return result
        if not cset.get("confirmed"):
            time.sleep(0.15)
        err = _guard_active_main(ens)
        if err:
            result.update(err)
            return result
        try:
            inp.key("ctrl+v")
        except user_activity.UserActive as exc:
            result.update(_user_interrupted(str(exc)))
            return result
        # 多行粘贴会弹 Text Import；单行（含 1xN 制表符分隔）一般不弹，缩短等待。
        dialog_wait = 2.0 if nrows > 1 else 0.4
        err = _wait_text_import_dialog(timeout=dialog_wait)
        if err:
            result.update(err)
            return result
        err = _ensure_active_main(ens)
        if err:
            result.update(err)
            return result
        result["pasted"] = True
        if not verify:
            result.update({"ok": True, "verified": False, "verification": "skipped"})
            return result
        # 粘贴后活动单元格是左上角锚点；用 Shift+方向键扩展选区再 Ctrl+C，
        # 不再经 Name Box 重新选区（避免对话框关闭后的焦点竞态污染单元格）。
        time.sleep(0.1)
        err = _extend_selection(ens, nrows, ncols)
        if err:
            result.update(err)
            return result
        text, err = _copy_selection()
        if err:
            result.update(err)
            return result
        actual = _parse_tsv(text)
        cmp_res = compare_grid(grid, actual)
        result.update({"verified": bool(cmp_res["ok"]),
                       "verification": cmp_res["mode"],
                       "checked": cmp_res["checked"],
                       "total": cmp_res["total"],
                       "formula_cells": cmp_res["formula_cells"],
                       "mismatches": cmp_res["mismatches"]})
        if not cmp_res["ok"]:
            result["error"] = (f"[GRID_UNVERIFIED] 粘贴后读回不一致："
                               f"{len(cmp_res['mismatches'])} 处不匹配（未自动重贴，请先核对）")
            return result
        result["ok"] = True
        return result
    except user_activity.UserActive as exc:
        result.update(_user_interrupted(str(exc)))
        return result
    except Exception as exc:  # noqa: BLE001
        result.update({"error": f"paste_grid 失败: {type(exc).__name__}: {exc}"})
        return result
    finally:
        result["clipboard_restored"] = _restore_clipboard(old_clip)
