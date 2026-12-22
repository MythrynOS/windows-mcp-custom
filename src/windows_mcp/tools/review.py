"""Optional client-reported checklist. Never marks visual requirements passed itself."""
import time
from threading import Lock


class Review:
    def __init__(self):
        self.lock = Lock()
        self.active = False
        self.blocked = set()
        self.needs_recheck = False
        self.cut = None
        self.last_failure = None
        self.path = None
        self.path_item = None
        self.path_seen = False

    def location(self, observed, ok, failed=False):
        with self.lock:
            if self.active and self.path and (observed or not ok):
                self.path_seen = observed == self.path and ok
                if failed:
                    self.items = tuple(s for s in self.original if s in self.items or s == self.path_item)
                    self.repair = tuple(s for s in self.original if s in self.repair or s == self.path_item)

    def advice(self, op, reason):
        """Keep only a failure category, never field contents or screen text."""
        if not reason:
            self.last_failure = None
            return ""
        tag = reason.split("]", 1)[0]
        if tag in ("[FIELD_READONLY", "[DISPLAY_MISMATCH", "[NO_SPACE", "[OBJECT_UNAVAILABLE"):
            with self.lock:
                if self.active:
                    self.blocked.add(tag + "]")
                    self.needs_recheck = True
        fixes = {
            "[GRID_UNAVAILABLE": "先读当前表和选区。表名不符先切换并读回，图形选中先 inspect，勿盲写。",
            "[DISPLAY_MISMATCH": "比较实际值和目标；精度问题改显示格式，保留公式，再用 expected 读回。",
            "[CLIPBOARD_PENDING": "保留剪切对象，改用具名 fill 定位，确认目标后 Ctrl+V。",
            "[PATH_UNVERIFIED": "核对普通目录。无编辑时先 key ctrl+l,esc 刷新地址再 verify_path。仍不符查最近文件的位置，仅修本次新建文件，勿覆盖。",
            "[OBJECT_UNAVAILABLE": "查实际选区和遮挡，改用选择窗格或布局属性，勿重复插入。",
            "[RECHECK_TARGET": "核对焦点和选区，已知弹窗用 dialog 或 await_window，勿重放前序。",
            "[FOCUS_CHANGED": "先核对当前弹窗与焦点，用完整标题和具名控件继续剩余步骤。",
        }
        if tag in fixes:
            prefix = "[CHANGE_METHOD]" if self.last_failure == (op, tag) else "[REPAIR]"
            self.last_failure = (op, tag)
            return prefix + " " + fixes[tag]
        if tag not in ("[STALE_INDEX", "[ITEM_UNRESOLVED", "[NO_SPACE"):
            self.last_failure = None
            return ""
        same = self.last_failure == (op, tag)
        self.last_failure = (op, tag)
        if not same:
            return ""
        return "[CHANGE_METHOD] 同类操作连续受阻，换用已核实的具名控件、属性或快捷键，先复查结果，勿重放。"

    def update(self, request, *, defer=False):
        pending = ()
        with self.lock:
            if request is not None:
                if not isinstance(request, dict) or not request:
                    raise ValueError("review requires a checklist or checked items")
                if "items" in request:
                    items = request["items"]
                    seconds, limit = request.get("seconds"), request.get("batches")
                    if (set(request) - {"items", "seconds", "batches", "path", "path_item"}
                            or not isinstance(items, list) or not 1 <= len(items) <= 16
                            or any(not isinstance(s, str) or not s.isprintable()
                                   or not s.strip() or len(s) > 24 for s in items)
                            or len(set(items)) != len(items)
                            or any(n is not None and (type(n) is not int or not 1 <= n <= 86400)
                                   for n in (seconds, limit))):
                        raise ValueError("review: unique short public labels and positive budgets")
                    if "path" in request or "path_item" in request:
                        from windows_mcp.tools.location import split_path
                        split_path(request.get("path"))
                        if request.get("path_item") not in items:
                            raise ValueError("review.path_item must be an item in review.items")
                    self.path = request.get("path")
                    self.path_item = request.get("path_item")
                    self.path_seen = False
                    self.active = True
                    self.items = self.original = tuple(items)
                    self.repair = ()
                    self.blocked.clear()
                    self.needs_recheck = False
                    self.start = time.monotonic()
                    self.seconds, self.limit = seconds, limit
                    self.count = 0
                elif "recheck" in request:
                    labels = request["recheck"]
                    if (set(request) != {"recheck"} or not self.active or not isinstance(labels, list)
                            or not labels or any(s not in self.original for s in labels)):
                        raise ValueError("review.recheck requires existing labels")
                    self.needs_recheck = False
                    self.repair = tuple(s for s in self.original if s in self.repair or s in labels)
                    self.items = tuple(s for s in self.original if s in self.items or s in labels)
                    if self.path_item in labels:
                        self.path_seen = False
                else:
                    checked = request.get("checked")
                    if (not self.active or set(request) != {"checked"}
                            or not isinstance(checked, list) or not checked
                            or any(s not in self.items for s in checked)):
                        raise ValueError("review.checked requires existing pending labels")
                    if self.path_item in checked and not self.path_seen:
                        raise ValueError("[PATH_UNVERIFIED] 先在资源管理器用 verify_path 核对目标路径，本批未执行。")
                    pending = tuple(checked)
                    if not defer:
                        self.items = tuple(s for s in self.items if s not in checked)
            if self.active:
                self.count += 1
            return pending

    def confirm(self, pending):
        with self.lock:
            if self.active:
                pending = [s for s in pending if s != self.path_item or self.path_seen]
                if not self.needs_recheck and self.repair and set(self.repair).issubset(pending):
                    self.blocked.clear()
                self.items = tuple(s for s in self.items if s not in pending)
                self.repair = tuple(s for s in self.repair if s not in pending)

    def finish(self, *, releasing=False):
        """Releasing the input lease must never certify or discard unfinished work."""
        with self.lock:
            if not self.active or not (self.items or self.blocked):
                return ""
            over = ((self.seconds and time.monotonic() - self.start >= self.seconds)
                    or (self.limit and self.count >= self.limit))
            if over:
                return "[INCOMPLETE] 预算已到，按用户限制停止并逐项报告缺口。"
            if releasing:
                return ("[INCOMPLETE] 交还控制不等于验收，仍缺 " + ("/".join(self.items) or "受阻项复验")
                        + "。若用户未叫停且在授权与预算内，先查看已有证据，"
                        "纠正未达标项并复验。受阻请换安全方法，勿重放不确定的写入。")
            return ""

    def note(self, release=False):
        with self.lock:
            if not self.active:
                return ""
            elapsed = int(time.monotonic() - self.start)
            info = f"[REVIEW] {elapsed}s Batch={self.count}"
            if self.seconds:
                info += f" 余约{max(0, self.seconds-elapsed)}s"
            if self.limit:
                info += f" 余{max(0, self.limit-self.count)}批"
            if self.path and self.path_item in self.items and not self.path_seen:
                info += " 需 verify_path"
            if self.blocked:
                info += " [REPAIR] " + " ".join(sorted(self.blocked)) + " 之前受阻，先 review.recheck 对应项，改用其他入口并复验后 checked。"
            if self.repair:
                info += " [REPAIR] 优先修正并复验 " + "/".join(self.repair)
            if release:
                self.active = False
            return info + (" 待核:" + "/".join(self.items) if self.items else "" if self.blocked else " 已按模型回报核对")
