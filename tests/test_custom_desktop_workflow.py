"""Exercise the desktop workflow with fake UIA targets and no physical input."""

from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from windows_mcp.tools import batch, window_state as state


class Element:
    def __init__(self, name, rid, x=10, parent=None, kind="Button"):
        self.Name = name
        self.ControlTypeName = kind + "Control"
        self.IsEnabled = True
        self.IsOffscreen = False
        self.BoundingRectangle = SimpleNamespace(left=x, right=x+20, top=20, bottom=40)
        self.GetRuntimeId = lambda: rid
        self.GetParentControl = lambda: parent
        self.GetChildren = lambda: []


@pytest.fixture
def scene(monkeypatch):
    root = Element("app", [1], kind="Window")
    app = Element("Save", [2])
    root.GetChildren = lambda: [app]
    fg = Mock(return_value=12)
    api = SimpleNamespace(windll=SimpleNamespace(user32=SimpleNamespace(GetForegroundWindow=fg)))
    for module in (batch, state):
        monkeypatch.setattr(module, "ctypes", api)
        monkeypatch.setattr(module, "escape_guard", Mock(is_aborted=Mock(return_value=False)))
        monkeypatch.setattr(module, "input_warning", lambda hwnd: "")
        monkeypatch.setattr(module, "resolve_window_hwnd", lambda title: (12, "app", None))
        monkeypatch.setattr(module, "get_window_capture_region", lambda title: None)
    for name in ("_LAST_ELEMENTS", "_LAST_REVS", "_LAST_SNAPSHOTS"):
        monkeypatch.setattr(state, name, {})
    monkeypatch.setattr(state, "_LAST_HWND", None)
    monkeypatch.setattr(state, "_REV_SEQ", 0)
    monkeypatch.setattr(state.uia, "ControlFromHandle", lambda hwnd: root)
    point = Mock(return_value=app)
    monkeypatch.setattr(state.uia, "ControlFromPoint", point)
    monkeypatch.setattr(batch, "_fast_click", Mock())
    monkeypatch.setattr(batch, "uia_action_by_point", Mock())
    monkeypatch.setattr(batch, "_sleep_interruptible", Mock())
    monkeypatch.setattr(batch.uia, "GetClipboardText", lambda: "before")
    monkeypatch.setattr(batch.uia, "SetClipboardText", Mock())
    monkeypatch.setattr(batch, "_clipboard_seq", Mock(return_value=10))
    monkeypatch.setattr(batch.uia, "ControlsAreSame", lambda a, b: a is b)
    desktop = Mock()
    desktop._focused_control.return_value = app
    desktop._is_text_field.return_value = True
    desktop._is_password.return_value = False
    desktop._read_value.return_value = "new"
    state.capture_window_state_text()
    return SimpleNamespace(root=root, app=app, point=point, fg=fg, desktop=desktop)


def test_diff_surfaces_reordered_and_moved_targets(scene):
    second = Element("Back", [3], x=40)
    scene.root.GetChildren = lambda: [scene.app, second]
    state.capture_window_state_text()
    scene.root.GetChildren = lambda: [second, scene.app]
    text = state.capture_window_state_text()[0]
    assert "~ [#0] Button 'Back'" in text and "~ [#1] Button 'Save'" in text
    scene.app.BoundingRectangle.left += 6
    assert "~ [#1] Button 'Save' (23,30)" in state.capture_window_state_text()[0]
    assert "Diff=无变化" in state.capture_window_state_text()[0]


@pytest.mark.parametrize("op", ["click_idx", "set_value"])
def test_page_change_without_snapshot_blocks_wrong_control(scene, op):
    scene.point.return_value = Element("Save", [9])
    step = {"op": op, "index": 0, "rev": 1, "value": "new"}
    with pytest.raises(batch._BatchYield, match="STALE_INDEX"):
        batch._run_step(scene.desktop, Mock(), step)
    batch._fast_click.assert_not_called()
    batch.uia_action_by_point.assert_not_called()
    assert "skipped" in batch._run_step(scene.desktop, Mock(), dict(step, optional=True))


def test_live_hit_test_checks_child_and_actual_offset(scene):
    scene.point.return_value = Element("label", [5], parent=scene.app, kind="Text")
    batch._run_step(scene.desktop, Mock(), {"op": "click_idx", "index": 0, "dx": 2, "dy": -1})
    scene.point.assert_called_once_with(22, 29)
    assert batch._fast_click.call_args.args[2]["loc"] == [22, 29]


def test_old_revision_foreign_window_and_mid_call_focus_change(scene):
    assert state.get_cached_element(0, rev=0) is None
    scene.fg.return_value = 99
    assert state.get_cached_element(0) is None
    scene.point.assert_not_called()
    scene.fg.side_effect = [12, 99]
    assert state.get_cached_element(0) is None


