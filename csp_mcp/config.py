from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import BridgeError


PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
CONFIG_ENV = "CSP_MCP_CONFIG"
LOCAL_CONFIG_NAME = "config.local.json"
TRACKED_CONFIG_NAME = "config.json"
LOCAL_AUTO_ACTIONS_NAME = "auto_actions.local.json"
TRACKED_AUTO_ACTIONS_NAME = "auto_actions.json"
# Path-root policy. scripts/security-acl.ps1 mirrors these two tables for the
# install and registration audits; tests/test_config.py keeps them in step.
# Every root must be readable, and its write flag must equal this table.
PATH_ROOT_WRITE_POLICY = {
    "input": False,
    "working": True,
    "exports": True,
    "cst_copy": True,
    "cst_ascii_copy": True,
}
ALLOWED_PATH_ROOT_SETS = (
    frozenset({"input", "working", "exports"}),
    frozenset({"input", "working", "exports", "cst_copy"}),
    frozenset({"input", "working", "exports", "cst_copy", "cst_ascii_copy"}),
)
_ENV_PLACEHOLDER = re.compile(r"%([A-Za-z_][A-Za-z0-9_]*)%")


def _strict_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def _reject_nonfinite_json(value: str) -> Any:
    raise ValueError(f"Non-finite JSON number is not allowed: {value}")


def _expand_env_path(value: str, *, field: str) -> Path:
    """Expand only explicit ``%NAME%`` tokens without invoking a shell.

    ``os.path.expandvars`` leaves unknown variables untouched and may also
    expand shell-style syntax.  Configuration paths are security boundaries,
    so unknown, empty, malformed, or nested placeholders fail closed instead.
    """

    source = value.strip()
    if not source or "\x00" in source:
        raise RuntimeError(f"Configuration path {field!r} must be a non-empty string without NUL bytes")

    placeholders = list(_ENV_PLACEHOLDER.finditer(source))
    literal_portions = _ENV_PLACEHOLDER.sub("", source)
    if "%" in literal_portions:
        raise RuntimeError(f"Configuration path {field!r} contains a malformed environment placeholder")

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        expanded = os.environ.get(name)
        if expanded is None or not expanded.strip() or "\x00" in expanded:
            raise RuntimeError(f"Configuration path {field!r} references an unavailable environment variable: {name}")
        if _ENV_PLACEHOLDER.search(expanded) or "%" in expanded:
            raise RuntimeError(f"Environment variable {name!r} contains a nested or malformed placeholder")
        return expanded

    expanded = _ENV_PLACEHOLDER.sub(replace, source) if placeholders else source
    return Path(expanded)


def _settings_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override is not None:
        path = _expand_env_path(override, field=CONFIG_ENV)
        if not path.is_absolute():
            raise RuntimeError(f"{CONFIG_ENV} must resolve to an absolute file path")
        return path

    local = CONFIG_DIR / LOCAL_CONFIG_NAME
    if local.exists():
        if not local.is_file():
            raise RuntimeError(f"Local configuration is not a regular file: {local}")
        return local
    return CONFIG_DIR / TRACKED_CONFIG_NAME


