"""AT-SPI a11y 树读取层：对已上 a11y 总线的应用（GTK/Qt/Electron-with-a11y）
提供毫秒级文本与坐标读取，对齐上游 Windows 的 UIA 控件树路线。

双通道：
- 主进程有 PyGObject → 进程内直接遍历；
- 主进程无 gi（如 uv 管的纯 venv）→ 常驻系统 python3 桥进程（a11y_worker.py，
  JSON 行协议，实测稳态查询 200-400ms）。

判据链：目标应用出现在 Atspi.get_desktop() 且树里有实际内容节点 → 走本层；
只有顶层 frame/window 容器（Electron/Chromium 未启用 --force-renderer-accessibility 时
实测只暴露 frame 标题）→ 判为 frame-only，不用于定位/读屏，自动回退 OCR；
不在总线上 → 回退 OCR（见 ocr.py）。

坐标均为屏幕逻辑坐标（CoordType.SCREEN），与 grim/ydotool 逻辑坐标一致。
"""

from __future__ import annotations

import difflib
import json
import re
import subprocess
import time
import threading
import unicodedata

from .dstate import active_window, find_window

_worker_lock = threading.Lock()
_worker: dict = {"p": None}  # {"p": Popen, "w": stdin text wrapper}

# 顶层容器/布局节点不是可点击内容：Electron 未开 renderer a11y 时树里只有 frame，
# 旧版把 frame 标题当文字命中并点击整窗中心（Capy 内置浏览器实测误点根因之一）。
_CONTAINER_ROLES = frozenset({
    "frame", "window", "root pane", "application", "filler", "panel",
    "scroll pane", "viewport", "document web", "document frame",
    "internal frame", "desktop frame", "layered pane", "glass pane",
    "split pane", "tab list", "list", "tree", "table", "tool bar",
})
_CLICKABLE_ROLES = frozenset({
    "push button", "toggle button", "check box", "radio button",
    "menu item", "menu", "link", "page tab", "combo box", "switch",
})
_HINT_SHALLOW = (
    "a11y 树只有顶层容器（Electron/Chromium 可能未启用 renderer a11y）。"
    "可给应用启动加 --force-renderer-accessibility 且设 GNOME_ACCESSIBILITY=1；"
    "当前 read_ocr/click_text/wait_text 会自动回退 OCR。"
)


def _has_gi() -> bool:
    try:
        import gi  # noqa: F401
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi  # noqa: F401
        return True
    except Exception:
        return False


def _worker_call(req: dict, timeout: float = 15.0) -> dict:
    """向常驻桥发请求并等响应；worker 死亡自动重启一次。"""
    with _worker_lock:
        p = _worker["p"]
        if p is None or p.poll() is not None:
            import pathlib
            worker_py = pathlib.Path(__file__).resolve().parent / "a11y_worker.py"
            import sys as _sys
            import os as _os
            # ★ MCP server 进程可能缺会话环境（实测 uv run 链路丢 DBUS_SESSION_BUS_ADDRESS）；
            #   隔离会话里 XDG_RUNTIME_DIR 是 /tmp/lmcpai...，不能拿它拼 host bus。
            #   a11y worker 永远连宿主 session bus/AT-SPI。
            from . import session
            xdg = session.host_runtime_dir()
            dbus = _os.environ.get("DBUS_SESSION_BUS_ADDRESS") or session.host_dbus_address()
            env = {**_os.environ,
                   "XDG_RUNTIME_DIR": xdg,
                   "DBUS_SESSION_BUS_ADDRESS": dbus,
                   "WAYLAND_DISPLAY": _os.environ.get("WAYLAND_DISPLAY", "wayland-1")}
            exe = "/usr/bin/python3"
            p = subprocess.Popen(
                [exe, str(worker_py)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env)
            ready = p.stdout.readline()
            try:
                if not json.loads(ready).get("ready"):
                    raise RuntimeError("worker 未就绪")
            except Exception:
                p.kill()
                raise RuntimeError("a11y worker 启动失败（系统 python3 缺 PyGObject？）")
            _worker["p"] = p
        try:
            import select
            p.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            p.stdin.flush()
            ready, _, _ = select.select([p.stdout.fileno()], [], [], float(timeout))
            if not ready:
                try:
                    p.kill()
                except Exception:
                    pass
                _worker["p"] = None
                return {"ok": False, "timeout": True,
                        "error": f"a11y 桥超时（{timeout:.1f}s 无响应），已重启桥进程"}
            line = p.stdout.readline()
            if not line:
                raise RuntimeError("worker 无响应")
            return json.loads(line)
        except Exception as e:
            try:
                _worker["p"].kill()
            except Exception:
                pass
            _worker["p"] = None
            return {"ok": False, "error": f"a11y 桥调用失败: {e}"}


def _match_app_hint(match: str) -> str:
    return match or ""


def _parse_region(region) -> list[int] | None:
    """把 'x,y,w,h' 或 [x,y,w,h] 解析成屏幕逻辑坐标区域；无效返回 None。"""
    if region is None:
        return None
    if isinstance(region, str):
        parts = [p.strip() for p in region.split(",")]
        if len(parts) != 4:
            return None
        try:
            vals = [int(p) for p in parts]
        except ValueError:
            return None
    elif isinstance(region, (list, tuple)) and len(region) == 4:
        try:
            vals = [int(v) for v in region]
        except (TypeError, ValueError):
            return None
    else:
        return None
    if vals[2] <= 0 or vals[3] <= 0:
        return None
    return vals


def _norm_cmp(s: str) -> str:
    """a11y 文字匹配归一化：NFKC + 小写 + 去空白（中文 OCR/AT-SPI 文本常带空格）。"""
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"\s+", "", s)


