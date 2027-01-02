"""桌面状态层：Hyprland 窗口清单（增量状态回传的数据源）与光标位置。

★ v1.5.0 关键修复：环境变量 HYPRLAND_INSTANCE_SIGNATURE 可能是重启前的旧签名
（DSH 进程继承旧会话环境时实测必现：hyprctl 报 Couldn't connect to ...socket），
因此每次调用都校验 socket 是否存在，失效时自动发现当前存活实例。
"""

import json
import os
import subprocess
import time

from .config import XDG_RUNTIME_DIR


def hyprland_sig() -> str:
    """返回当前可用的 Hyprland 实例签名：环境变量有效则用，失效自动发现。"""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or XDG_RUNTIME_DIR
    base = os.path.join(runtime, "hypr")
    env_sig = (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or "").strip()
    if env_sig:
        if os.path.exists(os.path.join(base, env_sig, ".socket.sock")):
            return env_sig
    cands = []
    if os.path.isdir(base):
        for name in os.listdir(base):
            sock = os.path.join(base, name, ".socket.sock")
            if os.path.exists(sock):
                try:
                    cands.append((os.path.getmtime(sock), name))
                except OSError:
                    cands.append((0, name))
    if cands:
        cands.sort(reverse=True)
        return cands[0][1]
    if env_sig:
        return env_sig
    raise RuntimeError("未找到 Hyprland 实例签名（设置 HYPRLAND_INSTANCE_SIGNATURE）")


def _sig() -> str:
    return hyprland_sig()


def _hyprctl(args: list[str], timeout: float = 6.0) -> str:
    cmd = ["hyprctl", "-i", _sig(), *args]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"hyprctl 失败: {(r.stderr or r.stdout).strip()[:200]}")
    return r.stdout


def _dispatch(expr: str) -> str:
    """执行 Hyprland 0.56 Lua dispatcher 表达式（裸参数会被当 Lua 解析报错）。"""
    return _hyprctl(["dispatch", expr]).strip()


def monitors() -> list[dict]:
    """当前显示器逻辑矩形列表。"""
    try:
        data = json.loads(_hyprctl(["monitors", "-j"]))
    except (RuntimeError, json.JSONDecodeError):
        return []
    out = []
    for m in data:
        try:
            out.append({
                "name": m.get("name") or "",
                "x": int(m.get("x", 0)), "y": int(m.get("y", 0)),
                "width": int(m.get("width", 1920)), "height": int(m.get("height", 1080)),
                "scale": float(m.get("scale") or 1),
                "ws": (m.get("activeWorkspace") or {}).get("id"),
                "focused": bool(m.get("focused")),
            })
        except (TypeError, ValueError):
            continue
    return out


def active_window() -> dict:
    """当前活动窗口（精简字段）；无活动窗口返回 {}。"""
    try:
        c = json.loads(_hyprctl(["activewindow", "-j"]))
    except (RuntimeError, json.JSONDecodeError):
        return {}
    if not isinstance(c, dict) or not c.get("address"):
        return {}
    ws = c.get("workspace")
    return {
        "address": c.get("address"),
        "class": c.get("class") or "",
        "title": (c.get("title") or "")[:80],
        "pid": c.get("pid"),
        "at": c.get("at"),
        "size": c.get("size"),
        "fullscreen": c.get("fullscreen", 0),
        "floating": c.get("floating", False),
        "ws": ws.get("id") if isinstance(ws, dict) else ws,
    }


def state(max_windows: int = 12) -> dict:
    """精简桌面状态：焦点窗口 + 窗口清单（标题截断，控制回传体量）。"""
    try:
        data = json.loads(_hyprctl(["clients", "-j"]))
    except (RuntimeError, json.JSONDecodeError) as exc:
        return {"error": str(exc)}
    active = active_window()
    focus_addr = active.get("address") or ""
    wins = []
    for c in data:
        if not c.get("mapped") or c.get("hidden"):
            continue
        wins.append({
            "title": (c.get("title") or "")[:60],
            "class": c.get("class") or "",
            "ws": c.get("workspace", {}).get("id") if isinstance(c.get("workspace"), dict) else c.get("workspace"),
            "at": c.get("at"), "size": c.get("size"),
            "focus": c.get("address") == focus_addr,
        })
    out = {"windows": wins[:max_windows], "count": len(wins)}
    if active:
        out["active"] = {"class": active.get("class"), "title": active.get("title"),
                         "ws": active.get("ws")}
    return out


def _focus_address() -> str:
    return active_window().get("address") or ""


def cursor() -> dict:
    out = _hyprctl(["cursorpos"]).strip()
    try:
        x, y = (int(v) for v in out.split(","))
        return {"x": x, "y": y}
    except ValueError:
        return {"raw": out}


def _client_by_address(addr: str) -> dict | None:
    try:
        data = json.loads(_hyprctl(["clients", "-j"]))
    except (RuntimeError, json.JSONDecodeError):
        return None
    for c in data:
        if (c.get("address") or "").lower() == addr.lower():
            return c
    return None


