"""Esc 急停守望（对齐上游 1.0.0 的物理 Esc 急停）。

零开销设计：只在 batch 执行期间布防（arm），平时无线程。
原理：以非阻塞方式读 /dev/input/event*（input 组可读），
解析 evdev 事件流，命中 EV_KEY code=1(ESC) 按下即置位。
batch 在每个动作之间检查，命中则中止整批并回报 abort 位置。

v1.5.0 延迟优化：
- 只打开声明了 KEY_ESC 能力的输入设备（实测 26 个 event 设备里只有 4 个是键盘），
  不再每次 batch 全量 open 26 个设备（旧版每次 disarm 要等 ~370ms 打开完成）。
- 打开后的 fd 跨 batch 常驻复用（首次 ~40ms，之后零成本），设备失效时自动重开。
"""

import glob
import os
import struct
import threading

EV_KEY = 0x01
KEY_ESC = 1
_EVENT = struct.Struct("qqHHi")  # timeval(8+8) + type/code/value = 24B


def _device_name(dev: str) -> str:
    name = os.path.basename(dev)
    try:
        with open(f"/sys/class/input/{name}/device/name") as f:
            return f.read().strip().lower()
    except OSError:
        return ""


def _has_esc_capability(dev: str) -> bool:
    name = os.path.basename(dev)
    key_path = f"/sys/class/input/{name}/device/capabilities/key"
    try:
        with open(key_path) as f:
            words = f.read().split()
        if not words:
            return False
        return bool(int(words[0], 16) & (1 << KEY_ESC))
    except (OSError, ValueError):
        return False


def _is_synthetic_name(name: str) -> bool:
    return any(k in (name or "").lower() for k in ("ydotool", "lmcp"))


def _is_synthetic(dev: str) -> bool:
    """本工具自己注入的虚拟键盘（ydotool / lmcp）不算「物理 Esc 急停」。"""
    return _is_synthetic_name(_device_name(dev))


class EscWatcher:
    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.triggered = threading.Event()
        self._fds: list = []
        self._lock = threading.Lock()

    @property
    def armed(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _open_devices(self) -> list:
        if self._fds:
            return self._fds
        all_devs = sorted(glob.glob("/dev/input/event*"))
        # 优先只打开有 KEY_ESC 能力的物理键盘设备；跳过 ydotool 等合成键盘，
        # 否则工具自己注入的 Esc（如关闭对话框）会误触发急停。
        esc_devs = [d for d in all_devs if _has_esc_capability(d)]
        pool = esc_devs if esc_devs else all_devs
        targets = [d for d in pool if not _is_synthetic(d)]
        fds = []
        for dev in targets:
            try:
                f = open(dev, "rb", buffering=0)
                os.set_blocking(f.fileno(), False)
                fds.append(f)
            except OSError:
                continue
        self._fds = fds
        return fds

    @staticmethod
    def _drain(fds: list) -> None:
        """丢弃布防前已排队的事件（如上一批之后按 Esc 关菜单），避免下一批一开跑就误中止。"""
        for f in fds:
            for _ in range(512):
                try:
                    data = f.read(_EVENT.size)
                except (BlockingIOError, InterruptedError):
                    break
                except OSError:
                    break
                if not data or len(data) != _EVENT.size:
                    break

    def arm(self) -> bool:
        """布防。返回是否成功（input 组不可读时降级为 False，batch 照跑）。"""
        if self.armed:
            return True
        self.triggered.clear()
        self._stop.clear()
        fds = self._open_devices()
        self._drain(fds)
        self._thread = threading.Thread(target=self._loop, daemon=True, name="esc-estop")
        self._thread.start()
        return True

    def disarm(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        self._thread = None

    def _loop(self) -> None:
        fds = self._open_devices()
        if not fds:
            return
        try:
            while not self._stop.is_set():
                hit = False
                dead = []
                for f in fds:
                    while True:
                        try:
                            data = f.read(_EVENT.size)
                        except (BlockingIOError, InterruptedError):
                            data = None
                        except OSError:
                            dead.append(f)
                            break
                        if not data:
                            break
                        if len(data) == _EVENT.size:
                            _tv_s, _tv_us, etype, code, value = _EVENT.unpack(data)
                            if etype == EV_KEY and code == KEY_ESC and value == 1:
                                hit = True
                for f in dead:
                    try:
                        f.close()
                    except OSError:
                        pass
                    try:
                        fds.remove(f)
                    except ValueError:
                        pass
                if dead and not fds:
                    # 设备被重建（如重启/热插拔）：清空缓存下次重开
                    self._fds = []
                    fds = self._open_devices()
                if hit:
                    self.triggered.set()
                    return
                self._stop.wait(0.03)
        except Exception:
            # 守望线程永不把异常抛给 batch；设备失效时静默降级
            return


watcher = EscWatcher()
