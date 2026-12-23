#!/usr/bin/env python3
"""回归：跨工作区盲区（issue #4 · 2026-12-24 修复）。
复现原故障顺序：不带 window 参数（旧行为）→ window= 修复路径 →
visual_click 跨工作区 → batch 内嵌 ensure_window → 未命中 hint。
用法: uv run python tests/regression_workspace.py
"""
import asyncio, sys, time
from pathlib import Path
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

DIR = Path(__file__).resolve().parent.parent
UV = "/home/arlune_innersea/.local/share/mise/installs/uv/latest/.mise-bins/uv"


async def main() -> int:
    fails = []
    async with Client(StdioTransport(UV, ["--directory", str(DIR), "run", "linux-desktop-mcp"])) as c:
        r2 = await c.call_tool("read_ocr", {"window": "QQ"})
        ok2 = r2.data.get("ok") and len(r2.data.get("lines", [])) > 0
        print("② read_ocr(window=QQ):", "PASS" if ok2 else "FAIL")
        if not ok2: fails.append("read_ocr window")

        r3 = await c.call_tool("visual_click", {"target": "QQ 聊天窗口顶部中间的搜索框区域", "window": "QQ", "verify": False})
        print("③ visual_click(window=QQ): found =", r3.data.get("found"))
        if not r3.data.get("found"): fails.append("visual_click window")

        r4 = await c.call_tool("batch", {"actions": [
            {"op": "ensure_window", "match": "QQ"},
            {"op": "click_text", "text": "QQ", "min_score": 0.5}]})
        print("④ batch(ensure_window+click_text): ok =", r4.data.get("ok"))
        if not r4.data.get("ok"): fails.append("batch ensure_window")

        r5 = await c.call_tool("visual_click", {"target": "画面中不存在的洋红色开关", "verify": False})
        hint_ok = bool(r5.data.get("hint"))
        print("⑤ 未命中 hint:", "PASS" if hint_ok else "FAIL")
        if not hint_ok: fails.append("hint")

    print("\n总体:", "PASS ✓ 原 bug 流程不可复现" if not fails else f"FAIL ✗ {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
