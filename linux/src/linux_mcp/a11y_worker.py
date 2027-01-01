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

MAXNODES = 5000
# Electron 内置浏览器 webview 的页面内容在 AT-SPI 树里可到 25-35 层（实测 DSH），
# 20 层会整段漏掉页面文字/按钮 → 曾导致 a11y 命中不到内置浏览器内容而误回退 OCR。
MAXDEPTH = 40
# 单次 a11y 查询预算：LibreOffice Calc 等表格的表格节点可能有巨大子节点数/深树，
# 旧版无上限遍历会卡住数十秒并把 soffice 拖到 70%+ CPU；超预算立即中止并让调用方回退 OCR。
DEFAULT_MAX_MS = 2500


class _BudgetExceeded(Exception):
    pass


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


def match_app(match, pid=None):
    """按 AT-SPI 应用名匹配；先按进程号精确匹配（窗口 pid 最可靠）。

    Hyprland class 与 AT-SPI 应用名可能完全不同（实测：窗口 class
    `deepseek-ai-dsh-desktop` ↔ 总线应用名 `open-deepseek-harness-desktop`），
    因此 pid 匹配失败后再做归一化子串与相似度兜底。"""
    apps = desktop_apps()
    if pid:
        for name, app in apps:
            try:
                if app.get_process_id() == pid:
                    return app
            except Exception:
                pass
    m = _norm(match)
    if not m:
        return None
    for name, app in apps:
        if m in _norm(name):
            return app
    best, best_score = None, 0.0
    for name, app in apps:
        score = difflib.SequenceMatcher(None, m, _norm(name)).ratio()
        if score > best_score:
            best, best_score = app, score
    if best is not None and best_score >= 0.6:
        return best
    return None


def _in_bounds(line, bounds):
    """只保留与目标窗口/区域相交的可见节点，过滤滚动容器外的离屏 DOM。"""
    if not bounds:
        return True
    bx, by, bw, bh = bounds
    x, y, w, h = line["left"], line["top"], line["w"], line["h"]
    if w <= 0 or h <= 0:
        return False
    return not (x + w <= bx or x >= bx + bw or y + h <= by or y >= by + bh)


def node_texts(node, out, depth=0, deadline=None):
    if node is None or depth > MAXDEPTH or len(out) > MAXNODES:
        return
    if deadline is not None and time.monotonic() > deadline:
        raise _BudgetExceeded()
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
    except Exception:
        return
    for i in range(n):
        # 关键：大表格/虚拟列表的 get_child_count 可能极大，命中预算或节点上限必须立刻
        # 抛出并退出整个循环（旧版只让递归空转，仍对每个子节点发 D-Bus 调用）。
        if len(out) > MAXNODES or (deadline is not None and time.monotonic() > deadline):
            raise _BudgetExceeded()
        try:
            child = node.get_child_at_index(i)
        except Exception:
            continue
        try:
            node_texts(child, out, depth + 1, deadline)
        except _BudgetExceeded:
            raise
        except Exception:
            continue


def extents(node):
    try:
        e = node.get_extents(0)  # CoordType.SCREEN
        if e and e.width > 0:
            return (int(e.x), int(e.y), int(e.width), int(e.height))
    except Exception:
        pass
    return None


def _dedupe(lines):
    """同一节点常被父 link/button 与子 static 各报一次同名文字；
    文本相同且矩形重叠 ≥60% 时只保留先出现的父节点（保留可点击 role）。"""
    out = []
    for line in lines:
        text = line["text"]
        x, y, w, h = line["left"], line["top"], line["w"], line["h"]
        area = w * h
        dup = False
        for prev in out[-120:]:
            if prev["text"] != text:
                continue
            px, py, pw, ph = prev["left"], prev["top"], prev["w"], prev["h"]
            ix = max(0, min(px + pw, x + w) - max(px, x))
            iy = max(0, min(py + ph, y + h) - max(py, y))
            inter = ix * iy
            if inter > 0 and inter >= 0.6 * min(pw * ph, area):
                dup = True
                break
        if not dup:
            out.append(line)
    return out


