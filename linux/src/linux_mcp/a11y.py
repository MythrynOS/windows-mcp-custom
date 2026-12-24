"""AT-SPI a11y 树读取层：对已上 a11y 总线的应用（GTK/Qt/Electron-with-a11y）
提供毫秒级文本与坐标读取，对齐上游 Windows 的 UIA 控件树路线。

双通道：
- 主进程有 PyGObject → 进程内直接遍历；
- 主进程无 gi（如 uv 管的纯 venv）→ 常驻系统 python3 桥进程（a11y_worker.py，
  JSON 行协议，实测稳态查询 200-400ms）。

判据链：目标应用出现在 Atspi.get_desktop() → 走本层；
不在总线上（如未启用 a11y 的 Chrome、foot 终端）→ 回退 OCR（见 ocr.py）。

坐标均为屏幕逻辑坐标（CoordType.SCREEN），与 grim/ydotool 逻辑坐标一致。
"""

from __future__ import annotations

import json
import subprocess
import threading

from .dstate import find_window

_worker_lock = threading.Lock()
_worker: dict = {"p": None}  # {"p": Popen, "w": stdin text wrapper}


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
            # ★ MCP server 进程可能缺会话环境（实测 uv run 链路丢 DBUS_SESSION_BUS_ADDRESS），
            #   worker 连不上 a11y 总线 → 显式补齐
            xdg = _os.environ.get("XDG_RUNTIME_DIR") or "/run/user/1000"
            env = {**_os.environ,
                   "XDG_RUNTIME_DIR": xdg,
                   "DBUS_SESSION_BUS_ADDRESS": _os.environ.get(
                       "DBUS_SESSION_BUS_ADDRESS", f"unix:path={xdg}/bus"),
                   "WAYLAND_DISPLAY": _os.environ.get("WAYLAND_DISPLAY", "wayland-1")}
            # 系统 python3 必须有 gi；优先找 /usr/bin/python3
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
            p.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
            p.stdin.flush()
            line = p.stdout.readline()
            if not line:
                raise RuntimeError("worker 无响应")
            return json.loads(line)
        except Exception as e:
            # worker 出问题就丢弃重启，下次调用重建
            try:
                _worker["p"].kill()
            except Exception:
                pass
            _worker["p"] = None
            return {"ok": False, "error": f"a11y 桥调用失败: {e}"}


def _match_app_hint(match: str) -> str:
    """桥通道下没有本地窗口对象，仅把 Hyprland class 作为匹配提示传给 worker。"""
    return match or ""


_CHROMIUM_CLASSES = ("chrome", "chromium", "electron", "qq", "chatgpt", "code", "dsh")


def _diagnose_offline(match: str) -> str | None:
    """目标不在 a11y 总线时的针对性诊断，区分三种情况：
    ①应用没跑 / 匹配不到窗口；②chromium 系在跑但缺双启动条件；③自绘应用本就不暴露 a11y。"""
    win = find_window(match)
    if win is None:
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
    """统一出口：给「不在 a11y 总线」类错误附诊断 hint（双通道共用）。"""
    if isinstance(r, dict) and not r.get("ok") and "不在 a11y 总线" in (r.get("error") or ""):
        hint = _diagnose_offline(match)
        if hint:
            r["error"] = f"{r['error']}。诊断: {hint}"
            r["hint"] = hint
    return r


def a11y_texts(match: str) -> dict:
    if _has_gi():
        return _enrich_offline(_inproc_texts(match), match)
    return _enrich_offline(
        _worker_call({"cmd": "texts", "match": _match_app_hint(match)}), match)


def a11y_find(match: str, query: str, min_score: float = 0.55) -> dict:
    if _has_gi():
        # 进程内：复用 worker 的匹配逻辑代价高，直接本地实现
        import difflib
        import time
        r = _inproc_texts(match)
        if not r.get("ok"):
            return _enrich_offline(r, match)
        q = (query or "").strip().lower()
        best, best_score = None, 0.0
        for line in r["lines"]:
            t = line["text"].lower()
            if not t:
                continue
            score = difflib.SequenceMatcher(None, q, t).ratio()
            if q and q in t:
                score = max(score, 0.95)
            if score >= min_score and score > best_score:
                best_score, best = score, line
        if best is None:
            return {"ok": False, "error": f"a11y 树中未找到文字: {query!r}",
                    "elapsed_ms": r.get("elapsed_ms")}
        return {"ok": True, "text": best["text"], "role": best["role"],
                "score": round(best_score, 3),
                "x": best["left"] + best["w"] // 2, "y": best["top"] + best["h"] // 2,
                "left": best["left"], "top": best["top"], "w": best["w"], "h": best["h"],
                "app": r["app"], "elapsed_ms": r.get("elapsed_ms")}
    return _enrich_offline(
        _worker_call({"cmd": "find", "match": _match_app_hint(match),
                      "query": query, "min_score": min_score}), match)


def a11y_clickable(match: str) -> dict:
    if _has_gi():
        r = _inproc_texts(match)
        if not r.get("ok"):
            return _enrich_offline(r, match)
        roles = {"push button", "toggle button", "check box", "radio button",
                 "menu item", "menu", "link", "page tab", "combo box", "switch"}
        return {"ok": True, "app": r["app"],
                "items": [l for l in r["lines"] if l["role"] in roles]}
    return _enrich_offline(
        _worker_call({"cmd": "clickable", "match": _match_app_hint(match)}), match)


# ---------------- 进程内通道（主进程有 gi 时） ----------------

def _inproc_texts(match: str) -> dict:
    import time
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
    t0 = time.perf_counter()
    app = _inproc_match_app(match, Atspi)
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
    for role, text, node in raw:
        ext = _extents(node)
        if ext is None:
            continue
        x, y, w, h = ext
        lines.append({"text": text.strip()[:400], "role": role,
                      "left": x, "top": y, "w": w, "h": h})
    ms = (time.perf_counter() - t0) * 1000
    return {"ok": True, "app": app.get_name(), "lines": lines,
            "elapsed_ms": round(ms, 1)}


def _inproc_match_app(match: str, Atspi) -> object | None:
    m = (match or "").lower()
    if not m:
        return None
    desktop = Atspi.get_desktop(0)
    apps = []
    for i in range(desktop.get_child_count()):
        try:
            app = desktop.get_child_at_index(i)
            name = app.get_name() or ""
            if name:
                apps.append((name.lower(), app))
        except Exception:
            pass
    for name, app in apps:
        if m in name:
            return app
    win = find_window(match)
    if win:
        cls = (win.get("class") or "").lower()
        for name, app in apps:
            if cls and (cls in name or name in cls):
                return app
    return None


def _node_texts(node, out: list, depth: int = 0, maxdepth: int = 20) -> None:
    if node is None or depth > maxdepth or len(out) > 3000:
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
