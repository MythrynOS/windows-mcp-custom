"""One-shot and session-scoped mouse input for a single approved window.

Only the normal MCP process listens. Its isolated elevated helper accepts
bounded numeric mouse actions after a local consent prompt.
"""
from __future__ import annotations

import ctypes as c
import json
import os
import threading
from contextlib import closing
import sys
import time
from ctypes import wintypes as w

u = c.WinDLL("user32", use_last_error=True)
k = c.WinDLL("kernel32", use_last_error=True)
a = c.WinDLL("advapi32", use_last_error=True)
k.OpenProcess.restype = w.HANDLE
u.GetForegroundWindow.restype = w.HWND
u.WindowFromPoint.restype = w.HWND
u.GetAncestor.restype = w.HWND
u.WindowFromPoint.argtypes = [w.POINT]


def process_info(pid: int) -> tuple[int, int, bool]:
    """Return creation time, mandatory integrity RID and UIAccess."""
    handle = w.HANDLE(k.OpenProcess(0x1000, False, pid))
    if not handle:
        raise c.WinError(c.get_last_error())
    token = w.HANDLE()
    try:
        stamps = (c.c_uint64 * 4)()
        if not k.GetProcessTimes(handle, *(c.byref(stamps, i * 8) for i in range(4))):
            raise c.WinError(c.get_last_error())
        if not a.OpenProcessToken(handle, 8, c.byref(token)):
            raise c.WinError(c.get_last_error())
        buf = c.create_string_buffer(512)
        size, ui = w.DWORD(), w.DWORD()
        if not a.GetTokenInformation(token, 25, buf, len(buf), c.byref(size)):
            raise c.WinError(c.get_last_error())
        sid = c.c_void_p.from_buffer(buf).value
        if not sid or not a.IsValidSid(c.c_void_p(sid)) or c.c_ubyte.from_address(sid+1).value != 1:
            raise OSError("Unexpected mandatory label")
        if not a.GetTokenInformation(token, 26, c.byref(ui), 4, c.byref(size)):
            raise c.WinError(c.get_last_error())
        return stamps[0], w.DWORD.from_address(sid+8).value, bool(ui.value)
    finally:
        if token:
            k.CloseHandle(token)
        k.CloseHandle(handle)


def window_pid(hwnd: int) -> int:
    pid = w.DWORD()
    if not hwnd or not u.GetWindowThreadProcessId(w.HWND(hwnd), c.byref(pid)):
        raise OSError("Window no longer exists")
    return pid.value


def input_warning(hwnd: int) -> str:
    try:
        pid = window_pid(hwnd)
        _, dest, _ = process_info(pid)
        _, own, ui = process_info(os.getpid())
    except OSError:
        return "[ACCESS_UNKNOWN] 无法读取窗口权限，未确认可输入。"
    if dest > own and not ui:
        return (f"[UIPI] hwnd={hwnd} pid={pid} targetIL={dest} callerIL={own} "
                "高权限窗口。普通输入受限，勿重复点击。需本人授权。连续操作用 pointer_begin / pointer_send / pointer_end，单批用 reviewed_pointer。")
    return ""


def identity(hwnd: int) -> list[int]:
    h = w.HWND(hwnd)
    pid = window_pid(hwnd)
    birth, level, _ = process_info(pid)
    rect = w.RECT()
    if (not u.IsWindowVisible(h) or u.IsIconic(h) or not u.IsWindowEnabled(h)
            or u.GetAncestor(h, 2) != hwnd or not u.GetWindowRect(h, c.byref(rect))):
        raise OSError("Target must be a visible, enabled, restored top-level window")
    return [hwnd, pid, birth, level, rect.left, rect.top, rect.right, rect.bottom]


