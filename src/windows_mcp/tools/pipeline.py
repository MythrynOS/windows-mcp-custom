"""Single-use readiness checks. Only the foreground Batch may dispatch input."""
import secrets
import time
from dataclasses import dataclass, replace

import win32gui
import win32process

from windows_mcp.desktop import independent_pointer as pointer
from windows_mcp.desktop.control_context import current_token
from windows_mcp.desktop.window_access import input_warning
from windows_mcp.desktop.window_scope import owned_by
from windows_mcp.infrastructure import thread_affinity

enabled = False
TTL = 20.0


async def describe(mcp):
    for tool in await mcp.list_tools():
        if tool.name == "Batch":
            tool.description = (
                'Repair wrong results before finishing. INCOMPLETE means unresolved, even after release. '
                'Use review.recheck for failed labels. In Explorer with no edit active use key ctrl+l,esc then verify_path(path). read_cells accepts 64 addresses, trim_display=true ignores outer padding for expected only. '
                'Known owned dialog: one Batch ["key ctrl+o","dialog Open | Edit Name",'
                '{"op":"fill","text":"Name","value":"report.txt"},"key enter",'
                '{"op":"await_window","name":"report.txt"}]. Use exact observed titles and controls. '
                'No repeated opens. Stop before unfamiliar prompts. '
                'Prefer short steps=["key ctrl+tab","see Button Apply"]. '
                'For a known dialog use ["go Button Export",{"op":"await_window","name":"exact title",'
                '"check":{"role":"Button","text":"Cancel"}}]. Never repeat uncertain input. '
                'fill only checks the field. For submission follow with Enter and await_window '
                'on the destination, then verify the result. Never confirm unexpected prompts. '
                'After opening a document, append {"op":"await_window","name":"unique filename"} '
                'as final step (foreground only, no launch). With exact destination title add '
                'check={"role":"TabItem","text":"Home","selected":true} inside await_window to verify '
                'a known control in the same call. Check remaining content before claiming success. '
            ) + tool.description
            tool.description += (
                ' Multi-step tasks: first Batch review={"items":["layout","path","reopen"],"seconds":600}, '
                'then review={"checked":["layout"]} only after observed proof. Add path and path_item to the initial review to require Explorer proof of a local file. Budgets are reminders. '
                'Mix short keys with wait and graphic. For a focused selected image use place directly without a token. graphic place: fit=true, avoid=[[left,top,right,bottom]] chooses nearest clear position. '
                'Inspect with avoid to recheck clear. Never guess rectangles. '
                ' Short Batch accepts click_idx(index,rev), pick_item and strings with JSON. Bind a unique foreground window, exact for tickets/dialogs: '
                '["key ctrl+tab","see Button Apply","go Button Apply"]. key alt+f,a = ordered chords. '
                'Plan 2-5 steps around transitions, up to 8 stable actions. Check outcomes. '
                'For two necessary calls only, end with "next Button Apply" or '
                '{"op":"prefetch","window":"exact owned dialog","role":"Button","text":"Apply"}. '
                'PENDING is read-only, not success. Bind next Batch to target title and start with '
                '"resume TICKET" (20s). Pipeline supports shortcut/activate/fill/verify only, '
                'no screenshots, recipes or step.window except prefetch. Never replay uncertain actions.'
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
    dialog: str = ""
    parent: int = 0

    def guard(self, owner):
        owner.checkpoint(self.generation)
        if (self.parent and not owned_by(self.parent, self.hwnd)):
            raise pointer.PointerStop("owner changed")
        if (owner.interaction_epoch != self.epoch or pointer.foreground() != self.hwnd
                or win32process.GetWindowThreadProcessId(self.hwnd)[1] != self.pid
                or win32gui.GetWindowText(self.hwnd) != self.title
                or not win32gui.IsWindowEnabled(self.hwnd) or input_warning(self.hwnd)):
            raise pointer.PointerStop("target changed")
        pointer._check_selection(owner)

    def resolve(self, owner, timeout):
        if not self.dialog:
            return self
        end = time.monotonic() + timeout
        while True:
            owner.checkpoint(self.generation)
            pointer._check_selection(owner)
            if (owner.interaction_epoch != self.epoch or input_warning(self.hwnd)
                    or win32process.GetWindowThreadProcessId(self.hwnd)[1] != self.pid
                    or win32gui.GetWindowText(self.hwnd) != self.title):
                raise pointer.PointerStop("source changed")
            fg = pointer.foreground()
            if fg and fg != self.hwnd:
                if win32process.GetWindowThreadProcessId(fg)[1] != self.pid:
                    raise pointer.PointerStop("foreign foreground")
                # Modal creation can precede enablement, caption and owner chain.
                # Observe HWND metadata only until identity is proven.
                if owned_by(self.hwnd, fg):
                    title = win32gui.GetWindowText(fg)
                    if title == self.dialog:
                        return replace(self, hwnd=fg, title=self.dialog, parent=self.hwnd, dialog="")
                    if title:
                        raise pointer.PointerStop("unexpected dialog")
                elif win32gui.IsWindowEnabled(fg) and win32gui.IsWindowVisible(fg):
                    raise pointer.PointerStop("unowned dialog")
            if time.monotonic() >= end:
                raise pointer.PointerStop("dialog not ready")
            time.sleep(.025)

    def observe(self, owner, timeout):
        """Return plain immutable identity only. Never pass COM objects between calls."""
        if self.dialog:
            deadline = time.monotonic() + timeout
            child = self.resolve(owner, timeout)
            return child.hwnd, child.observe(owner, max(0, deadline - time.monotonic()))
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
                if (i != len(steps)-1 or set(step) - {"op","role","text","window"}
                        or not {"role","text"}.issubset(step)
                        or ("window" in step and (not isinstance(step["window"], str)
                            or not step["window"].strip() or step["window"] == window))
                        or step["role"] not in ("Button","TabItem","Edit","ListItem","RadioButton","Text","CheckBox")
                        or not isinstance(step["text"], str) or not step["text"].strip()):
                    return "[PIPELINE_INVALID] 最后一步需要 prefetch(role,text)。"
            elif i or set(step) != {"op","ticket"} or not isinstance(step["ticket"], str):
                return "[PIPELINE_INVALID] 第一步需要 resume(ticket)。"
        if any(s["op"] not in ("prefetch","resume","activate","fill","verify","shortcut")
               or ("window" in s and s["op"] != "prefetch") for s in steps):
            return "[PIPELINE_INVALID] 仅支持 shortcut、activate、fill、verify 和首尾标记，本批未执行。"
        if steps[0]["op"] == "resume":
            if self.pending and not self.pending[2].dialog and self.pending[2].hwnd != pinned:
                self.pending = None
                return "[PIPELINE_CANCELLED] 前台变化，未执行。"
            return self.join(owner, window, steps[0]["ticket"], pinned)
        return None

    def start(self, owner, title, step, hwnd):
        target = Target(title, hwnd, win32process.GetWindowThreadProcessId(hwnd)[1],
                        current_token.get(), owner.interaction_epoch, step["role"], step["text"], step.get("window", ""))
        if not target.dialog:
            target.guard(owner)
        else:
            owner.checkpoint(target.generation)
            pointer._check_selection(owner)
        ticket = secrets.token_hex(8)
        job = thread_affinity.queue_observation(target.observe, owner, 2.0)
        self.pending = ticket, time.monotonic(), target, job
        return ticket

    def join(self, owner, title, ticket, pinned=None):
        if not self.pending or self.pending[0] != ticket:
            return "[PIPELINE_STALE] 无效或过期的凭据，未执行。"
        _, started, target, job = self.pending
        self.pending = None
        if title != (target.dialog or target.title) or current_token.get() != target.generation:
            return "[PIPELINE_CANCELLED] 窗口或控制会话变化，未执行。"
        try:
            # Queued after the first call, before this one. Never block the UIA thread.
            if time.monotonic() - started <= TTL and job.done():
                result = job.result()
                if target.dialog and result[0] != pinned:
                    return "[PIPELINE_CANCELLED] 对话框已变化，未执行。"
                if result == target.observe(owner, 0) and time.monotonic() - started <= TTL:
                    return None
        except pointer.PointerStop as exc:
            reason = str(exc)
            if reason not in {"unowned dialog", "foreign foreground", "unexpected dialog", "source changed", "owner changed", "target changed",
                              "dialog not ready", "unverified target"}:
                reason = "control unavailable"
        except Exception as exc:
            reason = type(exc).__name__
        else:
            reason = "expired" if time.monotonic() - started > TTL else (
                "identity changed" if job.done() else "pending")
        return f"[PIPELINE_RECHECK] {reason}，本批未执行。请重新观察，不要重放前一批。"
