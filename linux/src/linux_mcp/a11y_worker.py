"""AT-SPI 常驻桥 worker：由 a11y.py 在主进程缺 PyGObject 时以系统 python3 拉起。

协议：stdin 每行一个 JSON 请求 {"cmd": "texts"|"find"|"clickable", ...}，
stdout 每行一个 JSON 响应。常驻避免每次查询付进程启动成本。
只做只读操作（树遍历+坐标），不做任何点击/注入。
"""

import difflib
import json
import sys
import time

import gi  # 系统 python3 自带（Arch: python-gobject）
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi  # noqa: E402

MAXNODES = 3000
MAXDEPTH = 20


def desktop_apps():
    desktop = Atspi.get_desktop(0)
    out = []
    for i in range(desktop.get_child_count()):
        try:
            app = desktop.get_child_at_index(i)
            name = app.get_name() or ""
            if name:
                out.append((name.lower(), app))
        except Exception:
            pass
    return out


def _norm(s):
    """应用名归一化：Chrome 在 a11y 总线上的名字是 'google chrome'（空格），
    Hyprland class 是 'google-chrome'（连字符）——去掉分隔符再比（实测踩过）。"""
    return (s or "").lower().replace("-", "").replace("_", "").replace(" ", "")


def match_app(match):
    apps = desktop_apps()
    m = _norm(match)
    if not m:
        return None
    for name, app in apps:
        if m in _norm(name):
            return app
    return None


def node_texts(node, out, depth=0):
    if node is None or depth > MAXDEPTH or len(out) > MAXNODES:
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
                node_texts(node.get_child_at_index(i), out, depth + 1)
            except Exception:
                continue
    except Exception:
        pass


def extents(node):
    try:
        e = node.get_extents(0)  # CoordType.SCREEN
        if e and e.width > 0:
            return (int(e.x), int(e.y), int(e.width), int(e.height))
    except Exception:
        pass
    return None


def collect(match):
    t0 = time.perf_counter()
    app = match_app(match)
    if app is None:
        return {"ok": False, "error": f"目标应用不在 a11y 总线上: {match!r}"}
    raw = []
    try:
        for i in range(app.get_child_count()):
            try:
                node_texts(app.get_child_at_index(i), raw, 0)
            except Exception:
                continue
    except Exception as e:
        return {"ok": False, "error": f"a11y 树遍历失败: {e}"}
    lines = []
    for role, text, node in raw:
        ext = extents(node)
        if ext is None:
            continue
        x, y, w, h = ext
        lines.append({"text": text.strip()[:400], "role": role,
                      "left": x, "top": y, "w": w, "h": h})
    return {"ok": True, "app": app.get_name(), "lines": lines,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}


CLICKABLE = {"push button", "toggle button", "check box", "radio button",
             "menu item", "menu", "link", "page tab", "combo box", "switch"}


def handle(req):
    cmd = req.get("cmd")
    if cmd == "apps":
        return {"ok": True, "apps": [n for n, _ in desktop_apps()]}
    if cmd == "texts":
        return collect(req.get("match", ""))
    if cmd == "find":
        r = collect(req.get("match", ""))
        if not r.get("ok"):
            return r
        q = (req.get("query") or "").strip().lower()
        min_score = req.get("min_score", 0.55)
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
            return {"ok": False, "error": f"a11y 树中未找到文字: {q!r}",
                    "elapsed_ms": r.get("elapsed_ms")}
        return {"ok": True, "text": best["text"], "role": best["role"],
                "score": round(best_score, 3),
                "x": best["left"] + best["w"] // 2, "y": best["top"] + best["h"] // 2,
                "left": best["left"], "top": best["top"], "w": best["w"], "h": best["h"],
                "app": r["app"], "elapsed_ms": r.get("elapsed_ms")}
    if cmd == "clickable":
        r = collect(req.get("match", ""))
        if not r.get("ok"):
            return r
        return {"ok": True, "app": r["app"],
                "items": [l for l in r["lines"] if l["role"] in CLICKABLE]}
    return {"ok": False, "error": f"未知命令: {cmd!r}"}


def main():
    # 告诉父进程 worker 就绪
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            print(json.dumps({"ok": False, "error": "bad json"}), flush=True)
            continue
        try:
            resp = handle(req)
        except Exception as e:
            resp = {"ok": False, "error": f"worker 异常: {e}"}
        print(json.dumps(resp, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
