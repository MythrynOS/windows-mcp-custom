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
    for name in ("_LAST_ELEMENTS", "_LAST_REVS", "_LAST_SNAPSHOTS", "_LAST_SURFACE"):
        monkeypatch.setattr(state, name, {})
    monkeypatch.setattr(state, "_LAST_HWND", None)
    monkeypatch.setattr(state, "_REV_SEQ", 0)
    monkeypatch.setattr(state.uia, "ControlFromHandle", lambda hwnd: root)
    point = Mock(return_value=app)
    monkeypatch.setattr(state.uia, "ControlFromPoint", point)
    monkeypatch.setattr(batch, "_fast_click", Mock())
    monkeypatch.setattr(batch, "uia_action_by_point", Mock())
    monkeypatch.setattr(batch, "_sleep_interruptible", Mock())
    clipboard = Mock()
    monkeypatch.setattr(batch.uia, "GetClipboardText",
                        lambda: clipboard.call_args.args[0] if clipboard.called else "before")
    monkeypatch.setattr(batch.uia, "SetClipboardText", clipboard)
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
        ("Sheet1", {**expected, "B2":"8"}),
    ])
    monkeypatch.setattr(batch, "grid_action", probe)
    batch._validate_input_steps([arg])
    result = batch._run_step(scene.desktop, Mock(), arg)
    assert "2x2,sent,display=4/4,formula_results_changed=1" in result and sheet.call_count >= 3
    assert probe.call_count == 4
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
        guard.flush_after_ai_esc()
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
    assert not owner._tick_locked(129.99)
    owner._active_calls = 1
    assert not owner._tick_locked(131)
    owner._active_calls = 0
    assert owner._tick_locked(132) and owner._state == "ready"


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


@pytest.mark.parametrize("cell", ["A0", " X1", "XFE1", "Z1048577", "D3:C2", "A1:B3:C5", "A1:A34", "=A2", None, "A2!B3"])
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
        ("Sheet1", {"A1": 1}, {"A1": ""}), ("Sheet1", {"A1": "1"}), ("Sheet1", {"A1": "1"}),
    ]))
    scene.desktop.shortcut.side_effect = lambda _: setattr(focus, "side_effect", [next_focus, 20, 20, 20, 20])
    if next_focus is None:
        assert "display=1/1" in batch._run_step(scene.desktop, Mock(), arg)
        batch._sleep_interruptible.assert_any_call(0.025)
    else:
        with pytest.raises(batch._BatchYield, match="FOCUS_CHANGED"):
            batch._run_step(scene.desktop, Mock(), arg)
        batch._sleep_interruptible.assert_called_once_with(0.08)
    scene.desktop.shortcut.assert_called_once_with("ctrl+v")


def test_batch_sequence_crosses_only_expected_menus(scene, run_batch, monkeypatch):
    monkeypatch.setattr(batch, "find_matching_windows", lambda name: [{"hwnd": 12}])
    monkeypatch.setattr(batch, "menu_of", lambda parent, popup: (parent, popup) == (12, 13))
    scene.desktop.shortcut.side_effect = lambda k: setattr(scene.fg, "return_value", {"alt+f":13, "a":12}[k])
    for steps in ([{"op":"shortcut","keys":["alt+f","a"]}],
                  [{"op":"shortcut","key":"alt+f"}, {"op":"shortcut","keys":"a"}]):
        scene.desktop.shortcut.reset_mock()
        result = run_batch(window="app", steps=steps)
        assert result.startswith("Batch 完成"), result
        assert scene.desktop.shortcut.call_args_list == [call("alt+f"), call("a")]
    scene.desktop.shortcut.reset_mock()
    result = run_batch(window="app", expect_window="app", steps=[{"op":"shortcut","sequence":["alt+f","a"]}])
    assert "FOCUS_CHANGED" in result
    scene.desktop.shortcut.assert_called_once_with("alt+f")


def test_cross_document_no_replay(scene, run_batch, monkeypatch):
    monkeypatch.setattr(batch, "find_matching_windows", lambda name: [{"hwnd": 12}])
    monkeypatch.setattr(batch, "menu_of", lambda *_: False)
    scene.desktop.shortcut.side_effect = lambda k: setattr(scene.fg, "return_value", 17)
    result = run_batch(window="app", steps=[{"op":"shortcut","keys":["alt+f","a","enter"]},
                                            {"op":"shortcut","keys":"enter"}], stop_on_error=False)
    assert "FOCUS_CHANGED" in result and "1/3" in result
    scene.desktop.shortcut.assert_called_once_with("alt+f")


@pytest.mark.parametrize("owned,child,ok", [(True,"Save copy",True), (False,"Save copy",False),
                                             (True,"Save",False), (True,None,False)])
def test_dialog_requires_title_and_owner(scene, run_batch, monkeypatch, owned, child, ok):
    scene.fg.return_value = 21
    monkeypatch.setattr(batch, "find_matching_windows", lambda name: [{"hwnd":12}] if name=="doc"
                        else [{"hwnd":21, "title":"Save copy"}])
    monkeypatch.setattr(batch, "resolve_window_hwnd", lambda t:(21 if t==child else 12, t, None))
    monkeypatch.setattr(batch, "owned_by", lambda a,b: owned and (a,b)==(12,21))
    monkeypatch.setattr(batch, "menu_of", lambda *_:False)
    step = {"op":"shortcut","keys":"tab"}
    if child:
        step["window"] = child
    result = run_batch(window="doc", steps=[step])
    assert result.startswith("Batch 完成") == ok
    assert scene.desktop.shortcut.call_count == int(ok)


@pytest.mark.parametrize("extra", [{"keys":[]}, {"keys":["a","nonesuch"]}, {"key":"b","shortcut":"a"},
                                   {"sequence":["x"]*17}, {"keys":["a",12]}])
def test_invalid_keys_fail_before_click(scene, run_batch, extra):
    with pytest.raises(ValueError):
        run_batch(steps=[{"op":"click","loc":[5,5]}, {"op":"shortcut",**extra}])
    scene.desktop.shortcut.assert_not_called()
    batch._fast_click.assert_not_called()


def test_alias_conflicts_and_explicit_padding():
    parsed = batch._parse_steps([{"op":"ensure_window","title":"Editor"}, {"op":"shortcut","keys":["ctrl","s"]},
                                 {"op":"select_cell","range":"C2:D3"},
                                 {"op":"paste_grid","pad_rows":True,"data":[[1],[2,3]]}])
    batch._validate_input_steps(parsed)
    assert parsed[0]["name"] == "Editor" and batch._chords(parsed[1]) == ["ctrl+s"]
    assert parsed[2]["cell"] == "C2:D3" and parsed[3]["rows"] == [[1,None],[2,3]]
    with pytest.raises(ValueError):
        batch._parse_steps([{"op":"ensure_window","app":"Editor","name":"Other"}])


def test_keyboard_sequence_charges_all_actions(scene):
    with pytest.raises(RuntimeError, match="预算"):
        batch._run_step(scene.desktop, Mock(), {"op":"shortcut","shortcut":["a","b"]},
                        ctx_cfg={"ops_limit":1,"ops_used":0})
    scene.desktop.shortcut.assert_not_called()


def test_sequence_user_interaction_stops_next_key(scene, run_batch):
    owner = batch.get_controller()
    owner.cooperative = owner.enabled = True
    owner._mouse_down, owner._pressed = set(), set()
    owner.interaction_epoch = owner.checked_epoch = 1
    scene.desktop.shortcut.side_effect = lambda k: setattr(owner,"interaction_epoch",2)
    result = run_batch(steps=[{"op":"shortcut","keys":["alt+f","s"]}])
    assert "[AUTO_RECOVER]" in result
    scene.desktop.shortcut.assert_called_once_with("alt+f")


