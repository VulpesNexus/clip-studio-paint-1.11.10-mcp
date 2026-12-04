from __future__ import annotations

import ctypes
import json
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image

import _tracked_config  # noqa: F401  (before csp_mcp: pins the tracked config)
from csp_mcp import controller as controller_module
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

    def try_call(self, function, _timeout, *args):
        return True, function(*args)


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
        # The fake CSP either exits at WM_CLOSE or never does: a short wait will do.
        session.close_timeout_seconds = 0.3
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
            lambda: win.send_unicode_text("line\nbreak"),
            lambda: win.send_unicode_text("\U0001F600"),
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

    def focus_on(self, classes: dict[int, str], pids: dict[int, int] | None = None, root: int = 100):
        hb.user32.GetAncestor.return_value = root
        return (
            patch.object(hb, "_class", side_effect=lambda hwnd: classes.get(hwnd, "")),
            patch.object(hb, "_pid_of", side_effect=lambda hwnd: (pids or {}).get(hwnd, 4242)),
        )

    def test_text_is_posted_as_wm_char_to_the_focus_window(self) -> None:
        main_class = "742DEA58-ED6B-4402-BC11-20DFC6D08040"
        class_patch, pid_patch = self.focus_on({100: main_class, 200: main_class})
        with class_patch, pid_patch:
            win.send_unicode_text("Ab \u30c6")
        self.assertEqual(self.posted, [(200, hb.WM_CHAR, ord("A"), 1), (200, hb.WM_CHAR, ord("b"), 1),
                                       (200, hb.WM_CHAR, 0x20, 1), (200, hb.WM_CHAR, 0x30C6, 1)])
        self.assertEqual(self.hooks._attached_thread, 0)

    def test_text_goes_only_to_csp_windows_and_never_to_a_file_dialog(self) -> None:
        main_class = "742DEA58-ED6B-4402-BC11-20DFC6D08040"
        cases = {
            "file dialog": ({100: "#32770", 200: "Edit"}, None),
            "foreign process": ({100: main_class, 200: main_class}, {200: 999}),
            "input indicator": ({100: "UAC Input Indicator", 200: "UAC Input Indicator"}, None),
        }
        for name, (classes, pids) in cases.items():
            class_patch, pid_patch = self.focus_on(classes, pids)
            with self.subTest(name=name), class_patch, pid_patch, self.assertRaises(BridgeError) as raised:
                win.send_unicode_text("abc")
            self.assertEqual(raised.exception.code, "E_POLICY_DENIED")
        hb.user32.GetFocus.return_value = 0
        with self.assertRaises(BridgeError):
            win.send_unicode_text("abc")
        self.assertEqual(self.posted, [])

    def test_a_dialog_holding_the_focus_itself_takes_text_only_if_it_is_new(self) -> None:
        dialog = MAIN_CLASS + hb.CSP_DIALOG_CLASS_SUFFIX
        hb.user32.GetFocus.return_value = 300
        for title, allowed in (("CLIP STUDIO PAINT EX", False), ("New", True)):
            self.posted.clear()
            class_patch, pid_patch = self.focus_on({100: MAIN_CLASS, 300: dialog}, root=300)
            with self.subTest(title=title), class_patch, pid_patch, patch.object(hb, "_title", return_value=title):
                if allowed:
                    win.send_unicode_text("a")
                    self.assertEqual(self.posted, [(300, hb.WM_CHAR, ord("a"), 1)])
                else:
                    with self.assertRaises(BridgeError):
                        win.send_unicode_text("a")
                    self.assertEqual(self.posted, [])

    def test_text_stops_when_the_focus_moves(self) -> None:
        main_class = "742DEA58-ED6B-4402-BC11-20DFC6D08040"
        # The first reading picks the target, then one reading before each character.
        hb.user32.GetFocus.side_effect = [200, 200, 300, 300]
        class_patch, pid_patch = self.focus_on({100: main_class, 200: main_class, 300: main_class})
        with class_patch, pid_patch, self.assertRaises(BridgeError) as raised:
            win.send_unicode_text("abc")
        self.assertEqual(raised.exception.code, "E_PARTIAL_COMPLETION")
        self.assertEqual(json.loads(str(raised.exception))["error"]["details"]["completedCharacters"], 1)
        self.assertEqual([wparam for _h, _m, wparam, _l in self.posted], [ord("a")])

    def test_text_stops_on_cancel(self) -> None:
        main_class = "742DEA58-ED6B-4402-BC11-20DFC6D08040"
        cancel = threading.Event()
        cancel.set()
        class_patch, pid_patch = self.focus_on({100: main_class, 200: main_class})
        with class_patch, pid_patch, self.assertRaises(BridgeError) as raised:
            win.send_unicode_text("abc", cancel_event=cancel)
        self.assertEqual(raised.exception.code, "E_CANCELLED")
        self.assertEqual(self.posted, [])

    def test_reset_releases_a_held_button_and_modifiers(self) -> None:
        self.hooks.send_inputs([win._key(0x11, False)])
        self.hooks.send_inputs([win._absolute_mouse_input(50, 50, win.MOUSEEVENTF_LEFTDOWN)])
        self.assertTrue(self.hooks._holding())
        self.hooks.reset_input()
        self.assertEqual(self.posted[-1][1], hb.WM_LBUTTONUP)
        self.assertEqual(self.states[-1][0x11], 0)
        self.assertFalse(self.hooks._holding())
        self.assertEqual(self.hooks._attached_thread, 0)


