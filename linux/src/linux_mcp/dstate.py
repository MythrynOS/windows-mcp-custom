"""桌面状态层：Hyprland 窗口清单（增量状态回传的数据源）与光标位置。"""

import json
import os
import subprocess

from .config import HYPRLAND_SIG, XDG_RUNTIME_DIR


def _sig() -> str:
    if HYPRLAND_SIG:
        return HYPRLAND_SIG
    base = os.path.join(XDG_RUNTIME_DIR, "hypr")
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            if os.path.exists(os.path.join(base, name, ".socket.sock")):
                return name
    raise RuntimeError("未找到 Hyprland 实例签名（设置 HYPRLAND_INSTANCE_SIGNATURE）")


def _hyprctl(args: list[str], timeout: float = 6.0) -> str:
    cmd = ["hyprctl", "-i", _sig(), *args]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"hyprctl 失败: {(r.stderr or r.stdout).strip()[:200]}")
    return r.stdout


def state(max_windows: int = 12) -> dict:
    """精简桌面状态：焦点窗口 + 窗口清单（标题截断，控制回传体量）。"""
    try:
        data = json.loads(_hyprctl(["clients", "-j"]))
    except (RuntimeError, json.JSONDecodeError) as exc:
        return {"error": str(exc)}
    wins = []
    for c in data:
        if not c.get("mapped") or c.get("hidden"):
            continue
        wins.append({
            "title": (c.get("title") or "")[:60],
            "class": c.get("class") or "",
            "ws": c.get("workspace", {}).get("id") if isinstance(c.get("workspace"), dict) else c.get("workspace"),
            "at": c.get("at"), "size": c.get("size"),
            "focus": bool(c.get("focusHistoryID") is not None and c.get("focusHistoryID") == 0)
                      or c.get("address") == _focus_address(),
        })
    return {"windows": wins[:max_windows], "count": len(wins)}


def _focus_address() -> str:
    try:
        cur = json.loads(_hyprctl(["activewindow", "-j"]))
        return cur.get("address") or ""
    except Exception:
        return ""


def cursor() -> dict:
    out = _hyprctl(["cursorpos"]).strip()
    try:
        x, y = (int(v) for v in out.split(","))
        return {"x": x, "y": y}
    except ValueError:
        return {"raw": out}


def find_window(match: str) -> dict | None:
    """跨全部工作区按 class/title 子串找窗口（大小写不敏感）。"""
    m = (match or "").lower()
    if not m:
        return None
    try:
        data = json.loads(_hyprctl(["clients", "-j"]))
    except (RuntimeError, json.JSONDecodeError):
        return None
    for c in data:
        if not c.get("mapped") or c.get("hidden"):
            continue
        if m in (c.get("class") or "").lower() or m in (c.get("title") or "").lower():
            return c
    return None


def window_region(c: dict, margin: int = 4) -> str:
    """窗口 → grim 区域串 'x,y,w,h'（带少量边距，clamp 到屏幕内）。

    OCR/视觉把识别范围从全屏裁到窗口：识别面积最小可降 80%+，是延迟优化的主要手段。
    """
    x, y = c.get("at", [0, 0])
    w, h = c.get("size", [1920, 1080])
    x = max(0, x - margin); y = max(0, y - margin)
    return f"{x},{y},{w + 2 * margin},{h + 2 * margin}"


def ensure_window(match: str) -> dict:
    """把目标窗口切到前台（切工作区+聚焦），使 grim/OCR/视觉可见。

    对齐上游 ensure_window：视觉工具的「目标在别的工作区」盲区由这一步消除。
    """
    import time

    c = find_window(match)
    if not c:
        return {"ok": False, "error": f"全部工作区均无匹配窗口: {match!r}"}
    ws = c.get("workspace")
    wsid = ws.get("id") if isinstance(ws, dict) else ws
    addr = c.get("address")
    # Hyprland 0.56：dispatch 裸参数会被当 Lua 解析报 ')' expected，
    # 必须用 hl.dsp.focus({ window = ... })——聚焦跨工作区窗口会一并切过去。
    # dispatch 是异步的，短等待后焦点可能还没落位 → 重试确认（实测竞态踩过）。
    ok = False
    for attempt in range(3):
        _hyprctl(["dispatch", f'hl.dsp.focus({{ window = "address:{addr}" }})'])
        time.sleep(0.35 if attempt else 0.25)
        try:
            cur = json.loads(_hyprctl(["activewindow", "-j"]))
            ok = cur.get("address") == addr
        except Exception:
            ok = False
        if ok:
            break
    return {
        "ok": ok,
        "class": c.get("class"),
        "title": (c.get("title") or "")[:50],
        "ws": wsid,
        "at": c.get("at"),
        "size": c.get("size"),
    }


def visible_hint() -> str:
    """当前工作区可见窗口清单（供 found=false 时给调用方纠偏）。"""
    s = state(max_windows=15)
    return "; ".join(f"{w['class']}(ws{w.get('ws')})" for w in s.get("windows", [])) or "当前工作区无可见窗口"
