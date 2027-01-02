"""Batch 执行器：一次调用串起多个动作，逐步回传结果（Batch-First）。

对齐上游 1.5.0：
- 真实步间稳态节奏（STEP_DELAY_MS，默认 120ms；旧版声明有节拍但实际零间隔）
- 精确点击 / hover / drag（真实轨迹 + 悬停 + 按下保持 + 松开停留）
- maximize_window / 模板匹配三件套（capture_template/wait_template/click_template）
- 步骤级 on_error="skip" + 跳过后前台状态校验
- 焦点守卫：绑定窗口后盲输入步遇到弹窗/焦点切换时拦截（allow_dialog 放行）
- verify_effect：点击后区域像素差分，无可见变化时报 [CLICK_NO_EFFECT]
- 增量状态回传：默认 auto（首调全量，后续只回 diff），支持 state_mode=none/full
- 执行期间自动布防 Esc 急停守望（estop.py）：物理 Esc 按下即中止整批。
"""

from __future__ import annotations

import time

from . import dstate, estop, input, ocr, template, user_activity
from .config import STEP_DELAY_MS

_BLIND_INPUT_OPS = frozenset({
    "click", "move", "type", "paste", "key", "shortcut", "scroll", "drag", "hover",
    "click_template",
})
_NO_GUARD_OPS = frozenset({
    "ensure_window", "maximize_window", "switch", "sleep", "wait", "state",
    "click_text", "invoke_text", "set_text", "wait_text", "visual_click", "visual_drag",
    "visual_check", "capture_template", "wait_template",
    "if_text", "while_not_text", "expect", "read", "await_window", "yield",
})

# 会改变界面/焦点/应用状态的步骤：协作模式下派发前检查用户是否正在用键鼠。
_USER_GUARDED_OPS = _BLIND_INPUT_OPS | frozenset({
    "click_text", "invoke_text", "set_text", "visual_click", "visual_drag",
    "ensure_window", "maximize_window", "select_cell", "paste_grid",
})

_MAX_NESTED_STEPS = 30
_MAX_CONTROL_DEPTH = 2
_MAX_WHILE_ITERS = 20

_LAST_SNAP: dict = {"snap": None}


def _sleep_interruptible(seconds: float) -> None:
    end = time.monotonic() + max(0.0, seconds)
    while True:
        if estop.watcher.triggered.is_set():
            raise KeyboardInterrupt("Esc 急停")
        left = end - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(0.03, left))


def _parse_point(value, name: str = "loc") -> tuple[int, int]:
    if isinstance(value, dict) and "x" in value and "y" in value:
        return int(value["x"]), int(value["y"])
    if isinstance(value, str):
        parts = [p.strip() for p in value.replace(" ", ",").split(",") if p.strip()]
        if len(parts) == 2:
            return int(parts[0]), int(parts[1])
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return int(value[0]), int(value[1])
    raise ValueError(f"{name} 需要 [x,y] 坐标，收到: {value!r}")


