"""本地通用文字定位（UIA 控件名优先 + Windows 自带离线 OCR 兜底）与零开销 Esc 急停器。

设计原则（个人私有增强模块，零新依赖、零改动上游 pyproject.toml / uv.lock）：
- 协作模式使用实体 Esc 钩子，未协调的调用继续用 user32.GetAsyncKeyState(VK_ESCAPE)。
  Batch 自身发送包含 esc 的快捷键时会自动屏蔽 0.35s，避免自触发误中止。
- 文字定位优先扫当前前台窗口 UIA 树（~10-50ms），找不到自动退回常驻 PowerShell WinRT
  离线中文 OCR 引擎（Windows.Media.Ocr，按需懒启动，约 50-150ms/次）。
- 支持子串精确词盒定位：如一行同时有 "删除   取消"，定位 "删除" 时只会取对应字词中心点，
  不会误点整行中央空白。
"""

from __future__ import annotations

import atexit
import ctypes
import json
import logging
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from typing import Any

from PIL import ImageGrab

from windows_mcp import uia
from windows_mcp.desktop import activity

logger = logging.getLogger(__name__)

_VK_ESCAPE = 0x1B
_CREATE_NO_WINDOW = 0x08000000


class EscapeAbortedError(RuntimeError):
    """用户按下物理 Esc 键触发的屏幕控制急停异常。"""


class EscapeGuard:
    """零常驻开销的物理 Esc 急停检测器（批次内粘性取消，防止中途漏检或后续阶段被吞）。"""

    def __init__(self) -> None:
        self._user32 = ctypes.windll.user32
        self._ignore_until = 0.0
        self._aborted = False

    def reset(self) -> bool:
        """在 Batch 开始时调用：清掉历史状态与粘性取消；若此刻正按住 Esc 则返回 True。"""
        self._ignore_until = 0.0
        self._aborted = False
        physical = activity.request_aborted()
        if physical is not None:
            self._aborted = physical
            return physical
        state = self._user32.GetAsyncKeyState(_VK_ESCAPE)
        if state & 0x8000:
            self._aborted = True
            return True
        return False

    def abort(self) -> None:
        self._aborted = True

    def is_aborted(self) -> bool:
        return self._aborted

    def mark_ai_esc(self, duration: float = 0.25) -> None:
        """AI 主动发送 Esc 快捷键时调用，避免把自身合成按键误判为用户急停。"""
        self._ignore_until = time.monotonic() + max(0.05, duration)

    def flush_after_ai_esc(self) -> None:
        """AI 发送完 Esc 快捷键后读一次清掉低位标志。"""
        self._user32.GetAsyncKeyState(_VK_ESCAPE)

    def pressed(self) -> bool:
        """返回本批次是否已急停或自上次检查以来检测到按下物理 Esc。"""
        if self._aborted:
            return True
        physical = activity.request_aborted()
        if physical is not None:
            self._aborted = physical
            return physical
        if time.monotonic() < self._ignore_until:
            # 屏蔽窗内仍消耗掉低位标志，防止窗结束后误报
            self._user32.GetAsyncKeyState(_VK_ESCAPE)
            return False
        state = self._user32.GetAsyncKeyState(_VK_ESCAPE)
        if state & 0x8001:
            self._aborted = True
            return True
        return False

    def check(self) -> None:
        if self.pressed():
            raise EscapeAbortedError("[ESC_ABORT] 检测到按下 Esc，已立即停止屏幕控制。")


escape_guard = EscapeGuard()


# ---------------------------------------------------------------------------
# 常驻 Windows.Media.Ocr 离线中文识别进程（按需懒启动，零外部依赖）
# ---------------------------------------------------------------------------

