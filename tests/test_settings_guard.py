from __future__ import annotations

import copy
import os
import tempfile
import time
import unittest
from pathlib import Path

from csp_mcp.settings_guard import GuardRoot, SettingsGuard, PENDING_MARKER


class FakeRegistry:
    """An in-memory HKCU: {key: {name: (type, hex)}}."""

    def __init__(self, tree: dict[str, dict[str, tuple[int, str]]]) -> None:
        self.tree = copy.deepcopy(tree)

    def read_tree(self, key: str):
        found = {name: dict(values) for name, values in self.tree.items() if name == key or name.startswith(key + "\\")}
        return found or None

    def set_value(self, key: str, name: str, kind: int, data_hex: str) -> None:
        self.tree.setdefault(key, {})[name] = (kind, data_hex)

    def delete_value(self, key: str, name: str) -> None:
        del self.tree[key][name]

    def delete_key(self, key: str) -> None:
        for name in [item for item in self.tree if item == key or item.startswith(key + "\\")]:
            del self.tree[name]


KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\ComDlg32"


class SettingsGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        base = Path(self._temporary.name).resolve()
        self.documents = base / "Documents" / "CELSYS"
        self.roaming = base / "Roaming" / "CELSYS"
        self.snapshots = base / "state"
        (self.documents / "CLIPStudioPaintVer1_5_0" / "Shortcut").mkdir(parents=True)
        (self.documents / "CLIPStudioCommon" / "Material" / "54").mkdir(parents=True)
        (self.roaming / "promenade").mkdir(parents=True)
        self.khc = self.documents / "CLIPStudioPaintVer1_5_0" / "Shortcut" / "default.khc"
        self.khc.write_bytes(b"bindings v1")
        self.material = self.documents / "CLIPStudioCommon" / "Material" / "54" / "material_0.layer"
        self.material.write_bytes(b"large asset")
        self.boot = self.roaming / "promenade" / "bootcount"
        self.boot.write_bytes(b"7")
        self.registry = FakeRegistry(
            {
                KEY: {"Flag": (4, "01000000")},
                KEY + r"\OpenSavePidlMRU\png": {"MRUListEx": (3, "00000000ffffffff"), "0": (3, "aabb")},
            }
        )
        self.guard = SettingsGuard(
            [
                GuardRoot("0-CELSYS", self.documents, ("CLIPStudioCommon/Material",)),
                GuardRoot("1-CELSYS", self.roaming),
            ],
            self.snapshots,
            registry=self.registry,
            registry_keys=(KEY,),
        )

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def test_session_changes_are_reverted_byte_for_byte(self) -> None:
        before_registry = copy.deepcopy(self.registry.tree)
        snapshot = self.guard.snapshot()
        self.assertEqual(snapshot["copiedFiles"], 2)  # the material is reference-only
        self.assertEqual(len(self.guard.pending_snapshots()), 1)
        # What a CSP session does: rewrite, add a catalog entry, delete a cache file,
        # and record dialog paths in the MRU.
        time.sleep(0.01)
        self.khc.write_bytes(b"bindings v1, rewritten")
        catalog = self.documents / "CLIPStudioCommon" / "Document" / "76" / "22" / "catalog.xml"
        catalog.parent.mkdir(parents=True)
        catalog.write_text("<catalog/>", encoding="utf-8")
        self.boot.unlink()
        self.registry.set_value(KEY + r"\OpenSavePidlMRU\png", "1", 3, "ccdd")
        self.registry.set_value(KEY + r"\OpenSavePidlMRU\png", "MRUListEx", 3, "0100000000000000ffffffff")
        self.registry.set_value(KEY + r"\OpenSavePidlMRU\clip", "0", 3, "eeff")
        self.registry.delete_value(KEY, "Flag")

        difference = self.guard.compare()
        self.assertGreater(self.guard.difference_count(difference), 0)
        report = self.guard.restore()
        self.assertTrue(report["restored"], report)
        self.assertEqual(report["residualDifferenceCount"], 0)
        self.assertEqual(report["unrestorable"], [])
        self.assertEqual(self.khc.read_bytes(), b"bindings v1")
        self.assertEqual(self.boot.read_bytes(), b"7")
        self.assertFalse((self.documents / "CLIPStudioCommon" / "Document").exists())
        self.assertEqual(self.registry.tree, before_registry)
        # A clean restore deletes the snapshot: it holds the user's login database.
        self.assertEqual(self.guard.pending_snapshots(), [])
        self.assertFalse(any(self.snapshots.iterdir()))

    def test_reference_only_change_is_reported_and_the_snapshot_kept(self) -> None:
        self.guard.snapshot()
        time.sleep(0.01)
        self.material.write_bytes(b"large asset, edited")
        report = self.guard.restore()
        self.assertFalse(report["restored"])
        self.assertIn("0-CELSYS/CLIPStudioCommon/Material/54/material_0.layer", report["unrestorable"])
        self.assertEqual(len(self.guard.pending_snapshots()), 1)

    def test_added_reference_only_files_are_removed(self) -> None:
        self.guard.snapshot()
        added = self.material.parent / "material_1.layer"
        added.write_bytes(b"new")
        report = self.guard.restore()
        self.assertTrue(report["restored"], report)
        self.assertFalse(added.exists())
        self.assertEqual(self.material.read_bytes(), b"large asset")

    def test_pending_snapshot_blocks_a_new_one_until_adopted_and_restored(self) -> None:
        self.guard.snapshot()
        self.khc.write_bytes(b"changed")
        later = SettingsGuard(self.guard.roots, self.snapshots, registry=self.registry, registry_keys=(KEY,))
        with self.assertRaises(RuntimeError):
            later.snapshot()
        pending = later.pending_snapshots()
        self.assertEqual(len(pending), 1)
        self.assertTrue((pending[0] / PENDING_MARKER).is_file())
        later.adopt(pending[0])
        self.assertTrue(later.restore()["restored"])
        self.assertEqual(self.khc.read_bytes(), b"bindings v1")
        later.snapshot()
        later.discard()
        self.assertEqual(later.pending_snapshots(), [])

    def test_root_created_during_the_session_is_removed(self) -> None:
        missing = self.documents.parent.parent / "Roaming" / "CELSYS_EN"
        guard = SettingsGuard([GuardRoot("2-CELSYS_EN", missing)], self.snapshots / "other")
        guard.snapshot()
        (missing / "Boot").mkdir(parents=True)
        (missing / "Boot" / "info.stup").write_bytes(b"x")
        report = guard.restore()
        self.assertTrue(report["restored"], report)
        self.assertFalse(missing.exists())

    def test_read_only_file_is_restored(self) -> None:
        self.guard.snapshot()
        self.khc.write_bytes(b"other")
        os.chmod(self.khc, 0o444)
        try:
            self.assertTrue(self.guard.restore()["restored"])
            self.assertEqual(self.khc.read_bytes(), b"bindings v1")
        finally:
            os.chmod(self.khc, 0o666)


if __name__ == "__main__":
    unittest.main()