def test_legacy_default_is_exactly_once(isolated_cursor):
    sc = isolated_cursor
    invoke = Mock(return_value=True)
    sc.app.GetLegacyIAccessiblePattern = lambda: SimpleNamespace(Role=43,DefaultAction="Press",DoDefaultAction=invoke)
    assert "LegacyDefault" in batch._run_step(sc.desktop,sc.owner,dict(op="click",loc=[20,30]))
    invoke.assert_called_once_with(waitTime=0)
    invoke.return_value = False
    with pytest.raises(batch._BatchYield,match="ACTION_UNCERTAIN"):
        batch._run_step(sc.desktop,sc.owner,dict(op="click",loc=[20,30]))
    assert invoke.call_count == 2


def test_label_resolves_only_direct_actionable_parent(isolated_cursor,monkeypatch):
    sc = isolated_cursor
    monkeypatch.setattr(batch.pointer_ops.win32process, "GetWindowThreadProcessId",lambda _: (2,9))
    hit = Element("icon",[10],parent=sc.app,kind="Image")
    hit.ProcessId = sc.app.ProcessId = 9
    sc.point.return_value = hit
    action = Mock(return_value=True)
    sc.app.GetInvokePattern = lambda:SimpleNamespace(Invoke=action)
    assert "Parent.Invoke" in batch._run_step(sc.desktop,sc.owner,dict(op="click",loc=[20,30]))
    sc.app.ProcessId = 10
    with pytest.raises(batch._BatchYield, match="VIRTUAL_UNSUPPORTED"):
        batch._run_step(sc.desktop,sc.owner,dict(op="click",loc=[20,30]))
    action.assert_called_once()


def test_pattern_uncertainty_stops_fallback(scene,run_batch,monkeypatch):
    from windows_mcp.desktop import text_finder as finder
    monkeypatch.setattr(finder,"escape_guard",batch.escape_guard)
    invoke = Mock(return_value=False)
    scene.app.GetInvokePattern = lambda: SimpleNamespace(Invoke=invoke)
    monkeypatch.setattr(finder,"_iter_uia_matches", lambda *a,**k:[{"ctrl":scene.app}])
    result = run_batch(steps=[{"op":"invoke_text","text":"Save"},{"op":"shortcut","keys":"enter"}],
                       stop_on_error=False)
    assert "ACTION_UNCERTAIN" in result
    invoke.assert_called_once()
    batch._fast_click.assert_not_called()
    scene.desktop.shortcut.assert_not_called()

def test_owned_menu_chain_rejects_dialog_sibling_and_foreign_pid(monkeypatch):
    from windows_mcp.desktop import window_scope as ws
    gw = ws.win32gui
    monkeypatch.setattr(gw,"IsWindowVisible",lambda _:True)
    monkeypatch.setattr(gw,"IsWindowEnabled",lambda _:True)
    monkeypatch.setattr(gw,"GetWindow",lambda h,_:{13:12,14:13,15:12,16:12}.get(h,0))
    monkeypatch.setattr(gw,"GetClassName",lambda h:"#32770" if h==15 else "#32768")
    monkeypatch.setattr(gw,"GetWindowLong",lambda *_:ws.win32con.WS_POPUP)
    monkeypatch.setattr(ws.win32process,"GetWindowThreadProcessId",lambda h:(3,8 if h==16 else 7))
    assert ws.menu_of(12,14)
    assert not ws.menu_of(12,15)
    assert not ws.menu_of(12,16)
    assert not ws.menu_of(13,15)


def test_missing_foreground_can_settle_before_input(scene, run_batch, monkeypatch):
    monkeypatch.setattr(batch, "find_matching_windows", lambda name: [{"hwnd":12}])
    scene.fg.side_effect = [0,12,12,12,12,12,12]
    result = run_batch(window="app",steps=[dict(op="shortcut",keys="tab")])
    assert result.startswith("Batch 完成")
    scene.desktop.shortcut.assert_called_once_with("tab")


def test_sequence_checks_escape_between_chords(scene,run_batch):
    def after(_):
        batch.escape_guard.check.side_effect = batch.EscapeAbortedError("stop")
    scene.desktop.shortcut.side_effect = after
    result = run_batch(steps=[dict(op="shortcut",keys=["ctrl+home","tab","enter"])])
    assert "[ESC_ABORT]" in result
    scene.desktop.shortcut.assert_called_once_with("ctrl+home")


def test_native_button_race_and_timeout_never_repeat(isolated_cursor,monkeypatch):
    sc = isolated_cursor
    ptr = batch.pointer_ops
    sc.point.return_value = None
    send = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(ptr.win32gui, "SendMessageTimeout", send)
    monkeypatch.setattr(ptr, "_button_at", Mock(side_effect=[30,31,30,30]))
    with pytest.raises(ptr.PointerStop,match="RECHECK_TARGET"):
        ptr.click(sc.owner,20,30,12)
    send.assert_not_called()
    with pytest.raises(ptr.PointerStop,match="ACTION_UNCERTAIN"):
        ptr.click(sc.owner,20,30,12)
    send.assert_called_once()


def test_visible_range_checks_both_endpoints_and_marks_progress(monkeypatch):
    import win32process
    from windows_mcp.tools import grid
    from windows_mcp.uia.enums import PatternId as P
    monkeypatch.setattr(win32process,"GetWindowThreadProcessId",lambda _: (1,42))
    monkeypatch.setattr(grid,"worksheet",lambda _: 30)
    cells = {}
    for name in ("B2","D3"):
        selection = SimpleNamespace(IsSelected=True,Select=Mock(return_value=True))
        cells[name] = SimpleNamespace(Name=name,ProcessId=42,ClassName="XLSpreadsheetCell",
                                     IsPassword=False,IsOffscreen=False,GetPattern=lambda _,p=selection:p)
    plane = SimpleNamespace(RowCount=8,ColumnCount=8,GetItem=lambda r,c:cells[grid._cell_name(r,c)])
    monkeypatch.setattr(grid,"_locate",lambda *_:("Page",plane,0,0))
    monkeypatch.setattr(batch.uia,"GetFocusedControl",lambda:cells["B2"])
    extend = Mock()
    def run():
        return grid.grid_action({"op":"select_cell","cell":"B2:D3"},12,Mock(),Mock(),extend=extend)
    assert run()==("Page",{})
    assert extend.call_args_list == [call("shift+right"),call("shift+right"),call("shift+down")]
    cells["D3"].IsOffscreen = True
    with pytest.raises(grid.GridUnavailable):
        run()
    cells["B2"].GetPattern(P.SelectionItemPattern).Select.assert_called_once()


def test_bound_ensure_accepts_missing_name(scene,run_batch,monkeypatch):
    monkeypatch.setattr(batch, "find_matching_windows", lambda _: [{"hwnd":12,"title":"App"}])
    result=run_batch(window="App",steps=[dict(op="ensure_window",launch=False)])
    assert result.startswith("Batch 完成")
    scene.desktop.app.assert_not_called()

@pytest.mark.parametrize("case", ["ok","stale","no_rev","moved","offset","double","system","foreign",
                                  "renamed","owner_lost","other_popup","other_pid","uncertain","strict"])
def test_nested_popup_dispatch_is_scoped(scene, run_batch, monkeypatch, case):
    scene.fg.return_value = 21
    invoke = Mock(return_value=case != "uncertain")
    scene.app.GetInvokePattern = lambda: SimpleNamespace(Invoke=invoke)
    scene.app.ProcessId = 44
    state.capture_window_state_text()
    monkeypatch.setattr(batch,"find_matching_windows",lambda _: [{"hwnd":12}])
    monkeypatch.setattr(batch,"owned_by",lambda root, child: case!="foreign" and (root,child)==(12,21))
    monkeypatch.setattr(batch,"surface_title",lambda _:"")
    monkeypatch.setattr(state,"popup_hit",Mock(side_effect=[(22,44),None] if case=="owner_lost"
                                            else [(22,44),(22,44)]))
    step = dict(op="click_idx",index=0,rev=2)
    if case == "no_rev":
        step.pop("rev")
    if case == "stale":
        step["rev"] = 1
    if case == "offset":
        step["dx"] = 1
    if case == "double":
        step["clicks"] = 2
    if case == "system":
        step["pointer"] = "system"
    if case == "other_pid":
        scene.app.ProcessId = 87
    if case == "other_popup":
        state._LAST_SURFACE[12] = 22
    if case == "renamed":
        scene.app.Name = "Another button"
    if case == "moved":
        scene.app.BoundingRectangle.left += 1
    result = run_batch(window="Doc",steps=[step],expect_window="Doc" if case=="strict" else None)
    if case == "ok":
        assert "owned Invoke" in result
    if case == "uncertain":
        assert "ACTION_UNCERTAIN" in result
    assert invoke.call_count == int(case in ("ok","uncertain")), result
    batch._fast_click.assert_not_called()


