"""隔离 AI 桌面会话（v1.5.7）：嵌套 Hyprland，不占用用户当前桌面。

同一 Wayland seat 下无法拥有第二个独立指针/焦点；要真正「AI 在后台控制、用户继续用
自己的界面」，需要给 AI 一个独立 compositor。本机 Hyprland 0.57 支持在现有 Hyprland
内嵌套启动第二个 Hyprland（Aquamarine Wayland backend）；它自带独立 seat、焦点、
Wayland socket、Hyprland IPC、剪贴板与 Xwayland 配置。启动后宿主创建按进程唯一的
离屏 headless 输出 `LMCP-AI-<pid>` 和唯一工作区，把嵌套窗口移过去并恢复宿主显示器与
焦点；随后把本进程的 XDG_RUNTIME_DIR / WAYLAND_DISPLAY / HYPRLAND_INSTANCE_SIGNATURE
切到嵌套实例，所有现有 MCP 工具（batch/click_text/read_ocr/a11y/vision/clipboard/
launch_app…）无需改动即可在隔离桌面内工作。停止时杀掉嵌套实例及其应用、移除离屏输出、
恢复宿主环境。

v1.5.7 增强：多进程并发会话（唯一输出/工作区/registry）；start 时清理已死进程的
stale runtime/output；start 前遵守协作模式（用户正在操作时不抢焦点）；stop 快速回收
子进程（不再等满 2.5s）；宿主 DBUS_SESSION_BUS_ADDRESS 显式保存供 a11y/launch_app
回退使用。

局限：嵌套 Hyprland 启动瞬间会在宿主桌面短暂出现一个窗口（约 0.3s）并短暂抢焦点，
随后立即移入离屏输出并恢复；需要宿主也是 Hyprland。
"""

from __future__ import annotations

import atexit
import fcntl
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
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
_HEADLESS_PREFIX = "LMCP-AI-"
_LEGACY_HEADLESS_OUTPUT = "LMCP-AI"
_LEGACY_AI_WORKSPACE = "99"
_STATE: dict = {
    "active": False,
    "pid": None,
    "session_id": None,
    "runtime_dir": None,
    "hyprland_sig": None,
    "host_env": {},
    "host_sig": None,
    "host_monitor": None,
    "headless_output": None,
    "workspace": None,
    "size": None,
    "started_at": None,
    "proc": None,
}


def _uid() -> int:
    return os.getuid()


def _host_runtime() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{_uid()}"


def host_runtime_dir() -> str:
    """宿主（非隔离会话）的 XDG_RUNTIME_DIR；隔离会话期间返回启动前保存的值。"""
    if is_active():
        return (_STATE.get("host_env") or {}).get("XDG_RUNTIME_DIR") or f"/run/user/{_uid()}"
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{_uid()}"


def host_dbus_address() -> str:
    """宿主 session D-Bus 地址；AT-SPI/a11y worker 与 launch_app 子进程需要它。"""
    addr = None
    if is_active():
        host_env = _STATE.get("host_env") or {}
        addr = host_env.get("DBUS_SESSION_BUS_ADDRESS") or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    else:
        addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    return addr or f"unix:path={host_runtime_dir()}/bus"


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


@contextmanager
def _cross_process_lock():
    """跨 MCP 进程串行化 start/stop，避免并发 focus 离屏输出互相打架。"""
    try:
        _registry_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = Path(f"/tmp/lmcpai-sessions-{_uid()}.lock")
        f = open(lock_path, "w")
        try:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(f, fcntl.LOCK_UN)
            except OSError:
                pass
            f.close()
    except OSError:
        yield


def _pid_alive(pid: int | None) -> bool:
    """进程存在且不是僵尸（僵尸等待父进程 reap，不能算还活着）。"""
    if not pid:
        return False
    try:
        stat = Path(f"/proc/{int(pid)}/stat").read_text()
        state = stat.rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except (OSError, IndexError, ValueError):
        return False


def _registry_dir() -> Path:
    return Path(f"/tmp/lmcpai-sessions-{_uid()}")


def _registry_file(pid: int | None = None) -> Path:
    return _registry_dir() / f"{pid or os.getpid()}.json"


