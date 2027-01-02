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
            n = Atspi.Text.get_character_count(node)
            if n:
                text = Atspi.Text.get_text(node, 0, n) or ""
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
    文本相同且矩形重叠 ≥60% 时只保留一个：可交互/可编辑节点优先于静态标签
    （GTK 的 label 与 text entry 常同名且重叠，旧版会误删 text entry）。"""
    out = []
    for line in lines:
        text = line["text"]
        x, y, w, h = line["left"], line["top"], line["w"], line["h"]
        area = w * h
        replaced = False
        dup = False
        for idx in range(len(out) - 1, max(-1, len(out) - 121), -1):
            prev = out[idx]
            if prev["text"] != text:
                continue
            px, py, pw, ph = prev["left"], prev["top"], prev["w"], prev["h"]
            ix = max(0, min(px + pw, x + w) - max(px, x))
            iy = max(0, min(py + ph, y + h) - max(py, y))
            inter = ix * iy
            if inter > 0 and inter >= 0.6 * min(pw * ph, area):
                if line.get("_interactive") and not prev.get("_interactive"):
                    out[idx] = line
                    replaced = True
                dup = True
                break
        if not dup or (replaced and line not in out):
            out.append(line)
    return out


def collect(match, pid=None, bounds=None, max_ms=None, with_nodes=False):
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
    no_extent_lines = []
    outside_lines = []
    for role, text, node in raw:
        if time.monotonic() > deadline:
            truncated = True
            break
        ext = extents(node)
        no_extent = ext is None
        if no_extent:
            x = y = w = h = 0
        else:
            x, y, w, h = ext
        line = {"text": text.strip()[:400], "role": role,
                "left": x, "top": y, "w": w, "h": h}
        role_l = (role or "").lower()
        line["_interactive"] = (role_l in CLICKABLE
                                or role_l in ("text", "entry", "password text", "combo box"))
        if no_extent:
            line["no_extent"] = True
            if with_nodes:
                line["_node"] = node
                line["_no_extent"] = True
            no_extent_lines.append(line)
            continue
        if not _in_bounds(line, bounds):
            # 保留作兜底：zenity 等返回窗口局部坐标 (0,0,w,h)，按屏幕 bounds 会被全过滤；
            # 这些坐标不可靠，不能用于点击，只用于 read_a11y 文本/语义动作。
            line["no_extent"] = True
            line["extent_unreliable"] = True
            if with_nodes:
                line["_node"] = node
                line["_no_extent"] = True
            outside_lines.append(line)
            continue
        if with_nodes:
            line["_node"] = node
        lines.append(line)
    fallback = False
    if with_nodes:
        lines.extend(no_extent_lines)
        lines.extend(outside_lines)
    elif not lines and (no_extent_lines or outside_lines):
        # 所有可见节点都被 bounds 过滤（zenity 局部坐标/GTK4 extents=0）：
        # read_a11y 返回文本并标 no_extent:true；click_text 因无可靠坐标自动回退 OCR。
        lines = no_extent_lines + outside_lines
        fallback = True
    elapsed = round((time.perf_counter() - t0) * 1000, 1)
    if truncated:
        return {"ok": False, "truncated": True,
                "error": (f"a11y 树遍历超时/节点过多（>{max_ms}ms，已遍历 {len(raw)} 个节点），"
                          "已中止并建议改用 read_ocr/OCR 兜底"),
                "elapsed_ms": elapsed}
    out = {"ok": True, "app": app.get_name(), "lines": _dedupe(lines),
           "elapsed_ms": elapsed}
    if fallback:
        out["no_extent_fallback"] = True
    return out


CLICKABLE = {"push button", "toggle button", "check box", "radio button",
             "menu item", "menu", "link", "page tab", "combo box", "switch"}


def _norm_cmp(s):
    import re
    import unicodedata
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"\s+", "", s)


def _pick_best(lines, q, min_score, exact=False):
    best, best_score = None, 0.0
    q = _norm_cmp(q)
    for line in lines:
        t = _norm_cmp(line["text"])
        if not t:
            continue
        if exact:
            if t != q:
                continue
            score = 1.0
        else:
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


_NON_CONTENT = {
    "frame", "window", "root pane", "application", "filler", "panel",
    "scroll pane", "viewport", "document web", "document frame",
    "internal frame", "desktop frame", "layered pane", "glass pane",
    "split pane", "tab list", "list", "tree", "table", "tool bar",
}
_ACTION_PRIORITY = (
    "press", "click", "activate", "open", "select", "check", "uncheck",
    "toggle", "dodefault", "clickancestor",
)


def _action_names(node):
    try:
        if node.get_action_iface() is None:
            return []
        n = Atspi.Action.get_n_actions(node)
        return [Atspi.Action.get_action_name(node, i) for i in range(n)]
    except Exception:
        return []


def _choose_action(actions, requested=None):
    if not actions:
        return None
    if requested:
        for a in actions:
            if a.lower() == str(requested).strip().lower():
                return a
        return None
    low = [a.lower() for a in actions]
    for want in _ACTION_PRIORITY:
        if want in low:
            return actions[low.index(want)]
    for a in actions:
        if a.lower() not in ("showcontextmenu",):
            return a
    return None


def _find_node(req):
    q = (req.get("query") or "").strip().lower()
    min_score = req.get("min_score", 0.55)
    exact = bool(req.get("exact"))
    cmd = req.get("cmd")
    attempts = [req.get("bounds")]
    if req.get("bounds"):
        # 某些 Wayland/GTK 应用（如 zenity）AT-SPI extents 为 0，按窗口 bounds 过滤会全空；
        # 语义动作不依赖坐标，带 bounds 找不到时回退到全树再找一次。
        attempts.append(None)
    last_r = None
    for bounds in attempts:
        r = collect(req.get("match", ""), req.get("pid"), bounds,
                    req.get("max_ms"), with_nodes=True)
        if not r.get("ok"):
            return None, r
        last_r = r
        lines = [ln for ln in r.get("lines", []) if ln.get("role", "").lower() not in _NON_CONTENT]
        if cmd == "set_text":
            editable = []
            for ln in lines:
                try:
                    if ln.get("_node") is not None and ln["_node"].get_editable_text_iface() is not None:
                        editable.append(ln)
                except Exception:
                    pass
            if editable:
                lines = editable
        elif cmd == "invoke":
            actionable = []
            for ln in lines:
                acts = _action_names(ln.get("_node"))
                if any(a.lower() != "showcontextmenu" for a in acts):
                    actionable.append(ln)
            if actionable:
                lines = actionable
        best, best_score = _pick_best(lines, q, min_score, exact=exact)
        if best is not None:
            return best, r
    return None, {"ok": False, "error": f"a11y 树中未找到可操作节点: {q!r}",
                  "elapsed_ms": last_r.get("elapsed_ms") if last_r else None}

def _public(lines):
    return [{k: v for k, v in ln.items() if not k.startswith("_")} for ln in lines]


def handle(req):
    cmd = req.get("cmd")
    if cmd == "apps":
        return {"ok": True, "apps": [n for n, _ in desktop_apps()]}
    if cmd == "texts":
        r = collect(req.get("match", ""), req.get("pid"), req.get("bounds"), req.get("max_ms"))
        if isinstance(r, dict) and r.get("ok"):
            r["lines"] = _public(r.get("lines", []))
        return r
    if cmd == "find":
        r = collect(req.get("match", ""), req.get("pid"), req.get("bounds"), req.get("max_ms"))
        if not r.get("ok"):
            return r
        r["lines"] = _public(r.get("lines", []))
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
                "items": _public([l for l in r["lines"] if l["role"] in CLICKABLE])}
    if cmd == "invoke":
        best, r = _find_node(req)
        if best is None:
            return r
        node = best.pop("_node")
        actions = _action_names(node)
        chosen = _choose_action(actions, req.get("action"))
        if not chosen:
            hint = (f"可用动作: {actions}" if actions else "节点没有 Action 接口")
            return {"ok": False, "error": f"节点无法执行动作（{hint}）",
                    "text": best["text"], "role": best["role"], "actions": actions,
                    "elapsed_ms": r.get("elapsed_ms")}
        idx = [a.lower() for a in actions].index(chosen.lower())
        try:
            ok = bool(Atspi.Action.do_action(node, idx))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"AT-SPI 动作执行失败: {exc}",
                    "text": best["text"], "role": best["role"], "action": chosen,
                    "actions": actions}
        return {"ok": ok, "action": chosen, "actions": actions,
                "text": best["text"], "role": best["role"],
                "x": best["left"] + best["w"] // 2, "y": best["top"] + best["h"] // 2,
                "app": r.get("app"), "elapsed_ms": r.get("elapsed_ms")}
    if cmd == "set_text":
        best, r = _find_node(req)
        if best is None:
            return r
        node = best.pop("_node")
        value = req.get("value", "")
        try:
            editable = node.get_editable_text_iface() is not None
        except Exception:
            editable = False
        if not editable:
            return {"ok": False, "error": "节点不支持 EditableText 接口（可改用 click_text + type/paste）",
                    "text": best["text"], "role": best["role"],
                    "elapsed_ms": r.get("elapsed_ms")}
        try:
            Atspi.EditableText.set_text_contents(node, value)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"AT-SPI 设置文本失败: {exc}",
                    "text": best["text"], "role": best["role"]}
        actual = None
        try:
            actual = Atspi.Text.get_text(node, 0, Atspi.Text.get_character_count(node))
        except Exception:
            pass
        return {"ok": True, "text": best["text"], "role": best["role"],
                "value": actual if actual is not None else value,
                "verified": (actual == value) if actual is not None else None,
                "x": best["left"] + best["w"] // 2, "y": best["top"] + best["h"] // 2,
                "app": r.get("app"), "elapsed_ms": r.get("elapsed_ms")}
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
