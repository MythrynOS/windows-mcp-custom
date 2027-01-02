"""用户活动守望（协作模式 / 用户优先）。

问题：Wayland 单 seat 下，MCP 的虚拟指针/虚拟键盘与用户物理键鼠共享同一套
焦点与光标。如果 AI 在用户正在操作时继续点击/输入，就会与用户抢鼠标、抢焦点、
抢输入框。Linux 没有「第二个独立 seat」的通用 API，所以同一桌面上的正确策略是
**用户优先**：检测到物理键鼠活动后立即停止后续输入并让出控制权，绝不和用户抢。

本模块只读打开物理 evdev 设备（O_RDONLY|O_NONBLOCK），不 grab、不消费事件，
对用户和 compositor 零影响。跳过合成/远程设备（ydotool、lmcp、uu-remote、wtype），
避免把工具自己的注入或其它账户的输入误判成当前用户活动。

可通过环境变量关闭：LINUX_MCP_COOPERATIVE=0；空闲阈值 LINUX_MCP_USER_IDLE_MS（默认 350ms）。
接管 latch（v1.5.8）：检测到用户活动后保持让出，直到用户连续安静
LINUX_MCP_USER_RESUME_MS（默认 1200ms）才恢复 AI 操作，避免用户短暂停顿即被抢焦点。
"""

from __future__ import annotations

import glob
import os
import select
import struct
import threading
import time

EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03

_EVENT = struct.Struct("qqHHi")  # timeval + type/code/value = 24B

_IGNORED_NAME_PARTS = (
    "ydotool", "lmcp", "uu-remote", "wtype", "virtual",
    "power button", "sleep button", "pc speaker", "hda ", "hdmi", "video bus", "wmi hotkeys",
)


class UserActive(RuntimeError):
    """用户正在使用物理键鼠；协作模式下停止 AI 输入并让出控制权。"""


def _device_name(dev: str) -> str:
    name = os.path.basename(dev)
    try:
        with open(f"/sys/class/input/{name}/device/name") as f:
            return f.read().strip()
    except OSError:
        return ""


def _is_ignored_name(name: str) -> bool:
    low = (name or "").lower()
    return any(k in low for k in _IGNORED_NAME_PARTS)


def _has_input_capability(dev: str) -> bool:
    """只收键盘/鼠标/触摸类设备：至少具备 key 或 rel 能力。

    只有 abs 的键盘设备（本机 Telink 键盘的传感器节点）会输出噪声，不能当成用户操作。
    """
    name = os.path.basename(dev)
    base = f"/sys/class/input/{name}/device/capabilities"
    for cap in ("key", "rel"):
        try:
            with open(f"{base}/{cap}") as f:
                words = f.read().split()
            if words and any(int(w, 16) != 0 for w in words):
                return True
        except (OSError, ValueError):
            continue
    return False


def _is_user_event(etype: int, code: int, value: int) -> bool:
    """是否算用户主动操作：按键/鼠标键按下或重复、相对移动/滚轮、触摸/数位板。"""
    if etype == EV_KEY:
        return value in (1, 2)
    if etype == EV_REL:
        return value != 0
    if etype == EV_ABS:
        return True
    return False