def _write_registry() -> None:
    try:
        d = _registry_dir()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = {
            "pid": os.getpid(),
            "session_id": _STATE.get("session_id"),
            "runtime_dir": _STATE.get("runtime_dir"),
            "headless_output": _STATE.get("headless_output"),
            "workspace": _STATE.get("workspace"),
            "started_at": _STATE.get("started_at"),
        }
        _registry_file().write_text(json.dumps(data, ensure_ascii=False))
    except OSError:
        pass


def _remove_registry() -> None:
    try:
        _registry_file().unlink()
    except OSError:
        pass


def _kill_session_procs(runtime: str, main_pid: int | None,
                        proc: subprocess.Popen | None = None) -> None:
    """杀掉嵌套 Hyprland 以及以该 runtime 为 XDG_RUNTIME_DIR 的应用。

    v1.5.7：僵尸进程不算存活并主动 reap 主进程，避免旧版 stop 固定等满 2.5s。
    """
    pids: set[int] = set()
    if main_pid:
        pids.add(int(main_pid))
    if runtime:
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
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not any(_pid_alive(p) for p in pids):
            break
        time.sleep(0.05)
    for pid in pids:
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    deadline = time.monotonic() + 0.4
    while time.monotonic() < deadline:
        if not any(_pid_alive(p) for p in pids):
            break
        time.sleep(0.03)
    if proc is not None:
        try:
            proc.wait(timeout=0.25)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=0.2)
            except Exception:
                pass
    elif main_pid:
        try:
            os.waitpid(int(main_pid), os.WNOHANG)
        except (ChildProcessError, OSError):
            pass


def _cleanup_stale(host_env: dict, host_sig: str) -> None:
    """清理已退出进程遗留的 registry/runtime/离屏输出；保留其它活跃会话。"""
    active_outputs: set[str] = set()
    reg_dir = _registry_dir()
    if reg_dir.is_dir():
        for f in reg_dir.glob("*.json"):
            try:
                data = json.loads(f.read_text())
            except Exception:
                data = {}
            pid = data.get("pid")
            runtime = data.get("runtime_dir") or ""
            out = data.get("headless_output") or ""
            if isinstance(pid, int) and pid != os.getpid() and _pid_alive(pid):
                if out:
                    active_outputs.add(out)
                continue
            if runtime:
                _kill_session_procs(runtime, pid if isinstance(pid, int) else None)
                _cleanup_runtime(runtime)
            if out:
                try:
                    _host_hyprctl(host_env, host_sig, "output", "remove", out)
                except Exception:
                    pass
            try:
                f.unlink()
            except OSError:
                pass
    # 扫描没有 registry 的旧 runtime（例如被 kill -9 的会话）
    try:
        for d in Path("/tmp").glob(f"lmcpai{_uid()}-*"):
            if not d.is_dir():
                continue
            try:
                pid = int(d.name.rsplit("-", 1)[-1])
            except ValueError:
                continue
            if pid == os.getpid() or _pid_alive(pid):
                continue
            in_use = False
            try:
                for entry in Path("/proc").iterdir():
                    if not entry.name.isdigit():
                        continue
                    try:
                        raw = (entry / "environ").read_bytes()
                    except OSError:
                        continue
                    if f"XDG_RUNTIME_DIR={d}".encode() in raw:
                        in_use = True
                        break
            except OSError:
                pass
            if not in_use:
                _cleanup_runtime(str(d))
    except OSError:
        pass
    # 清理已死会话的离屏输出（LMCP-AI-<pid>）。按名字里的 pid 判活，避免误删
    # 另一个正在启动（尚未写 registry）的会话输出。
    try:
        mons = _host_monitors(host_env, host_sig)
        for m in mons:
            name = m.get("name") or ""
            if not name.startswith(_HEADLESS_PREFIX):
                continue
            if name in active_outputs:
                continue
            tail = name[len(_HEADLESS_PREFIX):]
            try:
                owner_pid = int(tail)
            except ValueError:
                continue
            if owner_pid == os.getpid() or _pid_alive(owner_pid):
                continue
            try:
                _host_hyprctl(host_env, host_sig, "output", "remove", name)
            except Exception:
                pass
    except Exception:
        pass


