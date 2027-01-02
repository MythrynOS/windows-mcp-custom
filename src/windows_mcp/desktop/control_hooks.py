"""Fast physical-input hook callbacks; never wait for UI or MCP work."""

import ctypes
import time
from typing import Any

from windows_mcp.desktop import activity
from windows_mcp.desktop.control_win32 import (
    _CHORD,
    _KeyHookData,
    _MouseHookData,
    _key,
    _mouse_button,
    _read_raw_mouse,
    _user32,
)

# The Japanese keyboard's NLS mode keys, from Microsoft's 106-key layout (kbd106.c):
# Hankaku/Zenkaku (0x29), Eisu (0x3A) and Katakana/Hiragana (0x70). They send
# VK_DBE_* codes (0xF0-0xF6: ALPHANUMERIC, KATAKANA, HIRAGANA, SBCSCHAR, DBCSCHAR,
# ROMAN, NOROMAN) that stand for the input mode now active, not for a key held
# down: Windows keeps their async state "down" while the mode lasts, so stale-key
# recovery could never clear them and control stayed blocked (#474, #668).
_NLS_MODE_SCANCODES = frozenset({0x29, 0x3A, 0x70})
_DBE_MODE_VKS = range(0xF0, 0xF7)
# The Korean keyboard's Hangul/English key (VK_HANGUL, 0x15) and Hanja key (VK_HANJA,
# 0x19) send a down on every press and never an up, whichever IME is active, so their
# async state also stays "down" from the first press on, in either input mode. The down
# stayed in the held set and stale-key recovery could never clear it, blocking control the
# same way. They are matched on the VK alone: a layout that maps right Alt or right Ctrl to
# them does send ups, and these VKs are neither modifiers nor part of the takeover chord.
_KOREAN_IME_VKS = frozenset({0x15, 0x19})


def _yield_to_human(owner: Any) -> None:
    # No blocking, dialogs or injected input on the low-level hook thread.
    if not owner._fast_takeover and (owner._suppress or owner._state == "ai"):
        if getattr(owner, "cooperative", False):
            owner.esc_paused = True
            owner.esc_paused_at = time.monotonic()
            owner.cancel_epoch += 1
            owner.after_cancel_input = False
        activity.physical_escape()
        owner._fast_takeover = True
        owner._suppress = False
        owner.input_ledger.block_new()
        owner._queue(("hotkey",))


def physical_mouse(owner: Any, code: int, wparam: int, lparam: int) -> int:
    """Handle a physical mouse hook callback without waiting on other threads."""
    if code < 0:
        return _user32.CallNextHookEx(owner._mouse_hook, code, wparam, lparam)
    valid = False
    button = None
    try:
        data = ctypes.cast(lparam, ctypes.POINTER(_MouseHookData)).contents
        point = (int(data.pt.x), int(data.pt.y))
        if data.flags & 1:  # LL mouse injection flags.
            # Keep the cursor baseline on the AI's own pointer so the stationary
            # repeats that follow an AI move are not read as user movement.
            owner._last_point = point
            return _user32.CallNextHookEx(owner._mouse_hook, code, wparam, lparam)
        valid = True
        button = _mouse_button(wparam, data.mouseData)
        # Cooperative clicks still need delivery tracking for safe AI button-up
        # cleanup. They never alter the user-idle clock or revoke a control lease.
        cooperative = getattr(owner, "cooperative", False)
        if cooperative and ((button and button[1]) or wparam in (0x020A, 0x020E)):
            if owner._state == "ai":
                owner.interaction_epoch += 1
        if (cooperative and button and button[1] and getattr(owner, "esc_paused", False)
                and not owner._fast_takeover and not owner._active_calls and 0x1B not in owner._pressed):
            owner.after_cancel_input = True
        active = not cooperative and (button is not None or point != owner._last_point)
        owner._last_point = point
        if active:
            owner._last_physical_event = time.monotonic()
        if button:
            if button[1]:
                owner._mouse_down.add(button[0])
            else:
                owner._mouse_down.discard(button[0])
        if active:
            owner._queue(("point", data.pt.x, data.pt.y, int(wparam)))
        if not getattr(owner, "cooperative", False) and owner._suppress and not owner._emergency:
            if time.monotonic() <= owner._deadline:
                return 1
            owner._fail_open()
    except Exception:
        owner._fail_open()
    result = _user32.CallNextHookEx(owner._mouse_hook, code, wparam, lparam)
    if valid and button:
        if button[1]:
            if not result:  # A downstream hook can still swallow this down.
                owner._delivered_mouse.add(button[0])
        else:
            owner._delivered_mouse.discard(button[0])
    return result