_PS_OCR_WORKER = r"""
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) {
    $lang = New-Object Windows.Globalization.Language("zh-Hans-CN")
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
}
if (-not $engine) {
    Write-Output '{"ok":false,"err":"No Windows OCR engine available"}'
    [Console]::Out.Flush()
    exit 1
}
Write-Output "READY"
[Console]::Out.Flush()

while ($null -ne ($line = [Console]::In.ReadLine())) {
    $path = $line.Trim()
    if (-not $path) { continue }
    $stream = $null
    $bitmap = $null
    try {
        $bytes = [System.IO.File]::ReadAllBytes($path)
        $stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
        $writer = New-Object Windows.Storage.Streams.DataWriter($stream)
        $writer.WriteBytes($bytes)
        $null = Await ($writer.StoreAsync()) ([uint32])
        $null = Await ($writer.FlushAsync()) ([bool])
        $null = $writer.DetachStream()
        $writer.Dispose()
        $stream.Seek(0)
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $res = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $lines = @()
        foreach ($ln in $res.Lines) {
            $words = @()
            foreach ($w in $ln.Words) {
                $r = $w.BoundingRect
                $words += @{
                    t = $w.Text
                    x = [math]::Round($r.X)
                    y = [math]::Round($r.Y)
                    w = [math]::Round($r.Width)
                    h = [math]::Round($r.Height)
                }
            }
            $lines += @{ words = $words }
        }
        Write-Output ((@{ ok = $true; lines = $lines }) | ConvertTo-Json -Depth 5 -Compress)
    } catch {
        Write-Output ((@{ ok = $false; err = $_.Exception.Message }) | ConvertTo-Json -Compress)
    } finally {
        if ($bitmap) { try { $bitmap.Dispose() } catch {} }
        if ($stream) { try { $stream.Dispose() } catch {} }
    }
    [Console]::Out.Flush()
}
"""


class _WinOcrWorker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_q: queue.Queue[str] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._seq = 0
        self._tmp_dir: str | None = None
        self._tmp_paths: list[str] = []
        atexit.register(self.close)

    def _ensure_tmp_dir(self) -> list[str]:
        if not self._tmp_dir or not os.path.isdir(self._tmp_dir):
            # 进程独占临时目录，避免多 MCP 进程之间 BMP 互相覆盖冲突
            self._tmp_dir = tempfile.mkdtemp(prefix=f"winmcp_ocr_{os.getpid()}_")
            self._tmp_paths = [os.path.join(self._tmp_dir, f"slot_{i}.bmp") for i in range(2)]
        return self._tmp_paths

    def _pump_stdout(self, proc: subprocess.Popen[str], q: queue.Queue[str]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                q.put(line)
        except Exception:
            pass
        finally:
            q.put("")

    def _readline_timeout(self, timeout: float = 5.0) -> str:
        deadline = time.monotonic() + max(0.1, timeout)
        while True:
            escape_guard.check()
            rem = deadline - time.monotonic()
            if rem <= 0:
                self.close()
                raise TimeoutError(f"Windows OCR 响应超时 ({timeout:.1f}s)。")
            try:
                return self._stdout_q.get(timeout=min(0.05, rem))
            except queue.Empty:
                continue

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        q: queue.Queue[str] = queue.Queue()
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-Command", _PS_OCR_WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            creationflags=_CREATE_NO_WINDOW,
        )
        t = threading.Thread(target=self._pump_stdout, args=(proc, q), daemon=True)
        t.start()
        self._proc = proc
        self._stdout_q = q
        self._reader_thread = t
        ready = self._readline_timeout(timeout=8.0).strip()
        if ready != "READY":
            self.close()
            raise RuntimeError(f"Windows 离线 OCR 启动失败: {ready!r}")
        return proc

    def recognize_image(self, image, *, timeout: float = 5.0) -> list[dict[str, Any]]:
        escape_guard.check()
        with self._lock:
            proc = self._ensure_started()
            # 丢弃任何因上次超时遗留的陈旧行
            while True:
                try:
                    self._stdout_q.get_nowait()
                except queue.Empty:
                    break
            paths = self._ensure_tmp_dir()
            self._seq = (self._seq + 1) % 2
            tmp_path = paths[self._seq]
            if image.mode != "RGB":
                image = image.convert("RGB")
            image.save(tmp_path, format="BMP")
            try:
                assert proc.stdin is not None
                proc.stdin.write(tmp_path + "\n")
                proc.stdin.flush()
                raw = self._readline_timeout(timeout=timeout).strip()
            finally:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
            escape_guard.check()
            if not raw:
                self.close()
                raise RuntimeError("Windows OCR 进程意外退出。")
            data = json.loads(raw)
            if not data.get("ok"):
                raise RuntimeError(f"Windows OCR 识别失败: {data.get('err')}")
            return data.get("lines", [])

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._tmp_dir and os.path.isdir(self._tmp_dir):
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
        self._tmp_dir = None
        self._tmp_paths = []