class UserActivityWatcher:
    """常驻只读监听物理键鼠；线程只维护最近活动时间，不阻塞任何调用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._fds: list = []
        self._last_activity = 0.0
        self._last_name = ""
        self._seq = 0
        self._takeover = False
        self._next_rescan = 0.0
        self._started_at = 0.0

    def _open_devices(self) -> list:
        if self._fds:
            return self._fds
        fds = []
        for dev in sorted(glob.glob("/dev/input/event*")):
            name = _device_name(dev)
            if _is_ignored_name(name) or not _has_input_capability(dev):
                continue
            try:
                f = open(dev, "rb", buffering=0)
                os.set_blocking(f.fileno(), False)
                fds.append((f, name))
            except OSError:
                continue
        self._fds = fds
        self._next_rescan = time.monotonic() + 2.0
        return fds

    @staticmethod
    def _drain(fds: list) -> None:
        for f, _name in fds:
            for _ in range(512):
                try:
                    data = f.read(_EVENT.size)
                except (BlockingIOError, InterruptedError):
                    break
                except OSError:
                    break
                if not data or len(data) != _EVENT.size:
                    break

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            fds = self._open_devices()
            self._drain(fds)
            self._started_at = time.monotonic()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="user-activity")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t:
            t.join(timeout=1.0)
        self._thread = None

    def _rescan(self, fds: list) -> list:
        """设备热插拔/重建：保留已打开的 fd，补充新设备。"""
        names = {n for _f, n in fds}
        for dev in sorted(glob.glob("/dev/input/event*")):
            name = _device_name(dev)
            if name in names or _is_ignored_name(name) or not _has_input_capability(dev):
                continue
            try:
                f = open(dev, "rb", buffering=0)
                os.set_blocking(f.fileno(), False)
                fds.append((f, name))
                names.add(name)
            except OSError:
                continue
        self._next_rescan = time.monotonic() + 2.0
        return fds

    def _loop(self) -> None:
        fds = self._open_devices()
        while not self._stop.is_set():
            if not fds or time.monotonic() >= self._next_rescan:
                fds = self._rescan(fds)
                self._fds = fds
            if not fds:
                self._stop.wait(0.25)
                continue
            try:
                ready, _, _ = select.select([f for f, _ in fds], [], [], 0.05)
            except (OSError, ValueError):
                time.sleep(0.05)
                continue
            dead = []
            for f, name in fds:
                if f not in ready:
                    continue
                while True:
                    try:
                        data = f.read(_EVENT.size)
                    except (BlockingIOError, InterruptedError):
                        break
                    except OSError:
                        dead.append((f, name))
                        break
                    if not data or len(data) != _EVENT.size:
                        break
                    _ts, _tus, etype, code, value = _EVENT.unpack(data)
                    if _is_user_event(etype, code, value):
                        with self._lock:
                            self._last_activity = time.monotonic()
                            self._last_name = name
                            self._seq += 1
                            self._takeover = True
            for item in dead:
                try:
                    item[0].close()
                except OSError:
                    pass
                try:
                    fds.remove(item)
                except ValueError:
                    pass
            if dead:
                self._fds = fds

    def idle_ms(self) -> float:
        """距最近一次物理键鼠活动多少毫秒；从未检测到返回 inf。"""
        with self._lock:
            last = self._last_activity
        if not last:
            return float("inf")
        return max(0.0, (time.monotonic() - last) * 1000.0)

    def last_device(self) -> str:
        with self._lock:
            return self._last_name

    def should_yield(self, idle_ms: float | None = None) -> bool:
        """协作模式开启且用户最近有物理输入（含接管 latch）→ True。"""
        from .config import COOPERATIVE, USER_IDLE_MS, USER_RESUME_MS
        if not COOPERATIVE:
            return False
        from . import session
        if session.is_active():
            # 隔离会话里 AI 有自己的 compositor/seat，用户在宿主桌面的输入不会互相影响
            return False
        started_now = not (self._thread and self._thread.is_alive())
        self.start()
        # 首次启动/线程刚建立时给一个极短采样窗口，避免用户正在拖动时漏判
        if started_now and self._last_activity == 0.0:
            time.sleep(0.05)
        with self._lock:
            takeover = self._takeover
        idle = self.idle_ms()
        if idle_ms is not None:
            return idle < float(idle_ms)
        threshold = float(USER_IDLE_MS)
        if takeover:
            threshold = max(threshold, float(USER_RESUME_MS))
        yield_now = idle < threshold
        with self._lock:
            if yield_now:
                self._takeover = True
            elif takeover:
                self._takeover = False
        return yield_now

    def status(self) -> dict:
        from .config import COOPERATIVE, USER_IDLE_MS, USER_RESUME_MS
        from . import session
        isolated = session.is_active()
        self.start()
        idle = self.idle_ms()
        with self._lock:
            takeover = self._takeover
        enabled = bool(COOPERATIVE and not isolated)
        threshold = float(USER_IDLE_MS)
        if takeover:
            threshold = max(threshold, float(USER_RESUME_MS))
        return {
            "enabled": enabled,
            "isolated": isolated,
            "idle_ms": None if idle == float("inf") else round(idle, 1),
            "threshold_ms": int(USER_IDLE_MS),
            "resume_ms": int(USER_RESUME_MS),
            "takeover": bool(enabled and takeover),
            "yielding": bool(enabled and idle < threshold),
            "last_device": self.last_device(),
            "active": bool(enabled and idle < float(USER_IDLE_MS)),
        }


watcher = UserActivityWatcher()
