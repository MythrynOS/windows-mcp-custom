"""WindowState 增量化（对齐上游 1.0.0 的增量树思想）。

首调返回全量，后续返回与上一帧的 diff（added/removed/changed），
控制弱模型场景下的回传体量。服务进程内保留上一帧。
"""

import json

from .dstate import _hyprctl, cursor


def _snapshot() -> dict[str, dict]:
    """全量快照：address → 精简字段。"""
    try:
        data = json.loads(_hyprctl(["clients", "-j"]))
    except (RuntimeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"hyprctl 失败: {exc}") from exc
    out: dict[str, dict] = {}
    focus_addr = ""
    try:
        focus_addr = json.loads(_hyprctl(["activewindow", "-j"])).get("address") or ""
    except Exception:
        pass
    for c in data:
        if not c.get("mapped") or c.get("hidden"):
            continue
        ws = c.get("workspace")
        out[c.get("address") or f"anon-{len(out)}"] = {
            "title": (c.get("title") or "")[:60],
            "class": c.get("class") or "",
            "ws": ws.get("id") if isinstance(ws, dict) else ws,
            "at": c.get("at"),
            "size": c.get("size"),
            "focus": c.get("address") == focus_addr,
        }
    return out


def state(diff: bool = True) -> dict:
    """diff=True：与上一帧比较，返回增量；diff=False 或首调：全量。"""
    cur = _snapshot()
    prev = _LAST.get("snap")
    _LAST["snap"] = cur

    out: dict = {"count": len(cur)}
    if not diff or prev is None:
        out["mode"] = "full"
        out["windows"] = list(cur.values())
        out["cursor"] = cursor()
        return out

    added = [cur[a] for a in cur.keys() - prev.keys()]
    removed = [prev[a] for a in prev.keys() - cur.keys()]
    changed = []
    for a in cur.keys() & prev.keys():
        if cur[a] != prev[a]:
            changed.append({"now": cur[a], "was": prev[a]})
    out["mode"] = "diff"
    out["added"] = added
    out["removed"] = removed
    out["changed"] = changed
    out["cursor"] = cursor()
    return out


_LAST: dict = {"snap": None}
