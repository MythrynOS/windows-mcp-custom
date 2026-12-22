from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from windows_mcp.tools import pipeline as p

LOOK = dict(op="prefetch", role="Button", text="Next")
GO = dict(op="activate", role="Button", text="Next")


@pytest.fixture
def session(monkeypatch):
    owner = SimpleNamespace(enabled=True, cooperative=True, interaction_epoch=1,
                            checked_epoch=1, _pressed=set(), _mouse_down=False,
                            checkpoint=lambda token: None)
    node = SimpleNamespace(GetRuntimeId=lambda: [123])
    monkeypatch.setattr(p, "enabled", True)
    monkeypatch.setattr(p.thread_affinity, "is_uia_thread", lambda: True)
    monkeypatch.setattr(p.pointer, "foreground", lambda: 10)
    monkeypatch.setattr(p.win32gui, "IsWindowEnabled", lambda h: True)
    monkeypatch.setattr(p.win32gui, "GetWindowText", lambda h: "Dialog")
    monkeypatch.setattr(p.win32process, "GetWindowThreadProcessId", lambda h: (2, 3))
    monkeypatch.setattr(p, "input_warning", lambda h: None)
    monkeypatch.setattr(p.pointer, "_local_target", lambda *a: (None, None, node))
    monkeypatch.setattr(p.pointer, "_box", lambda n: (1, 2, 3, 4))

    def queue(fn, *args):
        future = Future()
        future.set_result(fn(*args))
        return future

    monkeypatch.setattr(p.thread_affinity, "queue_observation", queue)
    token = p.current_token.set(42)
    try:
        yield p.Pipeline(), owner, node
    finally:
        p.current_token.reset(token)


def test_validation(session, monkeypatch):
    lane, owner, _ = session
    check = lambda *steps: lane.check(owner, "Dialog", steps, False, 10)
    assert not check(GO, LOOK)
    for bad in ([LOOK, GO], [dict(op="click"), LOOK], [dict(LOOK, text="")],
                [dict(GO, window="other"), LOOK], [dict(LOOK, ticket="x")]):
        assert "INVALID" in check(*bad)
    assert "UNAVAILABLE" in lane.check(owner, "Dialog", [LOOK], True)
    monkeypatch.setattr(p, "enabled", False)
    assert not check(GO)
    assert "DISABLED" in check(LOOK)


@pytest.mark.parametrize("change", [
    "ok", "generation", "released", "epoch", "title", "hwnd", "focus", "pid", "node",
    "bounds", "expired", "wrong", "missing", "unready", "held", "error",
])
def test_resume_guard(session, monkeypatch, change):
    lane, owner, node = session
    ticket = lane.start(owner, "Dialog", LOOK, 10)
    resume = dict(op="resume", ticket=ticket)
    if change == "epoch":
        owner.interaction_epoch += 1
    elif change == "generation":
        p.current_token.set(43)
    elif change == "released":
        def stop(token):
            raise RuntimeError("cancelled")
        owner.checkpoint = stop
    elif change == "focus":
        monkeypatch.setattr(p.pointer, "foreground", lambda: 11)
    elif change == "pid":
        monkeypatch.setattr(p.win32process, "GetWindowThreadProcessId", lambda h: (2, 4))
    elif change == "node":
        node.GetRuntimeId = lambda: [124]
    elif change == "bounds":
        monkeypatch.setattr(p.pointer, "_box", lambda n: (2, 2, 4, 4))
    elif change == "expired":
        monkeypatch.setattr(p, "TTL", -1)
    elif change == "held":
        owner._mouse_down = True
    elif change == "wrong":
        resume["ticket"] = "wrong"
    elif change in ("unready", "error"):
        job = Future()
        if change == "error":
            job.set_exception(ValueError())
        lane.pending = (*lane.pending[:3], job)
    result = lane.check(owner, "Other" if change == "title" else "Dialog",
                        [GO] if change == "missing" else [resume, GO],
                        False, 11 if change == "hwnd" else 10)
    assert (result is None) == (change == "ok")
    if change == "ok":
        assert "STALE" in lane.check(owner, "Dialog", [resume, GO], False, 10)