def test_unknown_identity_or_disabled_control_fails_closed(scene):
    scene.point.side_effect = OSError("UIA unavailable")
    assert state.get_cached_element(0) is None
    scene.point.side_effect = None
    scene.app.IsEnabled = False
    assert state.get_cached_element(0) is None


def test_provider_without_runtime_ids_checks_geometry(scene):
    scene.app.GetRuntimeId = lambda: None
    state.capture_window_state_text()
    assert state.get_cached_element(0) is not None
    scene.point.return_value = Element("Save", None, x=50)
    assert state.get_cached_element(0) is None


def test_preflight_rejects_missing_location_in_nested_branch():
    steps = [{"op": "click", "loc": [0, 2]},
             {"op": "if_text", "then": [{"action": "type", "text": "hello"}]}]
    with pytest.raises(ValueError, match="loc=.*paste"):
        batch._validate_input_steps(steps)
    batch._validate_input_steps([{"op": "paste", "text": "hello", "clear": True}])


@pytest.mark.parametrize("bad", [True, 2.5, -1, "bad"])
def test_invalid_revision_never_becomes_unversioned(bad):
    with pytest.raises(ValueError, match="rev"):
        batch._validate_input_steps([{"op": "click_idx", "index": 0, "rev": bad}])


def replace(scene, text="new"):
    step = {"op": "paste", "text": text, "clear": True, "press_enter": True}
    return batch._run_step(scene.desktop, Mock(), step)


def test_replacement_waits_for_update_without_replaying_input(scene):
    scene.desktop._read_value.side_effect = ["old", "a\r\nb"]
    assert ",verified" in replace(scene, "a\nb")
    assert scene.desktop.shortcut.call_args_list == [call("ctrl+a"), call("ctrl+v"), call("enter")]
    assert batch.uia.SetClipboardText.call_args_list == [call("a\nb"), call("before")]


def test_accidental_append_blocks_enter_and_hides_field_contents(scene):
    scene.desktop._read_value.return_value = "private-new"
    with pytest.raises(batch._BatchYield, match="PASTE_MISMATCH") as exc:
        replace(scene)
    assert "private" not in str(exc.value)
    assert scene.desktop.shortcut.call_args_list == [call("ctrl+a"), call("ctrl+v")]
    assert batch.uia.SetClipboardText.call_args == call("before")


def test_clipboard_changed_externally_is_not_pasted_or_overwritten(scene):
    batch._clipboard_seq.side_effect = [10, 11, 11]
    with pytest.raises(batch._BatchYield, match="CLIPBOARD_CHANGED"):
        replace(scene)
    scene.desktop.shortcut.assert_called_once_with("ctrl+a")
    batch.uia.SetClipboardText.assert_called_once_with("new")


def test_focus_change_within_window_prevents_paste(scene):
    scene.desktop._focused_control.side_effect = [scene.app, scene.app, Element("other", [4])]
    with pytest.raises(batch._BatchYield, match="FOCUS_CHANGED"):
        replace(scene)
    scene.desktop.shortcut.assert_called_once_with("ctrl+a")


def test_password_field_is_never_read(scene):
    scene.desktop._is_password.return_value = True
    with pytest.raises(batch._BatchYield, match="PASTE_UNVERIFIED"):
        replace(scene)
    scene.desktop._read_value.assert_not_called()
    assert call("enter") not in scene.desktop.shortcut.call_args_list


def test_unreadable_field_without_submit_reports_unverified(scene):
    scene.desktop._read_value.return_value = None
    step = {"op": "paste", "text": "hello", "clear": True}
    assert ",unverified" in batch._run_step(scene.desktop, Mock(), step)


@pytest.fixture
def run_batch(scene, monkeypatch):
    # Exercise the real registered implementation, without the analytics decorator.
    import inspect

    server = Mock()
    server.tool.return_value = lambda fn: setattr(server, "execute", inspect.unwrap(fn))
    monkeypatch.setattr(batch, "get_controller", Mock(return_value=Mock()))
    batch.escape_guard.reset.return_value = False
    batch.register(server, get_desktop=lambda: scene.desktop, get_analytics=lambda: None)
    return server.execute


def test_bad_type_prevents_the_first_click(scene, run_batch):
    steps = [{"op": "click", "loc": [5, 5]}, {"op": "type", "text": "hello"}]
    with pytest.raises(ValueError, match="loc"):
        run_batch(steps=steps)
    batch._fast_click.assert_not_called()


def test_stale_index_yields_full_state_even_if_errors_are_ignored(scene, run_batch):
    scene.point.return_value = Element("Other", [42])
    steps = [{"op": "click_idx", "index": 0}, {"op": "shortcut", "shortcut": "enter"}]
    result = run_batch(steps=steps, stop_on_error=False)
    assert "[STALE_INDEX]" in result and "Full (" in result and "rev=2" in result
    scene.desktop.shortcut.assert_not_called()