def test_hit_must_be_active_or_its_popup(monkeypatch):
    from windows_mcp.desktop import window_scope as ws
    g = ws.win32gui
    monkeypatch.setattr(g,"GetForegroundWindow",lambda:20)
    monkeypatch.setattr(g,"WindowFromPoint",lambda _:42)
    monkeypatch.setattr(g,"IsWindowEnabled",lambda _:True)
    monkeypatch.setattr(ws.win32process,"GetWindowThreadProcessId",lambda _:(4,5))
    monkeypatch.setattr(ws,"owned_by",lambda a,b:(a,b) in ((10,20),(20,21),(10,23)))
    for target in (10,20,21,23):
        monkeypatch.setattr(g,"GetAncestor",lambda *_:target)
        assert ws.popup_hit(10,20,5,5) == ((target,5) if target in (20,21) else None)


def test_menu_can_settle_without_replay(scene,run_batch,monkeypatch):
    monkeypatch.setattr(batch,"find_matching_windows",lambda _: [{"hwnd":12}])
    monkeypatch.setattr(batch,"owned_by",lambda a,b:(a,b)==(12,21))
    def switch(key):
        if key == "b":
            scene.fg.return_value = 21
    scene.desktop.shortcut.side_effect = switch
    def settle(delay):
        if delay == 0.025:
            scene.fg.return_value = 12
    batch._sleep_interruptible.side_effect = settle
    result = run_batch(window="Doc",steps=[dict(op="shortcut",keys=["alt+f","b"]),dict(op="shortcut",keys="tab")])
    assert result.startswith("Batch 完成"),result
    assert scene.desktop.shortcut.call_args_list == [call("alt+f"),call("b"),call("tab")]
    batch._sleep_interruptible.assert_any_call(0.15)


def test_interval_and_modal_paste(scene,run_batch,monkeypatch):
    with pytest.raises(ValueError):
        run_batch(steps=[dict(op="shortcut",keys=["alt+f","o"],interval=3)])
    scene.fg.return_value = 21
    monkeypatch.setattr(batch,"find_matching_windows",lambda _: [{"hwnd":12}])
    monkeypatch.setattr(batch,"owned_by",lambda a,b:(a,b)==(12,21))
    monkeypatch.setattr(batch,"surface_title",lambda _:"")
    result=run_batch(window="Doc",steps=[dict(op="paste",text="sensitive")])
    assert "click_idx(index,rev)" in result
    batch.uia.SetClipboardText.assert_not_called()
    scene.desktop.shortcut.assert_not_called()

@pytest.mark.parametrize("key", ["esc", "escape", "shift+esc"])
def test_injected_escape_does_not_poison_observations(monkeypatch,key):
    import inspect
    from windows_mcp.desktop import service, text_finder
    guard = text_finder.EscapeGuard()
    monkeypatch.setattr(text_finder,"escape_guard",guard)
    monkeypatch.setattr(state,"escape_guard",guard)
    monkeypatch.setattr(batch.activity,"request_aborted",lambda:None)
    server=Mock()
    server.tool.return_value = lambda fn:setattr(server,"observe",inspect.unwrap(fn))
    state.register(server,get_desktop=lambda:None,get_analytics=lambda:None)
    keys={"held":False,"recent":False}

    def sample(vk):
        assert vk == 27
        bits = 0x8000 if keys["held"] else 0
        if keys["recent"]:
            bits |= 1
            keys["recent"] = False
        return bits

    def send(vk,down):
        if vk == 27:
            keys["held"] = down
            keys["recent"] |= down

    def capture(*args,**kwargs):
        guard.check()
        return "read ok",12,None

    guard._user32 = SimpleNamespace(GetAsyncKeyState=sample)
    monkeypatch.setattr(service,"_send_shortcut_vk",send)
    monkeypatch.setattr(service,"get_controller",lambda:Mock())
    monkeypatch.setattr(service,"sleep",lambda _:None)
    monkeypatch.setattr(state,"capture_window_state_text",capture)
    service.Desktop.__new__(service.Desktop).shortcut(key)
    assert not keys["recent"]
    assert server.observe(window="App") == server.observe(window="App") == "read ok"
    keys["held"]=True
    assert "[ESC_ABORT]" in server.observe(window="App")
    keys["held"]=False
    assert guard.pressed()  # sticky in this request
    assert server.observe(window="App") == "read ok"
    keys["recent"]=True
    assert guard.pressed()  # immediate physical tap, no ignore period


def test_abort_is_local_and_nested_readback_cannot_reset_it(scene,monkeypatch):
    from contextvars import Context
    from windows_mcp.desktop import text_finder
    guard=text_finder.EscapeGuard()
    monkeypatch.setattr(state,"escape_guard",guard)
    guard.abort()
    assert not Context().run(guard.is_aborted)
    with pytest.raises(text_finder.EscapeAbortedError):
        state.capture_window_state_text("doc")
    assert guard.is_aborted()


@pytest.mark.parametrize("op",["switch","ensure_window"])
def test_background_modal_needs_explicit_switch_and_new_rev(scene,run_batch,monkeypatch,op):
    scene.fg.return_value=91
    monkeypatch.setattr(batch,"find_matching_windows",lambda _:[{"hwnd":12,"title":"doc"}])
    monkeypatch.setattr(batch,"activation_target",lambda root:21)
    for module in (state,batch):
        monkeypatch.setattr(module,"owned_by",lambda r,h:(r,h)==(12,21))
    assert "[BACKGROUND]" in state.capture_window_state_text("doc")[0]
    blocked = run_batch(window="doc",steps=[dict(op="click_idx",index=0,rev=2)])
    assert "switch" in blocked
    scene.desktop.bring_window_to_top.assert_not_called()
    scene.desktop.bring_window_to_top.side_effect=lambda hwnd:setattr(scene.fg,"return_value",hwnd)
    result=run_batch(window="doc",steps=[dict(op=op,name="doc"),dict(op="shortcut",keys="enter")],
                     stop_on_error=False)
    assert "[OWNED_POPUP]" in result and "rev=" in result
    scene.desktop.bring_window_to_top.assert_called_once_with(21)
    scene.desktop.shortcut.assert_not_called()
    assert state._LAST_SURFACE[12] == 21
    batch._fast_click.assert_not_called()


def test_replaced_popup_prevents_activation(scene,monkeypatch):
    scene.fg.return_value=91
    monkeypatch.setattr(batch,"activation_target",lambda _:21)
    monkeypatch.setattr(batch,"owned_by",lambda *_:False)
    with pytest.raises(batch._BatchYield,match="FOCUS_CHANGED"):
        batch._run_step(scene.desktop,Mock(),dict(op="switch",name="doc"))
    scene.desktop.bring_window_to_top.assert_not_called()

