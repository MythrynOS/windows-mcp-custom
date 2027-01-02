#!/usr/bin/env python3
"""Linux-MCP v1.6.4 隔离会话 soak 稳定性测试。

在隔离 Hyprland 会话内重复执行状态读取、剪贴板、截图、区域/整窗 OCR、
轻量输入落盘以及多会话启停切换，记录 p50/p95/max、错误数、MCP 进程
RSS/线程数与宿主残留，结束后停止会话并核对宿主显示器/进程/临时目录。

用法：
    linux/.venv/bin/python linux/bench/soak_mcp.py [--iterations 40] [--json out.json]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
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


def host_monitors() -> list[str]:
    raw = sh("hyprctl monitors -j")
    try:
        return [m.get("name") for m in json.loads(raw) if isinstance(m, dict)]
    except Exception:
        return []


def temp_entries() -> list[str]:
    try:
        names: set[str] = set()
        for pat in ("lmcpai*", "lmcp-soak-*", "lmcp-bench-*"):
            names.update(p.name for p in Path("/tmp").glob(pat) if not p.name.endswith(".lock"))
        return sorted(names)
    except OSError:
        return []


def leftover_procs() -> list[str]:
    out = sh("ps -eo pid,args | grep -E 'lmcpai|LMCP-SOAK' | grep -v grep | head -10")
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def find_server_pid() -> int | None:
    me = os.getpid()
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            stat = (p / "stat").read_text().split()
            if int(stat[3]) != me:
                continue
            cmd = (p / "cmdline").read_bytes().decode(errors="ignore")
            if "linux-desktop-mcp" in cmd:
                return int(p.name)
        except Exception:
            continue
    return None


def proc_stats(pid: int | None) -> dict:
    if not pid:
        return {}
    try:
        status = Path(f"/proc/{pid}/status").read_text()
        rss = next(int(ln.split()[1]) for ln in status.splitlines() if ln.startswith("VmRSS:"))
        threads = next(int(ln.split()[1]) for ln in status.splitlines() if ln.startswith("Threads:"))
        return {"rss_kb": rss, "threads": threads}
    except Exception:
        return {}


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


def pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return round(s[idx], 1)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--iterations", type=int, default=40)
    ap.add_argument("--session-churn", type=int, default=2)
    ap.add_argument("--json")
    args = ap.parse_args()
    iterations = max(1, min(args.iterations, 500))
    churn = max(0, min(args.session_churn, 10))

    before_monitors = host_monitors()
    before_tmp = temp_entries()
    workdir = tempfile.mkdtemp(prefix="lmcp-soak-")
    latencies: dict[str, list[float]] = {}
    errors: list[str] = []
    checks: dict[str, dict] = {}

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks[name] = {"ok": bool(ok), "detail": str(detail)[:300]}
        if not ok:
            errors.append(f"check:{name}")

    def record(op: str, ms: float, ok: bool, detail: str = "") -> None:
        latencies.setdefault(op, []).append(ms)
        if not ok:
            errors.append(f"{op}:{detail[:160]}")

    params = StdioServerParameters(command=str(DEFAULT_BIN), args=[], env=dict(os.environ))
    out: dict = {"iterations": iterations, "session_churn": churn, "checks": checks}
    started = False
    server_pid = None
    stats_before: dict = {}
    stats_after: dict = {}

    try:
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                server_pid = find_server_pid()
                stats_before = proc_stats(server_pid)
                try:
                    ms, st, err = await call(session, "desktop_session",
                                             {"action": "start", "name": "soak-a"})
                    started = bool(isinstance(st, dict) and st.get("ok"))
                    check("session start", started, str(st)[:200] if not started else f"{ms}ms")
                    if not started:
                        return 1
                    ms, la, err = await call(
                        session, "launch_app",
                        {"command": "foot --title=LMCP-SOAK", "wait_window": "foot", "timeout": 8})
                    check("launch foot", bool(isinstance(la, dict) and la.get("ok")),
                          str(la)[:200] if not isinstance(la, dict) or not la.get("ok") else "")
                    await asyncio.sleep(0.4)
                    await call(session, "ensure_window", {"match": "foot"})
                    await call(session, "batch", {
                        "window": "foot", "state_mode": "none",
                        "actions": [{"op": "key", "name": "Return"}],
                    })

                    for i in range(iterations):
                        ms, d, err = await call(session, "desktop_state", {})
                        record("desktop_state", ms, not err and isinstance(d, dict), str(err))
                        ms, d, err = await call(session, "window_state", {"diff": True})
                        record("window_state", ms, not err and isinstance(d, dict), str(err))
                        val = f"SOAK-{i}"
                        ms, d, err = await call(session, "clipboard_set", {"text": val})
                        record("clipboard_set", ms, not err and isinstance(d, dict) and d.get("ok"),
                               str(d)[:120] or str(err))
                        ms, d, err = await call(session, "clipboard_get", {})
                        got = d.get("text") if isinstance(d, dict) else None
                        record("clipboard_get", ms, not err and got == val,
                               f"got={got!r} err={err}")
                        ms, d, err = await call(session, "screenshot", {})
                        shot_ok = bool(isinstance(d, dict) and d.get("ok")
                                       and Path(str(d.get("path", ""))).exists())
                        record("screenshot", ms, not err and shot_ok, str(d)[:120] or str(err))
                        ms, d, err = await call(
                            session, "read_ocr",
                            {"region": "0,0,640,120", "source": "ocr"})
                        record("read_ocr_region", ms,
                               not err and isinstance(d, dict) and d.get("ok"),
                               str(d)[:120] if not isinstance(d, dict) else str(d.get("error", "")))
                        if i % 5 == 0:
                            f = os.path.join(workdir, f"soak-{i}.txt")
                            try:
                                os.unlink(f)
                            except OSError:
                                pass
                            expect = f"SOAK-OK-{i}"
                            ms, d, err = await call(session, "batch", {
                                "window": "foot", "state_mode": "none",
                                "actions": [
                                    {"op": "type", "text": f"echo {expect} > {f}"},
                                    {"op": "key", "name": "Return"},
                                ],
                            })
                            got = wait_file(f)
                            record("input_roundtrip", ms,
                                   not err and isinstance(d, dict) and d.get("ok") and got == expect,
                                   f"got={got!r} err={err}")
                        if i % 10 == 0:
                            lang = "eng" if (i // 10) % 2 else None
                            req = {"window": "foot", "source": "ocr"}
                            if lang:
                                req["lang"] = lang
                            ms, d, err = await call(session, "read_ocr", req)
                            record("read_ocr_full_eng" if lang else "read_ocr_full_default", ms,
                                   not err and isinstance(d, dict) and d.get("ok"),
                                   str(d)[:120] if not isinstance(d, dict) else str(d.get("error", "")))

                    for cyc in range(churn):
                        ms, b, err = await call(session, "desktop_session",
                                                {"action": "start", "name": "soak-b"})
                        started_b = bool(isinstance(b, dict) and b.get("ok")
                                         and b.get("name") == "soak-b")
                        check(f"churn {cyc} start b", started_b,
                              str(b)[:160] if not isinstance(b, dict) else str(b.get("error", "")))
                        if not started_b:
                            continue
                        ms, sw, err = await call(session, "desktop_session",
                                                 {"action": "switch", "name": "soak-a"})
                        check(f"churn {cyc} switch a",
                              bool(isinstance(sw, dict) and sw.get("ok") and sw.get("name") == "soak-a"),
                              str(sw)[:160] if not isinstance(sw, dict) else str(sw.get("error", "")))
                        ms, sb, err = await call(session, "desktop_session",
                                                 {"action": "stop", "name": "soak-b"})
                        check(f"churn {cyc} stop b",
                              bool(isinstance(sb, dict) and sb.get("ok")),
                              str(sb)[:160] if not isinstance(sb, dict) else str(sb.get("error", "")))
                    ms, en, err = await call(session, "ensure_window", {"match": "foot"})
                    check("foot survives churn", bool(isinstance(en, dict) and en.get("ok")),
                          str(en)[:160] if not isinstance(en, dict) else str(en.get("error", "")))
                    stats_after = proc_stats(server_pid)
                finally:
                    # 必须用同一个 MCP 会话停止本进程创建的隔离会话；不触碰宿主应用。
                    if started:
                        try:
                            await call(session, "desktop_session",
                                       {"action": "stop", "all": True}, timeout=15)
                        except Exception:
                            pass
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    # 会话已结束，检查宿主显示器/进程/临时目录恢复。
    after_monitors = host_monitors()
    after_tmp = temp_entries()
    leftovers = leftover_procs()
    check("host monitors restored", after_monitors == before_monitors,
          f"before={before_monitors} after={after_monitors}")
    check("no leftover tmp dirs", after_tmp == before_tmp,
          f"before={before_tmp} after={after_tmp}")
    check("no leftover processes", not leftovers, "; ".join(leftovers))
    rss_delta = None
    if stats_before.get("rss_kb") and stats_after.get("rss_kb"):
        rss_delta = stats_after["rss_kb"] - stats_before["rss_kb"]
        check("rss bounded", rss_delta < 120 * 1024, f"delta={rss_delta}kB")
    check("no operation errors", not errors, "; ".join(errors[:5]))

    summary = {}
    for op, vals in latencies.items():
        summary[op] = {"n": len(vals), "p50": pct(vals, 0.5),
                       "p95": pct(vals, 0.95), "max": round(max(vals), 1)}
    out.update({
        "latency": summary,
        "errors": errors[:20],
        "server_pid": server_pid,
        "proc_before": stats_before,
        "proc_after": stats_after,
        "rss_delta_kb": rss_delta,
        "host_monitors_before": before_monitors,
        "host_monitors_after": after_monitors,
        "leftovers": leftovers,
        "temp_before": before_tmp,
        "temp_after": after_tmp,
    })
    print("\n=== Linux-MCP v1.6.4 soak ===")
    for op, row in summary.items():
        print(f"{op:24s} n={row['n']:3d} p50={row['p50']:7.1f}ms "
              f"p95={row['p95']:7.1f}ms max={row['max']:7.1f}ms")
    print(f"rss: {stats_before.get('rss_kb')}kB -> {stats_after.get('rss_kb')}kB "
          f"(delta={rss_delta}kB), threads: {stats_before.get('threads')} -> "
          f"{stats_after.get('threads')}")
    print("checks:")
    for k, v in checks.items():
        print(f"  {'PASS' if v['ok'] else 'FAIL'}  {k}" + (f"  [{v['detail']}]" if not v["ok"] else ""))
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    if errors:
        print(f"\nFAIL: {errors[:10]}")
        return 1
    print("\nPASS: soak completed with no errors and clean host")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
