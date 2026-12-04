# Validation record

Evidence for the `csp-1.11.10-dpi96-v1` profile: CLIP STUDIO PAINT 1.11.10.0 at window DPI 96, on Windows 11 with a French display language. Newest first.

## 2026-12-04, later: typed text and the save prompt in hidden mode

- Findings from a driver that another session built on this backend's primitives for its own work (posted messages, not the MCP tools), CSP EX 1.11.10 on the private desktop. Worked: menus opened by posted clicks; *File > Export animation > Image sequence* and its settings dialog, including the folder picker filled by *WM_SETTEXT*; *File > Export (Single Layer) > .png*; *WM_CHAR* into CSP's own fields; Text-tool edits with posted keys and with *WM_CHAR*. Did not work: the *Figure* and stream-line tools that need a press-drag (each posted press scrolled the view and left a one-point guide). Two of its sessions ended with CSP still running 60 seconds after *WM_CLOSE*, reported as stuck on a save prompt, and were ended; both restores were clean.
- Three probes, posted messages through the backend's primitives. The first: with the Text tool, CSP's keyboard focus is its main window, and *WM_CHAR* there typed "Ab テスト" into a new text layer of that name, with no IME. The second: *WM_CLOSE* with a changed document raised the save prompt within half a second: a window of CSP's dialog class (the *New* dialog's), titled *CLIP STUDIO PAINT EX*, 325×109 pixels, no child controls, buttons *Save...*, *Do Not Save*, and *Cancel*. The third ran the new close: it recognized the prompt and clicked *Do Not Save*; the prompt went away, CSP kept running with no window in view, and the next *WM_CLOSE* ended it with exit code 0. In the first probe too, with no document changed, CSP had ignored one *WM_CLOSE* and exited on the next.
- Live acceptance with typed text (*tests/acceptance_hidden.py* with `--text-tool`, `--canvas`, and `--commit-tool`), through the controller with preflight, capture, and tokens. The passing run took 84 seconds: launch; *New*; *Ctrl+A* then *Ctrl+Z*; a click on the Text tool and one on the page; "MCP テキスト 1.11" (13 characters) typed by `csp_type_text`; a click on another tool to end the edit; *Save As* to a *.clip* (253,401 bytes) and to a PNG (18,693 bytes, against 10,219 for the blank page of the earlier run); *Ctrl+Z* to leave an unsaved change; then the close, which answered one save prompt (460×109, for the longer document name) with *Do Not Save*, and CSP exited with code 0. The restore put back 64 files and 11 *ComDlg32* values, with no conflict and zero residual difference. The saved files were deleted afterward.
- The first attempt at typing and the first at ending the edit were refused in every run: the Text-tool caret blinks, so a capture differed from the next by 0.009% of pixels; the second attempts went through.
- Two earlier runs failed and were fixed before that one. The first typed the text, then the script compared against a capture already dropped from the cache of eight and stopped with the edit open: CSP reacted to neither of two *WM_CLOSE* messages 30 seconds apart and was ended. The second got through every step, but no window appeared for 30 seconds after *WM_CLOSE*, even after one more at 10 seconds, and the forced close's *WM_CLOSE* ended CSP with exit code 0. With the third probe, that led to posting *WM_CLOSE* again every 5 seconds while CSP runs with no new window in view.
- CSP ran about 9 minutes in all, over six sessions; every restore reported zero residual differences, and no session left a snapshot behind.
- Unit suite on Python 3.14.6: 161 tests, all pass. New: the *WM_CHAR* target and its scope, the text checks at preflight and at input, the prompt's button layout on synthetic images, the close with mocked windows (an answer, one prompt per document, an unknown window, a prompt shown before the close, a busy worker, the repeated *WM_CLOSE*), and the bounded call on the worker.

## 2026-12-04: hidden-desktop backend and the bindings pin

- Unit suite on Python 3.14.6: 139 tests, all pass, including the new shortcut-binding, settings-guard, posted-input, and session tests.
- The bindings pin passed against two copies of *default.khc* that CSP wrote on two closes, with the same 71 bindings and different bytes; the hash pin had rejected the second.
- Dry run with every CSP closed: the settings snapshot copied 2,510 files (103 MB) and recorded 31,679 in about 16 seconds; an immediate comparison found zero differences.
- Live acceptance (*tests/acceptance_hidden.py*), CSP EX 1.11.10 on a private desktop, run through the controller with preflight, capture, and tokens. Nothing appeared on the visible desktop. The passing run took 76 seconds: snapshot and launch 22 seconds; *Ctrl+N*; the *New* dialog confirmed with a posted *Enter* (its capture showed the dialog over CSP); *Ctrl+A* then *Ctrl+Z* as one command sequence, after which the capture matched the one before (0.06% of pixels changed); *Save As* to a *.clip* (226,310 bytes) and, with the type list switched to PNG, to a PNG (10,219 bytes) in *Exports*, no follow-up prompt; *WM_CLOSE*, exit code 0. The restore put back 64 files and 11 *ComDlg32* values, all of them naming the session's files or CSP, with no conflict and zero residual difference, and deleted the snapshot. The two saved files were deleted afterward.
- Two earlier attempts failed and were fixed before that run. The first timed out at startup: on the hidden desktop the text-input framework creates *UAC Input Indicator* windows inside CSP's process, which counted as extra main windows; only CSP's GUID-named classes count now. Its restore put back CSP's 44 changed files, and also 7 *ComDlg32* values: no file dialog was used in that session, so another program had probably written them in those 100 seconds, and the restore of that commit reverted every *ComDlg32* change. That led to the scoped, three-way restore. The second stopped at the step after *Ctrl+A*: a visible selection animates, so no capture taken while it shows can match the next one exactly, as the capture-bound input requires; it also showed that a key-up posted to a dialog the key-down had closed must follow the focus. Its forced close restored the settings with zero residual. CSP ran about 5 minutes in all.
- An independent review of the first commit led to the three-way restore, the scoped *ComDlg32* restore, the root checks, the *New*-dialog-only rule for CSP's own dialogs, and the session tool running off the worker thread.