_ocr_worker = _WinOcrWorker()


# Windows.Media.Ocr 在中文微软雅黑等字体上偶发的左右偏旁拆字修正
_OCR_SPLIT_FIXES = (
    ("氵肖", "消"),
    ("讠吾", "语"),
    ("亻子", "仔"),
    ("亻尔", "你"),
    ("亻门", "们"),
    ("氵吉", "洁"),
    ("扌安", "按"),
)


def _normalize_text(text: str) -> str:
    """去除所有空白并转小写，修正少量高频中文偏旁拆字。"""
    s = "".join(ch.lower() for ch in text if not ch.isspace())
    for bad, good in _OCR_SPLIT_FIXES:
        if bad in s:
            s = s.replace(bad, good)
    return s


def _is_cjk(ch: str) -> bool:
    return bool(ch) and unicodedata.east_asian_width(ch) in ("W", "F")


def _match_ocr_lines(
    lines: list[dict[str, Any]],
    query: str,
    *,
    offset_x: int = 0,
    offset_y: int = 0,
    exact: bool = False,
) -> list[dict[str, Any]]:
    """在 OCR 行结果中查找目标文字，精确计算匹配字词子集的中心点坐标。"""
    target = _normalize_text(query)
    if not target:
        return []
    matches: list[dict[str, Any]] = []
    for ln in lines:
        words = ln.get("words") or []
        if not words:
            continue
        chars: list[str] = []
        char_word_sets: list[frozenset[int]] = []
        display_parts: list[str] = []
        prev_txt = ""
        for wi, w in enumerate(words):
            wt = str(w.get("t", ""))
            if not wt:
                continue
            if display_parts and not (_is_cjk(prev_txt[-1]) or _is_cjk(wt[0])):
                display_parts.append(" ")
            display_parts.append(wt)
            prev_txt = wt
            wset = frozenset((wi,))
            for ch in wt:
                if not ch.isspace():
                    chars.append(ch.lower())
                    char_word_sets.append(wset)
        raw_norm = "".join(chars)
        display_line = "".join(display_parts)
        if not raw_norm:
            continue

        # 对常见偏旁拆字（如 "氵肖" -> "消"）做精确词盒集合并集映射，绝不误吞邻近按钮词盒
        norm_chars = list(raw_norm)
        norm_sets = list(char_word_sets)
        for bad, good in _OCR_SPLIT_FIXES:
            pos = 0
            while True:
                joined = "".join(norm_chars)
                found = joined.find(bad, pos)
                if found == -1:
                    break
                merged_set: set[int] = set()
                for s_item in norm_sets[found : found + len(bad)]:
                    merged_set.update(s_item)
                merged_frozen = frozenset(merged_set)
                norm_chars[found : found + len(bad)] = list(good)
                norm_sets[found : found + len(bad)] = [merged_frozen] * len(good)
                pos = found + len(good)
        norm_line = "".join(norm_chars)

        if exact:
            if norm_line != target:
                continue
            spans = [(0, len(norm_line))]
        else:
            spans = []
            start = 0
            while True:
                pos = norm_line.find(target, start)
                if pos == -1:
                    break
                spans.append((pos, pos + len(target)))
                start = pos + 1

        for s, e in spans:
            hit_indices: set[int] = set()
            for s_item in norm_sets[s:e]:
                hit_indices.update(s_item)
            if not hit_indices:
                continue
            hit_words = [words[i] for i in hit_indices]
            x1 = min(int(w["x"]) for w in hit_words)
            y1 = min(int(w["y"]) for w in hit_words)
            x2 = max(int(w["x"]) + int(w["w"]) for w in hit_words)
            y2 = max(int(w["y"]) + int(w["h"]) for w in hit_words)
            cx = offset_x + (x1 + x2) // 2
            cy = offset_y + (y1 + y2) // 2
            matches.append(
                {
                    "text": display_line,
                    "x": cx,
                    "y": cy,
                    "rect": [offset_x + x1, offset_y + y1, offset_x + x2, offset_y + y2],
                    "source": "ocr",
                    "exact": norm_line == target,
                }
            )
    matches.sort(key=lambda m: (0 if m["exact"] else 1, m["y"], m["x"]))
    return matches


