import threading

import pytest

from windows_mcp.desktop.control import ControlBlocked, ControlCoordinator
from windows_mcp.desktop.control_context import current_request_closed


def rotating():
    owner = ControlCoordinator()
    owner.cooperative = True
    owner._state = 'ready'
    token = owner.begin_call("Batch")
    owner._rotation_done = threading.Event()
    owner._rotating = True
    return owner, token


def test_short_rotation_keeps_same_lease():
    owner, token = rotating()

    def complete():
        assert owner._lock.acquire(blocking=False)
        owner._lock.release()
        owner._rotating = False
        owner._rotation_done.set()

    timer = threading.Timer(.005, complete)
    timer.start()
    try:
        owner.checkpoint(token)
    finally:
        timer.join()
    assert owner._generation == token


@pytest.mark.parametrize("reason", ["esc", "released", "fault", "closed", "timeout", "paused"])
def test_rotation_does_not_override_stop(reason):
    owner, token = rotating()
    closed = threading.Event()
    marker = current_request_closed.set(closed)
    try:
        def wait(timeout):
            assert 0 < timeout <= .05
            if reason == "timeout":
                return False
            if reason == "esc":
                owner._fast_takeover = True
            elif reason == "released":
                owner.release()
            elif reason == "fault":
                owner._emergency = True
            elif reason == "closed":
                closed.set()
            elif reason == "paused":
                owner.pause_for_capture()
            owner._rotating = False
            return True

        owner._rotation_done.wait = wait
        with pytest.raises(ControlBlocked) as err:
            owner.checkpoint(token)
        assert err.value.code == "CONTROL_PREEMPTED"
        if reason == "timeout":
            assert "hook_rotation" in str(err.value)
        if reason == "esc":
            assert err.value.status["state"] == "user"
    finally:
        current_request_closed.reset(marker)