MAIN_CLASS = "742DEA58-ED6B-4402-BC11-20DFC6D08040"


def prompt_image(width: int = 325, height: int = 109, buttons: int = 3) -> Image.Image:
    """The layout of CSP 1.11.10's save-changes prompt as captured on 2026-12-04."""
    from PIL import ImageDraw

    image = Image.new("RGB", (width, height), (78, 78, 78))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width - 1, 25), fill=(56, 56, 56))                # title bar
    draw.rectangle((0, height - 3, width - 1, height - 1), fill=(56, 56, 56))
    draw.rectangle((0, 0, 2, height - 1), fill=(56, 56, 56))
    draw.rectangle((width - 3, 0, width - 1, height - 1), fill=(56, 56, 56))
    draw.ellipse((18, 40, 36, 58), fill=(178, 178, 178))                     # the question icon
    draw.rectangle((52, 44, 260, 52), fill=(200, 200, 200))                  # the message
    right = width - 16
    for index in range(buttons):
        box_right = right - (buttons - 1 - index) * 90
        fill = (104, 121, 160) if index == 0 and buttons == 3 else (103, 103, 103)
        draw.rectangle((box_right - 77, 76, box_right, 94), fill=fill)
        draw.rectangle((box_right - 60, 82, box_right - 20, 88), fill=(230, 230, 230))  # a label
    return image


def bgra(image: Image.Image) -> tuple[bytes, int, int]:
    return image.convert("RGBA").tobytes("raw", "BGRA"), image.width, image.height


class SavePromptRecognitionTests(unittest.TestCase):
    def test_the_three_buttons_are_found_from_the_layout(self) -> None:
        boxes = hb.save_prompt_buttons(prompt_image())
        self.assertEqual(boxes, [(52, 76, 129, 94), (142, 76, 219, 94), (232, 76, 309, 94)])

    def test_a_longer_document_name_moves_the_buttons_with_the_right_edge(self) -> None:
        boxes = hb.save_prompt_buttons(prompt_image(width=480))
        self.assertEqual(boxes[1], (297, 76, 374, 94))
        self.assertEqual(boxes[2][2], 480 - 16)

    def test_other_layouts_are_not_a_save_prompt(self) -> None:
        for buttons in (1, 2):
            with self.subTest(buttons=buttons):
                self.assertIsNone(hb.save_prompt_buttons(prompt_image(buttons=buttons)))
        self.assertIsNone(hb.save_prompt_buttons(Image.new("RGB", (325, 109), (78, 78, 78))))
        uneven = prompt_image()
        ImageDraw = __import__("PIL.ImageDraw", fromlist=["Draw"])
        ImageDraw.Draw(uneven).rectangle((232, 76, 290, 94), fill=(78, 78, 78))  # a narrower third button
        self.assertIsNone(hb.save_prompt_buttons(uneven))

    def test_the_window_must_be_csps_dialog_with_the_product_title(self) -> None:
        dialog = MAIN_CLASS + hb.CSP_DIALOG_CLASS_SUFFIX
        self.assertEqual(hb.CSP_DIALOG_CLASS_SUFFIX, win.NEW_DIALOG_CLASS_SUFFIX)
        for title in ("CLIP STUDIO PAINT EX", "CLIP STUDIO PAINT PRO", "CLIP STUDIO PAINT DEBUT", "CLIP STUDIO PAINT"):
            with self.subTest(title=title):
                self.assertTrue(hb.is_save_prompt_window(dialog, title, MAIN_CLASS, (325, 109)))
        refused = [
            (dialog, "New", MAIN_CLASS, (325, 109)),
            (dialog, "Illustration - CLIP STUDIO PAINT EX", MAIN_CLASS, (325, 109)),
            ("#32770", "CLIP STUDIO PAINT EX", MAIN_CLASS, (325, 109)),
            (MAIN_CLASS + "-1234", "CLIP STUDIO PAINT EX", MAIN_CLASS, (325, 109)),
            (dialog, "CLIP STUDIO PAINT EX", MAIN_CLASS, (500, 575)),  # New-dialog sized
            (dialog, "CLIP STUDIO PAINT EX", "", (325, 109)),
        ]
        for case in refused:
            with self.subTest(case=case):
                self.assertFalse(hb.is_save_prompt_window(*case))

    def test_typed_text_check(self) -> None:
        hb.check_typed_text("Ab \u30c6\u30b9\u30c8 \u00e9 ~")
        for text in ("a\rb", "\t", "\x7f", "\x85", "\U0001F600", "\ud800", "\u2028", "\u2029", "\u200f",
                     "\ufeff", "\uffff", "\ue000"):
            with self.subTest(text=repr(text)), self.assertRaises(BridgeError) as raised:
                hb.check_typed_text(text)
            self.assertEqual(raised.exception.code, "E_CAPABILITY_UNAVAILABLE")


