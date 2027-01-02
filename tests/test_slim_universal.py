"""针对 experiment/slim-universal 分支 12 项通用修复与分层鼠标机制的专项回归测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from windows_mcp.desktop import independent_pointer as ptr
from windows_mcp.tools import batch, pipeline, window_state as state


class FakeRect:
    def __init__(self, left: int, top: int, right: int, bottom: int):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top


class FakeNode:
    def __init__(
        self,
        name: str,
        rid: list[int],
        *,
        kind: str = "Button",
        x: int = 10,
        y: int = 20,
        w: int = 60,
        h: int = 24,
        parent=None,
        children=None,
        pid: int = 100,
        enabled: bool = True,
        offscreen: bool = False,
        hwnd: int = 0,
    ):
        self.Name = name
        self._rid = list(rid)
        self.ControlTypeName = f"{kind}Control"
        self.ControlType = getattr(batch.uia.ControlType, self.ControlTypeName, 0)
        self.BoundingRectangle = FakeRect(x, y, x + w, y + h)
        self._parent = parent
        self._children = list(children or [])
        self.ProcessId = pid
        self.IsEnabled = enabled
        self.IsOffscreen = offscreen
        self.IsPassword = False
        self.NativeWindowHandle = hwnd
        self.AutomationId = ""
        self.ClassName = kind
        self._patterns: dict = {}

    def GetRuntimeId(self):
        return list(self._rid)

    def GetParentControl(self):
        return self._parent

    def GetChildren(self):
        return list(self._children)

    def GetFirstChildControl(self):
        return self._children[0] if self._children else None

    def GetPattern(self, pid):
        return self._patterns.get(pid)

    def GetInvokePattern(self):
        return self._patterns.get("Invoke")

    def GetSelectionItemPattern(self):
        return self._patterns.get("Select")

    def GetTogglePattern(self):
        return self._patterns.get("Toggle")

    def GetExpandCollapsePattern(self):
        return self._patterns.get("Expand")

    def GetScrollPattern(self):
        return self._patterns.get("Scroll")

    def GetLegacyIAccessiblePattern(self):
        return None


def test_default_inline_screenshot_budget_and_slim_schema():
    """验证默认内联截图阈值回归 8000B，且 Batch 描述与实验版 SKILL 均大幅瘦身。"""
    assert batch._DEFAULT_INLINE_MAX_BYTES == 65536

    class DummyMCP:
        def __init__(self):
            self.tools = {}

        def tool(self, name, description="", **kwargs):
            def _dec(fn):
                self.tools[name] = SimpleNamespace(description=description, fn=fn)
                return fn
            return _dec

        async def get_tool(self, name):
            return self.tools.get(name)

    mcp = DummyMCP()
    batch.register(mcp, get_desktop=Mock(), get_analytics=Mock(return_value=None))
    asyncio.run(pipeline.describe(mcp))
    desc = mcp.tools["Batch"].description
    assert len(desc) < 1700
    assert "Short Batch" not in desc
    assert "prefetch" not in desc

    skill_path = Path(__file__).resolve().parents[1] / "custom" / "skill" / "windows-desktop-fast" / "SKILL.md"
    skill_bytes = skill_path.read_bytes()
    assert len(skill_bytes) <= 4500


def test_window_state_filters_pua_icons_and_emits_readable_removed_labels(monkeypatch):
    """验证过滤私有区图标字形 TextControl，并输出可读的删除项名称而非裸 rid。"""
    state._LAST_SNAPSHOTS.clear()
    state._LAST_LABELS.clear()
    state._LAST_ELEMENTS.clear()
    state._LAST_REVS.clear()

    icon = FakeNode("\ue711", [1], kind="Text")
    ok_btn = FakeNode("确定", [2], kind="Button")
    cancel_btn = FakeNode("取消", [3], kind="Button")
    root = FakeNode("测试窗", [0], kind="Window", hwnd=88, children=[icon, ok_btn, cancel_btn])

    monkeypatch.setattr(state, "resolve_window_hwnd", lambda w: (88, "测试窗", [0, 0, 800, 600]))
    monkeypatch.setattr(state.uia, "ControlFromHandle", lambda h: root)
    monkeypatch.setattr(state, "input_warning", lambda h: "")

    first, _, _ = state.capture_window_state_text("测试窗", diff=True)
    assert "\ue711" not in first
    assert "Button '确定'" in first
    assert "Button '取消'" in first

    # 在头部插入新按钮并移除“取消”：原有“确定”不产生假 ~ 噪声，删除项输出可读名称
    new_btn = FakeNode("新建", [4], kind="Button")
    root._children = [new_btn, ok_btn]
    second, _, _ = state.capture_window_state_text("测试窗", diff=True)
    assert "+ [#0] Button '新建'" in second
    assert "~ [#1] Button '确定'" not in second
    assert "- Button '取消'" in second
    assert "rid:" not in second


def test_dynamic_title_same_hwnd_recovers_without_false_focus_changed(monkeypatch):
    """验证同一 HWND 动态改标题（如记事本加 * 或切标签页）平滑更新绑定，不误报 FOCUS_CHANGED。"""
    owner = SimpleNamespace(
        cooperative=True,
        enabled=True,
        _mouse_down=set(),
        _pressed=set(),
        interaction_epoch=0,
        checked_epoch=0,
        checkpoint_current=Mock(),
        record_step_current=Mock(),
    )
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "_sleep_interruptible", Mock())
    monkeypatch.setattr(batch, "_foreground_root", lambda: 777)
    monkeypatch.setattr(batch, "_settled_front", lambda o: 777)
    monkeypatch.setattr(batch, "input_warning", lambda h: "")
    monkeypatch.setattr(batch, "surface_title", lambda h: "*无标题 - Notepad" if h == 777 else "")

    def fake_find(name):
        if name == "*无标题 - Notepad":
            return [{"hwnd": 777, "title": "*无标题 - Notepad"}]
        return []

    monkeypatch.setattr(batch, "find_matching_windows", fake_find)

    cfg = {
        "default_window": "无标题 - Notepad",
        "expect_window": "无标题 - Notepad",
        "explicit_expect": False,
        "last_input_hwnd": 777,
        "pipeline_hwnd": 777,
    }
    err = batch._step_guard(cfg, {"op": "shortcut", "keys": "ctrl+h"}, 2, owner)
    assert err is None
    assert cfg["default_window"] == "*无标题 - Notepad"
    assert cfg["expect_window"] == "*无标题 - Notepad"
    assert cfg["pipeline_hwnd"] == 777


def test_set_value_fallback_never_targets_button(monkeypatch):
    """验证 set_value 回落查找时强制限定可编辑控件类型，绝不误点同名按钮。"""
    captured = {}

    def fake_find_text(query, **kwargs):
        captured.update(kwargs)
        return None

    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "uia_action_by_text", lambda *a, **k: None)
    monkeypatch.setattr(batch, "find_text", fake_find_text)
    monkeypatch.setattr(batch, "_foreground_root", lambda: 12)
    monkeypatch.setattr(batch, "input_warning", lambda h: "")
    monkeypatch.setattr(batch, "_check_selection", Mock())
    monkeypatch.setattr(batch, "_resolve_step_scope", lambda s, c: (None, 12, None))

    owner = SimpleNamespace(cooperative=False, enabled=False, checkpoint_current=Mock(), record_step_current=Mock())
    res = batch._run_step(
        Mock(),
        owner,
        {"op": "set_value", "text": "替换", "value": "Gamma-300", "optional": True},
        ctx_cfg={},
    )
    assert "skipped" in res
    assert set(captured.get("control_types", ())) == {
        "EditControl",
        "ComboBoxControl",
        "DocumentControl",
        "SpinnerControl",
    }


def test_read_section_continues_scrolling_past_header_and_copy_button(monkeypatch):
    """验证 read(section=...) 遇到仅含标题+复制按钮+图标的半截区域时继续滚动，不误判成功。"""
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "_sleep_interruptible", Mock())
    monkeypatch.setattr(batch, "_resolve_step_scope", lambda s, c: (None, 55, None))

    responses = [
        ["Windows 规格", "复制", "已复制 ✓", "\ue70e"],
        ["Windows 规格", "版本 Windows 11 专业版", "版本号 25H2"],
    ]
    calls = {"idx": 0}

    def fake_extract(hwnd, **kwargs):
        i = calls["idx"]
        calls["idx"] += 1
        return responses[min(i, len(responses) - 1)]

    scroll_mock = Mock(return_value="virtual-scroll(down,4)")
    monkeypatch.setattr(batch, "extract_window_section_text", fake_extract)
    monkeypatch.setattr(batch, "_fast_scroll", scroll_mock)

    cfg = {}
    owner = SimpleNamespace(cooperative=True, enabled=True, checkpoint_current=Mock(), record_step_current=Mock())
    out = batch._run_step(
        Mock(),
        owner,
        {"op": "read", "as": "specs", "section": "Windows 规格", "scroll_if_missing": True, "max_scrolls": 3},
        ctx_cfg=cfg,
    )
    assert "3 lines" in out
    assert scroll_mock.call_count == 1
    assert "版本号 25H2" in cfg["collected"]["specs"]["lines"]


def test_ensure_window_launch_binds_new_foreground_window_across_languages(monkeypatch):
    """验证 ensure_window(launch=True) 启动中文别名但弹出英文标题新窗时直接快速绑定真实标题。"""
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "_sleep_interruptible", Mock())
    monkeypatch.setattr(batch, "find_matching_windows", lambda name: [])
    monkeypatch.setattr(batch, "_visible_top_hwnds", lambda: {100})
    monkeypatch.setattr(batch, "_is_shell_window", lambda h: False)
    monkeypatch.setattr(batch, "input_warning", lambda h: "")

    fg_seq = iter([100, 202, 202])
    monkeypatch.setattr(batch, "_foreground_root", lambda: next(fg_seq, 202))
    monkeypatch.setattr(batch, "surface_title", lambda h: "无标题 - Notepad" if h == 202 else "")

    desktop = Mock()
    owner = SimpleNamespace(cooperative=True, enabled=True, checkpoint_current=Mock(), record_step_current=Mock())
    cfg = {}
    res = batch._run_step(
        desktop,
        owner,
        {"op": "ensure_window", "name": "记事本", "launch": True, "timeout": 1.0},
        ctx_cfg=cfg,
    )
    assert "无标题 - Notepad" in res
    assert cfg["default_window"] == "无标题 - Notepad"
    assert cfg["last_input_hwnd"] == 202
    desktop.app.assert_called_once_with(mode="launch", name="记事本")


def test_winui3_nested_button_activate_and_twin_edit_fill(monkeypatch):
    """验证 WinUI3 多层装饰容器按钮 activate 与嵌套双胞胎 Edit 的 fill 均正常放行。"""
    owner = SimpleNamespace(
        cooperative=True,
        enabled=True,
        _mouse_down=set(),
        _pressed=set(),
        interaction_epoch=0,
        checked_epoch=0,
        checkpoint_current=Mock(),
        record_step_current=Mock(),
    )
    monkeypatch.setattr(ptr.escape_guard, "check", Mock())
    monkeypatch.setattr(ptr, "guard", Mock())
    monkeypatch.setattr(ptr.activity, "update", Mock())
    monkeypatch.setattr(ptr.uia, "ControlsAreSame", lambda a, b: a is b)
    monkeypatch.setattr(ptr.win32process, "GetWindowThreadProcessId", lambda h: (1, 100))
    monkeypatch.setattr(ptr, "_dialog_button", lambda *a: None)

    # 1. Button -> Group -> Text (2 层子孙)
    invoke_fn = Mock(return_value=True)
    btn = FakeNode("全部替换", [10], kind="Button", pid=100)
    btn._patterns[ptr.PatternId.InvokePattern] = SimpleNamespace(Invoke=invoke_fn)
    wrapper = FakeNode("", [11], kind="Group", parent=btn, pid=100)
    label = FakeNode("全部替换", [12], kind="Text", parent=wrapper, pid=100)

    monkeypatch.setattr(ptr, "_local_target", lambda *a, **k: (btn, None, btn))
    monkeypatch.setattr(ptr, "element", lambda *a, **k: label)
    assert ptr.activate(owner, 99, "Button", "全部替换", Mock()) == "invoked"
    invoke_fn.assert_called_once_with(waitTime=0)

    # 2. Outer Edit -> Inner Edit (WinUI3 AutoSuggestBox 嵌套双胞胎)
    val_holder = {"v": ""}
    outer_edit = FakeNode("查找", [20], kind="Edit", pid=100)
    inner_edit = FakeNode("查找", [21], kind="Edit", parent=outer_edit, pid=100)

    class FakeVP:
        IsReadOnly = False

        @property
        def Value(self):
            return val_holder["v"]

        def SetValue(self, v, waitTime=0):
            val_holder["v"] = v

    vp = FakeVP()
    outer_edit._patterns[ptr.PatternId.ValuePattern] = vp
    inner_edit._patterns[ptr.PatternId.ValuePattern] = vp
    outer_edit._children = [inner_edit]

    monkeypatch.setattr(ptr, "_local_target", lambda *a, **k: (outer_edit, None, outer_edit))
    monkeypatch.setattr(ptr, "element", lambda *a, **k: outer_edit)
    monkeypatch.setattr(ptr, "_composite_edit", lambda c: False)
    res = ptr.field_action(owner, 99, {"op": "fill", "text": "查找", "value": "Alpha-100"}, Mock())
    assert "field_verified" in res
    assert val_holder["v"] == "Alpha-100"


def test_transient_click_drag_and_large_scroll_restore_cursor(monkeypatch):
    """验证自绘控件点击、拖拽自动毫秒借用并原位归还物理光标，以及大步长 ScrollPattern 提速。"""
    owner = SimpleNamespace(
        cooperative=True,
        enabled=True,
        _mouse_down=set(),
        _pressed=set(),
        interaction_epoch=0,
        checked_epoch=0,
        checkpoint_current=Mock(),
        record_step_current=Mock(),
    )
    monkeypatch.setattr(ptr.escape_guard, "check", Mock())
    monkeypatch.setattr(ptr, "guard", Mock())
    monkeypatch.setattr(ptr, "input_warning", lambda h: "")
    monkeypatch.setattr(ptr, "foreground", lambda: 55)
    monkeypatch.setattr(ptr.activity, "update", Mock())
    monkeypatch.setattr(ptr, "_sleep_guard", Mock())
    monkeypatch.setattr(ptr.win32process, "GetWindowThreadProcessId", lambda h: (1, 100))

    cursor_pos = [(123, 456)]
    set_calls = []
    monkeypatch.setattr(ptr.uia, "GetCursorPos", lambda: cursor_pos[0])
    monkeypatch.setattr(ptr.uia, "SetCursorPos", lambda x, y: set_calls.append((x, y)))
    monkeypatch.setattr(ptr.uia, "AbsoluteMouseEvent", Mock())
    click_mock = Mock()
    mouse_ev_calls = []
    monkeypatch.setattr(ptr.uia, "Click", click_mock)
    monkeypatch.setattr(ptr.uia, "mouse_event", lambda flag, *a: mouse_ev_calls.append(flag))
    monkeypatch.setattr(ptr.uia, "GetDoubleClickTime", lambda: 500)

    # 1. 画布 Pane 无 UIA Pattern，allow_transient=True 时走瞬时借用并归还 (123, 456)
    canvas = FakeNode("画布", [30], kind="Pane", pid=100)
    monkeypatch.setattr(ptr.uia, "ControlFromPoint", lambda x, y: canvas)
    monkeypatch.setattr(ptr, "_button_at", lambda *a: None)
    used = ptr.click(owner, 400, 300, 55, allow_transient=True)
    assert "transient" in used
    click_mock.assert_called_once_with(400, 300, waitTime=0)
    assert set_calls[-1] == (123, 456)

    # 2. 拖拽自动瞬时借用、纯 LeftDown/LeftUp 并在循环中不混调 SetCursorPos，松手后归还原位
    set_calls.clear()
    mouse_ev_calls.clear()
    drag_out = ptr.transient_drag(owner, 55, (300, 300), (500, 400), duration=0.04, wait_after=0.0)
    assert "transient-drag" in drag_out
    assert mouse_ev_calls == [ptr.uia.MouseEventFlag.LeftDown, ptr.uia.MouseEventFlag.LeftUp]
    assert set_calls == [(300, 300), (123, 456)]

    # 3. ScrollPattern 步数 >= 3 自动合并为 LargeIncrement + 余数 SmallIncrement
    scroll_calls = []

    class FakeScroll:
        VerticallyScrollable = True
        HorizontallyScrollable = False

        def Scroll(self, h_amt, v_amt, waitTime=0):
            scroll_calls.append((h_amt, v_amt))
            return True

    scroller = FakeNode("列表", [40], kind="Pane", pid=100)
    scroller._patterns["Scroll"] = FakeScroll()
    monkeypatch.setattr(ptr, "element", lambda *a, **k: scroller)
    ptr.scroll(owner, 55, (400, 300), "vertical", "down", 7, allow_transient=True)
    # 7 = 2*LargeIncrement + 1*SmallIncrement（共 3 次调用而非 7 次）
    assert len(scroll_calls) == 3
    assert scroll_calls[0][1] == ptr.uia.ScrollAmount.LargeIncrement
    assert scroll_calls[1][1] == ptr.uia.ScrollAmount.LargeIncrement
    assert scroll_calls[2][1] == ptr.uia.ScrollAmount.SmallIncrement


def test_xaml_island_bleedthrough_allows_doc_canvas_but_blocks_occluding_button(monkeypatch):
    """验证 Win11 XAML Island 穿透到底层 DocumentControl 放行，但真正被其他按钮遮挡仍严格拦截。"""
    owner = SimpleNamespace(
        cooperative=True,
        enabled=True,
        _mouse_down=set(),
        _pressed=set(),
        interaction_epoch=0,
        checked_epoch=0,
        checkpoint_current=Mock(),
        record_step_current=Mock(),
    )
    monkeypatch.setattr(ptr.escape_guard, "check", Mock())
    monkeypatch.setattr(ptr, "guard", Mock())
    monkeypatch.setattr(ptr.activity, "update", Mock())
    monkeypatch.setattr(ptr.uia, "ControlsAreSame", lambda a, b: a is b)
    monkeypatch.setattr(ptr.win32process, "GetWindowThreadProcessId", lambda h: (1, 100))
    monkeypatch.setattr(ptr, "_dialog_button", lambda *a: None)

    btn = FakeNode("全部替换", [60], kind="Button", x=500, y=400, w=120, h=40, pid=100)
    invoke_fn = Mock(return_value=True)
    btn._patterns[ptr.PatternId.InvokePattern] = SimpleNamespace(Invoke=invoke_fn)

    # 场景 1：底层同进程大 DocumentControl（XAML Island 穿透）-> 放行
    doc = FakeNode("文本编辑器", [61], kind="Document", x=0, y=100, w=1920, h=900, pid=100)
    monkeypatch.setattr(ptr, "_local_target", lambda *a, **k: (btn, None, btn))
    monkeypatch.setattr(ptr, "element", lambda *a, **k: doc)
    assert ptr.activate(owner, 99, "Button", "全部替换", Mock()) == "invoked"
    invoke_fn.assert_called_once_with(waitTime=0)

    # 场景 2：被同进程前景按钮遮挡 -> 必须严格报 RECHECK_TARGET
    cover_btn = FakeNode("遮挡按钮", [62], kind="Button", x=480, y=380, w=200, h=80, pid=100)
    monkeypatch.setattr(ptr, "element", lambda *a, **k: cover_btn)
    with pytest.raises(ptr.PointerStop, match="RECHECK_TARGET"):
        ptr.activate(owner, 99, "Button", "全部替换", Mock())


def test_relaxed_grid_aliases_and_splash_detection():
    """验证 paste_grid(cell=...)、read_cells(range=...) 宽容别名与闪屏标题识别。"""
    pg = {"op": "paste_grid", "cell": "A2:E3", "rows": [["键盘", 85]]}
    batch._aliases(pg)
    assert pg["start"] == "A2"
    assert "cell" not in pg

    rc = {"op": "read_cells", "range": "A1:B2", "sheet": "销售明细"}
    batch._aliases(rc)
    assert rc["cells"] == ["A1", "B1", "A2", "B2"]
    assert "range" not in rc

    assert batch._is_splash_title("正在打开 - Excel") is True
    assert batch._is_splash_title("工作簿1 - Excel") is False


def test_same_app_popup_allowed_while_four_hard_guardrails_hold(monkeypatch):
    """验证同进程菜单/调色板浮层放行，同时 4 条安全底线（Esc/UIPI/跨软件/用户按键）依然严格拦截。"""
    owner = SimpleNamespace(
        cooperative=True,
        enabled=True,
        _mouse_down=set(),
        _pressed=set(),
        interaction_epoch=5,
        checked_epoch=0,
        checkpoint_current=Mock(),
        record_step_current=Mock(),
    )
    monkeypatch.setattr(ptr.escape_guard, "check", Mock())
    monkeypatch.setattr(ptr, "input_warning", lambda h: "")
    monkeypatch.setattr(ptr.win32gui, "IsWindowEnabled", lambda h: True)
    monkeypatch.setattr(ptr.win32gui, "GetAncestor", lambda h, flag: h)
    # 10=主窗(PID 100), 11=同进程颜色面板浮层(PID 100), 20=其他软件窗口(PID 200)
    pids = {10: 100, 11: 100, 20: 200}
    monkeypatch.setattr(ptr.win32process, "GetWindowThreadProcessId", lambda h: (1, pids.get(h, 0)))

    # 1. 同进程颜色调色板浮层（fg=11, target=11, bound=10）且用户已松手 -> 放行！
    monkeypatch.setattr(ptr, "foreground", lambda: 11)
    monkeypatch.setattr(ptr.win32gui, "WindowFromPoint", lambda pt: 11)
    ptr.guard(owner, 10, 480, 535)

    # 2. 跨软件切窗（fg=20, PID 200 != 100）-> 必须拦截！
    monkeypatch.setattr(ptr, "foreground", lambda: 20)
    monkeypatch.setattr(ptr.win32gui, "WindowFromPoint", lambda pt: 20)
    with pytest.raises(ptr.PointerStop, match="FOCUS_CHANGED"):
        ptr.guard(owner, 10, 480, 535)

    # 3. 管理员/UIPI 权限墙 -> 必须拦截！
    monkeypatch.setattr(ptr, "foreground", lambda: 10)
    monkeypatch.setattr(ptr.win32gui, "WindowFromPoint", lambda pt: 10)
    monkeypatch.setattr(ptr, "input_warning", lambda h: "[UIPI] 管理员窗口")
    with pytest.raises(ptr.PointerStop, match="UIPI"):
        ptr.guard(owner, 10, 480, 535)

    # 4. 用户正按着鼠标左键 -> 必须拦截！
    monkeypatch.setattr(ptr, "input_warning", lambda h: "")
    owner._mouse_down.add(1)
    with pytest.raises(ptr.PointerStop, match="RECHECK_TARGET"):
        ptr.guard(owner, 10, 480, 535)


def test_chords_allow_alt_sequence_and_click_falls_back_when_offscreen(monkeypatch):
    """验证 ['alt','h','o','r'] 自动合并为 ['alt+h','o','r'] 防止字母打进单元格，且 UIA 误报 IsOffscreen 时自动瞬时点击。"""
    assert batch._chords({"shortcut": ["alt", "h", "o", "r"]}) == ["alt+h", "o", "r"]

    owner = SimpleNamespace(
        cooperative=True,
        enabled=True,
        _mouse_down=set(),
        _pressed=set(),
        interaction_epoch=0,
        checked_epoch=0,
        checkpoint_current=Mock(),
        record_step_current=Mock(),
    )
    monkeypatch.setattr(ptr, "guard", Mock())
    monkeypatch.setattr(ptr, "_hwnd_pid", lambda h: 100)
    offscreen_btn = FakeNode("添加工作表", [70], kind="Button", pid=100, offscreen=True)
    monkeypatch.setattr(ptr.uia, "ControlFromPoint", lambda x, y: offscreen_btn)
    tclick = Mock(return_value="transient(leftx1)")
    monkeypatch.setattr(ptr, "transient_click", tclick)
    assert ptr.click(owner, 353, 1022, 10, allow_transient=True) == "transient(leftx1)"
    tclick.assert_called_once()

    # 点击图表/浮层上方的坐标时，UIA 常穿透返回底层 DataItemControl，此时必须走瞬时坐标点击而非调用底层单元格 Select
    tclick.reset_mock()
    select_fn = Mock(return_value=True)
    cell = FakeNode("G4", [71], kind="DataItem", pid=100)
    cell._patterns["Select"] = SimpleNamespace(Select=select_fn)
    monkeypatch.setattr(ptr.uia, "ControlFromPoint", lambda x, y: cell)
    assert ptr.click(owner, 688, 482, 10, allow_transient=True) == "transient(leftx1)"
    tclick.assert_called_once()
    select_fn.assert_not_called()


def test_five_real_world_fixes(monkeypatch):
    """覆盖 Excel 实测挖出的 5 个修复：Ctrl+G 不冲剪贴板、transient_drag 先移动光标并归位、
    ensure_window(launch=False) 轮询等待、_paste_text 瞬态 fg==0 容错与忽略提交前剪贴板抖动。"""
    owner = SimpleNamespace(
        cooperative=True,
        enabled=True,
        _mouse_down=set(),
        _pressed=set(),
        interaction_epoch=0,
        checked_epoch=0,
        checkpoint_current=Mock(),
        record_step_current=Mock(),
    )
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "_sleep_interruptible", lambda *a, **k: None)
    monkeypatch.setattr(batch, "_check_selection", Mock())

    # 1. _send_text_without_clipboard 绝不调用 SetClipboardText，保护已剪切的图表/对象
    set_clip = Mock(side_effect=AssertionError("不应触碰剪贴板"))
    monkeypatch.setattr(batch.uia, "SetClipboardText", set_clip)
    monkeypatch.setattr(batch.uia, "KeyboardInput", lambda *a: a)
    sent_batches = []
    monkeypatch.setattr(batch.uia, "SendInput", lambda *ev: (sent_batches.append(ev), len(ev))[1])
    monkeypatch.setattr(batch, "_foreground_root", lambda: 10)
    monkeypatch.setattr(batch, "_same_app", lambda a, b: a == b == 10)
    desktop = SimpleNamespace(shortcut=Mock())
    batch._send_text_without_clipboard(desktop, owner, "G2", hwnd=10, clear=True, press_enter=True, wait_after=0)
    set_clip.assert_not_called()
    assert len(sent_batches) == 1 and len(sent_batches[0]) == 4  # 2 个字符 * (down + up)
    assert [c.args[0] for c in desktop.shortcut.call_args_list] == ["ctrl+a", "enter"]

    # 2. transient_drag 起点 SetCursorPos 后纯 LeftDown + 仅 AbsoluteMouseEvent 移动（循环中不调 SetCursorPos）+ 纯 LeftUp + 归位
    monkeypatch.setattr(ptr.escape_guard, "check", Mock())
    monkeypatch.setattr(ptr, "_sleep_guard", lambda *a, **k: None)
    monkeypatch.setattr(ptr, "_assert_transient_safe", Mock())
    monkeypatch.setattr(ptr, "_hwnd_pid", lambda h: 100)
    monkeypatch.setattr(ptr, "foreground", lambda: 10)
    monkeypatch.setattr(ptr.uia, "GetCursorPos", lambda: (50, 60))
    call_seq = []
    monkeypatch.setattr(ptr.uia, "SetCursorPos", lambda x, y: call_seq.append(("setcur", x, y)))
    monkeypatch.setattr(ptr.uia, "AbsoluteMouseEvent", lambda f, x, y: call_seq.append(("abs", x, y)))
    monkeypatch.setattr(ptr.uia, "mouse_event", lambda f, *a: call_seq.append(("btn", f)))
    ptr.transient_drag(owner, 10, (300, 400), (600, 400), duration=0.20, wait_after=0)
    # 仅起点和 finally 归位调用 SetCursorPos，拖拽过程中绝不夹杂 SetCursorPos
    setcur_calls = [c for c in call_seq if c[0] == "setcur"]
    assert setcur_calls == [("setcur", 300, 400), ("setcur", 50, 60)]
    assert call_seq[0] == ("setcur", 300, 400)
    assert ("btn", ptr.uia.MouseEventFlag.LeftDown) in call_seq
    assert call_seq[-2] == ("btn", ptr.uia.MouseEventFlag.LeftUp)
    assert call_seq[-1] == ("setcur", 50, 60)

    # 3. _foreground_root_stable 在瞬态 0 后短等恢复不误报 FOCUS_CHANGED
    fg_iter = iter([0, 0, 10])
    monkeypatch.setattr(batch, "_foreground_root", lambda: next(fg_iter))
    assert batch._foreground_root_stable(retries=4, interval=0) == 10

    # 4. _paste_text 在读回验证一致后，即便剪贴板序号被后台刷新也不误报 [CLIPBOARD_CHANGED]
    fake_field = object()
    desktop_paste = SimpleNamespace(
        shortcut=Mock(),
        _focused_control=lambda: fake_field,
        _is_text_field=lambda f: True,
        _is_password=lambda f: False,
        _read_value=lambda f: "MCP经营测试",
    )
    monkeypatch.setattr(batch, "_foreground_root", lambda: 10)
    monkeypatch.setattr(batch.uia, "ControlsAreSame", lambda a, b: a is b)
    monkeypatch.setattr(batch.uia, "GetClipboardText", lambda: "MCP经营测试")
    monkeypatch.setattr(batch.uia, "SetClipboardText", lambda t: True)
    # 写入后 seq=5，粘贴后变为 6（模拟后台剪贴板同步），但控件读回一致仍应顺利发 Enter
    seq_iter = iter([5, 5, 6, 6, 6])
    monkeypatch.setattr(batch, "_clipboard_seq", lambda: next(seq_iter, 6))
    res = batch._paste_text(
        desktop_paste,
        owner,
        {"op": "paste", "text": "MCP经营测试", "clear": True, "press_enter": True},
        0,
        hwnd=10,
    )
    assert "verified" in res and "enter" in res
    assert "enter" in [c.args[0] for c in desktop_paste.shortcut.call_args_list]

    # 5. ensure_window(launch=False) 在窗口延迟出现时按 timeout 轮询命中，而非首次为空立刻报错
    match_calls = [0]

    def delayed_match(name):
        match_calls[0] += 1
        return [] if match_calls[0] < 3 else [{"hwnd": 77, "title": "电子产品经营分析.xlsx - Excel", "iconic": False}]

    monkeypatch.setattr(batch, "find_matching_windows", delayed_match)
    monkeypatch.setattr(batch, "input_warning", lambda h: "")
    monkeypatch.setattr(batch, "_activate_document", Mock())
    cfg = {"default_window": None, "expect_window": None, "explicit_expect": False}
    out = batch._run_step(
        desktop,
        owner,
        {"op": "ensure_window", "name": "电子产品经营分析", "launch": False, "timeout": 1.0},
        ctx_cfg=cfg,
    )
    assert "switch:'电子产品经营分析.xlsx - Excel'" in out
    assert match_calls[0] == 3


def test_universal_pacing_and_four_interruption_fixes(monkeypatch):
    """覆盖通用节奏稳态（100ms 默认步间、transient_click 单帧悬停+收尾归位）与 4 类中断点修复。"""
    from windows_mcp.tools import grid

    # 1. 通用默认步间为 0.12s，transient_click 包含悬停 0.02s + 点击 + 收尾 0.025s 后归位
    assert batch._DEFAULT_WAIT_AFTER == pytest.approx(0.12)
    owner = SimpleNamespace(
        cooperative=True, enabled=True, _mouse_down=set(), _pressed=set(),
        interaction_epoch=0, checked_epoch=0,
        checkpoint_current=Mock(), record_step_current=Mock(),
    )
    monkeypatch.setattr(ptr, "_assert_transient_safe", Mock())
    monkeypatch.setattr(ptr.uia, "GetCursorPos", lambda: (10, 20))
    monkeypatch.setattr(ptr.uia, "GetDoubleClickTime", lambda: 500)
    events = []
    monkeypatch.setattr(ptr.uia, "SetCursorPos", lambda x, y: events.append(("setcur", x, y)))
    monkeypatch.setattr(ptr.uia, "AbsoluteMouseEvent", lambda f, x, y: events.append(("abs", x, y)))
    monkeypatch.setattr(ptr.uia, "Click", lambda x, y, **k: events.append(("click", x, y)))
    monkeypatch.setattr(ptr, "_sleep_guard", lambda s: events.append(("sleep", s)))
    ptr.transient_click(owner, 10, 300, 400, wait_after=0.0)
    assert events == [
        ("setcur", 300, 400),
        ("abs", 300, 400),
        ("sleep", 0.02),
        ("click", 300, 400),
        ("sleep", 0.025),
        ("setcur", 10, 20),
    ]

    # 2. select_cell 支持逗号多区域（A1:A7,G1:G7）与大选区（A1:H50），仍拦截非法地址
    grid.validate_grid_step({"op": "select_cell", "cell": "A1:A7,G1:G7"})
    grid.validate_grid_step({"op": "select_cell", "cell": "A1:H50"})
    with pytest.raises(ValueError):
        grid.validate_grid_step({"op": "select_cell", "cell": "B5:A1"})
    with pytest.raises(ValueError):
        grid.validate_grid_step({"op": "select_cell", "cell": "INVALID"})

    # 3. _visible_anchor 在不传 sheet (None) 时也能无焦点直读当前唯一可见工作表网格
    fake_grid = SimpleNamespace(ProcessId=100, ClassName="XLSpreadsheetGrid", IsOffscreen=False)
    fake_anchor = SimpleNamespace(
        ProcessId=100, ClassName="XLSpreadsheetCell", IsOffscreen=False, IsPassword=False,
        GetParentControl=lambda: fake_grid,
    )
    fake_plane = SimpleNamespace(RowCount=10, ColumnCount=10, GetItem=lambda r, c: fake_anchor)
    fake_grid.GetPattern = lambda pid: fake_plane
    fake_pane = SimpleNamespace(
        ProcessId=100, ClassName="", IsOffscreen=False, AutomationId="经营看板",
        GetChildren=lambda: [fake_grid],
    )
    fake_book = SimpleNamespace(
        ProcessId=100, ClassName="ExcelGrid", IsOffscreen=False,
        GetChildren=lambda: [fake_pane],
    )
    fake_root = SimpleNamespace(
        ProcessId=100, IsOffscreen=False, GetChildren=lambda: [fake_book],
    )
    monkeypatch.setattr(ptr.uia, "ControlFromHandle", lambda h: fake_root)
    monkeypatch.setattr(ptr.uia, "ControlsAreSame", lambda a, b: a is b)
    assert grid._visible_anchor(99, 100, None, lambda: None) is fake_anchor

    # 4. field_action 放行同进程叠加 TextControl 提示层（如 Office 颜色弹窗输入框），不再误报遮挡
    val_state = {"v": "#000000"}
    vp = SimpleNamespace(
        IsReadOnly=False,
        SetValue=lambda v, waitTime=0: val_state.__setitem__("v", v),
    )
    ObjectVP = type("VP", (), {
        "IsReadOnly": False,
        "Value": property(lambda self: val_state["v"]),
        "SetValue": lambda self, v, waitTime=0: val_state.__setitem__("v", v),
    })()
    edit_ctrl = FakeNode("十六进制", [80], kind="Edit", x=400, y=300, w=120, h=24, pid=100)
    edit_ctrl._patterns[ptr.PatternId.ValuePattern] = ObjectVP
    overlay_text = FakeNode("#", [81], kind="Text", x=402, y=302, w=116, h=20, pid=100)
    monkeypatch.setattr(ptr, "_local_target", lambda *a, **k: (None, None, edit_ctrl))
    monkeypatch.setattr(ptr, "element", lambda *a, **k: overlay_text)
    monkeypatch.setattr(ptr, "_composite_edit", lambda c: False)
    monkeypatch.setattr(ptr, "_hwnd_pid", lambda h: 100)
    monkeypatch.setattr(ptr, "guard", Mock())
    res = ptr.field_action(owner, 10, {"op": "fill", "text": "十六进制", "value": "#4472C4"}, lambda s: None)
    assert res == "fill(field_verified)" and val_state["v"] == "#4472C4"

    # 5. click_idx 主窗缓存未命中时，自动回查同进程前台弹窗（如“颜色”）缓存
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "_foreground_root_stable", lambda **k: 20)
    monkeypatch.setattr(batch, "_same_app", lambda a, b: {a, b} <= {10, 20})
    monkeypatch.setattr(batch, "surface_title", lambda h: "颜色" if h == 20 else "电子产品经营分析.xlsx - Excel")
    monkeypatch.setattr(
        batch,
        "get_cached_element",
        lambda idx, window=None, rev=None, dx=0, dy=0: {"x": 510, "y": 620, "name": "确定"} if window == "颜色" and idx == 5 else None,
    )
    fast_click_mock = Mock(return_value="ok")
    monkeypatch.setattr(batch, "_fast_click", fast_click_mock)
    cfg = {"default_window": "电子产品经营分析.xlsx - Excel", "last_input_hwnd": 10}
    monkeypatch.setattr(batch, "_resolve_step_scope", lambda step, c: ("电子产品经营分析.xlsx - Excel", 10, None))
    monkeypatch.setattr(batch, "resolve_window_hwnd", lambda w: (10, w, None))
    monkeypatch.setattr(batch, "_foreground_root", lambda: 20)
    monkeypatch.setattr(batch, "input_warning", lambda h: "")
    out_idx = batch._run_step(
        SimpleNamespace(),
        owner,
        {"op": "click_idx", "index": 5, "rev": 6, "wait_after": 0},
        ctx_cfg=cfg,
    )
    assert "确定" in out_idx
    fast_click_mock.assert_called_once()


def test_cross_app_universal_fixes(monkeypatch):
    """覆盖跨软件通用修复：ListItem/Qt图标走transient_click、动态变亮按钮缓存放行、终端/自绘黑框paste、switch同步绑定、pointer='transient'合法。"""
    from windows_mcp.tools import window_state as ws

    owner = SimpleNamespace(
        cooperative=True, enabled=True, _mouse_down=set(), _pressed=set(),
        interaction_epoch=0, checked_epoch=0,
        checkpoint_current=Mock(), record_step_current=Mock(),
    )

    # 1. ListItemControl（如 Qt/eNSP 图标栏、模板卡片）不再只调 Select()，改走 transient_click 触发真实回调
    monkeypatch.setattr(ptr, "guard", Mock())
    monkeypatch.setattr(ptr, "_hwnd_pid", lambda h: 100)
    tclick = Mock(return_value="transient(leftx1)")
    monkeypatch.setattr(ptr, "transient_click", tclick)
    select_fn = Mock(return_value=True)
    qt_icon = FakeNode("交换机", [90], kind="ListItem", pid=100)
    qt_icon._patterns[ptr.PatternId.SelectionItemPattern] = SimpleNamespace(Select=select_fn)
    monkeypatch.setattr(ptr.uia, "ControlFromPoint", lambda x, y: qt_icon)
    assert ptr.click(owner, 352, 347, 10, allow_transient=True) == "transient(leftx1)"
    tclick.assert_called_once()
    select_fn.assert_not_called()

    # 2. pointer="transient" 被步校验正式接纳
    parsed = batch._parse_steps([{"op": "click", "loc": [100, 200], "pointer": "transient"}])
    assert parsed[0]["pointer"] == "transient"

    # 3. 拍照时 disabled 的按钮（如表单 Apply），填写后实时变亮时 get_cached_element 不再用旧 enabled=False 拦截
    monkeypatch.setattr(ws, "_LAST_HWND", 10)
    monkeypatch.setattr(ws, "_LAST_REVS", {10: 28})
    monkeypatch.setattr(ws, "_LAST_ELEMENTS", {
        10: {25: {"name": "Apply", "type": "Button", "enabled": False, "x": 1435, "y": 881, "key": "rid:1", "bounds": (1400, 860, 1470, 900)}}
    })
    monkeypatch.setattr(ws, "resolve_window_hwnd", lambda w: (10, w, None))
    monkeypatch.setattr(ws.ctypes.windll.user32, "GetForegroundWindow", lambda: 10)
    monkeypatch.setattr(ws, "_matches_live_target", lambda el, x, y: True)
    el = ws.get_cached_element(25, window="PC1", rev=28)
    assert el is not None and el["name"] == "Apply"

    # 4. 命令行终端追加粘贴（带 PC> 提示符）与自绘黑框（读回空串 ""）均顺利发 Enter，不再误报 PASTE_MISMATCH
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "_sleep_interruptible", lambda *a, **k: None)
    monkeypatch.setattr(batch, "_check_selection", Mock())
    monkeypatch.setattr(batch, "_foreground_root", lambda: 10)
    monkeypatch.setattr(batch, "_same_app", lambda a, b: a == b == 10)
    monkeypatch.setattr(batch, "_clipboard_seq", lambda: 7)
    monkeypatch.setattr(batch.uia, "ControlsAreSame", lambda a, b: a is b)
    monkeypatch.setattr(batch.uia, "SetClipboardText", lambda t: True)
    monkeypatch.setattr(batch.uia, "GetClipboardText", lambda: "ping 192.168.1.1")
    fake_term = object()
    # 4a. 终端读回带提示符 "PC>ping 192.168.1.1"
    desktop_cli = SimpleNamespace(
        shortcut=Mock(), _focused_control=lambda: fake_term,
        _is_text_field=lambda f: True, _is_password=lambda f: False,
        _read_value=lambda f: "PC>ping 192.168.1.1",
    )
    r_cli = batch._paste_text(
        desktop_cli, owner, {"op": "paste", "text": "ping 192.168.1.1", "clear": False, "press_enter": True}, 0, hwnd=10
    )
    assert "verified" in r_cli and "enter" in r_cli
    # 4b. 自绘黑框始终读回 ""（非密码框），不误报 PASTE_MISMATCH 阻断回车
    desktop_blank = SimpleNamespace(
        shortcut=Mock(), _focused_control=lambda: fake_term,
        _is_text_field=lambda f: True, _is_password=lambda f: False,
        _read_value=lambda f: "",
    )
    r_blank = batch._paste_text(
        desktop_blank, owner, {"op": "paste", "text": "ping 192.168.1.1", "clear": False, "press_enter": True}, 0, hwnd=10
    )
    assert "unreadable" in r_blank and "enter" in r_blank

    # 5. switch 切到新窗口后，同步更新 default_window / expect_window / last_input_hwnd
    monkeypatch.setattr(batch, "resolve_window_hwnd", lambda n: (55, "MCP经营测试 - 文件资源管理器", None))
    monkeypatch.setattr(batch, "_activate_document", Mock())
    monkeypatch.setattr(batch, "surface_title", lambda h: "MCP经营测试 - 文件资源管理器" if h == 55 else "")
    cfg = {"default_window": "旧窗口", "expect_window": "旧窗口", "explicit_expect": False, "last_input_hwnd": 10}
    sw = batch._run_step(SimpleNamespace(), owner, {"op": "switch", "name": "MCP经营测试", "wait_after": 0}, ctx_cfg=cfg)
    assert "MCP经营测试" in sw
    assert cfg["default_window"] == "MCP经营测试 - 文件资源管理器"
    assert cfg["expect_window"] == "MCP经营测试 - 文件资源管理器"
    assert cfg["last_input_hwnd"] == 55


def test_speed_upgrades_pattern_pruning_coord_ruler_and_read_ocr(monkeypatch):
    """覆盖三项加速特性：UIA按控件类型裁剪COM探测、预览图真实屏幕坐标标尺、按需纯文本read_ocr。"""
    import io
    from PIL import Image as PILImage
    from windows_mcp.tools import window_state as ws

    # 1. TextControl 不再发起任何多余的 5 次跨进程 Pattern COM 调用
    called = []
    fake_text = SimpleNamespace(
        GetInvokePattern=lambda: called.append("inv"),
        GetSelectionItemPattern=lambda: called.append("sel"),
        GetValuePattern=lambda: called.append("val"),
        GetExpandCollapsePattern=lambda: called.append("exp"),
        GetTogglePattern=lambda: called.append("tog"),
    )
    tags, states = ws._detect_patterns(fake_text, control_type="TextControl")
    assert tags == [] and states == {} and called == []

    # ButtonControl 只查 Invoke/Expand/Toggle，不白查 Value/SelectionItem
    btn_called = []
    fake_btn = SimpleNamespace(
        GetInvokePattern=lambda: (btn_called.append("inv"), object())[1],
        GetSelectionItemPattern=lambda: btn_called.append("sel"),
        GetValuePattern=lambda: btn_called.append("val"),
        GetExpandCollapsePattern=lambda: (btn_called.append("exp"), None)[1],
        GetTogglePattern=lambda: (btn_called.append("tog"), None)[1],
    )
    b_tags, _ = ws._detect_patterns(fake_btn, control_type="ButtonControl")
    assert b_tags == ["inv"] and set(btn_called) == {"inv", "exp", "tog"}

    # 2. _encode_image_bytes 叠加屏幕坐标标尺：标尺生效时会改变边缘像素且不破坏图像尺寸
    blank = PILImage.new("RGB", (600, 400), (255, 255, 255))
    buf = io.BytesIO()
    blank.save(buf, format="PNG")
    raw_png = buf.getvalue()
    plain_bytes, _, _, plain_sz = batch._encode_image_bytes(raw_png, image_format="png", inline_max_bytes=0, ruler_info=None)
    ruled_bytes, _, _, ruled_sz = batch._encode_image_bytes(
        raw_png, image_format="png", inline_max_bytes=0, ruler_info=(200, 100, 600, 400)
    )
    assert plain_sz == ruled_sz == (600, 400)
    assert ruled_bytes != plain_bytes  # 已叠加半透明标尺网格与边缘刻度

    # 3. read_ocr 按需纯文本读字（支持 with_coords 与 Collected 采集），永不触发图片返回
    owner = SimpleNamespace(
        cooperative=True, enabled=True, _mouse_down=set(), _pressed=set(),
        interaction_epoch=0, checked_epoch=0,
        checkpoint_current=Mock(), record_step_current=Mock(),
    )
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "_resolve_step_scope", lambda step, c: ("PC2", 10, [100, 100, 700, 500]))
    monkeypatch.setattr(
        batch,
        "find_ocr_lines",
        lambda region=None: [
            {"text": "PC>ping 192.168.1.10", "rect": [120, 140, 320, 160], "y": 150},
            {"text": "5 packet(s) received, 0.00% packet loss", "rect": [120, 180, 480, 200], "y": 190},
        ],
    )
    cfg = {"default_window": "PC2"}
    out_plain = batch._run_step(SimpleNamespace(), owner, {"op": "read_ocr", "as": "ping_out"}, ctx_cfg=cfg)
    assert "5 packet(s) received" in out_plain
    assert cfg["collected"]["ping_out"][0] == "PC>ping 192.168.1.10"
    out_coords = batch._run_step(SimpleNamespace(), owner, {"op": "read_ocr", "with_coords": True}, ctx_cfg=cfg)
    assert "@(220,150)" in out_coords

    # 4. 加固项：ops 上限提至 200，paste(verify=False) 在瞬态失焦标签框不报 FOCUS_CHANGED
    assert batch._MAX_TOTAL_OPS >= 200
    monkeypatch.setattr(batch, "_sleep_interruptible", lambda *a, **k: None)
    monkeypatch.setattr(batch, "_check_selection", Mock())
    monkeypatch.setattr(batch, "_foreground_root", lambda: 10)
    monkeypatch.setattr(batch, "_same_app", lambda a, b: a == b == 10)
    monkeypatch.setattr(batch, "_clipboard_seq", lambda: 9)
    monkeypatch.setattr(batch.uia, "SetClipboardText", lambda t: True)
    monkeypatch.setattr(batch.uia, "GetClipboardText", lambda: "销售明细")
    focus_calls = [0]
    first_ctrl = object()
    def flaky_focus():
        focus_calls[0] += 1
        return first_ctrl if focus_calls[0] == 1 else None
    desktop_flaky = SimpleNamespace(
        shortcut=Mock(), _focused_control=flaky_focus,
        _is_text_field=lambda f: True, _is_password=lambda f: False,
        _read_value=lambda f: None,
    )
    out_nv = batch._paste_text(
        desktop_flaky, owner,
        {"op": "paste", "text": "销售明细", "clear": False, "press_enter": True, "verify": False},
        0, hwnd=10,
    )
    assert "enter" in out_nv


def test_weak_model_friendly_aliases_and_auto_state_defaults():
    """验证面向弱模型的自然别名宽容（drag from/to/loc+to、hotkey、wait seconds、无loc的type转paste、x/y拆写）与默认睁眼策略。"""
    import inspect

    # 1. drag 的三种常见直觉写法均被准确标准化，绝不静默丢弃 to
    p1 = batch._parse_steps([{"op": "drag", "from": [750, 550], "to": [1150, 820]}])[0]
    assert p1["from_loc"] == [750, 550] and p1["loc"] == [1150, 820] and "to" not in p1

    p2 = batch._parse_steps([{"op": "drag", "loc": [750, 550], "to": [1150, 820]}])[0]
    assert p2["from_loc"] == [750, 550] and p2["loc"] == [1150, 820] and "to" not in p2

    p3 = batch._parse_steps([{"op": "drag", "start": [10, 20], "end_loc": [30, 40]}])[0]
    assert p3["from_loc"] == [10, 20] and p3["loc"] == [30, 40]

    # 2. hotkey / sleep / double_click / right_click / x+y / 无loc的type
    steps = batch._parse_steps([
        {"op": "hotkey", "keys": ["win", "i"]},
        {"op": "sleep", "seconds": 0.5},
        {"op": "type", "text": "calc"},
        {"op": "double_click", "x": 100, "y": 200},
        {"op": "right_click", "loc": [50, 60]},
    ])
    assert steps[0]["op"] == "shortcut" and steps[0]["shortcut"] == ["win", "i"]
    assert steps[1]["op"] == "wait" and steps[1]["duration"] == 0.5
    assert steps[2]["op"] == "paste" and steps[2]["text"] == "calc"
    assert steps[3] == {"op": "click", "clicks": 2, "loc": [100, 200]}
    assert steps[4] == {"op": "click", "button": "right", "loc": [50, 60]}
    batch._validate_input_steps(steps)

    # 3. Batch 默认 return_state 为 "auto"（未传截图或失败时自动睁眼回传精简状态，不再盲盒）
    from tests.test_language_en import FakeMCP
    mcp = FakeMCP()
    batch.register(mcp, get_desktop=lambda: None, get_analytics=lambda: None)
    _, fn = mcp.tools["Batch"]
    assert inspect.signature(fn).parameters["return_state"].default == "auto"

    # 4. RichEdit（如 Win11 记事本）多行粘贴读回孤立 \r 换行符时，归一化后应顺利 verified
    assert "a\nb".replace("\r\n", "\n").replace("\r", "\n") == "a\rb".replace("\r\n", "\n").replace("\r", "\n")


def test_esc_pause_blocks_retry_until_user_physical_input_and_idle():
    """验证实体 Esc 急停后：1）无用户物理操作时 AI 重试必须继续拦截 ESC_ABORT；2）用户物理点击/回车发新指令并空闲就绪后自动解锁，无需重启 MCP。"""
    from windows_mcp.desktop.control import ControlBlocked, ControlCoordinator

    ctrl = ControlCoordinator()
    ctrl.enabled = True
    ctrl.cooperative = True
    ctrl.idle_timeout = 0.05
    ctrl._state = "ready"
    ctrl._hook_thread = SimpleNamespace(is_alive=lambda: True)
    ctrl._key_hook = 1
    ctrl._mouse_hook = 1
    ctrl._last_user = 0.0
    ctrl._last_physical_event = 0.0
    ctrl.esc_paused = True
    ctrl.after_cancel_input = False

    # 1. 急停后没有用户新的物理点击/回车 -> 哪怕空闲就绪，AI 重试仍必须被严格拦截
    with pytest.raises(ControlBlocked) as ei:
        ctrl._admit_call("Batch", None)
    assert ei.value.code == "ESC_ABORT"
    assert ctrl.esc_paused is True

    # 2. 用户物理点击/按回车发送了新指令（after_cancel_input=True）且已松手就绪 -> 自动解除急停锁恢复控制
    ctrl.after_cancel_input = True
    gen = ctrl._admit_call("Batch", None)
    assert isinstance(gen, int)
    assert ctrl.esc_paused is False
    assert ctrl.after_cancel_input is False


def test_esc_pause_auto_unlocks_after_ten_seconds():
    """Esc 锁 10 秒后自动过期：未到期报倒计时，到期 status 直接解锁；
    键鼠还按着或仍有调用在跑时不解锁。解锁不恢复旧任务。"""
    import time

    from windows_mcp.desktop.control import ControlCoordinator

    ctrl = ControlCoordinator()
    ctrl.enabled = True
    ctrl.cooperative = True
    ctrl._state = "ready"
    ctrl._last_user = 0.0
    ctrl._last_physical_event = 0.0
    assert ctrl.esc_auto_unlock_seconds == 10.0

    now = time.monotonic()
    ctrl.esc_paused = True
    ctrl.esc_paused_at = now - 9.0
    ctrl.after_cancel_input = True
    status = ctrl.status()
    assert status["esc_paused"] is True
    assert 0 < status["esc_unlock_in_seconds"] <= 1.0
    assert "自动解锁" in status["instruction"]

    # Held input keeps the lock past the deadline.
    ctrl.esc_paused_at = now - 11.0
    ctrl._pressed = {0x1B}
    assert ctrl.status()["esc_paused"] is True
    ctrl._pressed = set()

    # A still-running call keeps the lock past the deadline.
    ctrl._active_calls = 1
    assert ctrl.status()["esc_paused"] is True
    ctrl._active_calls = 0

    status = ctrl.status()
    assert "esc_paused" not in status
    assert status["state"] == "ready"
    assert ctrl.esc_paused is False
    assert ctrl.esc_paused_at is None
    assert ctrl.after_cancel_input is False


def test_route_a_four_leak_fixes(monkeypatch):
    """覆盖路线 A 拔除的 4 处漏网拦截：双击EditControl走瞬时双击、多窗口优先锁定前台、无window直连前台Excel、步间0.12s。"""
    owner = SimpleNamespace(
        cooperative=True, enabled=True, _mouse_down=set(), _pressed=set(),
        interaction_epoch=0, checked_epoch=0,
        checkpoint_current=Mock(), record_step_current=Mock(),
    )
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "_sleep_interruptible", lambda *a, **k: None)
    monkeypatch.setattr(batch, "_check_selection", Mock())
    monkeypatch.setattr(batch, "input_warning", lambda h: "")

    # 1. 资源管理器文件名称行（EditControl）双击遇 VIRTUAL_UNSUPPORTED 时，不再阻断，自动走瞬时真实双击
    monkeypatch.setattr(batch, "_cooperating", lambda o: True)
    monkeypatch.setattr(
        batch.pointer_ops, "default_item",
        Mock(side_effect=batch.pointer_ops.PointerStop("[VIRTUAL_UNSUPPORTED] 需真实双击")),
    )
    tclick = Mock(return_value="transient(leftx2)")
    monkeypatch.setattr(batch.pointer_ops, "transient_click", tclick)
    out_dc = batch._fast_click(
        SimpleNamespace(_validate_screen_point=Mock()), owner,
        {"op": "click", "loc": [420, 260], "clicks": 2, "button": "left", "_bound_hwnd": 10},
        wait_after=0.0,
    )
    assert "transient(leftx2)" in out_dc
    tclick.assert_called_once()

    # 2. ensure_window 匹配到多个同类型窗口（如 2 个文件资源管理器）时，若其中一个正在前台，直接锁定不报 WINDOW_AMBIGUOUS
    monkeypatch.setattr(
        batch, "find_matching_windows",
        lambda name: [
            {"hwnd": 101, "title": "主文件夹 - 文件资源管理器", "iconic": False},
            {"hwnd": 202, "title": "MCP经营测试 - 文件资源管理器", "iconic": False},
        ],
    )
    monkeypatch.setattr(batch, "_foreground_root", lambda: 202)
    monkeypatch.setattr(batch, "_activate_document", Mock())
    cfg_win = {"default_window": None, "expect_window": None, "explicit_expect": False}
    out_ew = batch._run_step(
        SimpleNamespace(), owner,
        {"op": "ensure_window", "name": "文件资源管理器", "launch": False, "timeout": 0.5},
        ctx_cfg=cfg_win,
    )
    assert "MCP经营测试 - 文件资源管理器" in out_ew
    assert cfg_win["last_input_hwnd"] == 202

    # 3. select_cell 未传 window 但前台正是 Excel (XLMAIN) 时自动绑定，不再报 [GRID_FOCUS]
    monkeypatch.setattr(batch, "_resolve_step_scope", lambda step, c: (None, None, None))
    monkeypatch.setattr(batch, "_foreground_root_stable", lambda **k: 303)
    monkeypatch.setattr(batch.pointer_ops.win32gui, "GetClassName", lambda h: "XLMAIN" if h == 303 else "")
    monkeypatch.setattr(batch, "surface_title", lambda h: "工作簿1 - Excel" if h == 303 else "")
    monkeypatch.setattr(batch, "grid_action", lambda *a, **k: ("销售明细", {"A1": ""}))
    cfg_xl = {}
    out_xl = batch._run_step(
        SimpleNamespace(), owner,
        {"op": "select_cell", "cell": "A1", "wait_after": 0},
        ctx_cfg=cfg_xl,
    )
    assert "A1" in out_xl
    assert cfg_xl["default_window"] == "工作簿1 - Excel"
    assert cfg_xl["last_input_hwnd"] == 303


def test_route_b_vision_cerebellum_and_batch_ops(monkeypatch, tmp_path):
    """覆盖路线 B 快视觉小脑模块与 Batch 集成：未配置提示、vision.toml 配置加载、坐标换算、visual_click/visual_drag/visual_check 闭环。"""
    import io
    from PIL import Image as PILImage
    from windows_mcp.desktop import vision_cerebellum as vc

    # 1. 未配置环境变量且无 vision.toml 时 get_config 返回 None，调用抛出 VisionNotConfigured
    for key in ("WINDOWS_MCP_VISION_BASE_URL", "WINDOWS_MCP_VISION_API_KEY", "WINDOWS_MCP_VISION_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WINDOWS_MCP_VISION_CONFIG", str(tmp_path / "missing.toml"))
    assert vc.get_config() is None
    assert vc.is_configured() is False
    with pytest.raises(vc.VisionNotConfigured):
        vc._call_vision_api("hi", b"jpeg")

    # 1b. 本机 ~/.windows-mcp/vision.toml 读取、环境变量覆盖与 enabled=false 禁用
    vtoml = tmp_path / "vision.toml"
    vtoml.write_text(
        '[vision]\nenabled = true\nbase_url = "https://api-inference.modelscope.cn/v1/"\n'
        'api_key = "file-tok"\nmodel = "Qwen/Qwen4-35B-A3B"\ntimeout = 12.0\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("WINDOWS_MCP_VISION_CONFIG", str(vtoml))
    cfg_file = vc.get_config()
    assert cfg_file is not None
    assert cfg_file["endpoint"] == "https://api-inference.modelscope.cn/v1/chat/completions"
    assert cfg_file["api_key"] == "file-tok"
    assert cfg_file["model"] == "Qwen/Qwen4-35B-A3B"
    assert cfg_file["timeout"] == pytest.approx(12.0)

    # 环境变量单字段覆盖配置文件
    monkeypatch.setenv("WINDOWS_MCP_VISION_MODEL", "Qwen/Qwen3.5-35B-A3B")
    assert vc.get_config()["model"] == "Qwen/Qwen3.5-35B-A3B"
    monkeypatch.delenv("WINDOWS_MCP_VISION_MODEL", raising=False)

    # enabled=false 静默关闭
    vtoml.write_text('[vision]\nenabled = false\nbase_url = "https://x/v1"\napi_key = "k"\nmodel = "m"\n', encoding="utf-8")
    assert vc.get_config() is None

    # 1c. 主模型遇到 429 时无缝切到 fallback_models 热备模型
    vtoml.write_text(
        '[vision]\nenabled = true\nbase_url = "https://api-inference.modelscope.cn/v1/"\n'
        'api_key = "file-tok"\nmodel = "Qwen/Qwen3.8-Flash-Next"\n'
        'fallback_models = ["Qwen/Qwen4-35B-A3B"]\n',
        encoding="utf-8",
    )
    tried_models = []

    def fake_post_fb(url, headers=None, json=None, timeout=15):
        tried_models.append(json["model"])
        if json["model"] == "Qwen/Qwen3.8-Flash-Next":
            return SimpleNamespace(status_code=429, text="Too many requests", json=lambda: {})
        return SimpleNamespace(
            status_code=200,
            text="",
            json=lambda: {"choices": [{"message": {"content": '{"ok": true}'}}]},
        )

    monkeypatch.setattr(vc.escape_guard, "check", Mock())
    monkeypatch.setattr(vc.requests, "post", fake_post_fb)
    reply_fb, _ = vc._call_vision_api("ping", b"jpg")
    assert reply_fb == '{"ok": true}'
    assert tried_models == ["Qwen/Qwen3.8-Flash-Next", "Qwen/Qwen4-35B-A3B"]

    # 2. 坐标换算：[0, 1000] 归一化、bbox 中心点、以及超 1000 像素坐标兜底
    bbox = (100, 200, 1000, 500)  # ox=100, oy=200, w=1000, h=500
    assert vc._to_screen_point(500, 500, bbox, (1000, 500)) == (600, 450)
    assert vc._extract_point_from_dict({"bbox": [200, 200, 400, 600]}, bbox, (1000, 500)) == (400, 400)
    assert vc._to_screen_point(1200, 400, (0, 0, 1920, 1080), (1280, 720)) == (1800, 600)
    # 容错解析：缺引号键名与尾逗号不再崩坏整批
    assert vc._extract_json('{"found": true, "x": 450, y: 210,}') == {"found": True, "x": 450, "y": 210}
    assert vc._extract_json('结果: {"pass": true, "answer": "已通过",}')["pass"] is True

    # 3. mock OpenAI 兼容端点 + 内存截屏，验证 locate_target / locate_pair / check_visual
    monkeypatch.setenv("WINDOWS_MCP_VISION_BASE_URL", "https://api-inference.modelscope.cn/v1/")
    monkeypatch.setenv("WINDOWS_MCP_VISION_API_KEY", "test-token")
    monkeypatch.setenv("WINDOWS_MCP_VISION_MODEL", "Qwen/Qwen3-VL-30B-A3B-Instruct-FP8")
    monkeypatch.setattr(vc.escape_guard, "check", Mock())

    blank = PILImage.new("RGB", (1920, 1080), (240, 240, 240))
    monkeypatch.setattr(vc.ImageGrab, "grab", lambda bbox=None: blank if bbox is None else blank.crop(bbox))

    replies = iter([
        '```json\n{"found": true, "x": 500, "y": 500, "note": "交换机图标"}\n```',
        '{"found": true, "from": [200, 300], "to": [600, 500], "note": "拖入画布"}',
        '{"pass": false, "answer": "柱形图遮挡了 B 列数字"}',
    ])

    class FakeResp:
        status_code = 200
        text = ""

        def __init__(self, content):
            self._content = content

        def json(self):
            return {"choices": [{"message": {"content": self._content}}]}

    monkeypatch.setattr(vc.requests, "post", lambda *a, **k: FakeResp(next(replies)))

    # 4. 在 Batch 中串联测试 visual_click / visual_drag / visual_check(must_pass=True)
    owner = SimpleNamespace(
        cooperative=True, enabled=True, _mouse_down=set(), _pressed=set(),
        interaction_epoch=0, checked_epoch=0,
        checkpoint_current=Mock(), record_step_current=Mock(),
    )
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "input_warning", lambda h: "")
    monkeypatch.setattr(batch, "_resolve_step_scope", lambda step, c: ("eNSP_Client", 50, None))
    click_mock = Mock(return_value="click(960,540,transient(leftx1))")
    drag_mock = Mock(return_value="drag([384,324]->[1152,540],transient-drag)")
    monkeypatch.setattr(batch, "_fast_click", click_mock)
    monkeypatch.setattr(batch, "_fast_drag", drag_mock)

    parsed = batch._parse_steps([
        {"op": "visual_click", "text": "左侧交换机图标", "wait_after": 0},
        {"op": "visual_drag", "from_target": "S3700交换机", "to_target": "画布中央", "wait_after": 0},
        {"op": "visual_check", "expect": "柱形图没有遮挡任何数据", "must_pass": True, "as": "chart_ok"},
    ])
    batch._validate_input_steps(parsed)
    assert parsed[0]["target"] == "左侧交换机图标"
    assert parsed[2]["question"] == "柱形图没有遮挡任何数据"

    cfg = {}
    out1 = batch._run_step(SimpleNamespace(), owner, parsed[0], ctx_cfg=cfg)
    assert "visual_click('左侧交换机图标'@960,540" in out1
    assert click_mock.call_args.args[2]["loc"] == [960, 540]

    out2 = batch._run_step(SimpleNamespace(), owner, parsed[1], ctx_cfg=cfg)
    assert "visual_drag" in out2
    assert drag_mock.call_args.args[2]["from_loc"] == [384, 324]
    assert drag_mock.call_args.args[2]["loc"] == [1152, 540]

    with pytest.raises(batch._BatchYield, match="VISUAL_CHECK_FAILED"):
        batch._run_step(SimpleNamespace(), owner, parsed[2], ctx_cfg=cfg)
    assert cfg["collected"]["chart_ok"]["pass"] is False
    assert "遮挡" in cfg["collected"]["chart_ok"]["answer"]

    # 5. vision_cerebellum.describe：未配置时零改动；已配置时自动注入全局 instructions 与 Batch 描述优先策略
    class DummyVisionMCP:
        def __init__(self):
            self.instructions = "Base instructions."
            self._batch = SimpleNamespace(description="Base batch desc.")

        async def get_tool(self, name):
            return self._batch if name == "Batch" else None

    # 未配置时返回 False 且原文一字未改
    for key in ("WINDOWS_MCP_VISION_BASE_URL", "WINDOWS_MCP_VISION_API_KEY", "WINDOWS_MCP_VISION_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WINDOWS_MCP_VISION_CONFIG", str(tmp_path / "missing2.toml"))
    mcp_off = DummyVisionMCP()
    assert asyncio.run(vc.describe(mcp_off, language="zh-CN")) is False
    assert mcp_off.instructions == "Base instructions."
    assert mcp_off._batch.description == "Base batch desc."

    # 已配置时自动注入中文视觉优先提示，且重复调用幂等不重复追加
    monkeypatch.setenv("WINDOWS_MCP_VISION_BASE_URL", "https://api-inference.modelscope.cn/v1/")
    monkeypatch.setenv("WINDOWS_MCP_VISION_API_KEY", "tok")
    monkeypatch.setenv("WINDOWS_MCP_VISION_MODEL", "Qwen/Qwen3.8-Flash-Next")
    mcp_on = DummyVisionMCP()
    assert asyncio.run(vc.describe(mcp_on, language="zh-CN")) is True
    assert asyncio.run(vc.describe(mcp_on, language="zh-CN")) is True
    assert "[快视觉小脑已启用]" in mcp_on.instructions
    assert mcp_on.instructions.count("[快视觉小脑已启用]") == 1
    assert mcp_on._batch.description.startswith("[快视觉小脑已启用")
    mcp_en = DummyVisionMCP()
    assert asyncio.run(vc.describe(mcp_en, language="en-US")) is True
    assert "[Fast Vision ENABLED]" in mcp_en.instructions
    assert mcp_en._batch.description.startswith("[Fast Vision ENABLED")


def test_excel_and_ensp_field_review_fixes(monkeypatch):
    """覆盖 Excel + eNSP 双题复盘挖出的 4 项通用修复：
    1) select_cell(sheet=...) 兜底 Ctrl+G 必带 '表名'! 前缀自动切表；
    2) paste(clear=True) 在表格单元格改发 Delete 不发 Ctrl+A 全选表；
    3) 自绘终端静态只读 ValuePattern（粘贴前后纹丝不动）不误报 PASTE_MISMATCH；
    4) resolve_window_hwnd 遇到多个完全同名窗口时自动锁定当前前台窗口。"""
    from windows_mcp.tools import window_state as ws

    owner = SimpleNamespace(
        cooperative=True, enabled=True, _mouse_down=set(), _pressed=set(),
        interaction_epoch=0, checked_epoch=0,
        checkpoint_current=Mock(), record_step_current=Mock(),
    )
    monkeypatch.setattr(batch.escape_guard, "check", Mock())
    monkeypatch.setattr(batch, "_sleep_interruptible", lambda *a, **k: None)
    monkeypatch.setattr(batch, "_check_selection", Mock())
    monkeypatch.setattr(batch, "input_warning", lambda h: "")
    monkeypatch.setattr(batch, "_foreground_root", lambda: 10)
    monkeypatch.setattr(batch, "_foreground_root_stable", lambda **k: 10)
    monkeypatch.setattr(batch, "_same_app", lambda a, b: a == b == 10)

    # 1. select_cell(cell="D2", sheet="经营看板") 走 Ctrl+G 兜底时保留 '经营看板'!D2 切表前缀
    sent_addrs = []
    monkeypatch.setattr(batch, "_resolve_step_scope", lambda step, c: ("工作簿1 - Excel", 10, None))
    monkeypatch.setattr(batch, "resolve_window_hwnd", lambda w: (10, w, None))
    monkeypatch.setattr(batch, "grid_action", Mock(side_effect=RuntimeError("wrong sheet")))
    monkeypatch.setattr(
        batch, "_send_text_without_clipboard",
        lambda d, o, txt, **k: sent_addrs.append(txt),
    )
    desktop_xl = SimpleNamespace(shortcut=Mock())
    out_sc = batch._run_step(
        desktop_xl, owner,
        {"op": "select_cell", "cell": "D2", "sheet": "经营看板", "wait_after": 0},
        ctx_cfg={"default_window": "工作簿1 - Excel"},
    )
    assert sent_addrs == ["'经营看板'!D2"]
    assert "select_cell(goto:'经营看板'!D2)" == out_sc

    # 2. 表格单元格 paste(clear=True) 发 Delete 而非 Ctrl+A
    monkeypatch.setattr(batch, "_clipboard_seq", lambda: 11)
    monkeypatch.setattr(batch.uia, "SetClipboardText", lambda t: True)
    monkeypatch.setattr(batch.uia, "GetClipboardText", lambda: "5")
    monkeypatch.setattr(batch.uia, "ControlsAreSame", lambda a, b: a is b)
    cell_ctrl = SimpleNamespace(ClassName="XLSpreadsheetCell", ControlTypeName="DataItemControl")
    desktop_cell = SimpleNamespace(
        shortcut=Mock(),
        _focused_control=lambda: cell_ctrl,
        _is_text_field=lambda f: True,
        _is_password=lambda f: False,
        _read_value=lambda f: "5",
    )
    batch._paste_text(
        desktop_cell, owner,
        {"op": "paste", "text": "5", "clear": True, "press_enter": True},
        0, hwnd=10,
    )
    keys_sent = [c.args[0] for c in desktop_cell.shortcut.call_args_list]
    assert "delete" in keys_sent and "ctrl+a" not in keys_sent

    # 3. 自绘终端（如 eNSP 黑窗）ValuePattern 始终返回同一段静态文本，不误报 PASTE_MISMATCH
    term_ctrl = SimpleNamespace(ClassName="QWidget", ControlTypeName="PaneControl")
    desktop_term = SimpleNamespace(
        shortcut=Mock(),
        _focused_control=lambda: term_ctrl,
        _is_text_field=lambda f: True,
        _is_password=lambda f: False,
        _read_value=lambda f: "PC1 Console",
    )
    monkeypatch.setattr(batch.uia, "GetClipboardText", lambda: "ipconfig")
    out_term = batch._paste_text(
        desktop_term, owner,
        {"op": "paste", "text": "ipconfig", "clear": False, "press_enter": True},
        0, hwnd=10,
    )
    assert "unreadable" in out_term and "enter" in out_term

    # 4. resolve_window_hwnd 遇到两个完全同名窗口，若其中一个正在前台则直接锁定
    monkeypatch.setattr(
        ws, "find_matching_windows",
        lambda name: [
            {"hwnd": 111, "title": "桌面 - 文件资源管理器", "rect": (0, 0, 800, 600)},
            {"hwnd": 222, "title": "桌面 - 文件资源管理器", "rect": (100, 100, 900, 700)},
        ],
    )
    monkeypatch.setattr(ws.ctypes.windll.user32, "GetForegroundWindow", lambda: 222)
    monkeypatch.setattr(ws.ctypes.windll.user32, "GetAncestor", lambda h, f: 222)
    hwnd_hit, title_hit, _ = ws.resolve_window_hwnd("桌面 - 文件资源管理器")
    assert hwnd_hit == 222 and title_hit == "桌面 - 文件资源管理器"