@pytest.mark.parametrize("last,enabled,expected", [(12,22,21),(22,22,21),(21,22,21),(12,33,12),(12,12,12)])
def test_activation_target_follows_modal_not_tip(monkeypatch,last,enabled,expected):
    import ctypes
    from windows_mcp.desktop import window_scope as scope
    g = scope.win32gui
    monkeypatch.setattr(ctypes,"WinDLL",lambda _:SimpleNamespace(GetLastActivePopup=Mock(return_value=last)))
    monkeypatch.setattr(g,"IsWindowEnabled",lambda h:h!=12)
    monkeypatch.setattr(g,"GetWindowLong",lambda h,_:0x08000000 if h==22 else 0)
    monkeypatch.setattr(g,"GetWindow",lambda h,cmd:enabled if cmd==6 else {22:21,21:12,33:12}.get(h,0))
    monkeypatch.setattr(scope,"owned_by",lambda root,h:root==12 and h in (21,22))
    assert scope.activation_target(12)==expected


def test_clipboard_content_changed_before_sequence_sample(scene, monkeypatch):
    monkeypatch.setattr(batch.uia, "GetClipboardText", Mock(side_effect=["before", "foreign-private"]))
    with pytest.raises(batch._BatchYield, match="CLIPBOARD_CHANGED") as exc:
        replace(scene)
    assert "foreign" not in str(exc.value)
    scene.desktop.shortcut.assert_not_called()
    batch.uia.SetClipboardText.assert_called_once_with("new")


def test_uncertain_paste_blocks_even_permissive_batch(scene, run_batch):
    scene.desktop.shortcut.side_effect = RuntimeError("late response")
    result = run_batch(steps=[dict(op="paste", text="a"), dict(op="shortcut", shortcut="enter")],
                       stop_on_error=False)
    assert "[ACTION_UNCERTAIN]" in result
    scene.desktop.shortcut.assert_called_once_with("ctrl+v")


def test_grid_confirmation_two_matches_in_a_row(scene, monkeypatch):
    monkeypatch.setattr(batch, "worksheet", lambda _: 20)
    good = ("Report", {"A1": "42"})
    probe = Mock(side_effect=[
        ("Report", {"A1": 42}, {"A1": ""}), good,
        batch.GridUnavailable("busy"), good, ("Report", {"A1": ""}), good, good,
    ])
    monkeypatch.setattr(batch, "grid_action", probe)
    step = dict(op="paste_grid", window="doc", rows=[[42]])
    assert "display=1/1" in batch._run_step(scene.desktop, Mock(), step)
    assert probe.call_count == 7
    scene.desktop.shortcut.assert_called_once_with("ctrl+v")


def test_three_by_eight_grid_checks_middle_cells():
    from windows_mcp.tools.grid import paste_targets
    rows = [[i * 10 + j for j in range(8)] for i in range(3)]
    targets = paste_targets("A4", rows, 50, 50)
    assert len(targets) == 24 and targets["D5"] == 13


@pytest.mark.parametrize("scenario", ["chart", "duplicate", "foreign", "hidden", "wrong_sheet"])
def test_read_chart_without_selection_or_shortcuts(scene, monkeypatch, scenario):
    import win32process
    from windows_mcp.tools import grid
    from windows_mcp.uia.enums import PatternId as P

    def node(cls, *children):
        return SimpleNamespace(ClassName=cls, ProcessId=99, IsOffscreen=False,
                               GetChildren=lambda: list(children))

    cell = node("XLSpreadsheetCell")
    cell.Name, cell.IsPassword = "B3", False
    cell.GetPattern = lambda key: {
        P.GridItemPattern: SimpleNamespace(Row=1, Column=1),
        P.ValuePattern: SimpleNamespace(Value="22"),
    }[key]
    table = node("XLSpreadsheetGrid")
    plane = SimpleNamespace(RowCount=8, ColumnCount=8, GetItem=lambda r, c: cell)
    table.GetPattern = lambda _: plane
    pane = node("", table, table) if scenario == "duplicate" else node("", table)
    pane.AutomationId = "Other" if scenario == "wrong_sheet" else "Report"
    table.IsOffscreen = scenario == "hidden"
    book = node("ExcelGrid", pane)
    root = node("", book)
    cell.GetParentControl = lambda: table
    table.GetParentControl = lambda: pane
    pane.GetParentControl = lambda: book
    chart = node("Chart")
    if scenario == "foreign":
        chart.ProcessId = 100
    monkeypatch.setattr(grid, "worksheet", lambda h: 8)
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda h: (1, 99))
    monkeypatch.setattr(batch.uia, "GetFocusedControl", lambda: chart)
    monkeypatch.setattr(batch.uia, "ControlFromHandle", lambda h: root)
    monkeypatch.setattr(grid, "time", SimpleNamespace(monotonic=Mock(side_effect=range(20))))
    step = dict(op="read_cells", cells=["B3"], sheet="Report")
    mark = Mock()
    if scenario == "chart":
        assert grid.grid_action(step, 12, Mock(), mark) == ("Report", {"B3": "22"})
    else:
        with pytest.raises(grid.GridUnavailable):
            grid.grid_action(step, 12, Mock(), mark)
    for action in (dict(op="select_cell", sheet="Report", cell="B3"),
                   dict(op="read_cells", cells=["B3"])):
        with pytest.raises(grid.GridUnavailable):
            grid.grid_action(action, 12, Mock(), mark)
    mark.assert_not_called()


@pytest.mark.parametrize("result", ["ok", "timeout", "disabled", "moved", "foreign", "user"])
def test_named_button_uses_one_verified_invoke(isolated_cursor, monkeypatch, result):
    from windows_mcp.desktop import text_finder
    sc = isolated_cursor
    monkeypatch.setattr(text_finder, "escape_guard", batch.escape_guard)
    monkeypatch.setattr(batch.pointer_ops.win32process, "GetWindowThreadProcessId", lambda h: (1, 99))
    button = sc.app
    button.ProcessId = 99 if result != "foreign" else 123
    button.IsEnabled = result != "disabled"
    invoke = Mock(return_value=True)
    if result == "timeout":
        invoke.side_effect = TimeoutError()

    def pattern(_):
        if result == "moved":
            button.BoundingRectangle.left += 1
        if result == "user":
            sc.owner.interaction_epoch += 1
        return SimpleNamespace(Invoke=invoke)

    button.GetPattern = pattern
    step = dict(op="click_text", text="Save", window="doc", mode="uia")
    if result == "ok":
        assert "uia_invoke" in batch._run_step(sc.desktop, sc.owner, step)
    else:
        message = "ACTION_UNCERTAIN" if result == "timeout" else "RECHECK_TARGET"
        with pytest.raises(batch._BatchYield, match=message):
            batch._run_step(sc.desktop, sc.owner, step)
    assert invoke.call_count == int(result in ("timeout", "ok"))
    sc.point.assert_not_called()


@pytest.mark.parametrize("option", [dict(dx=1), dict(clicks=2), dict(button="right"), dict(pointer="system")])
def test_named_button_respects_explicit_click_type(scene, monkeypatch, option):
    from windows_mcp.desktop import text_finder
    monkeypatch.setattr(text_finder, "escape_guard", batch.escape_guard)
    owner = Mock(cooperative=True, enabled=True, _mouse_down=set(), _pressed=set(),
                 interaction_epoch=0, checked_epoch=0)
    scene.app.GetPattern = Mock()
    step = dict(op="click_text", text="Save", window="doc", mode="uia", **option)
    batch._run_step(scene.desktop, owner, step)
    scene.app.GetPattern.assert_not_called()
    batch._fast_click.assert_called_once()


def test_formula_must_stop_changing_before_confirming(scene, monkeypatch):
    probe = Mock(side_effect=[("Page", {"A1": x}) for x in ("2", "3", "3")])
    monkeypatch.setattr(batch, "grid_action", probe)
    batch._grid_confirmation(12, "Page", {"A1": "=1+2"}, {"A1": ""})(Mock())
    assert probe.call_count == 3


def test_esc_during_second_check_does_not_replay_or_continue(scene, monkeypatch):
    monkeypatch.setattr(batch, "worksheet", lambda _: 20)
    probe = Mock(side_effect=[("Page", {"A1": 1}, {"A1": ""}),
                              ("Page", {"A1": "1"}), batch.EscapeAbortedError("stop")])
    monkeypatch.setattr(batch, "grid_action", probe)
    with pytest.raises(batch.EscapeAbortedError):
        batch._run_step(scene.desktop, Mock(), dict(op="paste_grid", window="doc", rows=[[1]]))
    scene.desktop.shortcut.assert_called_once_with("ctrl+v")


