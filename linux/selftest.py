#!/usr/bin/env python3
"""linux-desktop-mcp 自测：只读链路全过（截图/OCR/状态/模板/急停/签名自愈）。
不点击、不敲键 —— 物理输入的真机验证单独做，避免打扰当前桌面。
用法: uv run python selftest.py
"""

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
from linux_mcp import a11y, batch, dstate, estop, input as inp, ocr, template  # noqa: E402
from linux_mcp.screen import shoot  # noqa: E402

results = []


def check(name: str, fn):
    try:
        detail = fn()
        results.append((name, True, detail))
    except Exception as exc:  # noqa: BLE001
        results.append((name, False, f"{type(exc).__name__}: {exc}"))


check("ydotool socket 存在", lambda: inp.YDOTOOL_SOCKET)
check("Hyprland 状态可读", lambda: f"{dstate.state(max_windows=3)['count']} 个映射窗口")


def _stale_sig_selfheal():
    old = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    try:
        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = "stale-signature-for-selftest"
        live = dstate.hyprland_sig()
        assert live and live != "stale-signature-for-selftest", "未回退到存活实例"
        s = dstate.state(max_windows=2)
        assert s.get("count", 0) > 0, f"状态读取失败: {s}"
        return f"旧签名自动回退到 {live[:12]}…，窗口 {s['count']}"
    finally:
        if old is None:
            os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE", None)
        else:
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = old


check("Hyprland 旧签名自愈", _stale_sig_selfheal)
check("grim 截屏", lambda: shoot())
shot = None


def _ocr_all():
    global shot
    shot = shoot()
    lines = ocr.ocr_lines(shot)
    return f"{len(lines)} 行文字, langs={ocr._langs()}"


check("tesseract OCR（整屏）", _ocr_all)


def _find():
    lines = ocr.ocr_lines(shot)
    if not lines:
        return "整屏无文字可定位（空桌面也算通过）"
    longest = max(lines, key=lambda d: len(d["text"]))
    hit = ocr.find_text(longest["text"], png_path=shot)
    assert hit and hit.score >= 0.9, f"回查最长行失败: {longest['text'][:40]!r}"
    return f"定位 {hit.text[:30]!r} @ ({hit.x},{hit.y}) score={hit.score}"


check("文字定位回查（最长行）", _find)


def _template_roundtrip():
    info = template.capture("selftest", [300, 300, 480, 380])
    m = template.wait_match({"name": "selftest", "region": [300, 300, 480, 380],
                             "threshold": 0.9, "timeout": 2})
    assert m["score"] >= 0.9, m
    return f"{info['width']}x{info['height']} score={m['score']} {m['elapsed_ms']}ms"


check("模板匹配（内存模板）", _template_roundtrip)


def _estop_overhead():
    estop.watcher.arm()
    t = time.perf_counter()
    estop.watcher.disarm()
    ms = (time.perf_counter() - t) * 1000
    assert ms < 100, f"disarm 过慢: {ms:.1f}ms"
    return f"arm/disarm {ms:.1f}ms"


check("Esc 急停守望开销", _estop_overhead)


def _batch_pacing():
    t = time.perf_counter()
    r = batch.run([{"op": "sleep", "ms": 30}, {"op": "sleep", "ms": 30}], state_mode="none")
    ms = (time.perf_counter() - t) * 1000
    assert r.get("ok"), r
    assert ms >= 30 + 30 + 80, f"步间节拍缺失: {ms:.1f}ms"
    return f"两步 sleep 实测 {ms:.1f}ms（含步间节奏）"


check("Batch 步间节拍", _batch_pacing)


def _ocr_wordbox_precision():
    line = {
        "text": "删除 取消", "left": 100, "top": 200, "w": 560, "h": 30, "conf": 99,
        "words": [
            {"t": "删除", "x": 100, "y": 200, "w": 40, "h": 30, "conf": 99},
            {"t": "取消", "x": 560, "y": 200, "w": 40, "h": 30, "conf": 99},
        ],
    }
    hits = ocr._match_line(line, ocr._normalize_text("删除"), 0.55, False)
    assert hits, "未命中 删除"
    c = hits[0]
    assert abs(c["x"] - 120) <= 2, f"词盒中心错误: {c}"
    assert abs(c["x"] - 380) > 100, f"仍点整行中心: {c}"
    line2 = {
        "text": "ALPHA BETA GAMMA", "left": 100, "top": 300, "w": 700, "h": 30, "conf": 99,
        "words": [
            {"t": "ALPHA", "x": 100, "y": 300, "w": 60, "h": 30, "conf": 99},
            {"t": "BETA", "x": 500, "y": 300, "w": 50, "h": 30, "conf": 99},
            {"t": "GAMMA", "x": 700, "y": 300, "w": 60, "h": 30, "conf": 99},
        ],
    }
    h2 = ocr._match_line(line2, ocr._normalize_text("BETA"), 0.55, False)
    assert h2 and abs(h2[0]["x"] - 525) <= 2, f"英文词盒中心错误: {h2}"
    return f"删除中心 x={c['x']}（整行中心 380），BETA 中心 x={h2[0]['x']}"


check("OCR 词盒精确子串（非整行中心）", _ocr_wordbox_precision)


def _a11y_frame_only_quality():
    shallow = a11y._quality({"ok": True, "lines": [
        {"role": "frame", "text": "窗口标题", "left": 0, "top": 0, "w": 1000, "h": 800},
    ]})
    assert shallow["usable"] is False and shallow["tree"] == "frame-only", shallow
    rich = a11y._quality({"ok": True, "lines": [
        {"role": "frame", "text": "窗口标题", "left": 0, "top": 0, "w": 1000, "h": 800},
        {"role": "push button", "text": "发送", "left": 10, "top": 10, "w": 60, "h": 30},
    ]})
    assert rich["usable"] is True and rich["tree"] == "content", rich
    return "frame-only 判不可用（自动回退 OCR），内容节点判可用"


check("a11y frame-only 判据", _a11y_frame_only_quality)


def _batch_normalize_v151():
    sc = batch._normalize({"op": "shortcut", "keys": "ctrl+l, enter"})
    assert sc["op"] == "shortcut" and sc["keys"] == ["ctrl+l", "enter"], sc
    tp = batch._normalize({"op": "type", "text": "hi"})
    assert tp["method"] == "auto", tp
    vc = batch._normalize({"op": "visual_click", "target": "发送"})
    assert vc["refine"] is True and vc["verify"] is False, vc
    dc = batch._normalize({"op": "double_click", "loc": [1, 2]})
    assert dc["op"] == "click" and dc["count"] == 2, dc
    return "shortcut keys / type auto / visual refine=True / double_click"


check("Batch 1.5.1 归一化", _batch_normalize_v151)

print(json.dumps({n: {"ok": ok, "detail": str(d)[:120]} for n, ok, d in results}, ensure_ascii=False, indent=2))
failed = [n for n, ok, _ in results if not ok]
print(f"\n{'PASS' if not failed else 'FAIL'}: {len(results) - len(failed)}/{len(results)}" + (f"  失败: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