def test_new_focus_stops_input_after_paste(scene):
    scene.fg.side_effect = [12, 12, 12, 12, 99]
    with pytest.raises(batch._BatchYield, match="FOCUS_CHANGED"):
        replace(scene)
    assert scene.desktop.shortcut.call_args_list == [call("ctrl+a"), call("ctrl+v")]


def test_sheet_one_clipboard_operation(scene, monkeypatch):
    sheet = Mock(return_value=20)
    monkeypatch.setattr(batch, "worksheet", sheet)
    arg = {"op": "paste_grid", "window": "book", "rows": [["Item", "Qty"], ["P", "=2*4"]]}
    expected = {"A1":"Item", "B1":"Qty", "A2":"P", "B2":"=2*4"}
    probe = Mock(side_effect=[
        ("Sheet1", expected, dict.fromkeys(expected, "")),
        ("Sheet1", dict.fromkeys(expected, "")),
        ("Sheet1", {**expected, "B2":"8"}),
    ])
    monkeypatch.setattr(batch, "grid_action", probe)
    batch._validate_input_steps([arg])
    result = batch._run_step(scene.desktop, Mock(), arg)
    assert "2x2,sent,display=4/4,formula_results_changed=1" in result and sheet.call_count >= 3
    assert probe.call_count == 3
    assert batch.uia.SetClipboardText.call_args_list[0] == call("Item\tQty\r\nP\t=2*4")
    scene.desktop.shortcut.assert_called_once_with("ctrl+v")
    scene.desktop.click.assert_not_called()


@pytest.mark.parametrize("rows", [[], ["a"], [[None], [1, 2]], [[1, "two\tcolumns"]],
                                  [[float("nan")]], [[True]], [[{}]], [["a\nb"]], [[1]*257]])
def test_invalid_grid_preflight(rows):
    with pytest.raises(ValueError):
        batch._validate_input_steps([{"op": "click"}, {"op": "paste_grid", "rows": rows}])


def test_changed_sheet_stops_paste(scene, monkeypatch):
    monkeypatch.setattr(batch, "worksheet", Mock(side_effect=[4, 4, 5]))
    monkeypatch.setattr(batch, "grid_action", Mock(return_value=("Sheet1", {"A1": 1}, {"A1": ""})))
    with pytest.raises(batch._BatchYield, match="FOCUS_CHANGED"):
        batch._run_step(scene.desktop, Mock(), {"op": "paste_grid", "window": "book", "rows": [[1]]})
    scene.desktop.shortcut.assert_not_called()


def test_virtual_single_action_never_warps_or_retries(scene, monkeypatch):
    import win32gui
    for name, value in [("GetForegroundWindow", 12), ("WindowFromPoint", 30),
                        ("GetAncestor", 12), ("IsWindowEnabled", True)]:
        monkeypatch.setattr(win32gui, name, Mock(return_value=value))
    monkeypatch.setattr(batch.uia, "AbsoluteMouseEvent", Mock())
    action = Mock(return_value=True)
    scene.app.GetInvokePattern = lambda: SimpleNamespace(Invoke=action)
    assert batch._virtual_click(Mock(), 20, 30, 12) == "Invoke"
    action.assert_called_once_with(waitTime=0)
    action.return_value = False
    with pytest.raises(batch._BatchYield, match="ACTION_UNCERTAIN"):
        batch._virtual_click(Mock(), 20, 30, 12)
    assert action.call_count == 2
    batch.uia.AbsoluteMouseEvent.assert_not_called()
    monkeypatch.setattr(win32gui, "GetAncestor", lambda *a: 13)
    with pytest.raises(batch._BatchYield, match="FOCUS_CHANGED"):
        batch._virtual_click(Mock(), 20, 30, 12)
    assert action.call_count == 2


def test_flight_retarget_and_pulse_once():
    flight = batch.activity.Flight()
    assert flight.frame(0, (0, 0), (500, 0), 1) == ((0, 0), False)
    assert flight.frame(.08, (1, 1), (500, 0), 1) == ((250, 0), False)
    assert flight.frame(.08, (1, 1), (400, 200), 2) == ((250, 0), False)
    assert flight.frame(.3, (0, 0), (400, 200), 2) == ((400, 200), True)
    assert flight.frame(.4, (0, 0), (400, 200), 2) == ((400, 200), False)


@pytest.mark.parametrize("shared", [False, True])
def test_cooperative_motion_never_revokes(monkeypatch, shared):
    from windows_mcp.desktop import control_hooks as hooks
    owner = Mock(cooperative=True, _suppress=True, _fast_takeover=False)
    monkeypatch.setattr(hooks, "_read_raw_mouse", lambda _: (1, 11, 2))
    monkeypatch.setattr(batch.activity, "_system", shared)
    hooks.raw_input(owner, 1)
    assert owner._suppress and not owner._fast_takeover
    owner._queue.assert_not_called()
    owner.input_ledger.block_new.assert_not_called()