def physical_key(owner: Any, code: int, wparam: int, lparam: int) -> int:
    """Track each physical key independently and honor the takeover chord."""
    if code < 0:
        return _user32.CallNextHookEx(owner._key_hook, code, wparam, lparam)
    vk = None
    down = False
    mode_switch = False
    try:
        data = ctypes.cast(lparam, ctypes.POINTER(_KeyHookData)).contents
        if data.flags & 0x12:  # LLKHF_INJECTED or LLKHF_LOWER_IL_INJECTED.
            return _user32.CallNextHookEx(owner._key_hook, code, wparam, lparam)
        vk = int(data.vkCode)
        cooperative = getattr(owner, "cooperative", False)
        interrupt = not cooperative or vk == 0x1B
        if interrupt:
            owner._last_physical_event = time.monotonic()
        down = wparam in (0x100, 0x104)
        # Japanese NLS mode keys report the active input mode and the Korean Hangul/Hanja
        # keys never send an up: neither is a physical hold. Keep activity and suppression
        # handling, but do not record these as held/delivered keys.
        mode_switch = vk in _KOREAN_IME_VKS or (
            vk in _DBE_MODE_VKS and data.scanCode in _NLS_MODE_SCANCODES and not data.flags & 0x01
        )
        was_down = vk in owner._pressed
        if not mode_switch:
            if down:
                owner._pressed.add(vk)
            else:
                owner._pressed.discard(vk)
        if cooperative and down and not was_down and vk != 0x1B and owner._state == "ai":
            owner.interaction_epoch += 1
        # Never resume a cancelled task. Record a subsequent physical submit,
        # without recording any text or using it to authorize an old call.
        if (cooperative and down and not was_down and vk == 0x0D
                and getattr(owner, "esc_paused", False) and 0x1B not in owner._pressed
                and not owner._fast_takeover and not owner._active_calls):
            owner.after_cancel_input = True
        if cooperative and vk == 0x1B and down and not was_down:
            _yield_to_human(owner)
        if vk in owner._quarantine:
            if not down:
                owner._quarantine.discard(vk)
                owner._queue(("key",))  # Idle starts after the last chord key is released.
            return 1
        if (
            not cooperative
            and down
            and vk == 0x08
            and not was_down
            and not owner._fast_takeover
            and owner._suppress
            and _CHORD.issubset({_key(held) for held in owner._pressed})
        ):
            owner._quarantine.update(held for held in owner._pressed if _key(held) in _CHORD)
            owner._fast_takeover = True
            owner._suppress = False  # Release first, then tell the coordinator.
            owner.input_ledger.block_new()
            owner._queue(("hotkey",))
            return 1
        if interrupt:
            owner._queue(("key",))
        if not cooperative and owner._suppress and not owner._emergency:
            if time.monotonic() <= owner._deadline:
                return 1
            owner._fail_open()
    except Exception:
        owner._fail_open()
    result = _user32.CallNextHookEx(owner._key_hook, code, wparam, lparam)
    if vk is not None and not mode_switch:
        if down:
            if not result:  # Forwarding alone is not proof of delivery.
                owner._delivered_keys.add(vk)
        else:
            owner._delivered_keys.discard(vk)
    return result


def raw_input(owner: Any, lparam: int) -> None:
    """Queue relative mouse data from a device, independent of injected input."""
    if getattr(owner, "cooperative", False):
        return
    raw = _read_raw_mouse(lparam)
    if raw is None:
        return  # Null devices can be touchpads; do not infer source.
    if not raw[1] and not raw[2]:
        return  # A zero-delta report is device chatter, not user activity.
    owner._last_physical_event = time.monotonic()
    # Preserve arrival time: queue latency must not join separate gestures.
    owner._queue(("raw", *raw, owner._last_physical_event))