def _iter_uia_matches(
    query: str,
    *,
    hwnd: int | None = None,
    region: list[int] | None = None,
    exact: bool = False,
    max_nodes: int = 240,
    max_depth: int = 8,
) -> list[dict[str, Any]]:
    """在指定或前台窗口 UIA 树中快速搜索匹配名称的控件（内部保留 ctrl 引用供原生 Pattern 直调）。"""
    target = _normalize_text(query)
    if not target:
        return []
    target_hwnd = int(hwnd) if hwnd else int(ctypes.windll.user32.GetForegroundWindow() or 0)
    if not target_hwnd:
        return []
    try:
        root = uia.ControlFromHandle(target_hwnd)
    except Exception:
        return []

    matches: list[dict[str, Any]] = []
    visited = 0
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack and visited < max_nodes:
        escape_guard.check()
        ctrl, depth = stack.pop()
        visited += 1
        try:
            name = (ctrl.Name or "").strip()
            if name:
                norm = _normalize_text(name)
                hit = (norm == target) if exact else (target in norm)
                if hit:
                    rect = ctrl.BoundingRectangle
                    w = int(rect.right - rect.left)
                    h = int(rect.bottom - rect.top)
                    if w > 0 and h > 0:
                        cx = int(rect.left + rect.right) // 2
                        cy = int(rect.top + rect.bottom) // 2
                        in_region = True
                        if region is not None:
                            rl, rt, rr, rb = region
                            in_region = rl <= cx <= rr and rt <= cy <= rb
                        if in_region:
                            matches.append(
                                {
                                    "text": name,
                                    "x": cx,
                                    "y": cy,
                                    "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                                    "source": "uia",
                                    "exact": norm == target,
                                    "ctrl": ctrl,
                                    "control_type": (ctrl.ControlTypeName or "").replace("Control", ""),
                                }
                            )
            if depth < max_depth:
                children = ctrl.GetChildren()
                for child in reversed(children[:60]):
                    stack.append((child, depth + 1))
        except Exception:
            continue
    matches.sort(key=lambda m: (0 if m["exact"] else 1, m["y"], m["x"]))
    return matches


def _find_in_uia(
    query: str,
    *,
    hwnd: int | None = None,
    region: list[int] | None = None,
    exact: bool = False,
    max_nodes: int = 240,
) -> list[dict[str, Any]]:
    """在前台或指定窗口 UIA 树中快速搜索匹配名称的控件（不对外暴露 COM 控件引用）。"""
    raw = _iter_uia_matches(query, hwnd=hwnd, region=region, exact=exact, max_nodes=max_nodes)
    return [
        {k: v for k, v in item.items() if k not in ("ctrl", "control_type")}
        for item in raw
    ]


def _call_pattern_no_wait(fn: Any, *args: Any) -> bool:
    """调用 UIA Pattern 方法并显式传 waitTime=0，严格以返回值判断成败（杜绝 500ms 隐藏睡眠与假成功）。"""
    ret = fn(*args, waitTime=0)
    return bool(ret)