def _resolve_match(match: str | None, pid: int | None = None) -> tuple[str, int | None]:
    """match 为空时回退到当前活动窗口（class/title + pid）。"""
    if match:
        return match, pid
    aw = active_window()
    if aw:
        return (aw.get("class") or aw.get("title") or ""), (pid or aw.get("pid"))
    return "", pid


def _target_bounds(match: str | None, region=None) -> list[int] | None:
    """a11y 可见性裁剪范围：显式 region 优先，否则取匹配窗口的屏幕矩形。"""
    parsed = _parse_region(region)
    if parsed is not None:
        return parsed
    win = find_window(match) if match else None
    if not win:
        if match:
            return None  # 指定了应用但 Hyprland 找不到窗口时不要误裁成当前活动窗口
        aw = active_window()
        if aw and aw.get("at") and aw.get("size"):
            try:
                x, y = int(aw["at"][0]), int(aw["at"][1])
                w, h = int(aw["size"][0]), int(aw["size"][1])
                if w > 0 and h > 0:
                    return [x, y, w, h]
            except (TypeError, ValueError, IndexError):
                pass
        return None
    try:
        x, y = int(win["at"][0]), int(win["at"][1])
        w, h = int(win["size"][0]), int(win["size"][1])
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if w <= 0 or h <= 0:
        return None
    return [x, y, w, h]


def _target_pid(match: str | None, pid: int | None = None) -> int | None:
    """窗口 pid：Hyprland client 与 AT-SPI 应用按 pid 对齐最可靠。"""
    if pid:
        return int(pid)
    if not match:
        aw = active_window()
        try:
            return int(aw.get("pid") or 0) or None
        except (TypeError, ValueError):
            return None
    win = find_window(match)
    if not win:
        return None
    try:
        pid = int(win.get("pid") or 0)
        return pid or None
    except (TypeError, ValueError):
        return None


def _in_bounds(line: dict, bounds: list[int] | None) -> bool:
    if not bounds:
        return True
    bx, by, bw, bh = bounds
    x, y, w, h = line["left"], line["top"], line["w"], line["h"]
    if w <= 0 or h <= 0:
        return False
    return not (x + w <= bx or x >= bx + bw or y + h <= by or y >= by + bh)


_CHROMIUM_CLASSES = ("chrome", "chromium", "electron", "qq", "chatgpt", "code", "dsh", "capy")


def _diagnose_offline(match: str) -> str | None:
    """目标不在 a11y 总线时的针对性诊断。"""
    win = find_window(match) if match else None
    if win is None:
        if not match:
            return "当前活动窗口没有匹配到 a11y 应用（或桌面无活动窗口）；可用 read_ocr 走 OCR 兜底"
        return (f"未找到匹配 {match!r} 的窗口（应用未运行，或窗口 class/title 不同——"
                f"先用 desktop_state 查真实 class 再重试）")
    cls = (win.get("class") or "").lower()
    if any(k in cls for k in _CHROMIUM_CLASSES):
        return (f"检测到窗口在跑（class={win.get('class')}）但未上 a11y 总线——chromium 系应用需要"
                f"GNOME_ACCESSIBILITY=1 环境变量加 --force-renderer-accessibility 参数双条件重启"
                f"（本机 Hyprland 已配 hl.env，通常只需应用本身重启）；"
                f"期间 read_ocr/click_text 走 OCR 兜底仍可用")
    return (f"窗口在跑（class={win.get('class')}）但该应用不暴露 a11y 树（自绘界面），"
            f"read_ocr/click_text 走 OCR 兜底是正常路径，不是故障")