def validate(target: list[int], actions: list[list[int]]) -> None:
    if type(target) is not list or len(target) != 8 or any(type(n) is not int for n in target):
        raise ValueError("Invalid window identity")
    if target[3] != 0x3000:
        raise ValueError("Only high-integrity application windows are supported")
    if type(actions) is not list or not 1 <= len(actions) <= 4:
        raise ValueError("Provide 1-4 pointer actions")
    _, _, _, _, l, t, r, b = target
    for row in actions:
        if (type(row) is not list or len(row) not in (2, 4)
                or any(type(n) is not int for n in row)):
            raise ValueError("Use [x,y] for left click or [x1,y1,x2,y2] for drag")
        if any(not (l <= x < r and t <= y < b) for x, y in zip(row[::2], row[1::2])):
            raise ValueError("Pointer coordinates must be inside the bound window")


def dispatch(target: list[int], actions: list[list[int]], expiration: int) -> int:
    """Exit codes 10=Esc, 11=cancel, 12=stale/obscured, 13=input, 14=expired."""
    validate(target, actions)
    result = _approve(target, actions, expiration)
    return result or _perform(target, actions, expiration)


def _approve(target, actions, expiration):
    validate(target, [[target[4], target[5]]] if actions is None else actions)
    hwnd = target[0]
    h = w.HWND(hwnd)
    if process_info(os.getpid())[1] != target[3] or identity(hwnd) != target:
        return 12
    label = c.create_unicode_buffer(256)
    u.GetWindowTextW(h, label, len(label))
    if not label.value:
        return 12
    # No window title, file path or string from the model is executed.
    msg = (f"仅本次操作 · {label.value[:80]!r}\nPID {target[1]}   HWND {hwnd}\n"
           "请核对应用和物理屏幕坐标。拒绝或超时均不会执行。\n\n"
           + "\n".join(("左键点击 " if len(p) == 2 else "左键拖动 ") + str(p) for p in (actions or []))
           + "\n\n确定允许以上操作？执行中可按 Esc 停止。")
    if actions is None:
        msg = (f"授权连续鼠标控制 · {label.value[:80]!r}\nPID {target[1]}   HWND {hwnd}\n\n"
               "接下来最多 20 分钟、128 批，Windows-MCP 可以在该窗口内自动左击、拖动，"
               "不再逐批确认。请只在信任当前任务时允许。\n\n"
               "按 Esc、切换窗口或停止 MCP 即结束。确认允许连续控制？")
    if time.monotonic_ns() > expiration:
        return 14
    if u.GetAsyncKeyState(0x1B) & 0x8000:
        return 10
    # Bound the lifetime even when the consent dialog is left unattended.
    timer = threading.Timer(max(0, (expiration-time.monotonic_ns())/1e9), os._exit, args=(14,))
    timer.daemon = True
    timer.start()
    try:
        approved = u.MessageBoxW(None, msg, ("Windows-MCP · 管理员窗口连续鼠标授权" if actions is None else "Windows-MCP · 管理员窗口单次鼠标授权"), 0x40000 | 0x10000 | 0x100 | 0x31)
    finally:
        timer.cancel()
        timer.join()
    if approved != 1:
        return 11
    if time.monotonic_ns() > expiration:
        return 14
    u.SetForegroundWindow(h)
    time.sleep(0.25)
    if u.GetForegroundWindow() != hwnd or identity(hwnd) != target:
        return 12
    if u.GetAsyncKeyState(0x1B) & 0x8001:
        return 10
    return 0


