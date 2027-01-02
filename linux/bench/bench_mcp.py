#!/usr/bin/env python3
"""Linux-MCP v1.6.1 隔离会话端到端基准与回归测试。

在 `desktop_session(start)` 隔离 Hyprland 里启动 foot/zenity，真实走 MCP stdio
验证终端输入（auto 粘贴 / 强制逐字 / 特殊字符 / 中文 / 长命令 / ctrl+c 恢复 /
显式 modifier 防呆 / 多行粘贴）、OCR 终端快路径/缓存、a11y 零/局部 extents 回退、
协作状态字段、剪贴板与截图，结束后 stop 并检查宿主显示器与残留。
任何断言失败退出码非 0。

用法：
    linux/.venv/bin/python linux/bench/bench_mcp.py [--quick] [--json out.json]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BIN = ROOT / ".venv" / "bin" / "linux-desktop-mcp"


def sh(cmd: str) -> str:
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return (r.stdout or "").strip()


def wait_file(path: str, timeout: float = 1.5) -> str:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if os.path.exists(path):
            try:
                txt = Path(path).read_text(encoding="utf-8", errors="replace").strip()
                if txt:
                    return txt
            except OSError:
                pass
        time.sleep(0.02)
    return ""


def rm(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


async def call(session, name: str, args: dict | None = None, timeout: float = 30.0):
    t = time.monotonic()
    try:
        res = await asyncio.wait_for(session.call_tool(name, args or {}), timeout=timeout)
        ms = round((time.monotonic() - t) * 1000, 1)
        txt = "".join(getattr(c, "text", "") or "" for c in res.content)
        try:
            data = json.loads(txt)
        except Exception:
            data = txt
        return ms, data, None
    except Exception as exc:  # noqa: BLE001
        return round((time.monotonic() - t) * 1000, 1), None, str(exc)[:300]


def med(rows: list[dict]) -> float:
    vals = [r["ms"] for r in rows if r.get("ms") is not None]
    return round(statistics.median(vals), 1) if vals else 0.0


async def run_case(session, text: str, file: str, expect: str,
                   extra: dict | None = None, clear: bool = False) -> dict:
    rm(file)
    if clear:
        await call(session, "batch", {
            "window": "foot", "state_mode": "none",
            "actions": [{"op": "key", "name": "ctrl+c"}],
        })
    action = {"op": "type", "text": text}
    if extra:
        action.update(extra)
    ms, r, err = await call(session, "batch", {
        "window": "foot", "state_mode": "none",
        "actions": [action, {"op": "key", "name": "Return"}],
    })
    got = wait_file(file)
    return {
        "ms": ms, "ok": bool(isinstance(r, dict) and r.get("ok")),
        "match": got == expect, "got": got[:80],
        "steps": (r or {}).get("steps") if isinstance(r, dict) else None,
        "error": (r or {}).get("error") if isinstance(r, dict) else None,
        "err": err,
    }


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="少量重复，跳过慢用例")
    ap.add_argument("--json", default="", help="把原始结果写入 JSON 文件")
    ap.add_argument("--bin", default=os.environ.get("LINUX_MCP_BIN") or str(DEFAULT_BIN))
    args = ap.parse_args()
    bin_path = args.bin if os.path.exists(args.bin) else (shutil.which("linux-desktop-mcp") or args.bin)
    if not os.path.exists(bin_path):
        print(f"找不到 linux-desktop-mcp: {bin_path}", file=sys.stderr)
        return 2

    workdir = tempfile.mkdtemp(prefix="lmcp-bench-")
    out: dict = {"runs": {}, "checks": {}, "quick": args.quick, "workdir": workdir}
    failures: list[str] = []
    n = 1 if args.quick else 3
    n_long = 1 if args.quick else 2

    def check(name: str, ok: bool, detail: str = "") -> None:
        out["checks"][name] = {"ok": bool(ok), "detail": detail}
        if not ok:
            failures.append(name)

    async def record(name: str, text: str, file: str, expect: str, extra=None, clear=False):
        row = await run_case(session, text, file, expect, extra=extra, clear=clear)
        out["runs"].setdefault(name, []).append(row)
        return row

    env = dict(os.environ)
    async with stdio_client(StdioServerParameters(command=bin_path, args=[], env=env)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            ms, st, err = await call(session, "desktop_session", {"action": "start", "width": 1280, "height": 720})
            out["start"] = {"ms": ms, "data": st, "err": err}
            started = bool(isinstance(st, dict) and st.get("ok"))
            check("desktop_session start", started, str(st)[:160])
            if not started:
                # 关键安全边界：start 失败时绝不能继续在宿主桌面执行输入/点击。
                await call(session, "desktop_session", {"action": "stop"})
                mons = sh("hyprctl monitors -j | python3 -c 'import json,sys; print([m.get(\"name\") for m in json.load(sys.stdin)])'")
                out["host_monitors_after"] = mons
                print("\n=== Linux-MCP v1.6.1 bench ===")
                print(f"FAIL: desktop_session start failed; aborted before touching host: {str(st)[:300]}")
                if args.json:
                    Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
                shutil.rmtree(workdir, ignore_errors=True)
                return 1
            try:
                ms, la, err = await call(session, "launch_app", {"command": "foot --title=LMCP-BENCH", "wait_window": "foot", "timeout": 8})
                out["launch_foot"] = {"ms": ms, "data": la, "err": err}
                check("launch foot", bool(isinstance(la, dict) and la.get("ok")), str(la)[:160])
                await asyncio.sleep(0.4)
                await call(session, "ensure_window", {"match": "foot"})
                await call(session, "batch", {"window": "foot", "state_mode": "none", "actions": [{"op": "key", "name": "Return"}]})

                auto_cases = [
                    ("auto_short", "echo AUTO-SHORT-{i} > {f}", "AUTO-SHORT-{i}", n),
                    ("auto_long", "echo LMCP-LONG-{i}-" + "A" * 120 + " > {f}", "LMCP-LONG-{i}-" + "A" * 120, n_long),
                    ("auto_special", "printf 'A|B>C;D$E-{i}' > {f}", "A|B>C;D$E-{i}", n),
                    ("auto_cjk", "echo '中文测试-OK-{i}' > {f}", "中文测试-OK-{i}", n),
                ]
                for name, tpl, exp_tpl, count in auto_cases:
                    f = os.path.join(workdir, f"{name}.txt")
                    for i in range(count):
                        await record(name, tpl.format(i=i, f=f), f, exp_tpl.format(i=i))

                # 强制逐字输入（对照）
                type_cases = [
                    ("force_type_short", "echo FORCE-{i} > {f}", "FORCE-{i}", n),
                    ("force_type_special", "printf 'A|B>C;D$E-{i}' > {f}", "A|B>C;D$E-{i}", n),
                    ("force_type_cjk", "echo '中文测试-OK-{i}' > {f}", "中文测试-OK-{i}", n),
                ]
                if not args.quick:
                    type_cases.append(("force_type_long", "echo LMCP-LONG-{i}-" + "B" * 120 + " > {f}", "LMCP-LONG-{i}-" + "B" * 120, 1))
                for name, tpl, exp_tpl, count in type_cases:
                    f = os.path.join(workdir, f"{name}.txt")
                    for i in range(count):
                        await record(name, tpl.format(i=i, f=f), f, exp_tpl.format(i=i), extra={"method": "type"})

                # ctrl+c 后继续输入（修饰键残留回归）
                f = os.path.join(workdir, "after-cc.txt")
                for i in range(n):
                    await record("ctrl_c_then_auto", f"echo AFTER-CC-{i} > {f}", f, f"AFTER-CC-{i}", clear=True)

                # 显式 shift_insert 在 foot 也应可用；显式 ctrl 必须报错且不污染终端
                f = os.path.join(workdir, "shift-insert.txt")
                await record("paste_shift_insert", f"echo SHIFT-INSERT > {f}", f, "SHIFT-INSERT",
                             extra={"method": "paste", "modifier": "shift_insert"})
                f = os.path.join(workdir, "multi.txt")
                await record("multiline_paste", f"echo M1 > {f}\necho M2 >> {f}", f, "M1\nM2")
                f = os.path.join(workdir, "ctrl-explicit.txt")
                row = await record("paste_explicit_ctrl", f"echo CTRL > {f}", f, "CTRL",
                                   extra={"method": "paste", "modifier": "ctrl"})
                steps = row.get("steps") or []
                explicit_err = " ".join(str(s.get("error", "")) for s in steps if isinstance(s, dict))
                check("explicit ctrl in terminal rejected", (not row["ok"]) and ("Ctrl+Shift+V" in explicit_err), explicit_err[:160])
                f = os.path.join(workdir, "recover.txt")
                await record("recover_after_explicit_ctrl", f"echo RECOVER > {f}", f, "RECOVER")

                # 基础桌面工具
                for name, tool, tool_args in [
                    ("key_return", "batch", {"window": "foot", "state_mode": "none", "actions": [{"op": "key", "name": "Return"}]}),
                    ("desktop_state", "desktop_state", {}),
                    ("window_state", "window_state", {"diff": True}),
                    ("ensure_window", "ensure_window", {"match": "foot"}),
                    ("screenshot", "screenshot", {}),
                    ("clipboard_set", "clipboard_set", {"text": "CLIP-BENCH"}),
                    ("clipboard_get", "clipboard_get", {}),
                ]:
                    for _ in range(n):
                        ms, r, err = await call(session, tool, tool_args)
                        out["runs"].setdefault(name, []).append({"ms": ms, "ok": not err})
                        if (name == "desktop_state" and isinstance(r, dict)
                                and "cooperative status fields" not in out["checks"]):
                            coop = r.get("cooperative") or {}
                            check("cooperative status fields",
                                  all(k in coop for k in ("resume_ms", "takeover", "yielding")),
                                  str(coop)[:200])
                # OCR：强制 OCR（冷/热）、auto（终端跳过 a11y）、同区域同图缓存
                n_ocr = 1 if args.quick else 2
                for _ in range(n_ocr):
                    ms, ro, err = await call(session, "read_ocr", {"window": "foot", "source": "ocr"})
                    ok = bool(isinstance(ro, dict) and ro.get("ok"))
                    out["runs"].setdefault("read_ocr_foot_force", []).append(
                        {"ms": ms, "ok": ok,
                         "cache_hit": ro.get("cache_hit") if isinstance(ro, dict) else None})
                ms, ro_auto, err = await call(session, "read_ocr", {"window": "foot"})
                out["runs"]["read_ocr_foot_auto"] = [{
                    "ms": ms,
                    "ok": bool(isinstance(ro_auto, dict) and ro_auto.get("ok")),
                    "cache_hit": ro_auto.get("cache_hit") if isinstance(ro_auto, dict) else None,
                }]
                check("read_ocr foot auto falls back OCR",
                      bool(isinstance(ro_auto, dict) and ro_auto.get("ok")
                           and ro_auto.get("source") == "ocr"),
                      str(ro_auto)[:160] if not isinstance(ro_auto, dict)
                      else f"source={ro_auto.get('source')} err={err}")
                ms_eng, ro_eng, err_eng = await call(
                    session, "read_ocr", {"window": "foot", "source": "ocr", "lang": "eng"})
                out["runs"]["read_ocr_foot_eng"] = [{
                    "ms": ms_eng,
                    "ok": bool(isinstance(ro_eng, dict) and ro_eng.get("ok")),
                    "lang": ro_eng.get("lang") if isinstance(ro_eng, dict) else None,
                    "cache_hit": ro_eng.get("cache_hit") if isinstance(ro_eng, dict) else None,
                }]
                check("read_ocr lang=eng fast path",
                      bool(isinstance(ro_eng, dict) and ro_eng.get("ok")
                           and ro_eng.get("lang") == "eng"),
                      str(ro_eng)[:160] if not isinstance(ro_eng, dict)
                      else f"lang={ro_eng.get('lang')} err={err_eng}")
                ms1, r1, e1 = await call(session, "read_ocr", {"region": "0,0,640,120", "source": "ocr"})
                ms2, r2, e2 = await call(session, "read_ocr", {"region": "0,0,640,120", "source": "ocr"})
                out["runs"]["read_ocr_region_cache"] = [
                    {"ms": ms1, "ok": bool(isinstance(r1, dict) and r1.get("ok")),
                     "cache_hit": r1.get("cache_hit") if isinstance(r1, dict) else None},
                    {"ms": ms2, "ok": bool(isinstance(r2, dict) and r2.get("ok")),
                     "cache_hit": r2.get("cache_hit") if isinstance(r2, dict) else None},
                ]
                check("read_ocr region cache hit",
                      bool(isinstance(r2, dict) and r2.get("ok") and r2.get("cache_hit") is True),
                      str(r2)[:160] if not isinstance(r2, dict)
                      else f"cache_hit={r2.get('cache_hit')} err={e2}")

                # zenity a11y：read_a11y 返回文本（no_extent/extent_unreliable），语义动作成功
                zenity_ok = bool(shutil.which("zenity"))
                out["zenity_installed"] = zenity_ok
                if zenity_ok:
                    zout = os.path.join(workdir, "zenity.txt")
                    cmd = f"bash -c 'zenity --entry --title=LMCP-A11Y-BENCH --text=Name? > {zout}'"
                    ms, la, err = await call(session, "launch_app", {"command": cmd, "wait_window": "LMCP-A11Y-BENCH", "timeout": 8})
                    out["launch_zenity"] = {"ms": ms, "data": la, "err": err}
                    check("launch zenity", bool(isinstance(la, dict) and la.get("ok")), str(la)[:160])
                    await asyncio.sleep(0.3)
                    ms, ra, err = await call(session, "read_a11y", {})
                    out["runs"]["read_a11y"] = [{"ms": ms, "ok": bool(isinstance(ra, dict) and ra.get("ok"))}]
                    texts = [ln.get("text", "") for ln in (ra or {}).get("lines", [])] if isinstance(ra, dict) else []
                    check("read_a11y returns zenity text", bool(isinstance(ra, dict) and ra.get("usable") and "Name?" in texts and "OK" in texts),
                          f"usable={ra.get('usable') if isinstance(ra, dict) else None} lines={texts[:8]}")
                    if not args.quick:
                        ms, ct, err = await call(session, "click_text", {"text": "Name?"})
                        out["runs"]["click_text_zenity"] = [{"ms": ms, "ok": bool(isinstance(ct, dict) and ct.get("ok"))}]
                        check("click_text falls back OCR for local extents",
                              bool(isinstance(ct, dict) and ct.get("ok") and ct.get("source") == "ocr"),
                              str(ct)[:200])
                    ms, rs, err = await call(session, "a11y_set_text", {"text": "Name?", "value": "lmcp-bench-ok"})
                    out["runs"]["a11y_set_text"] = [{"ms": ms, "ok": bool(isinstance(rs, dict) and rs.get("ok"))}]
                    check("a11y_set_text verified", bool(isinstance(rs, dict) and rs.get("ok") and rs.get("verified")), str(rs)[:160])
                    await asyncio.sleep(0.1)
                    ms, ri, err = await call(session, "a11y_invoke", {"text": "OK"})
                    out["runs"]["a11y_invoke"] = [{"ms": ms, "ok": bool(isinstance(ri, dict) and ri.get("ok"))}]
                    out["zenity"] = {"set": rs, "invoke": ri}
                    check("a11y_invoke OK", bool(isinstance(ri, dict) and ri.get("ok") and ri.get("action") == "click" and ri.get("text") == "OK"), str(ri)[:160])
                    got = wait_file(zout, timeout=2.0)
                    check("zenity output", got == "lmcp-bench-ok", repr(got[:80]))
            finally:
                ms, stop, err = await call(session, "desktop_session", {"action": "stop"})
                out["stop"] = {"ms": ms, "data": stop, "err": err}
                check("desktop_session stop", bool(isinstance(stop, dict) and stop.get("ok")), str(stop)[:160])
                mons = sh("hyprctl monitors -j | python3 -c 'import json,sys; print([m.get(\"name\") for m in json.load(sys.stdin)])'")
                out["host_monitors_after"] = mons
                check("host monitors restored", mons == "['HDMI-A-1']", mons)
                leftovers = sh("ps -eo pid,args | grep -E 'lmcpai|LMCP-BENCH|LMCP-A11Y-BENCH|zenity --entry' | grep -v grep | head -5")
                out["leftovers_after"] = leftovers
                check("no isolated leftovers", leftovers == "", leftovers)

            if not args.quick:
                # 同进程多命名会话：共享离屏输出、独立 runtime/工作区，可切换/单独停止
                try:
                    ms, m1, err = await call(session, "desktop_session", {"action": "start", "name": "ms-a"})
                    ms, m2, err = await call(session, "desktop_session", {"action": "start", "name": "ms-b"})
                    msess = (m2 or {}).get("sessions") or [] if isinstance(m2, dict) else []
                    out["multi_session"] = {"a": m1, "b": m2}
                    check("multi-session start 2",
                          bool(isinstance(m2, dict) and m2.get("ok") and m2.get("name") == "ms-b"
                               and len(msess) == 2
                               and len({s.get("workspace") for s in msess}) == 2
                               and len({s.get("headless_output") for s in msess}) == 1),
                          f"name={m2.get('name') if isinstance(m2, dict) else None} sessions={msess}"[:220])
                    ms, msw, err = await call(session, "desktop_session", {"action": "switch", "name": "ms-a"})
                    check("multi-session switch",
                          bool(isinstance(msw, dict) and msw.get("ok") and msw.get("name") == "ms-a"
                               and msw.get("active") is True), str(msw)[:160])
                    ms, msh, err = await call(session, "desktop_session", {"action": "switch", "name": "host"})
                    check("multi-session switch host keeps sessions",
                          bool(isinstance(msh, dict) and msh.get("ok") and msh.get("mode") == "host"
                               and len(msh.get("sessions") or []) == 2), str(msh)[:160])
                    ms, msd, err = await call(session, "desktop_session", {"action": "stop", "name": "ms-a"})
                    rem = [s.get("name") for s in (msd.get("sessions") or [])] if isinstance(msd, dict) else []
                    check("multi-session stop one",
                          bool(isinstance(msd, dict) and msd.get("ok") and rem == ["ms-b"]),
                          f"remaining={rem} err={err}")
                    ms, msa, err = await call(session, "desktop_session", {"action": "stop", "all": True})
                    check("multi-session stop all",
                          bool(isinstance(msa, dict) and msa.get("ok") and not msa.get("active")
                               and not (msa.get("sessions") or [])), str(msa)[:160])
                    mons2 = sh("hyprctl monitors -j | python3 -c 'import json,sys; print([m.get(\"name\") for m in json.load(sys.stdin)])'")
                    check("multi-session host clean", mons2 == "['HDMI-A-1']", mons2)
                finally:
                    await call(session, "desktop_session", {"action": "stop", "all": True})

    shutil.rmtree(workdir, ignore_errors=True)

    # 校验所有输入用例
    for name, rows in out["runs"].items():
        if name in ("paste_explicit_ctrl", "key_return", "desktop_state", "window_state",
                    "ensure_window", "screenshot", "clipboard_set", "clipboard_get",
                    "read_ocr_foot_force", "read_ocr_foot_auto", "read_ocr_foot_eng",
                    "read_ocr_region_cache",
                    "read_a11y", "click_text_zenity", "a11y_set_text", "a11y_invoke"):
            continue
        if not all(r.get("ok") and r.get("match") for r in rows):
            failures.append(f"input:{name}")

    print("\n=== Linux-MCP v1.6.1 bench ===")
    for name, rows in out["runs"].items():
        if name == "paste_explicit_ctrl":
            print(f"{name:28s} ms={med(rows):7.1f} (expected rejected)")
            continue
        ok = sum(1 for r in rows if r.get("ok", False) and r.get("match", True))
        print(f"{name:28s} n={len(rows):2d} median={med(rows):7.1f}ms pass={ok}/{len(rows)}")
    print("\nchecks:")
    for k, v in out["checks"].items():
        print(f"  {'PASS' if v['ok'] else 'FAIL'}  {k}" + (f"  [{v['detail']}]" if not v["ok"] else ""))
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    if failures:
        print(f"\nFAIL: {sorted(set(failures))}")
        return 1
    print("\nPASS: all checks and terminal cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