def _enrich_offline(r: dict, match: str) -> dict:
    if isinstance(r, dict) and not r.get("ok") and "不在 a11y 总线" in (r.get("error") or ""):
        hint = _diagnose_offline(match)
        if hint:
            r["error"] = f"{r['error']}。诊断: {hint}"
            r["hint"] = hint
    return r


def _is_content_line(line: dict) -> bool:
    role = (line.get("role") or "").strip().lower()
    if role in _CONTAINER_ROLES:
        return False
    text = (line.get("text") or "").strip()
    return bool(text)


def _quality(r: dict, bounds: list[int] | None = None) -> dict:
    """给 a11y 结果标注内容质量：usable / content_count / tree。"""
    if not isinstance(r, dict) or not r.get("ok"):
        return r
    lines = r.get("lines") or []
    content = [ln for ln in lines if _is_content_line(ln)]
    if bounds:
        bx, by, bw, bh = bounds
        total_area = max(1, bw * bh)
        content = [ln for ln in content
                   if (ln.get("w", 0) * ln.get("h", 0)) < 0.85 * total_area]
    r["content_count"] = len(content)
    r["usable"] = bool(content)
    r["tree"] = "content" if content else ("frame-only" if lines else "empty")
    if not content:
        r["shallow"] = True
        r["hint"] = _HINT_SHALLOW
    return r


_A11Y_BREAKER_TTL = 120.0
_A11Y_BREAKER: dict[str, tuple[float, dict]] = {}
# LibreOffice Calc 的 AT-SPI 表格树极大（实测 2.5s 仍超过 5000 节点上限，遍历时 soffice
# 飙到 70%+ CPU）；自动路径直接跳过走 OCR，避免每次读屏/找字先白等 2.5s。
_A11Y_HEAVY_CLASSES = ("libreoffice-calc", "soffice")
# 终端/自绘界面不暴露 AT-SPI 内容树（实测 foot 探测一次失败要 ~400ms）；
# 自动路径直接跳过走 OCR，避免 read_ocr/click_text/wait_text 每次先白等 a11y 失败。
_SELF_DRAWN_TERMINAL_CLASSES = (
    "foot", "alacritty", "kitty", "wezterm", "ghostty", "xterm", "uxterm",
    "rxvt", "urxvt", "termite",
)


def _is_self_drawn_terminal(cls: str | None) -> bool:
    c = (cls or "").strip().lower()
    if not c:
        return False
    if c == "st":
        return True
    return any(k in c for k in _SELF_DRAWN_TERMINAL_CLASSES)


def _a11y_skip_reason(match: str | None, pid: int | None, force: bool) -> dict | None:
    key = str(pid or match or "active")
    now = time.monotonic()
    if not force:
        ent = _A11Y_BREAKER.get(key)
        if ent and now - ent[0] < _A11Y_BREAKER_TTL:
            remain = int(_A11Y_BREAKER_TTL - (now - ent[0]))
            return {"ok": False, "truncated": True, "circuit_open": True, "elapsed_ms": 0.0,
                    "error": (f"a11y 最近一次遍历超时/截断，已熔断（剩余 {remain}s）；"
                              "自动回退 OCR（read_ocr/click_text 直接走 OCR）")}
        win = find_window(match) if match else active_window()
        cls = (win.get("class") or "").lower() if win else ""
        if any(k in cls for k in _A11Y_HEAVY_CLASSES):
            r = {"ok": False, "skipped": True, "elapsed_ms": 0.0,
                 "error": (f"目标应用 {cls!r} 的表格 a11y 树过大，自动跳过 a11y；"
                           "read_ocr/click_text 直接走 OCR")}
            # 同一进程的保存/确认对话框（class=soffice）也继承熔断，避免每次再等 2.5s
            _A11Y_BREAKER[key] = (now, r)
            return r
        if _is_self_drawn_terminal(cls):
            return {"ok": False, "skipped": True, "elapsed_ms": 0.0,
                    "error": (f"目标应用不在 a11y 总线上（{cls!r} 是终端/自绘界面，已跳过探测）；"
                              "read_ocr/click_text 直接走 OCR")}
    return None


