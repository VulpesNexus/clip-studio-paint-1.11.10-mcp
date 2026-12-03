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
import shutil
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Protocol


MANIFEST_NAME = "manifest.json"
PENDING_MARKER = "PENDING"
# HKCU keys whose values a hidden session restores.  Fixed in code: the
# configuration cannot widen what the guard writes to the registry.
GUARDED_REGISTRY_KEYS = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\ComDlg32",
    r"Software\CELSYS",
)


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
        return sorted(item for item in self.snapshot_parent.iterdir() if (item / PENDING_MARKER).is_file())

    def adopt(self, snapshot_dir: Path) -> None:
        if not (snapshot_dir / PENDING_MARKER).is_file() or snapshot_dir.parent != self.snapshot_parent:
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
        (target / PENDING_MARKER).write_text("snapshot in progress\n", encoding="utf-8")
        manifest: dict[str, Any] = {"version": 1, "roots": {}, "registry": {}}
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
        (target / PENDING_MARKER).write_text("restore pending\n", encoding="utf-8")
        self.snapshot_dir = target
        return {
            "snapshotId": target.name,
            "copiedFiles": copied_files,
            "copiedBytes": copied_bytes,
            "recordedFiles": sum(len(item["files"]) for item in manifest["roots"].values()),
            "registryKeys": len(manifest["registry"]),
            "seconds": round(time.monotonic() - started, 2),
        }

    def _manifest(self) -> dict[str, Any]:
        if self.snapshot_dir is None:
            raise RuntimeError("No snapshot was taken")
        return json.loads((self.snapshot_dir / MANIFEST_NAME).read_text(encoding="utf-8"))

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
            added_folders = sorted(set(folders) - set(entry["folders"]))
            removed_folders = sorted(set(entry["folders"]) - set(folders))
            result["files"][root.label] = {
                "added": added,
                "removed": removed,
                "changed": changed,
                "addedFolders": added_folders,
                "removedFolders": removed_folders,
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

    # ----- restore -----
    def restore(self) -> dict[str, Any]:
        if self.snapshot_dir is None:
            raise RuntimeError("No snapshot was taken")
        manifest = self._manifest()
        before = self.compare()
        unrestorable: list[str] = []
        quarantine = self.snapshot_dir / "added"
        for root in self.roots:
            difference = before["files"][root.label]
            entry = manifest["roots"][root.label]
            for relative in difference["added"]:
                live = root.path / relative
                if _is_reparse(live) or live.is_dir():
                    unrestorable.append(f"{root.label}/{relative}")
                    continue
                kept = quarantine / root.label / relative
                kept.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(live), str(kept))
            for relative in difference["changed"] + difference["removed"]:
                record = entry["files"][relative]
                if "sha256" not in record:
                    unrestorable.append(f"{root.label}/{relative}")
                    continue
                live = root.path / relative
                if live.is_symlink() or (live.exists() and not live.is_file()):
                    unrestorable.append(f"{root.label}/{relative}")
                    continue
                live.parent.mkdir(parents=True, exist_ok=True)
                if live.exists():
                    os.chmod(live, stat.S_IWRITE | stat.S_IREAD)
                shutil.copy2(self.snapshot_dir / "files" / root.label / relative, live)
            for relative in sorted(difference["addedFolders"], key=lambda value: value.count("/"), reverse=True):
                folder = root.path / relative
                try:
                    folder.rmdir()
                except OSError:
                    unrestorable.append(f"{root.label}/{relative}/")
            for relative in sorted(difference["removedFolders"], key=lambda value: value.count("/")):
                (root.path / relative).mkdir(parents=True, exist_ok=True)
            if not entry["existed"] and root.path.is_dir() and not any(root.path.iterdir()):
                root.path.rmdir()
        registry_restored = 0
        if self.registry is not None:
            for key in self.registry_keys:
                registry_restored += _restore_registry(self.registry, key, manifest["registry"].get(key))
        after = self.compare()
        residual = self.difference_count(after)
        result = {
            "snapshotId": self.snapshot_dir.name,
            "differencesBefore": _summary(before),
            "differenceCountBefore": self.difference_count(before),
            "registryValuesRestored": registry_restored,
            "unrestorable": sorted(set(unrestorable)),
            "residualDifferences": after if residual else None,
            "residualDifferenceCount": residual,
            "restored": residual == 0,
        }
        if residual == 0:
            self.discard()
        return result

    def discard(self) -> None:
        if self.snapshot_dir is not None and self.snapshot_dir.is_dir():
            shutil.rmtree(self.snapshot_dir, onerror=_force_remove)
        self.snapshot_dir = None


def _force_remove(function: Any, path: str, _info: Any) -> None:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    function(path)


def _summary(difference: dict[str, Any]) -> dict[str, Any]:
    files = {
        label: {key: len(value) for key, value in item.items()}
        for label, item in difference["files"].items()
    }
    registry = {
        key: {name: len(value) for name, value in item.items()}
        for key, item in difference["registry"].items()
    }
    return {"files": files, "registry": registry, "changedFiles": {
        label: item["changed"] + item["removed"] for label, item in difference["files"].items()
    }}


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


def _restore_registry(registry: RegistryStore, root_key: str, before: dict[str, dict[str, list[Any]]] | None) -> int:
    now = registry.read_tree(root_key) or {}
    before = before or {}
    restored = 0
    # Keys the session added, deepest first, so each one is empty when deleted.
    for key in sorted(set(now) - set(before), key=lambda value: value.count("\\"), reverse=True):
        registry.delete_key(key)
        restored += 1
    for key, values in before.items():
        live = now.get(key, {})
        for name in set(live) - set(values):
            registry.delete_value(key, name)
            restored += 1
        for name, value in values.items():
            kind, data_hex = value
            if tuple(live.get(name, ())) != (kind, data_hex):
                registry.set_value(key, name, int(kind), str(data_hex))
                restored += 1
    return restored
