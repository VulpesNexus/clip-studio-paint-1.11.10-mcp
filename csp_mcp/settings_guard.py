"""Snapshot CSP's settings before a hidden-desktop session and put them back after.

CSP writes dozens of files when it runs and closes (preferences, palettes,
workspace state, the shortcut database, a document-catalog entry per new
document), and Windows records every path typed into a file dialog in the
per-user *ComDlg32* registry key.  A hidden session must leave none of that
behind, so the guard

* copies every settings file before CSP starts, except under *reference-only*
  folders (large asset libraries), which are recorded by size and modification
  time only;
* records the registry values under a fixed set of HKCU keys;
* after CSP has closed, puts back every changed or removed file and value,
  removes what CSP added (files are first moved into the snapshot's quarantine),
  and compares again: the restore succeeds only when nothing differs.

A changed or removed file in a reference-only folder cannot be put back; it is
reported as unrestorable and the snapshot is kept for inspection.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Protocol


MANIFEST_NAME = "manifest.json"
END_STATE_NAME = "end-state.json"
MARKERS_NAME = "markers.json"
PENDING_MARKER = "PENDING"
_SNAPSHOT_NAME = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")
# Names that tie an entry of a shared key to the session in any case.
SESSION_MARKERS = ("CLIPStudioPaint.exe",)
# HKCU keys whose values a hidden session restores.  Fixed in code: the
# configuration cannot widen what the guard writes to the registry.
COMDLG32_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\ComDlg32"
GUARDED_REGISTRY_KEYS = (COMDLG32_KEY, r"Software\CELSYS")
# Keys every program writes to: only entries that mention the session are reverted.
SHARED_REGISTRY_KEYS = frozenset({COMDLG32_KEY})


@dataclass(frozen=True)
class GuardRoot:
    label: str
    path: Path
    reference_only: tuple[str, ...] = ()

    def is_reference(self, relative: str) -> bool:
        for prefix in self.reference_only:
            if prefix == "." or relative == prefix or relative.startswith(prefix + "/"):
                return True
        return False


class RegistryStore(Protocol):
    """The registry operations the guard needs, so tests can supply a fake."""

    def read_tree(self, key: str) -> dict[str, dict[str, tuple[int, str]]] | None: ...

    def set_value(self, key: str, name: str, kind: int, data_hex: str) -> None: ...

    def delete_value(self, key: str, name: str) -> None: ...

    def delete_key(self, key: str) -> None: ...

    def create_key(self, key: str) -> None: ...


class WindowsRegistry:
    """HKEY_CURRENT_USER through winreg; values are stored as (type, hex bytes)."""

    def __init__(self) -> None:
        import winreg

        self._winreg = winreg

    def read_tree(self, key: str) -> dict[str, dict[str, tuple[int, str]]] | None:
        winreg = self._winreg
        tree: dict[str, dict[str, tuple[int, str]]] = {}

        def walk(path: str) -> None:
            try:
                handle = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ)
            except FileNotFoundError:
                return
            with handle:
                info = winreg.QueryInfoKey(handle)
                values: dict[str, tuple[int, str]] = {}
                for index in range(info[1]):
                    name, _value, kind = winreg.EnumValue(handle, index)
                    values[name] = (kind, _raw_value_hex(handle, name))
                tree[path] = values
                children = [winreg.EnumKey(handle, index) for index in range(info[0])]
            for child in children:
                walk(path + "\\" + child)

        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_READ))
        except FileNotFoundError:
            return None
        walk(key)
        return tree

    def set_value(self, key: str, name: str, kind: int, data_hex: str) -> None:
        import ctypes
        from ctypes import wintypes

        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi.RegSetValueExW.argtypes = [wintypes.HKEY, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                          ctypes.c_void_p, wintypes.DWORD]
        data = bytes.fromhex(data_hex)
        with self._winreg.CreateKeyEx(self._winreg.HKEY_CURRENT_USER, key, 0, self._winreg.KEY_SET_VALUE) as handle:
            buffer = ctypes.create_string_buffer(data, len(data)) if data else None
            status = advapi.RegSetValueExW(wintypes.HKEY(handle.handle), name, 0, kind, buffer, len(data))
            if status != 0:
                raise OSError(status, f"RegSetValueExW failed for a value under {key}")

    def delete_value(self, key: str, name: str) -> None:
        with self._winreg.OpenKey(self._winreg.HKEY_CURRENT_USER, key, 0, self._winreg.KEY_SET_VALUE) as handle:
            self._winreg.DeleteValue(handle, name)

    def create_key(self, key: str) -> None:
        self._winreg.CloseKey(self._winreg.CreateKeyEx(self._winreg.HKEY_CURRENT_USER, key, 0, self._winreg.KEY_READ))

    def delete_key(self, key: str) -> None:
        winreg = self._winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_READ) as handle:
            children = [winreg.EnumKey(handle, index) for index in range(winreg.QueryInfoKey(handle)[0])]
        for child in children:
            self.delete_key(key + "\\" + child)
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


def _raw_value_hex(handle: Any, name: str) -> str:
    """The exact bytes of one value, whatever its type (winreg converts some types)."""
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.RegQueryValueExW.argtypes = [wintypes.HKEY, wintypes.LPCWSTR, ctypes.c_void_p,
                                        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
                                        ctypes.POINTER(wintypes.DWORD)]
    size = wintypes.DWORD(0)
    kind = wintypes.DWORD(0)
    status = advapi.RegQueryValueExW(wintypes.HKEY(handle.handle), name, None, ctypes.byref(kind), None, ctypes.byref(size))
    if status != 0:
        raise OSError(status, "RegQueryValueExW size query failed")
    buffer = ctypes.create_string_buffer(max(1, size.value))
    status = advapi.RegQueryValueExW(wintypes.HKEY(handle.handle), name, None, ctypes.byref(kind), buffer, ctypes.byref(size))
    if status != 0:
        raise OSError(status, "RegQueryValueExW failed")
    return buffer.raw[: size.value].hex()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_reparse(path: Path) -> bool:
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)) or path.is_symlink()


def _scan(root: Path) -> tuple[dict[str, dict[str, int]], set[str]]:
    """Every regular file (size, mtime) and folder under root, without following links."""
    files: dict[str, dict[str, int]] = {}
    folders: set[str] = set()
    if not root.is_dir():
        return files, folders
    for current, directories, names in os.walk(root, followlinks=False):
        base = Path(current)
        kept = []
        for name in directories:
            candidate = base / name
            if _is_reparse(candidate):
                files[candidate.relative_to(root).as_posix()] = {"size": -1, "mtime": -1}
                continue
            kept.append(name)
            folders.add(candidate.relative_to(root).as_posix())
        directories[:] = kept
        for name in names:
            candidate = base / name
            relative = candidate.relative_to(root).as_posix()
            try:
                info = candidate.lstat()
            except OSError:
                files[relative] = {"size": -1, "mtime": -1}
                continue
            files[relative] = {"size": int(info.st_size), "mtime": int(info.st_mtime_ns)}
    return files, folders


class SettingsGuard:
    """Snapshot, then a three-way restore: snapshot, session end, and now.

    When the hidden CSP exits, :meth:`record_end_state` notes what every differing
    entry looked like at that moment.  The restore reverts an entry only while it
    is still in that state; anything changed since (by a CSP the user started, or
    another program) is reported as a conflict and left alone.
    """

    def __init__(
        self,
        roots: Iterable[GuardRoot],
        snapshot_parent: Path,
        *,
        registry: RegistryStore | None = None,
        registry_keys: Iterable[str] = GUARDED_REGISTRY_KEYS,
    ) -> None:
        self.roots = tuple(roots)
        labels = [root.label for root in self.roots]
        if len(set(labels)) != len(labels):
            raise ValueError("Settings guard root labels must be unique")
        self.snapshot_parent = snapshot_parent
        self.registry = registry
        self.registry_keys = tuple(registry_keys) if registry is not None else ()
        self.snapshot_dir: Path | None = None

    # ----- pending snapshots -----
    def pending_snapshots(self) -> list[Path]:
        if not self.snapshot_parent.is_dir():
            return []
        return sorted(
            item for item in self.snapshot_parent.iterdir()
            if item.is_dir() and _SNAPSHOT_NAME.fullmatch(item.name)
            and (item / PENDING_MARKER).is_file() and (item / MANIFEST_NAME).is_file()
        )

    def adopt(self, snapshot_dir: Path) -> None:
        if snapshot_dir not in self.pending_snapshots():
            raise ValueError("Not a pending snapshot of this guard")
        self.snapshot_dir = snapshot_dir

    # ----- snapshot -----
    def snapshot(self) -> dict[str, Any]:
        if self.pending_snapshots():
            raise RuntimeError("An earlier hidden-desktop snapshot was never restored")
        started = time.monotonic()
        self.snapshot_parent.mkdir(parents=True, exist_ok=True)
        target = self.snapshot_parent / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8])
        target.mkdir()
        try:
            summary = self._write_snapshot(target)
        except BaseException:
            # CSP has not started yet, so nothing needs restoring: drop the partial copy.
            shutil.rmtree(target, onerror=_force_remove)
            raise
        # The marker is written last: a folder without it is never taken for a snapshot.
        (target / PENDING_MARKER).write_text("restore pending\n", encoding="utf-8")
        self.snapshot_dir = target
        summary["seconds"] = round(time.monotonic() - started, 2)
        return summary

    def _write_snapshot(self, target: Path) -> dict[str, Any]:
        manifest: dict[str, Any] = {"version": 2, "roots": {}, "registry": {}}
        copied_bytes = 0
        copied_files = 0
        for root in self.roots:
            if _is_reparse(root.path):
                raise RuntimeError(f"Settings root {root.label} is a link or junction")
            files, folders = _scan(root.path)
            entry: dict[str, Any] = {
                "source": str(root.path),
                "existed": root.path.is_dir(),
                "referenceOnly": list(root.reference_only),
                "folders": sorted(folders),
                "files": {},
            }
            for relative, info in files.items():
                record: dict[str, Any] = dict(info)
                if info["size"] >= 0 and not root.is_reference(relative):
                    source = root.path / relative
                    destination = target / "files" / root.label / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
                    record["sha256"] = _sha256(destination)
                    if _sha256(source) != record["sha256"]:
                        raise RuntimeError(f"Settings file changed while it was copied: {root.label}/{relative}")
                    copied_bytes += info["size"]
                    copied_files += 1
                entry["files"][relative] = record
            manifest["roots"][root.label] = entry
        if self.registry is not None:
            for key in self.registry_keys:
                manifest["registry"][key] = self.registry.read_tree(key)
        (target / MANIFEST_NAME).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        return {
            "snapshotId": target.name,
            "copiedFiles": copied_files,
            "copiedBytes": copied_bytes,
            "recordedFiles": sum(len(item["files"]) for item in manifest["roots"].values()),
            "registryKeys": len(manifest["registry"]),
        }

    def _manifest(self) -> dict[str, Any]:
        if self.snapshot_dir is None:
            raise RuntimeError("No snapshot was taken")
        manifest = json.loads((self.snapshot_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
        # A restore against different folders would treat every file there as added.
        configured = {root.label: os.path.normcase(os.path.abspath(str(root.path))) for root in self.roots}
        recorded = {label: os.path.normcase(os.path.abspath(entry["source"])) for label, entry in manifest["roots"].items()}
        if configured != recorded or set(manifest["registry"]) != set(self.registry_keys):
            raise RuntimeError("The settings roots changed since this snapshot was taken; restore it by hand")
        return manifest

    # ----- session markers (names that tie shared registry entries to the session) -----
    def add_markers(self, names: Iterable[str]) -> None:
        if self.snapshot_dir is None:
            return
        path = self.snapshot_dir / MARKERS_NAME
        current = set(json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else set()
        current.update(name for name in names if name)
        path.write_text(json.dumps(sorted(current)), encoding="utf-8")

    def markers(self) -> list[str]:
        if self.snapshot_dir is None:
            return []
        path = self.snapshot_dir / MARKERS_NAME
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []

    # ----- compare -----
    def compare(self) -> dict[str, Any]:
        manifest = self._manifest()
        result: dict[str, Any] = {"files": {}, "registry": {}}
        for root in self.roots:
            entry = manifest["roots"][root.label]
            before: dict[str, dict[str, Any]] = entry["files"]
            now, folders = _scan(root.path)
            added = sorted(set(now) - set(before))
            removed = sorted(set(before) - set(now))
            changed: list[str] = []
            for relative in sorted(set(now) & set(before)):
                old, new = before[relative], now[relative]
                if "sha256" in old:
                    # Copied files are compared byte for byte, whatever their time stamp says.
                    if new["size"] != old["size"] or new["size"] < 0:
                        changed.append(relative)
                    else:
                        try:
                            if _sha256(root.path / relative) != old["sha256"]:
                                changed.append(relative)
                        except OSError:
                            changed.append(relative)
                elif (new["size"], new["mtime"]) != (old["size"], old["mtime"]):
                    changed.append(relative)
            result["files"][root.label] = {
                "added": added,
                "removed": removed,
                "changed": changed,
                "addedFolders": sorted(set(folders) - set(entry["folders"])),
                "removedFolders": sorted(set(entry["folders"]) - set(folders)),
            }
        if self.registry is not None:
            for key in self.registry_keys:
                result["registry"][key] = _registry_difference(manifest["registry"].get(key), self.registry.read_tree(key))
        return result

    @staticmethod
    def difference_count(difference: dict[str, Any]) -> int:
        count = 0
        for item in difference["files"].values():
            count += sum(len(item[key]) for key in ("added", "removed", "changed", "addedFolders", "removedFolders"))
        for item in difference["registry"].values():
            count += sum(len(item[key]) for key in item)
        return count

    # ----- end state -----
    def _fingerprint(self, root: GuardRoot, relative: str) -> Any:
        path = root.path / relative
        try:
            info = path.lstat()
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return ["other"]
        if root.is_reference(relative):
            return ["stat", int(info.st_size), int(info.st_mtime_ns)]
        try:
            return ["sha256", _sha256(path)]
        except OSError:
            return ["unreadable"]

    def _registry_now(self) -> dict[str, dict[str, dict[str, tuple[int, str]]]]:
        if self.registry is None:
            return {}
        return {key: self.registry.read_tree(key) or {} for key in self.registry_keys}

    def record_end_state(self) -> None:
        """Note what every differing entry looks like now, at the end of the session."""
        if self.snapshot_dir is None or (self.snapshot_dir / END_STATE_NAME).is_file():
            return
        difference = self.compare()
        files: dict[str, dict[str, Any]] = {}
        for root in self.roots:
            item = difference["files"][root.label]
            files[root.label] = {
                relative: self._fingerprint(root, relative)
                for relative in item["added"] + item["changed"] + item["removed"]
            }
        registry: dict[str, Any] = {}
        now = self._registry_now()
        for key, item in difference["registry"].items():
            live = now.get(key, {})
            values = {}
            for subkey, name in item["addedValues"] + item["changedValues"] + item["removedValues"]:
                value = live.get(subkey, {}).get(name)
                values[f"{subkey}\n{name}"] = list(value) if value is not None else None
            registry[key] = {"values": values, "addedKeys": item["addedKeys"], "removedKeys": item["removedKeys"]}
        (self.snapshot_dir / END_STATE_NAME).write_text(
            json.dumps({"files": files, "registry": registry}, indent=1), encoding="utf-8"
        )

    def _end_state(self) -> dict[str, Any]:
        self.record_end_state()
        return json.loads((self.snapshot_dir / END_STATE_NAME).read_text(encoding="utf-8"))

    # ----- restore -----
    def restore(self) -> dict[str, Any]:
        if self.snapshot_dir is None:
            raise RuntimeError("No snapshot was taken")
        manifest = self._manifest()
        end = self._end_state()
        markers = [marker.casefold() for marker in self.markers() + list(SESSION_MARKERS) if marker]
        conflicts: list[str] = []
        unrestorable: list[str] = []
        reverted_files: dict[str, list[str]] = {}
        quarantine = self.snapshot_dir / "added"
        for root in self.roots:
            entry = manifest["roots"][root.label]
            ours = end["files"].get(root.label, {})
            done: list[str] = []
            for relative, end_print in sorted(ours.items()):
                name = f"{root.label}/{relative}"
                if self._fingerprint(root, relative) != end_print:
                    conflicts.append(name)
                    continue
                record = entry["files"].get(relative)
                live = root.path / relative
                if record is None:
                    # Added during the session: keep it in the quarantine, then remove it.
                    if _is_reparse(live) or live.is_dir():
                        unrestorable.append(name)
                        continue
                    kept = quarantine / root.label / relative
                    kept.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(live), str(kept))
                elif "sha256" not in record:
                    unrestorable.append(name)
                    continue
                else:
                    if _is_reparse(live) or (live.exists() and not live.is_file()):
                        unrestorable.append(name)
                        continue
                    live.parent.mkdir(parents=True, exist_ok=True)
                    if live.exists():
                        os.chmod(live, stat.S_IWRITE | stat.S_IREAD)
                    shutil.copy2(self.snapshot_dir / "files" / root.label / relative, live)
                done.append(relative)
            reverted_files[root.label] = done
            now_folders = _scan(root.path)[1]
            for relative in sorted(set(now_folders) - set(entry["folders"]), key=lambda value: value.count("/"), reverse=True):
                folder = root.path / relative
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            for relative in sorted(set(entry["folders"]) - set(now_folders), key=lambda value: value.count("/")):
                (root.path / relative).mkdir(parents=True, exist_ok=True)
            if not entry["existed"] and root.path.is_dir() and not any(root.path.iterdir()):
                root.path.rmdir()
        registry_report: dict[str, Any] = {}
        if self.registry is not None:
            for key in self.registry_keys:
                registry_report[key] = _restore_registry(
                    self.registry, key, manifest["registry"].get(key), end["registry"].get(key, {}),
                    markers if key in SHARED_REGISTRY_KEYS else None,
                )
                conflicts.extend(f"HKCU\\{item}" for item in registry_report[key]["conflicts"])
        # Residual: what the session changed and the restore was meant to put back.
        after = self.compare()
        residual: list[str] = []
        for root in self.roots:
            item = after["files"][root.label]
            differing = set(item["added"] + item["changed"] + item["removed"])
            residual.extend(f"{root.label}/{relative}" for relative in reverted_files[root.label] if relative in differing)
        for key, report in registry_report.items():
            residual.extend(f"HKCU\\{item}" for item in report["residual"])
        result = {
            "snapshotId": self.snapshot_dir.name,
            "revertedFiles": {label: len(items) for label, items in reverted_files.items()},
            "revertedFileNames": reverted_files,
            "registry": {key: {name: value for name, value in report.items() if name != "residual"}
                         for key, report in registry_report.items()},
            "conflicts": sorted(set(conflicts)),
            "unrestorable": sorted(set(unrestorable)),
            "residual": sorted(set(residual)),
            "residualDifferenceCount": len(set(residual)),
            "restored": not residual and not conflicts and not unrestorable,
        }
        if result["restored"]:
            self.discard()
        return result

    def discard(self) -> None:
        if self.snapshot_dir is not None and self.snapshot_dir.is_dir():
            shutil.rmtree(self.snapshot_dir, onerror=_force_remove)
        self.snapshot_dir = None


def _force_remove(function: Any, path: str, _info: Any) -> None:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    function(path)


def _registry_difference(
    before: dict[str, dict[str, list[Any]]] | None,
    now: dict[str, dict[str, tuple[int, str]]] | None,
) -> dict[str, list[Any]]:
    before = before or {}
    now = now or {}
    before_values = {(key, name): tuple(value) for key, values in before.items() for name, value in values.items()}
    now_values = {(key, name): tuple(value) for key, values in now.items() for name, value in values.items()}
    return {
        "addedKeys": sorted(set(now) - set(before)),
        "removedKeys": sorted(set(before) - set(now)),
        "addedValues": sorted([key, name] for key, name in set(now_values) - set(before_values)),
        "removedValues": sorted([key, name] for key, name in set(before_values) - set(now_values)),
        "changedValues": sorted(
            [key, name] for key, name in set(now_values) & set(before_values)
            if now_values[(key, name)] != before_values[(key, name)]
        ),
    }


def _mentions(data_hex: str, markers: list[str]) -> bool:
    data = bytes.fromhex(data_hex)
    texts = [data.decode("utf-16-le", "ignore"), data[1:].decode("utf-16-le", "ignore"), data.decode("latin-1")]
    return any(marker in text.casefold() for text in texts for marker in markers)


def _restore_registry(
    registry: RegistryStore,
    root_key: str,
    before: dict[str, dict[str, list[Any]]] | None,
    end: dict[str, Any],
    markers: list[str] | None,
) -> dict[str, Any]:
    """Revert the session's registry changes under one guarded key.

    ``markers`` is given for keys shared with every program (ComDlg32): a subkey
    is reverted only when every value added or changed in it mentions the session
    (a file it saved or opened, or CSP's executable); a subkey another program also
    wrote to is left alone and reported.
    """
    before = before or {}
    now = registry.read_tree(root_key) or {}
    end_values: dict[str, Any] = end.get("values", {})
    report: dict[str, Any] = {"reverted": [], "leftForOtherPrograms": [], "conflicts": [], "residual": []}

    by_subkey: dict[str, list[tuple[str, Any]]] = {}
    for joined, end_value in end_values.items():
        subkey, _, name = joined.partition("\n")
        by_subkey.setdefault(subkey, []).append((name, end_value))
    for key in end.get("addedKeys", []):
        by_subkey.setdefault(key, [])

    def current(subkey: str, name: str) -> Any:
        value = now.get(subkey, {}).get(name)
        return list(value) if value is not None else None

    revert_subkeys: list[str] = []
    for subkey, items in sorted(by_subkey.items()):
        if markers is not None:
            new_values = [value for name, value in items if value is not None and name != "MRUListEx"]
            ours = bool(new_values) and all(_mentions(value[1], markers) for value in new_values)
            if not ours:
                report["leftForOtherPrograms"].extend(f"{subkey}\\{name or '(default)'}" for name, _ in items)
                continue
        if any(current(subkey, name) != value for name, value in items):
            report["conflicts"].extend(f"{subkey}\\{name or '(default)'}" for name, value in items
                                       if current(subkey, name) != value)
            continue
        revert_subkeys.append(subkey)

    added_keys = set(end.get("addedKeys", []))
    for subkey in sorted(revert_subkeys, key=lambda value: value.count("\\"), reverse=True):
        if subkey in added_keys:
            if subkey in now:
                registry.delete_key(subkey)
            report["reverted"].append(subkey + "\\*")
            continue
        for name, _end_value in by_subkey[subkey]:
            original = before.get(subkey, {}).get(name)
            if original is None:
                registry.delete_value(subkey, name)
            else:
                registry.set_value(subkey, name, int(original[0]), str(original[1]))
            report["reverted"].append(f"{subkey}\\{name or '(default)'}")
    # Keys removed during the session come back even when they held no values.
    for subkey in end.get("removedKeys", []):
        if subkey not in now and subkey in before and not before[subkey]:
            registry.create_key(subkey)
            report["reverted"].append(subkey + "\\")

    after = registry.read_tree(root_key) or {}
    for subkey in revert_subkeys:
        if subkey in added_keys:
            if subkey in after:
                report["residual"].append(subkey + "\\*")
            continue
        for name, _ in by_subkey[subkey]:
            original = before.get(subkey, {}).get(name)
            live = after.get(subkey, {}).get(name)
            if (list(live) if live is not None else None) != (list(original) if original is not None else None):
                report["residual"].append(f"{subkey}\\{name or '(default)'}")
    return report