def _collect(match: str | None, region=None, pid: int | None = None,
             force: bool = False) -> dict:
    match, pid = _resolve_match(match, pid)
    bounds = _target_bounds(match, region)
    pid = _target_pid(match, pid)
    skip = _a11y_skip_reason(match, pid, force)
    if skip is not None:
        return skip
    if _has_gi():
        r = _inproc_texts(match, bounds=bounds, pid=pid)
    else:
        r = _worker_call({"cmd": "texts", "match": _match_app_hint(match),
                          "pid": pid, "bounds": bounds, "max_ms": 2500}, timeout=5.0)
    key = str(pid or match or "active")
    if isinstance(r, dict) and (r.get("truncated") or r.get("timeout")):
        _A11Y_BREAKER[key] = (time.monotonic(), r)
    elif isinstance(r, dict) and r.get("ok"):
        _A11Y_BREAKER.pop(key, None)
    r = _enrich_offline(r, match)
    if r.get("ok"):
        r["_bounds"] = bounds
    return r


def _pick_best(lines: list[dict], query: str, min_score: float,
               exact: bool = False) -> tuple[dict | None, float]:
    q = _norm_cmp(query)
    best, best_score = None, 0.0
    for line in lines:
        if not _is_content_line(line):
            continue
        t = _norm_cmp(line["text"])
        if not t:
            continue
        if exact:
            if t != q:
                continue
            score = 1.0
        elif t == q:
            score = 1.0
        else:
            score = difflib.SequenceMatcher(None, q, t).ratio()
            if q and q in t:
                score = max(score, 0.95)
        if score < min_score:
            continue
        line_clickable = (line.get("role") or "").lower() in _CLICKABLE_ROLES
        best_clickable = bool(best and (best.get("role") or "").lower() in _CLICKABLE_ROLES)
        if (score > best_score + 0.001
                or (abs(score - best_score) <= 0.001 and best is not None
                    and line_clickable and not best_clickable)
                or (abs(score - best_score) <= 0.001 and best is not None
                    and line_clickable == best_clickable
                    and len(t) < len(_norm_cmp(best["text"])))):
            best_score, best = score, line
    return best, best_score


def a11y_texts(match: str | None = None, region=None, pid: int | None = None,
               force: bool = False) -> dict:
    r = _collect(match, region=region, pid=pid, force=force)
    bounds = r.pop("_bounds", None)
    return _quality(r, bounds)


def a11y_find(match: str | None, query: str, min_score: float = 0.55, region=None,
              pid: int | None = None, exact: bool = False, force: bool = False) -> dict:
    r = _collect(match, region=region, pid=pid, force=force)
    bounds = r.pop("_bounds", None)
    r = _quality(r, bounds)
    if not r.get("ok"):
        return r
    if not r.get("usable"):
        return {"ok": False,
                "error": f"a11y 树仅有顶层容器，无可用内容节点（无法定位 {query!r}）",
                "tree": r.get("tree"), "content_count": 0,
                "hint": _HINT_SHALLOW, "elapsed_ms": r.get("elapsed_ms")}
    content = [ln for ln in r.get("lines", []) if _is_content_line(ln)]
    if bounds:
        bx, by, bw, bh = bounds
        total_area = max(1, bw * bh)
        content = [ln for ln in content if (ln.get("w", 0) * ln.get("h", 0)) < 0.85 * total_area]
    # extents 为 0 的节点只能用于语义动作/读文本，不能用于坐标点击（否则会点 (0,0)）；
    # click_text/wait_text 收到空坐标结果后自动回退 OCR。
    coord_content = [ln for ln in content
                     if not ln.get("no_extent")
                     and int(ln.get("w") or 0) > 0 and int(ln.get("h") or 0) > 0]
    if not coord_content:
        return {"ok": False,
                "error": f"a11y 节点无可用屏幕坐标（extents 为 0），无法定位 {query!r}；请回退 OCR",
                "tree": r.get("tree"), "content_count": len(content),
                "no_extent": bool(content),
                "elapsed_ms": r.get("elapsed_ms")}
    best, best_score = _pick_best(coord_content, query, min_score, exact=exact)
    if best is None:
        return {"ok": False, "error": f"a11y 树中未找到文字: {query!r}",
                "tree": r.get("tree"), "content_count": len(content),
                "elapsed_ms": r.get("elapsed_ms")}
    return {"ok": True, "text": best["text"], "role": best["role"],
            "score": round(best_score, 3),
            "x": best["left"] + best["w"] // 2, "y": best["top"] + best["h"] // 2,
            "left": best["left"], "top": best["top"], "w": best["w"], "h": best["h"],
            "app": r["app"], "tree": r.get("tree"),
            "content_count": r.get("content_count"), "elapsed_ms": r.get("elapsed_ms")}