def test_progress_never_echoes_fields_or_closed_worker(monkeypatch):
    from windows_mcp.desktop.control_context import current_request_closed
    import threading
    activity = batch.activity
    monkeypatch.setattr(activity, "ENABLED", True)
    for key in ("_task", "_start", "_point", "_step", "_system", "_label", "_sequence"):
        monkeypatch.setattr(activity, key, getattr(activity, key))
    request = threading.Event()
    token = current_request_closed.set(request)
    try:
        activity.begin(request, "Batch", {"steps": [{"text": "secret"}], "progress": "核对\n数字"})
        activity.update("paste_grid", 3, 5, hit={"x": 100, "y": 99})
        state = activity.view()
        assert "secret" not in str(state) and state[1] == "核对数字" and "3/5" in state[2]
        activity.finish(request)
        activity.update(hit={"x": 400, "y": 400})
        assert activity.view()[-1] == (100, 99)
    finally:
        current_request_closed.reset(token)


def test_native_child_keeps_root_but_modal_does_not(scene):
    batch.ctypes.windll.user32.GetAncestor = Mock(return_value=12)
    scene.fg.return_value = 15
    assert batch._foreground_root() == 12
    batch.ctypes.windll.user32.GetAncestor.return_value = 21
    assert batch._foreground_root() != 12


def test_compact_cooperative_hud(monkeypatch):
    from windows_mcp.desktop import activity, control_overlay_art as art
    monkeypatch.setattr(activity, "ENABLED", True)
    state = ("AI 正在操作", "本批任务" * 8, "15/25  控件操作", 23, 1, (400, 200))
    assert activity.banner(396, state).size == (396, 36)
    assert len(art._cursor_bitmap((40, 115, 230))) == art._CURSOR_SIZE ** 2 * 4
    assert len(art._ripple_frames((40, 115, 230))) == art._RIPPLE_FRAMES


@pytest.fixture
def cooperative(monkeypatch):
    from windows_mcp.desktop import control_hooks as hooks
    from windows_mcp.desktop.control import ControlCoordinator
    api = Mock()
    api.CallNextHookEx.return_value = 0
    monkeypatch.setattr(hooks, "_user32", api)
    owner = ControlCoordinator()
    owner.cooperative = True
    owner._state = "ai"
    owner._suppress = owner._visual_armed = True
    owner._queue = Mock()
    owner.input_ledger = Mock()
    owner._fail_open = Mock()
    yield owner
    owner._fail_open.assert_not_called()


@pytest.mark.parametrize("message", [0x200, 0x201, 0x202, 0x204, 0x205, 0x207, 0x208, 0x20A, 0x20E])
def test_cooperative_mouse_passthrough(cooperative, message):
    import ctypes
    from windows_mcp.desktop import control_hooks as hooks
    owner = cooperative
    event = hooks._MouseHookData()
    event.flags = 1
    assert hooks.physical_mouse(owner, 0, message, ctypes.addressof(event)) == 0
    assert owner.interaction_epoch == 0
    event.flags = 0
    assert hooks.physical_mouse(owner, 0, message, ctypes.addressof(event)) == 0
    assert owner._suppress and not owner._fast_takeover
    assert owner._last_physical_event == 0 and not owner._blocking_hold()
    assert owner.interaction_epoch == int(message in (0x201, 0x204, 0x207, 0x20A, 0x20E))
    owner._queue.assert_not_called()
    owner.input_ledger.block_new.assert_not_called()
    assert owner.status()["state"] == "ai"
    token = owner.begin_call("Batch")
    owner.checkpoint(token)
    owner.end_call(token)


def test_only_physical_escape_preempts(cooperative, monkeypatch):
    import ctypes
    import threading
    from windows_mcp.desktop import control_hooks as hooks
    from windows_mcp.desktop.control import ControlBlocked
    from windows_mcp.desktop.control_context import current_request_closed
    from windows_mcp.desktop.text_finder import EscapeGuard
    activity = batch.activity
    request = threading.Event()
    monkeypatch.setattr(activity, "ENABLED", True)
    monkeypatch.setattr(activity, "_task", request)
    monkeypatch.setattr(activity, "_escaped_request", None)
    marker = current_request_closed.set(request)
    owner = cooperative
    event = hooks._KeyHookData()

    def key(code, flags=0, message=0x100):
        event.vkCode, event.flags = code, flags
        assert hooks.physical_key(owner, 0, message, ctypes.addressof(event)) == 0

    try:
        guard = EscapeGuard()
        guard._user32 = Mock()
        guard._user32.GetAsyncKeyState.return_value = 0x8001
        assert not guard.reset()
        for vk in (0x41, 0x10, 0x11, 0x12, 0x08):
            key(vk)
        key(0x1B, flags=0x10)
        assert not guard.pressed() and owner._suppress and not owner._blocking_hold()
        owner._queue.assert_not_called()
        guard.mark_ai_esc()
        key(0x1B)
        assert owner._fast_takeover and owner._blocking_hold() and guard.pressed()
        owner.input_ledger.block_new.assert_called_once()
        owner._queue.assert_any_call(("hotkey",))
        with pytest.raises(ControlBlocked):
            owner.checkpoint(owner._generation)
        key(0x1B, message=0x101)
        assert not owner._blocking_hold()
        assert guard.pressed()
    finally:
        current_request_closed.reset(marker)