@pytest.mark.parametrize("other", [13, 0, 44])
def test_menu_changes_during_last_check(scene, monkeypatch, other):
    # Parent and child both belong to the bound document. 44 is unrelated.
    monkeypatch.setattr(batch, "menu_of", lambda root, child: (root, child) == (12, 13))
    scene.fg.side_effect = [12, 12, other, 13, 13, 13]
    args = (Mock(), {}, {"default_window": "doc"}, 12, 12, 2, 3, True)
    if other == 44:
        with pytest.raises(batch._BatchYield, match="FOCUS_CHANGED.*2/3"):
            batch._sequence_target(*args)
    else:
        assert batch._sequence_target(*args) == 13
    scene.desktop.shortcut.assert_not_called()


def test_never_send_into_flapping_menus(scene, monkeypatch):
    monkeypatch.setattr(batch, "menu_of", lambda root, child: (root, child) == (12, 13))
    scene.fg.side_effect = [12, 13] * 6
    with pytest.raises(batch._BatchYield, match="菜单尚未稳定"):
        batch._sequence_target(Mock(), {}, {"default_window": "doc"}, 12, 12, 2, 3, True)
    scene.desktop.shortcut.assert_not_called()


def test_menu_does_not_swallow_the_next_alt_sequence(scene, run_batch, monkeypatch):
    monkeypatch.setattr(batch, "find_matching_windows", lambda name: [{"hwnd": 12}])
    monkeypatch.setattr(batch, "menu_of", lambda root, child: (root, child) == (12, 13))
    monkeypatch.setattr(batch, "owned_by", lambda root, child: (root, child) == (12, 13))
    scene.desktop.shortcut.side_effect = lambda _: setattr(scene.fg, "return_value", 13)
    result = run_batch(window="doc", steps=[dict(op="shortcut", keys=["alt+h", "enter"]),
                                             dict(op="shortcut", keys=["alt+f", "c"])])
    assert "FOCUS_CHANGED" in result
    assert scene.desktop.shortcut.call_args_list == [call("alt+h"), call("enter")]


@pytest.mark.parametrize("copy", ["ctrl+c", "ctrl+x"])
def test_transfer_waits_for_stable_clipboard_then_pastes_once(scene, run_batch, copy):
    batch._clipboard_seq.side_effect = [10, 10, 11, 12, 12, 12]
    result = run_batch(steps=[dict(op="shortcut", keys=copy),
                              dict(op="shortcut", keys=["ctrl+pagedown", "ctrl+v"])])
    assert result.startswith("Batch 完成"), result
    assert scene.desktop.shortcut.call_args_list == [call(copy), call("ctrl+pagedown"), call("ctrl+v")]
    batch._sleep_interruptible.assert_any_call(0.18)
    batch._sleep_interruptible.assert_any_call(0.35)


@pytest.mark.parametrize("seq, reason", [
    ([10, 12, 12, 13], "CLIPBOARD_CHANGED"),
    ([10] * 15, "CLIPBOARD_UNVERIFIED"),
    ([0] * 15, "CLIPBOARD_UNVERIFIED"),
])
def test_invalid_transfer_stops_even_permissive_batches(scene, run_batch, seq, reason):
    batch._clipboard_seq.side_effect = seq
    result = run_batch(steps=[dict(op="shortcut", keys="ctrl+x"), dict(op="shortcut", keys="ctrl+v"),
                              dict(op="shortcut", keys="ctrl+s")], stop_on_error=False)
    assert reason in result
    scene.desktop.shortcut.assert_called_once_with("ctrl+x")


def test_transfer_esc_after_cut_never_pastes(scene, run_batch):
    batch._sleep_interruptible.side_effect = batch.EscapeAbortedError("stop")
    result = run_batch(steps=[dict(op="shortcut", keys=["ctrl+x", "ctrl+v"])])
    assert "ESC_ABORT" in result
    scene.desktop.shortcut.assert_called_once_with("ctrl+x")


def test_menu_of_accepts_untitled_popup_pane_and_rejects_titled_popup(monkeypatch):
    from windows_mcp.desktop import window_scope as ws
    from windows_mcp import uia
    gw = ws.win32gui
    monkeypatch.setattr(gw, "IsWindowVisible", lambda _: True)
    monkeypatch.setattr(gw, "IsWindowEnabled", lambda _: True)
    monkeypatch.setattr(gw, "GetWindow", lambda h, _: 12 if h in (13, 14) else 0)
    monkeypatch.setattr(gw, "GetClassName", lambda _: "NetUIHWND")
    monkeypatch.setattr(gw, "GetWindowLong", lambda *_: ws.win32con.WS_POPUP)
    monkeypatch.setattr(gw, "GetWindowText", lambda h: "" if h == 13 else "另存为")
    monkeypatch.setattr(ws.win32process, "GetWindowThreadProcessId", lambda _: (3, 7))
    monkeypatch.setattr(uia, "ControlFromHandle", lambda _: SimpleNamespace(ControlType=uia.ControlType.PaneControl))
    assert ws.menu_of(12, 13)
    assert not ws.menu_of(12, 14)


@pytest.mark.parametrize("case", ["list", "other_thread", "mixed", "modal", "disabled", "caption"])
def test_borderless_list_never_allows_general_input(monkeypatch, case):
    from windows_mcp.desktop import window_scope as ws
    gw = ws.win32gui
    monkeypatch.setattr(gw, "IsWindowVisible", lambda _: True)
    monkeypatch.setattr(gw, "IsWindowEnabled", lambda h: h != 12 or case != "disabled")
    monkeypatch.setattr(gw, "GetWindow", lambda h, flag: 12 if h == 13 else 0)
    monkeypatch.setattr(gw, "GetClassName", lambda _: "#32770" if case=="modal" else "Host")
    monkeypatch.setattr(gw, "GetWindowLong", lambda *_: ws.win32con.WS_CAPTION if case=="caption" else 0)
    monkeypatch.setattr(gw, "GetWindowText", lambda _: "")
    monkeypatch.setattr(ws.win32process, "GetWindowThreadProcessId",
                        lambda h: (h if case=="other_thread" else 3, 7))
    children = [SimpleNamespace(ControlTypeName="ListControl")] * (2 if case=="mixed" else 1)
    host = SimpleNamespace(ControlTypeName="WindowControl", GetChildren=lambda: children)
    monkeypatch.setattr(ws.uia, "ControlFromHandle", lambda _: host)
    assert batch._step_menu(dict(op="pick_item"), 12, 13) == (case=="list")
    for op in ("click_idx", "shortcut", "paste"):
        assert not batch._step_menu(dict(op=op), 12, 13)


def test_paste_blocked_while_cut_transfer_pending(scene, run_batch):
    batch._clipboard_seq.side_effect = [10, 11, 11, 11]
    result = run_batch(steps=[dict(op="shortcut", keys="ctrl+x"),
                              dict(op="paste", text="overwrite")])
    assert "CLIPBOARD_PENDING" in result
    scene.desktop.shortcut.assert_called_once_with("ctrl+x")


def test_paste_grid_waits_for_transient_missing_worksheet_focus(scene, run_batch, monkeypatch):
    monkeypatch.setattr(batch, "find_matching_windows", lambda name: [{"hwnd": 12}])
    monkeypatch.setattr(batch, "worksheet", Mock(side_effect=[None, None, 99, 99, 99, 99]))
    monkeypatch.setattr(batch, "grid_action", lambda *a, **k: ("Sheet1", {"A1": "1"}, {"A1": ""}))
    monkeypatch.setattr(batch, "_paste_text", lambda *a, **k: None)
    result = run_batch(window="doc", steps=[dict(op="paste_grid", rows=[["1"]])])
    assert result.startswith("Batch 完成"), result