class PromptDesktop(FakeDesktop):
    """A hidden desktop whose prompt appears after WM_CLOSE; its worker may be busy."""

    def __init__(self, session_test: "SavePromptCloseTests") -> None:
        super().__init__()
        self.test = session_test
        self.busy: bool | str = False
        self.calls = 0

    def windows(self) -> list[int]:
        return self.test.windows()

    def try_call(self, function, timeout, *args):
        self.calls += 1
        if self.busy:
            return False, ("started" if self.busy == "started" else None)
        return True, function(*args)


class SavePromptCloseTests(unittest.TestCase):
    PROMPT = 500

    def setUp(self) -> None:
        self.closes: list[int] = []
        self.clicks: list[tuple[int, int, int]] = []
        self.prompt_shown_before = False
        self.prompt = prompt_image()
        self.classes = {77: MAIN_CLASS, self.PROMPT: MAIN_CLASS + hb.CSP_DIALOG_CLASS_SUFFIX}
        self.titles = {77: "Illustration* - CLIP STUDIO PAINT EX", self.PROMPT: "CLIP STUDIO PAINT EX"}
        patches = [
            patch.object(hb.user32, "PostMessageW",
                         side_effect=lambda hwnd, message, wparam, lparam: self.closes.append(hwnd) or 1),
            patch.object(hb.user32, "IsWindowVisible", return_value=1),
            patch.object(hb.user32, "InternalGetWindowText", side_effect=self.window_text),
            patch.object(hb, "_class", side_effect=lambda hwnd: self.classes.get(hwnd, "")),
            patch.object(hb, "_pid_of", return_value=4242),
            patch.object(hb, "_paintable", return_value=True),
            patch.object(hb, "_rect", side_effect=lambda hwnd: (1117, 427, 1117 + self.prompt.width,
                                                                 427 + self.prompt.height)),
            patch.object(hb, "print_window", side_effect=lambda hwnd: bgra(self.prompt)),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def window_text(self, hwnd, buffer, size) -> int:
        buffer.value = self.titles.get(hwnd, "")
        return len(buffer.value)

    def windows(self) -> list[int]:
        if self.hide_reads:
            # A prompt that was answered goes away before the next one shows.
            self.hide_reads -= 1
            return [77]
        if self.prompt_override is not None:
            return [77] + ([self.PROMPT] if self.prompt_override else [])
        shown = self.closes or self.prompt_shown_before
        return [77] + ([self.PROMPT] if shown and self.process.alive and self.prompts_left else [])

    def make(self, prompts: int = 1):
        self.guard = FakeGuard()
        self.prompts_left = prompts
        self.hide_reads = 0
        self.hide_after_click = 1
        self.prompt_override: bool | None = None
        self.desktop = PromptDesktop(self)
        test = self

        class PromptProcess(FakeProcess):
            def wait(self, _seconds: float) -> bool:
                return not self.alive

        def factory(executable, desktop):
            self.process = PromptProcess(executable, desktop)
            return self.process

        session = hb.HiddenSession(Path("CLIPStudioPaint.exe"), self.desktop, self.guard,
                                   processes=lambda: [], process_factory=factory)
        session.main_window = lambda: 77 if self.process.alive else 0  # type: ignore[method-assign]
        session.tree_wait_seconds = 0
        session.prompt_poll_seconds = 0
        session.unknown_prompt_grace_seconds = 0

        def click(hwnd, x, y):
            test.clicks.append((hwnd, x, y))
            test.prompts_left -= 1
            test.hide_reads = test.hide_after_click
            if not test.prompts_left:
                test.process.alive = False

        session._post_click = click  # type: ignore[method-assign]
        session.start()
        session._stop_monitor()
        return session

    def test_close_answers_do_not_save_and_restores(self) -> None:
        session = self.make()
        report = session.close(force=False, timeout_seconds=2)
        self.assertTrue(report["closed"])
        self.assertEqual(self.clicks, [(self.PROMPT, 1117 + 180, 427 + 85)])  # the middle button
        self.assertEqual(report["savePromptsAnswered"][0]["choice"], "doNotSave")
        self.assertEqual(report["exitCode"], 0)
        self.assertFalse(self.process.terminated)
        self.assertEqual(self.guard.restores, 1)
        self.assertIn("savePromptAnswered", [item["event"] for item in session.events])

    def test_one_prompt_per_modified_document(self) -> None:
        session = self.make(prompts=3)
        report = session.close(force=False, timeout_seconds=2)
        self.assertTrue(report["closed"])
        self.assertEqual(len(self.clicks), 3)
        self.assertEqual(len(report["savePromptsAnswered"]), 3)

    def test_an_unrecognized_prompt_is_reported_without_waiting_out_the_timeout(self) -> None:
        session = self.make()
        self.prompt = prompt_image(buttons=1)
        started = time.monotonic()
        report = session.close(force=False, timeout_seconds=30)
        self.assertLess(time.monotonic() - started, 5)
        self.assertFalse(report["closed"])
        self.assertEqual(report["reason"], "CSP shows a window the session does not answer at close")
        self.assertEqual(self.clicks, [])
        self.assertEqual(session.state, "running")
        # The retry still counts that window as raised by the close: no 5-second wait.
        started = time.monotonic()
        report = session.close(force=True, timeout_seconds=30)
        self.assertLess(time.monotonic() - started, 4)
        self.assertTrue(report["closed"])
        self.assertTrue(self.process.terminated)
        self.assertEqual(self.guard.restores, 1)

    def test_a_window_of_another_kind_is_never_clicked(self) -> None:
        for name, change in (
            ("title", lambda: self.titles.__setitem__(self.PROMPT, "Image sequence export settings")),
            ("class", lambda: self.classes.__setitem__(self.PROMPT, "#32770")),
        ):
            with self.subTest(name=name):
                self.setUp_again()
                change()
                session = self.make()
                report = session.close(force=False, timeout_seconds=2)
                self.assertFalse(report["closed"])
                self.assertEqual(self.clicks, [])
                session.close(force=True, timeout_seconds=0)

    def setUp_again(self) -> None:
        self.closes.clear()
        self.clicks.clear()
        self.classes[self.PROMPT] = MAIN_CLASS + hb.CSP_DIALOG_CLASS_SUFFIX
        self.titles[self.PROMPT] = "CLIP STUDIO PAINT EX"

    def test_a_prompt_shown_before_the_close_is_not_answered(self) -> None:
        session = self.make()
        self.prompt_shown_before = True
        report = session.close(force=False, timeout_seconds=0.3)
        self.assertFalse(report["closed"])
        self.assertEqual(self.clicks, [])
        session.close(force=True, timeout_seconds=0)

    def exit_on_close_message(self, count: int) -> None:
        process = self.process
        process.wait = lambda _seconds: (process.__setattr__("alive", len(self.closes) < count)  # type: ignore[method-assign]
                                         or not process.alive)

    def test_an_ignored_close_is_posted_again(self) -> None:
        session = self.make(prompts=0)
        session.repost_close_seconds = 0
        self.exit_on_close_message(3)
        report = session.close(force=False, timeout_seconds=2)
        self.assertTrue(report["closed"])
        self.assertEqual(self.closes, [77, 77, 77])
        self.assertEqual(report["closeMessages"], 3)
        self.assertEqual(self.clicks, [])
        self.assertIn("closeReposted", [item["event"] for item in session.events])

    def test_after_the_answer_a_later_close_ends_csp(self) -> None:
        # As seen live: Do Not Save closes the document, and CSP keeps running
        # until the next WM_CLOSE.
        session = self.make()
        session.repost_close_seconds = 0
        answer = session._post_click

        def answer_and_stay(hwnd, x, y):
            answer(hwnd, x, y)
            self.process.alive = True

        session._post_click = answer_and_stay  # type: ignore[method-assign]
        self.exit_on_close_message(2)
        report = session.close(force=False, timeout_seconds=2)
        self.assertTrue(report["closed"])
        self.assertEqual(len(report["savePromptsAnswered"]), 1)
        self.assertEqual(self.closes, [77, 77])
        self.assertEqual(report["exitCode"], 0)

    def test_no_close_is_posted_over_a_prompt(self) -> None:
        session = self.make()
        session.repost_close_seconds = 0
        self.prompt = prompt_image(buttons=1)
        session.unknown_prompt_grace_seconds = 0.2
        report = session.close(force=False, timeout_seconds=2)
        self.assertFalse(report["closed"])
        self.assertEqual(self.closes, [77])
        session.close(force=True, timeout_seconds=0)

    def test_a_busy_worker_with_a_prompt_open_falls_back_to_ending_csp_when_forced(self) -> None:
        session = self.make()
        self.desktop.busy = True
        report = session.close(force=False, timeout_seconds=0.5)
        self.assertFalse(report["closed"])
        self.assertIn("worker is busy", report["reason"])
        self.assertFalse(report["clickMayStillLand"])
        report = session.close(force=True, timeout_seconds=0.5)
        self.assertTrue(report["closed"])
        self.assertTrue(self.process.terminated)
        self.assertEqual(self.clicks, [])

    def test_a_check_still_running_on_the_worker_is_reported(self) -> None:
        session = self.make()
        self.desktop.busy = "started"
        report = session.close(force=False, timeout_seconds=0.5)
        self.assertFalse(report["closed"])
        self.assertTrue(report["clickMayStillLand"])
        session.close(force=True, timeout_seconds=0)

    def test_a_busy_worker_does_not_matter_when_no_window_shows(self) -> None:
        session = self.make(prompts=0)
        session.repost_close_seconds = 0
        self.desktop.busy = True
        self.exit_on_close_message(2)
        report = session.close(force=False, timeout_seconds=2)
        self.assertTrue(report["closed"])
        self.assertEqual(report["exitCode"], 0)
        self.assertEqual(self.desktop.calls, 0)  # the worker was never asked
        self.assertFalse(self.process.terminated)

    def test_a_prompt_that_stays_open_after_the_click_is_not_clicked_again(self) -> None:
        session = self.make(prompts=2)
        self.hide_after_click = 0
        session.prompt_hide_wait_seconds = 0.2
        report = session.close(force=False, timeout_seconds=2)
        self.assertFalse(report["closed"])
        self.assertEqual(len(self.clicks), 1)
        self.assertEqual(report["unrecognized"]["why"], "the save prompt stayed open after Do Not Save")
        session.close(force=True, timeout_seconds=0)

    def test_a_retry_ignores_windows_opened_after_the_first_close(self) -> None:
        session = self.make()
        self.prompt_override = False
        report = session.close(force=False, timeout_seconds=0.3)
        self.assertFalse(report["closed"])
        # A window of the prompt's kind opened later by the caller, not by WM_CLOSE.
        self.prompt_override = True
        report = session.close(force=False, timeout_seconds=0.3)
        self.assertFalse(report["closed"])
        self.assertEqual(self.clicks, [])
        session.close(force=True, timeout_seconds=0)

    def test_a_retry_still_answers_a_prompt_the_first_close_raised(self) -> None:
        session = self.make()
        self.desktop.busy = True
        report = session.close(force=False, timeout_seconds=0.3)
        self.assertFalse(report["closed"])
        self.desktop.busy = False
        report = session.close(force=False, timeout_seconds=2)
        self.assertTrue(report["closed"])
        self.assertEqual(len(self.clicks), 1)

    def test_the_click_is_posted_in_the_prompts_client_coordinates(self) -> None:
        session = hb.HiddenSession(Path("CLIPStudioPaint.exe"), FakeDesktop(), FakeGuard())
        mock = MagicMock()
        posted = []
        mock.PostMessageW.side_effect = lambda hwnd, message, wparam, lparam: posted.append(
            (hwnd, message, wparam, lparam)) or 1

        def to_client(hwnd, point_ref):
            point = point_ref._obj
            point.x, point.y = point.x - 1117, point.y - 427
            return 1

        mock.ScreenToClient.side_effect = to_client
        mock.AttachThreadInput.return_value = 1
        with (
            patch.object(hb, "user32", mock),
            patch.object(hb, "_thread_of", return_value=7),
            patch.object(hb.time, "sleep"),
        ):
            session._post_click(self.PROMPT, 1117 + 180, 427 + 85)
        lparam = (85 << 16) | 180
        self.assertEqual(posted, [(self.PROMPT, hb.WM_MOUSEMOVE, 0, lparam),
                                  (self.PROMPT, hb.WM_LBUTTONDOWN, hb.MK_LBUTTON, lparam),
                                  (self.PROMPT, hb.WM_LBUTTONUP, 0, lparam)])
        attach_calls = [call.args for call in mock.AttachThreadInput.call_args_list]
        self.assertEqual([args[1:] for args in attach_calls], [(7, True), (7, False)])


class TryCallTests(unittest.TestCase):
    def make_worker(self):
        desktop = hb.HiddenDesktop()

        def loop():
            while True:
                item = desktop._calls.get()
                if item is None:
                    return
                function, args, kwargs, done, box = item
                try:
                    box.append((True, function(*args, **kwargs)))
                except BaseException as exc:
                    box.append((False, exc))
                done.set()

        desktop._thread = threading.Thread(target=loop, daemon=True)
        desktop._thread.start()
        self.addCleanup(lambda: desktop._calls.put(None))
        return desktop

    def test_a_free_worker_runs_the_call(self) -> None:
        desktop = self.make_worker()
        self.assertEqual(desktop.try_call(lambda a, b: a + b, 2, 40, 2), (True, 42))

    def test_a_slow_call_that_started_is_reported_as_started(self) -> None:
        desktop = self.make_worker()
        release = threading.Event()
        self.assertEqual(desktop.try_call(release.wait, 0.05, 5), (False, "started"))
        release.set()

    def test_a_busy_worker_abandons_the_call(self) -> None:
        desktop = self.make_worker()
        release = threading.Event()
        desktop._calls.put((release.wait, (5,), {}, threading.Event(), []))
        ran: list[int] = []
        self.assertEqual(desktop.try_call(lambda: ran.append(1), 0.05), (False, None))
        release.set()
        self.assertEqual(desktop.try_call(lambda: "after", 2), (True, "after"))
        self.assertEqual(ran, [])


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
        for name in ("scroll", "window_action", "capture_new_dialog", "confirm_blank_comic",
                     "choose_page_copy_warning", "accept_cst_conversion_warning"):
            operation = getattr(self.controller, name)
            with self.subTest(name=name), self.assertRaises(BridgeError) as raised:
                self.controller.invoke_with_cancellation(operation, threading.Event())
            self.assertEqual(raised.exception.code, "E_CAPABILITY_UNAVAILABLE")
            self.assertIn("hidden-desktop mode", str(raised.exception))
        for identifier, parameters in (("csp_scroll", {"x": 0.5, "y": 0.5, "region": "client", "delta": 1}),
                                       ("csp_type_text", {"text": "two\nlines"}),
                                       ("csp_type_text", {"text": "tab\there"}),
                                       ("csp_type_text", {"text": "\U0001F600"})):
            with self.subTest(identifier=identifier, parameters=parameters), self.assertRaises(BridgeError):
                self.controller._normalize_input_binding(identifier, parameters)

    def test_typed_text_is_available_for_printable_text(self) -> None:
        self.assertNotIn("type_text", controller_module._HIDDEN_DISABLED_OPERATIONS)
        _binding, normalized, _metadata = self.controller._normalize_input_binding(
            "csp_type_text", {"text": "Ab \u30c6\u30b9\u30c8 \u00e9"})
        self.assertEqual(normalized["text"], "Ab \u30c6\u30b9\u30c8 \u00e9")
        # The foreground backend keeps its wider rule: newlines are still typed there.
        self.controller.settings = replace(self.controller.settings, backend="foreground")
        _binding, normalized, _metadata = self.controller._normalize_input_binding("csp_type_text", {"text": "a\nb"})
        self.assertEqual(normalized["text"], "a\nb")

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
