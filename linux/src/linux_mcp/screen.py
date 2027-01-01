"""截图层：grim（Wayland 原生），支持全屏与区域、内存抓图（模板匹配/点击验证）。"""

import glob
import os
import subprocess
import time

from .config import ensure_cache, XDG_RUNTIME_DIR

Counter = {"n": 0}


def wayland_env() -> dict:
    """给 grim / wl-copy 补齐 Wayland 会话环境。

    宿主进程（如 MCP 客户端 / DSH）可能继承重启前的旧 WAYLAND_DISPLAY，
    或根本没有该变量：先校验现有 socket 是否真的存在，失效则探测
    $XDG_RUNTIME_DIR 下最新的 wayland-* socket（自动自愈）。
    """
    env = dict(os.environ)
    xdg = env.get("XDG_RUNTIME_DIR") or XDG_RUNTIME_DIR
    if not os.path.isdir(xdg):
        cand = f"/run/user/{os.getuid()}"
        if os.path.isdir(cand):
            xdg = cand
    env["XDG_RUNTIME_DIR"] = xdg
    wd = env.get("WAYLAND_DISPLAY")
    if wd:
        p = wd if os.path.isabs(wd) else os.path.join(xdg, wd)
        if not os.path.exists(p):
            env.pop("WAYLAND_DISPLAY", None)
    if not env.get("WAYLAND_DISPLAY"):
        cands = sorted(
            glob.glob(os.path.join(xdg, "wayland-*")),
            key=os.path.getmtime, reverse=True,
        )
        sock = next((c for c in cands if os.path.exists(c) and not c.endswith(".lock")), None)
        if sock:
            env["WAYLAND_DISPLAY"] = os.path.basename(sock)
    return env


def _geometry(region: str) -> str:
    """'x,y,w,h' 或 grim 原生 'x,y wxh' 统一成 grim 的 'x,y wxh'。"""
    parts = region.split(",")
    if len(parts) == 4:
        x, y, w, h = (p.strip() for p in parts)
        return f"{x},{y} {w}x{h}"
    return region


def shoot(region: str | None = None) -> str:
    """截屏返回文件路径。region 兼容两种格式：'x,y,w,h' 或 grim 原生 'x,y wxh'。"""
    cache = ensure_cache()
    Counter["n"] += 1
    path = cache / f"shot-{int(time.time())}-{Counter['n']}.png"
    cmd = ["grim"]
    if region:
        cmd += ["-g", _geometry(region)]
    cmd += [str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=wayland_env())
    if r.returncode != 0:
        raise RuntimeError(f"grim 失败: {r.stderr.strip() or r.stdout.strip()}")
    return str(path)


def grab_png_bytes(region: str | None = None) -> bytes:
    """内存抓图（grim 输出到 stdout），不写缓存文件；供模板匹配/点击验证使用。"""
    cmd = ["grim"]
    if region:
        cmd += ["-g", _geometry(region)]
    cmd.append("-")
    r = subprocess.run(cmd, capture_output=True, timeout=15, env=wayland_env())
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"grim 失败: {err[:200]}")
    return r.stdout


def grab_gray(region: tuple[int, int, int, int] | None = None):
    """抓取灰度图（PIL L 模式）；返回 (PIL.Image, origin_x, origin_y)。"""
    from PIL import Image
    import io

    reg = None
    ox = oy = 0
    if region is not None:
        l, t, r, b = (int(v) for v in region)
        if r <= l or b <= t:
            raise ValueError(f"无效抓图区域: {region!r}")
        reg = f"{l},{t},{r - l},{b - t}"
        ox, oy = l, t
    data = grab_png_bytes(reg)
    img = Image.open(io.BytesIO(data))
    img.load()
    return img.convert("L"), ox, oy