def _perform(target, actions, expiration, link=None):
    validate(target, actions)
    hwnd = target[0]
    if any(u.GetAsyncKeyState(v) & 0x8000 for v in (1, 2, 16, 17, 18, 91, 92)):
        return 12

    def check(x=None, y=None):
        if u.GetAsyncKeyState(0x1B) & 0x8001:
            return 10
        if time.monotonic_ns() > expiration:
            return 14
        if link is not None and not k.PeekNamedPipe(link.handle, None, 0, None, None, None):
            return 12
        if u.GetForegroundWindow() != hwnd or identity(hwnd) != target:
            return 12
        if any(u.GetAsyncKeyState(v) & 0x8000 for v in (2, 16, 17, 18, 91, 92)):
            return 12
        if x is not None:
            top = u.WindowFromPoint(w.POINT(x, y))
            if not top or u.GetAncestor(w.HWND(top), 2) != hwnd or window_pid(top) != target[1]:
                return 12
        return 0

    def move(x, y):
        status = check(x, y)
        if status:
            return status
        pos = w.POINT()
        if not u.SetCursorPos(x, y) or not u.GetCursorPos(c.byref(pos)) or (pos.x, pos.y) != (x, y):
            return 13
        return check(x, y)

    for row in actions:
        if identity(hwnd) != target:
            return 12
        x, y = row[:2]
        status = move(x, y)
        if status:
            return status
        time.sleep(.04)
        status = move(x, y)
        if status:
            return status
        try:
            u.mouse_event(2, 0, 0, 0, 0)
            time.sleep(.045)
            if len(row) == 4:
                for i in range(1, 33):
                    status = move(x + round((row[2]-x)*i/32), y + round((row[3]-y)*i/32))
                    if status:
                        return status
                    time.sleep(.012)
        finally:
            u.mouse_event(4, 0, 0, 0, 0)
        for _ in range(20):
            time.sleep(.02)
            status = check()
            if status:
                return status
    return 0


def request_pointer(hwnd: int, actions: list[list[int]]) -> str:
    """Only invoked for an explicit standalone request. Never replay failed input."""
    import win32event
    import win32process

    target = identity(hwnd)
    validate(target, actions)
    if not input_warning(hwnd).startswith("[UIPI]"):
        raise ValueError("普通窗口请使用现有 Batch，不请求管理员权限。")
    until = time.monotonic_ns() + 90_000_000_000
    proc = _launch([target, actions, until])
    try:
        if win32event.WaitForSingleObject(proc, 92000) != win32event.WAIT_OBJECT_0:
            return "[REVIEW_EXPIRED] 请求已过期，检查现场，不要重放。"
        result = win32process.GetExitCodeProcess(proc)
    finally:
        proc.Close()
    return _status(result)


# Single-client local pipe. The normal MCP owns the server. The helper connects
# once, without impersonation rights. Both ends check their peer's process ID.

k.CreateNamedPipeW.restype = k.CreateFileW.restype = w.HANDLE
_INVALID = c.c_void_p(-1).value
_DURATION = 1200
_lock = threading.Lock()
_active = None


def _name(nonce):
    if type(nonce) is not int or not (0 < nonce < 2**128):
        raise ValueError("Invalid channel")
    return rf"\\.\pipe\windows-mcp-pointer-{nonce:032x}"


def _peer(handle, query, expected):
    pid = w.DWORD()
    if not query(handle, c.byref(pid)) or pid.value != expected:
        raise OSError("Unexpected pipe peer")


class _Link:
    def __init__(self, raw):
        if not raw or raw == _INVALID:
            raise c.WinError(c.get_last_error())
        self.handle = w.HANDLE(raw)
        self.pending = b""

    def close(self):
        if self.handle:
            k.CloseHandle(self.handle)
            self.handle = None

    def send(self, value):
        data = json.dumps(value, separators=(",", ":")).encode("ascii") + b"\n"
        size = w.DWORD()
        if len(data) > 512 or not k.WriteFile(self.handle, data, len(data), c.byref(size), None) or size.value != len(data):
            raise OSError("Pointer channel closed")

    def receive(self, deadline, guard=None):
        while time.monotonic_ns() < deadline:
            if guard:
                guard()
            available = w.DWORD()
            if not k.PeekNamedPipe(self.handle, None, 0, None, c.byref(available), None):
                raise OSError("Pointer channel closed")
            if not available.value:
                time.sleep(0.025)
                continue
            if available.value + len(self.pending) > 512:
                raise ValueError("Frame too large")
            buf = c.create_string_buffer(available.value)
            count = w.DWORD()
            if not k.ReadFile(self.handle, buf, len(buf), c.byref(count), None) or not count.value:
                raise OSError("Pointer channel closed")
            self.pending += buf.raw[:count.value]
            if b"\n" in self.pending:
                data, self.pending = self.pending.split(b"\n", 1)
                if self.pending:
                    raise ValueError("Pipelining disabled")
                return json.loads(data)
        raise TimeoutError("Pointer request expired")


