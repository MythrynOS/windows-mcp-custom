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
