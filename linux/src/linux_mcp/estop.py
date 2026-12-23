"""Esc 急停守望（对齐上游 1.0.0 的物理 Esc 急停）。

零开销设计：只在 batch 执行期间布防（arm），平时无线程。
原理：以非阻塞方式读 /dev/input/event*（input 组可读），
解析 evdev 事件流，命中 EV_KEY code=1(ESC) 按下即置位。
batch 在每个动作之间检查，命中则中止整批并回报 abort 位置。
"""

import glob
import os
import struct
import threading

EV_KEY = 0x01
KEY_ESC = 1
_EVENT = struct.Struct("qqHHi")  # timeval(8+8) + type/code/value = 24B


class EscWatcher:
    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.triggered = threading.Event()

    @property
    def armed(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def arm(self) -> bool:
        """布防。返回是否成功（input 组不可读时降级为 False，batch 照跑）。"""
        if self.armed:
            return True
        if not self._can_read_events():
            return False
        self.triggered.clear()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="esc-estop")
        self._thread.start()
        return True

    def disarm(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._thread = None

    def _can_read_events(self) -> bool:
        return any(os.access(d, os.R_OK) for d in glob.glob("/dev/input/event*"))

    def _loop(self) -> None:
        fds = []
        for dev in sorted(glob.glob("/dev/input/event*")):
            try:
                f = open(dev, "rb", buffering=0)
                os.set_blocking(f.fileno(), False)
                fds.append(f)
            except OSError:
                continue
        try:
            while not self._stop.is_set():
                hit = False
                for f in fds:
                    while True:
                        try:
                            data = f.read(_EVENT.size)
                        except (BlockingIOError, OSError):
                            data = None
                        if not data:
                            break
                        if len(data) == _EVENT.size:
                            _tv_s, _tv_us, etype, code, value = _EVENT.unpack(data)
                            if etype == EV_KEY and code == KEY_ESC and value == 1:
                                hit = True
                if hit:
                    self.triggered.set()
                    return
                self._stop.wait(0.03)
        finally:
            for f in fds:
                try:
                    f.close()
                except OSError:
                    pass


watcher = EscWatcher()