def _host_monitors(host_env: dict, host_sig: str) -> list[dict]:
    try:
        data = json.loads(_host_hyprctl(host_env, host_sig, "monitors", "-j"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _host_clients(host_env: dict, host_sig: str) -> list[dict]:
    try:
        data = json.loads(_host_hyprctl(host_env, host_sig, "clients", "-j"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _find_nested_client(host_env: dict, host_sig: str, pid: int) -> str | None:
    for c in _host_clients(host_env, host_sig):
        if isinstance(c, dict) and c.get("pid") == pid:
            return c.get("address")
    return None


def _focus_headless_workspace(host_env: dict, host_sig: str,
                              output_name: str, workspace: str) -> bool:
    """把宿主焦点切到离屏输出并选中其工作区，逐步校验（Hyprland dispatch 异步）。"""
    for _ in range(20):
        try:
            _host_hyprctl(host_env, host_sig, "dispatch",
                          f'hl.dsp.focus({{ monitor = "{output_name}" }})')
        except Exception:
            pass
        time.sleep(0.05)
        focused = next((m for m in _host_monitors(host_env, host_sig) if m.get("focused")), None)
        if focused and focused.get("name") == output_name:
            break
    else:
        return False
    for _ in range(20):
        try:
            _host_hyprctl(host_env, host_sig, "dispatch",
                          f'hl.dsp.focus({{ workspace = "{workspace}" }})')
        except Exception:
            pass
        time.sleep(0.05)
        mon = next((m for m in _host_monitors(host_env, host_sig)
                    if m.get("name") == output_name), None)
        aw = (mon or {}).get("activeWorkspace") or {}
        if str(aw.get("id")) == str(workspace) or str(aw.get("name")) == str(workspace):
            return True
    return False


def _client_workspace_id(c: dict) -> str:
    ws = c.get("workspace")
    if isinstance(ws, dict):
        return str(ws.get("id") if ws.get("id") is not None else ws.get("name"))
    return str(ws)


def _client_on_output(c: dict, mons: list[dict], output_name: str) -> bool:
    out = next((m for m in mons if m.get("name") == output_name), None)
    if out is None:
        return False
    if str(c.get("monitor")) == str(out.get("id")):
        return True
    aw = out.get("activeWorkspace") or {}
    return str(_client_workspace_id(c)) == str(aw.get("id"))


def _restore_host_focus(host_env: dict, host_sig: str,
                        host_monitor: str | None, prev_active: str | None,
                        host_addr: str | None = None) -> None:
    try:
        if host_monitor:
            _host_hyprctl(host_env, host_sig, "dispatch",
                          f'hl.dsp.focus({{ monitor = "{host_monitor}" }})')
        if prev_active and prev_active != host_addr:
            _host_hyprctl(host_env, host_sig, "dispatch",
                          f'hl.dsp.focus({{ window = "address:{prev_active}" }})')
    except Exception:
        pass


def _cleanup_runtime(runtime: str) -> None:
    try:
        shutil.rmtree(runtime, ignore_errors=True)
    except Exception:
        pass


def start(width: int = 1280, height: int = 720) -> dict:
    """启动隔离 Hyprland 桌面并切换所有 MCP 工具到该会话（跨进程串行）。"""
    with _cross_process_lock():
        return _start_impl(width, height)


def _start_impl(width: int = 1280, height: int = 720) -> dict:
    with _LOCK:
        if _STATE.get("active"):
            return status()
        try:
            from . import user_activity
            if user_activity.watcher.should_yield():
                return {"ok": False,
                        "error": "[USER_INTERRUPTED] 检测到用户正在使用物理键鼠，已暂停启动隔离会话；"
                                 "不要抢焦点，等用户空闲后再试。",
                        "aborted": True, "abort_reason": "user_interrupted",
                        "user_interrupted": True}
        except Exception:
            pass
        if not shutil.which("Hyprland"):
            return {"ok": False, "error": "未安装 Hyprland，无法创建隔离会话"}
        if not shutil.which("hyprctl"):
            return {"ok": False, "error": "未安装 hyprctl"}
        try:
            host_sig = dstate.hyprland_sig()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"当前宿主不是可用 Hyprland: {exc}"}
        host_env = {k: os.environ.get(k) for k in (*_HOST_KEYS, "DBUS_SESSION_BUS_ADDRESS")}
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
        host_monitor_id = None
        try:
            mons = _host_monitors(host_env, host_sig)
            # 忽略其它并发隔离会话的离屏输出，宿主显示器只选用户真实显示器。
            real_mons = [m for m in mons
                         if not str(m.get("name") or "").startswith(_HEADLESS_PREFIX)]
            focused = next((m for m in real_mons if m.get("focused")), None)
            chosen = focused or (real_mons[0] if real_mons else {})
            host_monitor = chosen.get("name")
            host_monitor_id = chosen.get("id")
        except Exception:
            host_monitor = None
        if prev_active and host_monitor_id is not None:
            try:
                pc = next((c for c in _host_clients(host_env, host_sig)
                           if isinstance(c, dict)
                           and str(c.get("address") or "").lower() == str(prev_active).lower()), None)
                if pc is None or str(pc.get("monitor")) != str(host_monitor_id):
                    prev_active = None
            except Exception:
                prev_active = None
        # 清理已死会话遗留的 runtime/output；保留其它进程的活跃隔离会话。
        _cleanup_stale(host_env, host_sig)
        session_id = f"{os.getpid()}-{int(time.time() * 1000) % 1000000}"
        output_name = f"{_HEADLESS_PREFIX}{os.getpid()}"
        workspace = str(1000 + (os.getpid() % 100000))
        # 宿主创建一个离屏 headless 输出，把嵌套 Hyprland 窗口放过去：
        # 窗口在离屏显示器上仍持续渲染（grim 不会卡住），用户物理显示器完全不受影响。
        headless_ok = False
        try:
            _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
        except Exception:
            pass
        try:
            _host_hyprctl(host_env, host_sig, "output", "create", "headless", output_name)
            headless_ok = True
            deadline_m = time.monotonic() + 3.0
            while time.monotonic() < deadline_m:
                mons = json.loads(_host_hyprctl(host_env, host_sig, "monitors", "-j"))
                if any(m.get("name") == output_name for m in mons):
                    break
                time.sleep(0.08)
        except Exception:
            headless_ok = False
        if not headless_ok:
            _restore_host_focus(host_env, host_sig, host_monitor, prev_active)
            return {"ok": False, "error": "宿主无法创建离屏 headless 输出（hyprctl output create headless 失败）"}
        # 先把离屏输出及其工作区设为当前焦点，再启动嵌套 Hyprland：
        # 这样嵌套窗口直接 map 在离屏输出上，不会出现在用户显示器。
        if not _focus_headless_workspace(host_env, host_sig, output_name, workspace):
            try:
                _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
            except Exception:
                pass
            _restore_host_focus(host_env, host_sig, host_monitor, prev_active)
            return {"ok": False, "error": "无法把离屏输出设为当前工作区（hyprctl focus 校验失败）"}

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
                _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
            except Exception:
                pass
            _cleanup_runtime(runtime)
            _restore_host_focus(host_env, host_sig, host_monitor, prev_active)
            try:
                tail = log_path.read_text(errors="replace")[-800:]
            except OSError:
                tail = ""
            return {"ok": False, "error": "隔离 Hyprland 启动失败（未出现 IPC socket）", "log_tail": tail}

        # 把嵌套 Hyprland 的宿主窗口移到离屏 headless 显示器的工作区；校验它确实
        # 落在离屏输出上（Hyprland dispatch 异步 + 焦点竞态曾把窗口落回宿主显示器）。
        host_addr = None
        for _ in range(40):
            host_addr = _find_nested_client(host_env, host_sig, proc.pid)
            if host_addr:
                break
            time.sleep(0.05)
        hidden = False
        if host_addr:
            for attempt in range(8):
                mons = _host_monitors(host_env, host_sig)
                if not any(m.get("name") == output_name for m in mons):
                    break
                if attempt == 0 or not hidden:
                    try:
                        _focus_headless_workspace(host_env, host_sig, output_name, workspace)
                        _host_hyprctl(host_env, host_sig, "dispatch",
                                      f'hl.dsp.window.float({{ action = "on", window = "address:{host_addr}" }})')
                        _host_hyprctl(host_env, host_sig, "dispatch",
                                      f'hl.dsp.window.resize({{ x = {int(width)}, y = {int(height)}, relative = false, window = "address:{host_addr}" }})')
                        _host_hyprctl(host_env, host_sig, "dispatch",
                                      f'hl.dsp.window.move({{ workspace = "{workspace}", follow = false, window = "address:{host_addr}" }})')
                    except Exception:
                        pass
                    time.sleep(0.08)
                mons = _host_monitors(host_env, host_sig)
                clients = _host_clients(host_env, host_sig)
                c = next((x for x in clients if isinstance(x, dict)
                          and str(x.get("address") or "").lower() == str(host_addr).lower()), None)
                if (c and _client_on_output(c, mons, output_name)
                        and _client_workspace_id(c) == str(workspace)):
                    hidden = True
                    break
        if not hidden:
            # 绝不把 AI 窗口留在用户显示器：清理并中止启动。
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
            except Exception:
                pass
            _cleanup_runtime(runtime)
            _restore_host_focus(host_env, host_sig, host_monitor, prev_active, host_addr)
            return {"ok": False, "error": "无法把嵌套 Hyprland 窗口移到离屏输出（已中止，避免遮挡宿主桌面）"}
        _restore_host_focus(host_env, host_sig, host_monitor, prev_active, host_addr)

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
            "session_id": session_id,
            "runtime_dir": runtime,
            "hyprland_sig": sig,
            "host_env": host_env,
            "host_sig": host_sig,
            "host_active": prev_active,
            "host_addr": host_addr,
            "host_monitor": host_monitor,
            "headless_output": output_name,
            "workspace": workspace,
            "hidden": hidden,
            "size": [int(width), int(height)],
            "started_at": time.time(),
            "log": str(log_path),
            "proc": proc,
        })
        _write_registry()
        try:
            monitors = dstate.monitors()
            size = [int(monitors[0]["width"]), int(monitors[0]["height"])] if monitors else [int(width), int(height)]
        except Exception:
            size = [int(width), int(height)]
        _STATE["size"] = size
        return {"ok": True, **status(), "hidden": hidden, "host_focus_restored": bool(prev_active and host_addr)}

def stop() -> dict:
    """停止隔离会话并恢复宿主环境（跨进程串行）。"""
    with _cross_process_lock():
        return _stop_impl()


def _stop_impl() -> dict:
    with _LOCK:
        if not _STATE.get("active"):
            return {"ok": True, **status(), "note": "当前没有隔离会话"}
        runtime = _STATE.get("runtime_dir") or ""
        pid = _STATE.get("pid")
        proc = _STATE.get("proc")
        output_name = _STATE.get("headless_output") or f"{_HEADLESS_PREFIX}{os.getpid()}"
        _kill_session_procs(runtime, pid, proc)
        host_env = _STATE.get("host_env") or {}
        host_sig = _STATE.get("host_sig") or ""
        try:
            _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
        except Exception:
            pass
        for k in _HOST_KEYS:
            os.environ.pop(k, None)
        for k, v in host_env.items():
            if v is not None:
                os.environ[k] = v
        _cleanup_runtime(runtime)
        _remove_registry()
        _STATE.update({
            "active": False,
            "pid": None,
            "session_id": None,
            "runtime_dir": None,
            "hyprland_sig": None,
            "host_env": {},
            "host_sig": None,
            "host_active": None,
            "host_addr": None,
            "host_monitor": None,
            "headless_output": None,
            "workspace": None,
            "hidden": False,
            "size": None,
            "started_at": None,
            "log": None,
            "proc": None,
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
        "session_id": _STATE.get("session_id"),
        "runtime_dir": _STATE.get("runtime_dir"),
        "wayland_display": os.environ.get("WAYLAND_DISPLAY"),
        "hyprland_sig": _STATE.get("hyprland_sig"),
        "size": _STATE.get("size"),
        "hidden_on_host": bool(_STATE.get("hidden")),
        "headless_output": _STATE.get("headless_output"),
        "workspace": _STATE.get("workspace"),
        "host_monitor": _STATE.get("host_monitor"),
        "started_at": _STATE.get("started_at"),
        "host_runtime_dir": ((_STATE.get("host_env") or {}).get("XDG_RUNTIME_DIR")
                             if active else os.environ.get("XDG_RUNTIME_DIR")) or f"/run/user/{_uid()}",
    }
    return out
