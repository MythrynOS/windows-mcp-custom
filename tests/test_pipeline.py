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