def _read_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(
                handle,
                object_pairs_hook=_strict_json_object,
                parse_constant=_reject_nonfinite_json,
            )
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cannot load configuration {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Configuration {path.name} must be a JSON object")
    return data


def _bool_field(mapping: dict[str, Any], key: str, default: bool | None = None) -> bool:
    value = mapping.get(key, default)
    if type(value) is not bool:
        raise RuntimeError(f"Configuration field {key!r} must be a JSON boolean")
    return value


def _int_in_range(mapping: dict[str, Any], key: str, minimum: int, maximum: int) -> int:
    value = mapping.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise RuntimeError(f"Configuration field {key!r} must be an integer in {minimum}..{maximum}")
    return value


def _number_in_range(mapping: dict[str, Any], key: str, minimum: float, maximum: float) -> float:
    value = mapping.get(key)
    if type(value) not in {int, float} or not minimum <= float(value) <= maximum:
        raise RuntimeError(f"Configuration field {key!r} must be a number in {minimum}..{maximum}")
    return float(value)


def _registry_profile_ids(raw: dict[str, Any], name: str) -> frozenset[str]:
    """The profiles a registry declares itself valid for.

    A registry names one profile with ``profile_id`` or several with ``profile_ids``,
    never both.  Registered keys are CSP default bindings, so one list can serve every
    validated build whose defaults agree; an ambiguous or malformed declaration fails
    closed instead of matching nothing silently.
    """
    single = raw.get("profile_id")
    listed = raw.get("profile_ids")
    if single is not None and listed is not None:
        raise RuntimeError(f"{name} must declare profile_id or profile_ids, not both")
    if listed is not None:
        if (
            not isinstance(listed, list)
            or not listed
            or any(not isinstance(item, str) or not item.strip() for item in listed)
            or len({item.strip() for item in listed}) != len(listed)
        ):
            raise RuntimeError(f"{name} profile_ids must be a non-empty list of unique profile ids")
        return frozenset(item.strip() for item in listed)
    if not isinstance(single, str) or not single.strip():
        raise RuntimeError(f"{name} must declare profile_id or profile_ids")
    return frozenset({single.strip()})


@dataclass(frozen=True)
class PathRoot:
    id: str
    path: Path
    read: bool
    write: bool


SHORTCUT_PIN_MODES = ("sha256", "bindings")
BACKENDS = ("foreground", "hidden")
# Settings folders a hidden-desktop session may snapshot and restore.  A root must
# end in one of these names, so a configuration cannot point the restore (which
# deletes files CSP added) at an unrelated folder.
HIDDEN_SETTINGS_ROOT_NAMES = frozenset({"celsys", "celsys_en", "celsysuserdata"})


@dataclass(frozen=True)
class PinnedFile:
    path: Path
    sha256: str
    # "sha256" pins the file's bytes; "bindings" pins the shortcuts inside a CSP
    # .khc database and keeps the hash only as information.
    pin: str = "sha256"


@dataclass(frozen=True)
class SettingsRootSpec:
    """One CSP settings folder guarded during a hidden-desktop session."""

    path: Path
    # Relative POSIX prefixes ("." for the whole root) that are checked by size
    # and modification time instead of being copied: large asset libraries.
    reference_only: tuple[str, ...] = ()


@dataclass(frozen=True)
class HiddenDesktopSettings:
    snapshot_dir: Path
    settings_roots: tuple[SettingsRootSpec, ...]
    ready_timeout_seconds: int = 60
    close_timeout_seconds: int = 60
    guard_poll_ms: int = 1000


@dataclass(frozen=True)
class OverlayIdentity:
    """A click-through overlay the local user allows above CSP during screen capture."""

    process: str
    class_name: str
    title: str


@dataclass(frozen=True)
class Settings:
    schema_version: int
    profile_id: str
    csp_executable: Path
    expected_company_contains: str
    allowed_file_versions: tuple[str, ...]
    allowed_sha256: tuple[str, ...]
    expected_dpi: int
    expected_locale: str
    strict_profile_for_input: bool
    shortcut_profile_files: tuple[PinnedFile, ...]
    quiet_period_ms: int
    quiet_wait_timeout_ms: int
    capture_ttl_seconds: int
    confirmation_ttl_seconds: int
    max_capture_width: int
    max_text_chars: int
    max_macro_steps: int
    max_drag_seconds: float
    path_roots: tuple[PathRoot, ...]
    input_extensions: frozenset[str]
    output_extensions: frozenset[str]
    capture_ignored_overlays: tuple[OverlayIdentity, ...] = ()
    backend: str = "foreground"
    hidden_desktop: HiddenDesktopSettings | None = None

    @property
    def hidden(self) -> bool:
        return self.backend == "hidden"

    def locale_matches(self, actual: str) -> bool:
        """Windows culture does not determine CSP UI language or shortcut bindings.

        '*' permits any culture; explicit legacy pins remain supported.
        Native file dialogs validate their own labels independently.
        """
        return self.expected_locale == "*" or actual.casefold() == self.expected_locale.casefold()

    def root(self, root_id: str) -> PathRoot:
        for entry in self.path_roots:
            if entry.id == root_id:
                return entry
        raise BridgeError(
            "E_PATH_OUTSIDE_ALLOWLIST",
            f"Unknown path root: {root_id}",
            stage="validation",
        )


def load_settings() -> Settings:
    raw = _read_json(_settings_path())
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise RuntimeError("Only config schema_version 1 is supported")
    profile_value = raw.get("profile_id")
    company_value = raw.get("expected_company_contains")
    locale_value = raw.get("expected_locale")
    if not all(isinstance(item, str) and item.strip() for item in (profile_value, company_value, locale_value)):
        raise RuntimeError("Production profile_id, expected company, and locale must be non-empty")
    profile_id = profile_value.strip()
    expected_company = company_value.strip()
    expected_locale = locale_value.strip()
    versions_raw = raw.get("allowed_file_versions")
    hashes_raw = raw.get("allowed_sha256")
    if not isinstance(versions_raw, list) or not isinstance(hashes_raw, list):
        raise RuntimeError("Production version and SHA allowlists must be JSON arrays")
    versions = tuple(str(item).strip() for item in versions_raw)
    hashes = tuple(str(item).strip().upper() for item in hashes_raw)
    if (
        not versions
        or any(not isinstance(item, str) or not item.strip() for item in versions_raw)
        or len(set(versions)) != len(versions)
    ):
        raise RuntimeError("Production allowed_file_versions must be a non-empty unique list")
    if (
        not hashes
        or any(not isinstance(item, str) for item in hashes_raw)
        or len(set(hashes)) != len(hashes)
        or any(re.fullmatch(r"[0-9A-F]{64}", item) is None for item in hashes)
    ):
        raise RuntimeError("Production allowed_sha256 must contain unique 64-character hexadecimal hashes")
    executable_value = raw.get("csp_executable")
    if not isinstance(executable_value, str) or not executable_value.strip():
        raise RuntimeError("csp_executable must be a non-empty absolute path")
    csp_executable = _expand_env_path(executable_value, field="csp_executable")
    if not csp_executable.is_absolute():
        raise RuntimeError("csp_executable must be absolute")
    if _bool_field(raw, "strict_profile_for_input", True) is not True:
        raise RuntimeError("Production profile requires strict_profile_for_input=true")
    shortcut_files_raw = raw.get("shortcut_profile_files")
    if (
        not isinstance(shortcut_files_raw, list)
        or not shortcut_files_raw
        or any(not isinstance(item, dict) for item in shortcut_files_raw)
    ):
        raise RuntimeError("shortcut_profile_files must be a non-empty JSON array")
    shortcut_profile_files: list[PinnedFile] = []
    for item in shortcut_files_raw:
        path_value = item.get("path")
        sha_value = item.get("sha256")
        pin_value = item.get("pin", "sha256")
        if set(item) - {"path", "sha256", "pin"}:
            raise RuntimeError("A shortcut profile file entry has an unknown field")
        if (
            not isinstance(path_value, str)
            or not isinstance(sha_value, str)
            or re.fullmatch(r"[0-9A-Fa-f]{64}", sha_value) is None
        ):
            raise RuntimeError("Every shortcut profile file needs an absolute path and SHA-256")
        if not isinstance(pin_value, str) or pin_value not in SHORTCUT_PIN_MODES:
            raise RuntimeError("A shortcut profile file pin must be \"sha256\" or \"bindings\"")
        expanded_path = _expand_env_path(path_value, field="shortcut_profile_files.path")
        if not expanded_path.is_absolute():
            raise RuntimeError("Every shortcut profile file needs an absolute path and SHA-256")
        if pin_value == "bindings" and expanded_path.suffix.lower() != ".khc":
            raise RuntimeError("Only a CSP .khc shortcut database can be pinned by its bindings")
        shortcut_profile_files.append(PinnedFile(expanded_path, sha_value.upper(), pin_value))
    if len({os.path.normcase(str(item.path)) for item in shortcut_profile_files}) != len(shortcut_profile_files):
        raise RuntimeError("shortcut_profile_files paths must be unique")

    roots_raw = raw.get("path_roots")
    if not isinstance(roots_raw, list) or not roots_raw or any(not isinstance(item, dict) for item in roots_raw):
        raise RuntimeError("config.json must define path_roots as a non-empty JSON array")
    roots: tuple[PathRoot, ...] = tuple(
        PathRoot(
            id=str(item.get("id", "")).strip(),
            path=_expand_env_path(item.get("path"), field=f"path_roots[{index}].path")
            if isinstance(item.get("path"), str)
            else Path(""),
            read=_bool_field(item, "read", False),
            write=_bool_field(item, "write", False),
        )
        for index, item in enumerate(roots_raw)
    )
    # The optional CST roots are scratch copies (one lives in %TEMP%, which Windows
    # and cleanup tools empty). A missing one must disable only the CST tools, not
    # stop the whole server at import: drop it, and drop cst_ascii_copy with cst_copy,
    # since ALLOWED_PATH_ROOT_SETS has no set with the ASCII root alone.
    missing_optional = {
        item.id
        for item in roots
        if item.id in ("cst_copy", "cst_ascii_copy") and not item.path.is_dir()
    }
    if "cst_copy" in missing_optional:
        missing_optional.add("cst_ascii_copy")
    if missing_optional:
        print(
            f"csp-mcp: optional path roots missing, CST tools disabled: {sorted(missing_optional)}",
            file=sys.stderr,
        )
        roots = tuple(item for item in roots if item.id not in missing_optional)
    root_ids = [item.id for item in roots]
    if len(root_ids) != len(set(root_ids)) or set(root_ids) not in ALLOWED_PATH_ROOT_SETS:
        raise RuntimeError("path_roots require the three standard roots; only exact cst_copy and cst_ascii_copy may be added")
    if any(not item.path.is_absolute() or not item.read for item in roots):
        raise RuntimeError("Every path root must be absolute and readable")
    if next(item for item in roots if item.id == "input").write:
        raise RuntimeError("The input root must remain read-only")
    if any(not next(item for item in roots if item.id == root_id).write for root_id in ("working", "exports")):
        raise RuntimeError("The working and exports roots must remain writable")
    if "cst_copy" in root_ids:
        copy_root = next(item for item in roots if item.id == "cst_copy")
        try:
            workspace_root = (PROJECT_ROOT.parent / ".workspace").resolve(strict=True)
            expected_copy_root = (workspace_root / "csps-cst-working-2026-10-14").resolve(strict=True)
            configured_copy_root = copy_root.path.resolve(strict=True)
            project_parent = PROJECT_ROOT.parent.resolve(strict=True)
        except OSError as exc:
            raise RuntimeError("The cst_copy root must exist inside the project workspace") from exc
        if (not copy_root.read or not copy_root.write
                or not workspace_root.is_relative_to(project_parent)
                or not expected_copy_root.is_relative_to(workspace_root)
                or configured_copy_root != expected_copy_root):
            raise RuntimeError("cst_copy must be the exact writable project workspace copy directory")
    if "cst_ascii_copy" in root_ids:
        ascii_root = next(item for item in roots if item.id == "cst_ascii_copy")
        try:
            temp_root = Path(tempfile.gettempdir()).resolve(strict=True)
            expected_ascii_root = (temp_root / "csps-cst-ascii-20261014").resolve(strict=True)
            configured_ascii_root = ascii_root.path.resolve(strict=True)
        except OSError as exc:
            raise RuntimeError("The cst_ascii_copy root must exist inside the local temp directory") from exc
        if (not ascii_root.read or not ascii_root.write or ascii_root.path.is_symlink()
                or not expected_ascii_root.is_relative_to(temp_root)
                or configured_ascii_root != expected_ascii_root
                or not str(expected_ascii_root).isascii()):
            raise RuntimeError("cst_ascii_copy must be the exact ASCII local temp copy directory")
    if any(item.write != PATH_ROOT_WRITE_POLICY[item.id] for item in roots):
        raise RuntimeError("Every path root must match its fixed write policy")
    normalized_roots = [os.path.normcase(str(item.path.resolve(strict=False))) for item in roots]
    for index, left in enumerate(normalized_roots):
        for right in normalized_roots[index + 1:]:
            try:
                common = os.path.normcase(os.path.commonpath([left, right]))
            except ValueError:
                continue
            if common in {left, right}:
                raise RuntimeError("Path roots must not duplicate or contain one another")

    input_extensions_raw = raw.get("input_extensions")
    output_extensions_raw = raw.get("output_extensions")
    if not isinstance(input_extensions_raw, list) or not isinstance(output_extensions_raw, list):
        raise RuntimeError("Input and output extensions must be JSON arrays")
    input_extensions = tuple(str(item).lower() for item in input_extensions_raw)
    output_extensions = tuple(str(item).lower() for item in output_extensions_raw)
    for label, source, normalized in (
        ("input", input_extensions_raw, input_extensions),
        ("output", output_extensions_raw, output_extensions),
    ):
        if (
            not normalized
            or any(not isinstance(item, str) or re.fullmatch(r"\.[a-z0-9]+", item.lower()) is None for item in source)
            or len(set(normalized)) != len(normalized)
        ):
            raise RuntimeError(f"{label}_extensions must be a non-empty unique extension list")

    # Optional and local: an exact identity for each click-through overlay the user
    # attests does not paint over CSP.  Anything malformed fails closed.
    overlays_raw = raw.get("capture_ignored_overlays", [])
    if not isinstance(overlays_raw, list) or any(not isinstance(item, dict) for item in overlays_raw):
        raise RuntimeError("capture_ignored_overlays must be a JSON array of objects")
    overlays: list[OverlayIdentity] = []
    for item in overlays_raw:
        values = [item.get(key) for key in ("process", "class_name", "title")]
        if set(item) != {"process", "class_name", "title"} or any(
            not isinstance(value, str) or not value.strip() for value in values
        ):
            raise RuntimeError(
                "Every capture_ignored_overlays entry needs exactly a non-empty process, class_name, and title"
            )
        overlays.append(OverlayIdentity(*(value.strip() for value in values)))
    if len(set(overlays)) != len(overlays):
        raise RuntimeError("capture_ignored_overlays entries must be unique")

    backend = raw.get("backend", "foreground")
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise RuntimeError("backend must be \"foreground\" or \"hidden\"")
    # The foreground backend never reads hidden_desktop, so it is not validated there.
    hidden_desktop = (
        _hidden_desktop_settings(raw.get("hidden_desktop"), shortcut_profile_files, roots)
        if backend == "hidden" else None
    )
    if backend == "hidden" and hidden_desktop is None:
        raise RuntimeError("The hidden backend needs a CSP settings folder to guard")

    return Settings(
        schema_version=raw["schema_version"],
        profile_id=profile_id,
        csp_executable=csp_executable,
        expected_company_contains=expected_company,
        allowed_file_versions=versions,
        allowed_sha256=hashes,
        expected_dpi=_int_in_range(raw, "expected_dpi", 96, 480),
        expected_locale=expected_locale,
        strict_profile_for_input=True,
        shortcut_profile_files=tuple(shortcut_profile_files),
        quiet_period_ms=_int_in_range(raw, "quiet_period_ms", 250, 10000),
        quiet_wait_timeout_ms=_int_in_range(raw, "quiet_wait_timeout_ms", 500, 30000),
        capture_ttl_seconds=_int_in_range(raw, "capture_ttl_seconds", 5, 300),
        confirmation_ttl_seconds=_int_in_range(raw, "confirmation_ttl_seconds", 5, 300),
        max_capture_width=_int_in_range(raw, "max_capture_width", 320, 4096),
        max_text_chars=_int_in_range(raw, "max_text_chars", 1, 16384),
        max_macro_steps=_int_in_range(raw, "max_macro_steps", 1, 50),
        max_drag_seconds=_number_in_range(raw, "max_drag_seconds", 0.05, 10.0),
        path_roots=roots,
        input_extensions=frozenset(input_extensions),
        output_extensions=frozenset(output_extensions),
        capture_ignored_overlays=tuple(overlays),
        backend=backend,
        hidden_desktop=hidden_desktop,
    )


def _default_settings_roots(shortcut_files: list[PinnedFile]) -> list[SettingsRootSpec]:
    """CSP's settings folders, found from the pinned shortcut database.

    *default.khc* lives in ``<root>\\CLIPStudioPaintVer1_5_0\\Shortcut``, whose root is
    *Documents\\CELSYS* or, after *Move user data folder*, *CELSYSUserData\\CELSYS*.
    The roaming folders and the shared *ProgramData* folder are added beside it.
    """
    roots: list[SettingsRootSpec] = []
    for pinned in shortcut_files:
        if pinned.path.name.lower() == "default.khc" and len(pinned.path.parents) >= 3:
            roots.append(
                SettingsRootSpec(
                    pinned.path.parents[2],
                    ("CLIPStudioCommon/Material", "CLIPStudioPaintData"),
                )
            )
            break
    for variable, name, reference in (
        ("APPDATA", "CELSYS", ()),
        ("APPDATA", "CELSYS_EN", ()),
        ("PROGRAMDATA", "CELSYS", (".",)),
    ):
        base = os.environ.get(variable)
        if base and base.strip():
            roots.append(SettingsRootSpec(Path(base) / name, reference))
    return roots


def _hidden_desktop_settings(
    raw: Any,
    shortcut_files: list[PinnedFile],
    path_roots: tuple[PathRoot, ...],
) -> HiddenDesktopSettings | None:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise RuntimeError("hidden_desktop must be a JSON object")
    allowed = {"snapshot_dir", "settings_roots", "ready_timeout_seconds", "close_timeout_seconds", "guard_poll_ms"}
    if set(raw) - allowed:
        raise RuntimeError("hidden_desktop has an unknown field")
    snapshot_value = raw.get("snapshot_dir")
    if snapshot_value is None:
        snapshot_dir = PROJECT_ROOT / "state" / "hidden-desktop"
    elif isinstance(snapshot_value, str):
        snapshot_dir = _expand_env_path(snapshot_value, field="hidden_desktop.snapshot_dir")
    else:
        raise RuntimeError("hidden_desktop.snapshot_dir must be a path string")
    if not snapshot_dir.is_absolute() or snapshot_dir.parent == snapshot_dir:
        raise RuntimeError("hidden_desktop.snapshot_dir must be absolute and not a volume root")

    roots_raw = raw.get("settings_roots")
    specs: list[SettingsRootSpec] = []
    if roots_raw is None:
        specs = _default_settings_roots(shortcut_files)
    else:
        if not isinstance(roots_raw, list) or not roots_raw or any(not isinstance(item, dict) for item in roots_raw):
            raise RuntimeError("hidden_desktop.settings_roots must be a non-empty array of objects")
        for index, item in enumerate(roots_raw):
            if set(item) - {"path", "reference_only"} or not isinstance(item.get("path"), str):
                raise RuntimeError("Every hidden_desktop settings root needs a path and an optional reference_only list")
            reference = item.get("reference_only", [])
            if not isinstance(reference, list) or any(
                not isinstance(value, str) or not value.strip() or "\\" in value or value.startswith("/") or ".." in value.split("/")
                for value in reference
            ):
                raise RuntimeError("reference_only must list relative POSIX folder prefixes")
            specs.append(
                SettingsRootSpec(
                    _expand_env_path(item["path"], field=f"hidden_desktop.settings_roots[{index}].path"),
                    tuple(value.strip().strip("/") or "." for value in reference),
                )
            )
    if not specs:
        return None
    for spec in specs:
        if not spec.path.is_absolute() or spec.path.parent == spec.path:
            raise RuntimeError("Every hidden_desktop settings root must be absolute and not a volume root")
        if spec.path.name.casefold() not in HIDDEN_SETTINGS_ROOT_NAMES:
            raise RuntimeError("A hidden_desktop settings root must be a CELSYS, CELSYS_EN, or CELSYSUserData folder")
    def overlaps(left: str, right: str) -> bool:
        try:
            common = os.path.normcase(os.path.commonpath([left, right]))
        except ValueError:
            return False
        return common in {left, right}

    normalized = [os.path.normcase(os.path.abspath(str(spec.path))) for spec in specs]
    # A restore moves away files CSP added under a settings root, so nothing else
    # (another settings root, a path root holding saved documents) may live inside one.
    for index, left in enumerate(normalized):
        for right in normalized[index + 1:]:
            if overlaps(left, right):
                raise RuntimeError("hidden_desktop settings roots must not duplicate or contain one another")
    path_root_norms = [os.path.normcase(os.path.abspath(str(root.path))) for root in path_roots]
    if any(overlaps(left, right) for left in normalized for right in path_root_norms):
        raise RuntimeError("A path root must not overlap a hidden_desktop settings root")
    snapshot_norm = os.path.normcase(os.path.abspath(str(snapshot_dir)))
    if any(overlaps(snapshot_norm, other) for other in normalized + path_root_norms):
        raise RuntimeError("hidden_desktop.snapshot_dir must not overlap a settings root or a path root")

    return HiddenDesktopSettings(
        snapshot_dir=snapshot_dir,
        settings_roots=tuple(specs),
        ready_timeout_seconds=_int_in_range({"v": raw.get("ready_timeout_seconds", 60)}, "v", 10, 300),
        close_timeout_seconds=_int_in_range({"v": raw.get("close_timeout_seconds", 60)}, "v", 5, 600),
        guard_poll_ms=_int_in_range({"v": raw.get("guard_poll_ms", 1000)}, "v", 200, 10000),
    )


def load_commands() -> dict[str, dict[str, Any]]:
    raw = _read_json(CONFIG_DIR / "commands.json")
    settings = load_settings()
    if int(raw.get("schema_version", -1)) != settings.schema_version:
        raise RuntimeError("commands.json schema_version does not match config.json")
    if settings.profile_id not in _registry_profile_ids(raw, "commands.json"):
        raise RuntimeError("commands.json profile_id does not match the production profile")
    commands: dict[str, dict[str, Any]] = {}
    for item in raw.get("commands", []):
        command = dict(item)
        command_id = str(command.get("id", ""))
        if not command_id or command_id in commands:
            raise RuntimeError(f"Invalid or duplicate command id: {command_id!r}")
        commands[command_id] = command
    return commands


def load_auto_actions() -> dict[str, dict[str, Any]]:
    local = CONFIG_DIR / LOCAL_AUTO_ACTIONS_NAME
    if local.exists() and not local.is_file():
        raise RuntimeError(f"Local Auto Action registry is not a regular file: {local}")
    registry_path = local if local.is_file() else CONFIG_DIR / TRACKED_AUTO_ACTIONS_NAME
    raw = _read_json(registry_path)
    settings = load_settings()
    if int(raw.get("schema_version", -1)) != settings.schema_version:
        raise RuntimeError(f"{registry_path.name} schema_version does not match the active configuration")
    if settings.profile_id not in _registry_profile_ids(raw, registry_path.name):
        raise RuntimeError(f"{registry_path.name} profile_id does not match the production profile")
    actions: dict[str, dict[str, Any]] = {}
    for item in raw.get("actions", []):
        action = dict(item)
        action_id = str(action.get("id", ""))
        if not action_id or action_id in actions:
            raise RuntimeError(f"Invalid or duplicate Auto Action id: {action_id!r}")
        actions[action_id] = action
    return actions