@pytest.mark.parametrize("change", ["ok", "wrong_owner", "wrong_title", "replaced", "lost_owner", "expired"])
def test_owned_dialog_resume(session, monkeypatch, change):
    lane, owner, node = session
    probe = dict(LOOK, window="Options")
    assert not lane.check(owner, "Dialog", [dict(op="shortcut", shortcut="f6"), probe], False, 10)
    monkeypatch.setattr(p.pointer, "foreground", lambda: 12)
    monkeypatch.setattr(p.win32gui, "GetWindowText", lambda h: "Dialog" if h == 10 else "Options")
    monkeypatch.setattr(p, "owned_by", lambda parent, child: (parent, child) == (10, 12))
    ticket = lane.start(owner, "Dialog", probe, 10)
    if change == "lost_owner":
        monkeypatch.setattr(p, "owned_by", lambda *_: False)
    elif change == "expired":
        monkeypatch.setattr(p, "TTL", -1)
    elif change == "wrong_owner":
        monkeypatch.setattr(p.win32process, "GetWindowThreadProcessId", lambda h: (2, 4))
    result = lane.check(owner, "Other" if change == "wrong_title" else "Options",
                        [dict(op="resume", ticket=ticket), GO], False, 13 if change == "replaced" else 12)
    assert (result is None) == (change == "ok")


def test_unrelated_foreground_is_never_adopted(session, monkeypatch):
    lane, owner, node = session
    monkeypatch.setattr(p.pointer, "foreground", lambda: 13)
    monkeypatch.setattr(p, "owned_by", lambda *_: False)
    with pytest.raises(p.pointer.PointerStop):
        lane.start(owner, "Dialog", dict(LOOK, window="Options"), 10)


def test_registered_short_flow_and_dialog(session, monkeypatch):
    import inspect
    import re
    from unittest.mock import Mock

    from windows_mcp.tools import batch

    _, owner, _ = session
    owner.checkpoint_current = Mock()
    owner.record_step_current = Mock()
    server, desktop = Mock(), Mock()
    server.tool.return_value = lambda fn: setattr(server, "execute", inspect.unwrap(fn))
    monkeypatch.setattr(batch, "get_controller", lambda: owner)
    monkeypatch.setattr(batch, "escape_guard", Mock(reset=lambda: False, is_aborted=lambda: False))
    monkeypatch.setattr(batch, "_sleep_interruptible", Mock())
    monkeypatch.setattr(batch, "input_warning", lambda h: "")
    titles = {"Dialog": 10, "Options": 12}
    active = [10]
    monkeypatch.setattr(batch, "_foreground_root", lambda: active[0])
    monkeypatch.setattr(p.pointer, "foreground", lambda: active[0])
    monkeypatch.setattr(p.win32gui, "GetWindowText", lambda h: "Dialog" if h == 10 else "Options")
    monkeypatch.setattr(p, "owned_by", lambda a, b: (a, b) == (10, 12))
    monkeypatch.setattr(batch, "find_matching_windows",
                        lambda title: [dict(title=title, hwnd=titles[title])])
    monkeypatch.setattr(batch, "resolve_window_hwnd", lambda title: (titles[title], title, None))
    monkeypatch.setattr(p.pointer, "field_action", lambda *args: "verified")
    desktop.shortcut.side_effect = lambda key: active.__setitem__(0, 12)
    batch.register(server, get_desktop=lambda: desktop, get_analytics=lambda: None)
    with pytest.raises(ValueError):
        server.execute(steps=["key f6", "go Button"], window="Dialog")
    desktop.shortcut.assert_not_called()
    pending = server.execute(steps=["key f6", dict(LOOK, window="Options")], window="Dialog")
    assert "PIPELINE_PENDING" in pending, pending
    ticket = re.search(r"ticket=(\w+)", pending)[1]
    done = server.execute(steps=["resume " + ticket, "see Button Next"], window="Options")
    assert "Batch 完成" in done, done
    assert "STALE" in server.execute(steps=["resume " + ticket, "key f6"], window="Options")
    desktop.shortcut.assert_called_once_with("f6")
    inspect_image = Mock(return_value=[])
    monkeypatch.setattr(p.pointer, "graphic", inspect_image)
    mixed = server.execute(steps=["key f6", dict(op="graphic", loc=[20, 30])], window="Options")
    assert "Batch 完成" in mixed, mixed
    inspect_image.assert_called_once()


def test_pending_dialog_waits_for_enablement(session, monkeypatch):
    lane, owner, _ = session
    monkeypatch.setattr(p.pointer, "foreground", lambda: 12)
    monkeypatch.setattr(p.win32gui, "GetWindowText", lambda h: "Dialog" if h == 10 else "Options")
    states = iter([False, True])
    monkeypatch.setattr(p, "owned_by", lambda a,b: next(states, True))
    monkeypatch.setattr(p.win32gui, "IsWindowEnabled", lambda h: False)
    target = p.Target("Dialog", 10, 3, p.current_token.get(), 1, "Button", "Next", "Options")
    assert target.resolve(owner, .25).hwnd == 12