def _node_action(match: str | None, cmd: str, query: str, *, action=None, value=None,
                 min_score: float = 0.55, region=None, pid: int | None = None,
                 exact: bool = False) -> dict:
    """语义动作（AT-SPI Action / EditableText）：走常驻 worker，按 pid 对齐。"""
    match, pid = _resolve_match(match, pid)
    bounds = _target_bounds(match, region)
    pid = _target_pid(match, pid)
    skip = _a11y_skip_reason(match, pid, force=False)
    if skip is not None:
        return skip
    req = {"cmd": cmd, "match": _match_app_hint(match), "pid": pid,
           "bounds": bounds, "query": query, "min_score": min_score,
           "exact": exact, "max_ms": 2500}
    if action is not None:
        req["action"] = action
    if value is not None:
        req["value"] = value
    r = _worker_call(req, timeout=5.0)
    key = str(pid or match or "active")
    if isinstance(r, dict) and (r.get("truncated") or r.get("timeout")):
        _A11Y_BREAKER[key] = (time.monotonic(), r)
    elif isinstance(r, dict) and r.get("ok"):
        _A11Y_BREAKER.pop(key, None)
    r = _enrich_offline(r, match)
    return r


def a11y_invoke(match: str | None, query: str, action: str | None = None,
                min_score: float = 0.55, region=None, pid: int | None = None,
                exact: bool = False) -> dict:
    """通过 AT-SPI Action 接口执行控件默认动作（如 press/click/activate/select）。"""
    return _node_action(match, "invoke", query, action=action, min_score=min_score,
                        region=region, pid=pid, exact=exact)


def a11y_set_text(match: str | None, query: str, value: str,
                  min_score: float = 0.55, region=None, pid: int | None = None,
                  exact: bool = False) -> dict:
    """通过 AT-SPI EditableText 接口直接设置文本控件内容。"""
    return _node_action(match, "set_text", query, value=value, min_score=min_score,
                        region=region, pid=pid, exact=exact)


def a11y_clickable(match: str | None = None, region=None, pid: int | None = None,
                   force: bool = False) -> dict:
    r = _collect(match, region=region, pid=pid, force=force)
    bounds = r.pop("_bounds", None)
    r = _quality(r, bounds)
    if not r.get("ok"):
        return r
    items = [ln for ln in r.get("lines", [])
             if _is_content_line(ln) and (ln.get("role") or "").lower() in _CLICKABLE_ROLES]
    out = {"ok": True, "app": r["app"], "items": items,
           "usable": r.get("usable"), "tree": r.get("tree"),
           "content_count": r.get("content_count")}
    if not r.get("usable"):
        out["hint"] = _HINT_SHALLOW
    return out


# ---------------- 进程内通道（主进程有 gi 时） ----------------

def _inproc_texts(match: str, bounds: list[int] | None = None, pid: int | None = None) -> dict:
    import time
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
    t0 = time.perf_counter()
    app = _inproc_match_app(match, Atspi, pid=pid)
    if app is None:
        return {"ok": False, "error": f"目标应用不在 a11y 总线上: {match!r}（回退 OCR）"}
    raw: list = []
    try:
        for i in range(app.get_child_count()):
            try:
                _node_texts(app.get_child_at_index(i), raw, 0)
            except Exception:
                continue
    except Exception as e:
        return {"ok": False, "error": f"a11y 树遍历失败: {e}"}
    lines = []
    no_extent_lines = []
    outside_lines = []
    for role, text, node in raw:
        ext = _extents(node)
        if ext is None:
            line = {"text": text.strip()[:400], "role": role,
                    "left": 0, "top": 0, "w": 0, "h": 0, "no_extent": True}
            no_extent_lines.append(line)
            continue
        x, y, w, h = ext
        line = {"text": text.strip()[:400], "role": role,
                "left": x, "top": y, "w": w, "h": h}
        if not _in_bounds(line, bounds):
            line["no_extent"] = True
            line["extent_unreliable"] = True
            outside_lines.append(line)
            continue
        lines.append(line)
    fallback = False
    if not lines and (no_extent_lines or outside_lines):
        lines = no_extent_lines + outside_lines
        fallback = True
    ms = (time.perf_counter() - t0) * 1000
    deduped = []
    for line in lines:
        x, y, w, h = line["left"], line["top"], line["w"], line["h"]
        area = w * h
        dup = False
        for prev in deduped[-120:]:
            if prev["text"] != line["text"]:
                continue
            px, py, pw, ph = prev["left"], prev["top"], prev["w"], prev["h"]
            ix = max(0, min(px + pw, x + w) - max(px, x))
            iy = max(0, min(py + ph, y + h) - max(py, y))
            inter = ix * iy
            if inter > 0 and inter >= 0.6 * min(pw * ph, area):
                dup = True
                break
        if not dup:
            deduped.append(line)
    out = {"ok": True, "app": app.get_name(), "lines": deduped,
           "elapsed_ms": round(ms, 1)}
    if fallback:
        out["no_extent_fallback"] = True
    return out


