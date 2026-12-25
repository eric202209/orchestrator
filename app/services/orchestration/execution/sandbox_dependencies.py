"""Installed project dependencies for the contained pytest run.

The Sandbox has no network and its image holds only pytest. A project whose own
virtualenv (``.venv`` or ``venv`` beside its source) already has its packages
can still be tested: the ones it imports travel as ordinary files of the same
bounded, digest-bound snapshot. Nothing is installed, downloaded or executed
here. Compiled extensions travel too when they fit the same limits. Whatever
does not fit is left out, so its import fails as an unavailable module, not as
a coding error.
"""

from __future__ import annotations

import ast
import base64
import configparser
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

# Hidden, so pytest never collects tests from it.
DEPENDENCY_DIR = ".sandbox-deps"
# The interpreter of the pinned Sandbox image.
_SITE_PACKAGES = "lib/python3.12/site-packages"
_UNUSED_SUFFIXES = (".pyd", ".dylib", ".pyc", ".pyo", ".a")
_SKIPPED_DIRS = frozenset({"__pycache__", "tests", "test"})
# JSON framing per entry also counts against the wire limit.
_BYTES_RESERVED_PER_FILE = 256


@dataclass(frozen=True)
class SnapshotRules:
    """The Gateway's own snapshot limits; dependencies get no others."""

    max_files: int
    max_bytes: int
    max_file_bytes: int
    admits_path: Callable[[str], bool]


def project_site_packages(project_root: Path | None) -> Path | None:
    if project_root is None:
        return None
    for name in (".venv", "venv"):
        candidate = Path(project_root) / name / _SITE_PACKAGES
        if candidate.is_dir() and candidate.resolve() == (
            Path(project_root).resolve() / name / _SITE_PACKAGES
        ):
            return candidate
    return None


def _imported_names(source: bytes) -> set[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.partition(".")[0])
    if "zoneinfo" in names:
        # It loads this package's data without importing it by name.
        names.add("tzdata")
    return names


def _read_file(path: Path, limit: int) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        with os.fdopen(os.dup(fd), "rb") as handle:
            return handle.read(limit)
    finally:
        os.close(fd)


def _package_files(site: Path, name: str, rules: SnapshotRules) -> dict[str, bytes]:
    """Every sendable file of one top-level module, plus its version metadata."""

    package = site / name
    if package.is_dir() and not package.is_symlink():
        paths = []
        for directory, children, files in os.walk(package):
            children[:] = sorted(set(children) - _SKIPPED_DIRS)
            paths.extend(Path(directory) / item for item in sorted(files))
    elif (site / f"{name}.py").is_file():
        paths = [site / f"{name}.py"]
    else:
        # A compiled module without a package, such as ``_cffi_backend``.
        paths = sorted(site.glob(f"{name}.*.so"))
        if not paths:
            return {}
    for record in sorted(site.glob("*.dist-info/RECORD")):
        listing = (_read_file(record, rules.max_file_bytes) or b"").decode(
            "utf-8", errors="replace"
        )
        if any(
            line.startswith((f"{name}/", f"{name}.py,")) for line in listing.split("\n")
        ):
            paths.append(record.with_name("METADATA"))
    contents: dict[str, bytes] = {}
    for path in paths:
        relative = path.relative_to(site).as_posix()
        if relative.endswith(_UNUSED_SUFFIXES) or not rules.admits_path(
            f"{DEPENDENCY_DIR}/{relative}"
        ):
            continue
        data = _read_file(path, rules.max_file_bytes)
        if data is not None:
            contents[relative] = data
    return contents


def dependency_entries(
    snapshot: list[dict[str, object]],
    project_root: Path | None,
    rules: SnapshotRules,
    *,
    image_modules: Iterable[str] = (),
) -> list[dict[str, object]]:
    """Snapshot entries for the installed packages the project imports."""

    site = project_site_packages(project_root)
    paths = {str(entry["path"]) for entry in snapshot}
    if site is None or any(path.startswith(f"{DEPENDENCY_DIR}/") for path in paths):
        return []
    known = set(sys.stdlib_module_names) | set(image_modules)
    for path in paths:
        for prefix in ("", "src/"):
            if path.startswith(prefix):
                name = path[len(prefix) :].partition("/")[0]
                known.add(name.removesuffix(".py"))

    files = len(snapshot)
    size = sum(int(entry["size"]) + _BYTES_RESERVED_PER_FILE for entry in snapshot)
    queue = sorted(
        {
            name
            for entry in snapshot
            if str(entry["path"]).endswith(".py")
            for name in _imported_names(base64.b64decode(str(entry["content"])))
        }
    )
    admitted: dict[str, bytes] = {}
    while queue:
        name = queue.pop(0)
        if name in known:
            continue
        known.add(name)
        contents = {
            path: data
            for path, data in _package_files(site, name, rules).items()
            if path not in admitted
        }
        cost = sum(len(data) + _BYTES_RESERVED_PER_FILE for data in contents.values())
        if (
            not contents
            or files + len(contents) > rules.max_files
            or size + cost > rules.max_bytes
        ):
            continue
        files += len(contents)
        size += cost
        admitted.update(contents)
        queue.extend(
            sorted(
                {
                    imported
                    for path, data in contents.items()
                    if path.endswith(".py")
                    for imported in _imported_names(data)
                }
            )
        )
    return [
        {
            "path": f"{DEPENDENCY_DIR}/{path}",
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "content": base64.b64encode(data).decode("ascii"),
        }
        for path, data in admitted.items()
    ]