def test_lost_window_returns_continuation_not_foreground(scene, run_batch, monkeypatch):
    owner = batch.get_controller()
    owner.cooperative = owner.enabled = True
    owner.checked_epoch = owner.interaction_epoch = 0
    scene.fg.return_value = 99
    monkeypatch.setattr(batch, "find_matching_windows", lambda name: [{"hwnd": 12}])
    capture = Mock(return_value=("fresh target", 12, None))
    monkeypatch.setattr(batch, "capture_window_state_text", capture)
    result = run_batch(window="book", steps=[{"op": "shortcut", "shortcut": "ctrl+v"}],
                       screenshot_after=True, stop_on_error=False)
    assert "[AUTO_RECOVER]" in result and "step=1/1" in result and "fresh target" in result
    assert "CONTROL_PREEMPTED" not in result
    capture.assert_called_once_with("book", diff=False, max_nodes=90)
    scene.desktop.shortcut.assert_not_called()


def test_same_window_selection_recheck_no_replay(scene, run_batch):
    owner = batch.get_controller()
    owner.cooperative = owner.enabled = True
    owner._mouse_down, owner._pressed = set(), set()
    owner.checked_epoch = 0
    owner.interaction_epoch = 1
    result = run_batch(steps=[{"op": "paste", "text": "private"}])
    assert "[AUTO_RECOVER]" in result and "private" not in result
    assert owner.checked_epoch == 1
    scene.desktop.shortcut.assert_not_called()
    batch.uia.SetClipboardText.assert_not_called()
    result = run_batch(steps=[{"op": "paste", "text": "new"}])
    assert "paste(len=3" in result
    scene.desktop.shortcut.assert_called_once_with("ctrl+v")


def test_cooperative_idle_release():
    from windows_mcp.desktop.control import ControlCoordinator
    owner = ControlCoordinator()
    owner.cooperative = True
    owner._state = "ai"
    owner._last_end = 100
    assert not owner._tick_locked(111)
    owner._active_calls = 1
    assert not owner._tick_locked(113)
    owner._active_calls = 0
    assert owner._tick_locked(114) and owner._state == "ready"


def test_recheck_between_steps_never_clicks_a_new_target(scene, run_batch):
    owner = batch.get_controller()
    owner.cooperative = owner.enabled = True
    owner._pressed, owner._mouse_down = set(), set()
    owner.checked_epoch = owner.interaction_epoch = 0
    scene.desktop.shortcut.side_effect = lambda _: setattr(owner, "interaction_epoch", 1)
    result = run_batch(steps=[{"op": "shortcut", "shortcut": "ctrl+b"},
                              {"op": "click", "loc": [80, 60]}])
    assert "[AUTO_RECOVER]" in result and "step=2/2" in result and "1. shortcut" in result
    scene.desktop.shortcut.assert_called_once_with("ctrl+b")
    batch._fast_click.assert_not_called()

def test_app_identity_excludes_chat_and_keeps_multiple_workbooks(monkeypatch):
    from windows_mcp.desktop import window_identity as ident
    apps = {1: ("Chrome_WidgetWin_1", "client.exe"), 2: ("XLMAIN", "EXCEL.EXE"),
            3: ("XLMAIN", "editor.exe"), 4: ("XLMAIN", "excel.exe")}
    monkeypatch.setattr(ident.win32gui, "GetClassName", lambda h: apps[h][0])
    monkeypatch.setattr(ident.win32process, "GetWindowThreadProcessId", lambda h: (1, h))
    monkeypatch.setattr(ident.psutil, "Process", lambda p: SimpleNamespace(name=lambda: apps[p][1]))
    chat = {"title": "Excel sales — DeepSeek Harness", "hwnd": 1}
    book = {"title": "Budget - Excel", "hwnd": 2}
    fake = {"title": "Excel", "hwnd": 3}
    second = {"title": "Excel", "hwnd": 4}
    assert state._best_matches([chat, fake], ["excel"]) == []
    assert state._best_matches([chat, book, fake], ["excel"]) == [book]
    assert state._best_matches([chat, book, second], ["excel.exe"]) == [book, second]
    assert state._best_matches([chat], ["deepseek harness"]) == [chat]


def test_canonical_app_ignores_wrong_process_in_service(monkeypatch):
    from windows_mcp.desktop import service, window_identity
    desktop = service.Desktop.__new__(service.Desktop)
    desktop.get_windows = lambda: ([SimpleNamespace(name="Excel", handle=81)], set())
    monkeypatch.setattr(window_identity, "matches_application", lambda *a: False)
    assert desktop._find_window_by_name("Excel", refresh_state=True)[0] is None


