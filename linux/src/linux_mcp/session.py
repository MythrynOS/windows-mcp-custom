"""隔离 AI 桌面会话（v1.5.6）：嵌套 Hyprland，不占用用户当前桌面。

同一 Wayland seat 下无法拥有第二个独立指针/焦点；要真正「AI 在后台控制、用户继续用
自己的界面」，需要给 AI 一个独立 compositor。本机 Hyprland 0.57 支持在现有 Hyprland
内嵌套启动第二个 Hyprland（Aquamarine Wayland backend）；它自带独立 seat、焦点、
Wayland socket、Hyprland IPC、剪贴板与 Xwayland 配置。启动后宿主创建离屏 headless
输出 `LMCP-AI`，把嵌套窗口移到其工作区 99 并恢复宿主显示器与焦点；随后把本进程的
XDG_RUNTIME_DIR / WAYLAND_DISPLAY / HYPRLAND_INSTANCE_SIGNATURE 切到嵌套实例，
所有现有 MCP 工具（batch/click_text/read_ocr/a11y/vision/clipboard/launch_app…）
无需改动即可在隔离桌面内工作。停止时杀掉嵌套实例及其应用、移除 `LMCP-AI`、恢复宿主环境。

局限：嵌套 Hyprland 启动瞬间会在宿主桌面短暂出现一个窗口（约 0.3s）并短暂抢焦点，
随后立即移入离屏输出并恢复；需要宿主也是 Hyprland。
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import dstate

_LOCK = threading.RLock()
_HOST_KEYS = (
    "XDG_RUNTIME_DIR",
    "WAYLAND_DISPLAY",
    "HYPRLAND_INSTANCE_SIGNATURE",
    "DISPLAY",
    "SWAYSOCK",
)
_HEADLESS_OUTPUT = "LMCP-AI"
_AI_WORKSPACE = "99"
_STATE: dict = {
    "active": False,
    "pid": None,
    "runtime_dir": None,
    "hyprland_sig": None,
    "host_env": {},
    "host_sig": None,
    "host_monitor": None,
    "headless_output": None,
    "size": None,
    "started_at": None,
}


def _uid() -> int:
    return os.getuid()


def _host_runtime() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{_uid()}"


def _abs_wayland(display: str | None, runtime: str) -> str:
    raw = (display or "wayland-1").strip()
    return raw if os.path.isabs(raw) else os.path.join(runtime, raw)


def _host_hyprctl(host_env: dict, host_sig: str, *args: str, timeout: float = 4.0) -> str:
    env = dict(os.environ)
    env.update({k: v for k, v in host_env.items() if v is not None})
    # MCP 子进程可能没有 XDG_RUNTIME_DIR；切到隔离会话后 os.environ 已被改成嵌套目录，
    # 调宿主 hyprctl 时必须显式指回宿主 runtime，否则会连错实例。
    env["XDG_RUNTIME_DIR"] = host_env.get("XDG_RUNTIME_DIR") or f"/run/user/{_uid()}"
    if host_sig:
        env["HYPRLAND_INSTANCE_SIGNATURE"] = host_sig
    cmd = ["hyprctl"]
    if host_sig:
        cmd += ["-i", host_sig]
    cmd += list(args)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:200] or "hyprctl failed")
    return r.stdout


def _runtime_dir() -> str:
    # 短路径：Hyprland IPC socket 路径有 ~108 字节限制，不能放在长临时目录下
    return f"/tmp/lmcpai{_uid()}-{os.getpid()}"


def _kill_session_procs(runtime: str, main_pid: int | None) -> None:
    """杀掉嵌套 Hyprland 以及以该 runtime 为 XDG_RUNTIME_DIR 的应用。"""
    pids: set[int] = set()
    if main_pid:
        pids.add(int(main_pid))
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == os.getpid():
                continue
            try:
                raw = (entry / "environ").read_bytes()
            except OSError:
                continue
            if f"XDG_RUNTIME_DIR={runtime}".encode() in raw:
                pids.add(pid)
    except OSError:
        pass
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        if not any(Path(f"/proc/{p}").exists() for p in pids):
            break
        time.sleep(0.1)
    for pid in pids:
        if Path(f"/proc/{pid}").exists():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _find_nested_client(host_env: dict, host_sig: str, pid: int) -> str | None:
    try:
        clients = json.loads(_host_hyprctl(host_env, host_sig, "clients", "-j"))
    except Exception:
        return None
    for c in clients:
        if isinstance(c, dict) and c.get("pid") == pid:
            return c.get("address")
    return None


def _cleanup_runtime(runtime: str) -> None:
    try:
        shutil.rmtree(runtime, ignore_errors=True)
    except Exception:
        pass


def start(width: int = 1280, height: int = 720) -> dict:
    """启动隔离 Hyprland 桌面并切换所有 MCP 工具到该会话。"""
    with _LOCK:
        if _STATE.get("active"):
            return status()
        if not shutil.which("Hyprland"):
            return {"ok": False, "error": "未安装 Hyprland，无法创建隔离会话"}
        if not shutil.which("hyprctl"):
            return {"ok": False, "error": "未安装 hyprctl"}
        try:
            host_sig = dstate.hyprland_sig()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"当前宿主不是可用 Hyprland: {exc}"}
        host_env = {k: os.environ.get(k) for k in _HOST_KEYS}
        host_runtime = host_env.get("XDG_RUNTIME_DIR") or f"/run/user/{_uid()}"
        host_wayland = _abs_wayland(host_env.get("WAYLAND_DISPLAY"), host_runtime)
        if not os.path.exists(host_wayland):
            return {"ok": False, "error": f"宿主 Wayland socket 不存在: {host_wayland}"}
        prev_active = None
        try:
            prev = json.loads(_host_hyprctl(host_env, host_sig, "activewindow", "-j"))
            prev_active = prev.get("address") if isinstance(prev, dict) else None
        except Exception:
            prev_active = None
        host_monitor = None
        try:
            mons = json.loads(_host_hyprctl(host_env, host_sig, "monitors", "-j"))
            focused = next((m for m in mons if m.get("focused")), None)
            host_monitor = (focused or (mons[0] if mons else {})).get("name")
        except Exception:
            host_monitor = None
        # 宿主创建一个离屏 headless 输出，把嵌套 Hyprland 窗口放过去：
        # 窗口在离屏显示器上仍持续渲染（grim 不会卡住），用户物理显示器完全不受影响。
        headless_ok = False
        try:
            _host_hyprctl(host_env, host_sig, "output", "remove", _HEADLESS_OUTPUT)
        except Exception:
            pass
        try:
            _host_hyprctl(host_env, host_sig, "output", "create", "headless", _HEADLESS_OUTPUT)
            headless_ok = True
            deadline_m = time.monotonic() + 3.0
            while time.monotonic() < deadline_m:
                mons = json.loads(_host_hyprctl(host_env, host_sig, "monitors", "-j"))
                if any(m.get("name") == _HEADLESS_OUTPUT for m in mons):
                    break
                time.sleep(0.08)
        except Exception:
            headless_ok = False
        if not headless_ok:
            return {"ok": False, "error": "宿主无法创建离屏 headless 输出（hyprctl output create headless 失败）"}

        runtime = _runtime_dir()
        if os.path.exists(runtime):
            _cleanup_runtime(runtime)
        os.makedirs(runtime, mode=0o700, exist_ok=True)
        cfg = Path(runtime) / "hyprland.lua"
        cfg.write_text(
            f'hl.monitor({{ output = "", mode = "{int(width)}x{int(height)}", position = "auto", scale = 1 }})\n'
            'hl.config({ xwayland = { enabled = false } })\n'
            'hl.env("GNOME_ACCESSIBILITY", "1")\n'
        )
        log_path = Path(runtime) / "hyprland.log"
        log = open(log_path, "wb")
        env = dict(os.environ)
        env.update({
            "XDG_RUNTIME_DIR": runtime,
            "WAYLAND_DISPLAY": host_wayland,
            "AQ_LIBINPUT_NO_PLUGINS": "1",
            "AQ_NO_MODIFIERS": "1",
            "GNOME_ACCESSIBILITY": "1",
        })
        env.pop("HYPRLAND_INSTANCE_SIGNATURE", None)
        env.pop("DISPLAY", None)
        env.pop("SWAYSOCK", None)
        proc = subprocess.Popen(
            ["Hyprland", "--config", str(cfg)],
            env=env, stdout=log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        log.close()
        sig = None
        sock = None
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            hypr_dir = Path(runtime) / "hypr"
            if hypr_dir.is_dir():
                for d in hypr_dir.iterdir():
                    s = d / ".socket.sock"
                    if s.exists():
                        sig, sock = d.name, s
                        break
            if sig:
                break
            time.sleep(0.08)
        if not sig:
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                _host_hyprctl(host_env, host_sig, "output", "remove", _HEADLESS_OUTPUT)
            except Exception:
                pass
            _cleanup_runtime(runtime)
            try:
                tail = log_path.read_text(errors="replace")[-800:]
            except OSError:
                tail = ""
            return {"ok": False, "error": "隔离 Hyprland 启动失败（未出现 IPC socket）", "log_tail": tail}

        # 把嵌套 Hyprland 的宿主窗口移到离屏 headless 显示器的工作区，恢复宿主焦点
        host_addr = None
        for _ in range(40):
            host_addr = _find_nested_client(host_env, host_sig, proc.pid)
            if host_addr:
                break
            time.sleep(0.05)
        hidden = False
        if host_addr:
            try:
                _host_hyprctl(host_env, host_sig, "dispatch",
                              f'hl.dsp.focus({{ monitor = "{_HEADLESS_OUTPUT}" }})')
                _host_hyprctl(host_env, host_sig, "dispatch",
                              f'hl.dsp.focus({{ workspace = "{_AI_WORKSPACE}" }})')
                _host_hyprctl(host_env, host_sig, "dispatch",
                              f'hl.dsp.window.float({{ action = "on", window = "address:{host_addr}" }})')
                _host_hyprctl(host_env, host_sig, "dispatch",
                              f'hl.dsp.window.resize({{ x = {int(width)}, y = {int(height)}, relative = false, window = "address:{host_addr}" }})')
                _host_hyprctl(host_env, host_sig, "dispatch",
                              f'hl.dsp.window.move({{ workspace = "{_AI_WORKSPACE}", follow = false, window = "address:{host_addr}" }})')
                hidden = True
            except Exception:
                pass
            # 恢复用户原来的显示器/窗口焦点
            try:
                if host_monitor:
                    _host_hyprctl(host_env, host_sig, "dispatch",
                                  f'hl.dsp.focus({{ monitor = "{host_monitor}" }})')
                if prev_active and prev_active != host_addr:
                    _host_hyprctl(host_env, host_sig, "dispatch",
                                  f'hl.dsp.focus({{ window = "address:{prev_active}" }})')
            except Exception:
                pass

        # 切换本进程环境到嵌套会话（所有现有工具自动跟随）
        for k in _HOST_KEYS:
            os.environ.pop(k, None)
        os.environ["XDG_RUNTIME_DIR"] = runtime
        os.environ["WAYLAND_DISPLAY"] = "wayland-1"
        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = sig
        os.environ["GNOME_ACCESSIBILITY"] = "1"
        _STATE.update({
            "active": True,
            "pid": proc.pid,
            "runtime_dir": runtime,
            "hyprland_sig": sig,
            "host_env": host_env,
            "host_sig": host_sig,
            "host_active": prev_active,
            "host_addr": host_addr,
            "host_monitor": host_monitor,
            "headless_output": _HEADLESS_OUTPUT,
            "hidden": hidden,
            "size": [int(width), int(height)],
            "started_at": time.time(),
            "log": str(log_path),
        })
        try:
            monitors = dstate.monitors()
            size = [int(monitors[0]["width"]), int(monitors[0]["height"])] if monitors else [int(width), int(height)]
        except Exception:
            size = [int(width), int(height)]
        _STATE["size"] = size
        return {"ok": True, **status(), "hidden": hidden, "host_focus_restored": bool(prev_active and host_addr)}

def stop() -> dict:
    """停止隔离会话并恢复宿主环境。"""
    with _LOCK:
        if not _STATE.get("active"):
            return {"ok": True, **status(), "note": "当前没有隔离会话"}
        runtime = _STATE.get("runtime_dir") or ""
        pid = _STATE.get("pid")
        _kill_session_procs(runtime, pid)
        host_env = _STATE.get("host_env") or {}
        host_sig = _STATE.get("host_sig") or ""
        try:
            _host_hyprctl(host_env, host_sig, "output", "remove", _HEADLESS_OUTPUT)
        except Exception:
            pass
        for k in _HOST_KEYS:
            os.environ.pop(k, None)
        for k, v in host_env.items():
            if v is not None:
                os.environ[k] = v
        _cleanup_runtime(runtime)
        _STATE.update({
            "active": False,
            "pid": None,
            "runtime_dir": None,
            "hyprland_sig": None,
            "host_env": {},
            "host_sig": None,
            "host_active": None,
            "host_addr": None,
            "host_monitor": None,
            "headless_output": None,
            "hidden": False,
            "size": None,
            "started_at": None,
            "log": None,
        })
        return {"ok": True, **status()}


def is_active() -> bool:
    return bool(_STATE.get("active"))


def _atexit_stop() -> None:
    try:
        if is_active():
            stop()
    except Exception:
        pass


atexit.register(_atexit_stop)


def status() -> dict:
    active = bool(_STATE.get("active"))
    out = {
        "ok": True,
        "active": active,
        "mode": "isolated" if active else "host",
        "pid": _STATE.get("pid"),
        "runtime_dir": _STATE.get("runtime_dir"),
        "wayland_display": os.environ.get("WAYLAND_DISPLAY"),
        "hyprland_sig": _STATE.get("hyprland_sig"),
        "size": _STATE.get("size"),
        "hidden_on_host": bool(_STATE.get("hidden")),
        "headless_output": _STATE.get("headless_output"),
        "host_monitor": _STATE.get("host_monitor"),
        "started_at": _STATE.get("started_at"),
        "host_runtime_dir": ((_STATE.get("host_env") or {}).get("XDG_RUNTIME_DIR")
                             if active else os.environ.get("XDG_RUNTIME_DIR")) or f"/run/user/{_uid()}",
    }
    return out
