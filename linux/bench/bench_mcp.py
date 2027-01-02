#!/usr/bin/env python3
"""Linux-MCP v1.6.4 隔离会话端到端基准与回归测试。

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


def write_xlsx(path: str, sheets: dict[str, list[list[object]]]) -> None:
    """用标准库写最小 xlsx fixture（字符串/数字/公式），供 Calc 端到端测试使用。"""
    import zipfile
    from xml.sax.saxutils import escape

    def col(idx: int) -> str:
        s = ""
        while idx > 0:
            idx, rem = divmod(idx - 1, 26)
            s = chr(65 + rem) + s
        return s

    def attr(v: str) -> str:
        return escape(v, {'"': "&quot;"})

    names = list(sheets)
    ct = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
        '<Default Extension="xml" ContentType="application/xml"/>',
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
    ]
    for i in range(1, len(names) + 1):
        ct.append(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
    ct.append("</Types>")
    wb = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>',
    ]
    rels = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
    ]
    for i, name in enumerate(names, 1):
        wb.append(f'<sheet name="{attr(name)}" sheetId="{i}" r:id="rId{i}"/>')
        rels.append(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>')
    wb.append("</sheets></workbook>")
    rels.append("</Relationships>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "".join(ct))
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   '</Relationships>')
        z.writestr("xl/workbook.xml", "".join(wb))
        z.writestr("xl/_rels/workbook.xml.rels", "".join(rels))
        for i, (name, rows) in enumerate(sheets.items(), 1):
            row_xml = []
            for ri, row in enumerate(rows, 1):
                cells = []
                for ci, val in enumerate(row, 1):
                    if val is None or val == "":
                        continue
                    ref = f"{col(ci)}{ri}"
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                    elif isinstance(val, str) and val.startswith("="):
                        cells.append(f'<c r="{ref}"><f>{escape(val[1:])}</f></c>')
                    else:
                        cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>')
                row_xml.append(f'<row r="{ri}">{"".join(cells)}</row>')
            z.writestr(f"xl/worksheets/sheet{i}.xml",
                       '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                       '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                       + "".join(row_xml) + "</sheetData></worksheet>")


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


async def hypr_json(*args, env: dict | None = None):
    try:
        proc = await asyncio.create_subprocess_exec(
            "hyprctl", *args, env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await proc.communicate()
        return json.loads(out.decode(errors="replace") or "{}")
    except Exception:
        return None


async def focus_snapshot(env: dict | None = None):
    aw, ws, mons = await asyncio.gather(
        hypr_json("activewindow", "-j", env=env),
        hypr_json("activeworkspace", "-j", env=env),
        hypr_json("monitors", "-j", env=env))
    aw = aw if isinstance(aw, dict) else {}
    ws = ws if isinstance(ws, dict) else {}
    focused = None
    if isinstance(mons, list):
        focused = next((m.get("name") for m in mons
                        if isinstance(m, dict) and m.get("focused")), None)
    return {"aw_addr": aw.get("address"), "aw_class": aw.get("class"),
            "ws": ws.get("id"), "focused_monitor": focused}


def focus_stolen(samples: list[dict], workspace: object = None) -> bool:
    for s in samples:
        if str(s.get("focused_monitor") or "").startswith("LMCP-AI-"):
            return True
        if workspace is not None and str(s.get("ws")) == str(workspace):
            return True
        if s.get("aw_class") in ("aquamarine", "Hyprland"):
            return True
    return False


async def poll_focus(stop_evt: asyncio.Event, env: dict | None = None) -> list[dict]:
    samples: list[dict] = []
    last = None
    while not stop_evt.is_set():
        cur = await focus_snapshot(env=env)
        if cur != last:
            samples.append(cur)
            last = cur
        await asyncio.sleep(0.015)
    return samples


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
    mons_before = sh("hyprctl monitors -j | python3 -c 'import json,sys; print([m.get(\"name\") for m in json.load(sys.stdin)])'")
    out["host_monitors_before"] = mons_before
    async with stdio_client(StdioServerParameters(command=bin_path, args=[], env=env)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            start_stop = asyncio.Event()
            start_poll = asyncio.create_task(poll_focus(start_stop))
            await asyncio.sleep(0.03)
            ms, st, err = await call(session, "desktop_session", {"action": "start", "width": 1280, "height": 720})
            await asyncio.sleep(0.15)
            start_stop.set()
            start_focus = await start_poll
            out["host_focus_samples_start"] = start_focus
            out["start"] = {"ms": ms, "data": st, "err": err}
            started = bool(isinstance(st, dict) and st.get("ok"))
            check("desktop_session start", started, str(st)[:160])
            if started:
                check("desktop_session start keeps host focus",
                      not focus_stolen(start_focus, st.get("workspace"))
                      and st.get("host_focus_untouched") is True,
                      f"samples={start_focus} untouched={st.get('host_focus_untouched')} ws={st.get('workspace')}"[:300])
            if not started:
                # 关键安全边界：start 失败时绝不能继续在宿主桌面执行输入/点击。
                await call(session, "desktop_session", {"action": "stop"})
                mons = sh("hyprctl monitors -j | python3 -c 'import json,sys; print([m.get(\"name\") for m in json.load(sys.stdin)])'")
                out["host_monitors_after"] = mons
                print("\n=== Linux-MCP v1.6.4 bench ===")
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
                # LibreOffice Calc 表格读写（v1.6.2）
                calc_ok = bool(shutil.which("libreoffice"))
                out["calc_installed"] = calc_ok
                if calc_ok:
                    xlsx = os.path.join(workdir, "grid.xlsx")
                    write_xlsx(xlsx, {
                        "Sheet1": [["Name", "Qty", "Formula"], ["ITEM-001", 20, "=B2*2"], ["ITEM-002", 30, "=B3*2"]],
                        "Sheet2": [["SECOND"]],
                        "My Sheet": [["SPACED"]],
                    })
                    profile = os.path.join(workdir, "lo-profile")
                    cfg_dst = Path(profile) / "user" / "registrymodifications.xcu"
                    cfg_dst.parent.mkdir(parents=True, exist_ok=True)
                    user_cfg = Path.home() / ".config" / "libreoffice" / "4" / "user" / "registrymodifications.xcu"
                    if user_cfg.exists():
                        shutil.copy2(user_cfg, cfg_dst)
                    else:
                        cfg_dst.write_text(
                            '<?xml version="1.0" encoding="UTF-8"?>'
                            '<oor:items xmlns:oor="http://openoffice.org/2001/registry" '
                            'xmlns:xs="http://www.w3.org/2001/XMLSchema" '
                            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                            '<item oor:path="/org.openoffice.Office.Common/Misc">'
                            '<prop oor:name="FirstRun" oor:op="fuse"><value>false</value></prop>'
                            '</item></oor:items>',
                            encoding="utf-8")
                    cmd = f"libreoffice -env:UserInstallation=file://{profile} --norestore --calc {xlsx}"
                    ms, la, err = await call(session, "launch_app",
                                             {"command": cmd, "wait_window": "grid.xlsx", "timeout": 20})
                    out["launch_calc"] = {"ms": ms, "data": la, "err": err}
                    check("launch LibreOffice Calc", bool(isinstance(la, dict) and la.get("ok")), str(la)[:160])
                    await asyncio.sleep(0.8)
                    if isinstance(la, dict) and la.get("ok"):
                        ms, rc, err = await call(session, "read_cells", {"range": "A1:C3"})
                        out["runs"]["calc_read_cells"] = [{"ms": ms, "ok": bool(isinstance(rc, dict) and rc.get("ok"))}]
                        want = [["Name", "Qty", "Formula"], ["ITEM-001", "20", "40"], ["ITEM-002", "30", "60"]]
                        check("calc read_cells", bool(isinstance(rc, dict) and rc.get("ok") and rc.get("rows") == want), str(rc)[:240])
                        ms, pg, err = await call(session, "paste_grid", {"start": "E1", "rows": [["X", "Y"], [1, 2]]})
                        out["runs"]["calc_paste_grid"] = [{"ms": ms, "ok": bool(isinstance(pg, dict) and pg.get("ok"))}]
                        out["calc_paste"] = pg
                        check("calc paste_grid verified",
                              bool(isinstance(pg, dict) and pg.get("ok") and pg.get("verified") is True and pg.get("checked") == 4),
                              str(pg)[:240])
                        ms, rb, err = await call(session, "read_cells", {"range": "E1:F2"})
                        out["runs"]["calc_read_pasted"] = [{"ms": ms, "ok": bool(isinstance(rb, dict) and rb.get("ok"))}]
                        check("calc read back pasted grid",
                              bool(isinstance(rb, dict) and rb.get("ok") and rb.get("rows") == [["X", "Y"], ["1", "2"]]),
                              str(rb)[:200])
                        ms, ps, err = await call(session, "paste_grid", {"start": "A2", "rows": [["SPACED-PASTE"]], "sheet": "My Sheet"})
                        out["runs"]["calc_paste_spaced_sheet"] = [{"ms": ms, "ok": bool(isinstance(ps, dict) and ps.get("ok"))}]
                        check("calc paste_grid sheet with space",
                              bool(isinstance(ps, dict) and ps.get("ok") and ps.get("verified") is True), str(ps)[:200])
                        ms, rs, err = await call(session, "read_cells", {"range": "A1:A2", "sheet": "My Sheet"})
                        out["runs"]["calc_read_spaced_sheet"] = [{"ms": ms, "ok": bool(isinstance(rs, dict) and rs.get("ok"))}]
                        check("calc read_cells sheet with space",
                              bool(isinstance(rs, dict) and rs.get("ok") and rs.get("rows") == [["SPACED"], ["SPACED-PASTE"]]),
                              str(rs)[:200])
                        ms, bt, err = await call(session, "batch", {
                            "actions": [{"op": "select_cell", "cell": "Sheet1.A1"},
                                        {"op": "read_cells", "range": "A1:B2", "sheet": "Sheet1"}],
                            "state_mode": "none",
                        })
                        out["runs"]["calc_batch"] = [{"ms": ms, "ok": bool(isinstance(bt, dict) and bt.get("ok"))}]
                        steps = bt.get("steps") if isinstance(bt, dict) else None
                        step_rows = (steps[1].get("result") or {}).get("rows") if isinstance(steps, list) and len(steps) == 2 and isinstance(steps[1], dict) else None
                        check("calc batch select+read",
                              bool(isinstance(bt, dict) and bt.get("ok") and isinstance(steps, list) and len(steps) == 2
                                   and all(s.get("ok") for s in steps)
                                   and step_rows == [["Name", "Qty"], ["ITEM-001", "20"]]),
                              str(bt)[:240])
                # 默认隔离门控（v1.6.3）：新 MCP 进程首个桌面工具自动启动隔离会话；启动失败 fail-closed
                try:
                    ms, st_outer, err = await call(session, "desktop_session", {"action": "status"})
                    env_in = dict(os.environ)
                    if isinstance(st_outer, dict) and st_outer.get("active"):
                        env_in["XDG_RUNTIME_DIR"] = st_outer["runtime_dir"]
                        env_in["WAYLAND_DISPLAY"] = st_outer["wayland_display"]
                        env_in["HYPRLAND_INSTANCE_SIGNATURE"] = st_outer["hyprland_sig"]
                    env_in.pop("LINUX_MCP_AUTO_ISOLATE", None)
                    env_focus = dict(os.environ)
                    if isinstance(st_outer, dict) and st_outer.get("active"):
                        env_focus["XDG_RUNTIME_DIR"] = st_outer["runtime_dir"]
                        env_focus["WAYLAND_DISPLAY"] = st_outer["wayland_display"]
                        env_focus["HYPRLAND_INSTANCE_SIGNATURE"] = st_outer["hyprland_sig"]
                    async with stdio_client(StdioServerParameters(command=bin_path, args=[], env=env_in)) as (ir, iw):
                        async with ClientSession(ir, iw) as inner:
                            await inner.initialize()
                            ms, ist, err = await call(inner, "desktop_session", {"action": "status"})
                            inner_stop = asyncio.Event()
                            inner_poll = asyncio.create_task(poll_focus(inner_stop, env=env_focus))
                            await asyncio.sleep(0.03)
                            ms, ids, err = await call(inner, "desktop_state", {})
                            await asyncio.sleep(0.15)
                            inner_stop.set()
                            inner_focus = await inner_poll
                            isess = (ids or {}).get("session", {}) if isinstance(ids, dict) else {}
                            out["auto_isolate"] = {"before": ist, "state_session": isess,
                                                   "focus_samples": inner_focus}
                            check("default auto-isolate gate",
                                  bool(isinstance(ist, dict) and ist.get("mode") == "host"
                                       and ist.get("auto_isolate") is True and ist.get("host_opt_in") is False
                                       and isinstance(ids, dict) and isess.get("active") is True
                                       and isess.get("mode") == "isolated"
                                       and isess.get("auto_isolate") is True and isess.get("host_opt_in") is False),
                                  f"before={ist} after={isess}"[:240])
                            check("auto-isolate start keeps host focus",
                                  not focus_stolen(inner_focus, isess.get("workspace")),
                                  f"samples={inner_focus} ws={isess.get('workspace')}"[:300])
                            await call(inner, "desktop_session", {"action": "stop"})
                    env_bad = dict(os.environ)
                    env_bad["PATH"] = "/nonexistent"
                    env_bad.pop("LINUX_MCP_AUTO_ISOLATE", None)
                    async with stdio_client(StdioServerParameters(command=bin_path, args=[], env=env_bad)) as (br, bw):
                        async with ClientSession(br, bw) as bad:
                            await bad.initialize()
                            ms, bres, err = await call(bad, "desktop_state", {})
                            out["auto_isolate_fail_closed"] = bres
                            check("auto-isolate fail-closed",
                                  bool(isinstance(bres, dict) and bres.get("ok") is False
                                       and "ISOLATION_REQUIRED" in str(bres.get("error", ""))
                                       and bres.get("isolation") == "required"),
                                  str(bres)[:240])
                    if not args.quick:
                        async def _mp_worker(idx: int):
                            async with stdio_client(StdioServerParameters(
                                    command=bin_path, args=[], env=env_in)) as (mr, mw):
                                async with ClientSession(mr, mw) as ms_:
                                    await ms_.initialize()
                                    ms_t, ds_, err_ = await call(ms_, "desktop_state", {})
                                    sess_ = (ds_ or {}).get("session", {}) if isinstance(ds_, dict) else {}
                                    ok_ = bool(isinstance(ds_, dict) and ds_.get("ok") is not False
                                               and sess_.get("active") is True
                                               and sess_.get("mode") == "isolated")
                                    await call(ms_, "desktop_session", {"action": "stop", "all": True})
                                    return {"idx": idx, "ok": ok_, "ms": ms_t,
                                            "pid": sess_.get("pid"),
                                            "headless_output": sess_.get("headless_output"),
                                            "workspace": sess_.get("workspace"),
                                            "error": err_ or (ds_.get("error") if isinstance(ds_, dict) else None)}

                        mp_before = await hypr_json("monitors", "-j", env=env_focus)
                        mp_before_names = ([m.get("name") for m in mp_before if isinstance(m, dict)]
                                           if isinstance(mp_before, list) else [])
                        mp_stop = asyncio.Event()
                        mp_poll = asyncio.create_task(poll_focus(mp_stop, env=env_focus))
                        await asyncio.sleep(0.03)
                        mp_res = await asyncio.gather(*[_mp_worker(i) for i in range(3)],
                                                      return_exceptions=True)
                        await asyncio.sleep(0.2)
                        mp_stop.set()
                        mp_focus = await mp_poll
                        rows = [r for r in mp_res if isinstance(r, dict)]
                        outs = {r.get("headless_output") for r in rows}
                        wss = {str(r.get("workspace")) for r in rows}
                        mp_mons = await hypr_json("monitors", "-j", env=env_focus)
                        mp_names = ([m.get("name") for m in mp_mons if isinstance(m, dict)]
                                    if isinstance(mp_mons, list) else [])
                        out["multi_process_auto"] = {"workers": rows, "focus_samples": mp_focus,
                                                     "outer_monitors_before": mp_before_names,
                                                     "outer_monitors_after": mp_names}
                        check("multi-process auto-isolate concurrent",
                              len(rows) == 3 and all(r.get("ok") for r in rows)
                              and len(outs) == 3 and len(wss) == 3
                              and all(x and str(x).startswith("LMCP-AI-") for x in outs)
                              and not focus_stolen(mp_focus)
                              and not any(str(s.get("ws")) in wss for s in mp_focus)
                              and mp_names == mp_before_names
                              and not any(str(n).startswith("LMCP-AI-") for n in mp_names),
                              f"rows={rows} outs={outs} wss={wss} focus={mp_focus} mons={mp_names}"[:300])
                except Exception as exc:  # noqa: BLE001
                    check("default auto-isolate gate", False, f"{type(exc).__name__}: {exc}")
            finally:
                ms, stop, err = await call(session, "desktop_session", {"action": "stop"})
                out["stop"] = {"ms": ms, "data": stop, "err": err}
                check("desktop_session stop", bool(isinstance(stop, dict) and stop.get("ok")), str(stop)[:160])
                mons = sh("hyprctl monitors -j | python3 -c 'import json,sys; print([m.get(\"name\") for m in json.load(sys.stdin)])'")
                out["host_monitors_after"] = mons
                check("host monitors restored", mons == mons_before and "LMCP-AI-" not in mons, mons)
                leftovers = sh("ps -eo pid,args | grep -E 'lmcpai|LMCP-BENCH|LMCP-A11Y-BENCH|zenity --entry' | grep -v grep | head -5")
                out["leftovers_after"] = leftovers
                check("no isolated leftovers", leftovers == "", leftovers)

            if not args.quick:
                # 同进程多命名会话：共享离屏输出、独立 runtime/工作区，可切换/单独停止
                try:
                    ms_stop = asyncio.Event()
                    ms_poll = asyncio.create_task(poll_focus(ms_stop))
                    await asyncio.sleep(0.03)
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
                    await asyncio.sleep(0.15)
                    ms_stop.set()
                    ms_focus = await ms_poll
                    out["multi_session_focus_samples"] = ms_focus
                    check("multi-session switch",
                          bool(isinstance(msw, dict) and msw.get("ok") and msw.get("name") == "ms-a"
                               and msw.get("active") is True), str(msw)[:160])
                    ms_ws = {str(s.get("workspace")) for s in msess}
                    check("multi-session start/switch keeps host focus",
                          not focus_stolen(ms_focus)
                          and not any(str(s.get("ws")) in ms_ws for s in ms_focus),
                          f"samples={ms_focus} workspaces={sorted(ms_ws)}"[:300])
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
                    check("multi-session host clean", mons2 == mons_before and "LMCP-AI-" not in mons2, mons2)
                finally:
                    await call(session, "desktop_session", {"action": "stop", "all": True})

    shutil.rmtree(workdir, ignore_errors=True)

    # 校验所有输入用例
    for name, rows in out["runs"].items():
        if name in ("paste_explicit_ctrl", "key_return", "desktop_state", "window_state",
                    "ensure_window", "screenshot", "clipboard_set", "clipboard_get",
                    "read_ocr_foot_force", "read_ocr_foot_auto", "read_ocr_foot_eng",
                    "read_ocr_region_cache",
                    "read_a11y", "click_text_zenity", "a11y_set_text", "a11y_invoke",
                    "calc_read_cells", "calc_paste_grid", "calc_read_pasted",
                    "calc_paste_spaced_sheet", "calc_read_spaced_sheet", "calc_batch"):
            continue
        if not all(r.get("ok") and r.get("match") for r in rows):
            failures.append(f"input:{name}")

    print("\n=== Linux-MCP v1.6.4 bench ===")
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
