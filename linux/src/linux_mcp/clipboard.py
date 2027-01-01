"""Wayland system clipboard read/write via wl-paste / wl-copy."""

from __future__ import annotations

import subprocess
import time

from .screen import wayland_env


def _env() -> dict:
    return wayland_env()


def get_text(max_chars: int = 4000, timeout: float = 1.5) -> dict:
    env = _env()
    try:
        r = subprocess.run(
            ["wl-paste", "--no-newline", "--type", "text/plain"],
            capture_output=True, timeout=timeout, env=env,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"wl-paste 失败: {exc}"}
    if r.returncode != 0:
        types: list[str] = []
        try:
            t = subprocess.run(["wl-paste", "--list-types"], capture_output=True,
                               text=True, timeout=timeout, env=env)
            if t.returncode == 0:
                types = [x for x in t.stdout.splitlines() if x.strip()][:20]
        except Exception:
            pass
        err = (r.stderr or b"").decode("utf-8", "replace").strip()[:200]
        return {"ok": False, "error": err or "剪贴板里没有 text/plain 文本",
                "types": types}
    raw = r.stdout
    text = raw.decode("utf-8", "replace")
    out = {"ok": True, "text": text[:max_chars], "chars": len(text), "bytes": len(raw)}
    if len(text) > max_chars:
        out["truncated"] = True
    return out


def set_text(text: str, confirm_timeout: float = 1.2) -> dict:
    """Set clipboard text; wl-copy forks to stay clipboard owner (fire-and-forget)."""
    env = _env()
    try:
        subprocess.Popen(
            ["wl-copy", text],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env=env, start_new_session=True,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"wl-copy 启动失败: {exc}"}
    confirmed = False
    deadline = time.monotonic() + max(0.1, confirm_timeout)
    while time.monotonic() < deadline:
        try:
            r = subprocess.run(["wl-paste", "--no-newline"], capture_output=True,
                               text=True, timeout=0.35, env=env)
            if r.returncode == 0 and r.stdout == text:
                confirmed = True
                break
        except Exception:
            pass
        time.sleep(0.05)
    if not confirmed:
        time.sleep(0.15)
    return {"ok": True, "confirmed": confirmed, "chars": len(text)}
