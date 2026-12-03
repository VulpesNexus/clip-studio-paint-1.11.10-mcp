# Hidden-desktop mode

With `"backend": "hidden"`, the server starts its own CSP on a private Windows desktop that is never switched into view and drives it there. Nothing appears on the desktop you work on, nothing takes the focus, and your keyboard and mouse never reach that CSP, so you can keep working while the agent does. The default backend, `foreground`, is unchanged: it drives the CSP window on your desktop.

## Enable it

1. Close CSP.
2. Rerun *configure.ps1* with `-Backend hidden`, or set `"backend": "hidden"` in *config/config.local.json*.
3. Restart the MCP host so the server starts again, then call `csp_health` and `csp_launch`.

Registration does not change: the same 10 token-gated tools stay auto-approved, and the new `csp_hidden_session` tool needs approval like any other write.

Optional settings, in a `hidden_desktop` object of the local configuration:

| Key | Default | Meaning |
|---|---|---|
| `snapshot_dir` | *state/hidden-desktop* in the repository (Git ignores *state/*) | Where the settings snapshot is kept during a session |
| `settings_roots` | The CSP settings folder that holds the pinned *default.khc*, *%APPDATA%\CELSYS*, *%APPDATA%\CELSYS_EN*, and *%ProgramData%\CELSYS* | The folders the snapshot covers: objects with a `path` and an optional `reference_only` list |
| `ready_timeout_seconds` | 60 | How long `csp_launch` waits for a ready main window |
| `close_timeout_seconds` | 60 | How long a close waits after *WM_CLOSE* |
| `guard_poll_ms` | 1000 | How often the guard looks for a CSP you started |

A settings root must be a *CELSYS*, *CELSYS_EN*, or *CELSYSUserData* folder; settings roots must not contain one another, and neither a path root nor the snapshot folder may overlap one. These settings are read only when the backend is `hidden`. Folders under `reference_only` (by default *CLIPStudioCommon/Material* and *CLIPStudioPaintData* in the documents folder, about 1.2 GB on the machine it was built on, and all of *ProgramData*) are checked by size and time stamp instead of being copied.

## A session

- `csp_launch` refuses while any CLIP STUDIO process is running, or while an earlier session left a snapshot that was never restored. Otherwise it snapshots the settings (about 15 seconds for 100 MB copied and 30,000 files recorded), starts CSP on the private desktop inside a job that ends it if the server dies, and waits until the main window is ready.
- Capture, registered commands, Auto Actions, clicks, drags, pointer moves, navigation keys, `csp_cancel`, the native file dialog, and `csp_open_document` work through the same preflight, capture, and token flow as before.
- `csp_hidden_session` with `action: "close"` sends *WM_CLOSE*. If CSP does not exit in time, a prompt is probably open: the call says so and lists CSP's visible windows; capture and answer it, or repeat with `force: true` to end CSP and its child processes. After CSP exits, the settings are restored and compared again; the result lists what was restored and must report zero residual differences.
- When the server exits, it closes its CSP (forcing it after the timeout) and restores the settings, unless a restore is already deferred (below).
- While a session runs, the guard checks every second for a CLIP STUDIO process it did not start. If one appears, it closes its own CSP (*WM_CLOSE*, then ending its own process tree after 30 seconds) and does not restore the settings while that CSP runs, since writing over files another CSP has open could damage them. The snapshot stays pending, also across a server restart; once every CSP is closed, `csp_hidden_session` with `action: "restore_pending"` puts the session's changes back, and `"discard_pending"` deletes the snapshot after a review.
- `csp_hidden_session` with `status` and with `close` and `force: true` run outside the worker thread, so they still answer when a call is stuck behind a hung CSP.

## What the settings guard covers

CSP writes dozens of files while it runs and when it closes: preferences, palette and workspace state, the shortcut database, brush and color state, a document-catalog entry for each new document, and boot counters. Windows also records every path typed into a file dialog in *HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\ComDlg32*. Before CSP starts, the guard copies the settings files and records the values under that key and under *HKCU\Software\CELSYS*. When CSP exits, it records what every changed entry looks like at that moment. The restore then works three ways: it reverts an entry only while it still looks as the session left it, so anything changed afterward (by a CSP you started, or another program) is reported as a conflict and left alone. Changed and removed files are copied back, files CSP added are moved into the snapshot's quarantine, and the result is compared again. A clean restore deletes the snapshot, which holds a copy of CSP's sign-in database. A changed file under a reference-only folder cannot be put back; it is reported as unrestorable and the snapshot is kept.

*ComDlg32* is shared by every program, so there the guard reverts a list only when every entry added or changed in it names a file the session saved or opened, or CSP's executable; a list another program also wrote to during the session is left as it is and reported, entry names only. A dialog list whose only change is a new order (CSP saving over a file already in the list) is left reordered. The documents you save into the path roots are, of course, kept.

## What differs from the foreground backend

| Area | Hidden backend |
|---|---|
| Launch | CSP is started by the server only, with no document argument: CSP's command-line handoff looks for a running instance on the caller's desktop and would start a second, visible one |
| Capture | *PrintWindow* of each visible CSP window, composed in z-order and cropped to the main window: CSP's own dialogs appear in the capture; no other program's windows can. Windows count as CSP's by their GUID-named classes (and *#32770*): on the hidden desktop the text-input framework also creates *UAC Input Indicator* windows inside CSP's process |
| Keys | Posted *WM_KEYDOWN*/*WM_KEYUP* (*WM_SYSKEY\** with Alt), with the modifiers set in the key state CSP's thread shares with the server's worker thread while the keys are read |
| Mouse | Posted left-button messages in the client coordinates of the CSP window under the point; no cursor movement |
| Focus | Never changed; "foreground" means CSP's own active window |
| User activity | Not checked: physical input cannot reach the private desktop |
| CSP's own dialogs | The *New* dialog takes generic capture-bound input, since the capture shows it; CSP's other dialogs (warnings, save prompts) take only `csp_cancel`, and a standard *#32770* dialog still needs `csp_native_file_dialog` or `csp_cancel` |
| Save As | `csp_native_file_dialog` also selects the file type that matches the extension (*CLIP STUDIO FORMAT*, *PNG*, *JPEG*, *BMP*, *TIFF*, *Targa*, *Photoshop Document*, *Photoshop Big Document*, in the English interface); the dialog fails closed when the list is not recognized |
| `csp_open_document` | Sends the registered *Ctrl+O* and fills CSP's *Open* dialog |

## Disabled in hidden mode

These were not verified on the hidden desktop and return `E_CAPABILITY_UNAVAILABLE` with a reason:

- `csp_scroll` (mouse wheel) and `csp_type_text` (typed text and IME);
- right and middle buttons, and double-clicks;
- `csp_window_action`;
- the profiled New-dialog, page-copy-warning, and CST-conversion tools: generic input covers CSP's own dialogs here.

While a selection is visible, its marching ants animate, so no capture matches the next one pixel for pixel and capture-bound input is refused; run the steps that follow a selection in one `csp_run_command_sequence`, as the acceptance test does with *Ctrl+A* and *Ctrl+Z*, or deselect first.

Still unverified even where enabled: tools that read the physical key state (*Space*-drag panning, a modifier held during a drag), and pen pressure, which mouse messages cannot carry. CSP features that hand off to another program through the shell (help links, the *CLIP STUDIO* launcher) could open a window on your desktop if that program is already running there; no registered command does this, but a generic click could.

## How it works

One worker thread joins the private desktop with *SetThreadDesktop* when the server starts, and every tool call runs on it. Window enumeration therefore sees only that desktop, and *AttachThreadInput*, which works only between threads of one desktop, gives the worker CSP's key state. The win32 backend's primitives that read or act on the visible desktop (foreground window, input state, *SendInput*, screen capture, focus) defer to the hidden backend and refuse to run on any other thread. *SendInput* is never called in this mode.

## Evidence

- 2026-12-04, feasibility: CSP EX 1.11.10 started on a never-switched desktop with no dialogs (main window after about 5 seconds), took posted shortcuts (*Ctrl+N*, *Esc*, *Enter*, *Ctrl+Shift+S*, *Ctrl+O*, *Ctrl+W*, *Ctrl+A*, *Alt+Backspace*, *Delete*, *Ctrl+Z*, *Ctrl+D*, *E*), saved through the native dialogs including a PNG chosen in the type list with no follow-up prompt, undid an edit (a filled canvas exported black, cleared white, undone black again), took a posted click and a 20-step drag, was captured with *PrintWindow* including the canvas and dialogs, and exited on *WM_CLOSE* in about 2 seconds. The settings restore left zero differences.
- The live acceptance run of this backend is recorded in [the validation record](VALIDATION.md).