def test_grid_action_waits_for_transient_missing_worksheet(monkeypatch):
    from windows_mcp.tools import grid
    from windows_mcp import uia
    from windows_mcp.uia.enums import PatternId as P
    import win32process

    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda _: (1, 100))
    monkeypatch.setattr(grid, "worksheet", Mock(side_effect=[None, None, 55, 55, 55, 55, 55]))
    val_pat = SimpleNamespace(Value="42")
    item_pat = SimpleNamespace(Row=1, Column=1)
    pane = SimpleNamespace(ClassName="ExcelGrid", AutomationId="Sheet1", GetParentControl=lambda: None)
    grid_ctrl = SimpleNamespace(
        ClassName="XLSpreadsheetGrid",
        GetParentControl=lambda: SimpleNamespace(ClassName="", AutomationId="Sheet1", GetParentControl=lambda: pane),
        GetPattern=lambda pid: SimpleNamespace(RowCount=10, ColumnCount=10, GetItem=lambda r, c: cell) if pid == P.GridPattern else None,
    )
    cell = SimpleNamespace(
        ClassName="XLSpreadsheetCell",
        Name="A1",
        ProcessId=100,
        IsOffscreen=False,
        IsPassword=False,
        GetParentControl=lambda: grid_ctrl,
        GetPattern=lambda pid: item_pat if pid == P.GridItemPattern else (val_pat if pid == P.ValuePattern else None),
    )
    monkeypatch.setattr(uia, "GetFocusedControl", lambda: cell)
    sheet, values = grid.grid_action({"op": "read_cells", "cells": ["A1"]}, 12, lambda: None, None)
    assert sheet == "Sheet1" and values == {"A1": "42"}


def test_window_state_intercepts_minimized_window(monkeypatch):
    from windows_mcp.tools import window_state as ws
    monkeypatch.setattr(ws, "resolve_window_hwnd", lambda _: (1234, "Excel", (-32000, -32000, -31800, -31900)))
    monkeypatch.setattr(ws.ctypes.windll.user32, "IsIconic", lambda _: 1)
    monkeypatch.setattr(ws, "_extract_settled_tree", Mock(side_effect=AssertionError("最小化窗口不应遍历 UIA 树")))
    text, hwnd, region = ws.capture_window_state_text("Excel", diff=False)
    assert "[MINIMIZED]" in text and hwnd == 1234 and region is None
    ws._LAST_ELEMENTS.pop(1234, None)
    ws._LAST_REVS.pop(1234, None)


def test_batch_warns_low_res_preview_when_scaled_above_2x(scene, run_batch, monkeypatch):
    import io
    from PIL import Image as PILImage
    img = PILImage.new("RGB", (1920, 1080), (240, 240, 240))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    fake_ds = SimpleNamespace(
        screenshot_original_size=SimpleNamespace(width=1920, height=1080),
        screenshot_scale=1.0,
    )
    monkeypatch.setattr(batch, "capture_desktop_state", lambda *a, **k: {"screenshot_bytes": buf.getvalue(), "desktop_state": fake_ds})
    monkeypatch.setattr(batch, "_image_origin", lambda _: (0, 0))
    monkeypatch.setattr(batch, "_foreground_title", lambda: "Excel")
    monkeypatch.setattr(batch, "_encode_image_bytes", lambda *a, **k: (b"abc", "jpeg", 5.0, (384, 216)))
    res = run_batch(steps=[dict(op="wait", duration=0.0)], screenshot_after=True)
    assert isinstance(res, list) and "[LOW_RES_PREVIEW]" in res[0]


def test_grid_confirmation_extends_deadline_after_first_match(monkeypatch):
    # 初始 1.2s 内仅完成首次匹配，延展 +0.8s 后第二次一致确认成功
    t_vals = iter([10.0, 11.15, 11.16, 11.30, 11.40])
    monkeypatch.setattr(batch, "time", SimpleNamespace(monotonic=lambda: next(t_vals, 11.45)))
    monkeypatch.setattr(batch, "_sleep_interruptible", lambda _: None)
    monkeypatch.setattr(batch, "grid_action", Mock(side_effect=[
        ("Sheet1", {"A1": "100"}),
        ("Sheet1", {"A1": "100"}),
    ]))
    confirm = batch._grid_confirmation(12, "Sheet1", {"A1": "100"}, {"A1": ""})
    confirm(lambda: None)


def test_grid_readonly_guard_tolerates_transient_none_redraw(monkeypatch):
    from windows_mcp.tools import grid
    from windows_mcp import uia
    from windows_mcp.uia.enums import PatternId as P
    import win32process

    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda _: (1, 100))
    # 首次进入拿到 55，读取中途短暂闪一次 None 再恢复 55
    monkeypatch.setattr(grid, "worksheet", Mock(side_effect=[55, 55, None, 55, 55, 55, 55]))
    val_pat = SimpleNamespace(Value="99")
    item_pat = SimpleNamespace(Row=1, Column=1)
    pane = SimpleNamespace(ClassName="ExcelGrid", AutomationId="Sheet1", GetParentControl=lambda: None)
    grid_ctrl = SimpleNamespace(
        ClassName="XLSpreadsheetGrid",
        GetParentControl=lambda: SimpleNamespace(ClassName="", AutomationId="Sheet1", GetParentControl=lambda: pane),
        GetPattern=lambda pid: SimpleNamespace(RowCount=10, ColumnCount=10, GetItem=lambda r, c: cell) if pid == P.GridPattern else None,
    )
    cell = SimpleNamespace(
        ClassName="XLSpreadsheetCell",
        Name="A1",
        ProcessId=100,
        IsOffscreen=False,
        IsPassword=False,
        GetParentControl=lambda: grid_ctrl,
        GetPattern=lambda pid: item_pat if pid == P.GridItemPattern else (val_pat if pid == P.ValuePattern else None),
    )
    monkeypatch.setattr(uia, "GetFocusedControl", lambda: cell)
    sheet, values = grid.grid_action({"op": "read_cells", "cells": ["A1"]}, 12, lambda: None, None)
    assert sheet == "Sheet1" and values == {"A1": "99"}


@pytest.mark.parametrize("bad", ["", "foreign", "sibling", "wrong_title", "strict", "lost_owner"])
def test_disabled_document_bound_dialog_dropdown(scene, run_batch, monkeypatch, bad):
    scene.fg.return_value = 23
    monkeypatch.setattr(batch, "find_matching_windows", lambda title: [
        {"hwnd": 12, "title": "Doc"} if title == "Doc" else
        {"hwnd": 21, "title": "Another" if bad == "wrong_title" else "Format"}])
    monkeypatch.setattr(batch, "resolve_window_hwnd", lambda title: (21 if title == "Format" else 12, title, None))
    monkeypatch.setattr(batch, "owned_by", lambda a,b: bad != "foreign" and (a,b) == (12,21)
                        and not (bad == "lost_owner" and scene.desktop.shortcut.called))
    monkeypatch.setattr(batch, "menu_of", lambda a,b: bad != "sibling" and (a,b) == (21,23))
    result = run_batch(window="Doc", expect_window="Doc" if bad=="strict" else None,
                       steps=[dict(op="shortcut", window="Format", keys=["down", "enter"])])
    assert scene.desktop.shortcut.call_count == (1 if bad=="lost_owner" else 0 if bad else 2), result


