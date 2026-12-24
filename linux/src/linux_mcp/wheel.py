"""滚轮注入：ydotool click 只支持按键 bit mask，没有滚轮——
直接用 /dev/uinput 建常驻 REL_WHEEL 设备（input 组可写）。

结构陷阱（实测踩过）：uinput_user_dev = name[80] + input_id(8) +
ff_effects_max(2) + 对齐填充(2) + abs 数组 1024 = **1116 字节**，写错长度 EINVAL。
"""

import atexit
import fcntl
import os
import struct
import time

UI_SET_EVBIT = 0x40045564
UI_SET_RELBIT = 0x40045565
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
EV_SYN, EV_REL = 0, 2
REL_WHEEL, REL_HWHEEL = 8, 6

_fd: int | None = None


def _ensure() -> int:
    global _fd
    if _fd is not None:
        return _fd
    fd = os.open("/dev/uinput", os.O_WRONLY)
    try:
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_REL)
        fcntl.ioctl(fd, UI_SET_RELBIT, REL_WHEEL)
        fcntl.ioctl(fd, UI_SET_RELBIT, REL_HWHEEL)
        uud = (b"lmcp-wheel\x00".ljust(80, b"\x00")
               + struct.pack("<4H", 6, 1, 1, 1)   # bustype/vendor/product/version
               + struct.pack("<H", 0)              # ff_effects_max
               + b"\x00" * 2                       # 对齐填充
               + b"\x00" * 1024)                   # abs max/min/fuzz/flat
        assert len(uud) == 1116, len(uud)
        os.write(fd, uud)
        fcntl.ioctl(fd, UI_DEV_CREATE)
        _fd = fd
        atexit.register(_destroy)
        return fd
    except Exception:
        os.close(fd)
        raise


def _destroy() -> None:
    global _fd
    if _fd is not None:
        try:
            fcntl.ioctl(_fd, UI_DEV_DESTROY)
            os.close(_fd)
        except OSError:
            pass
        _fd = None


def _ev(fd: int, t: int, c: int, v: int) -> None:
    os.write(fd, struct.pack("qqhhi", 0, 0, t, c, v))


def scroll(dy: int = 0, dx: int = 0) -> None:
    """dy>0 向下滚，dx>0 向右滚；每次一格（120 常规步长）。"""
    fd = _ensure()
    n = max(abs(dy), abs(dx), 1)
    if dx == 0 and dy == 0:
        return
    for _ in range(n):
        if dy:
            _ev(fd, EV_REL, REL_WHEEL, 1 if dy > 0 else -1)
        if dx:
            _ev(fd, EV_REL, REL_HWHEEL, 1 if dx > 0 else -1)
        _ev(fd, EV_SYN, 0, 0)
        time.sleep(0.03)


def available() -> bool:
    return os.access("/dev/uinput", os.W_OK)
