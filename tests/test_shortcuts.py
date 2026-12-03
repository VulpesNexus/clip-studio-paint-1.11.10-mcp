from __future__ import annotations

import copy
import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import _tracked_config  # noqa: F401  (before csp_mcp: pins the tracked config)
from csp_mcp import config as config_module
from csp_mcp import shortcuts
from csp_mcp.config import PinnedFile, load_commands, load_settings
from csp_mcp.controller import CspController
from csp_mcp.errors import BridgeError


# CSP 1.11.10's defaults for the registered commands, plus neighbours that share keys
# with different modifiers, as read from a real default.khc.
DEFAULT_ROWS = [
    ("advancedcommand", "filenew", "N", 4),
    ("advancedcommand", "layernew", "N", 6),
    ("advancedcommand", "fileopen", "O", 4),
    ("basiccommand", "undo", "Z", 4),
    ("basiccommand", "undo", "Z", 5),
    ("basiccommand", "redo", "Z", 6),
    ("basiccommand", "redo", "Y", 4),
    ("basiccommand", "selectall", "A", 4),
    ("advancedcommand", "selectdeselect", "D", 4),
    ("advancedcommand", "selectreselect", "D", 6),
    ("advancedcommand", "filesave", "S", 4),
    ("advancedcommand", "filesaveas", "S", 6),
    ("advancedcommand", "filesaveas", "S", 3),
    ("advancedcommand", "fileclose", "W", 4),
    ("basiccommand", "clear", "DELETE", 0),
    ("advancedcommand", "filesaveasproj", "NULL", 0),
]


def khc_bytes(rows: list[tuple[str, str, str, int]], *, padding: int = 0) -> bytes:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE shortcutmenu(_PW_ID INTEGER PRIMARY KEY AUTOINCREMENT, menucommandtype TEXT DEFAULT NULL, "
        "menucommand TEXT DEFAULT NULL, shortcut TEXT DEFAULT NULL, modifier INTEGER DEFAULT NULL)"
    )
    connection.executemany(
        "INSERT INTO shortcutmenu(menucommandtype, menucommand, shortcut, modifier) VALUES (?, ?, ?, ?)", rows
    )
    if padding:
        # Same bindings, different bytes: what CSP writes on every close.
        connection.execute("CREATE TABLE padding(x)")
        connection.execute("INSERT INTO padding VALUES (?)", ("x" * padding,))
    connection.commit()
    data = connection.serialize()
    connection.close()
    return bytes(data)


class ShortcutBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        tracked = config_module.CONFIG_DIR / config_module.TRACKED_CONFIG_NAME
        with patch.dict(os.environ, {config_module.CONFIG_ENV: str(tracked)}, clear=False):
            self.commands = load_commands()

    def checks(self, result: dict) -> dict[str, str]:
        return {item["id"]: item["status"] for item in result["checks"]}

    def test_modifier_bits_follow_the_khc_encoding(self) -> None:
        self.assertEqual(shortcuts.key_signature(["CTRL", "SHIFT", "S"]), (("S",), 6))
        self.assertEqual(shortcuts.key_signature(["CTRL", "ALT", "F9"]), (("F9",), 5))
        self.assertEqual(shortcuts.key_signature(["ESCAPE"]), (("ESCAPE", "ESC"), 0))
        with self.assertRaises(BridgeError):
            shortcuts.key_signature(["CTRL", "SHIFT"])

    def test_default_bindings_pass_and_unbound_rows_are_ignored(self) -> None:
        result = shortcuts.verify_bindings(khc_bytes(DEFAULT_ROWS), self.commands, {})
        self.assertTrue(result["supported"])
        self.assertEqual(set(self.checks(result).values()), {"ok"})
        self.assertEqual(result["bindingCount"], len(DEFAULT_ROWS) - 1)
        self.assertEqual(len(result["sha256"]), 64)

    def test_rewritten_bytes_with_the_same_bindings_still_pass(self) -> None:
        first = khc_bytes(DEFAULT_ROWS)
        second = khc_bytes(DEFAULT_ROWS, padding=4096)
        self.assertNotEqual(first, second)
        one = shortcuts.verify_bindings(first, self.commands, {})
        two = shortcuts.verify_bindings(second, self.commands, {})
        self.assertTrue(one["supported"] and two["supported"])
        self.assertNotEqual(one["sha256"], two["sha256"])

    def test_rebound_key_fails_closed(self) -> None:
        rows = [row for row in DEFAULT_ROWS if row[1] != "filenew"] + [("advancedcommand", "layernew", "N", 4)]
        result = shortcuts.verify_bindings(khc_bytes(rows), self.commands, {})
        self.assertFalse(result["supported"])
        self.assertEqual(self.checks(result)["document.new_dialog"], "rebound")

    def test_removed_binding_fails_closed(self) -> None:
        rows = [row for row in DEFAULT_ROWS if row[1] != "fileclose"]
        result = shortcuts.verify_bindings(khc_bytes(rows), self.commands, {})
        self.assertFalse(result["supported"])
        self.assertEqual(self.checks(result)["document.close"], "unbound")

    def test_second_command_on_the_same_keys_is_a_conflict(self) -> None:
        rows = DEFAULT_ROWS + [("advancedcommand", "filterinvert", "Z", 4)]
        result = shortcuts.verify_bindings(khc_bytes(rows), self.commands, {})
        self.assertFalse(result["supported"])
        self.assertEqual(self.checks(result)["edit.undo"], "conflict")

    def test_escape_must_stay_unbound(self) -> None:
        rows = DEFAULT_ROWS + [("advancedcommand", "applicationquit", "ESC", 0)]
        result = shortcuts.verify_bindings(khc_bytes(rows), self.commands, {})
        self.assertFalse(result["supported"])
        self.assertEqual(self.checks(result)["ui.cancel"], "conflict")

    def test_auto_action_keys_must_not_reach_a_menu_command(self) -> None:
        actions = {
            "free": {"enabled": True, "keys": ["CTRL", "ALT", "F9"]},
            "taken": {"enabled": True, "keys": ["CTRL", "ALT", "F10"]},
            "disabled": {"enabled": False, "keys": ["CTRL", "ALT", "F11"]},
        }
        rows = DEFAULT_ROWS + [
            ("advancedcommand", "viewreset", "F10", 5),
            ("advancedcommand", "viewreset", "F11", 5),
        ]
        result = shortcuts.verify_bindings(khc_bytes(rows), self.commands, actions)
        checks = self.checks(result)
        self.assertEqual(checks["free"], "ok")
        self.assertEqual(checks["taken"], "conflict")
        self.assertEqual(checks["disabled"], "conflict")
        self.assertFalse(result["supported"])
        del actions["taken"]
        self.assertTrue(shortcuts.verify_bindings(khc_bytes(rows), self.commands, actions)["supported"])

    def test_disabled_command_does_not_gate_support(self) -> None:
        commands = copy.deepcopy(self.commands)
        commands["document.close"]["enabled"] = False
        rows = [row for row in DEFAULT_ROWS if row[1] != "fileclose"]
        result = shortcuts.verify_bindings(khc_bytes(rows), commands, {})
        self.assertTrue(result["supported"])
        self.assertEqual(self.checks(result)["document.close"], "unbound")

    def test_unreadable_database_raises(self) -> None:
        with self.assertRaises(BridgeError):
            shortcuts.parse_bindings(b"not an sqlite database" * 50)
        with self.assertRaises(BridgeError):
            shortcuts.parse_bindings(khc_bytes(DEFAULT_ROWS)[:200])

    def test_controller_pins_bindings_and_reports_the_hash_as_information(self) -> None:
        controller = CspController()
        with tempfile.TemporaryDirectory() as temporary:
            khc = Path(temporary) / "default.khc"
            khc.write_bytes(khc_bytes(DEFAULT_ROWS))
            pinned_hash = "A" * 64
            controller.settings = replace(
                controller.settings,
                shortcut_profile_files=(PinnedFile(khc, pinned_hash, "bindings"),),
            )
            status = controller._shortcut_profile_status()
            self.assertTrue(status["supported"])
            entry = status["files"][0]
            self.assertEqual(entry["pin"], "bindings")
            self.assertFalse(entry["sha256Matches"])
            self.assertTrue(entry["matches"])
            self.assertTrue(entry["bindings"]["supported"])
            controller._assert_shortcut_profile()

            khc.write_bytes(khc_bytes([row for row in DEFAULT_ROWS if row[1] != "undo"]))
            status = controller._shortcut_profile_status()
            self.assertFalse(status["supported"])
            with self.assertRaises(BridgeError) as raised:
                controller._assert_shortcut_profile()
            self.assertEqual(raised.exception.code, "E_SHORTCUT_PROFILE_MISMATCH")

            khc.write_bytes(b"garbage")
            status = controller._shortcut_profile_status()
            self.assertFalse(status["supported"])
            self.assertEqual(status["files"][0]["error"], "E_SHORTCUT_PROFILE_MISMATCH")

    def test_sha256_pin_keeps_its_previous_meaning(self) -> None:
        controller = CspController()
        with tempfile.TemporaryDirectory() as temporary:
            khc = Path(temporary) / "default.khc"
            data = khc_bytes(DEFAULT_ROWS)
            khc.write_bytes(data)
            import hashlib

            digest = hashlib.sha256(data).hexdigest().upper()
            controller.settings = replace(controller.settings, shortcut_profile_files=(PinnedFile(khc, digest),))
            self.assertTrue(controller._shortcut_profile_status()["supported"])
            khc.write_bytes(khc_bytes(DEFAULT_ROWS, padding=10))
            self.assertFalse(controller._shortcut_profile_status()["supported"])


class ShortcutPinConfigTests(unittest.TestCase):
    def load(self, mutate) -> object:
        baseline = config_module._read_json(config_module.CONFIG_DIR / "config.json")
        data = copy.deepcopy(baseline)
        mutate(data)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with patch.dict(os.environ, {config_module.CONFIG_ENV: str(path)}, clear=False):
                return load_settings()

    def test_pin_defaults_to_sha256_for_schema_one_configs(self) -> None:
        def strip(data: dict) -> None:
            for item in data["shortcut_profile_files"]:
                item.pop("pin", None)

        settings = self.load(strip)
        self.assertEqual([item.pin for item in settings.shortcut_profile_files], ["sha256", "sha256"])

    def test_tracked_template_pins_the_khc_bindings(self) -> None:
        settings = self.load(lambda data: None)
        pins = {item.path.name: item.pin for item in settings.shortcut_profile_files}
        self.assertEqual(pins, {"default.khc": "bindings", "DefaultToolModifyKey.tomd": "sha256"})

    def test_bindings_pin_needs_a_khc_and_unknown_values_fail(self) -> None:
        def on_tomd(data: dict) -> None:
            data["shortcut_profile_files"][1]["pin"] = "bindings"

        def unknown(data: dict) -> None:
            data["shortcut_profile_files"][0]["pin"] = "loose"

        def extra_field(data: dict) -> None:
            data["shortcut_profile_files"][0]["note"] = "x"

        for mutate in (on_tomd, unknown, extra_field):
            with self.subTest(mutate=mutate.__name__), self.assertRaises(RuntimeError):
                self.load(mutate)


if __name__ == "__main__":
    unittest.main()
