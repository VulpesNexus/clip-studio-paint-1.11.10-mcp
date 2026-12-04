# Setup

The README has the four commands; this page explains what each one does and the options it takes.

## 1. Configure

```powershell
& .\scripts\configure.ps1 -CspExecutable "$env:ProgramFiles\CELSYS\CLIP STUDIO 1.5\CLIP STUDIO PAINT\CLIPStudioPaint.exe"
```

*configure.ps1* writes *config/config.local.json*, which Git ignores; machine-specific CSP, shortcut, and asset-root paths must never be committed. It:

- checks that the executable is file version 1.11.10.0, signed by CELSYS with a valid Authenticode signature, and published by CELSYS, and records its SHA-256;
- finds CSP's shortcut settings, *CLIPStudioPaintVer1_5_0\Shortcut\default.khc* and *DefaultToolModifyKey.tomd*, and records their SHA-256. *default.khc* is pinned by its bindings (`"pin": "bindings"`), with the hash kept as information, because CSP rewrites the file every time it closes; *DefaultToolModifyKey.tomd* stays pinned by hash. CSP keeps them in *Documents\CELSYS* until they are moved, and in *%APPDATA%\CELSYSUserData\CELSYS* for installations that started on 1.10.13 or later or used *Move user data folder*. The script refuses if it finds both or neither; pass `-ShortcutProfileFiles` with the two paths in that case;
- creates three asset roots under *Documents\CSP-MCP-Assets*: a read-only *Input*, and read/write *Working* and *Exports*. `-AssetsRoot` puts them elsewhere; it must not be a volume root, and it and the repository must not contain one another;
- copies the inert *mcp-dialog-smoke.svg* acceptance fixture into *Input*, unless a file of that name is already there.

`-ExpectedLocale fr-FR`, for example, pins a Windows culture; the default `*` accepts any. `-Backend hidden` runs CSP on a private desktop that is never shown ([hidden-desktop mode](HIDDEN_DESKTOP.md)); the default is `foreground`.

Treat the recorded hashes as an attestation of a machine you have already inspected, not as proof that an arbitrary executable or shortcut file is trustworthy.

CSP rewrites *default.khc* on every close; that no longer stops input, since its bindings rather than its bytes are pinned. A configuration written before this change has no `pin` field and keeps the old hash pin: rerun *configure.ps1* once to switch it, or add `"pin": "bindings"` to the *default.khc* entry by hand. Rerun it as well if *DefaultToolModifyKey.tomd* changes. The script rewrites the whole local file, so add back any `capture_ignored_overlays`, optional path roots, and `hidden_desktop` settings afterward.

The CST-conversion tools need two optional path roots that *configure.ps1* does not write; add them to *config/config.local.json* by hand, and again after each *configure.ps1* run:

| id | Location | Access |
|---|---|---|
| `cst_copy` | *.workspace\csps-cst-working-2026-10-14* in the folder that contains the checkout | read/write |
| `cst_ascii_copy` | *csps-cst-ascii-20261014* directly in *%TEMP%*, an ASCII-only path; only together with `cst_copy` | read/write |

Both are scratch copies, and Windows empties *%TEMP%* from time to time. A configured optional root whose folder is gone is dropped at startup with a note on standard error, and `cst_ascii_copy` goes with a missing `cst_copy`: the server starts with the CST tools unavailable instead of stopping at import. A root that exists but sits at the wrong location is still refused.

*csp_mcp/config.py* is authoritative for which root ids exist, their read/write policy, and these exact locations; *scripts/security-acl.ps1* applies the same id and read/write rules, and a unit test fails if the two drift apart. Any other id is refused.

At runtime, configuration resolves in this order: the absolute path in `CSP_MCP_CONFIG`, then *config/config.local.json*, then the tracked template *config/config.json*, which is not a ready-to-trust machine profile.

## 2. Install

```powershell
& .\scripts\install.ps1
```

