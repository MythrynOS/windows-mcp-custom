"""截图层：grim（Wayland 原生），支持全屏与区域。"""

import glob
import os
import subprocess
import time

from .config import ensure_cache, XDG_RUNTIME_DIR

Counter = {"n": 0}


def wayland_env() -> dict:
    """给 grim 补齐 Wayland 会话环境：宿主进程（如 MCP 客户端）未必带 WAYLAND_DISPLAY。

    探测 $XDG_RUNTIME_DIR 下最新的 wayland-* socket。
    """
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", XDG_RUNTIME_DIR)
    if not env.get("WAYLAND_DISPLAY"):
        cands = sorted(
            glob.glob(os.path.join(env["XDG_RUNTIME_DIR"], "wayland-*")),
            key=os.path.getmtime, reverse=True,
        )
        sock = next((c for c in cands if os.path.exists(c)), None)
        if sock:
            env["WAYLAND_DISPLAY"] = os.path.basename(sock)
    return env


def shoot(region: str | None = None) -> str:
    """截屏返回文件路径。region 格式与 grim -g 相同：'x,y,w,h'。"""
    cache = ensure_cache()
    Counter["n"] += 1
    path = cache / f"shot-{int(time.time())}-{Counter['n']}.png"
    cmd = ["grim"]
    if region:
        cmd += ["-g", region]
    cmd += [str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=wayland_env())
    if r.returncode != 0:
        raise RuntimeError(f"grim 失败: {r.stderr.strip() or r.stdout.strip()}")
    return str(path)