def _invoke_uia_pattern(ctrl: Any, action: str, value: str | None = None) -> str | None:
    """尝试对 UIA 控件直接调用原生 Pattern 动作，成功返回实际命中的方式名，不支持或失败返回 None。"""
    act = (action or "").strip().lower()
    if act == "invoke":
        get_inv = getattr(ctrl, "GetInvokePattern", None)
        if callable(get_inv):
            try:
                pat = get_inv()
                if pat is not None and _call_pattern_no_wait(pat.Invoke):
                    return "invoke"
            except Exception:
                pass
        # 侧边栏 ListItem / TabItem / TreeItem 常见为 SelectionItemPattern（即使控件缺 GetInvokePattern 也会探测）
        get_sel = getattr(ctrl, "GetSelectionItemPattern", None)
        if callable(get_sel):
            try:
                sel = get_sel()
                if sel is not None and _call_pattern_no_wait(sel.Select):
                    return "select"
            except Exception:
                pass
        return None
    if act == "select":
        get_sel = getattr(ctrl, "GetSelectionItemPattern", None)
        if callable(get_sel):
            try:
                sel = get_sel()
                if sel is not None and _call_pattern_no_wait(sel.Select):
                    return "select"
            except Exception:
                pass
        return None
    if act == "expand":
        get_exp = getattr(ctrl, "GetExpandCollapsePattern", None)
        if callable(get_exp):
            try:
                pat = get_exp()
                if pat is not None and _call_pattern_no_wait(pat.Expand):
                    return "expand"
            except Exception:
                pass
        return None
    if act == "collapse":
        get_exp = getattr(ctrl, "GetExpandCollapsePattern", None)
        if callable(get_exp):
            try:
                pat = get_exp()
                if pat is not None and _call_pattern_no_wait(pat.Collapse):
                    return "collapse"
            except Exception:
                pass
        return None
    if act == "toggle":
        get_tog = getattr(ctrl, "GetTogglePattern", None)
        if callable(get_tog):
            try:
                pat = get_tog()
                if pat is not None and _call_pattern_no_wait(pat.Toggle):
                    return "toggle"
            except Exception:
                pass
        return None
    if act == "set_value":
        get_val = getattr(ctrl, "GetValuePattern", None)
        if callable(get_val):
            try:
                pat = get_val()
                if pat is not None and _call_pattern_no_wait(pat.SetValue, "" if value is None else str(value)):
                    return "set_value"
            except Exception:
                pass
        return None
    return None


def uia_action_by_text(
    query: str,
    *,
    action: str = "invoke",
    value: str | None = None,
    hwnd: int | None = None,
    region: list[int] | None = None,
    exact: bool = False,
    index: int = 0,
    max_nodes: int = 260,
) -> dict[str, Any] | None:
    """按名称查找控件并优先执行原生 UIA Pattern 动作（waitTime=0，严格不跨同名控件重放）。

    越界 index 返回 None，不静默回退到首项；找不到或执行失败返回 None，便于上层安全决定是否回落。
    """
    escape_guard.check()
    matches = _iter_uia_matches(query, hwnd=hwnd, region=region, exact=exact, max_nodes=max_nodes)
    if not matches or not (-len(matches) <= index < len(matches)):
        return None

    item = matches[index]
    ctrl = item.get("ctrl")
    if ctrl is None:
        return None
    cur = ctrl
    for _ in range(3):
        escape_guard.check()
        used = _invoke_uia_pattern(cur, action, value=value)
        if used:
            return {
                "ok": True,
                "name": item["text"],
                "x": item["x"],
                "y": item["y"],
                "rect": item["rect"],
                "source": f"uia_{used}",
                "control_type": item.get("control_type", ""),
                "total_hits": len(matches),
            }
        get_parent = getattr(cur, "GetParentControl", None)
        if not callable(get_parent):
            break
        try:
            cur = get_parent()
        except Exception:
            break
        if cur is None:
            break
    return None


def uia_action_by_point(
    x: int,
    y: int,
    *,
    action: str = "invoke",
    value: str | None = None,
) -> dict[str, Any] | None:
    """从指定屏幕坐标拾取 UIA 控件并尝试执行原生 Pattern 动作（最多向上探 2 层父节点）。"""
    escape_guard.check()
    try:
        ctrl = uia.ControlFromPoint(int(x), int(y))
    except Exception:
        return None
    cur = ctrl
    for _ in range(3):
        if cur is None:
            break
        used = _invoke_uia_pattern(cur, action, value=value)
        if used:
            try:
                name = (cur.Name or "").strip()
                ctype = (cur.ControlTypeName or "").replace("Control", "")
            except Exception:
                name = ""
                ctype = ""
            return {
                "ok": True,
                "name": name,
                "x": int(x),
                "y": int(y),
                "source": f"uia_{used}",
                "control_type": ctype,
            }
        try:
            cur = cur.GetParentControl()
        except Exception:
            break
    return None