@pytest.mark.parametrize("method", ["Invoke", "Select", "stale", "changed", "named", "missing", "duplicate"])
def test_palette_item_dialog_revision(scene, run_batch, monkeypatch, method):
    scene.fg.return_value = 23
    item = scene.app
    item.ControlTypeName, item.ProcessId = "ListItemControl", 44
    invoke, select = Mock(return_value=True), Mock(return_value=True)
    if method != "Select":
        item.GetInvokePattern = lambda: SimpleNamespace(Invoke=invoke)
    item.GetSelectionItemPattern = lambda: SimpleNamespace(Select=select, IsSelected=False)
    monkeypatch.setattr(batch, "find_matching_windows", lambda title: [
        {"hwnd": 12, "title": "Doc"} if title == "Doc" else {"hwnd":21, "title":"Format"}])
    for module in (batch,state):
        monkeypatch.setattr(module, "resolve_window_hwnd", lambda title: (21 if title=="Format" else 12,title,None))
        monkeypatch.setattr(module, "owned_by", lambda a,b:(a,b) in [(12,21),(21,23)])
    monkeypatch.setattr(batch, "menu_of", lambda a,b:(a,b)==(21,23))
    monkeypatch.setattr(state, "popup_hit", lambda *args:(23,44))
    state.capture_window_state_text("Format")
    if method=="changed":
        item.GetRuntimeId=lambda:[999]
    if method in ("named", "missing", "duplicate"):
        tree = SimpleNamespace(ControlTypeName="ListControl",
                               GetChildren=lambda: [item] * (2 if method=="duplicate" else 1))
        monkeypatch.setattr(state.uia, "ControlFromHandle", lambda hwnd: tree)
        step = dict(op="pick_item", window="Format", text="absent" if method=="missing" else item.Name)
    else:
        step = dict(op="click_idx",window="Format",index=0,rev=1 if method=="stale" else 2)
    result=run_batch(window="Doc",steps=[step])
    assert invoke.call_count==int(method in ("Invoke","named")), result
    assert select.call_count==int(method=="Select"), result
    batch._fast_click.assert_not_called()


@pytest.mark.parametrize("failure", ["", "refused", "stale", "readonly"])
def test_set_number_requires_visible_readback(isolated_cursor, monkeypatch, failure):
    sc=isolated_cursor
    vp=SimpleNamespace(IsReadOnly=failure=="readonly",Value="0")
    vp.SetValue=Mock(side_effect=lambda value,waitTime:setattr(vp,"Value","0" if failure=="refused" else value))
    sc.app.ControlTypeName="EditControl"
    sc.app.IsPassword=False
    sc.app.GetPattern=lambda _: vp
    state.capture_window_state_text()
    step=dict(op="set_number",value=2,index=0,rev=1 if failure=="stale" else 2,window="Doc")
    if failure:
        with pytest.raises(batch._BatchYield):
            batch._run_step(sc.desktop,sc.owner,step)
    else:
        assert "verified=2" in batch._run_step(sc.desktop,sc.owner,step)
    assert vp.SetValue.call_count==int(failure in ("","refused"))
    sc.desktop.shortcut.assert_not_called()


@pytest.mark.parametrize("mode", ["select", "move", "place", "nudge", "lost", "stale", "immobile", "underlying"])
def test_graphic_never_clicks_through(isolated_cursor, monkeypatch, mode):
    sc = isolated_cursor
    ptr = batch.pointer_ops
    monkeypatch.setattr(ptr.win32process, "GetWindowThreadProcessId", lambda _: (1, 42))
    monkeypatch.setattr(ptr.win32gui, "GetWindowRect", lambda _: (0, 0, 500, 500))
    root, obj = sc.root, sc.app
    root.ProcessId = obj.ProcessId = 42
    obj.NativeWindowHandle = 0
    obj.ControlTypeName = "DataItemControl" if mode == "underlying" else "ImageControl"
    root.GetFirstChildControl = lambda: obj
    obj.GetNextSiblingControl = lambda: None
    sel = SimpleNamespace(IsSelected=True, Select=Mock(return_value=True))
    rect = obj.BoundingRectangle

    def shift(x, y, waitTime):
        rect.left, rect.top, rect.right, rect.bottom = x, y, x+20, y+20

    transform = SimpleNamespace(CanMove=True, Move=Mock(side_effect=shift))
    obj.GetPattern = lambda k: {ptr.PatternId.TransformPattern: transform,
                                ptr.PatternId.SelectionItemPattern: sel}.get(k)
    monkeypatch.setattr(ptr.uia, "GetFocusedControl", lambda: root if mode=="lost" else obj)
    point = (20,30)
    def act(action, token=None):
        return ptr.graphic(sc.owner,12,point,action,token,(100,100),batch._sleep_interruptible,
                           shortcut=sc.desktop.shortcut, direction="right", count=2)
    out = act("inspect")
    if mode=="underlying":
        assert not out
        with pytest.raises(batch._BatchYield,match="OBJECT_UNAVAILABLE"):
            act("select","fake")
        sc.point.assert_not_called()
        return
    token=out[0]["token"]
    if mode == "move":
        assert act("move",token)["bounds"] == (100,100,120,120)
    elif mode=="place":
        assert act("place") == dict(verified="place", bounds=(100,100,120,120), method="transform")
        transform.Move.assert_called_once()
        sc.desktop.shortcut.assert_not_called()
    elif mode=="select":
        assert act(mode,token)["verified"]=="select"
        sel.Select.assert_called_once()
    elif mode=="stale":
        rect.left += 1
        with pytest.raises(batch._BatchYield, match="OBJECT_UNAVAILABLE"):
            act("select",token)
        sel.Select.assert_not_called()
    elif mode=="nudge":
        sc.desktop.shortcut.side_effect=lambda k: shift(rect.left+2,rect.top,0)
        assert act("nudge", token)["bounds"][0]==14
        assert sc.desktop.shortcut.call_args_list == [call("right"),call("right")]
    else:
        with pytest.raises(batch._BatchYield,match="RECHECK_TARGET|ACTION_UNCERTAIN"):
            act("nudge",token)
        assert sc.desktop.shortcut.call_count == int(mode=="immobile")
    sc.point.assert_not_called()


@pytest.mark.parametrize("overlap", [False,True])
def test_picker_hits_group_not_child(scene, monkeypatch, overlap):
    scene.fg.return_value=21
    sc=scene.app
    sc.ControlTypeName="ListItemControl"
    sc.ProcessId=44
    sc.GetInvokePattern=lambda:SimpleNamespace(Invoke=Mock(return_value=True))
    state.capture_window_state_text()
    group=Element("Colors",[7],kind="Group")
    group.ProcessId=44
    group.GetChildren=lambda:[sc,sc] if overlap else [sc]
    scene.point.return_value=group
    monkeypatch.setattr(state,"popup_hit",lambda *a:(21,44))
    assert bool(state.popup_action(12,21,0,2)) == (not overlap)


def test_spinner_resolves_through_host_pane(isolated_cursor,monkeypatch):
    import win32process
    sc=isolated_cursor
    sc.root.ProcessId=sc.app.ProcessId=44
    sc.app.ControlTypeName="SpinnerControl"
    sc.app.IsPassword=False
    vp=SimpleNamespace(IsReadOnly=False,Value="0")
    vp.SetValue=Mock(side_effect=lambda value,waitTime:setattr(vp,"Value",value))
    sc.app.GetPattern=lambda _:vp
    pane=Element("host",[19],kind="Pane")
    pane.ProcessId=44
    pane.IsPassword=False
    sc.app.HasKeyboardFocus=True
    monkeypatch.setattr(batch.uia,"GetFocusedControl",lambda:pane)
    sc.desktop.shortcut.side_effect=lambda k:setattr(vp,"Value",k) if k!="ctrl+a" else None
    sc.point.return_value=pane
    monkeypatch.setattr(win32process,"GetWindowThreadProcessId",lambda _:(1,44))
    state.capture_window_state_text()
    step=dict(op="set_number",value=2,index=0,rev=2,window="Doc")
    assert "verified=2" in batch._run_step(sc.desktop,sc.owner,step)
    pane.ProcessId=51
    with pytest.raises(batch._BatchYield):
        batch._run_step(sc.desktop,sc.owner,step)
    vp.SetValue.assert_not_called()
    assert sc.desktop.shortcut.call_args_list==[call("ctrl+a"),call("2")]