def find_windows(match: str) -> list[dict]:
    """跨全部工作区按 address/class/title 找窗口，返回最高优先级匹配列表。

    精确 title/address > 精确 class > title 子串 > class 子串；同优先级多个即歧义。
    对齐上游 [WINDOW_AMBIGUOUS]：多窗口同名 class 时不静默选第一个误操作。
    """
    m = (match or "").strip().lower()
    if not m:
        return []
    if m.startswith("0x"):
        c = _client_by_address(match.strip())
        return [c] if c else []
    try:
        data = json.loads(_hyprctl(["clients", "-j"]))
    except (RuntimeError, json.JSONDecodeError):
        return []
    ranked: list[tuple[int, dict]] = []
    for c in data:
        if not c.get("mapped") or c.get("hidden"):
            continue
        cls = (c.get("class") or "").lower()
        title = (c.get("title") or "").lower()
        if m == title:
            rank = 100
        elif m == cls:
            rank = 80
        elif m in title:
            rank = 60
        elif m in cls:
            rank = 50
        else:
            continue
        ranked.append((rank, c))
    if not ranked:
        return []
    ranked.sort(key=lambda item: -item[0])
    top = ranked[0][0]
    return [c for rank, c in ranked if rank == top]


def find_window(match: str) -> dict | None:
    """返回最高优先级匹配窗口（多候选歧义由 resolve_window/ensure_window 拦截）。"""
    cands = find_windows(match)
    return cands[0] if cands else None


def resolve_window(match: str) -> tuple[dict | None, str | None]:
    """解析唯一目标窗口；0 个或多个同优先级候选时返回错误说明。"""
    cands = find_windows(match)
    if not cands:
        return None, f"全部工作区均无匹配窗口: {match!r}"
    if len(cands) > 1:
        desc = "; ".join(
            f"{c.get('class') or '?'}:{(c.get('title') or '')[:60]!r}" for c in cands[:6])
        return None, (f"[WINDOW_AMBIGUOUS] {match!r} 匹配到 {len(cands)} 个窗口: {desc}。"
                      "请用更完整的窗口标题或 address 消歧，未发送任何输入。")
    return cands[0], None