def _listen(nonce):
    # Duplex, first instance only, nonblocking, reject remote clients.
    return _Link(k.CreateNamedPipeW(_name(nonce), 3 | 0x80000, 1 | 8, 1, 4096, 4096, 0, None))


def _connect(nonce, pid):
    # SECURITY_SQOS_PRESENT | SECURITY_ANONYMOUS
    link = _Link(k.CreateFileW(_name(nonce), 0xC0000000, 0, None, 3, 0x100000, None))
    try:
        _peer(link.handle, k.GetNamedPipeServerProcessId, pid)
        return link
    except BaseException:
        link.close()
        raise


def _accept(link, pid, deadline, alive):
    while time.monotonic_ns() < deadline and alive():
        if k.ConnectNamedPipe(link.handle, None) or c.get_last_error() == 535:
            _peer(link.handle, k.GetNamedPipeClientProcessId, pid)
            return
        if c.get_last_error() != 536:  # ERROR_PIPE_LISTENING
            raise c.WinError(c.get_last_error())
        time.sleep(.025)
    raise OSError("Pointer helper unavailable")


def _serve(link, target, until):
    """Only the trusted local consent dialog can start this loop."""
    def guard():
        if u.GetAsyncKeyState(0x1B) & 0x8001:
            raise InterruptedError("Esc")
        if u.GetForegroundWindow() != target[0] or identity(target[0]) != target:
            raise OSError("Window changed")

    try:
        for seq in range(1, 129):
            packet = link.receive(until, guard)
            if packet is None:
                return 0
            if type(packet) is not list or len(packet) != 3:
                return 15
            number, deadline, actions = packet
            if type(number) is not int or number != seq or type(deadline) is not int:
                return 15
            if not time.monotonic_ns() < deadline <= min(until, time.monotonic_ns()+10_000_000_000):
                return 14
            guard()
            status = _perform(target, actions, deadline, link)
            link.send([seq, status])
            if status:
                return status
        return 0
    except InterruptedError:
        return 10
    except TimeoutError:
        return 14
    except (OSError, ValueError):
        return 12


def _session_child(target, channel, expiration):
    if type(channel) is not list or len(channel) != 3:
        return 15
    nonce, pid, born = channel
    if type(pid) is not int or process_info(pid)[:2] != (born, 8192):
        return 12
    with closing(_connect(nonce, pid)) as link:
        result = _approve(target, None, expiration)
        link.send(result)
        if result:
            return result
        return _serve(link, target, time.monotonic_ns() + _DURATION * 10**9)


def _launch(data):
    import subprocess
    from pathlib import Path
    from win32com.shell import shell, shellcon
    exe = Path(sys.base_prefix) / "pythonw.exe"
    args = json.dumps(data, separators=(",", ":"))
    info = shell.ShellExecuteEx(
        fMask=shellcon.SEE_MASK_NOCLOSEPROCESS | 0x100,
        lpVerb="runas", lpFile=str(exe), lpDirectory=str(exe.parent),
        lpParameters=subprocess.list2cmdline(["-I", "-S", "-B", str(Path(__file__).resolve()), args]),
        nShow=1,
    )
    return info["hProcess"]


def _status(result):
    return {
        0: "[INPUT_SENT] 仅确认已派发，须重新截图验证结果。",
        10: "[ESC_ABORT] 用户急停。停止后续操作。",
        11: "[REVIEW_CANCELLED] 用户未授权。停止后续操作。",
        12: "[TARGET_CHANGED] 窗口、焦点或遮挡变化。检查现场，不要重放。",
        13: "[INPUT_FAILED] 鼠标定位失败。检查现场，不要重放。",
        14: "[REVIEW_EXPIRED] 授权已过期。检查现场，不要重放。",
    }.get(result, f"[REVIEW_FAILED] exit={result}，检查现场，不要重放。")


