"""Read CSP's shortcut database and check the bindings the MCP relies on.

CSP 1.11.10 keeps its menu shortcuts in *default.khc*, an SQLite database whose
``shortcutmenu`` table has one row per binding: ``menucommandtype`` and
``menucommand`` name the command, ``shortcut`` holds the key name (the text
``'NULL'`` when unbound), and ``modifier`` is a bit set with Ctrl = 4, Shift = 2,
and Alt = 1.  CSP rewrites the file every time it closes, with the same bindings
but new bytes, so a byte hash breaks on every session while the bindings hold.
This module pins the bindings instead: each registered key combination must be
bound to exactly the expected command, and to nothing else.
"""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from .errors import BridgeError


MAX_KHC_BYTES = 32 * 1024 * 1024
MODIFIER_BITS = {"CTRL": 4, "SHIFT": 2, "ALT": 1}
_KEY_ALIASES = {
    "ESCAPE": ("ESCAPE", "ESC"),
    "ENTER": ("ENTER", "RETURN"),
    "BACKSPACE": ("BACKSPACE", "BACK"),
    "DELETE": ("DELETE", "DEL"),
    "PAGEUP": ("PAGEUP", "PRIOR"),
    "PAGEDOWN": ("PAGEDOWN", "NEXT"),
}

# The CSP command each production command id must reach, read from CSP 1.11.10's
# default bindings.  None means the key must stay unbound in the menu table:
# Escape is handled by CSP's dialogs and tools, never by a menu shortcut.
EXPECTED_COMMAND_BINDINGS: dict[str, tuple[str, str] | None] = {
    "ui.cancel": None,
    "document.new_dialog": ("advancedcommand", "filenew"),
    "document.open_dialog": ("advancedcommand", "fileopen"),
    "edit.undo": ("basiccommand", "undo"),
    "edit.redo": ("basiccommand", "redo"),
    "selection.all": ("basiccommand", "selectall"),
    "selection.deselect": ("advancedcommand", "selectdeselect"),
    "document.save_as_dialog": ("advancedcommand", "filesaveas"),
    "document.close": ("advancedcommand", "fileclose"),
}


@dataclass(frozen=True)
class Binding:
    command_type: str
    command: str
    key: str
    modifier: int

    def public(self) -> dict[str, Any]:
        return {"type": self.command_type, "command": self.command, "key": self.key, "modifier": self.modifier}


def key_signature(keys: Iterable[str]) -> tuple[tuple[str, ...], int]:
    """The khc key names and modifier bits of one MCP key combination."""
    names = [str(key).upper() for key in keys]
    modifier = 0
    others: list[str] = []
    for name in names:
        if name in MODIFIER_BITS:
            modifier |= MODIFIER_BITS[name]
        else:
            others.append(name)
    if len(others) != 1:
        raise BridgeError(
            "E_COMMAND_NOT_ALLOWLISTED",
            "A shortcut must contain exactly one non-modifier key",
            stage="validation",
        )
    return _KEY_ALIASES.get(others[0], (others[0],)), modifier


def read_khc_bytes(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(MAX_KHC_BYTES + 1)
    if len(data) > MAX_KHC_BYTES:
        raise BridgeError("E_POLICY_DENIED", "Shortcut database exceeds the size limit", stage="validation")
    return data


def parse_bindings(data: bytes) -> list[Binding]:
    """Every bound row of the shortcutmenu table, read from an in-memory copy.

    The bytes are deserialized into a private in-memory database, so CSP's file is
    never opened by SQLite and no journal or lock file is created beside it.
    """
    connection = sqlite3.connect(":memory:")
    try:
        try:
            connection.deserialize(data)
            rows = connection.execute(
                "SELECT menucommandtype, menucommand, shortcut, modifier FROM shortcutmenu"
            ).fetchall()
        except (sqlite3.DatabaseError, ValueError, OverflowError) as exc:
            raise BridgeError(
                "E_SHORTCUT_PROFILE_MISMATCH",
                "The shortcut file is not a readable CSP shortcut database",
                details={"reason": type(exc).__name__},
            ) from exc
    finally:
        connection.close()
    bindings: list[Binding] = []
    for command_type, command, shortcut, modifier in rows:
        if shortcut is None or str(shortcut).upper() == "NULL" or str(shortcut) == "":
            continue
        if type(modifier) is not int:
            raise BridgeError(
                "E_SHORTCUT_PROFILE_MISMATCH",
                "The shortcut database holds a malformed modifier",
            )
        bindings.append(Binding(str(command_type or ""), str(command or ""), str(shortcut).upper(), int(modifier)))
    return bindings


def _rows_for(bindings: list[Binding], keys: Iterable[str]) -> tuple[list[Binding], tuple[str, ...], int]:
    names, modifier = key_signature(keys)
    return [item for item in bindings if item.key in names and item.modifier == modifier], names, modifier


def verify_bindings(
    data: bytes,
    commands: Mapping[str, Mapping[str, Any]],
    auto_actions: Mapping[str, Mapping[str, Any]],
    expected: Mapping[str, tuple[str, str] | None] = EXPECTED_COMMAND_BINDINGS,
) -> dict[str, Any]:
    """Check every enabled registered command and Auto Action against the bindings.

    A command's keys must reach exactly its expected CSP command, and no second
    command may share them.  An Auto Action's keys must reach no menu command at
    all: where CSP stores the Auto Action's own binding is not read, so the check
    proves only that no menu command competes for the same keys.
    """
    bindings = parse_bindings(data)
    results: list[dict[str, Any]] = []
    supported = True
    for command_id, command in commands.items():
        enabled = command.get("enabled", False) is True
        if command_id not in expected:
            status, rows = "unknownCommand", []
        else:
            rows, _names, _modifier = _rows_for(bindings, command.get("keys", []))
            target = expected[command_id]
            if target is None:
                status = "ok" if not rows else "conflict"
            elif not rows:
                status = "unbound"
            elif len(rows) == 1 and (rows[0].command_type, rows[0].command) == target:
                status = "ok"
            elif any((row.command_type, row.command) == target for row in rows):
                status = "conflict"
            else:
                status = "rebound"
        if enabled and status != "ok":
            supported = False
        results.append(
            {
                "kind": "command",
                "id": command_id,
                "enabled": enabled,
                "status": status,
                "expected": None if expected.get(command_id) is None else
                {"type": expected[command_id][0], "command": expected[command_id][1]},  # type: ignore[index]
                "bound": [row.public() for row in rows],
            }
        )
    for action_id, action in auto_actions.items():
        enabled = action.get("enabled", False) is True
        rows, _names, _modifier = _rows_for(bindings, action.get("keys", []))
        status = "ok" if not rows else "conflict"
        if enabled and status != "ok":
            supported = False
        results.append(
            {
                "kind": "auto_action",
                "id": action_id,
                "enabled": enabled,
                "status": status,
                "expected": None,
                "bound": [row.public() for row in rows],
            }
        )
    return {
        "supported": supported,
        "bindingCount": len(bindings),
        "checks": results,
        "sha256": hashlib.sha256(data).hexdigest().upper(),
    }