def _clamp_to_monitor(x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
    mons = monitors()
    if not mons:
        return x, y, w, h
    # 选交集最大的显示器（无交集选焦点显示器/第一个）
    best = None
    best_area = 0
    for m in mons:
        ix = max(0, min(x + w, m["x"] + m["width"]) - max(x, m["x"]))
        iy = max(0, min(y + h, m["y"] + m["height"]) - max(y, m["y"]))
        area = ix * iy
        if area > best_area:
            best, best_area = m, area
    if best is None:
        best = next((m for m in mons if m.get("focused")), mons[0])
    mx, my, mw, mh = best["x"], best["y"], best["width"], best["height"]
    x = max(mx, min(x, mx + mw - 1))
    y = max(my, min(y, my + mh - 1))
    w = max(1, min(w, mx + mw - x))
    h = max(1, min(h, my + mh - y))
    return x, y, w, h


def window_region(c: dict, margin: int = 4) -> str:
    """窗口 → 区域串 'x,y,w,h'（带少量边距，clamp 到显示器内）。"""
    try:
        x, y = int(c.get("at", [0, 0])[0]), int(c.get("at", [0, 0])[1])
        w, h = int(c.get("size", [1920, 1080])[0]), int(c.get("size", [1920, 1080])[1])
    except (TypeError, ValueError, IndexError):
        x, y, w, h = 0, 0, 1920, 1080
    x = max(0, x - margin)
    y = max(0, y - margin)
    w += 2 * margin
    h += 2 * margin
    x, y, w, h = _clamp_to_monitor(x, y, w, h)
    return f"{x},{y},{w},{h}"


def _intersects_any_monitor(x: int, y: int, w: int, h: int) -> bool:
    for m in monitors():
        if x < m["x"] + m["width"] and x + w > m["x"] and y < m["y"] + m["height"] and y + h > m["y"]:
            return True
    return False


def _coop_yield() -> dict | None:
    from . import user_activity
    if user_activity.watcher.should_yield():
        return {"ok": False,
                "error": "[USER_INTERRUPTED] 检测到用户正在使用物理键鼠，暂不切换/抢占窗口焦点；"
                         "等用户空闲后再继续，不要和用户抢焦点。"}
    return None


def ensure_window(match: str, bring_into_view: bool = True) -> dict:
    """把目标窗口切到前台（切工作区+聚焦），使 grim/OCR/视觉可见。

    对齐上游 ensure_window：视觉工具的「目标在别的工作区」盲区由这一步消除。
    v1.5.0 增强：窗口完全落在显示器外（Hyprland scrolling 布局实测会把窗口放到
    x=2739 之类的屏外坐标）时，自动浮动并移回焦点显示器内，避免「聚焦了但看不见」。
    v1.5.6 协作模式：用户正在用键鼠时拒绝切窗/抢焦点。
    """
    blocked = _coop_yield()
    if blocked:
        return blocked
    c, err = resolve_window(match)
    if not c:
        return {"ok": False, "error": err}
    ws = c.get("workspace")
    wsid = ws.get("id") if isinstance(ws, dict) else ws
    addr = c.get("address")
    moved = False
    if bring_into_view:
        try:
            x, y = int(c.get("at", [0, 0])[0]), int(c.get("at", [0, 0])[1])
            w, h = int(c.get("size", [0, 0])[0]), int(c.get("size", [0, 0])[1])
            if w > 0 and h > 0 and not _intersects_any_monitor(x, y, w, h):
                mons = monitors()
                mon = next((m for m in mons if m.get("focused")), mons[0] if mons else None)
                if mon:
                    if not c.get("floating"):
                        _dispatch(f'hl.dsp.window.float({{ window = "address:{addr}" }})')
                        time.sleep(0.08)
                    tx = mon["x"] + max(10, (mon["width"] - w) // 2)
                    ty = mon["y"] + max(10, (mon["height"] - h) // 2)
                    _dispatch(f'hl.dsp.window.move({{ window = "address:{addr}", x = {tx}, y = {ty} }})')
                    time.sleep(0.08)
                    moved = True
                    c = _client_by_address(addr) or c
        except Exception:
            pass
    # 已经在前台且无需搬窗时直接返回，省掉 250-350ms 的盲等（read_ocr/click_text
    # 带 window= 时每次都先走这里，Capy 实测是固定开销）。
    ok = False
    last_cur: dict = {}
    if not moved:
        try:
            cur = active_window()
            last_cur = cur if isinstance(cur, dict) else {}
            if cur.get("address") == addr:
                ok = True
        except Exception:
            ok = False
    # Hyprland 0.56：dispatch 裸参数会被当 Lua 解析报 ')' expected，
    # 必须用 hl.dsp.focus({ window = ... })——聚焦跨工作区窗口会一并切过去。
    # dispatch 是异步的 → 短间隔轮询确认（实测竞态踩过；旧版固定 sleep 0.25-0.35s）。
    # v1.6.1：高负载下 hyprctl 单次调用可能数百毫秒，按 2.5s 截止时间重试并捕获
    # 异常；失败时带 active window 诊断，不再返回 error=None 的模糊结果。
    if not ok:
        deadline = time.monotonic() + 2.5
        attempt = 0
        while attempt < 30:
            blocked = _coop_yield()
            if blocked:
                return blocked
            try:
                _dispatch(f'hl.dsp.focus({{ window = "address:{addr}" }})')
            except Exception:
                pass
            time.sleep(0.06 if attempt else 0.04)
            try:
                cur = json.loads(_hyprctl(["activewindow", "-j"]))
                last_cur = cur if isinstance(cur, dict) else {}
                ok = last_cur.get("address") == addr
            except Exception:
                ok = False
            if ok:
                break
            attempt += 1
            if time.monotonic() >= deadline:
                break
    result = {
        "ok": ok,
        "address": addr,
        "pid": c.get("pid"),
        "class": c.get("class"),
        "title": (c.get("title") or "")[:50],
        "ws": wsid,
        "at": c.get("at"),
        "size": c.get("size"),
        "moved": moved,
    }
    if not ok:
        active = last_cur.get("class") or last_cur.get("title") or "none"
        result["error"] = (f"无法聚焦窗口 {match!r}（目标地址 {addr}，"
                           f"当前活动窗口 {active!r}@{last_cur.get('address')}）")
    return result


def maximize_window(match: str) -> dict:
    """最大化窗口（Hyprland fullscreen mode=1 = 铺满工作区，非独占全屏）。

    与上游 1.5.0 同语义：已最大化时返回 already_maximized，不重复切换导致还原。
    """
    c, err = resolve_window(match)
    if not c:
        return {"ok": False, "error": err}
    addr = c.get("address")
    cur_fs = c.get("fullscreen", 0)
    if cur_fs in (1, 2):
        return {"ok": True, "address": addr, "class": c.get("class"),
                "title": (c.get("title") or "")[:50], "maximized": True,
                "already_maximized": True, "fullscreen": cur_fs,
                "at": c.get("at"), "size": c.get("size")}
    # 先聚焦确保窗口在当前工作区
    ens = ensure_window(match, bring_into_view=True)
    if not ens.get("ok"):
        return ens
    if ens.get("address"):
        addr = ens["address"]
    blocked = _coop_yield()
    if blocked:
        return blocked
    _dispatch(f'hl.dsp.window.fullscreen({{ window = "address:{addr}", mode = 1 }})')
    time.sleep(0.3)
    c2 = _client_by_address(addr) or find_window(addr) or c
    ok = c2.get("fullscreen") == 1
    return {"ok": ok, "address": addr, "pid": c2.get("pid"), "class": c2.get("class"),
            "title": (c2.get("title") or "")[:50], "maximized": ok,
            "already_maximized": False, "fullscreen": c2.get("fullscreen", 0),
            "at": c2.get("at"), "size": c2.get("size")}


def visible_hint() -> str:
    """当前工作区可见窗口清单（供 found=false 时给调用方纠偏）。"""
    s = state(max_windows=15)
    return "; ".join(f"{w['class']}(ws{w.get('ws')})" for w in s.get("windows", [])) or "当前工作区无可见窗口"