class _Session:
    def __init__(self, target):
        import secrets
        self.target = target
        self.seq = 0
        self.nonce = secrets.randbits(128)
        self.link = _listen(self.nonce)
        self.proc = None

    def alive(self):
        import win32event
        return self.proc is not None and win32event.WaitForSingleObject(self.proc, 0) == 258

    def start(self):
        expiration = time.monotonic_ns() + 90_000_000_000
        channel = [self.nonce, os.getpid(), process_info(os.getpid())[0]]
        self.proc = _launch([self.target, None, expiration, channel])
        _accept(self.link, k.GetProcessId(w.HANDLE(int(self.proc))), expiration, self.alive)
        status = self.link.receive(expiration)
        if type(status) is not int:
            raise ValueError("Invalid status")
        self.until = time.monotonic_ns() + (_DURATION - 1) * 10**9
        return status

    def send(self, actions):
        if not self.alive():
            import win32process
            return win32process.GetExitCodeProcess(self.proc) or 14
        validate(self.target, actions)
        if identity(self.target[0]) != self.target:
            return 12
        deadline = min(self.until, time.monotonic_ns()+8_000_000_000)
        if deadline <= time.monotonic_ns():
            return 14
        self.seq += 1
        self.link.send([self.seq, deadline, actions])
        seq, result = self.link.receive(deadline+500_000_000)
        if seq != self.seq or type(result) is not int:
            raise ValueError("Invalid reply")
        return result

    def close(self):
        self.link.close()
        if self.proc is not None:
            self.proc.Close()
            self.proc = None


def _end():
    global _active
    if _active is not None:
        _active.close()
        _active = None


def session_request(op, hwnd, actions=None):
    global _active
    if not _lock.acquire(False):
        return "[SESSION_BUSY] 已有请求进行中，不排队。"
    try:
        if op == "pointer_end":
            _end()
            return "[SESSION_CLOSED] 已关闭鼠标通道。"
        if op == "pointer_begin":
            if _active is not None and _active.alive():
                return "[SESSION_BUSY] 已有授权，不重复启动。"
            _end()
            target = identity(hwnd)
            validate(target, [[target[4], target[5]]])
            if not input_warning(hwnd).startswith("[UIPI]"):
                raise ValueError("普通窗口使用常规 Batch。")
            _active = _Session(target)
            status = _active.start()
            if status == 0:
                return f"[SESSION_READY] hwnd={hwnd} 最长20分钟，最多128批。请用 pointer_send。"
        elif op == "pointer_send":
            if _active is None:
                return "[SESSION_CLOSED] 未建立会话。不会自动申请权限。"
            if _active.target[0] != hwnd:
                _end()
                return _status(12)
            status = _active.send(actions)
            if status == 0 and _active.seq < 128:
                return _status(0)
        else:
            raise ValueError("Unknown operation")
        _end()
        return _status(status)
    except BaseException:
        _end()
        raise
    finally:
        _lock.release()


if __name__ == "__main__":
    try:
        if not sys.flags.isolated or not sys.flags.no_site or len(sys.argv) != 2:
            sys.exit(15)
        u.SetProcessDpiAwarenessContext(c.c_void_p(-4))
        data = json.loads(sys.argv[1])
        bound, plan, until = data[:3]
        if type(until) is not int or until > time.monotonic_ns() + 90_000_000_000:
            sys.exit(14)
        if len(data) == 4 and plan is None:
            sys.exit(_session_child(bound, data[3], until))
        if len(data) != 3:
            sys.exit(15)
        sys.exit(dispatch(bound, plan, until))
    except Exception:
        sys.exit(15)