def _normalize(act: dict) -> dict:
    a = dict(act or {})
    op = str(a.get("op") or a.get("action") or "").strip().lower()
    if op == "switch":
        op = "ensure_window"
        if not a.get("match"):
            for k in ("name", "window", "title", "app"):
                if a.get(k):
                    a["match"] = a[k]
                    break
    if op in ("hotkey", "press"):
        op = "shortcut"
    if op in ("invoke", "invoke_text", "a11y_invoke"):
        op = "invoke_text"
    elif op in ("set_text", "a11y_set_text", "set_value"):
        op = "set_text"
    if op in ("double_click", "dblclick"):
        op = "click"
        a.setdefault("count", 2)
    elif op == "right_click":
        op = "click"
        a.setdefault("button", "right")
    if op == "wait":
        op = "sleep"
    if op in ("click", "move", "hover", "scroll") and "loc" not in a and "x" in a and "y" in a:
        a["loc"] = [a.pop("x"), a.pop("y")]
    if op == "click":
        if "count" not in a and "clicks" in a:
            a["count"] = a.pop("clicks")
        if "button" not in a:
            a["button"] = "left"
    elif op == "key":
        if not a.get("name") and a.get("key"):
            a["name"] = a.pop("key")
    elif op == "shortcut":
        raw = a.get("keys") or a.get("shortcut") or a.get("sequence") or a.get("key") or a.get("name")
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.split(",") if x.strip()] if "," in raw else [raw]
        a["keys"] = [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, (list, tuple)) else []
    elif op == "ensure_window":
        for k in ("match", "name", "title", "app", "window", "target"):
            if not a.get("match") and a.get(k):
                a["match"] = a[k]
                break
    elif op == "maximize_window":
        for k in ("name", "window", "title", "match"):
            if not a.get("name") and a.get(k):
                a["name"] = a[k]
                break
    elif op in ("click_text", "wait_text"):
        if not a.get("text"):
            for k in ("target", "query", "content", "name"):
                if a.get(k):
                    a["text"] = a[k]
                    break
        if not a.get("window") and a.get("match"):
            a["window"] = a["match"]
    elif op == "invoke_text":
        if not a.get("text"):
            for k in ("target", "query", "content", "name"):
                if a.get(k):
                    a["text"] = a[k]
                    break
    elif op == "set_text":
        if not a.get("text"):
            for k in ("target", "query", "content", "name"):
                if a.get(k):
                    a["text"] = a[k]
                    break
        if "value" not in a:
            for k in ("new_text", "new_value", "content"):
                if k in a:
                    a["value"] = a[k]
                    break
        if "value" not in a:
            a["value"] = ""
    elif op == "type":
        if "text" not in a:
            a["text"] = a.get("value", "")
        if "delay_ms" not in a and "delay" in a:
            a["delay_ms"] = a["delay"]
        if "method" not in a:
            a["method"] = "paste" if a.get("paste") else "auto"
    elif op == "scroll":
        if "dy" not in a:
            if "delta" in a:
                a["dy"] = a["delta"]
            elif "amount" in a:
                a["dy"] = a["amount"]
            elif "direction" in a:
                amt = abs(int(a.get("amount", 3)))
                d = str(a["direction"]).lower()
                a["dy"] = amt if d == "down" else -amt if d == "up" else 0
                a["dx"] = amt if d == "right" else -amt if d == "left" else 0
        if "dx" not in a:
            a["dx"] = 0
    elif op == "drag":
        fr = a.get("from") or a.get("from_loc") or a.get("start")
        if fr is None and isinstance(a.get("from"), list):
            fr = a["from"]
        to = a.get("to") or a.get("to_loc") or a.get("end")
        if to is None and "loc" in a:
            to = a["loc"]
        if fr is not None:
            a["from"] = fr
        if to is not None:
            a["to"] = to
    elif op == "hover":
        if "loc" not in a and "x" in a and "y" in a:
            a["loc"] = [a["x"], a["y"]]
    elif op == "select_cell":
        if not a.get("cell"):
            for k in ("range", "address", "target"):
                if a.get(k):
                    a["cell"] = a[k]
                    break
    elif op == "paste_grid":
        if "rows" not in a and "data" in a:
            a["rows"] = a["data"]
        if not a.get("start"):
            for k in ("cell", "address"):
                if a.get(k):
                    a["start"] = a[k]
                    break
    elif op == "read_cells":
        if not a.get("cells") and not a.get("range"):
            for k in ("addresses", "address"):
                if a.get(k):
                    a["cells"] = a[k]
                    break
    elif op == "visual_click":
        if not a.get("target"):
            for k in ("text", "description", "query"):
                if a.get(k):
                    a["target"] = a[k]
                    break
        if "verify" not in a:
            a["verify"] = False
        if "refine" not in a:
            a["refine"] = True
    elif op == "visual_drag":
        if not a.get("from_target"):
            for k in ("from", "start"):
                if a.get(k):
                    a["from_target"] = a[k]
                    break
        if not a.get("to_target"):
            for k in ("to", "end"):
                if a.get(k):
                    a["to_target"] = a[k]
                    break
    elif op == "visual_check":
        if not a.get("question"):
            for k in ("target", "text"):
                if a.get(k):
                    a["question"] = a[k]
                    break
    elif op in ("capture_template", "wait_template", "click_template"):
        if not a.get("name") and a.get("template"):
            a["name"] = a["template"]
    elif op == "sleep":
        if "ms" not in a and "duration" in a:
            a["ms"] = float(a["duration"]) * 1000
    elif op in ("if_text", "while_not_text"):
        if not a.get("text"):
            for k in ("target", "query", "content", "name"):
                if a.get(k):
                    a["text"] = a[k]
                    break
    elif op == "await_window":
        if not a.get("name"):
            for k in ("match", "window", "title", "target"):
                if a.get(k):
                    a["name"] = a[k]
                    break
    elif op == "expect":
        if not a.get("text"):
            for k in ("target", "query", "content"):
                if a.get(k):
                    a["text"] = a[k]
                    break
    elif op == "read":
        if not a.get("as") and a.get("name"):
            a["as"] = a["name"]
    a["op"] = op
    return a


def _nested_actions(value, key: str) -> list[dict]:
    """解析并归一化嵌套分支/循环体（最多 30 步）；支持 JSON 字符串。"""
    if value is None:
        return []
    raw = value
    if isinstance(raw, str):
        import json
        try:
            raw = json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"{key} 不是合法 JSON 动作数组: {exc}") from exc
    if not isinstance(raw, list):
        raise ValueError(f"{key} 需要动作数组")
    if len(raw) > _MAX_NESTED_STEPS:
        raise ValueError(f"{key} 最多 {_MAX_NESTED_STEPS} 步（当前 {len(raw)} 步）")
    out: list[dict] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"{key}[{idx}] 必须是动作对象")
        out.append(_normalize(item))
    return out


def _text_scope(act: dict, bound: dict | None) -> tuple[str | None, str | None]:
    eff_window = act.get("window") or _bound_match(bound)
    region = act.get("region")
    if eff_window and region is None:
        c = dstate.find_window(eff_window)
        region = dstate.window_region(c) if c else None
    return eff_window, region


def _find_text_once(query: str, eff_window: str | None, region: str | None,
                    min_score: float = 0.55, exact: bool = False):
    from . import a11y as a11y_mod
    ah = a11y_mod.a11y_find(eff_window, query, region=region,
                            min_score=min_score, exact=exact)
    if ah.get("ok"):
        return "a11y", {"text": ah.get("text"), "x": ah["x"], "y": ah["y"],
                        "score": ah.get("score"), "role": ah.get("role")}
    hit = ocr.find_text(query, region=region, min_score=min_score, exact=exact)
    if hit:
        return "ocr", {"text": hit.text, "matched": hit.matched,
                       "x": hit.x, "y": hit.y, "score": hit.score}
    return None


def _wait_text_hit(query: str, eff_window: str | None, region: str | None,
                   min_score: float = 0.55, exact: bool = False,
                   timeout: float = 0.0):
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if estop.watcher.triggered.is_set():
            raise KeyboardInterrupt("Esc 急停")
        res = _find_text_once(query, eff_window, region, min_score, exact)
        if res:
            return res
        remain = deadline - time.monotonic()
        if remain <= 0:
            return None
        _sleep_interruptible(min(0.15, remain))


def _bound_of(c: dict) -> dict:
    return {"address": c.get("address"), "class": c.get("class") or "",
            "title": (c.get("title") or "")[:80], "pid": c.get("pid")}