def test_ensure_uses_resolved_handle_not_fuzzy_title(scene, monkeypatch):
    monkeypatch.setattr(batch, "find_matching_windows", lambda _: [{"hwnd": 12, "title": "book"}])
    scene.fg.side_effect = [15, 12, 12]
    batch._run_step(scene.desktop, Mock(), {"op": "ensure_window", "name": "Excel"})
    scene.desktop.bring_window_to_top.assert_called_once_with(12)
    scene.desktop.app.assert_not_called()


@pytest.mark.parametrize("cell", ["A0", " X1", "XFE1", "Z1048577", "C2:D3", "=A2", None, "A2!B3"])
def test_malformed_cell_rejected_before_input(cell, run_batch):
    with pytest.raises(ValueError, match="Excel|单元格"):
        run_batch(steps=[{"op":"click", "loc":[5, 6]}, {"op":"select_cell", "cell":cell}])
    batch._fast_click.assert_not_called()


def test_read_cells_limits_and_bounds():
    from windows_mcp.tools.grid import address
    assert address("xfd1048576") == (1048576, 16384)
    for step in ({"op":"read_cells", "cells":["A1"] * 17},
                 {"op":"paste_grid", "start":"XFD1", "rows":[[1,2]]},
                 {"op":"read_cells", "cells":[]}, {"op":"select_cell","cell":"A1","sheet":""}):
        with pytest.raises(ValueError):
            batch._validate_input_steps([step])


def test_visible_viewport_uses_live_pane_and_verifies_address(monkeypatch):
    import win32process
    from windows_mcp.tools import grid
    from windows_mcp.uia.enums import PatternId as P
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda h: (1, 99))
    monkeypatch.setattr(grid, "worksheet", lambda h: 8)
    outer = SimpleNamespace(ClassName="ExcelGrid", Name="Sheet1")
    pane = SimpleNamespace(ClassName="", AutomationId="Report", GetParentControl=lambda: outer)
    plane = SimpleNamespace(RowCount=10, ColumnCount=7, GetItem=Mock())
    parent = SimpleNamespace(ClassName="XLSpreadsheetGrid", GetParentControl=lambda: pane,
                             GetPattern=lambda _: plane)
    focus = SimpleNamespace(Name="AA103", ClassName="XLSpreadsheetCell", ProcessId=99,
                            GetPattern=lambda _: SimpleNamespace(Row=3, Column=2),
                            GetParentControl=lambda: parent)
    monkeypatch.setattr(batch.uia, "GetFocusedControl", lambda: focus)
    value = SimpleNamespace(Value="63")
    item = SimpleNamespace(Name="AB104", ClassName="XLSpreadsheetCell", IsPassword=False,
                           IsOffscreen=False, ProcessId=99, GetPattern=lambda key: {P.ValuePattern:value}[key])
    plane.GetItem.return_value = item
    step = {"op":"read_cells", "cells":["AB104"], "sheet":"Report"}
    assert grid.grid_action(step, 12, Mock(), Mock()) == ("Report", {"AB104":"63"})
    plane.GetItem.assert_called_once_with(4, 3)
    with pytest.raises(grid.GridUnavailable):
        grid._locate(focus, "Sheet1", P)
    item.Name = "AA104"
    with pytest.raises(grid.GridUnavailable):
        grid.grid_action(step, 12, Mock(), Mock())
    item.Name, item.IsPassword = "AB104", True
    with pytest.raises(grid.GridUnavailable):
        grid.grid_action(step, 12, Mock(), Mock())


def test_auto_success_no_capture_and_exact_readback(scene, run_batch, monkeypatch):
    capture = Mock()
    monkeypatch.setattr(batch, "capture_desktop_state", capture)
    monkeypatch.setattr(batch, "grid_action", lambda *a: ("Report", {"A1":"41"}))
    monkeypatch.setattr(batch, "find_matching_windows", lambda _: [{"hwnd":12}])
    result = run_batch(window="book", steps=[{"op":"read_cells","cells":["A1"]}],
                       screenshot_after="auto")
    assert '"A1": "41"' in result
    capture.assert_not_called()


@pytest.mark.parametrize("fg,expected", [(12,1), (13,0)])
def test_auto_error_only_captures_bound_foreground(scene, run_batch, monkeypatch, fg, expected):
    scene.fg.return_value = fg
    capture = Mock(side_effect=RuntimeError("fake capture"))
    monkeypatch.setattr(batch, "capture_desktop_state", capture)
    monkeypatch.setattr(batch, "get_window_capture_region", lambda _: [5, 5, 15, 15])
    monkeypatch.setattr(batch, "find_matching_windows", lambda _: [{"hwnd":12}])
    run_batch(window="book", steps=[{"op":"yield"}], screenshot_after="auto")
    assert capture.call_count == expected


