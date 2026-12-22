"""Cross-application recovery, with no generated desktop input."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from windows_mcp.desktop import control, independent_pointer as ptr
from windows_mcp.desktop.control_context import StepCounter, current_steps, current_token
from windows_mcp.tools import batch


@pytest.mark.parametrize("case", ["live", "stalled", "late", "stale", "exclusive", "cancelled"])
def test_cooperative_progress_never_revives_a_lost_lease(monkeypatch, case):
    owner = control.ControlCoordinator()
    owner._state = "ready"
    owner.cooperative = case != "exclusive"
    monkeypatch.setattr(owner, "_notify", Mock())
    clock = [control.time.monotonic()]
    monkeypatch.setattr(control.time, "monotonic", lambda: clock[0])
    token = owner.begin_call("Batch")
    t = current_token.set(token + (case == "stale"))
    c = current_steps.set(StepCounter())
    try:
        clock[0] += 30.1 if case == "late" else 19
        if case == "cancelled":
            owner.release()
        if case != "stalled":
            owner.record_step_current()
        clock[0] += 12
        assert owner.status()["state"] == ("ai" if case == "live" else "ready")
        clock[0] += 19
        assert owner.status()["state"] == "ready"
    finally:
        current_steps.reset(c)
        current_token.reset(t)
        owner.end_call(token)


@pytest.mark.parametrize("got", [True, False])
def test_select_only_once_even_when_provider_throws(monkeypatch, got):
    item = Mock(ControlTypeName="ListItemControl", Name="Profile", IsEnabled=True, IsOffscreen=False)
    item.BoundingRectangle = SimpleNamespace(left=1, top=2, right=5, bottom=7)
    pattern = item.GetSelectionItemPattern()
    pattern.IsSelected = got
    pattern.Select.side_effect = RuntimeError("ambiguous")
    monkeypatch.setattr(ptr, "guard", Mock())
    monkeypatch.setattr(ptr, "element", Mock(return_value=item))
    monkeypatch.setattr(ptr.uia, "ControlsAreSame", lambda a, b: a is b)
    def choose():
        return ptr._try_node(Mock(), 1, 2, 3, item, item)
    if got:
        assert choose() == "Select"
    else:
        with pytest.raises(ptr.PointerStop, match="ACTION_UNCERTAIN"):
            choose()
    pattern.Select.assert_called_once()
    item.GetInvokePattern.assert_not_called()


@pytest.mark.parametrize("active", [True, False])
def test_obscured_graphic_only_waits_on_same_foreground(monkeypatch, active):
    wait = Mock()
    monkeypatch.setattr(ptr, "foreground", lambda: 42 if active else 43)
    monkeypatch.setattr(ptr.win32gui, "IsWindowEnabled", lambda hwnd: True)
    monkeypatch.setattr(ptr, "guard", Mock(side_effect=[ptr.PointerStop("[FOCUS_CHANGED]"), None]))
    if active:
        assert ptr._settle_graphic_hit(Mock(), 42, (1, 2), wait)
        wait.assert_called_once()
    else:
        with pytest.raises(ptr.PointerStop):
            ptr._settle_graphic_hit(Mock(), 42, (1, 2), wait)
        wait.assert_not_called()


def test_wait_alias_validated_before_dispatch():
    assert batch._parse_steps([dict(op="wait", seconds=.7)])[0]["duration"] == .7
    with pytest.raises(ValueError):
        batch._parse_steps([dict(op="wait", seconds=.7, duration=.5)])
    for invalid in (True, float("nan"), -1, 11):
        with pytest.raises(ValueError):
            batch._validate_input_steps(batch._parse_steps([dict(op="wait", seconds=invalid)]))
    batch._validate_input_steps([dict(op="verify", role="TabItem", text="Profile", timeout=3)])
    batch._validate_input_steps([dict(op="await_window", name="Document", timeout=8)])


@pytest.mark.parametrize("acquired", [True, False])
def test_cooperative_watchdog_only_tolerates_short_contention(acquired):
    from windows_mcp.desktop.control_worker import refresh_deadline
    owner = control.ControlCoordinator()
    owner.cooperative = True
    owner._state = "ai"
    owner._visual_armed = True
    owner._lock = Mock()
    owner._lock.acquire.side_effect = [False, acquired]
    refresh_deadline(owner, control.time.monotonic())
    assert owner._suppress == acquired
    assert owner._emergency != acquired
    assert owner._lock.release.call_count == int(acquired)


@pytest.mark.parametrize("kind", ["key", "mouse", "raw_input"])
def test_callback_burst_keeps_monitor_alive_without_extending_tool_lease(monkeypatch, kind):
    from windows_mcp.desktop.control_worker import _pump_alive
    owner = control.ControlCoordinator()
    owner._thread_beat = 0
    owner._pump_idle = False
    owner._active_call_since = 1
    callback = "physical_" + kind if kind != "raw_input" else kind
    monkeypatch.setattr(control.control_hooks, callback, Mock(return_value=12))
    for n in range(12):
        now = 100 + .25 * n
        monkeypatch.setattr(control.time, "monotonic", lambda: now)
        if kind == "raw_input":
            owner._raw_input(1)
        else:
            assert getattr(owner, "_" + callback)(0, 1, 2) == 12
        assert _pump_alive(owner, now)
    assert owner._active_call_since == 1
    assert not _pump_alive(owner, now + 1.1)