def _bound_match(bound: dict | None) -> str | None:
    if not bound:
        return None
    return bound.get("address") or bound.get("title") or bound.get("class") or None


def _bound_region(bound: dict | None) -> list[int] | None:
    """绑定窗口的屏幕矩形 [l,t,r,b]（供视觉/模板步骤自动限定在目标窗口内）。"""
    m = _bound_match(bound)
    if not m:
        return None
    c = dstate.find_window(m)
    if not c:
        return None
    try:
        x, y = int(c["at"][0]), int(c["at"][1])
        w, h = int(c["size"][0]), int(c["size"][1])
        if w > 0 and h > 0:
            return [x, y, x + w, y + h]
    except (KeyError, TypeError, ValueError, IndexError):
        pass
    return None


def _focus_guard(bound: dict | None, act: dict, idx: int) -> str | None:
    """盲输入步的焦点守卫（Linux 版模态对话框/焦点切换拦截）。

    绑定窗口后，如果当前活动窗口不再是绑定窗口：
    - 同一应用（class/pid 相同）的新窗口 → 视为模态对话框/子弹窗 [MODAL_DIALOG]
    - 其他应用 → [FOCUS_CHANGED]
    具名控件步（click_text/visual_click）不受限，可用来处理对话框；盲输入步需
    allow_dialog=true 或显式 window=... 才放行。
    """
    op = act.get("op")
    if op in _NO_GUARD_OPS or not bound or not bound.get("address"):
        return None
    if act.get("allow_dialog") is True or act.get("window"):
        return None
    if op not in _BLIND_INPUT_OPS:
        return None
    active = dstate.active_window()
    if not active or not active.get("address"):
        return None
    if active.get("address") == bound.get("address"):
        return None
    same_app = ((bound.get("pid") and active.get("pid") == bound.get("pid"))
                or (bound.get("class") and active.get("class") == bound.get("class")))
    tag = "MODAL_DIALOG" if same_app else "FOCUS_CHANGED"
    what = "模态对话框/子弹窗" if same_app else "其他程序窗口"
    return (f"[{tag}] 第 {idx} 步 ({op}) 未派发：当前活动窗口已变为{what} "
            f"{active.get('class')!r} ({active.get('title')!r})，与绑定窗口 "
            f"{bound.get('class')!r} ({bound.get('title')!r}) 不一致。"
            "先用 desktop_state / window_state 核对状态；具名控件步(click_text/visual_click)"
            "可直接操作对话框，盲输入步需标 allow_dialog=true 或 window=... 才放行。")


def _skip_state_check(bound: dict | None) -> str | None:
    """on_error=skip 后、下一步派发前校验前台仍属于绑定窗口所在应用。"""
    if not bound or not bound.get("address"):
        return None
    active = dstate.active_window()
    if not active or not active.get("address"):
        return None
    same_app = (active.get("address") == bound.get("address")
                or (bound.get("pid") and active.get("pid") == bound.get("pid"))
                or (bound.get("class") and active.get("class") == bound.get("class")))
    if same_app:
        return None
    return (f"[SKIP_STATE_INVALID] 上一步 on_error=skip 后前台已切至其他程序 "
            f"{active.get('class')!r} ({active.get('title')!r})，与绑定窗口不一致，整批暂停。"
            "先核对最新状态再决定，不要在错误状态下继续。")


def _screen_bounds() -> tuple[int, int]:
    mons = dstate.monitors()
    if not mons:
        return 1920, 1080
    return max(m["x"] + m["width"] for m in mons), max(m["y"] + m["height"] for m in mons)


def _diff_ratio(before, after) -> float:
    from PIL import ImageChops
    if before.size != after.size:
        return 1.0
    diff = ImageChops.difference(before, after)
    hist = diff.histogram()
    total = before.size[0] * before.size[1]
    if not total:
        return 0.0
    return sum(hist[13:]) / total


def _click_effect_check(step: dict, x: int, y: int, click_fn):
    """verify_effect=True：点击前后小区域灰度差分，无变化则报 [CLICK_NO_EFFECT]。"""
    if not step.get("verify_effect"):
        return click_fn(), None
    from .screen import grab_gray
    sw, sh = _screen_bounds()
    region = (max(0, x - 140), max(0, y - 100), min(sw, x + 140), min(sh, y + 100))
    before, _, _ = grab_gray(region)
    out = click_fn()
    _sleep_interruptible(0.25)
    after, _, _ = grab_gray(region)
    ratio = _diff_ratio(before, after)
    if ratio < 0.001:
        raise RuntimeError(
            f"[CLICK_NO_EFFECT] 点击 ({x},{y}) 后目标区域无可见变化 "
            f"(diff={ratio:.4f})，可能未命中或目标不响应合成点击；"
            "换 button/核对坐标或先 hover 后再点，勿盲目重放。")
    return out, round(ratio, 4)