def test_grid_mismatch_stops_remaining_input(scene, run_batch, monkeypatch):
    monkeypatch.setattr(batch, "grid_action", Mock(side_effect=batch.GridUnavailable("wrong sheet")))
    monkeypatch.setattr(batch, "find_matching_windows", lambda _: [{"hwnd":12}])
    result = run_batch(window="book",steps=[{"op":"paste_grid","rows":[[1]],"start":"B1","sheet":"Report"},
                                           {"op":"shortcut","shortcut":"enter"}],stop_on_error=False)
    assert "GRID_UNAVAILABLE" in result
    scene.desktop.shortcut.assert_not_called()
    batch.uia.SetClipboardText.assert_not_called()


# Keep the real entry point: the scene fixture stubs the fast path for unrelated tests.
_real_click = batch._fast_click


@pytest.fixture
def isolated_cursor(scene, monkeypatch):
    import win32gui
    from windows_mcp.desktop import service

    owner = Mock(cooperative=True, enabled=True, _mouse_down=set(), _pressed=set(),
                 interaction_epoch=0, checked_epoch=0)
    monkeypatch.setattr(service, "get_controller", lambda: owner)
    monkeypatch.setattr(batch, "_fast_click", _real_click)
    monkeypatch.setattr(batch.pointer_ops, "input_warning", lambda hwnd: None)
    monkeypatch.setattr(batch.pointer_ops, "escape_guard", batch.escape_guard)
    for name, value in [("GetForegroundWindow", 12), ("WindowFromPoint", 30),
                        ("GetAncestor", 12), ("IsWindowEnabled", True)]:
        monkeypatch.setattr(win32gui, name, Mock(return_value=value))
    for name in ("Click", "RightClick", "MiddleClick", "SetCursorPos", "GetCursorPos",
                 "AbsoluteMouseEvent", "PressMouse", "WheelDown", "WheelUp"):
        monkeypatch.setattr(batch.uia, name, Mock(side_effect=AssertionError("physical input: " + name)))
    scene.app.ControlType = batch.uia.ControlType.ButtonControl
    scene.app.NativeWindowHandle = 30
    scene.owner = owner
    scene.service = service.Desktop
    return scene


@pytest.mark.parametrize("standalone", [True, False])
@pytest.mark.parametrize("mode", ["invoke", "unsupported", "double", "right", "stale", "changed", "toggle"])
def test_independent_click_never_falls_back(isolated_cursor, standalone, mode):
    sc = isolated_cursor
    action = Mock(return_value=True)
    if mode == "toggle":
        sc.app.GetTogglePattern = lambda: SimpleNamespace(Toggle=action)
    elif mode != "unsupported":
        sc.app.GetInvokePattern = lambda: SimpleNamespace(Invoke=action)
    if mode == "changed":
        sc.point.side_effect = [sc.app, Element("other", [3])]
    if mode == "stale":
        sc.owner.interaction_epoch += 1
    args = dict(loc=[20, 30], button="right" if mode == "right" else "left",
                clicks=2 if mode == "double" else 1)

    def send():
        if standalone:
            return sc.service.click(sc.desktop, **args)
        return batch._run_step(sc.desktop, sc.owner, dict(op="click", **args))

    if mode in ("invoke", "toggle"):
        assert "virtual" in send()
        action.assert_called_once_with(waitTime=0)
    else:
        with pytest.raises(batch._BatchYield, match="VIRTUAL_UNSUPPORTED|RECHECK_TARGET"):
            send()
        action.assert_not_called()


def test_independent_text_focus_no_warp(isolated_cursor):
    sc = isolated_cursor
    sc.app.SetFocus = Mock(return_value=True)
    sc.desktop._focused_element_at.return_value = sc.app
    batch.pointer_ops.focus_field(sc.desktop, sc.owner, 12, 20, 30)
    sc.app.SetFocus.assert_called_once()
    sc.desktop._focused_element_at.return_value = None
    with pytest.raises(batch._BatchYield, match="RECHECK_TARGET"):
        batch._run_step(sc.desktop, sc.owner, dict(op="paste", loc=[20, 30], text="test"))
    sc.desktop.shortcut.assert_not_called()


def test_independent_point_drag_scroll(isolated_cursor):
    sc = isolated_cursor
    loc = [20, 30]
    assert "AI pointer" in sc.service.move(sc.desktop, loc)
    assert "point" in batch._run_step(sc.desktop, sc.owner, dict(op="move", loc=loc))
    with pytest.raises(batch._BatchYield, match="VIRTUAL_UNSUPPORTED"):
        sc.service.drag(sc.desktop, loc)
    with pytest.raises(batch._BatchYield, match="VIRTUAL_UNSUPPORTED"):
        batch._run_step(sc.desktop, sc.owner, dict(op="drag", loc=loc))
    sc.app.GetScrollPattern = Mock(return_value=Mock(VerticallyScrollable=True))
    batch._run_step(sc.desktop, sc.owner, dict(op="scroll", loc=loc, wheel_times=2))
    assert sc.app.GetScrollPattern.return_value.Scroll.call_count == 2
    sc.app.GetScrollPattern.return_value = None
    with pytest.raises(batch._BatchYield, match="VIRTUAL_UNSUPPORTED"):
        sc.service.scroll(sc.desktop, loc)


