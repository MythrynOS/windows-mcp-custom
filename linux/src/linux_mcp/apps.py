"""Launch desktop applications / commands and optionally wait for their window."""

from __future__ import annotations

import os
import shlex
import subprocess
import time

from . import dstate


def launch(command, wait_window: str | None = None, timeout: float = 5.0) -> dict:
    if isinstance(command, str):
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            return {"ok": False, "error": f"命令解析失败: {exc}"}
    elif isinstance(command, (list, tuple)):
        argv = [str(x) for x in command if str(x)]
    else:
        return {"ok": False, "error": "command 需要字符串或字符串列表"}
    if not argv:
        return {"ok": False, "error": "command 为空"}
    if len(argv) == 1 and argv[0].endswith(".desktop"):
        desktop = argv[0].rsplit("/", 1)[-1]
        argv = ["gtk-launch", desktop]
    t0 = time.monotonic()
    from . import session
    env = dict(os.environ)
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = session.host_dbus_address()
    if not env.get("XDG_RUNTIME_DIR"):
        env["XDG_RUNTIME_DIR"] = session.host_runtime_dir()
    try:
        p = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, env=env,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"启动失败: {exc}", "argv": argv}
    out: dict = {"ok": True, "pid": p.pid, "argv": argv}
    if wait_window:
        deadline = time.monotonic() + max(0.1, min(float(timeout), 30.0))
        while time.monotonic() < deadline:
            w = dstate.find_window(wait_window)
            if w:
                out["window"] = {
                    "address": w.get("address"), "class": w.get("class"),
                    "title": (w.get("title") or "")[:80], "pid": w.get("pid"),
                    "at": w.get("at"), "size": w.get("size"),
                }
                out["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 1)
                return out
            time.sleep(0.1)
        out["ok"] = False
        out["error"] = f"等待窗口超时（{timeout}s）: {wait_window!r}"
        out["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 1)
    return out