def _find_in_ocr(
    query: str,
    *,
    region: list[int] | None = None,
    exact: bool = False,
) -> list[dict[str, Any]]:
    if region is not None:
        bbox = (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
        img = ImageGrab.grab(bbox=bbox)
        ox, oy = bbox[0], bbox[1]
    else:
        img = ImageGrab.grab()
        ox, oy = 0, 0
    lines = _ocr_worker.recognize_image(img)
    return _match_ocr_lines(lines, query, offset_x=ox, offset_y=oy, exact=exact)


def find_all_text(
    query: str,
    *,
    hwnd: int | None = None,
    region: list[int] | None = None,
    mode: str = "auto",
    exact: bool = False,
) -> list[dict[str, Any]]:
    """返回指定范围匹配的所有候选文字（用于消歧、yield 或断言）。"""
    m = (mode or "auto").strip().lower()
    if m not in ("auto", "uia", "ocr"):
        raise ValueError(f"mode 仅支持 'auto'/'uia'/'ocr'，收到 {mode!r}")
    escape_guard.check()
    hits: list[dict[str, Any]] = []
    if m in ("auto", "uia"):
        hits = _find_in_uia(query, hwnd=hwnd, region=region, exact=exact)
    if not hits and m in ("auto", "ocr"):
        hits = _find_in_ocr(query, region=region, exact=exact)
    return hits


def find_ocr_lines(region: list[int] | None = None) -> list[dict[str, Any]]:
    """直接获取指定区域（或全屏）的 OCR 行文本与包围盒列表，供 read 原语复用。"""
    escape_guard.check()
    if region is not None:
        bbox = (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
        img = ImageGrab.grab(bbox=bbox)
        ox, oy = bbox[0], bbox[1]
    else:
        img = ImageGrab.grab()
        ox, oy = 0, 0
    lines = _ocr_worker.recognize_image(img)
    out: list[dict[str, Any]] = []
    for ln in lines:
        words = ln.get("words") or []
        if not words:
            continue
        parts: list[str] = []
        prev_txt = ""
        for w in words:
            wt = str(w.get("t", ""))
            if not wt:
                continue
            if parts and not (_is_cjk(prev_txt[-1]) or _is_cjk(wt[0])):
                parts.append(" ")
            parts.append(wt)
            prev_txt = wt
        if not parts:
            continue
        x1 = min(int(w["x"]) for w in words)
        y1 = min(int(w["y"]) for w in words)
        x2 = max(int(w["x"]) + int(w["w"]) for w in words)
        y2 = max(int(w["y"]) + int(w["h"]) for w in words)
        out.append({"text": "".join(parts), "rect": [ox + x1, oy + y1, ox + x2, oy + y2], "y": oy + (y1 + y2) // 2})
    out.sort(key=lambda item: (item["y"], item["rect"][0]))
    return out


def find_text(
    query: str,
    *,
    hwnd: int | None = None,
    region: list[int] | None = None,
    mode: str = "auto",
    exact: bool = False,
    index: int = 0,
    timeout: float = 0.0,
) -> dict[str, Any] | None:
    """查找屏幕或指定区域内的文字并返回最佳匹配中心点。

    mode: "auto"（先 UIA 后 OCR）| "uia" | "ocr"
    index: 0 表示第一个匹配（优先精确匹配），-1 表示最后一个匹配；越界返回 None，不静默回退首项。
    """
    m = (mode or "auto").strip().lower()
    if m not in ("auto", "uia", "ocr"):
        raise ValueError(f"mode 仅支持 'auto'/'uia'/'ocr'，收到 {mode!r}")

    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        escape_guard.check()
        hits = find_all_text(query, hwnd=hwnd, region=region, mode=m, exact=exact)
        if hits:
            if not (-len(hits) <= index < len(hits)):
                return None
            return {**hits[index], "total_hits": len(hits)}
        if time.monotonic() >= deadline:
            return None
        # 短轮询，且每 25ms 检查一次物理 Esc
        end_sleep = min(deadline, time.monotonic() + 0.08)
        while time.monotonic() < end_sleep:
            escape_guard.check()
            time.sleep(0.025)
