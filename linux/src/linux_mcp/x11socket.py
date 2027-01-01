"""Rootless Xwayland X11 socket guard.

Hyprland rootless Xwayland can expose only /tmp/.X11-unix/Xn_ while libX11
clients look for /tmp/.X11-unix/Xn.  systemd-tmpfiles (D /tmp/.X11-unix 1777
root root 1h) deletes non-live-socket entries older than one hour; symlinks are
not live sockets, so Xn disappears and XOpenDisplay(NULL) returns NULL.  QQ's
clipboard thread does not check that NULL and crashes at offset 0xe8 when the
user copies / presses Ctrl+C.  Keep the symlink repaired whenever the MCP is
about to send a keyboard shortcut or paste.
"""

from __future__ import annotations

import os
import socket
import stat
import time


def display_number(display: str | None = None) -> int | None:
    raw = (display if display is not None else os.environ.get("DISPLAY", "")).strip()
    if not raw:
        return None
    tail = raw.rsplit(":", 1)[-1].split(".", 1)[0].rstrip("_")
    return int(tail) if tail.isdigit() else None


def _connect_ok(path: str, timeout: float = 0.25) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(path)
        return True
    except OSError:
        return False


def ensure_display_socket(display: str | None = None) -> dict:
    num = display_number(display)
    if num is None:
        return {"ok": True, "skipped": True, "reason": "no DISPLAY"}
    fs = f"/tmp/.X11-unix/X{num}"
    abs_path = f"/tmp/.X11-unix/X{num}_"
    try:
        st = os.stat(abs_path)
    except OSError:
        return {"ok": True, "skipped": True, "display": f":{num}",
                "reason": f"{abs_path} not present"}
    if not stat.S_ISSOCK(st.st_mode):
        return {"ok": True, "skipped": True, "display": f":{num}",
                "reason": f"{abs_path} is not a socket"}
    if st.st_uid != os.getuid():
        return {"ok": True, "skipped": True, "display": f":{num}",
                "reason": "socket owned by another user"}
    if _connect_ok(fs):
        return {"ok": True, "display": f":{num}", "socket": fs}
    try:
        if os.path.lexists(fs):
            os.unlink(fs)
        os.symlink(abs_path, fs)
    except OSError as exc:
        return {"ok": False, "display": f":{num}", "error": str(exc)}
    for _ in range(5):
        if _connect_ok(fs):
            return {"ok": True, "display": f":{num}", "socket": fs, "repaired": True}
        time.sleep(0.02)
    return {"ok": False, "display": f":{num}", "error": "symlink created but socket not connectable"}


def status(display: str | None = None) -> dict:
    num = display_number(display)
    if num is None:
        return {"ok": True, "skipped": True, "reason": "no DISPLAY"}
    fs = f"/tmp/.X11-unix/X{num}"
    abs_path = f"/tmp/.X11-unix/X{num}_"
    return {"ok": _connect_ok(fs), "display": f":{num}", "socket": fs,
            "target_present": os.path.exists(abs_path)}
