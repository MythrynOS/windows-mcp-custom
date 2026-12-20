"""Offline tests. Never request elevation or send desktop input."""
import unittest
from unittest.mock import patch

from windows_mcp.desktop import window_access as access
from windows_mcp.tools import window_state as state
from windows_mcp.tools import batch


class AccessTests(unittest.TestCase):
    target = [42, 10, 11111, 12288, 100, 100, 400, 400]

    def test_prefer_actual_title(self):
        chat = {"title": "discussion of Example"}
        app = {"title": "Example_Client"}
        self.assertEqual(state._best_matches([chat, app], ["example"]), [app])
        self.assertEqual(state._best_matches([chat, app], ["example_client"]), [app])
        self.assertEqual(state._best_matches([app, app], ["example"]), [app, app])

    def test_ambiguous(self):
        with patch.object(state, "find_matching_windows", return_value=[{}, {}]):
            with self.assertRaisesRegex(RuntimeError, "WINDOW_AMBIGUOUS"):
                state.resolve_window_hwnd("duplicate")

    def test_bounds(self):
        access.validate(self.target, [[120, 120], [101, 101, 380, 390]])
        for actions in [[], [[110, 110]]*5, [[110, 110, 111]], [[110, 400]],
                        [[150, 120, 410, 120]], [[False, 123]], [["100", 111]]]:
            with self.assertRaises(ValueError):
                access.validate(self.target, actions)

    def test_warning(self):
        with patch.object(access, "window_pid", return_value=10), patch.object(access, "process_info") as token:
            token.side_effect = [(0, 12288, False), (0, 8192, False)]
            self.assertIn("[UIPI]", access.input_warning(42))
            token.side_effect = [(0, 8192, False), (0, 8192, False)]
            self.assertEqual("", access.input_warning(42))
            token.side_effect = OSError()
            self.assertIn("ACCESS_UNKNOWN", access.input_warning(42))

    def test_no_input_on_mismatch(self):
        with patch.object(batch, "input_warning", return_value="[UIPI]"), \
                patch.object(batch, "escape_guard"), patch.object(batch, "_fast_click") as click:
            with self.assertRaisesRegex(batch._BatchYield, "UIPI"):
                batch._run_step(None, None, {"op": "click", "loc": [200, 200]})
            click.assert_not_called()

    def test_no_fallback_to_other_windows(self):
        with patch.object(batch, "resolve_window_hwnd", side_effect=RuntimeError()):
            with self.assertRaises(RuntimeError):
                batch._resolve_step_scope({"window": "gone"}, {})

    def test_stale_target(self):
        with patch.object(access, "process_info", return_value=(0, 12288, False)), \
                patch.object(access, "identity", return_value=[]):
            self.assertEqual(12, access.dispatch(self.target, [[140, 140]], 1))

    def simulate(self, *, consent=1, expired=False, stop_after_down=False, obscured=False):
        # No Win32 input or dialogs. Only the watchdog and local clock are real.
        with patch.object(access, "process_info", return_value=(0, 12288, False)), \
                patch.object(access, "identity", return_value=self.target), \
                patch.object(access, "window_pid", return_value=10), \
                patch.object(access.time, "sleep"), patch.object(access, "u") as api:
            def label(handle, buf, size):
                buf.value = "Test target"
                return len(buf.value)

            def read_cursor(ptr):
                ptr._obj.x, ptr._obj.y = api.SetCursorPos.call_args.args
                return True

            api.GetWindowTextW.side_effect = label
            api.MessageBoxW.return_value = consent
            api.GetForegroundWindow.return_value = 42
            api.GetAsyncKeyState.side_effect = lambda vk: (
                0x8000 if vk == 27 and stop_after_down and api.mouse_event.called else 0)
            api.GetAncestor.return_value = 99 if obscured else 42
            api.WindowFromPoint.return_value = 43
            api.GetCursorPos.side_effect = read_cursor
            until = 0 if expired else access.time.monotonic_ns() + 5_000_000_000
            result = access.dispatch(self.target, [[120, 110, 240, 330], [150, 150]], until)
            return result, [event.args[0] for event in api.mouse_event.call_args_list]

    def test_cancel_no_input(self):
        self.assertEqual(self.simulate(consent=2), (11, []))

    def test_expiry_no_input(self):
        self.assertEqual(self.simulate(expired=True), (14, []))

    def test_obscured_no_input(self):
        self.assertEqual(self.simulate(obscured=True), (12, []))

    def test_escape_releases_left_button_and_stops(self):
        self.assertEqual(self.simulate(stop_after_down=True), (10, [2, 4]))

    def test_reviewed_drag_and_click(self):
        self.assertEqual(self.simulate(), (0, [2, 4, 2, 4]))