def collect(match, pid=None, bounds=None, max_ms=None):
    t0 = time.perf_counter()
    max_ms = DEFAULT_MAX_MS if max_ms is None else max(50, int(max_ms))
    deadline = time.monotonic() + max_ms / 1000.0
    app = match_app(match, pid=pid)
    if app is None:
        return {"ok": False, "error": f"目标应用不在 a11y 总线上: {match!r}"}
    raw = []
    truncated = False
    try:
        for i in range(app.get_child_count()):
            if time.monotonic() > deadline:
                raise _BudgetExceeded()
            try:
                node_texts(app.get_child_at_index(i), raw, 0, deadline)
            except _BudgetExceeded:
                raise
            except Exception:
                continue
    except _BudgetExceeded:
        truncated = True
    except Exception as e:
        return {"ok": False, "error": f"a11y 树遍历失败: {e}"}
    lines = []
    for role, text, node in raw:
        if time.monotonic() > deadline:
            truncated = True
            break
        ext = extents(node)
        if ext is None:
            continue
        x, y, w, h = ext
        line = {"text": text.strip()[:400], "role": role,
                "left": x, "top": y, "w": w, "h": h}
        if not _in_bounds(line, bounds):
            continue
        lines.append(line)
    elapsed = round((time.perf_counter() - t0) * 1000, 1)
    if truncated:
        return {"ok": False, "truncated": True,
                "error": (f"a11y 树遍历超时/节点过多（>{max_ms}ms，已遍历 {len(raw)} 个节点），"
                          "已中止并建议改用 read_ocr/OCR 兜底"),
                "elapsed_ms": elapsed}
    return {"ok": True, "app": app.get_name(), "lines": _dedupe(lines),
            "elapsed_ms": elapsed}


CLICKABLE = {"push button", "toggle button", "check box", "radio button",
             "menu item", "menu", "link", "page tab", "combo box", "switch"}


def _norm_cmp(s):
    import re
    import unicodedata
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"\s+", "", s)


def _pick_best(lines, q, min_score):
    best, best_score = None, 0.0
    q = _norm_cmp(q)
    for line in lines:
        t = _norm_cmp(line["text"])
        if not t:
            continue
        score = difflib.SequenceMatcher(None, q, t).ratio()
        if q and q in t:
            score = max(score, 0.95)
        if score < min_score:
            continue
        if (score > best_score + 0.001
                or (abs(score - best_score) <= 0.001 and best is not None
                    and line["role"] in CLICKABLE and best["role"] not in CLICKABLE)):
            best_score, best = score, line
    return best, best_score


def handle(req):
    cmd = req.get("cmd")
    if cmd == "apps":
        return {"ok": True, "apps": [n for n, _ in desktop_apps()]}
    if cmd == "texts":
        return collect(req.get("match", ""), req.get("pid"), req.get("bounds"), req.get("max_ms"))
    if cmd == "find":
        r = collect(req.get("match", ""), req.get("pid"), req.get("bounds"), req.get("max_ms"))
        if not r.get("ok"):
            return r
        q = (req.get("query") or "").strip().lower()
        min_score = req.get("min_score", 0.55)
        best, best_score = _pick_best(r["lines"], q, min_score)
        if best is None:
            return {"ok": False, "error": f"a11y 树中未找到文字: {q!r}",
                    "elapsed_ms": r.get("elapsed_ms")}
        return {"ok": True, "text": best["text"], "role": best["role"],
                "score": round(best_score, 3),
                "x": best["left"] + best["w"] // 2, "y": best["top"] + best["h"] // 2,
                "left": best["left"], "top": best["top"], "w": best["w"], "h": best["h"],
                "app": r["app"], "elapsed_ms": r.get("elapsed_ms")}
    if cmd == "clickable":
        r = collect(req.get("match", ""), req.get("pid"), req.get("bounds"), req.get("max_ms"))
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