def _state_payload(mode: str) -> dict | None:
    if mode == "none":
        return None
    try:
        from . import window_state as winstate
        cur = winstate._snapshot()
        prev = _LAST_SNAP["snap"]
        _LAST_SNAP["snap"] = cur
        active = dstate.active_window()
        active_s = f"{active.get('class')}:{active.get('title', '')[:40]}" if active else ""
        if mode == "full" or prev is None:
            out = {"mode": "full", "count": len(cur), "windows": list(cur.values()),
                   "cursor": dstate.cursor()}
            if active_s:
                out["active"] = active_s
            return out
        added = [cur[a] for a in cur.keys() - prev.keys()]
        removed = [prev[a] for a in prev.keys() - cur.keys()]
        changed = [{"now": cur[a], "was": prev[a]} for a in cur.keys() & prev.keys()
                   if cur[a] != prev[a]]
        out = {"mode": "diff", "count": len(cur), "cursor": dstate.cursor()}
        if active_s:
            out["active"] = active_s
        if added:
            out["added"] = added
        if removed:
            out["removed"] = removed
        if changed:
            out["changed"] = changed
        if not (added or removed or changed):
            out["unchanged"] = True
        return out
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def run(actions: list[dict], screenshot_at_end: bool = False,
        continue_on_error: bool = False, window: str | None = None,
        state_mode: str = "auto") -> dict:
    """执行动作列表。动作字典支持（别名兼容）：
    click {x,y|loc,button?,count?} / click_text {text,min_score?,window?,region?}
    / invoke_text {text,window?,match?,action?,min_score?,exact?} / set_text {text,value,window?,match?}
    / move {x,y} / type {text,delay_ms?,method?:auto|type|paste,modifier?:auto|ctrl|ctrl_shift} / paste {text,modifier?}
    key {name|key} / scroll {dy,dx?,x?,y?,window?} / drag {from,to,button?,duration_ms?}
    hover {x,y|loc|name,duration_ms?} / ensure_window {match|name|window}
    maximize_window {name|window} / wait_text {text,timeout?,interval?,window?,region?}
    sleep {ms|duration} / state {}
    switch {name|window}（= ensure_window 别名）
    await_window {name,timeout?,interval?,focus?} / expect {text?,absent?,timeout?,window?,region?,exact?}
    read {window?,region?,limit?,source?,as?} / yield {reason?,ms?}
    if_text {text,then:[...],else:[...],timeout?,exact?,window?,region?}
    while_not_text {text,steps:[...],max_iters?,check_first?,optional?,wait_between?,window?,region?}
    visual_click {target,window?,region?,verify?,refine?} / visual_drag {from_target,to_target,region?}
    capture_template {name,region:[l,t,r,b]} / wait_template {name,region?,threshold?,timeout?}
    click_template {name,region?,threshold?,timeout?,offset?,button?,count?,verify_effect?}
    任意步可带 on_error:"skip"|"abort"、allow_dialog:true、pause_ms。
    流程控制嵌套深度上限 2、每层最多 30 步、while_not_text 最多 20 轮；受 Esc 急停保护。
    yield 会暂停整批（aborted=true, abort_reason="yield", yielded=true），后续步骤不派发。
    """
    started = time.monotonic()
    estop_ok = estop.watcher.arm()
    results: list[dict] = []
    ok = True
    aborted_at = None
    abort_reason = None
    yielded_reason = None
    bound: dict | None = None
    skip_pending = False
    current_i = 0

    if state_mode not in ("auto", "diff", "full", "none"):
        state_mode = "auto"

    try:
        if window:
            if user_activity.watcher.should_yield():
                return {"ok": False,
                        "error": "[USER_INTERRUPTED] 检测到用户正在使用物理键鼠，已暂停绑定/聚焦窗口；"
                                 "不要和用户抢焦点，等用户空闲后再继续。",
                        "steps": [], "aborted": True, "aborted_at": 0,
                        "abort_reason": "user_interrupted", "estop_armed": estop_ok}
            ens = dstate.ensure_window(window)
            if not ens.get("ok"):
                return {"ok": False, "error": f"绑定窗口失败: {ens.get('error')}",
                        "steps": [], "estop_armed": estop_ok}
            bound = _bound_of(ens)
            _sleep_interruptible(STEP_DELAY_MS / 1000.0)

        work = [{"act": _normalize(a), "depth": 0} for a in (actions or [])]
        i = 0
        while i < len(work):
            item = work[i]
            if item.get("type") == "loop_back":
                wb = float(item.get("wait_between", 0.0))
                if wb > 0:
                    try:
                        _sleep_interruptible(wb)
                    except KeyboardInterrupt:
                        aborted_at = i
                        abort_reason = "esc_estop"
                        ok = False
                        break
                while_index = int(item["while_index"])
                body_start = int(item["body_start"])
                del work[body_start:i + 1]
                i = while_index
                continue
            act = item["act"]
            depth = int(item.get("depth", 0))
            current_i = i
            if estop.watcher.triggered.is_set():
                aborted_at = i
                ok = False
                break
            if skip_pending:
                err = _skip_state_check(bound)
                if err:
                    results.append({"i": i, "op": "state_check", "ok": False, "error": err})
                    ok = False
                    break
                skip_pending = False
            op = act.get("op") or ""
            step: dict = {"i": i, "op": op}
            if depth:
                step["depth"] = depth
            append_step = True
            failed = False
            yield_reason = None
            try:
                if not op:
                    raise ValueError("动作缺少 op 字段")
                if op in _USER_GUARDED_OPS and user_activity.watcher.should_yield():
                    raise user_activity.UserActive(
                        "[USER_INTERRUPTED] 检测到用户正在使用物理键鼠，已停止本批后续步骤并让出控制权；"
                        "不要重试/重放，先让用户操作，等用户空闲后再继续。")
                # 显式 window 的盲输入步：先切窗聚焦并更新绑定
                if op in _BLIND_INPUT_OPS and act.get("window"):
                    ens = dstate.ensure_window(act["window"])
                    if not ens.get("ok"):
                        raise RuntimeError(f"{ens.get('error')}（可见: {dstate.visible_hint()}）")
                    bound = _bound_of(ens)
                guard_err = _focus_guard(bound, act, i)
                if guard_err:
                    raise RuntimeError(guard_err)

                if op == "click":
                    x, y = _parse_point(act.get("loc"), "click.loc")
                    out, eff = _click_effect_check(
                        act, x, y,
                        lambda: input.click(x, y, act.get("button", "left"),
                                            act.get("count", 1),
                                            dwell_ms=act.get("dwell_ms"),
                                            hold_ms=act.get("hold_ms")))
                    if eff is not None:
                        step["effect_diff"] = eff
                elif op == "click_text":
                    from . import server as _server
                    eff_window = act.get("window") or _bound_match(bound)
                    res = _server.click_text(
                        act["text"], min_score=act.get("min_score", 0.55),
                        window=eff_window, region=act.get("region"),
                        exact=act.get("exact", False),
                        verify_effect=bool(act.get("verify_effect")))
                    if not res.get("ok"):
                        err = res.get("error") or f"屏幕上未找到文字: {act['text']!r}"
                        if "[CLICK_NO_EFFECT]" in err:
                            raise RuntimeError(err)
                        raise LookupError(err)
                    step["hit"] = res.get("hit")
                    step["source"] = res.get("source", "ocr")
                    if res.get("effect_diff") is not None:
                        step["effect_diff"] = res.get("effect_diff")
                elif op in ("invoke_text", "set_text"):
                    from . import server as _server
                    eff_match = act.get("match") or act.get("window") or _bound_match(bound)
                    if op == "invoke_text":
                        res = _server.a11y_invoke(
                            act["text"], match=eff_match, action=act.get("action"),
                            min_score=act.get("min_score", 0.55),
                            region=act.get("region"), exact=act.get("exact", False))
                    else:
                        res = _server.a11y_set_text(
                            act["text"], act.get("value", ""), match=eff_match,
                            min_score=act.get("min_score", 0.55),
                            region=act.get("region"), exact=act.get("exact", False))
                    if not res.get("ok"):
                        raise RuntimeError(res.get("error") or f"{op} 失败")
                    step["result"] = res
                elif op in ("select_cell", "paste_grid", "read_cells"):
                    from . import calc as calc_mod
                    eff_win = act.get("window") or _bound_match(bound)
                    if op == "select_cell":
                        res = calc_mod.select_cell(
                            act.get("cell") or act.get("range") or act.get("address") or "",
                            sheet=act.get("sheet"), window=eff_win)
                    elif op == "paste_grid":
                        res = calc_mod.paste_grid(
                            act.get("start") or act.get("cell") or "",
                            act.get("rows") or act.get("data") or [],
                            sheet=act.get("sheet"),
                            pad_rows=bool(act.get("pad_rows", False)),
                            window=eff_win,
                            verify=bool(act.get("verify", True)))
                    else:
                        res = calc_mod.read_cells(
                            cells=act.get("cells"), range=act.get("range"),
                            sheet=act.get("sheet"), window=eff_win)
                    if not res.get("ok"):
                        err = res.get("error") or f"{op} 失败"
                        if res.get("user_interrupted"):
                            raise user_activity.UserActive(err)
                        raise RuntimeError(err)
                    step["result"] = res
                elif op == "ensure_window":
                    ens = dstate.ensure_window(act["match"])
                    if not ens.get("ok"):
                        raise LookupError(f"{ens.get('error')}（可见: {dstate.visible_hint()}）")
                    bound = _bound_of(ens)
                    step["window"] = ens
                elif op == "maximize_window":
                    res = dstate.maximize_window(act.get("name") or act.get("window") or "")
                    if not res.get("ok"):
                        raise RuntimeError(res.get("error") or "maximize_window 失败")
                    step["window"] = res
                    if bound is not None:
                        bound.update({"address": res.get("address") or bound.get("address"),
                                      "class": res.get("class") or bound.get("class"),
                                      "title": res.get("title") or bound.get("title")})
                elif op == "visual_click":
                    from . import vision
                    if act.get("window"):
                        ens = dstate.ensure_window(act["window"])
                        if not ens.get("ok"):
                            raise RuntimeError(f"{ens.get('error')}（可见: {dstate.visible_hint()}）")
                        bound = _bound_of(ens)
                    vis_region = act.get("region") or _bound_region(bound)
                    hit = (vision.locate_target_verified(act["target"], region=vis_region)
                           if act.get("verify", False)
                           else vision.locate_target(act["target"], region=vis_region))
                    if not hit.get("found"):
                        raise LookupError(f"视觉小脑未找到目标: {act['target']!r} ({hit.get('note', '')})")
                    if act.get("refine") and act.get("region") is None:
                        cx, cy = int(hit["x"]), int(hit["y"])
                        crop = [max(0, cx - 180), max(0, cy - 180), cx + 180, cy + 180]
                        try:
                            r2 = vision.locate_target(act["target"], region=crop)
                            if r2.get("found") and abs(int(r2["x"]) - cx) <= 180 and abs(int(r2["y"]) - cy) <= 180:
                                hit = dict(hit, x=int(r2["x"]), y=int(r2["y"]),
                                           refined_from=[cx, cy])
                        except Exception:
                            pass
                    mismatch = vision.check_target_mismatch(
                        act["target"], int(hit["x"]), int(hit["y"]),
                        window=act.get("window") or _bound_match(bound))
                    if mismatch:
                        raise RuntimeError(mismatch)
                    out, eff = _click_effect_check(
                        act, int(hit["x"]), int(hit["y"]),
                        lambda: input.click(int(hit["x"]), int(hit["y"])))
                    if eff is not None:
                        step["effect_diff"] = eff
                    step["hit"] = {"x": hit["x"], "y": hit["y"],
                                   "note": hit.get("note", "")}
                    if hit.get("refined_from"):
                        step["hit"]["refined_from"] = hit["refined_from"]
                elif op == "visual_drag":
                    from . import vision
                    if act.get("window"):
                        dstate.ensure_window(act["window"])
                    vis_region = act.get("region") or _bound_region(bound)
                    pair = vision.locate_pair(act["from_target"], act["to_target"],
                                              region=vis_region)
                    if not pair.get("found"):
                        raise LookupError(
                            f"视觉小脑未找到拖拽目标: {act['from_target']!r}→{act['to_target']!r}")
                    fx, fy = pair["from_loc"]
                    tx, ty = pair["to_loc"]
                    input.drag(int(fx), int(fy), int(tx), int(ty))
                    step["hit"] = {"from": [fx, fy], "to": [tx, ty]}
                elif op == "visual_check":
                    from . import vision
                    if act.get("window"):
                        dstate.ensure_window(act["window"])
                    vis_region = act.get("region") or _bound_region(bound)
                    step["result"] = vision.check_visual(act["question"], region=vis_region)
                elif op == "move":
                    x, y = _parse_point(act.get("loc"), "move.loc")
                    input.move(x, y)
                elif op == "hover":
                    if act.get("loc") is not None:
                        x, y = _parse_point(act["loc"], "hover.loc")
                    else:
                        m = template.wait_match(act)
                        x, y = m["x"], m["y"]
                        step["match"] = m
                    input.hover(x, y, int(act.get("duration_ms", 300)))
                elif op == "type":
                    input.type_text(act.get("text", ""), act.get("delay_ms", 12),
                                    method=act.get("method", "auto"),
                                    modifier=act.get("modifier"))
                elif op == "key":
                    key_name = act.get("name") or act.get("key")
                    if not key_name:
                        raise ValueError('key 动作缺少 name（或 key）字段，如 {"op":"key","name":"ctrl+l"}')
                    input.key(key_name)
                elif op == "shortcut":
                    keys = act.get("keys") or []
                    if not keys:
                        raise ValueError('shortcut 动作缺少 keys（字符串列表），如 {"op":"shortcut","keys":["ctrl+l"]}')
                    for ki, chord in enumerate(keys):
                        if estop.watcher.triggered.is_set():
                            raise KeyboardInterrupt("Esc 急停")
                        input.key(str(chord))
                        if ki < len(keys) - 1:
                            _sleep_interruptible(0.025)
                    step["keys"] = keys
                elif op == "scroll":
                    if act.get("window"):
                        ens = dstate.ensure_window(act["window"])
                        if not ens.get("ok"):
                            raise RuntimeError(f"{ens.get('error')}（可见: {dstate.visible_hint()}）")
                        bound = _bound_of(ens)
                    loc = act.get("loc")
                    if loc is not None:
                        sx, sy = _parse_point(loc, "scroll.loc")
                        input.move(sx, sy)
                    elif act.get("x") is not None:
                        input.move(int(act["x"]), int(act.get("y", act["x"])))
                    elif bound:
                        # 绑定窗口但未给滚动坐标：光标若不在绑定窗口内，先移到窗口中心，
                        # 否则滚轮会滚到光标下的其他窗口（焦点守卫拦不住滚轮误滚）。
                        br = _bound_region(bound)
                        if br:
                            l, t, r, b = br
                            cur = dstate.cursor()
                            cx, cy = cur.get("x"), cur.get("y")
                            inside = (isinstance(cx, (int, float)) and isinstance(cy, (int, float))
                                      and l <= cx < r and t <= cy < b)
                            if not inside:
                                input.move((l + r) // 2, (t + b) // 2)
                    input.scroll(int(act.get("dy", 0)), int(act.get("dx", 0)))
                elif op == "paste":
                    input.paste(act.get("text", ""), act.get("modifier"))
                elif op == "drag":
                    if act.get("from") is None or act.get("to") is None:
                        raise ValueError("drag 需要 from 和 to 坐标（[x,y]）")
                    fx, fy = _parse_point(act["from"], "drag.from")
                    tx, ty = _parse_point(act["to"], "drag.to")
                    input.drag(fx, fy, tx, ty, act.get("button", "left"),
                               int(act.get("duration_ms", 250)))
                    step["from"] = [fx, fy]
                    step["to"] = [tx, ty]
                elif op == "wait_text":
                    from . import a11y as a11y_mod
                    region = act.get("region")
                    eff_window = act.get("window") or _bound_match(bound)
                    if act.get("window"):
                        ens = dstate.ensure_window(act["window"])
                        if not ens.get("ok"):
                            raise LookupError(f"{ens.get('error')}（可见: {dstate.visible_hint()}）")
                        bound = _bound_of(ens)
                        eff_window = act["window"]
                    if eff_window and region is None:
                        c = dstate.find_window(eff_window)
                        region = dstate.window_region(c) if c else None
                    deadline = time.time() + float(act.get("timeout", 10))
                    hit = None
                    hit_source = None
                    interval = float(act.get("interval", 0.5))
                    exact = act.get("exact", False)
                    while time.time() < deadline:
                        if estop.watcher.triggered.is_set():
                            raise KeyboardInterrupt("Esc 急停")
                        t_iter = time.monotonic()
                        ah = a11y_mod.a11y_find(eff_window, act["text"], region=region,
                                                min_score=act.get("min_score", 0.55), exact=exact)
                        if ah.get("ok"):
                            step["hit"] = {"text": ah.get("text"), "x": ah["x"], "y": ah["y"],
                                           "score": ah.get("score"), "role": ah.get("role")}
                            hit_source = "a11y"
                            break
                        hit = ocr.find_text(act["text"], region=region,
                                            min_score=act.get("min_score", 0.55), exact=exact)
                        if hit:
                            step["hit"] = {"text": hit.text, "matched": hit.matched,
                                           "x": hit.x, "y": hit.y, "score": hit.score}
                            hit_source = "ocr"
                            break
                        remain = interval - (time.monotonic() - t_iter)
                        if remain > 0:
                            _sleep_interruptible(min(remain, max(0.0, deadline - time.time())))
                    if hit_source is None:
                        raise TimeoutError(f"等待文字超时: {act['text']!r}")
                    step["source"] = hit_source
                elif op == "capture_template":
                    if act.get("window"):
                        dstate.ensure_window(act["window"])
                    step["template"] = template.capture(act.get("name", "template"),
                                                        act.get("region"))
                elif op == "wait_template":
                    tpl_step = act
                    if act.get("region") is None and _bound_region(bound) is not None:
                        tpl_step = dict(act, region=_bound_region(bound))
                    step["match"] = template.wait_match(tpl_step)
                elif op == "click_template":
                    tpl_step = act
                    if act.get("region") is None and _bound_region(bound) is not None:
                        tpl_step = dict(act, region=_bound_region(bound))
                    m = template.wait_match(tpl_step)
                    cx, cy = m["x"], m["y"]
                    if act.get("offset") is not None:
                        dx, dy = _parse_point(act["offset"], "click_template.offset")
                        cx, cy = cx + dx, cy + dy
                    out, eff = _click_effect_check(
                        act, cx, cy,
                        lambda: input.click(cx, cy, act.get("button", "left"),
                                            act.get("count", 1)))
                    if eff is not None:
                        step["effect_diff"] = eff
                    step["hit"] = {"x": cx, "y": cy, "score": m.get("score"),
                                   "match_ms": m.get("elapsed_ms")}
                elif op == "sleep":
                    _sleep_interruptible(float(act.get("ms", 300)) / 1000.0)
                elif op == "state":
                    step["state"] = dstate.state(max_windows=4)
                elif op == "if_text":
                    if depth >= _MAX_CONTROL_DEPTH:
                        raise ValueError(f"if_text 嵌套深度超过上限 {_MAX_CONTROL_DEPTH}")
                    query = str(act.get("text") or "").strip()
                    if not query:
                        raise ValueError("if_text 缺少 text 字段")
                    eff_window, region = _text_scope(act, bound)
                    hit = _wait_text_hit(query, eff_window, region,
                                         min_score=float(act.get("min_score", 0.8)),
                                         exact=bool(act.get("exact", False)),
                                         timeout=float(act.get("timeout", 0.0)))
                    branch = "then" if hit else "else"
                    nested = _nested_actions(act.get(branch), f"if_text.{branch}")
                    if nested:
                        work[i + 1:i + 1] = [{"act": a, "depth": depth + 1} for a in nested]
                    step["branch"] = branch
                    step["matched"] = bool(hit)
                    step["inserted"] = len(nested)
                    if hit:
                        step["source"], step["hit"] = hit
                elif op == "while_not_text":
                    if depth >= _MAX_CONTROL_DEPTH:
                        raise ValueError(f"while_not_text 嵌套深度超过上限 {_MAX_CONTROL_DEPTH}")
                    query = str(act.get("text") or "").strip()
                    if not query:
                        raise ValueError("while_not_text 缺少 text 字段")
                    body = _nested_actions(act.get("steps"), "while_not_text.steps")
                    if not body:
                        raise ValueError("while_not_text 需要非空 steps")
                    max_iters = int(act.get("max_iters", 8))
                    if not 1 <= max_iters <= _MAX_WHILE_ITERS:
                        raise ValueError(
                            f"while_not_text 的 max_iters 必须在 1~{_MAX_WHILE_ITERS} 之间")
                    if "step" in item:
                        step = item["step"]
                        append_step = False
                    else:
                        item["step"] = step
                    iters = int(item.get("iters", 0))
                    step["iterations"] = iters
                    step["max_iters"] = max_iters
                    step["done"] = False
                    eff_window, region = _text_scope(act, bound)
                    min_score = float(act.get("min_score", 0.8))
                    exact = bool(act.get("exact", False))
                    check_first = bool(act.get("check_first", True))
                    hit = None
                    if iters >= max_iters:
                        hit = _find_text_once(query, eff_window, region, min_score, exact)
                        if hit:
                            step["found"] = True
                            step["done"] = True
                            step["source"], step["hit"] = hit
                        elif bool(act.get("optional", False)):
                            step["found"] = False
                            step["done"] = True
                        else:
                            raise RuntimeError(
                                f"[WHILE_TIMEOUT] while_not_text({query!r}) 达最大轮数 "
                                f"{max_iters} 仍未出现")
                    elif not (iters == 0 and not check_first):
                        hit = _find_text_once(query, eff_window, region, min_score, exact)
                        if hit:
                            step["found"] = True
                            step["done"] = True
                            step["source"], step["hit"] = hit
                    if not step.get("done"):
                        item["iters"] = iters + 1
                        step["iterations"] = iters + 1
                        body_start = i + 1
                        work[body_start:body_start] = [
                            {"act": a, "depth": depth + 1} for a in body
                        ]
                        work.insert(body_start + len(body), {
                            "type": "loop_back",
                            "while_index": i,
                            "body_start": body_start,
                            "wait_between": float(act.get("wait_between", 0.08)),
                        })
                elif op == "await_window":
                    name = str(act.get("name") or "").strip()
                    if not name:
                        raise ValueError("await_window 缺少 name 字段")
                    timeout = max(0.0, float(act.get("timeout", 5.0)))
                    interval = max(0.03, float(act.get("interval", 0.1)))
                    deadline = time.monotonic() + timeout
                    found = None
                    while True:
                        if estop.watcher.triggered.is_set():
                            raise KeyboardInterrupt("Esc 急停")
                        found, werr = dstate.resolve_window(name)
                        if found:
                            break
                        if werr and werr.startswith("[WINDOW_AMBIGUOUS]"):
                            raise RuntimeError(werr)
                        remain = deadline - time.monotonic()
                        if remain <= 0:
                            break
                        _sleep_interruptible(min(interval, remain))
                    if not found:
                        raise TimeoutError(
                            f"[WINDOW_TIMEOUT] await_window({name!r}) 在 {timeout:.1f}s 内未出现")
                    if act.get("focus"):
                        ens = dstate.ensure_window(name)
                        if not ens.get("ok"):
                            raise RuntimeError(ens.get("error") or f"await_window 聚焦失败: {name!r}")
                        bound = _bound_of(ens)
                        found = ens
                    step["window"] = {
                        "address": found.get("address"), "class": found.get("class"),
                        "title": (found.get("title") or "")[:80], "pid": found.get("pid"),
                        "at": found.get("at"), "size": found.get("size"),
                    }
                elif op == "expect":
                    query = str(act.get("text") or "").strip()
                    absent = str(act.get("absent") or "").strip()
                    if not query and not absent:
                        raise ValueError("expect 至少需要 text 或 absent 字段")
                    timeout = max(0.0, float(act.get("timeout", 3.0)))
                    deadline = time.monotonic() + timeout
                    min_score = float(act.get("min_score", 0.8))
                    exact = bool(act.get("exact", False))
                    eff_window, region = _text_scope(act, bound)
                    reason = ""
                    ok_expect = False
                    hit = None
                    while True:
                        if estop.watcher.triggered.is_set():
                            raise KeyboardInterrupt("Esc 急停")
                        reason = ""
                        hit = None
                        if query:
                            hit = _find_text_once(query, eff_window, region, min_score, exact)
                            if not hit:
                                reason = f"未出现 {query!r}"
                        if not reason and absent:
                            ahit = _find_text_once(absent, eff_window, region, min_score, exact)
                            if ahit:
                                reason = f"仍存在 {absent!r}"
                        if not reason:
                            ok_expect = True
                            break
                        remain = deadline - time.monotonic()
                        if remain <= 0:
                            break
                        _sleep_interruptible(min(0.15, remain))
                    if not ok_expect:
                        raise RuntimeError(
                            f"[EXPECT_TIMEOUT] expect 断言超时 ({timeout:.1f}s): {reason}")
                    if query and hit:
                        step["source"], step["hit"] = hit
                    step["matched"] = True
                    if absent:
                        step["absent"] = absent
                elif op == "read":
                    eff_window, region = _text_scope(act, bound)
                    limit = max(1, min(int(act.get("limit", 40)), 300))
                    source = str(act.get("source", "auto")).strip().lower()
                    from . import a11y as a11y_mod
                    lines: list[dict] = []
                    used = "ocr"
                    if source != "ocr":
                        ar = a11y_mod.a11y_texts(eff_window, region=region)
                        if ar.get("ok") and ar.get("usable"):
                            content = [ln for ln in ar.get("lines", [])
                                       if a11y_mod._is_content_line(ln)]
                            lines = [{"text": ln.get("text", ""), "role": ln.get("role")}
                                     for ln in content[:limit]]
                            used = "a11y"
                    if not lines and source != "a11y":
                        lines = ocr.ocr_lines(region=region)[:limit]
                        used = "ocr"
                    step["source"] = used
                    step["lines"] = lines
                    step["text"] = "\n".join(str(x.get("text", "")) for x in lines)
                    if act.get("as") or act.get("name"):
                        step["as"] = act.get("as") or act.get("name")
                elif op == "yield":
                    reason = str(act.get("reason") or "主动暂停等待主模型决策").strip()
                    ms = act.get("ms", act.get("duration_ms"))
                    if ms is not None:
                        _sleep_interruptible(float(ms) / 1000.0)
                    elif act.get("duration") is not None:
                        _sleep_interruptible(float(act.get("duration")))
                    step["reason"] = reason
                    yield_reason = reason
                    yielded_reason = reason
                else:
                    raise ValueError(f"未知动作: {op!r}")
                step["ok"] = True
                if append_step:
                    results.append(step)
                if yield_reason is not None:
                    ok = False
                    aborted_at = i
                    abort_reason = "yield"
                    break
            except KeyboardInterrupt:
                raise
            except user_activity.UserActive as exc:
                step["ok"] = False
                step["error"] = str(exc)
                if append_step:
                    results.append(step)
                ok = False
                aborted_at = i
                abort_reason = "user_interrupted"
                break
            except Exception as exc:  # noqa: BLE001 —— 逐步回传错误，不让单步炸掉整批
                failed = True
                step["ok"] = False
                step["error"] = f"{type(exc).__name__}: {exc}"
                ok = False
                if append_step:
                    results.append(step)
                if "[USER_INTERRUPTED]" in str(exc):
                    aborted_at = i
                    abort_reason = "user_interrupted"
                    break
                if act.get("on_error") == "skip":
                    step["skipped"] = True
                    skip_pending = True
                elif act.get("on_error") == "abort" or not continue_on_error:
                    break
            if not failed or continue_on_error or act.get("on_error") == "skip":
                next_item = work[i + 1] if i + 1 < len(work) else None
                if i < len(work) - 1 and not (next_item and next_item.get("type") == "loop_back"):
                    pause_ms = float(act.get("pause_ms", STEP_DELAY_MS))
                    if pause_ms > 0:
                        _sleep_interruptible(pause_ms / 1000.0)
            i += 1
    except KeyboardInterrupt:
        aborted_at = current_i
        abort_reason = "esc_estop"
        ok = False
    finally:
        estop.watcher.disarm()

    out: dict = {"ok": ok, "steps": results}
    if aborted_at is not None:
        out["aborted"] = True
        out["aborted_at"] = aborted_at
        out["abort_reason"] = abort_reason or "esc_estop"
        if abort_reason == "user_interrupted":
            out["user_interrupted"] = True
        if abort_reason == "yield":
            out["yielded"] = True
            out["yield_reason"] = yielded_reason
    out["estop_armed"] = estop_ok
    st = _state_payload(state_mode)
    if st is not None:
        out["state"] = st
    if screenshot_at_end:
        from .screen import shoot
        out["screenshot"] = shoot()
    out["elapsed_ms"] = round((time.monotonic() - started) * 1000.0, 1)
    return out