class SessionTests(unittest.TestCase):
    def test_no_implicit_elevation(self):
        with patch.object(access, "_active", None), patch.object(access, "_launch") as launch:
            self.assertIn("SESSION_CLOSED", access.session_request("pointer_send", 42, [[120, 120]]))
            launch.assert_not_called()

    def test_host_receives_two_batches_one_prompt(self):
        import os
        import secrets
        import threading
        from contextlib import closing
        target = AccessTests.target
        nonce = secrets.randbits(128)
        pid = os.getpid()
        until = access.time.monotonic_ns()+3_000_000_000
        results = []
        def client():
            results.append(access._session_child(target, [nonce, pid, 1], until))

        with closing(access._listen(nonce)) as server, \
                patch.object(access, "process_info", return_value=(1, 8192, False)), \
                patch.object(access, "_approve", return_value=0) as approve, \
                patch.object(access, "_perform", return_value=0) as send, \
                patch.object(access, "identity", return_value=target), patch.object(access, "u") as api:
            api.GetAsyncKeyState.return_value = 0
            api.GetForegroundWindow.return_value = 42
            thread = threading.Thread(target=client, daemon=True)
            thread.start()
            try:
                access._accept(server, pid, until, thread.is_alive)
                self.assertEqual(server.receive(until), 0)
                for i in (1, 2):
                    server.send([i, until, [[120, 150]]])
                    self.assertEqual(server.receive(until), [i, 0])
                server.send(None)
            finally:
                server.close()
                thread.join(1)
            self.assertEqual(approve.call_count, 1)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(results, [0])

    def test_disconnect_disarms(self):
        import os
        import secrets
        from contextlib import closing
        nonce = secrets.randbits(128)
        with closing(access._listen(nonce)) as server, closing(access._connect(nonce, os.getpid())) as client:
            until = access.time.monotonic_ns()+1_000_000_000
            access._accept(server, os.getpid(), until, lambda: True)
            self.assertTrue(access.k.PeekNamedPipe(client.handle, None, 0, None, None, None))
            server.close()
            with self.assertRaises(OSError):
                client.receive(until)

    def test_wrong_peer_rejected(self):
        import secrets
        from contextlib import closing
        nonce = secrets.randbits(128)
        with closing(access._listen(nonce)), self.assertRaises(OSError):
            access._connect(nonce, 0)

    def test_esc_idle_and_focus_change(self):
        from unittest.mock import Mock
        link = Mock()
        link.receive.side_effect = lambda until, guard: guard()
        with patch.object(access, "u") as api, patch.object(access, "_perform") as send:
            api.GetAsyncKeyState.return_value = 0x8000
            self.assertEqual(access._serve(link, AccessTests.target, 1), 10)
            api.GetAsyncKeyState.return_value = 0
            api.GetForegroundWindow.return_value = 43
            self.assertEqual(access._serve(link, AccessTests.target, 1), 12)
            send.assert_not_called()

    def test_replay_and_deadline(self):
        from unittest.mock import Mock
        link = Mock()
        with patch.object(access, "_perform") as send:
            link.receive.return_value = [2, 1, [[120, 120]]]
            self.assertEqual(access._serve(link, AccessTests.target, 1), 15)
            link.receive.return_value = [1, 1, [[120, 120]]]
            self.assertEqual(access._serve(link, AccessTests.target, 1), 14)
            send.assert_not_called()
