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
import re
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
_EMPTY_STATE: dict = {
    "active": False,
    "name": None,
    "slot": None,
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
_STATE: dict = dict(_EMPTY_STATE)  # 当前活动会话状态（host 模式下为空状态）
_SESSIONS: dict[str, dict] = {}    # 同进程所有存活隔离会话（含当前活动会话）
_ACTIVE_NAME: str | None = None
_HOST: dict = {"env": {}, "sig": None, "monitor": None}
_HOST_OPT_IN: bool = False  # 仅显式 desktop_session(host/switch host) 才允许直接操作宿主桌面


def auto_isolate_enabled() -> bool:
    """默认启用隔离桌面门控；LINUX_MCP_AUTO_ISOLATE=0/false/no/off 可关闭。"""
    raw = (os.environ.get("LINUX_MCP_AUTO_ISOLATE") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def host_opt_in() -> bool:
    return _HOST_OPT_IN


def _uid() -> int:
    return os.getuid()


def _host_runtime() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{_uid()}"


def _host_saved_env() -> dict:
    if is_active():
        return _STATE.get("host_env") or _HOST.get("env") or {}
    return _HOST.get("env") or {}


def host_runtime_dir() -> str:
    """宿主（非隔离会话）的 XDG_RUNTIME_DIR；隔离会话期间返回启动前保存的值。"""
    env = _host_saved_env()
    return env.get("XDG_RUNTIME_DIR") or os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{_uid()}"


def host_dbus_address() -> str:
    """宿主 session D-Bus 地址；AT-SPI/a11y worker 与 launch_app 子进程需要它。"""
    env = _host_saved_env()
    addr = env.get("DBUS_SESSION_BUS_ADDRESS") or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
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


def _norm_session_name(name: str | None) -> str:
    raw = (name or "").strip().lower()
    if not raw:
        return "default"
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,23}", raw):
        raise ValueError(
            f"会话名只允许 1-24 位小写字母/数字/下划线/连字符且以字母数字开头: {name!r}")
    return raw


def _runtime_dir(slot: int) -> str:
    # 短路径：Hyprland IPC socket 路径有 ~108 字节限制，不能放在长临时目录下
    return f"/tmp/lmcpai{_uid()}-{os.getpid()}-{int(slot)}"


def _is_virtual_output(name: str) -> bool:
    """判断输出是否为虚拟/离屏输出（本工具的 LMCP-AI-* 或其它 HEADLESS-*）。"""
    n = (name or "").strip().upper()
    return n.startswith(_HEADLESS_PREFIX.upper()) or n.startswith("HEADLESS-")


def _workspace_for(slot: int) -> str:
    # 同一进程的多个隔离会话共享一个离屏输出，各占其上的独立工作区。
    return str(1000 + (os.getpid() % 100000) * 8 + int(slot))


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
        if not _SESSIONS:
            _remove_registry()
            return
        d = _registry_dir()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        sessions = {}
        for name, st in _SESSIONS.items():
            sessions[name] = {
                "pid": st.get("pid"),
                "session_id": st.get("session_id"),
                "runtime_dir": st.get("runtime_dir"),
                "headless_output": st.get("headless_output"),
                "workspace": st.get("workspace"),
                "started_at": st.get("started_at"),
                "active": name == _ACTIVE_NAME,
            }
        top = _STATE if is_active() else next(iter(_SESSIONS.values()))
        data = {
            "pid": os.getpid(),
            "sessions": sessions,
            "active": _ACTIVE_NAME,
            "session_id": top.get("session_id"),
            "runtime_dir": top.get("runtime_dir"),
            "headless_output": top.get("headless_output"),
            "workspace": top.get("workspace"),
            "started_at": top.get("started_at"),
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
            sessions = data.get("sessions")
            if not isinstance(sessions, dict) or not sessions:
                sessions = {"default": {k: data.get(k) for k in (
                    "pid", "runtime_dir", "headless_output", "workspace", "session_id")}}
            if isinstance(pid, int) and pid == os.getpid():
                # 本进程自己的 registry：保留全部存活会话及其共享输出。
                for ent in sessions.values():
                    if isinstance(ent, dict) and ent.get("headless_output"):
                        active_outputs.add(ent["headless_output"])
                if data.get("headless_output"):
                    active_outputs.add(data["headless_output"])
                continue
            if isinstance(pid, int) and pid != os.getpid() and _pid_alive(pid):
                for ent in sessions.values():
                    if isinstance(ent, dict) and ent.get("headless_output"):
                        active_outputs.add(ent["headless_output"])
                if data.get("headless_output"):
                    active_outputs.add(data["headless_output"])
                continue
            outputs: set[str] = set()
            for ent in sessions.values():
                if not isinstance(ent, dict):
                    continue
                runtime = ent.get("runtime_dir") or ""
                spid = ent.get("pid")
                if runtime:
                    _kill_session_procs(
                        runtime,
                        spid if isinstance(spid, int)
                        else (pid if isinstance(pid, int) else None))
                    _cleanup_runtime(runtime)
                if ent.get("headless_output"):
                    outputs.add(ent["headless_output"])
            if data.get("headless_output"):
                outputs.add(data["headless_output"])
            for out in outputs:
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
        prefix = f"lmcpai{_uid()}-"
        for d in Path("/tmp").glob(prefix + "*"):
            if not d.is_dir():
                continue
            try:
                pid = int(d.name[len(prefix):].split("-", 1)[0])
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


def _lua_str(value: object) -> str:
    s = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{s}"'


def _hyprctl_lua(host_env: dict, host_sig: str, code: str) -> str:
    """执行 Hyprland Lua 并尽量返回结果；旧版无 repl 时回退 eval。"""
    try:
        return _host_hyprctl(host_env, host_sig, "repl", code).strip()
    except Exception:
        try:
            return _host_hyprctl(host_env, host_sig, "eval", code).strip()
        except Exception:
            return ""


def _set_headless_workspace_silent(host_env: dict, host_sig: str,
                                   output_name: str, workspace: str) -> bool:
    """静默切换离屏输出当前工作区：不聚焦该输出/显示器，也不改变宿主焦点。"""
    code = (
        f'local m = hl.get_monitor({_lua_str(output_name)}); '
        'if not m then return "no-monitor" end; '
        f'local ok, err = pcall(function() m:set_workspace({_lua_str(workspace)}) end); '
        'if not ok then return "error:" .. tostring(err) end; return "ok"')
    res = _hyprctl_lua(host_env, host_sig, code)
    if res.lower().startswith("error:"):
        return False
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        try:
            mons = _host_monitors(host_env, host_sig)
            mon = next((m for m in mons if m.get("name") == output_name), None)
            aw = (mon or {}).get("activeWorkspace") or {}
            if mon and (str(aw.get("id")) == str(workspace)
                        or str(aw.get("name")) == str(workspace)):
                return True
        except Exception:
            pass
        time.sleep(0.03)
    return False


def _restore_active_output_workspace(host_env: dict, host_sig: str,
                                     output_name: str) -> None:
    """启动失败时静默把共享离屏输出切回当前活动会话工作区（不触碰宿主焦点）。"""
    if _ACTIVE_NAME and _ACTIVE_NAME in _SESSIONS:
        ws = _SESSIONS[_ACTIVE_NAME].get("workspace")
        if ws:
            try:
                _set_headless_workspace_silent(host_env, host_sig, output_name, str(ws))
            except Exception:
                pass


def _hidden_workspace_for(slot: int) -> str:
    """宿主显示器上的临时隐藏工作区：先让嵌套窗口落在非活动工作区，再移到离屏输出。"""
    return str(900000 + (os.getpid() % 100000) * 8 + int(slot))


def _nested_rule_key(slot: int) -> str:
    return f"{os.getpid()}_{int(slot)}"


def _add_nested_window_rule(host_env: dict, host_sig: str, key: str,
                            monitor: str, hidden_workspace: str) -> bool:
    """临时规则：让新启动的嵌套 Hyprland 窗口静默落在宿主显示器隐藏工作区，不抢焦点。"""
    code = (
        'hl._lmcp_rules = hl._lmcp_rules or {}; '
        f'hl._lmcp_rules[{_lua_str(key)}] = hl.window_rule({{ '
        f'name = {_lua_str("lmcp-" + key)}, '
        'match = { class = "^(aquamarine|Hyprland)$" }, '
        f'monitor = {_lua_str(monitor)}, workspace = {_lua_str(hidden_workspace)}, '
        'no_initial_focus = true, no_focus = true, focus_on_activate = false, '
        'float = true }); return "ok"')
    res = _hyprctl_lua(host_env, host_sig, code)
    return "ok" in res.lower()


def _remove_nested_window_rule(host_env: dict, host_sig: str, key: str) -> bool:
    code = (
        f'if hl._lmcp_rules and hl._lmcp_rules[{_lua_str(key)}] then '
        f'pcall(function() hl._lmcp_rules[{_lua_str(key)}]:set_enabled(false) end); '
        f'hl._lmcp_rules[{_lua_str(key)}] = nil; return "removed" end; return "none"')
    res = _hyprctl_lua(host_env, host_sig, code)
    return ("removed" in res) or ("none" in res) or (res.strip() == "ok")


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


def _cleanup_runtime(runtime: str) -> None:
    try:
        shutil.rmtree(runtime, ignore_errors=True)
    except Exception:
        pass


def _apply_session_env(st: dict) -> None:
    for k in _HOST_KEYS:
        os.environ.pop(k, None)
    os.environ["XDG_RUNTIME_DIR"] = st.get("runtime_dir") or ""
    os.environ["WAYLAND_DISPLAY"] = "wayland-1"
    os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = st.get("hyprland_sig") or ""
    os.environ["GNOME_ACCESSIBILITY"] = "1"


def _restore_host_env() -> None:
    for k in _HOST_KEYS:
        os.environ.pop(k, None)
    for k, v in (_HOST.get("env") or {}).items():
        if v is not None:
            os.environ[k] = v


def _capture_host_env() -> tuple[dict, str]:
    if not _HOST.get("env"):
        host_env = {k: os.environ.get(k) for k in (*_HOST_KEYS, "DBUS_SESSION_BUS_ADDRESS")}
        host_sig = dstate.hyprland_sig()
        _HOST.update({"env": host_env, "sig": host_sig, "monitor": None})
    return _HOST["env"], _HOST["sig"]


def switch(name: str | None = None) -> dict:
    """切换当前活动隔离会话（name='host' 回到宿主环境；会话保持存活）。"""
    with _cross_process_lock():
        with _LOCK:
            return _switch_impl(name)


def _switch_impl(name: str | None) -> dict:
    global _STATE, _ACTIVE_NAME, _HOST_OPT_IN
    raw = (name or "").strip().lower()
    if raw in ("", "host"):
        _HOST_OPT_IN = True
        if _ACTIVE_NAME is not None:
            _restore_host_env()
            _ACTIVE_NAME = None
            _STATE = dict(_EMPTY_STATE)
            _write_registry()
        return status()
    if raw not in _SESSIONS:
        return {"ok": False, "error": f"未找到隔离会话: {name!r}",
                "sessions": list(_SESSIONS)}
    if raw == _ACTIVE_NAME:
        return status()
    st = _SESSIONS[raw]
    host_env = _HOST.get("env") or st.get("host_env") or {}
    host_sig = _HOST.get("sig") or st.get("host_sig") or ""
    output_name = st.get("headless_output") or f"{_HEADLESS_PREFIX}{os.getpid()}"
    workspace = str(st.get("workspace"))
    if not _set_headless_workspace_silent(host_env, host_sig, output_name, workspace):
        return {"ok": False,
                "error": f"切换会话 {raw!r} 失败：无法静默切换离屏输出工作区（不抢宿主焦点）",
                "active": _ACTIVE_NAME, "sessions": list(_SESSIONS)}
    _apply_session_env(st)
    _STATE = st
    _ACTIVE_NAME = raw
    _HOST_OPT_IN = False
    _write_registry()
    return status()


def start(width: int = 1280, height: int = 720, name: str | None = None) -> dict:
    """启动隔离 Hyprland 桌面并切换所有 MCP 工具到该会话（跨进程串行）。
    name 可选：同进程可保留多个命名隔离会话（start 新会话会切换过去）。"""
    with _cross_process_lock():
        return _start_impl(width, height, name)


def _start_impl(width: int = 1280, height: int = 720, name: str | None = None) -> dict:
    global _STATE, _ACTIVE_NAME, _HOST_OPT_IN
    _HOST_OPT_IN = False
    with _LOCK:
        try:
            target_name = _norm_session_name(name) if name is not None else None
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if target_name and target_name in _SESSIONS:
            if _ACTIVE_NAME != target_name:
                return _switch_impl(target_name)
            return status()
        if target_name is None and _ACTIVE_NAME is not None:
            return status()
        target_name = target_name or "default"
        if target_name in _SESSIONS:
            if _ACTIVE_NAME != target_name:
                return _switch_impl(target_name)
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
            host_env, host_sig = _capture_host_env()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"当前宿主不是可用 Hyprland: {exc}"}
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
        host_monitor = _HOST.get("monitor")
        host_monitor_id = None
        focused_monitor = None
        try:
            mons = _host_monitors(host_env, host_sig)
            # 忽略其它并发隔离会话的离屏输出，宿主显示器只选用户真实显示器。
            real_mons = [m for m in mons
                         if not _is_virtual_output(str(m.get("name") or ""))]
            focused = next((m for m in real_mons if m.get("focused")), None)
            if focused:
                focused_monitor = focused.get("name")
            if not host_monitor or not any(m.get("name") == host_monitor for m in real_mons):
                chosen = focused or (real_mons[0] if real_mons else {})
                host_monitor = chosen.get("name")
            host_monitor_id = next(
                (m.get("id") for m in real_mons if m.get("name") == host_monitor), None)
            if host_monitor:
                _HOST["monitor"] = host_monitor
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
        used_slots = {int(s.get("slot")) for s in _SESSIONS.values()
                      if s.get("slot") is not None}
        slot = 0
        while slot in used_slots:
            slot += 1
        workspace = _workspace_for(slot)
        output_name = f"{_HEADLESS_PREFIX}{os.getpid()}"
        # 同进程多个会话共享一个离屏 headless 输出，各占独立工作区；首个会话创建输出。
        headless_ok = False
        created_output = False
        mons_now = _host_monitors(host_env, host_sig)
        output_exists = any(m.get("name") == output_name for m in mons_now)
        if output_exists:
            headless_ok = True
        else:
            try:
                if not _SESSIONS:
                    _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
            except Exception:
                pass
            try:
                _host_hyprctl(host_env, host_sig, "output", "create", "headless", output_name)
                created_output = True
                deadline_m = time.monotonic() + 3.0
                while time.monotonic() < deadline_m:
                    mons = json.loads(_host_hyprctl(host_env, host_sig, "monitors", "-j"))
                    if any(m.get("name") == output_name for m in mons):
                        headless_ok = True
                        break
                    time.sleep(0.08)
            except Exception:
                headless_ok = False
        if not headless_ok:
            if created_output and not _SESSIONS:
                try:
                    _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
                except Exception:
                    pass
            return {"ok": False, "error": "宿主无法创建离屏 headless 输出（hyprctl output create headless 失败）"}
        # v1.6.4：全程不切宿主焦点/活动工作区。
        # 1) 静默把离屏输出切到目标工作区；2) 临时窗口规则让嵌套 Hyprland 窗口先
        #    落在当前宿主显示器的非活动隐藏工作区，再移到离屏输出目标工作区。
        if not _set_headless_workspace_silent(host_env, host_sig, output_name, workspace):
            _restore_active_output_workspace(host_env, host_sig, output_name)
            if created_output and not _SESSIONS:
                try:
                    _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
                except Exception:
                    pass
            return {"ok": False, "error": "无法静默设置离屏输出工作区（不抢宿主焦点）"}
        hidden_workspace = _hidden_workspace_for(slot)
        try:
            existing_ws = {
                str(w.get("id")) for w in json.loads(
                    _host_hyprctl(host_env, host_sig, "workspaces", "-j"))
                if isinstance(w, dict)}
            while hidden_workspace in existing_ws:
                hidden_workspace = str(int(hidden_workspace) + 1)
        except Exception:
            pass
        rule_key = _nested_rule_key(slot)
        rule_monitor = focused_monitor or host_monitor
        if not rule_monitor or not _add_nested_window_rule(
                host_env, host_sig, rule_key, rule_monitor, hidden_workspace):
            _restore_active_output_workspace(host_env, host_sig, output_name)
            if created_output and not _SESSIONS:
                try:
                    _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
                except Exception:
                    pass
            return {"ok": False, "error": "无法添加静默放置窗口规则（Hyprland Lua window_rule 不可用）"}
        rule_active = True
        runtime = _runtime_dir(slot)
        proc = None

        def _cleanup_failed_start() -> None:
            nonlocal rule_active
            if proc is not None:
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
            if rule_active:
                _remove_nested_window_rule(host_env, host_sig, rule_key)
                rule_active = False
            _restore_active_output_workspace(host_env, host_sig, output_name)
            if created_output and not _SESSIONS:
                try:
                    _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
                except Exception:
                    pass
            _cleanup_runtime(runtime)

        try:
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
            for k, v in host_env.items():
                if v is not None:
                    env[k] = v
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
                    tail = log_path.read_text(errors="replace")[-800:]
                except OSError:
                    tail = ""
                _cleanup_failed_start()
                return {"ok": False, "error": "隔离 Hyprland 启动失败（未出现 IPC socket）", "log_tail": tail}

            # 嵌套窗口由临时规则静默落在宿主隐藏工作区；找到后立即移除规则，
            # 再用显式 window 地址移到离屏输出目标工作区（不跟随、不聚焦）。
            host_addr = None
            for _ in range(40):
                host_addr = _find_nested_client(host_env, host_sig, proc.pid)
                if host_addr:
                    break
                time.sleep(0.05)
            hidden = False
            if host_addr:
                if _remove_nested_window_rule(host_env, host_sig, rule_key):
                    rule_active = False
                for attempt in range(8):
                    mons = _host_monitors(host_env, host_sig)
                    if not any(m.get("name") == output_name for m in mons):
                        break
                    if attempt == 0 or not hidden:
                        try:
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
                # 绝不把 AI 窗口留在用户显示器：清理并中止启动（不触碰宿主焦点）。
                _cleanup_failed_start()
                return {"ok": False, "error": "无法把嵌套 Hyprland 窗口移到离屏输出（已中止，避免遮挡宿主桌面）"}
        except Exception as exc:  # noqa: BLE001
            _cleanup_failed_start()
            return {"ok": False, "error": f"隔离会话启动异常: {type(exc).__name__}: {exc}"}
        finally:
            if rule_active:
                _remove_nested_window_rule(host_env, host_sig, rule_key)
                rule_active = False
        st = dict(_EMPTY_STATE)
        st.update({
            "active": True,
            "name": target_name,
            "slot": slot,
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
        _SESSIONS[target_name] = st
        _ACTIVE_NAME = target_name
        _STATE = st
        _apply_session_env(st)
        _write_registry()
        try:
            monitors = dstate.monitors()
            size = [int(monitors[0]["width"]), int(monitors[0]["height"])] if monitors else [int(width), int(height)]
        except Exception:
            size = [int(width), int(height)]
        st["size"] = size
        return {"ok": True, **status(), "hidden": hidden, "host_focus_untouched": True,
                "host_focus_restored": bool(prev_active and host_addr)}

def stop(name: str | None = None, all: bool = False) -> dict:
    """停止指定/当前隔离会话并恢复宿主环境（跨进程串行）。
    省略 name 时停止当前活动会话；若当前在宿主模式则清理全部存活会话；all=True 全部停止。"""
    with _cross_process_lock():
        return _stop_impl(name, all)


def _stop_one(nm: str) -> None:
    global _STATE, _ACTIVE_NAME
    st = _SESSIONS.pop(nm, None)
    if not st:
        return
    was_active = (nm == _ACTIVE_NAME)
    runtime = st.get("runtime_dir") or ""
    _kill_session_procs(runtime, st.get("pid"), st.get("proc"))
    _cleanup_runtime(runtime)
    if was_active:
        _restore_host_env()
        _ACTIVE_NAME = None
        _STATE = dict(_EMPTY_STATE)
    if not _SESSIONS:
        host_env = _HOST.get("env") or st.get("host_env") or {}
        host_sig = _HOST.get("sig") or st.get("host_sig") or ""
        output_name = st.get("headless_output") or f"{_HEADLESS_PREFIX}{os.getpid()}"
        try:
            _host_hyprctl(host_env, host_sig, "output", "remove", output_name)
        except Exception:
            pass
        _restore_host_env()
        _ACTIVE_NAME = None
        _STATE = dict(_EMPTY_STATE)
        _remove_registry()
        _HOST.update({"env": {}, "sig": None, "monitor": None})
    else:
        _write_registry()


def _stop_impl(name: str | None = None, all: bool = False) -> dict:
    global _STATE, _ACTIVE_NAME
    with _LOCK:
        if all:
            names = list(_SESSIONS.keys())
            if not names:
                return {"ok": True, **status(), "note": "当前没有隔离会话"}
            for nm in names:
                _stop_one(nm)
            return {"ok": True, **status(), "stopped": names}
        if name is not None:
            try:
                nm = _norm_session_name(name)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if nm not in _SESSIONS:
                return {"ok": False, "error": f"未找到隔离会话: {name!r}",
                        "sessions": list(_SESSIONS)}
            names = [nm]
        elif _ACTIVE_NAME is not None:
            names = [_ACTIVE_NAME]
        elif _SESSIONS:
            names = list(_SESSIONS.keys())
        else:
            return {"ok": True, **status(), "note": "当前没有隔离会话"}
        for nm in names:
            _stop_one(nm)
        return {"ok": True, **status(), "stopped": names}


def is_active() -> bool:
    return _ACTIVE_NAME is not None and bool(_STATE.get("active"))


def _atexit_stop() -> None:
    try:
        if _SESSIONS:
            stop(all=True)
    except Exception:
        pass


atexit.register(_atexit_stop)


def status() -> dict:
    active = is_active()
    st = _STATE if active else {}
    host_env = (st.get("host_env") if active else None) or _HOST.get("env") or {}
    sessions = []
    for nm, s in _SESSIONS.items():
        sessions.append({
            "name": nm,
            "active": nm == _ACTIVE_NAME,
            "pid": s.get("pid"),
            "session_id": s.get("session_id"),
            "runtime_dir": s.get("runtime_dir"),
            "headless_output": s.get("headless_output"),
            "workspace": s.get("workspace"),
            "size": s.get("size"),
            "started_at": s.get("started_at"),
        })
    out = {
        "ok": True,
        "active": active,
        "mode": "isolated" if active else "host",
        "auto_isolate": auto_isolate_enabled(),
        "host_opt_in": _HOST_OPT_IN,
        "name": _ACTIVE_NAME,
        "pid": st.get("pid"),
        "session_id": st.get("session_id"),
        "runtime_dir": st.get("runtime_dir"),
        "wayland_display": os.environ.get("WAYLAND_DISPLAY"),
        "hyprland_sig": st.get("hyprland_sig"),
        "size": st.get("size"),
        "hidden_on_host": bool(st.get("hidden")),
        "headless_output": st.get("headless_output"),
        "workspace": st.get("workspace"),
        "host_monitor": st.get("host_monitor"),
        "started_at": st.get("started_at"),
        "host_runtime_dir": (host_env.get("XDG_RUNTIME_DIR")
                             or os.environ.get("XDG_RUNTIME_DIR")) or f"/run/user/{_uid()}",
        "sessions": sessions,
    }
    return out