The installer creates *.venv* in the repository with CPython 3.13 or 3.14 and installs `mcp==1.30.0`, `pywin32==312`, and `Pillow==13.0.0` from *requirements.lock.txt*, with hashes enforced. It finds Python 3.13 or 3.14 through the *py* launcher or the usual install folders; `-Python` names one explicitly.

It also audits the ACLs of the checkout, every configured path root (the CST copy roots included), and their ancestors. Each audited tree must grant write, delete, or permission changes only to you, SYSTEM, and Administrators; an extra grant inherited from a parent folder is enough to fail the audit. The scripts never change ACLs themselves. If the audit rejects an untrusted ancestor, move the checkout and assets to a trusted directory or have an administrator review the ancestor ACLs. The explicit risk-acceptance switch skips only the initial ancestor gate; it does not repair ACLs or bypass the final requirement that every audited root and file tree be protected.

## 3. Test

```powershell
$Python = Join-Path $PWD '.venv\Scripts\python.exe'

& $Python -X utf8 -m compileall -q csp_mcp server.py tests
& $Python -X utf8 -m unittest discover -s tests -p 'test_*.py' -v
& $Python -X utf8 .\tests\smoke_stdio.py
```

The unit tests always load the tracked *config/config.json*, never *config/config.local.json*: every test module first imports *tests/_tracked_config.py*, so a machine configured for the hidden-desktop backend runs the same tests as any other. Import it in any new test module before `csp_mcp`.

Compilation and unit tests run in GitHub Actions on Windows with Python 3.13 and 3.14. The stdio smoke test also needs a valid local configuration and a running CSP 1.11.10, so hosted CI skips it.

With the hidden backend, the live acceptance test starts CSP on the private desktop, creates a document, selects all and undoes it, saves a *.clip* and a PNG into *Exports*, closes CSP, and requires the settings restore to report zero differences. It needs every CLIP STUDIO process closed, refuses otherwise, and takes about two minutes; point `CSP_MCP_CONFIG` at a configuration with `"backend": "hidden"` and give it a folder for its captures:

```powershell
& $Python -X utf8 .\tests\acceptance_hidden.py --evidence $env:TEMP\csp-hidden-acceptance
```

`--dry-run` only creates the desktop and takes and discards a settings snapshot. `--text-tool`, `--canvas`, and `--commit-tool`, each an `x,y` point in the pixels of the window capture, add a Text-tool step: a click on the Text tool's button, a click on the page, typed text, and a click on another tool's button to end the edit, then, after the saves, an undo that leaves an unsaved change, so that the close has to answer CSP's save-changes prompt. The points depend on the workspace layout; take them from a capture of the startup window (the run writes one into the evidence folder).

The optional interactive acceptance test restores and focuses CSP, opens its *Open* dialog, fills in the fixture path without submitting it, cancels that exact dialog, and compares captures:

```powershell
& $Python -X utf8 .\tests\acceptance_interactive.py
```

Run it only while CSP 1.11.10 is open with no document-saving prompt, and keep your hands off the mouse and keyboard for about 20 seconds: any input after its capture makes it stop, by design. It does not replace manual review.

## 4. Register with Codex

```powershell
& .\scripts\register-codex.ps1
```

Restart Codex, then call `csp_health` followed by `csp_capabilities`. To remove the registration:

```powershell
& .\scripts\unregister-codex.ps1
```

Registration and unregistration keep a timestamped rollback backup beside Codex's *config.toml*. That backup contains the complete previous Codex configuration and may include sensitive environment values. The scripts reject reparse points or unsafe write ACLs at that location; protect the directory and delete obsolete backups once the new registration works.

The registration keeps `writes` as the default approval mode. It auto-approves only the 10 atomic tools that cannot act without a server-issued single-use preflight token: move, click, drag, scroll, text, navigation key, registered command, Auto Action, command sequence, and native file dialog. `csp_preflight` itself still needs approval. Other stdio hosts need an equivalent approval policy.