def _norm_app(s: str) -> str:
    return (s or "").lower().replace("-", "").replace("_", "").replace(" ", "")


def _inproc_match_app(match: str, Atspi, pid: int | None = None) -> object | None:
    desktop = Atspi.get_desktop(0)
    apps = []
    for i in range(desktop.get_child_count()):
        try:
            app = desktop.get_child_at_index(i)
            name = app.get_name() or ""
            if name:
                apps.append((name, app))
        except Exception:
            pass
    if pid:
        for name, app in apps:
            try:
                if app.get_process_id() == pid:
                    return app
            except Exception:
                pass
    m = _norm_app(match)
    if not m:
        return None
    for name, app in apps:
        if m in _norm_app(name):
            return app
    win = find_window(match)
    if win:
        cls = _norm_app(win.get("class") or "")
        for name, app in apps:
            n = _norm_app(name)
            if cls and (cls in n or n in cls):
                return app
    best, best_score = None, 0.0
    for name, app in apps:
        score = difflib.SequenceMatcher(None, m, _norm_app(name)).ratio()
        if score > best_score:
            best, best_score = app, score
    if best is not None and best_score >= 0.6:
        return best
    return None


def _node_texts(node, out: list, depth: int = 0, maxdepth: int = 40) -> None:
    if node is None or depth > maxdepth or len(out) > 5000:
        return
    try:
        role = node.get_role_name()
    except Exception:
        return
    try:
        name = node.get_name() or ""
    except Exception:
        name = ""
    text = name
    try:
        if not text:
            n = node.get_character_count()
            if n:
                text = node.get_text(0, n) or ""
    except Exception:
        pass
    if text.strip() and role not in ("root pane", "application"):
        out.append((role, text, node))
    try:
        n = node.get_child_count()
        for i in range(n):
            try:
                _node_texts(node.get_child_at_index(i), out, depth + 1, maxdepth)
            except Exception:
                continue
    except Exception:
        pass


def _extents(node) -> tuple[int, int, int, int] | None:
    try:
        e = node.get_extents(0)  # CoordType.SCREEN
        if e and e.width > 0:
            return (int(e.x), int(e.y), int(e.width), int(e.height))
    except Exception:
        pass
    return None


def a11y_at_point(match: str | None = None, x: int = 0, y: int = 0,
                  pid: int | None = None) -> dict:
    """返回屏幕点 (x,y) 命中的最小 a11y 内容节点（用于视觉点击后的语义防误点校验）。"""
    r = a11y_texts(match, pid=pid)
    if not r.get("ok") or not r.get("usable"):
        return {"ok": False, "tree": r.get("tree"), "error": r.get("error")}
    hits = []
    for ln in r.get("lines", []):
        if not _is_content_line(ln):
            continue
        left, top, w, h = ln["left"], ln["top"], ln["w"], ln["h"]
        if w <= 0 or h <= 0:
            continue
        if left <= x < left + w and top <= y < top + h:
            hits.append(ln)
    if not hits:
        return {"ok": False, "tree": r.get("tree"), "error": "命中点不在 a11y 内容节点内"}
    best = min(hits, key=lambda ln: ln["w"] * ln["h"])
    return {"ok": True, "text": best["text"], "role": best["role"],
            "left": best["left"], "top": best["top"], "w": best["w"], "h": best["h"]}
