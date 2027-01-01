"""滚轮兼容层（v1.5.5）。

旧版直接打开 /dev/uinput 创建 lmcp-wheel 设备；该设备默认 group=input 660，
同机其他 input 组用户（Elysia/yizhu/666_Solivane）的合成器也能读到，
属于跨账户输入泄漏通道。v1.5.5 起滚轮改走当前 Wayland 会话的虚拟指针，
不再创建任何全局 uinput 设备；此文件保留 wheel.scroll 旧调用入口。
"""


def scroll(dy: int = 0, dx: int = 0) -> None:
    from . import input as _input
    _input.scroll(dy=dy, dx=dx)


def available() -> bool:
    from . import input as _input
    return _input.socket_ok()
