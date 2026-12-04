"""Run and drive CSP 1.11.10 on a private desktop that is never switched into view.

Verified live on 2026-12-04 with CSP EX 1.11.10 on a never-switched desktop (see
docs/HIDDEN_DESKTOP.md): startup without dialogs, posted shortcuts with a shared
key state, posted left-button clicks and drags, PrintWindow captures of the main
window and of every dialog, the native Open and Save As dialogs driven by
messages, WM_CHAR text into the Text tool and CSP's own fields, CSP's
save-changes prompt answered by a posted click, and WM_CLOSE.  Nothing here calls
SendInput, SetForegroundWindow, or SetCursorPos, and nothing touches the desktop
the user works on.

Threading: a thread can join a desktop with SetThreadDesktop only while it owns no
windows or hooks, and AttachThreadInput (needed for the shared key state) works
only between threads of one desktop.  So one dedicated worker thread joins the
private desktop once, and every MCP tool call runs on it.  The win32 backend's
primitives consult :class:`HiddenHooks` and refuse to run on any other thread.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .errors import BridgeError

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

HWND = wt.HWND
ENUM_PROC = ctypes.WINFUNCTYPE(wt.BOOL, HWND, wt.LPARAM)

user32.CreateDesktopW.restype = wt.HANDLE
user32.CreateDesktopW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p]
user32.CloseDesktop.argtypes = [wt.HANDLE]
user32.SetThreadDesktop.argtypes = [wt.HANDLE]
user32.GetThreadDesktop.argtypes = [wt.DWORD]
user32.GetThreadDesktop.restype = wt.HANDLE
user32.GetProcessWindowStation.restype = wt.HANDLE
user32.GetUserObjectInformationW.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
user32.EnumDesktopWindows.argtypes = [wt.HANDLE, ENUM_PROC, wt.LPARAM]
user32.EnumWindows.argtypes = [ENUM_PROC, wt.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.GetClassNameW.argtypes = [HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowRect.argtypes = [HWND, ctypes.POINTER(wt.RECT)]
user32.IsWindowVisible.argtypes = [HWND]
user32.IsIconic.argtypes = [HWND]
user32.IsWindow.argtypes = [HWND]
user32.GetAncestor.argtypes = [HWND, wt.UINT]
user32.GetAncestor.restype = HWND
user32.GetWindow.argtypes = [HWND, wt.UINT]
user32.GetWindow.restype = HWND
user32.GetWindowLongW.argtypes = [HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wt.LONG
user32.PostMessageW.argtypes = [HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
user32.GetFocus.restype = HWND
user32.GetActiveWindow.restype = HWND
user32.GetKeyboardState.argtypes = [ctypes.c_void_p]
user32.SetKeyboardState.argtypes = [ctypes.c_void_p]
user32.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
user32.MapVirtualKeyW.restype = wt.UINT
user32.ScreenToClient.argtypes = [HWND, ctypes.POINTER(wt.POINT)]
user32.ChildWindowFromPointEx.argtypes = [HWND, wt.POINT, wt.UINT]
user32.ChildWindowFromPointEx.restype = HWND
user32.PrintWindow.argtypes = [HWND, wt.HDC, wt.UINT]
user32.InternalGetWindowText.argtypes = [HWND, wt.LPWSTR, ctypes.c_int]
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
kernel32.GetCurrentThreadId.restype = wt.DWORD
kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
kernel32.CreateJobObjectW.restype = wt.HANDLE
kernel32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
kernel32.ResumeThread.argtypes = [wt.HANDLE]
kernel32.ResumeThread.restype = wt.DWORD
kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
kernel32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]

GENERIC_ALL = 0x10000000
UOI_NAME = 2
CREATE_SUSPENDED = 0x00000004
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
STILL_ACTIVE = 259
WM_CLOSE = 0x0010
WM_KEYDOWN, WM_KEYUP, WM_CHAR, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0102, 0x0104, 0x0105
WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0200, 0x0201, 0x0202
MK_LBUTTON = 0x0001
PW_RENDERFULLCONTENT = 0x2
CWP_SKIPINVISIBLE, CWP_SKIPTRANSPARENT = 0x0001, 0x0004
GWL_EXSTYLE = -20
WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x00080000, 0x00000020
GW_OWNER = 4
VK_SHIFT, VK_CONTROL, VK_MENU = 0x10, 0x11, 0x12
_SIDE_KEYS = {VK_SHIFT: 0xA0, VK_CONTROL: 0xA2, VK_MENU: 0xA4}
# SendInput constants, mirrored from win32_backend to decode its INPUT records.
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, KEYEVENTF_SCANCODE = 0x0002, 0x0004, 0x0008
MOUSEEVENTF_MOVE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0001, 0x0002, 0x0004
MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_VIRTUALDESK = 0x8000, 0x4000
_SUPPORTED_MOUSE_FLAGS = (
    MOUSEEVENTF_MOVE | MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_LEFTUP | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
)
# Timings of the recipe verified live: CSP reads the posted queue while the shared
# key state still says the modifiers are held.
KEY_GAP_SECONDS = 0.05
MODIFIER_HOLD_SECONDS = 0.2
MODIFIER_TAIL_SECONDS = 0.1
CLICK_PRESS_SECONDS = 0.08
# Gap between posted WM_CHAR messages, as in the recipe verified on 2026-12-04.
TEXT_GAP_SECONDS = 0.03
HIDDEN_INPUT_TICK = 0
HIDDEN_IDLE_MS = 0x7FFFFFFF


def unsupported(message: str, *, stage: str = "operation") -> BridgeError:
    return BridgeError(
        "E_CAPABILITY_UNAVAILABLE",
        message,
        stage=stage,
        details={"backend": "hidden"},
        recovery=["Use a tool verified in hidden-desktop mode (docs/HIDDEN_DESKTOP.md)"],
    )


# Not printable: controls, format characters (bidi marks, zero-width joiners),
# line and paragraph separators, surrogates, private use, and unassigned code
# points, noncharacters included.
_UNPRINTABLE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"})


def check_typed_text(text: str, *, stage: str = "operation") -> None:
    """Refuse text that the verified WM_CHAR route does not cover.

    Verified: printable characters, Latin and Japanese, posted one WM_CHAR each,
    which never passes through an IME.  Not verified, so refused: characters
    that are not printable (Enter, Tab, Backspace go through csp_navigation_key),
    and characters outside the Basic Multilingual Plane, which would need a
    surrogate pair of WM_CHAR messages.
    """
    import unicodedata

    for index, character in enumerate(text):
        code = ord(character)
        if code > 0xFFFF:
            raise unsupported(
                f"Character {index} is outside the Basic Multilingual Plane; such characters were not verified in "
                "hidden-desktop mode", stage=stage,
            )
        if unicodedata.category(character) in _UNPRINTABLE_CATEGORIES:
            raise unsupported(
                f"Character {index} (U+{code:04X}) is not printable; in hidden-desktop mode csp_type_text posts "
                "printable characters only (use csp_navigation_key for Enter, Tab, and Backspace)", stage=stage,
            )


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("flags", wt.DWORD), ("hwndActive", HWND), ("hwndFocus", HWND),
        ("hwndCapture", HWND), ("hwndMenuOwner", HWND), ("hwndMoveSize", HWND), ("hwndCaret", HWND),
        ("rcCaret", wt.RECT),
    ]


user32.GetGUIThreadInfo.argtypes = [wt.DWORD, ctypes.POINTER(GUITHREADINFO)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
        ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
        ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
        ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
        ("lpReserved2", ctypes.c_void_p), ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE),
        ("hStdError", wt.HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wt.HANDLE), ("hThread", wt.HANDLE), ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


class BASIC_LIMITS(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD),
    ]


class EXTENDED_LIMITS(ctypes.Structure):
    _fields_ = [
        ("Basic", BASIC_LIMITS), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


kernel32.CreateProcessW.argtypes = [
    wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wt.BOOL, wt.DWORD, ctypes.c_void_p,
    wt.LPCWSTR, ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION),
]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProcessEntry:
    pid: int
    parent: int
    name: str


def list_processes() -> list[ProcessEntry]:
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    if not snapshot or snapshot == wt.HANDLE(-1).value:
        raise BridgeError("E_CAPABILITY_UNAVAILABLE", "The process list could not be read", retryable=True)
    entries: list[ProcessEntry] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            entries.append(ProcessEntry(int(entry.th32ProcessID), int(entry.th32ParentProcessID), str(entry.szExeFile)))
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return entries


def process_tree(root: int, entries: list[ProcessEntry]) -> set[int]:
    tree = {root} if root else set()
    grew = bool(tree)
    while grew:
        grew = False
        for entry in entries:
            if entry.parent in tree and entry.pid not in tree:
                tree.add(entry.pid)
                grew = True
    return tree


def csp_processes(entries: list[ProcessEntry], exclude: set[int] = frozenset()) -> list[ProcessEntry]:
    """Every CLIP STUDIO process (PAINT, the launcher, helpers) outside ``exclude``."""
    return [entry for entry in entries if entry.name.casefold().startswith("clipstudio") and entry.pid not in exclude]


class CspProcess:
    """One CSP process started suspended on the private desktop inside a kill-on-close job."""

    def __init__(self, executable: Path, desktop_path: str) -> None:
        self.executable = executable
        self.desktop_path = desktop_path
        self.pid = 0
        self._process = None
        self._job = None

    def start(self) -> int:
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", f"CreateJobObjectW failed ({ctypes.get_last_error()})")
        limits = EXTENDED_LIMITS()
        limits.Basic.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            kernel32.CloseHandle(job)
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", "The CSP job object could not be configured")
        info = STARTUPINFOW()
        info.cb = ctypes.sizeof(STARTUPINFOW)
        desktop_buffer = ctypes.create_unicode_buffer(self.desktop_path)
        info.lpDesktop = ctypes.cast(desktop_buffer, wt.LPWSTR)
        process = PROCESS_INFORMATION()
        command = ctypes.create_unicode_buffer(subprocess.list2cmdline([str(self.executable)]))
        # No document argument, ever: CSP's open handoff searches the caller's
        # desktop for a running instance and would start a visible second one.
        if not kernel32.CreateProcessW(
            str(self.executable), command, None, None, False, CREATE_SUSPENDED, None,
            str(self.executable.parent), ctypes.byref(info), ctypes.byref(process),
        ):
            kernel32.CloseHandle(job)
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", f"CreateProcessW failed ({ctypes.get_last_error()})")
        if not kernel32.AssignProcessToJobObject(job, process.hProcess):
            kernel32.TerminateProcess(process.hProcess, 1)
            kernel32.CloseHandle(process.hThread)
            kernel32.CloseHandle(process.hProcess)
            kernel32.CloseHandle(job)
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", "CSP could not be placed in its job; it never ran")
        if kernel32.ResumeThread(process.hThread) == 0xFFFFFFFF:
            kernel32.TerminateJobObject(job, 1)
            kernel32.CloseHandle(process.hThread)
            kernel32.CloseHandle(process.hProcess)
            kernel32.CloseHandle(job)
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", "CSP's main thread could not be resumed; it never ran")
        kernel32.CloseHandle(process.hThread)
        self._process = process.hProcess
        self._job = job
        self.pid = int(process.dwProcessId)
        return self.pid

    def exit_code(self) -> int | None:
        if not self._process:
            return None
        code = wt.DWORD()
        if not kernel32.GetExitCodeProcess(self._process, ctypes.byref(code)):
            return None
        return None if code.value == STILL_ACTIVE else int(code.value)

    def running(self) -> bool:
        return bool(self._process) and self.exit_code() is None

    def wait(self, seconds: float) -> bool:
        if not self._process:
            return True
        return kernel32.WaitForSingleObject(self._process, max(0, int(seconds * 1000))) == 0

    def terminate_tree(self) -> None:
        """End CSP and every process it started: the job holds exactly that tree."""
        if self._job:
            kernel32.TerminateJobObject(self._job, 1)
            self.wait(10)

    def release(self) -> None:
        for handle in (self._process, self._job):
            if handle:
                kernel32.CloseHandle(handle)
        self._process = None
        self._job = None


# ---------------------------------------------------------------------------
# Desktop and worker thread
# ---------------------------------------------------------------------------

def _object_name(handle: int) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    needed = wt.DWORD()
    if not user32.GetUserObjectInformationW(handle, UOI_NAME, buffer, ctypes.sizeof(buffer), ctypes.byref(needed)):
        return ""
    return buffer.value


class HiddenDesktop:
    """A private desktop plus the one worker thread that joins it."""

    def __init__(self) -> None:
        self.name = f"csp-mcp-hidden-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.handle = None
        self.station = ""
        self._calls: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._thread_id = 0

    @property
    def path(self) -> str:
        return f"{self.station}\\{self.name}"

    def start(self) -> None:
        if self._thread is not None:
            return
        self.station = _object_name(user32.GetProcessWindowStation()) or "WinSta0"
        self.handle = user32.CreateDesktopW(self.name, None, None, 0, GENERIC_ALL, None)
        if not self.handle:
            raise BridgeError(
                "E_CAPABILITY_UNAVAILABLE",
                f"CreateDesktopW failed ({ctypes.get_last_error()}); the hidden backend cannot start",
            )
        ready = threading.Event()
        failure: list[str] = []
        self._thread = threading.Thread(target=self._run, args=(ready, failure), name="csp-hidden-desktop", daemon=True)
        self._thread.start()
        ready.wait(10)
        if failure or not ready.is_set():
            self.close()
            raise BridgeError(
                "E_CAPABILITY_UNAVAILABLE",
                "The worker thread could not join the hidden desktop",
                details={"reason": failure[0] if failure else "timeout"},
            )

    def _run(self, ready: threading.Event, failure: list[str]) -> None:
        if not user32.SetThreadDesktop(self.handle):
            failure.append(f"SetThreadDesktop failed ({ctypes.get_last_error()})")
            ready.set()
            return
        joined = _object_name(user32.GetThreadDesktop(kernel32.GetCurrentThreadId()))
        if joined != self.name:
            failure.append("The worker thread is not on the hidden desktop")
            ready.set()
            return
        self._thread_id = int(kernel32.GetCurrentThreadId())
        ready.set()
        while True:
            item = self._calls.get()
            if item is None:
                return
            function, args, kwargs, done, box = item
            try:
                box.append((True, function(*args, **kwargs)))
            except BaseException as exc:  # handed back to the calling thread
                box.append((False, exc))
            done.set()

    def on_worker(self) -> bool:
        return bool(self._thread_id) and int(kernel32.GetCurrentThreadId()) == self._thread_id

    def call(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if self.on_worker():
            return function(*args, **kwargs)
        thread = self._thread
        if thread is None or not thread.is_alive():
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", "The hidden-desktop worker is not running")
        done = threading.Event()
        box: list[tuple[bool, Any]] = []
        self._calls.put((function, args, kwargs, done, box))
        while not done.wait(0.5):
            if not thread.is_alive():
                raise BridgeError("E_CAPABILITY_UNAVAILABLE", "The hidden-desktop worker stopped")
        ok, value = box[0]
        if not ok:
            raise value
        return value

    def try_call(self, function: Callable[..., Any], timeout: float, *args: Any) -> tuple[bool, Any]:
        """Run on the worker if it frees up within ``timeout``; ``(False, None)`` otherwise.

        For callers that must not wait behind a stuck call (a forced close).  A
        call that has not started when the time is up is abandoned: when the worker
        reaches it, it does nothing.  A call that has started gets one more
        ``timeout`` to finish; if it still has not, ``(False, "started")`` says that
        it may yet act.
        """
        if self.on_worker():
            return True, function(*args)
        thread = self._thread
        if thread is None or not thread.is_alive():
            return False, None
        lock = threading.Lock()
        state = {"started": False, "abandoned": False}

        def guarded() -> Any:
            with lock:
                if state["abandoned"]:
                    return None
                state["started"] = True
            return function(*args)

        done = threading.Event()
        box: list[tuple[bool, Any]] = []
        self._calls.put((guarded, (), {}, done, box))
        if not done.wait(timeout):
            with lock:
                if not state["started"]:
                    state["abandoned"] = True
                    return False, None
            if not done.wait(timeout):
                return False, "started"
        ok, value = box[0]
        if not ok:
            raise value
        return True, value

    def windows(self) -> list[int]:
        """Top-level windows of the hidden desktop, top of the z-order first."""
        found: list[int] = []
        if not self.handle:
            return found

        @ENUM_PROC
        def collect(hwnd: int, _lparam: int) -> bool:
            found.append(int(hwnd))
            return True

        user32.EnumDesktopWindows(self.handle, collect, 0)
        return found

    def close(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            self._calls.put(None)
            self._thread.join(5)
        self._thread = None
        self._thread_id = 0
        if self.handle:
            user32.CloseDesktop(self.handle)
            self.handle = None


# ---------------------------------------------------------------------------
# Window helpers
# ---------------------------------------------------------------------------

def _pid_of(hwnd: int) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _thread_of(hwnd: int) -> int:
    return int(user32.GetWindowThreadProcessId(hwnd, None))


def _class(hwnd: int) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


def _title(hwnd: int) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    user32.InternalGetWindowText(hwnd, buffer, 256)
    return buffer.value


def _rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)


# CSP 1.11.10 names its window classes after GUIDs.  On the hidden desktop the
# text-input framework also creates windows inside CSP's process ("UAC Input
# Indicator" and its overlay), so the process id alone does not make a window CSP's.
_CSP_CLASS = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")


def is_csp_class(name: str) -> bool:
    return name == "#32770" or bool(_CSP_CLASS.match(name))


def is_csp_window(hwnd: int) -> bool:
    """A CSP window, or a child of one: judged by the class of its root window."""
    root = int(user32.GetAncestor(hwnd, 2) or 0) or hwnd  # GA_ROOT
    return is_csp_class(_class(root))


# CSP's own dialogs (New, and the save-changes prompt) share this class: the main
# window's class plus a fixed suffix.  Mirrors win32_backend.NEW_DIALOG_CLASS_SUFFIX.
CSP_DIALOG_CLASS_SUFFIX = "-6571DDC4-B3AA-45e4-9D35-57C0C1E90AD5"
_PROMPT_TITLE = re.compile(r"^CLIP STUDIO PAINT(?: (?:EX|PRO|DEBUT))?$")
# The save-changes prompt seen on 2026-12-04 (325 x 109 at 96 dpi): three buttons
# of 78 x 19 pixels, 12 pixels apart, the last 15 pixels from the right edge,
# reading Save..., Do Not Save, Cancel.  The width grows with the document name.
PROMPT_MIN_SIZE = (200, 80)
PROMPT_MAX_SIZE = (1200, 240)
PROMPT_BUTTON_MIN_WIDTH = 40
PROMPT_BUTTON_MIN_ROWS = 8
PROMPT_RIGHT_MARGIN_MAX = 40


def is_save_prompt_window(class_name: str, title: str, main_class: str, size: tuple[int, int]) -> bool:
    """CSP's own dialog class, the bare product name as title, a prompt-sized window."""
    width, height = size
    return bool(
        main_class and is_csp_class(main_class) and class_name == main_class + CSP_DIALOG_CLASS_SUFFIX
        and _PROMPT_TITLE.match(title)
        and PROMPT_MIN_SIZE[0] <= width <= PROMPT_MAX_SIZE[0] and PROMPT_MIN_SIZE[1] <= height <= PROMPT_MAX_SIZE[1]
    )


