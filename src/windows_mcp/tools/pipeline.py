"""Single-use readiness checks. Only the foreground Batch may dispatch input."""
import secrets
import time
from dataclasses import dataclass

import win32gui
import win32process

from windows_mcp.desktop import independent_pointer as pointer
from windows_mcp.desktop.control_context import current_token
from windows_mcp.desktop.window_access import input_warning
from windows_mcp.infrastructure import thread_affinity

enabled = False
TTL = 20.0


async def describe(mcp):
    for tool in await mcp.list_tools():
        if tool.name == "Batch":
            tool.description += (
                ' Experimental cooperative mode: prefer one Batch for known actions. '
                'If splitting is necessary, prefer verify first in the next Batch for simple readiness. '
                'Use prefetch only for an extra identity check across calls in one exact foreground window. '
                'end with {"op":"prefetch","role":"Button","text":"exact label"} '
                'to overlap a read-only readiness check with planning. PENDING is not success. '
                'Start the next Batch with {"op":"resume","ticket":"returned ticket"} '
                'within 20s. Only activate/fill/verify, no step.window, recipes or screenshots. '
                'If invalidated, observe again. Never replay input.'
            )


@dataclass(frozen=True)
class Target:
    title: str
    hwnd: int
    pid: int
    generation: int
    epoch: int
    role: str
    name: str

    def guard(self, owner):
        owner.checkpoint(self.generation)
        if (owner.interaction_epoch != self.epoch or pointer.foreground() != self.hwnd
                or win32process.GetWindowThreadProcessId(self.hwnd)[1] != self.pid
                or win32gui.GetWindowText(self.hwnd) != self.title
                or not win32gui.IsWindowEnabled(self.hwnd) or input_warning(self.hwnd)):
            raise pointer.PointerStop("target changed")
        pointer._check_selection(owner)

    def observe(self, owner, timeout):
        """Return plain immutable identity only. Never pass COM objects between calls."""
        self.guard(owner)

        def wait(seconds):
            deadline = time.monotonic() + seconds
            while True:
                self.guard(owner)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(remaining, .04))

        _, _, node = pointer._local_target(owner, self.hwnd, self.role, self.name, wait, timeout)
        rid = node.GetRuntimeId()
        box = pointer._box(node)
        if not rid or box[2] <= box[0] or box[3] <= box[1]:
            raise pointer.PointerStop("unverified target")
        self.guard(owner)
        return tuple(rid), box


class Pipeline:
    """Accessed exclusively on the same serialized UIA lane as Batch."""
    def __init__(self):
        self.pending = None

    def check(self, owner, window, steps, restricted, pinned=None):
        markers = [(i, s) for i, s in enumerate(steps) if s["op"] in ("prefetch", "resume")]
        if not enabled:
            return "[PIPELINE_DISABLED]" if markers else None
        if self.pending and (time.monotonic() - self.pending[1] > TTL
                             or self.pending[2].generation != current_token.get()):
            self.pending = None
        if self.pending and steps[0]["op"] != "resume":
            # Do not turn an invalidated check into implicit permission to continue.
            self.pending = None
            return "[PIPELINE_INVALIDATED] 未带 resume，旧任务已失效，本批未执行。"
        if not markers:
            return None
        if (restricted or not window or not pointer._cooperating(owner)
                or not thread_affinity.is_uia_thread() or current_token.get() is None):
            return "[PIPELINE_UNAVAILABLE] 需要独立 stdio 协作模式和完整窗口标题。"
        for i, step in markers:
            if step["op"] == "prefetch":
                if (i != len(steps)-1 or set(step) != {"op","role","text"}
                        or step["role"] not in ("Button","TabItem","Edit","ListItem","RadioButton","Text","CheckBox")
                        or not isinstance(step["text"], str) or not step["text"].strip()):
                    return "[PIPELINE_INVALID] 最后一步需要 prefetch(role,text)。"
            elif i or set(step) != {"op","ticket"} or not isinstance(step["ticket"], str):
                return "[PIPELINE_INVALID] 第一步需要 resume(ticket)。"
        if any(s["op"] not in ("prefetch","resume","activate","fill","verify") or "window" in s
               for s in steps):
            return "[PIPELINE_INVALID] 仅支持同一窗口中的具名操作。"
        if steps[0]["op"] == "resume":
            if self.pending and self.pending[2].hwnd != pinned:
                self.pending = None
                return "[PIPELINE_CANCELLED] 前台变化，未执行。"
            return self.join(owner, window, steps[0]["ticket"])
        return None

    def start(self, owner, title, step, hwnd):
        target = Target(title, hwnd, win32process.GetWindowThreadProcessId(hwnd)[1],
                        current_token.get(), owner.interaction_epoch, step["role"], step["text"])
        target.guard(owner)
        ticket = secrets.token_hex(8)
        job = thread_affinity.queue_observation(target.observe, owner, 2.0)
        self.pending = ticket, time.monotonic(), target, job
        return ticket

    def join(self, owner, title, ticket):
        if not self.pending or self.pending[0] != ticket:
            return "[PIPELINE_STALE] 无效或过期的凭据，未执行。"
        _, started, target, job = self.pending
        self.pending = None
        if title != target.title or current_token.get() != target.generation:
            return "[PIPELINE_CANCELLED] 窗口或控制会话变化，未执行。"
        try:
            # Queued after the first call, before this one. Never block the UIA thread.
            if (time.monotonic()-started <= TTL and job.done()
                    and job.result() == target.observe(owner, 0)):
                return None
        except Exception:
            pass
        return "[PIPELINE_RECHECK] 当前控件未通过复核，本批未执行。请重新观察，不要重放前一批。"
