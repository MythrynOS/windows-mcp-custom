"""Application identities for bare app selectors. Never infer an app from a chat title."""

import psutil
import win32gui
import win32process

# Window classes describe main document windows, deliberately excluding dialogs.
_APPS = {
    "excel": ("excel.exe", "xlmain"),
    "word": ("winword.exe", "opusapp"),
    "powerpoint": ("powerpnt.exe", "pptframeclass"),
    "notepad": ("notepad.exe", "notepad"),
    "explorer": ("explorer.exe", "cabinetwclass"),
}
_ALIASES = {"记事本": "notepad", "文件资源管理器": "explorer", "file explorer": "explorer",
            "winword": "word", "powerpnt": "powerpoint"}


def application(name):
    key = name.strip().casefold().removesuffix(".exe").removeprefix("microsoft ")
    return _APPS.get(_ALIASES.get(key, key))


def matches_application(hwnd, identity):
    """Check class first, then the process. Inaccessible identities never match."""
    try:
        if win32gui.GetClassName(hwnd).casefold() != identity[1]:
            return False
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        return bool(pid and psutil.Process(pid).name().casefold() == identity[0])
    except (psutil.Error, OSError, win32gui.error):
        return False
