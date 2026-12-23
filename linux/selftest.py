#!/usr/bin/env python3
"""linux-desktop-mcp 自测：只读链路全过（截图/OCR/状态/ydotool socket）。
不点击、不敲键 —— 物理输入的真机验证单独做，避免打扰当前桌面。
用法: uv run python selftest.py
"""

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
from linux_mcp import dstate, input as inp, ocr  # noqa: E402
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

print(json.dumps({n: {"ok": ok, "detail": str(d)[:120]} for n, ok, d in results}, ensure_ascii=False, indent=2))
failed = [n for n, ok, _ in results if not ok]
print(f"\n{'PASS' if not failed else 'FAIL'}: {len(results) - len(failed)}/{len(results)}" + (f"  失败: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
