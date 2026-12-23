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
