"""截图层：grim（Wayland 原生），支持全屏与区域。"""

import subprocess
import time

from .config import ensure_cache

Counter = {"n": 0}


def shoot(region: str | None = None) -> str:
    """截屏返回文件路径。region 格式与 grim -g 相同：'x,y,w,h'。"""
    cache = ensure_cache()
    Counter["n"] += 1
    path = cache / f"shot-{int(time.time())}-{Counter['n']}.png"
    cmd = ["grim"]
    if region:
        cmd += ["-g", region]
    cmd += [str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        raise RuntimeError(f"grim 失败: {r.stderr.strip() or r.stdout.strip()}")
    return str(path)
