"""Batch 执行器：一次调用串起多个动作，逐步回传结果（Batch-First）。

对齐上游 fork 的核心思想：把「快照→单步点击」改成「批量动作 + 增量状态回传」，
减少弱模型退化成单步点击的回合数。
"""

from . import dstate, input, ocr


def run(actions: list[dict], screenshot_at_end: bool = False, continue_on_error: bool = False) -> dict:
    """执行动作列表。动作字典支持：
    click {x,y,button?,count?} / click_text {text,min_score?} / move {x,y}
    type {text,delay_ms?} / key {name} / scroll {dy,dx?}
    wait_text {text,timeout?,interval?} / sleep {ms} / state {}
    """
    import time

    results = []
    ok = True
    for i, act in enumerate(actions):
        op = act.get("op") or act.get("action") or ""
        step: dict = {"i": i, "op": op}
        try:
            if op == "click":
                input.click(act["x"], act["y"], act.get("button", "left"), act.get("count", 1))
            elif op == "click_text":
                hit = ocr.find_text(act["text"], min_score=act.get("min_score", 0.55))
                if not hit:
                    raise LookupError(f"屏幕上未找到文字: {act['text']!r}")
                input.click(hit.x, hit.y)
                step["hit"] = {"text": hit.text, "x": hit.x, "y": hit.y, "score": hit.score}
            elif op == "visual_click":
                from . import vision
                hit = vision.locate_target(act["target"], region=act.get("region"))
                if not hit.get("found"):
                    raise LookupError(f"视觉小脑未找到目标: {act['target']!r} ({hit.get('note', '')})")
                input.click(hit["x"], hit["y"])
                step["hit"] = {"x": hit["x"], "y": hit["y"], "note": hit.get("note", "")}
            elif op == "visual_drag":
                from . import vision
                pair = vision.locate_pair(act["from"], act["to"], region=act.get("region"))
                if not pair.get("found"):
                    raise LookupError(f"视觉小脑未找到拖拽目标: {act['from']!r}→{act['to']!r}")
                fx, fy = pair["from_loc"]
                tx, ty = pair["to_loc"]
                from .server import _press_and_drag
                input.move(fx, fy)
                _press_and_drag(fx, fy, tx, ty)
                step["hit"] = {"from": [fx, fy], "to": [tx, ty]}
            elif op == "move":
                input.move(act["x"], act["y"])
            elif op == "type":
                input.type_text(act["text"], act.get("delay_ms", 12))
            elif op == "key":
                input.key(act["name"])
            elif op == "scroll":
                input.scroll(act.get("dy", 3), act.get("dx", 0))
            elif op == "wait_text":
                deadline = time.time() + act.get("timeout", 10)
                hit = None
                while time.time() < deadline:
                    hit = ocr.find_text(act["text"])
                    if hit:
                        break
                    time.sleep(act.get("interval", 0.8))
                if not hit:
                    raise TimeoutError(f"等待文字超时: {act['text']!r}")
                step["hit"] = {"text": hit.text, "x": hit.x, "y": hit.y, "score": hit.score}
            elif op == "sleep":
                time.sleep(act.get("ms", 300) / 1000)
            elif op == "state":
                step["state"] = dstate.state(max_windows=4)
            else:
                raise ValueError(f"未知动作: {op!r}")
            step["ok"] = True
        except Exception as exc:  # noqa: BLE001 —— 逐步回传错误，不让单步炸掉整批
            step["ok"] = False
            step["error"] = f"{type(exc).__name__}: {exc}"
            ok = False
            results.append(step)
            if not continue_on_error:
                break
            continue
        results.append(step)

    out: dict = {"ok": ok, "steps": results}
    try:
        out["state"] = dstate.state(max_windows=6)
        out["cursor"] = dstate.cursor()
    except Exception as exc:  # noqa: BLE001
        out["state"] = {"error": str(exc)}
    if screenshot_at_end:
        from .screen import shoot
        out["screenshot"] = shoot()
    return out