@pytest.mark.parametrize("case", ["exact", "ambiguous", "unrelated", "changed", "warning"])
def test_batch_state_follows_only_unique_owned_dialog(monkeypatch, case):
    monkeypatch.setattr(batch, "find_matching_windows", lambda title: [
        dict(hwnd=1 if title=="Doc" else 2, title=title)
    ] * (2 if case=="ambiguous" and title=="Dialog" else 1))
    monkeypatch.setattr(batch, "_foreground_root", Mock(side_effect=[2, 3 if case=="changed" else 2]))
    monkeypatch.setattr(batch, "owned_by", lambda a,b: case!="unrelated")
    monkeypatch.setattr(batch, "input_warning", lambda h: case=="warning")
    monkeypatch.setattr(batch, "menu_of", lambda a,b: False)
    monkeypatch.setattr(batch, "surface_title", lambda h: "Dialog")
    assert batch._state_target("Doc") == ("Dialog" if case=="exact" else "Doc")

@pytest.mark.parametrize("case", ["target", "focus", "unexpected", "stalled", "budget", "overshoot", "interrupt"])
def test_place_tracks_every_step(isolated_cursor, monkeypatch, case):
    sc = isolated_cursor
    ptr = batch.pointer_ops
    obj = sc.app
    monkeypatch.setattr(ptr.uia, "GetFocusedControl", lambda: obj)
    sel = SimpleNamespace(IsSelected=True)
    r = obj.BoundingRectangle
    sent = []
    def arrow(key):
        sent.append(key)
        if case == "focus":
            sel.IsSelected = False
        if case == "stalled":
            return
        dist = 15 if case == "overshoot" and len(sent)==1 else 1
        dx = {"right": dist, "left": -1}.get(key, 0)
        dy = {"down": 1, "up": -1}.get(key, 0)
        r.left += dx
        r.right += dx + (5 if case == "unexpected" else 0)
        r.top += dy
        r.bottom += dy
    def charge(box):
        if case == "budget":
            raise ptr.PointerStop("budget")
        if case == "interrupt" and sent:
            sc.owner.interaction_epoch += 1

    def place():
        return ptr._place(sc.owner, 12, obj, ptr._box(obj), (20, 15), sel, arrow, lambda _: None, charge)
    if case in ("target", "overshoot"):
        result = place()
        assert ptr._at_target(result["bounds"], (10,20,30,40), (20,15))
        assert result["count"] == len(sent)
    else:
        with pytest.raises(ptr.PointerStop):
            place()
        assert len(sent) == int(case!="budget")
    sc.point.assert_not_called()


@pytest.mark.parametrize("case", ["duplicate", "missing", "other", "offscreen", "success", "selected"])
def test_activate_exact_selection(isolated_cursor, monkeypatch, case):
    sc = isolated_cursor
    ptr = batch.pointer_ops
    monkeypatch.setattr(ptr.win32process, "GetWindowThreadProcessId", lambda _: (1,42))
    monkeypatch.setattr(ptr.uia, "CreatePropertyCondition", lambda *a: None)
    sc.app.ControlTypeName = "TabItemControl"
    sc.app.ProcessId = 43 if case=="other" else 42
    sc.app.IsOffscreen = case=="offscreen"
    sc.root.FindAll = lambda *args: [sc.app] * (2 if case=="duplicate" else 0 if case=="missing" else 1)
    pattern = SimpleNamespace(IsSelected=case=="selected")
    def select(waitTime):
        pattern.IsSelected=True
        return True
    pattern.Select=Mock(side_effect=select)
    sc.app.GetPattern=lambda _:pattern
    def act():
        return ptr.activate(sc.owner,12,"TabItem","Save",lambda _:None)
    if case in ("success", "selected"):
        assert "selected" in act()
    else:
        with pytest.raises(ptr.PointerStop):
            act()
    assert pattern.Select.call_count==int(case=="success")


def test_place_rejects_sidebar_before_input():
    ptr = batch.pointer_ops
    panel = Element("Canvas", [7])
    panel.BoundingRectangle = SimpleNamespace(left=0, top=0, right=250, bottom=250)
    panel.NativeWindowHandle = 7
    obj = Element("Drawing", [8], parent=panel)
    with pytest.raises(ptr.PointerStop, match="OBJECT_UNAVAILABLE"):
        ptr._check_viewport(obj, (10,20,30,40), (240,200,260,220))


def test_confirm_parent_selection_by_identity(monkeypatch):
    ptr = batch.pointer_ops
    monkeypatch.setattr(ptr.uia, "ControlsAreSame", lambda a,b: a is b)
    parent = Element("List", [1])
    item = Element("Item", [2], parent=parent)
    other = Element("Item", [3], parent=parent)
    selection = SimpleNamespace(IsSelected=False)
    parent.GetPattern = lambda _: SimpleNamespace(GetSelection=lambda: [item])
    assert ptr._selected(item, selection)
    assert not ptr._selected(other, selection)

@pytest.mark.parametrize("case", ["write", "same", "delayed", "readonly", "protected", "other",
                                  "ambiguous", "repaint", "uncertain", "ignored", "replaced", "drift"])
def test_local_fill_is_verified_without_replay(isolated_cursor, monkeypatch, case):
    sc = isolated_cursor
    ptr = batch.pointer_ops
    monkeypatch.setattr(ptr.win32process, "GetWindowThreadProcessId", lambda _: (1,42))
    monkeypatch.setattr(ptr.uia, "CreatePropertyCondition", lambda *a: None)
    sc.app.ControlTypeName = "EditControl"
    sc.app.ProcessId = 43 if case=="other" else 42
    sc.app.IsPassword = case=="protected"
    pattern = SimpleNamespace(IsReadOnly=case=="readonly", Value="target" if case=="same" else "old")
    sc.app.GetPattern = lambda _:pattern
    reads = []
    def lookup(*args):
        reads.append(1)
        if len(reads)==1:
            if case=="delayed":
                return []
            if case=="repaint":
                raise OSError()
        if case=="drift" and len(reads)>2:
            pattern.Value="old"
        if case=="replaced" and len(reads)>1:
            import copy
            return [copy.copy(sc.app)]
        return [sc.app]*(2 if case=="ambiguous" else 1)
    sc.root.FindAll=lookup
    def write(value, waitTime):
        if case!="ignored":
            pattern.Value=value
        if case=="uncertain":
            raise OSError()
    pattern.SetValue=Mock(side_effect=write)
    def run():
        return ptr.field_action(sc.owner,12,dict(op="fill",text="Save",value="target"),lambda _:None)
    if case in ("write","same","delayed","repaint","uncertain"):
        assert "verified" in run()
    else:
        with pytest.raises(ptr.PointerStop):
            run()
    assert pattern.SetValue.call_count == int(case not in ("same","readonly","protected","other","ambiguous"))
    sc.desktop.shortcut.assert_not_called()


@pytest.mark.parametrize("step", [dict(op="fill",text="N"),dict(op="verify",text="N",selected=True),
                                  dict(op="verify",text="N",timeout=3),dict(op="verify",text="N",typo="O")])
def test_form_validation_precedes_input(run_batch, scene, step):
    with pytest.raises(ValueError):
        run_batch(steps=[dict(op="shortcut",keys="tab"),step])
    scene.desktop.shortcut.assert_not_called()


def test_failed_verification_blocks_following_step_even_when_optional(run_batch, scene, monkeypatch):
    monkeypatch.setattr(batch,"find_matching_windows",lambda _: [dict(hwnd=12,title="app")])
    check=Mock(side_effect=batch._BatchYield("[ITEM_UNRESOLVED] stop"))
    monkeypatch.setattr(batch.pointer_ops,"field_action",check)
    result=run_batch(window="app",stop_on_error=False,
                     steps=[dict(op="verify",text="N",value="private"),dict(op="shortcut",keys="enter")])
    assert "ITEM_UNRESOLVED" in result and "private" not in result and check.called
    scene.desktop.shortcut.assert_not_called()