def _root_files(snapshot: list[dict[str, object]]) -> dict[str, bytes]:
    return {
        str(entry["path"]): base64.b64decode(str(entry["content"]))
        for entry in snapshot
        if "/" not in str(entry["path"])
    }


def _pytest_setting(contents: Mapping[str, bytes], name: str) -> list[str] | None:
    """One list-valued pytest setting of the project; None when unreadable."""

    # pytest uses the first of these files that configures it.
    for filename, section in (
        ("pytest.toml", None),
        (".pytest.toml", None),
        ("pytest.ini", "pytest"),
        (".pytest.ini", "pytest"),
        ("pyproject.toml", None),
        ("tox.ini", "pytest"),
        ("setup.cfg", "tool:pytest"),
    ):
        if filename not in contents:
            continue
        try:
            text = contents[filename].decode("utf-8")
            if section is None:
                document = tomllib.loads(text)
                if filename == "pyproject.toml":
                    # pytest 9 also reads ``[tool.pytest]`` itself.
                    options = document.get("tool", {}).get("pytest", {})
                    options = options.get("ini_options", options)
                    if not options:
                        continue
                else:
                    options = document.get("pytest", {})
                value = options.get(name, [])
            else:
                parser = configparser.ConfigParser(interpolation=None, strict=False)
                parser.read_string(text)
                if not parser.has_section(section):
                    if filename.endswith("pytest.ini"):
                        return []
                    continue
                value = parser.get(section, name, fallback="")
            return shlex.split(value) if isinstance(value, str) else [*map(str, value)]
        except (UnicodeError, ValueError, AttributeError, configparser.Error):
            return None
    return []


# Options of common plugins that report on or parallelise a run. Without the
# plugin pytest refuses to start. No single test's result depends on them. A
# coverage threshold is a requirement, not a report: see
# ``unenforced_coverage_threshold``. Report files cannot be written: the project
# is read-only in the Sandbox, and pytest would end without a result.
_RUNNER_OPTIONS = (
    *("--cov", "--no-cov", "--numprocesses", "--dist", "--html"),
    *("--junit", "--log-file", "--report-log", "--resultlog"),
)
_RUNNER_FLAGS = ("--cov-append", "--cov-branch", "--no-cov", "--no-cov-on-fail")


def runner_option_override(snapshot: list[dict[str, object]]) -> list[str]:
    """Drop reporting-plugin options the Sandbox lacks from the project's own.

    Every other option stays, so one that could change a result still stops
    the run and is reported as an environment limit.
    """

    configured = _pytest_setting(_root_files(snapshot), "addopts")
    kept: list[str] = []
    pending = list(configured or [])
    while pending:
        option = pending.pop(0)
        name = option.partition("=")[0]
        if option == "-n" or name.startswith(_RUNNER_OPTIONS):
            takes_value = "=" not in option and name not in _RUNNER_FLAGS
            if takes_value and pending and not pending[0].startswith("-"):
                pending.pop(0)
        elif not (
            option.startswith("-n")
            and (option[2:].isdigit() or option[2:] in {"auto", "logical"})
        ):
            kept.append(option)
    if kept == (configured or []):
        return []
    return [f"--override-ini=addopts={shlex.join(kept)}"]


def unenforced_coverage_threshold(project_root: Path) -> str | None:
    """The minimum coverage the project's own pytest run enforces, if any.

    The Sandbox cannot measure coverage, so a contained run says nothing about it.
    """

    files: dict[str, bytes] = {}
    for name in (
        *("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini"),
        *("pyproject.toml", "tox.ini", "setup.cfg", ".coveragerc"),
    ):
        try:
            files[name] = (Path(project_root) / name).read_bytes()
        except OSError:
            continue
    options = _pytest_setting(files, "addopts") or []
    if not any(option.startswith("--cov") for option in options):
        return None
    threshold = ""
    for index, option in enumerate(options):
        name, _, value = option.partition("=")
        if name == "--cov-fail-under":
            threshold = value or " ".join(options[index + 1 : index + 2])
    if not threshold:
        threshold = _configured_fail_under(files)
    try:
        return threshold if float(threshold) > 0 else None
    except ValueError:
        return None


def _configured_fail_under(files: Mapping[str, bytes]) -> str:
    """coverage.py's own ``fail_under``, from the first file that sets it."""

    for name, section in (
        (".coveragerc", "report"),
        ("setup.cfg", "coverage:report"),
        ("tox.ini", "coverage:report"),
        ("pyproject.toml", None),
    ):
        try:
            text = files.get(name, b"").decode("utf-8")
            if section is None:
                tables = tomllib.loads(text).get("tool", {}).get("coverage", {})
                value = str(tables.get("report", {}).get("fail_under", ""))
            else:
                parser = configparser.ConfigParser(interpolation=None, strict=False)
                parser.read_string(text)
                value = parser.get(section, "fail_under", fallback="")
        except (UnicodeError, ValueError, AttributeError, configparser.Error):
            continue
        if value:
            return value
    return ""