## 2026-10-25: first full install on the machine it was built on

- PR #2 merged: the PowerShell audit accepts the CST path roots, the root policy is single-sourced from `csp_mcp/config.py` with a drift test, and a PowerShell policy test runs in CI under 5.1 and 7.
- Machine ACL remediation, run by hand: orphaned foreign-SID grants and `Authenticated Users` Modify removed from the project folder, the `cst_copy` root, and the `cst_ascii_copy` root; explicit owner `FullControl` in place; inheritance isolated per folder.
- *install.ps1* completed end to end for the first time: ACL asserts passed on all audited targets, Python 3.14 venv accepted, hash-verified lockfile, `pip check` clean, production profile passed runtime validation. Unit suite from the installed venv: 92 tests, all pass.
- Fixed during this pass: a second PowerShell 5.1 embedded-quote `-c` argument (the venv version check f-string), and pip logging crashes on the ANSI codepage (`PYTHONIOENCODING=utf-8` for child Python calls).

## 2026-10-25: Python 3.14 support

- The installer accepts CPython 3.13 and 3.14, and CI runs the unit suite on both. The dependency lockfile resolves identically for both minors.
- Fixed the interpreter probe for PowerShell 5.1: the probe embedded double quotes, which PS 5.1 strips when passing `-c` arguments to native executables, so the probe failed on every interpreter and *install.ps1* always reported that Python was not found. The probe is now quote-free; a missing rename of a helper call site was caught and fixed by a unit harness around the resolver.
- On the machine it was built on (no *py* launcher; Python install-manager layout under *AppData\Local\Python*), the resolver found `pythoncore-3.14-64` through PATH, created *.venv* on Python 3.14, installed the hash-verified lockfile, and passed `pip check`; the unit suite passed there: 90 tests.
- The ACL asserts were not exercised end to end on this machine: the project directory grants Modify to a non-owner SID, so *install.ps1* fail-closed as designed. Pre-existing and unrelated to Python support.

## 2026-09-23: public fork

- CSP had rewritten *default.khc* on 2026-09-18, so its pinned hash no longer matched. The nine registered bindings were checked again and had not changed: `filenew` *Ctrl+N*, `fileopen` *Ctrl+O*, `fileclose` *Ctrl+W*, `filesaveas` *Ctrl+Shift+S*, `undo` *Ctrl+Z*, `redo` *Ctrl+Y*, `selectall` *Ctrl+A*, and `selectdeselect` *Ctrl+D*, with *Escape* handled by CSP itself. The local pins were refreshed.
- *configure.ps1*, run from a clean copy of the repository with the README's command, found the settings under *Documents\CELSYS*, and wrote profile `csp-1.11.10-dpi96-v1` with the same executable hash as the existing local configuration.
- The unit suite passed on Python 3.14.6: 67 tests. CI runs it on Python 3.13.
- The stdio smoke test passed all 18 checks against the running CSP; the concurrent read took 0.008 seconds against its 0.75-second budget.
- The interactive acceptance test passed. Through the registered `document.open_dialog` command it opened CSP's *Open* dialog (French labels), filled in the fixture path without submitting it, canceled that exact dialog, and compared captures before and after (1.5% of pixels changed, from focus). A first attempt stopped before opening anything because someone used the mouse or keyboard a second after the capture: the fail-closed behavior the token flow promises.

## 2026-09-10: profile added

- All nine registered bindings matched the 1.11.10 shortcut database. *default.khc* is SQLite; its `shortcutmenu` table stores a key and a modifier with the bits Alt=1, Shift=2, and Ctrl=4.
- Against a running 1.11.10, `csp_health` reported the binary, signature, and shortcut pins as supported, and `csp_capabilities` reported a matching profile.
- The stdio smoke test passed every functional check, but on a heavily loaded machine it missed its 0.75-second concurrent-read budget (0.96 seconds).
- `csp_capture` was used for reference captures of CSP's canvas at 100% zoom, with Discord's overlay listed in `capture_ignored_overlays`.

## 2026-09-09: any Windows culture

- The locale gate became optional (`expected_locale: "*"`), and native file dialogs are recognized by exact French, English, and Simplified Chinese labels after normalization rather than by Chinese substrings. The unit suite passed on Python 3.14.6, including the French and English dialog fixtures and the DPI and explicit-locale checks.

## Not yet covered

- The locked Python 3.13 deployment has been tested only in CI, not against a running CSP.
- `csp_open_document` has not been exercised on 1.11.10 with either backend. A submitted save through the native *Save As* dialog has been exercised only with the hidden backend.
- Hidden backend: the mouse wheel, IME composition, characters outside the Basic Multilingual Plane, `csp_type_text` into CSP's own dialog fields (verified only with posted messages), tools that read the physical key state, drags through the MCP tools (the feasibility run posted them directly), a menu item clicked through the MCP tools, the save prompt in another interface language or with several changed documents, and Auto Actions.
- No Auto Action is registered, so `csp_run_auto_action` has only unit coverage.
- Window DPIs other than 96, and dialog languages other than French.