def test_readback_samples_span_visible_area():
    from windows_mcp.tools.grid import paste_targets, GridUnavailable
    rows = [[i * 10 + j for j in range(10)] for i in range(12)]
    targets = paste_targets("Z98", rows, 105, 33)
    assert len(targets) == 16 and targets["Z98"] == 0 and targets["AG105"] == 77
    with pytest.raises(GridUnavailable):
        paste_targets("XFD1", rows, 10, 16384)


def test_readback_does_not_treat_old_or_blank_formula_as_verified():
    from windows_mcp.tools.grid import pending_cells
    expected = {"A1": 4.0, "A2": None, "A3": "=2+2", "A4": "004"}
    before = dict.fromkeys(expected, "1")
    for displayed in ("1", "", "#REF!", "=2+2"):
        actual = {"A1": "4", "A2": "", "A3": displayed, "A4": "4"}
        assert pending_cells(expected, before, actual) == ["A3", "A4"]
    assert not pending_cells(expected, before, {**actual, "A3": "4", "A4": "004"})


def test_grid_timeout_stops_without_duplicate_or_clipboard_clobber(scene, monkeypatch):
    monkeypatch.setattr(batch, "worksheet", lambda _: 20)
    monkeypatch.setattr(batch, "time", SimpleNamespace(monotonic=Mock(side_effect=[10, 12])))
    monkeypatch.setattr(batch, "_clipboard_seq", Mock(side_effect=[3, 3, 4]))
    expected = {"A1":"private", "A2":"end"}
    monkeypatch.setattr(batch, "grid_action", Mock(side_effect=[
        ("Sheet1", expected, dict.fromkeys(expected, "")),
        ("Sheet1", {"A1":"private","A2":""}),
    ]))
    with pytest.raises(batch._BatchYield, match="GRID_UNVERIFIED.*A2") as exc:
        batch._run_step(scene.desktop, Mock(), dict(op="paste_grid", window="book", rows=[["private"], ["end"]]))
    assert "private" not in str(exc.value)
    scene.desktop.shortcut.assert_called_once_with("ctrl+v")
    batch.uia.SetClipboardText.assert_called_once()


def test_grid_clipboard_failure_blocks_send(scene, monkeypatch):
    monkeypatch.setattr(batch, "worksheet", lambda _: 20)
    monkeypatch.setattr(batch, "grid_action", Mock(return_value=("Sheet1", {"A1": 1}, {"A1": ""})))
    batch.uia.SetClipboardText.return_value = False
    with pytest.raises(batch._BatchYield, match="CLIPBOARD_WRITE_FAILED"):
        batch._run_step(scene.desktop, Mock(), dict(op="paste_grid", window="book", rows=[[1]]))
    scene.desktop.shortcut.assert_not_called()


def test_grid_guard_remains_active_after_paste(scene, monkeypatch):
    monkeypatch.setattr(batch, "worksheet", lambda _: 20)
    monkeypatch.setattr(batch, "grid_action", Mock(return_value=("Sheet1", {"A1": 1}, {"A1": ""})))
    scene.desktop.shortcut.side_effect = lambda _: setattr(scene.fg, "return_value", 42)
    with pytest.raises(batch._BatchYield, match="FOCUS_CHANGED"):
        batch._run_step(scene.desktop, Mock(), dict(op="paste_grid", window="book", rows=[[1]]))
    scene.desktop.shortcut.assert_called_once_with("ctrl+v")


@pytest.mark.parametrize("next_focus", [None, 21])
def test_post_paste_waits_only_for_transient_missing_sheet(scene, monkeypatch, next_focus):
    focus = Mock(return_value=20)
    monkeypatch.setattr(batch, "worksheet", focus)
    arg = dict(op="paste_grid", window="book", rows=[[1]])
    monkeypatch.setattr(batch, "grid_action", Mock(side_effect=[
        ("Sheet1", {"A1": 1}, {"A1": ""}), ("Sheet1", {"A1": "1"}),
    ]))
    scene.desktop.shortcut.side_effect = lambda _: setattr(focus, "side_effect", [next_focus, 20, 20])
    if next_focus is None:
        assert "display=1/1" in batch._run_step(scene.desktop, Mock(), arg)
        batch._sleep_interruptible.assert_any_call(0.025)
    else:
        with pytest.raises(batch._BatchYield, match="FOCUS_CHANGED"):
            batch._run_step(scene.desktop, Mock(), arg)
        batch._sleep_interruptible.assert_not_called()
    scene.desktop.shortcut.assert_called_once_with("ctrl+v")