def dependency_pytest_arguments(
    snapshot: list[dict[str, object]], *, src_layout: bool
) -> list[str] | None:
    """Put the dependencies last on the test path, after the project's own."""

    configured = _pytest_setting(_root_files(snapshot), "pythonpath")
    if configured is None:
        return None
    if src_layout:
        configured = ["src"]
    path = shlex.join([*configured, DEPENDENCY_DIR])
    return [f"--override-ini=pythonpath={path}"]


COMMANDS_PLUGIN = "sandbox_project_commands"
_COMMAND_NAME = re.compile(r"[A-Za-z0-9][\w.-]*")
_COMMAND_TARGET = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_][\w.]*")


def _console_scripts(text: str) -> dict[str, str]:
    """``console_scripts`` of an ``entry_points`` text in the packaging format."""

    parser = configparser.ConfigParser(
        interpolation=None, strict=False, delimiters=("=",)
    )
    parser.optionxform = str
    try:
        parser.read_string(text)
    except configparser.Error:
        return {}
    if not parser.has_section("console_scripts"):
        return {}
    return dict(parser.items("console_scripts"))


def _setup_py_scripts(source: bytes) -> dict[str, str]:
    """Commands a ``setup.py`` states literally; it is read, never run."""

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.keyword) and node.arg == "entry_points"):
            continue
        try:
            value = ast.literal_eval(node.value)
        except (ValueError, TypeError, SyntaxError):
            return {}
        if isinstance(value, dict):
            value = value.get("console_scripts", [])
            lines = [value] if isinstance(value, str) else map(str, value)
            value = "[console_scripts]\n" + "\n".join(lines)
        return _console_scripts(value) if isinstance(value, str) else {}
    return {}


def _declared_commands(root_files: Mapping[str, bytes]) -> dict[str, str]:
    """Command name -> ``module:function`` as the project's metadata states it."""

    found: dict[str, str] = _setup_py_scripts(root_files.get("setup.py", b""))
    try:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read_string(root_files.get("setup.cfg", b"").decode("utf-8"))
        listed = parser.get("options.entry_points", "console_scripts", fallback="")
        found.update(_console_scripts("[console_scripts]\n" + listed.strip()))
        metadata = tomllib.loads(root_files.get("pyproject.toml", b"").decode("utf-8"))
        poetry = metadata.get("tool", {}).get("poetry", {}).get("scripts", {})
        found.update(poetry)
        found.update(metadata.get("project", {}).get("scripts", {}))
    except (UnicodeError, ValueError, AttributeError, TypeError, configparser.Error):
        pass
    return found


def project_command_entries(
    snapshot: list[dict[str, object]],
    dependencies: list[dict[str, object]],
    project_root: Path | None,
    *,
    src_layout: bool,
) -> list[dict[str, object]]:
    """Snapshot files that let tests start the project's declared commands.

    Empty unless a Python file starts processes and there is a command, or a
    dependency a started interpreter needs.
    """

    commands = _declared_commands(_root_files(snapshot))
    site = project_site_packages(project_root)
    for entry in dependencies:
        distribution, _, name = str(entry["path"]).rpartition("/")
        if site is None or name != "METADATA":
            continue
        listing = site / distribution.removeprefix(f"{DEPENDENCY_DIR}/")
        text = _read_file(listing / "entry_points.txt", 65_536) or b""
        for command, target in _console_scripts(
            text.decode("utf-8", "replace")
        ).items():
            commands.setdefault(command, target)
    valid: dict[str, str] = {}
    for command, target in commands.items():
        target = str(target).partition("[")[0].strip()
        if _COMMAND_NAME.fullmatch(str(command)) and _COMMAND_TARGET.fullmatch(target):
            valid[str(command)] = target
    paths = {str(entry["path"]) for entry in snapshot}
    if (
        not (valid or dependencies)
        or f"{COMMANDS_PLUGIN}.py" in paths
        or any(path.startswith(f"{DEPENDENCY_DIR}/") for path in paths)
        or not any(
            b"subprocess" in base64.b64decode(str(entry["content"]))
            for entry in snapshot
            if str(entry["path"]).endswith(".py")
        )
    ):
        return []
    own = (
        ["src"] if src_layout else _pytest_setting(_root_files(snapshot), "pythonpath")
    )
    declared = {
        "commands": dict(sorted(valid.items())),
        "paths": [*(own or ["."]), DEPENDENCY_DIR],
    }
    plugin = Path(__file__).with_name(f"{COMMANDS_PLUGIN}.py").read_bytes()
    return [
        {
            "path": path,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "content": base64.b64encode(data).decode("ascii"),
        }
        for path, data in (
            (f"{COMMANDS_PLUGIN}.py", plugin),
            (f"{DEPENDENCY_DIR}/commands.json", json.dumps(declared).encode("utf-8")),
        )
    ]
