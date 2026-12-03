from __future__ import annotations

import ctypes
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image

import _tracked_config  # noqa: F401  (before csp_mcp: pins the tracked config)
from csp_mcp import hidden_backend as hb
from csp_mcp import win32_backend as win
from csp_mcp.controller import CspController
from csp_mcp.errors import BridgeError

REAL_USER32 = ctypes.WinDLL("user32")


class FakeProcess:
    def __init__(self, executable: Path, desktop: str) -> None:
        self.executable, self.desktop = executable, desktop
        self.pid = 0
        self.alive = False
        self.exit_on_close = True
        self.terminated = False
        self.released = False

    def start(self) -> int:
        self.pid, self.alive = 4242, True
        return self.pid

    def running(self) -> bool:
        return self.alive

    def exit_code(self):
        return None if self.alive else 0

    def wait(self, _seconds: float) -> bool:
        if self.exit_on_close:
            self.alive = False
        return not self.alive

    def terminate_tree(self) -> None:
        self.terminated, self.alive = True, False

    def release(self) -> None:
        self.released = True


class FakeGuard:
    def __init__(self) -> None:
        self.snapshot_dir = None
        self.pending: list[Path] = []
        self.restores = 0

    def pending_snapshots(self):
        return list(self.pending)

    def snapshot(self):
        self.snapshot_dir = Path("snap-1")
        return {"snapshotId": "snap-1", "copiedFiles": 3, "recordedFiles": 9}

    def record_end_state(self) -> None:
        self.end_recorded = True

    def add_markers(self, names) -> None:
        self.markers = list(names)

    def restore(self):
        self.restores += 1
        self.snapshot_dir = None
        return {"restored": True, "residualDifferenceCount": 0}

    def adopt(self, path: Path) -> None:
        self.snapshot_dir = path

    def discard(self) -> None:
        self.snapshot_dir = None


class FakeDesktop:
    name = "csp-mcp-hidden-test"
    path = "WinSta0\\csp-mcp-hidden-test"

    def __init__(self, on_worker: bool = True) -> None:
        self._on_worker = on_worker

    def on_worker(self) -> bool:
        return self._on_worker

    def windows(self) -> list[int]:
        return []


class HiddenSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.closes: list[int] = []
        patcher = patch.object(hb.user32, "PostMessageW",
                               side_effect=lambda hwnd, message, wparam, lparam: self.closes.append(hwnd) or 1)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, processes):
        self.processes = processes
        self.guard = FakeGuard()
        self.created: list[FakeProcess] = []

        def factory(executable, desktop):
            process = FakeProcess(executable, desktop)
            self.created.append(process)
            return process

        session = hb.HiddenSession(Path("CLIPStudioPaint.exe"), FakeDesktop(), self.guard,
                                   processes=lambda: list(self.processes), process_factory=factory)
        session.main_window = lambda: 77  # type: ignore[method-assign]
        session.tree_wait_seconds = 0
        return session

    def test_start_refuses_while_any_csp_process_exists(self) -> None:
        session = self.make([hb.ProcessEntry(10, 1, "CLIPStudioPaint.exe")])
        with self.assertRaises(BridgeError) as raised:
            session.start()
        self.assertEqual(raised.exception.code, "E_POLICY_DENIED")
        self.assertIsNone(self.guard.snapshot_dir)
        self.assertEqual(self.created, [])
        session = self.make([hb.ProcessEntry(11, 1, "CLIPStudio.exe")])
        with self.assertRaises(BridgeError):
            session.start()

    def test_start_refuses_with_an_unrestored_snapshot(self) -> None:
        session = self.make([])
        self.guard.pending = [Path("old")]
        with self.assertRaises(BridgeError) as raised:
            session.start()
        self.assertEqual(raised.exception.code, "E_RECOVERY_REQUIRED")
        self.assertEqual(self.created, [])

    def test_start_snapshots_first_and_close_restores(self) -> None:
        session = self.make([])
        started = session.start()
        try:
            self.assertEqual(started["processId"], 4242)
            self.assertEqual(self.created[0].desktop, FakeDesktop.path)
            self.assertEqual(session.state, "running")
            self.processes = [hb.ProcessEntry(4242, 1, "CLIPStudioPaint.exe"),
                              hb.ProcessEntry(4243, 4242, "CLIPStudioPaintHelper.exe")]
            self.assertEqual(session.foreign_csp(), [])  # its own tree is not foreign
            self.processes = []
            report = session.close(force=False)
        finally:
            session._stop_monitor()
        self.assertTrue(report["closed"])
        self.assertEqual(self.closes, [77])  # WM_CLOSE to CSP's main window
        self.assertTrue(report["restore"]["restored"])
        self.assertTrue(self.guard.end_recorded)
        self.assertEqual(self.guard.restores, 1)
        self.assertEqual(session.state, "idle")
        self.assertTrue(self.created[0].released)

    def test_close_without_force_reports_a_prompt_and_keeps_running(self) -> None:
        session = self.make([])
        session.start()
        try:
            self.created[0].exit_on_close = False
            report = session.close(force=False, timeout_seconds=0)
            self.assertFalse(report["closed"])
            self.assertEqual(session.state, "running")
            self.assertEqual(self.guard.restores, 0)
            report = session.close(force=True, timeout_seconds=0)
            self.assertTrue(report["closed"])
            self.assertTrue(self.created[0].terminated)
            self.assertEqual(self.guard.restores, 1)
        finally:
            session._stop_monitor()

    def test_user_started_csp_closes_ours_and_defers_the_restore(self) -> None:
        session = self.make([])
        session.start()
        session._stop_monitor()
        self.created[0].exit_on_close = False
        self.processes = [hb.ProcessEntry(4242, 1, "CLIPStudioPaint.exe"), hb.ProcessEntry(9000, 1, "CLIPStudioPaint.exe")]
        session.check_once()
        self.assertTrue(self.created[0].terminated)
        self.assertIsNone(session.process)
        self.assertEqual(session.state, "restorePending")
        self.assertEqual(self.guard.restores, 0)
        self.assertIn("foreignCsp", [item["event"] for item in session.events])
        with self.assertRaises(BridgeError):
            session.restore_pending()
        # Server exit leaves a deferred restore pending: it never runs unattended.
        self.processes = []
        session.shutdown()
        self.assertEqual(self.guard.restores, 0)
        self.assertEqual(session.state, "restorePending")
        self.assertTrue(session.restore_pending()["restored"])
        self.assertEqual(session.state, "idle")

    def test_unexpected_exit_restores_when_no_other_csp_runs(self) -> None:
        session = self.make([])
        session.start()
        session._stop_monitor()
        self.created[0].alive = False
        session.check_once()
        self.assertIsNone(session.process)
        self.assertEqual(self.guard.restores, 1)
        self.assertIn("exitedUnexpectedly", [item["event"] for item in session.events])

    def test_failed_process_start_drops_the_snapshot(self) -> None:
        session = self.make([])

        def broken(executable, desktop):
            process = FakeProcess(executable, desktop)
            process.start = MagicMock(side_effect=BridgeError("E_CAPABILITY_UNAVAILABLE", "no"))  # type: ignore[method-assign]
            return process

        session._process_factory = broken
        with self.assertRaises(BridgeError):
            session.start()
        self.assertEqual(self.guard.restores, 1)
        self.assertIsNone(session.process)


class PostedInputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.posted: list[tuple[int, int, int, int]] = []
        self.states: list[bytes] = []
        mock = MagicMock()
        mock.PostMessageW.side_effect = lambda hwnd, message, wparam, lparam: self.posted.append(
            (hwnd, message, wparam, lparam)) or 1
        mock.MapVirtualKeyW.return_value = 0
        mock.AttachThreadInput.return_value = 1
        mock.GetFocus.return_value = 200
        mock.GetGUIThreadInfo.return_value = 0
        mock.GetKeyboardState.return_value = 1
        mock.SetKeyboardState.side_effect = lambda state: self.states.append(bytes(state)) or 1
        mock.ScreenToClient.return_value = 1
        mock.GetSystemMetrics.side_effect = REAL_USER32.GetSystemMetrics
        session = SimpleNamespace(pid=4242, main_window=lambda: 100)
        self.hooks = hb.HiddenHooks(FakeDesktop(), session)  # type: ignore[arg-type]
        self.hooks.window_at_point = lambda x, y: 300  # type: ignore[method-assign]
        self.patches = [
            patch.object(hb, "user32", mock),
            patch.object(hb, "_thread_of", return_value=7),
            patch.object(hb.time, "sleep"),
            patch.object(win.user32, "SendInput", side_effect=AssertionError("SendInput in hidden mode")),
        ]
        for item in self.patches:
            item.start()
        win.set_hidden_hooks(self.hooks)

    def tearDown(self) -> None:
        win.set_hidden_hooks(None)
        for item in reversed(self.patches):
            item.stop()

    def messages(self) -> list[tuple[int, int]]:
        return [(message, wparam) for _hwnd, message, wparam, _lparam in self.posted]

    def test_shortcut_holds_modifiers_in_the_shared_key_state(self) -> None:
        win.send_chord(["CTRL", "SHIFT", "S"])
        self.assertEqual(
            self.messages(),
            [(hb.WM_KEYDOWN, 0x11), (hb.WM_KEYDOWN, 0x10), (hb.WM_KEYDOWN, 0x53),
             (hb.WM_KEYUP, 0x53), (hb.WM_KEYUP, 0x10), (hb.WM_KEYUP, 0x11)],
        )
        self.assertTrue(all(hwnd == 200 for hwnd, *_rest in self.posted))
        self.assertEqual(self.states[0][0x11], 0x80)
        self.assertEqual(self.states[1][0x10], 0x80)
        self.assertEqual(self.states[-1][0x11], 0)
        self.assertEqual(self.states[-1][0x10], 0)
        self.assertEqual(self.states[-1][0xA2], 0)
        self.assertFalse(self.hooks._holding())
        self.assertEqual(self.hooks._attached_thread, 0)

    def test_alt_combinations_use_system_key_messages_unless_ctrl_is_held(self) -> None:
        win.send_chord(["ALT", "BACKSPACE"])
        self.assertEqual([message for message, _ in self.messages()],
                         [hb.WM_SYSKEYDOWN, hb.WM_SYSKEYDOWN, hb.WM_SYSKEYUP, hb.WM_SYSKEYUP])
        self.assertTrue(self.posted[1][3] & 0x20000000)
        self.posted.clear()
        win.send_chord(["CTRL", "ALT", "F9"])
        self.assertEqual({message for message, _ in self.messages()}, {hb.WM_KEYDOWN, hb.WM_KEYUP})

    def test_click_and_drag_are_posted_in_client_coordinates(self) -> None:
        win.click_pointer(640, 360)
        lparam = (360 << 16) | 640
        self.assertEqual(
            [(hwnd, message, wparam, value) for hwnd, message, wparam, value in self.posted],
            [(300, hb.WM_MOUSEMOVE, 0, lparam), (300, hb.WM_LBUTTONDOWN, hb.MK_LBUTTON, lparam),
             (300, hb.WM_LBUTTONUP, 0, lparam)],
        )
        self.posted.clear()
        win.drag_pointer((100, 100), (200, 150), button="left", duration=0.1)
        messages = [message for _hwnd, message, _w, _l in self.posted]
        self.assertEqual(messages[1], hb.WM_LBUTTONDOWN)
        self.assertEqual(messages[-1], hb.WM_LBUTTONUP)
        self.assertTrue(all(w == hb.MK_LBUTTON for _h, m, w, _l in self.posted[2:-1] if m == hb.WM_MOUSEMOVE))
        self.assertEqual(self.posted[-1][3], (150 << 16) | 200)

    def test_key_up_follows_the_focus_when_the_key_down_closed_its_window(self) -> None:
        hb.user32.PostMessageW.side_effect = lambda hwnd, message, wparam, lparam: (
            self.posted.append((hwnd, message, wparam, lparam)) or (0 if (hwnd, message) == (200, hb.WM_KEYUP) else 1))
        hb.user32.IsWindow.return_value = 0
        hb.user32.GetFocus.side_effect = [200, 200, 210]
        win.send_chord(["ENTER"])
        self.assertEqual([(hwnd, message) for hwnd, message, _w, _l in self.posted],
                         [(200, hb.WM_KEYDOWN), (200, hb.WM_KEYUP), (210, hb.WM_KEYUP)])

    def test_unverified_input_is_refused(self) -> None:
        cases = [
            lambda: win.send_unicode_text("abc"),
            lambda: win.scroll_pointer(10, 10, delta=1),
            lambda: win.click_pointer(10, 10, button="right"),
            lambda: win.click_pointer(10, 10, count=2),
            lambda: win.drag_pointer((1, 1), (5, 5), button="middle", duration=0.1),
            lambda: self.hooks.send_inputs([win.INPUT(type=win.INPUT_KEYBOARD, ki=win.KEYBDINPUT(0, 65, win.KEYEVENTF_UNICODE, 0, 0))]),
            lambda: self.hooks.send_inputs([win._absolute_mouse_input(5, 5, win.MOUSEEVENTF_WHEEL, 120)]),
            lambda: win.set_window_state(1, "maximize"),
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(BridgeError) as raised:
                case()
            self.assertEqual(raised.exception.code, "E_CAPABILITY_UNAVAILABLE")
        self.assertEqual(self.posted, [])

    def test_hidden_state_replaces_visible_desktop_readings(self) -> None:
        self.assertEqual(win.get_last_input(), (hb.HIDDEN_INPUT_TICK, hb.HIDDEN_IDLE_MS))
        self.assertEqual(win.pressed_input_keys(), [])
        self.assertTrue(win.rect_fully_inside_virtual_screen((-50000, -50000, -40000, -40000)))
        with patch.object(self.hooks, "foreground_window", return_value=555):
            self.assertEqual(win.foreground_window(), 555)

    def test_focus_never_touches_the_foreground(self) -> None:
        record = SimpleNamespace(fingerprint="f")
        with (
            patch.object(win.win32gui, "IsWindow", return_value=True),
            patch.object(win, "_assert_window_side_effect_preconditions", return_value=record),
            patch.object(win, "_record_window", return_value=record),
            patch.object(win.win32gui, "SetForegroundWindow", side_effect=AssertionError("focus")),
            patch.object(win.win32gui, "ShowWindow", side_effect=AssertionError("show")),
        ):
            self.assertIs(win.focus_window(123), record)

    def test_reset_releases_a_held_button_and_modifiers(self) -> None:
        self.hooks.send_inputs([win._key(0x11, False)])
        self.hooks.send_inputs([win._absolute_mouse_input(50, 50, win.MOUSEEVENTF_LEFTDOWN)])
        self.assertTrue(self.hooks._holding())
        self.hooks.reset_input()
        self.assertEqual(self.posted[-1][1], hb.WM_LBUTTONUP)
        self.assertEqual(self.states[-1][0x11], 0)
        self.assertFalse(self.hooks._holding())
        self.assertEqual(self.hooks._attached_thread, 0)


class CspWindowClassTests(unittest.TestCase):
    def test_only_csp_classes_and_standard_dialogs_count(self) -> None:
        self.assertTrue(hb.is_csp_class("742DEA58-ED6B-4402-BC11-20DFC6D08040"))
        self.assertTrue(hb.is_csp_class("742DEA58-ED6B-4402-BC11-20DFC6D08040-6571DDC4-B3AA-45e4-9D35-57C0C1E90AD5"))
        self.assertTrue(hb.is_csp_class("#32770"))
        for name in ("UAC_InputIndicatorOverlayWnd", "UAC Input Indicator", "SysShadow", "IME", ""):
            with self.subTest(name=name):
                self.assertFalse(hb.is_csp_class(name))

    def test_input_indicator_windows_in_csp_process_are_not_csp_windows(self) -> None:
        hooks = hb.HiddenHooks(FakeDesktop(), SimpleNamespace(pid=4242, main_window=lambda: 1))  # type: ignore[arg-type]
        classes = {1: "742DEA58-ED6B-4402-BC11-20DFC6D08040", 2: "UAC Input Indicator", 3: "#32770"}
        with (
            patch.object(hb, "_pid_of", return_value=4242),
            patch.object(hb, "_class", side_effect=lambda hwnd: classes[hwnd]),
            patch.object(hb.user32, "GetAncestor", side_effect=lambda hwnd, flag: hwnd),
        ):
            self.assertTrue(hooks.window_belongs_to_main(3, 1))
            self.assertFalse(hooks.window_belongs_to_main(2, 1))
            with patch.object(hooks.desktop, "windows", return_value=[2, 1, 3]):
                self.assertEqual(hooks.own_windows(), [1, 3])


class HookGuardTests(unittest.TestCase):
    def test_hooks_refuse_calls_off_the_worker_thread(self) -> None:
        hooks = hb.HiddenHooks(FakeDesktop(on_worker=False), SimpleNamespace(pid=1, main_window=lambda: 0))  # type: ignore[arg-type]
        for call in (hooks.foreground_window, lambda: hooks.grab((0, 0, 10, 10)), lambda: hooks.send_inputs([]),
                     lambda: hooks.own_windows()):
            with self.subTest(call=call), self.assertRaises(BridgeError):
                call()
        win.set_hidden_hooks(hooks)
        try:
            with self.assertRaises(BridgeError):
                win.enum_csp_windows(Path("CLIPStudioPaint.exe"))
        finally:
            win.set_hidden_hooks(None)

    def test_grab_composes_csp_windows_bottom_to_top(self) -> None:
        hooks = hb.HiddenHooks(FakeDesktop(), SimpleNamespace(pid=1, main_window=lambda: 0))  # type: ignore[arg-type]
        rects = {1: (0, 0, 4, 4), 2: (1, 1, 3, 3)}
        colors = {1: b"\x00\x00\xff\xff", 2: b"\xff\x00\x00\xff"}  # BGRA red, blue

        def fake_print(hwnd):
            left, top, right, bottom = rects[hwnd]
            return colors[hwnd] * ((right - left) * (bottom - top)), right - left, bottom - top

        with (
            patch.object(hooks, "own_windows", return_value=[2, 1]),  # 2 is on top
            patch.object(hb, "_paintable", return_value=True),
            patch.object(hb, "_rect", side_effect=lambda hwnd: rects[hwnd]),
            patch.object(hb, "print_window", side_effect=fake_print),
        ):
            image = hooks.grab((0, 0, 4, 4))
        self.assertIsInstance(image, Image.Image)
        self.assertEqual(image.getpixel((0, 0)), (255, 0, 0))
        self.assertEqual(image.getpixel((2, 2)), (0, 0, 255))
        with patch.object(hooks, "own_windows", return_value=[]), self.assertRaises(BridgeError):
            hooks.grab((0, 0, 4, 4))


class HiddenControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.controller = CspController()
        self.controller.settings = replace(self.controller.settings, backend="hidden")
        self.controller.hidden_desktop = FakeDesktop()
        self.controller._hidden_hooks = MagicMock()

    def test_unverified_tools_are_refused_before_they_run(self) -> None:
        for name in ("scroll", "type_text", "window_action", "capture_new_dialog", "confirm_blank_comic",
                     "choose_page_copy_warning", "accept_cst_conversion_warning"):
            operation = getattr(self.controller, name)
            with self.subTest(name=name), self.assertRaises(BridgeError) as raised:
                self.controller.invoke_with_cancellation(operation, threading.Event())
            self.assertEqual(raised.exception.code, "E_CAPABILITY_UNAVAILABLE")
            self.assertIn("hidden-desktop mode", str(raised.exception))
        for identifier, parameters in (("csp_scroll", {"x": 0.5, "y": 0.5, "region": "client", "delta": 1}),
                                       ("csp_type_text", {"text": "a"})):
            with self.subTest(identifier=identifier), self.assertRaises(BridgeError):
                self.controller._normalize_input_binding(identifier, parameters)

    def test_operations_run_on_the_worker_and_reset_input(self) -> None:
        calls = []

        class Desktop(FakeDesktop):
            def on_worker(self) -> bool:
                return False

            def call(self, function, *args):
                calls.append(function)
                return function(*args)

        self.controller.hidden_desktop = Desktop()
        self.assertEqual(self.controller.invoke_with_cancellation(lambda value: value * 2, threading.Event(), 21), 42)
        self.assertEqual(calls, [self.controller._invoke_hidden])
        self.controller._hidden_hooks.reset_input.assert_called_once()

    def test_only_the_new_dialog_takes_generic_input_in_hidden_mode(self) -> None:
        main_class = "742DEA58-ED6B-4402-BC11-20DFC6D08040"
        main = SimpleNamespace(visible=True, class_name=main_class, title="CLIP STUDIO PAINT")
        dialog = SimpleNamespace(visible=True, class_name=main_class + win.NEW_DIALOG_CLASS_SUFFIX, title="New")
        warning = SimpleNamespace(visible=True, class_name=main_class + "-1234", title="CLIP STUDIO PAINT EX")
        standard = SimpleNamespace(visible=True, class_name="#32770", title="Save as")
        records = {10: main, 20: dialog, 30: warning, 40: standard}
        with (
            patch.object(win, "window_belongs_to_main", return_value=True),
            patch.object(win, "_record_window", side_effect=lambda hwnd: records[hwnd]),
        ):
            self.assertFalse(self.controller._generic_input_foreground_ok(30, 10))
            self.assertFalse(self.controller._generic_input_foreground_ok(40, 10))
            self.assertTrue(self.controller._generic_input_foreground_ok(20, 10))
            self.assertTrue(self.controller._generic_input_foreground_ok(10, 10))
            self.assertFalse(self.controller._generic_input_foreground_ok(0, 10))
        with patch.object(win, "window_belongs_to_main", return_value=False):
            self.assertFalse(self.controller._generic_input_foreground_ok(20, 10))
        self.controller.settings = replace(self.controller.settings, backend="foreground")
        with (
            patch.object(win, "window_belongs_to_main", return_value=True),
            patch.object(win, "_record_window", side_effect=lambda hwnd: records[hwnd]),
        ):
            self.assertFalse(self.controller._generic_input_foreground_ok(20, 10))

    def test_hidden_session_tool_needs_the_hidden_backend(self) -> None:
        self.controller.hidden_session = None
        with self.assertRaises(BridgeError):
            self.controller.hidden_session_action("status")
        session = MagicMock()
        session.status.return_value = {"state": "idle"}
        self.controller.hidden_session = session
        self.assertEqual(self.controller.hidden_session_action("status")["result"]["state"], "idle")
        with self.assertRaises(BridgeError):
            self.controller.hidden_session_action("kill")


if __name__ == "__main__":
    unittest.main()
