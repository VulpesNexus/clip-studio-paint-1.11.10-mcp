"""Live acceptance run of the hidden-desktop backend against a real CSP 1.11.10.

Run it only with every CLIP STUDIO process closed; it refuses otherwise.  It
drives the controller exactly as an MCP client would (preflight, capture, token)
and needs no human approval, so use a configuration made for the test:

    set CSP_MCP_CONFIG=<a copy of config.local.json with "backend": "hidden">
    python -X utf8 tests/acceptance_hidden.py --evidence <folder outside the repository>

Steps: launch CSP on the hidden desktop, create a document through the New
dialog, select all and undo, save a .clip and a PNG into the exports root, close
CSP, and require the settings restore to report zero differences.  The two saved
files are deleted afterwards unless --keep-files is given.  ``--dry-run`` only
creates the desktop and takes and discards a settings snapshot.

With ``--text-tool``, ``--canvas``, and ``--commit-tool`` (points in the window
capture's pixels, which depend on the workspace layout: the Text tool's button,
a point on the page, and another tool's button), it also types text into a
Text-tool edit before the saves, undoes it after them so that the document has
unsaved changes, and then requires the close to answer CSP's save-changes prompt.
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from csp_mcp import hidden_backend  # noqa: E402
from csp_mcp.controller import CspController  # noqa: E402
from csp_mcp.errors import BridgeError  # noqa: E402

BUDGET_SECONDS = 300
TYPED_TEXT = "MCP \u30c6\u30ad\u30b9\u30c8 1.11"


def capture_point(value: str) -> tuple[int, int]:
    x, y = (int(part) for part in value.split(","))
    return x, y


class Run:
    def __init__(self, evidence: Path) -> None:
        self.controller = CspController()
        if not self.controller.settings.hidden:
            raise SystemExit("The active configuration does not select the hidden backend")
        self.evidence = evidence
        self.log: list[dict] = []
        self.started = time.monotonic()
        self.capture_size = (0, 0)

    def call(self, operation, *args):
        if time.monotonic() - self.started > BUDGET_SECONDS:
            raise RuntimeError("Acceptance budget exceeded")
        return self.controller.invoke_with_cancellation(operation, threading.Event(), *args)

    def note(self, step: str, **data) -> None:
        entry = {"step": step, "t": round(time.monotonic() - self.started, 1), **data}
        self.log.append(entry)
        print(json.dumps(entry, ensure_ascii=False, default=str), flush=True)

    def capture(self, name: str) -> dict:
        from PIL import Image

        public, png = self.call(self.controller.capture, 0, None, None)
        (self.evidence / f"{len(self.log):02d}-{name}.png").write_bytes(png)
        self.capture_size = Image.open(io.BytesIO(png)).size
        return public

    def input_step(self, name: str, identifier: str, parameters: dict, execute, attempts: int = 3):
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                preflight = self.call(self.controller.preflight, "input", identifier, json.dumps(parameters))
                token = preflight["result"]["confirmToken"]
                capture = self.capture(f"{name}-before")
                if not capture["authorizableForInput"]:
                    raise RuntimeError(f"capture not authorizable: {capture['inputAuthorizationBlockedBy']}")
                result = execute(capture["captureId"], token)
                self.note(name, attempt=attempt, verification=result.get("verification"))
                return result
            except (BridgeError, RuntimeError) as exc:
                last = exc
                self.note(f"{name}-retry", attempt=attempt, error=str(exc)[:300])
                time.sleep(1.0)
        raise RuntimeError(f"{name} failed: {last}")

    def command(self, command_id: str):
        return self.input_step(
            command_id, "csp_run_command", {"command_id": command_id},
            lambda capture_id, token: self.call(self.controller.run_command, command_id, capture_id, token, 0),
        )

    def click(self, name: str, point: tuple[int, int], attempts: int = 3):
        """A left click at a point of the window capture, through preflight and token."""
        width, height = self.capture_size
        x, y = round(point[0] / (width - 1), 4), round(point[1] / (height - 1), 4)
        parameters = {"x": x, "y": y, "region": "window", "button": "left", "count": 1}
        return self.input_step(
            name, "csp_click", parameters,
            lambda capture_id, token: self.call(self.controller.click, x, y, "window", "left", 1,
                                                capture_id, token, 0),
            attempts,
        )

    def type_text(self, name: str, text: str, attempts: int = 5):
        return self.input_step(
            name, "csp_type_text", {"text": text},
            lambda capture_id, token: self.call(self.controller.type_text, text, capture_id, token, 0),
            attempts,
        )

    def wait_for(self, predicate, timeout: float, what: str):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.5)
        raise RuntimeError(f"Timed out waiting for {what}")

    def own_windows(self) -> list[dict]:
        return self.controller.hidden_session.visible_windows()

    def standard_dialog(self) -> int:
        state = self.call(self.controller.get_state, 0, True)["result"]
        dialogs = [item for item in state["dialogs"] if item["className"] == "#32770" and item["visible"]]
        return int(dialogs[0]["hwnd"]) if len(dialogs) == 1 else 0

    def save_as(self, path: Path) -> dict:
        self.command("document.save_as_dialog")
        dialog = self.wait_for(self.standard_dialog, 15, "the Save As dialog")
        self.capture(f"save-as-{path.suffix[1:]}")
        parameters = {"path": str(path), "intent": "output_new", "submit": True}
        preflight = self.call(self.controller.preflight, "input", "csp_native_file_dialog", json.dumps(parameters),
                              "", "", 0, dialog)
        result = self.call(self.controller.native_file_dialog, str(path), "output_new", True, dialog,
                           preflight["result"]["confirmToken"], 0)
        self.note(f"save-{path.suffix[1:]}", result=result["result"])
        settled = self.call(self.controller.wait_for_file, str(path), 20000, 500)
        self.note(f"file-{path.suffix[1:]}", size=settled["result"]["size"], sha256=settled["result"]["sha256"])
        return settled["result"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--keep-files", action="store_true")
    parser.add_argument("--text-tool", type=capture_point, help="x,y of the Text tool's button in the capture")
    parser.add_argument("--canvas", type=capture_point, help="x,y of a point on the page in the capture")
    parser.add_argument("--commit-tool", type=capture_point, help="x,y of another tool's button in the capture")
    args = parser.parse_args()
    text_points = (args.text_tool, args.canvas, args.commit_tool)
    if any(text_points) and not all(text_points):
        parser.error("--text-tool, --canvas, and --commit-tool go together")
    args.evidence.mkdir(parents=True, exist_ok=True)

    foreign = hidden_backend.csp_processes(hidden_backend.list_processes())
    if foreign:
        print(json.dumps({"skipped": "a CLIP STUDIO process is running",
                          "processes": [item.name for item in foreign]}))
        return 3

    run = Run(args.evidence)
    session = run.controller.hidden_session
    if args.dry_run:
        snapshot = session.guard.snapshot()
        difference = session.guard.compare()
        count = session.guard.difference_count(difference)
        session.guard.discard()
        run.note("dry-run", snapshot=snapshot, differenceCount=count, desktop=session.desktop.name)
        run.controller.shutdown()
        return 0 if count == 0 else 1

    exports = run.controller.settings.root("exports").path
    stamp = time.strftime("%Y%m%d-%H%M%S")
    clip_path = exports / f"hidden-acceptance-{stamp}.clip"
    png_path = exports / f"hidden-acceptance-{stamp}.png"
    outcome: dict = {"ok": False}
    with_text = all(text_points)
    try:
        health = run.call(run.controller.health)["result"]
        run.note("health", backend=health["backend"], shortcutsSupported=health["shortcutProfile"]["supported"])
        launched = run.call(run.controller.launch, 15000)["result"]
        run.note("launched", processId=launched.get("processId"), snapshot=launched.get("settingsSnapshot"),
                 window=launched["windows"][0]["rect"] if launched.get("windows") else None)
        run.capture("startup")

        run.command("document.new_dialog")
        new_dialog = run.wait_for(
            lambda: [item for item in run.own_windows() if item["title"] == "New"], 15, "the New dialog")
        run.note("new-dialog", windows=new_dialog)
        run.input_step(
            "new-dialog-enter", "csp_navigation_key", {"key": "ENTER", "count": 1},
            lambda capture_id, token: run.call(run.controller.navigation_key, "ENTER", 1, capture_id, token, 0),
        )
        run.wait_for(lambda: not [item for item in run.own_windows() if item["title"] == "New"], 15,
                     "the New dialog to close")
        time.sleep(1.5)
        before = run.capture("document")

        # One approved sequence: a visible selection animates, so no capture taken
        # while it shows could authorize the next input.
        sequence = ["selection.all", "edit.undo"]
        result = run.input_step(
            "select-all-then-undo", "csp_run_command_sequence", {"command_ids": sequence},
            lambda capture_id, token: run.call(run.controller.run_command_sequence, sequence, capture_id, token, 0),
        )
        time.sleep(0.8)
        undone = run.capture("undone")
        run.note(
            "undo",
            completed=result["result"].get("completedCommands"),
            undoDifference=run.call(run.controller.compare_captures, before["captureId"], undone["captureId"])["result"],
        )

        if with_text:
            run.click("text-tool", args.text_tool)
            time.sleep(0.5)
            run.capture("text-tool-selected")
            run.click("text-start", args.canvas)
            time.sleep(1.0)
            # The text caret blinks, so a capture may not match the next one: retry.
            typed_result = run.type_text("type-text", TYPED_TEXT)
            time.sleep(1.0)
            run.capture("typed")
            run.note("typed", characters=typed_result["result"].get("charactersSent"))
            # Another tool ends the edit: CSP ignored WM_CLOSE while a Text-tool edit was open.
            run.click("text-commit", args.commit_tool, attempts=5)
            time.sleep(1.0)
            run.capture("text-committed")

        clip = run.save_as(clip_path)
        png = run.save_as(png_path)
        run.capture("after-saves")
        outcome.update(clip=clip, png=png)
        if with_text:
            # Unsaved changes, so that closing raises CSP's save-changes prompt.
            run.command("edit.undo")
            time.sleep(0.8)
            run.capture("unsaved-change")
    except Exception as exc:
        outcome["error"] = f"{type(exc).__name__}: {exc}"[:2000]
        run.note("error", error=outcome["error"])
    finally:
        close = run.call(run.controller.hidden_session_action, "close", False)["result"]
        if not close.get("closed"):
            run.note("close-prompt", reason=close.get("reason"), unrecognized=close.get("unrecognized"),
                     windows=close.get("visibleWindows"))
            close = run.call(run.controller.hidden_session_action, "close", True)["result"]
        # A launch that timed out has already closed CSP and restored the settings.
        restore = (close.get("restore") if close.get("wasRunning") else session.last_restore) or {}
        run.note("closed", exitCode=close.get("exitCode"), savePromptsAnswered=close.get("savePromptsAnswered"),
                 restored=restore.get("restored"), residual=restore.get("residualDifferenceCount"),
                 revertedFiles=restore.get("revertedFiles"),
                 registry={key: {name: len(items) for name, items in value.items()}
                           for key, value in (restore.get("registry") or {}).items()},
                 conflicts=restore.get("conflicts"), unrestorable=restore.get("unrestorable"))
        outcome["restore"] = restore
        outcome["close"] = {key: close.get(key) for key in ("closed", "exitCode", "savePromptsAnswered")}
        run.controller.shutdown()
        if not args.keep_files:
            for path in (clip_path, png_path):
                if path.is_file():
                    path.unlink()
    outcome["ok"] = bool("error" not in outcome and outcome["restore"].get("restored")
                         and outcome["restore"].get("residualDifferenceCount") == 0)
    if with_text:
        # The prompt must have been answered by the session, not ended by force.
        outcome["ok"] = bool(outcome["ok"] and outcome["close"].get("exitCode") == 0
                             and outcome["close"].get("savePromptsAnswered"))
    outcome["seconds"] = round(time.monotonic() - run.started, 1)
    (args.evidence / "acceptance.json").write_text(json.dumps({"outcome": outcome, "log": run.log}, indent=1,
                                                              ensure_ascii=False, default=str), encoding="utf-8")
    print(json.dumps({"ok": outcome["ok"], "seconds": outcome["seconds"]}))
    return 0 if outcome["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