def _button_row(pixels: Any, width: int, y: int) -> list[tuple[int, int]] | None:
    """The three button spans of one scanline, or None when the row is not such a row."""
    background = pixels[4, y]
    spans: list[tuple[int, int]] = []
    x = 0
    while x < width:
        if pixels[x, y] == background:
            x += 1
            continue
        start = x
        while x < width and pixels[x, y] != background:
            x += 1
        if x - start >= PROMPT_BUTTON_MIN_WIDTH:
            spans.append((start, x - 1))
    if len(spans) != 3:
        return None
    widths = [right - left for left, right in spans]
    gaps = [spans[1][0] - spans[0][1], spans[2][0] - spans[1][1]]
    if max(widths) - min(widths) > 2 or abs(gaps[0] - gaps[1]) > 2 or min(gaps) < 4:
        return None
    if width - 1 - spans[2][1] > PROMPT_RIGHT_MARGIN_MAX or spans[0][0] < width // 8:
        return None
    return spans


def save_prompt_buttons(image: Any) -> list[tuple[int, int, int, int]] | None:
    """The (left, top, right, bottom) boxes of the prompt's three buttons, left to right.

    Reads the layout, not the labels or colors: a band of at least eight rows in
    the lower half where exactly three equal, evenly spaced boxes stand out from
    the dialog's background, right-aligned.  Anything else returns None.
    """
    rgb = image.convert("RGB")
    width, height = rgb.size
    pixels = rgb.load()
    best: list[tuple[int, list[tuple[int, int]]]] = []
    run: list[tuple[int, list[tuple[int, int]]]] = []
    for y in range(height // 2, height):
        spans = _button_row(pixels, width, y)
        if spans is not None and run and all(
            abs(a[0] - b[0]) <= 2 and abs(a[1] - b[1]) <= 2 for a, b in zip(spans, run[-1][1])
        ) and y == run[-1][0] + 1:
            run.append((y, spans))
        else:
            run = [(y, spans)] if spans is not None else []
        if len(run) > len(best):
            best = list(run)
    if len(best) < PROMPT_BUTTON_MIN_ROWS:
        return None
    top, bottom = best[0][0], best[-1][0]
    boxes = []
    for index in range(3):
        lefts = sorted(spans[index][0] for _y, spans in best)
        rights = sorted(spans[index][1] for _y, spans in best)
        boxes.append((lefts[len(lefts) // 2], top, rights[len(rights) // 2], bottom))
    return boxes


def _paintable(hwnd: int) -> bool:
    if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or _class(hwnd) == "SysShadow":
        return False
    left, top, right, bottom = _rect(hwnd)
    return right - left > 1 and bottom - top > 1


def print_window(hwnd: int) -> tuple[bytes, int, int]:
    """BGRA pixels of one window through PrintWindow(PW_RENDERFULLCONTENT)."""
    left, top, right, bottom = _rect(hwnd)
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        raise BridgeError("E_CAPABILITY_UNAVAILABLE", "A CSP window has no area to capture", retryable=True)
    header = BITMAPINFOHEADER(biSize=ctypes.sizeof(BITMAPINFOHEADER), biWidth=width, biHeight=-height,
                              biPlanes=1, biBitCount=32)
    bits = ctypes.c_void_p()
    dc = gdi32.CreateCompatibleDC(None)
    if not dc:
        raise BridgeError("E_CAPABILITY_UNAVAILABLE", "No memory device context for capture", retryable=True)
    bitmap = gdi32.CreateDIBSection(dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
    if not bitmap:
        gdi32.DeleteDC(dc)
        raise BridgeError("E_CAPABILITY_UNAVAILABLE", "No bitmap for capture", retryable=True)
    previous = gdi32.SelectObject(dc, bitmap)
    try:
        if not user32.PrintWindow(hwnd, dc, PW_RENDERFULLCONTENT):
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", "PrintWindow failed", retryable=True)
        return ctypes.string_at(bits, width * height * 4), width, height
    finally:
        gdi32.SelectObject(dc, previous)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(dc)


# ---------------------------------------------------------------------------
# Session: settings guard, CSP lifecycle, guard against a user-started CSP
# ---------------------------------------------------------------------------

class HiddenSession:
    def __init__(
        self,
        executable: Path,
        desktop: HiddenDesktop,
        guard: Any,
        *,
        ready_timeout_seconds: int = 60,
        close_timeout_seconds: int = 60,
        guard_poll_ms: int = 1000,
        processes: Callable[[], list[ProcessEntry]] = list_processes,
        process_factory: Callable[[Path, str], Any] = CspProcess,
    ) -> None:
        self.executable = executable
        self.desktop = desktop
        self.guard = guard
        self.ready_timeout_seconds = ready_timeout_seconds
        self.close_timeout_seconds = close_timeout_seconds
        self.guard_poll_seconds = guard_poll_ms / 1000
        self._processes = processes
        self._process_factory = process_factory
        self._lock = threading.RLock()
        self.process: Any = None
        self.state = "idle"
        self.events: list[dict[str, Any]] = []
        self.last_restore: dict[str, Any] | None = None
        self._closing = False
        self._close_posted_at = 0.0
        self._close_appeared: set[int] | None = None
        self._monitor: threading.Thread | None = None
        self._monitor_stop = threading.Event()

    @property
    def pid(self) -> int:
        process = self.process
        return int(process.pid) if process is not None and process.running() else 0

    def _event(self, kind: str, **details: Any) -> None:
        self.events.append({"event": kind, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), **details})
        del self.events[:-20]

    def own_tree(self, entries: list[ProcessEntry] | None = None) -> set[int]:
        process = self.process
        if process is None or not process.pid:
            return set()
        return process_tree(int(process.pid), entries if entries is not None else self._processes())

    def foreign_csp(self) -> list[ProcessEntry]:
        entries = self._processes()
        return csp_processes(entries, self.own_tree(entries))

    def status(self) -> dict[str, Any]:
        pending = [item.name for item in self.guard.pending_snapshots()]
        return {
            "backend": "hidden",
            "desktop": self.desktop.name,
            "state": self.state,
            "processId": self.pid or None,
            "pendingSnapshots": pending,
            "events": list(self.events),
            "lastRestore": self.last_restore,
        }

    # ----- start -----
    def start(self) -> dict[str, Any]:
        with self._lock:
            if self.pid:
                return {"alreadyRunning": True, "processId": self.pid}
            foreign = self.foreign_csp()
            if foreign:
                raise BridgeError(
                    "E_POLICY_DENIED",
                    "A CLIP STUDIO process is already running; the hidden session needs every instance closed",
                    retryable=True,
                    details={"processes": [{"pid": item.pid, "name": item.name} for item in foreign]},
                    recovery=["Close CLIP STUDIO PAINT, then retry csp_launch"],
                )
            pending = self.guard.pending_snapshots()
            if pending:
                raise BridgeError(
                    "E_RECOVERY_REQUIRED",
                    "An earlier hidden session left a settings snapshot that was never restored",
                    retryable=False,
                    details={"pendingSnapshots": [item.name for item in pending]},
                    recovery=[
                        "Close every CLIP STUDIO process",
                        "Call csp_hidden_session with action restore_pending (or discard_pending after review)",
                    ],
                )
            snapshot = self.guard.snapshot()
            self._event("snapshot", **{key: snapshot[key] for key in ("snapshotId", "copiedFiles", "recordedFiles")})
            process = self._process_factory(self.executable, self.desktop.path)
            try:
                process.start()
            except BaseException:
                # CSP never ran, so the snapshot still matches; drop it.
                self.guard.restore()
                raise
            self.process = process
            self.state = "running"
            self._closing = False
            self._close_posted_at = 0.0
            self._close_appeared = None
            self._event("started", processId=process.pid)
            self._start_monitor()
            return {"alreadyRunning": False, "processId": process.pid, "snapshot": snapshot, "desktop": self.desktop.name}

    def main_window(self) -> int:
        """The largest unowned visible window of our CSP, from any thread."""
        pid = self.pid
        if not pid:
            return 0
        best, best_area = 0, 0
        for hwnd in self.desktop.windows():
            if _pid_of(hwnd) != pid or user32.GetWindow(hwnd, GW_OWNER) or not user32.IsWindowVisible(hwnd):
                continue
            if _class(hwnd) == "#32770" or not is_csp_class(_class(hwnd)):
                continue
            left, top, right, bottom = _rect(hwnd)
            area = max(0, right - left) * max(0, bottom - top)
            if area > best_area:
                best, best_area = hwnd, area
        return best

    def visible_windows(self) -> list[dict[str, Any]]:
        pid = self.pid
        result = []
        for hwnd in self.desktop.windows():
            if pid and _pid_of(hwnd) == pid and _paintable(hwnd) and is_csp_class(_class(hwnd)):
                buffer = ctypes.create_unicode_buffer(256)
                user32.InternalGetWindowText(hwnd, buffer, 256)
                result.append({"hwnd": hwnd, "className": _class(hwnd), "title": buffer.value, "rect": list(_rect(hwnd))})
        return result

    # ----- close -----
    def note_paths(self, paths: list[Path]) -> None:
        """Remember files the session saved or opened: they tie dialog history to it."""
        try:
            self.guard.add_markers([Path(path).name for path in paths])
        except OSError:
            pass

    tree_wait_seconds = 10.0

    def _wait_own_tree_gone(self, root_pid: int) -> set[int]:
        """Wait for CSP's child processes to end; returns the tree that was seen."""
        deadline = time.monotonic() + self.tree_wait_seconds
        seen: set[int] = set()
        while True:
            entries = self._processes()
            tree = process_tree(root_pid, entries)
            alive = {entry.pid for entry in entries if entry.pid in tree}
            seen |= alive
            if not alive or time.monotonic() >= deadline:
                return seen | {root_pid}
            time.sleep(0.25)

    # ----- the save-changes prompt -----
    prompt_poll_seconds = 0.25
    prompt_call_timeout_seconds = 5.0
    # A window CSP opens while closing that is not a recognized save prompt ends the
    # wait once it has stayed this long: it will not go away by itself.
    unknown_prompt_grace_seconds = 3.0
    # Seen on 2026-12-04: one WM_CLOSE closes CSP's documents (raising the save
    # prompt for a changed one) but often leaves CSP running with no window in
    # view; a later WM_CLOSE then ends it with exit code 0.  So while CSP runs and
    # shows no new window, WM_CLOSE is posted again at this interval.
    repost_close_seconds = 5.0
    max_prompt_answers = 32

    def _new_windows(self, before: set[int]) -> list[int]:
        pid = self.pid
        return [hwnd for hwnd in self.desktop.windows()
                if hwnd not in before and pid and _pid_of(hwnd) == pid and _paintable(hwnd)
                and is_csp_class(_class(hwnd))]

    def _answer_save_prompt(self, before: set[int], main_class: str) -> dict[str, Any] | None:
        """On the worker: find CSP's save-changes prompt and click Do Not Save.

        Every document in the hidden CSP belongs to this session, which could keep
        it only through Save As, so answering Do Not Save at close discards nothing
        a caller could still have saved there.  The prompt must be exactly one new
        window of CSP's own dialog class with the product name as its title and the
        three-button layout; anything else is reported, not clicked.
        """
        new = self._new_windows(before)
        if not new:
            return None
        described = []
        for hwnd in new:
            left, top, right, bottom = _rect(hwnd)
            described.append({"hwnd": hwnd, "className": _class(hwnd), "title": _title(hwnd),
                              "rect": [left, top, right, bottom]})
        prompts = [item for item in described if is_save_prompt_window(
            item["className"], item["title"], main_class,
            (item["rect"][2] - item["rect"][0], item["rect"][3] - item["rect"][1]))]
        if len(prompts) != 1 or len(described) != 1:
            return {"unrecognized": described}
        prompt = prompts[0]
        from PIL import Image

        pixels, width, height = print_window(prompt["hwnd"])
        image = Image.frombuffer("RGBA", (width, height), pixels, "raw", "BGRA", 0, 1)
        boxes = save_prompt_buttons(image)
        if boxes is None:
            return {"unrecognized": described, "why": "the three-button layout was not found"}
        left, top, right, bottom = boxes[1]
        x = prompt["rect"][0] + (left + right) // 2
        y = prompt["rect"][1] + (top + bottom) // 2
        self._post_click(prompt["hwnd"], x, y)
        return {"hwnd": prompt["hwnd"],
                "answered": {"choice": "doNotSave", "title": prompt["title"], "size": [width, height],
                             "button": list(boxes[1])}}

    def _post_click(self, hwnd: int, x: int, y: int) -> None:
        """A posted left click at a screen point of one window, as the verified recipe did."""
        point = wt.POINT(x, y)
        user32.ScreenToClient(hwnd, ctypes.byref(point))
        lparam = ((point.y & 0xFFFF) << 16) | (point.x & 0xFFFF)
        me = int(kernel32.GetCurrentThreadId())
        thread = _thread_of(hwnd)
        attached = bool(thread and thread != me and user32.AttachThreadInput(me, thread, True))
        try:
            for message, wparam in ((WM_MOUSEMOVE, 0), (WM_LBUTTONDOWN, MK_LBUTTON), (WM_LBUTTONUP, 0)):
                if not user32.PostMessageW(hwnd, message, wparam, lparam):
                    raise BridgeError("E_PARTIAL_COMPLETION", "A click on CSP's save prompt was refused",
                                      state_change="possible")
                if message == WM_LBUTTONDOWN:
                    time.sleep(CLICK_PRESS_SECONDS)
        finally:
            if attached:
                user32.AttachThreadInput(me, thread, False)

    # After a click, the prompt must go away within this long before anything else
    # is clicked: a prompt still open would otherwise take a second, stale click.
    prompt_hide_wait_seconds = 3.0

    def _await_exit(self, process: Any, timeout: float, before: set[int], main_class: str) -> dict[str, Any]:
        """Wait for CSP to exit after WM_CLOSE, answering its save prompts on the way.

        The windows are listed on the calling thread; the worker is asked only when
        a new one shows, and a busy worker only means looking again on the next
        pass, so a close with no prompt never depends on the worker.
        """
        answered: list[dict[str, Any]] = []
        last_post = time.monotonic()
        deadline = last_post + timeout
        unknown_since = 0.0
        unknown: Any = None
        posts = 1
        busy = False
        click_may_land = False
        clicked, clicked_at = 0, 0.0

        def result(outcome: str, **extra: Any) -> dict[str, Any]:
            report = {"outcome": outcome, "answered": answered, "closeMessages": posts, **extra}
            if click_may_land:
                report["clickMayStillLand"] = True
            return report

        while True:
            if process.wait(min(self.prompt_poll_seconds, max(0.0, deadline - time.monotonic()))):
                return result("exited")
            if time.monotonic() >= deadline:
                return result("workerBusy" if busy else "timeout", unrecognized=unknown)
            candidates = self._new_windows(before)
            if self._close_appeared is not None:
                self._close_appeared.update(candidates)
            if clicked:
                if clicked in candidates:
                    if time.monotonic() - clicked_at < self.prompt_hide_wait_seconds:
                        continue
                    return result("unrecognizedPrompt", unrecognized={
                        "why": "the save prompt stayed open after Do Not Save", "hwnd": clicked})
                clicked = 0
            if not candidates:
                busy, unknown_since, unknown = False, 0.0, None
                if time.monotonic() - last_post >= self.repost_close_seconds:
                    last_post = time.monotonic()
                    main = self.main_window()
                    if main and user32.PostMessageW(main, WM_CLOSE, 0, 0):
                        posts += 1
                        self._event("closeReposted", count=posts)
                continue
            try:
                ran, found = self.desktop.try_call(self._answer_save_prompt, self.prompt_call_timeout_seconds,
                                                   before, main_class)
            except Exception as exc:  # a vanished window mid-check: look again
                ran, found = True, {"unrecognized": None, "why": type(exc).__name__}
            if not ran:
                busy = True
                click_may_land = click_may_land or found == "started"
                continue
            busy = False
            if found and "answered" in found:
                answered.append(found["answered"])
                self._event("savePromptAnswered", **found["answered"])
                unknown_since, unknown = 0.0, None
                clicked, clicked_at = found["hwnd"], time.monotonic()
                if len(answered) >= self.max_prompt_answers:
                    return result("tooManyPrompts")
                last_post = clicked_at  # the answer resumes the close: give it a moment
                deadline = last_post + timeout
                continue
            if found and "unrecognized" in found:
                unknown = found
                unknown_since = unknown_since or time.monotonic()
                if time.monotonic() - unknown_since >= self.unknown_prompt_grace_seconds:
                    return result("unrecognizedPrompt", unrecognized=found)
            else:
                unknown_since, unknown = 0.0, None

    def close(self, *, force: bool, timeout_seconds: float | None = None, reason: str = "requested",
              restore: bool = True) -> dict[str, Any]:
        with self._lock:
            process = self.process
            if process is None:
                return {"closed": True, "wasRunning": False,
                        "restore": self._restore_if_possible() if restore else self.last_restore}
            timeout = self.close_timeout_seconds if timeout_seconds is None else timeout_seconds
            self._closing = True
            self.state = "closing"
            answered: list[dict[str, Any]] = []
            close_messages = 0
            if process.running():
                main = self.main_window()
                main_class = _class(main) if main else ""
                retry = time.monotonic() - self._close_posted_at < 600 and self._close_appeared is not None
                if force and retry:
                    # An earlier close already waited on a prompt: do not wait again.
                    timeout = min(timeout, 5)
                # Windows shown now are not prompts this WM_CLOSE raises (a hidden
                # window that CSP shows again for a prompt still counts as new).  On a
                # retry, the windows that appeared after the earlier WM_CLOSE still
                # count as new; anything opened since then does not.
                visible = {hwnd for hwnd in self.desktop.windows() if user32.IsWindowVisible(hwnd)} if main else set()
                if retry:
                    before = visible - set(self._close_appeared or ())
                else:
                    before = visible
                    self._close_appeared = set()
                # PostMessage reaches a window on another desktop of the same session.
                posted = bool(main and user32.PostMessageW(main, WM_CLOSE, 0, 0))
                waited: dict[str, Any] = {"outcome": "notPosted", "answered": []}
                if posted:
                    self._close_posted_at = time.monotonic()
                    waited = self._await_exit(process, timeout, before, main_class)
                answered = waited["answered"]
                close_messages = waited.get("closeMessages", 0)
                if waited["outcome"] != "exited":
                    if not force:
                        self.state = "running"
                        self._closing = False
                        reasons = {
                            "notPosted": "WM_CLOSE could not be posted to CSP's main window",
                            "timeout": "CSP did not exit after WM_CLOSE; a prompt may be open",
                            "unrecognizedPrompt": "CSP shows a window the session does not answer at close",
                            "workerBusy": "CSP shows a prompt, but the worker is busy with another call",
                            "tooManyPrompts": "CSP kept asking to save after every answer",
                        }
                        return {
                            "closed": False,
                            "reason": reasons[waited["outcome"]],
                            "savePromptsAnswered": answered,
                            "closeMessages": waited.get("closeMessages", 0),
                            "unrecognized": waited.get("unrecognized"),
                            "clickMayStillLand": bool(waited.get("clickMayStillLand")),
                            "visibleWindows": self.visible_windows(),
                        }
                    process.terminate_tree()
                    self._event("terminated", processId=process.pid, reason=reason, waited=waited["outcome"])
            exit_code = process.exit_code()
            self._stop_monitor()
            own = self._wait_own_tree_gone(int(process.pid))
            process.release()
            self.process = None
            self._event("closed", exitCode=exit_code, reason=reason)
            self._record_end_state()
            report = self._restore_if_possible(exclude=own) if restore else self._defer("not requested")
            return {"closed": True, "wasRunning": True, "exitCode": exit_code, "savePromptsAnswered": answered,
                    "closeMessages": close_messages, "restore": report}

    def _record_end_state(self) -> None:
        try:
            self.guard.record_end_state()
        except Exception as exc:  # restore can still record it later
            self._event("endStateError", error=type(exc).__name__)

    def _defer(self, reason: str) -> dict[str, Any]:
        self.state = "restorePending"
        report = {"restored": False, "deferred": True, "reason": reason,
                  "snapshotId": self.guard.snapshot_dir.name if self.guard.snapshot_dir else None}
        self.last_restore = report
        self._event("restoreDeferred", reason=reason)
        return report

    def _restore_if_possible(self, exclude: set[int] = frozenset()) -> dict[str, Any]:
        if self.guard.snapshot_dir is None:
            self.state = "idle"
            return {"restored": True, "snapshot": None}
        entries = self._processes()
        foreign = csp_processes(entries, set(exclude) | self.own_tree(entries))
        if foreign:
            # Writing over settings files that another CSP has open could corrupt them.
            return self._defer("A CLIP STUDIO process the hidden session did not start is running")
        try:
            report = self.guard.restore()
        except Exception as exc:
            report = {"restored": False, "error": f"{type(exc).__name__}: {exc}"}
        self.last_restore = report
        self.state = "idle" if report.get("restored") else "restorePending"
        self._event("restored" if report.get("restored") else "restoreIncomplete",
                    residual=report.get("residualDifferenceCount"), conflicts=len(report.get("conflicts", [])))
        return report

    def shutdown(self) -> dict[str, Any]:
        """Server exit: close our CSP; restore only what this process may restore now.

        A restore that was deferred because another CSP ran stays pending for an
        explicit csp_hidden_session call: it is never run unattended.
        """
        deferred = self.state == "restorePending" and self.process is None
        return self.close(force=True, reason="serverExit", restore=not deferred)

    def restore_pending(self, *, discard: bool = False) -> dict[str, Any]:
        with self._lock:
            if self.pid:
                raise BridgeError("E_POLICY_DENIED", "Close the hidden CSP before restoring settings", retryable=True)
            foreign = self.foreign_csp()
            if foreign:
                raise BridgeError(
                    "E_POLICY_DENIED",
                    "Close every CLIP STUDIO process before restoring its settings",
                    retryable=True,
                    details={"processes": [{"pid": item.pid, "name": item.name} for item in foreign]},
                )
            if self.guard.snapshot_dir is None:
                pending = self.guard.pending_snapshots()
                if len(pending) != 1:
                    raise BridgeError(
                        "E_POLICY_DENIED" if pending else "E_WINDOW_NOT_FOUND",
                        "Exactly one pending snapshot is required",
                        details={"pendingSnapshots": [item.name for item in pending]},
                    )
                self.guard.adopt(pending[0])
            if discard:
                name = self.guard.snapshot_dir.name
                self.guard.discard()
                self.state = "idle"
                self._event("discarded", snapshotId=name)
                return {"discarded": True, "snapshotId": name}
            return self._restore_if_possible()

    # ----- monitor -----
    def _start_monitor(self) -> None:
        # A fresh event per guard thread: an old thread that has not exited yet stays stopped.
        stop = threading.Event()
        self._monitor_stop = stop
        self._monitor = threading.Thread(target=self._watch, args=(stop,), name="csp-hidden-guard", daemon=True)
        self._monitor.start()

    def _stop_monitor(self) -> None:
        # Never join here: the caller may hold the lock the guard thread is waiting for.
        self._monitor_stop.set()
        self._monitor = None

    def _watch(self, stop: threading.Event) -> None:
        while not stop.wait(self.guard_poll_seconds):
            try:
                self.check_once()
            except Exception as exc:  # the guard must keep running
                self._event("guardError", error=type(exc).__name__)

    def check_once(self) -> None:
        """One guard pass: close our CSP if a user-started one appears; notice our exit."""
        process = self.process
        if process is None or self._closing:
            return
        if not process.running():
            with self._lock:
                if self.process is process and not self._closing:
                    self._event("exitedUnexpectedly", exitCode=process.exit_code())
                    self._stop_monitor()
                    own = self._wait_own_tree_gone(int(process.pid))
                    process.release()
                    self.process = None
                    self._record_end_state()
                    self._restore_if_possible(exclude=own)
            return
        foreign = self.foreign_csp()
        if foreign:
            self._event("foreignCsp", processes=[{"pid": item.pid, "name": item.name} for item in foreign])
            self.close(force=True, timeout_seconds=min(30, self.close_timeout_seconds), reason="foreignCsp")


# ---------------------------------------------------------------------------
# Hooks used by win32_backend while the hidden backend is active
# ---------------------------------------------------------------------------

class HiddenHooks:
    def __init__(self, desktop: HiddenDesktop, session: HiddenSession) -> None:
        self.desktop = desktop
        self.session = session
        self._attached_thread = 0
        self._modifiers_down: set[int] = set()
        self._modifiers_released: set[int] = set()
        self._keys_down: set[int] = set()
        self._key_released = False
        self._mouse_target = 0
        self._mouse_held = False
        self._mouse_lparam_last = 0

    # ----- guards -----
    def check_thread(self) -> None:
        if not self.desktop.on_worker():
            raise BridgeError(
                "E_CAPABILITY_UNAVAILABLE",
                "A hidden-desktop operation ran outside the hidden-desktop worker thread",
                details={"backend": "hidden"},
            )

    @property
    def pid(self) -> int:
        return self.session.pid

    def ui_thread(self) -> int:
        main = self.session.main_window()
        return _thread_of(main) if main else 0

    # ----- state the foreground backend reads from the visible desktop -----
    def foreground_window(self) -> int:
        """CSP's active window: the hidden desktop is never the foreground desktop."""
        self.check_thread()
        thread = self.ui_thread()
        if not thread:
            return 0
        info = GUITHREADINFO()
        info.cbSize = ctypes.sizeof(GUITHREADINFO)
        if user32.GetGUIThreadInfo(thread, ctypes.byref(info)) and info.hwndActive:
            return int(info.hwndActive)
        with self._attached(thread):
            return int(user32.GetActiveWindow() or 0)

    def get_last_input(self) -> tuple[int, int]:
        # Physical input never reaches the hidden desktop, so it cannot race with
        # posted input there; the user keeps working while CSP is driven.
        return HIDDEN_INPUT_TICK, HIDDEN_IDLE_MS

    def pressed_input_keys(self) -> list[dict[str, Any]]:
        return []

    def window_belongs_to_main(self, hwnd: int, main_hwnd: int) -> bool:
        """Only one CSP lives on the hidden desktop, so its windows form one chain.

        CSP 1.11.10 gives its New window a hidden owner outside the main window's
        ownership chain; on the hidden desktop the process identity is decisive.
        """
        pid = self.pid
        return bool(hwnd and main_hwnd and pid and _pid_of(hwnd) == pid and _pid_of(main_hwnd) == pid
                    and is_csp_window(hwnd))

    def is_csp_window(self, hwnd: int) -> bool:
        return is_csp_window(hwnd)

    def own_windows(self) -> list[int]:
        self.check_thread()
        pid = self.pid
        return [hwnd for hwnd in self.desktop.windows()
                if pid and _pid_of(hwnd) == pid and is_csp_class(_class(hwnd))]

    def window_at_point(self, x: int, y: int) -> int:
        """The deepest CSP window under a point, by z-order on the hidden desktop."""
        for hwnd in self.own_windows():
            if not _paintable(hwnd):
                continue
            if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & (WS_EX_LAYERED | WS_EX_TRANSPARENT) == (
                WS_EX_LAYERED | WS_EX_TRANSPARENT
            ):
                continue
            left, top, right, bottom = _rect(hwnd)
            if not (left <= x < right and top <= y < bottom):
                continue
            current = hwnd
            for _depth in range(16):
                point = wt.POINT(x, y)
                user32.ScreenToClient(current, ctypes.byref(point))
                child = int(user32.ChildWindowFromPointEx(current, point, CWP_SKIPINVISIBLE | CWP_SKIPTRANSPARENT) or 0)
                if not child or child == current:
                    break
                current = child
            return current
        return 0

    def grab(self, rect: tuple[int, int, int, int]) -> Any:
        """Compose CSP's visible windows as the screen would show them, then crop."""
        from PIL import Image

        self.check_thread()
        left, top, right, bottom = rect
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", "CSP capture rectangle is empty")
        canvas = Image.new("RGB", (width, height), (0, 0, 0))
        painted = 0
        for hwnd in reversed(self.own_windows()):
            if not _paintable(hwnd):
                continue
            window_left, window_top, window_right, window_bottom = _rect(hwnd)
            if window_right <= left or window_left >= right or window_bottom <= top or window_top >= bottom:
                continue
            pixels, window_width, window_height = print_window(hwnd)
            image = Image.frombuffer("RGBA", (window_width, window_height), pixels, "raw", "BGRA", 0, 1).convert("RGB")
            canvas.paste(image, (window_left - left, window_top - top))
            painted += 1
        if not painted:
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", "No CSP window covers the capture rectangle", retryable=True)
        return canvas

    # ----- posted input -----
    class _Attach:
        def __init__(self, hooks: "HiddenHooks", thread: int) -> None:
            self.hooks, self.thread, self.owned = hooks, thread, False

        def __enter__(self) -> "HiddenHooks._Attach":
            if self.hooks._attached_thread != self.thread:
                self.hooks._attach(self.thread)
                self.owned = True
            return self

        def __exit__(self, *_exc: Any) -> None:
            if self.owned and not self.hooks._holding():
                self.hooks._detach()

    def _attached(self, thread: int) -> "HiddenHooks._Attach":
        return HiddenHooks._Attach(self, thread)

    def _attach(self, thread: int) -> None:
        if self._attached_thread == thread:
            return
        if self._attached_thread:
            self._detach()
        me = int(kernel32.GetCurrentThreadId())
        if not user32.AttachThreadInput(me, thread, True):
            raise BridgeError("E_CAPABILITY_UNAVAILABLE", "AttachThreadInput to CSP failed", retryable=True)
        self._attached_thread = thread

    def _detach(self) -> None:
        if self._attached_thread:
            user32.AttachThreadInput(int(kernel32.GetCurrentThreadId()), self._attached_thread, False)
            self._attached_thread = 0

    def _holding(self) -> bool:
        return bool(self._modifiers_down or self._keys_down or self._mouse_held)

    def _set_key_state(self, codes: set[int], down: bool) -> None:
        state = (ctypes.c_ubyte * 256)()
        user32.GetKeyboardState(state)
        for code in codes:
            value = 0x80 if down else 0
            state[code] = value
            state[_SIDE_KEYS.get(code, code)] = value
        user32.SetKeyboardState(state)

    def _focus_target(self) -> int:
        return int(user32.GetFocus() or user32.GetActiveWindow() or self.session.main_window() or 0)

    def _system_keys(self) -> bool:
        # With Alt held and Ctrl not held, Windows delivers WM_SYSKEY* messages.
        return VK_MENU in self._modifiers_down and VK_CONTROL not in self._modifiers_down

    def _post(self, hwnd: int, message: int, wparam: int, lparam: int) -> None:
        if hwnd and user32.PostMessageW(hwnd, message, wparam, lparam):
            return
        if message in (WM_KEYUP, WM_SYSKEYUP) and not (hwnd and user32.IsWindow(hwnd)):
            # The key-down closed its window (Enter on a dialog): the key-up goes to
            # whatever has the focus now, as a physical key-up would.
            target = self._focus_target()
            if target and user32.PostMessageW(target, message, wparam, lparam):
                return
            return
        raise BridgeError("E_PARTIAL_COMPLETION", "A posted input message was refused", state_change="possible",
                          details={"message": message, "windowExists": bool(hwnd and user32.IsWindow(hwnd))})

    def _key(self, code: int, up: bool) -> None:
        thread = self.ui_thread()
        if not thread:
            raise BridgeError("E_CSP_NOT_RUNNING", "The hidden CSP has no window to receive input", retryable=True)
        self._attach(thread)
        target = self._focus_target()
        scan = (int(user32.MapVirtualKeyW(code, 0)) & 0xFF) << 16
        if code in _SIDE_KEYS:
            if not up:
                self._set_key_state({code}, True)
                self._modifiers_down.add(code)
                system = self._system_keys()
                self._post(target, WM_SYSKEYDOWN if system else WM_KEYDOWN, code,
                           1 | scan | (0x20000000 if system else 0))
                return
            if code not in self._modifiers_down:
                return
            if self._key_released:
                time.sleep(MODIFIER_HOLD_SECONDS)
                self._key_released = False
            system = self._system_keys()
            self._post(target, WM_SYSKEYUP if system else WM_KEYUP, code, 1 | scan | 0xC0000000)
            self._modifiers_down.discard(code)
            self._modifiers_released.add(code)
            if not self._modifiers_down:
                # Clear the shared state only once CSP has had time to read every up.
                time.sleep(MODIFIER_TAIL_SECONDS)
                self._set_key_state(self._modifiers_released, False)
                self._modifiers_released.clear()
            return
        system = self._system_keys()
        context = 0x20000000 if system else 0
        if not up:
            self._post(target, WM_SYSKEYDOWN if system else WM_KEYDOWN, code, 1 | scan | context)
            self._keys_down.add(code)
            return
        if code not in self._keys_down:
            return
        time.sleep(KEY_GAP_SECONDS)
        self._post(target, WM_SYSKEYUP if system else WM_KEYUP, code, 1 | scan | 0xC0000000 | context)
        self._keys_down.discard(code)
        self._key_released = True

    @staticmethod
    def _decode_point(dx: int, dy: int) -> tuple[int, int]:
        vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        return vx + round(dx * max(1, vw - 1) / 65535), vy + round(dy * max(1, vh - 1) / 65535)

    def _mouse_lparam(self, hwnd: int, x: int, y: int) -> int:
        point = wt.POINT(x, y)
        user32.ScreenToClient(hwnd, ctypes.byref(point))
        return ((point.y & 0xFFFF) << 16) | (point.x & 0xFFFF)

    def _captured_or(self, fallback: int) -> int:
        thread = self.ui_thread()
        if thread:
            info = GUITHREADINFO()
            info.cbSize = ctypes.sizeof(GUITHREADINFO)
            if user32.GetGUIThreadInfo(thread, ctypes.byref(info)) and info.hwndCapture:
                return int(info.hwndCapture)
        return fallback

    def _mouse(self, flags: int, x: int, y: int) -> None:
        if flags & MOUSEEVENTF_MOVE:
            target = self._captured_or(self._mouse_target) if self._mouse_held else self.window_at_point(x, y)
            if target:
                lparam = self._mouse_lparam(target, x, y)
                if self._mouse_held:
                    self._mouse_lparam_last = lparam
                self._post(target, WM_MOUSEMOVE, MK_LBUTTON if self._mouse_held else 0, lparam)
            time.sleep(0.02)
        if flags & MOUSEEVENTF_LEFTDOWN:
            target = self.window_at_point(x, y)
            if not target:
                raise BridgeError("E_USER_INTERRUPTED", "No CSP window under the requested point", retryable=True)
            thread = self.ui_thread()
            if thread:
                self._attach(thread)
            self._mouse_lparam_last = self._mouse_lparam(target, x, y)
            self._post(target, WM_LBUTTONDOWN, MK_LBUTTON, self._mouse_lparam_last)
            self._mouse_target = target
            self._mouse_held = True
            time.sleep(CLICK_PRESS_SECONDS)
        if flags & MOUSEEVENTF_LEFTUP:
            if not self._mouse_held:
                return
            target = self._captured_or(self._mouse_target)
            self._post(target, WM_LBUTTONUP, 0, self._mouse_lparam(target, x, y))
            self._mouse_held = False
            self._mouse_target = 0

    def send_inputs(self, inputs: Any) -> None:
        """Deliver win32_backend INPUT records as posted messages to the hidden CSP."""
        self.check_thread()
        for item in inputs:
            if item.type == INPUT_KEYBOARD:
                flags = int(item.ki.dwFlags)
                if flags & (KEYEVENTF_UNICODE | KEYEVENTF_SCANCODE) or not item.ki.wVk:
                    raise unsupported("Text input is not available in hidden-desktop mode; it was not verified there")
                self._key(int(item.ki.wVk), bool(flags & KEYEVENTF_KEYUP))
            elif item.type == INPUT_MOUSE:
                flags = int(item.mi.dwFlags)
                if flags & ~_SUPPORTED_MOUSE_FLAGS or not flags & MOUSEEVENTF_ABSOLUTE:
                    raise unsupported(
                        "Only left-button clicks and drags are available in hidden-desktop mode; "
                        "the wheel and other buttons were not verified there"
                    )
                x, y = self._decode_point(int(item.mi.dx), int(item.mi.dy))
                self._mouse(flags, x, y)
            else:
                raise unsupported("Hardware input records are not available in hidden-desktop mode")
        if not self._holding():
            self._detach()

    def text_target(self) -> int:
        """The CSP window that holds the keyboard focus, if typed text may go there.

        In the Text tool the focus is CSP's main window itself; in CSP's own dialogs
        it is a field inside them.  A standard #32770 dialog (a file dialog) never
        qualifies: paths go through csp_native_file_dialog only.  A top-level window
        that holds the focus itself qualifies only as the main window or the New
        dialog, the two windows generic input may address, so a prompt's
        custom-drawn buttons never receive characters.
        """
        focus = int(user32.GetFocus() or 0)
        if not focus or _pid_of(focus) != self.pid:
            return 0
        root = int(user32.GetAncestor(focus, 2) or 0) or focus  # GA_ROOT
        if _class(root) == "#32770" or _class(focus) == "#32770" or not _CSP_CLASS.match(_class(root)):
            return 0
        if focus == root:
            main = self.session.main_window()
            new_dialog = bool(main and _class(focus) == _class(main) + CSP_DIALOG_CLASS_SUFFIX
                              and _title(focus) == "New")
            if focus != main and not new_dialog:
                return 0
        return focus

    def type_text(self, text: str, cancel_event: threading.Event | None = None) -> int:
        """Post one WM_CHAR per character to CSP's focus window; no IME, no key events."""
        self.check_thread()
        check_typed_text(text)
        thread = self.ui_thread()
        if not thread:
            raise BridgeError("E_CSP_NOT_RUNNING", "The hidden CSP has no window to receive text", retryable=True)
        sent = 0
        with self._attached(thread):
            target = self.text_target()
            if not target:
                raise BridgeError(
                    "E_POLICY_DENIED",
                    "No CSP field or Text-tool edit holds the focus; typed text goes only to CSP's own windows",
                    retryable=True,
                    details={"backend": "hidden"},
                    recovery=["Click into the CSP field or start a Text-tool edit, capture, and retry"],
                )
            for character in text:
                cancelled = cancel_event is not None and cancel_event.is_set()
                if cancelled or self.text_target() != target:
                    raise BridgeError(
                        "E_PARTIAL_COMPLETION" if sent else ("E_CANCELLED" if cancelled else "E_USER_INTERRUPTED"),
                        "Typed text was cancelled" if cancelled else "The CSP focus changed while text was posted",
                        retryable=True,
                        state_change="possible" if sent else "none",
                        details={"completedCharacters": sent, "totalCharacters": len(text)},
                        recovery=["Call csp_capture before retrying"],
                    )
                if not user32.PostMessageW(target, WM_CHAR, ord(character), 1):
                    raise BridgeError(
                        "E_PARTIAL_COMPLETION", "A posted character was refused", retryable=True,
                        state_change="possible" if sent else "none",
                        details={"completedCharacters": sent, "totalCharacters": len(text)},
                    )
                sent += 1
                time.sleep(TEXT_GAP_SECONDS)
        return target

    def reset_input(self) -> None:
        """Release anything a failed operation left held; called after every tool call."""
        try:
            if self._mouse_held and self._mouse_target:
                try:
                    # Release at the last posted point, so a broken stroke ends where it stopped.
                    self._post(self._mouse_target, WM_LBUTTONUP, 0, self._mouse_lparam_last)
                except BridgeError:
                    pass
            held = self._modifiers_down | self._modifiers_released
            if held and self._attached_thread:
                self._set_key_state(held, False)
        finally:
            self._mouse_held = False
            self._mouse_target = 0
            self._modifiers_down.clear()
            self._modifiers_released.clear()
            self._keys_down.clear()
            self._key_released = False
            self._detach()
