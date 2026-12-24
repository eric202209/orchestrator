"""Pure-Python project dependencies for the contained pytest run.

The Sandbox has no network and its image holds only pytest. A project whose own
virtualenv (``.venv`` or ``venv`` beside its source) already has its packages
can still be tested: the ones it imports travel as ordinary files of the same
bounded, digest-bound snapshot. Nothing is installed, downloaded or executed
here. Compiled extensions are never sent, and a package that does not fit is
left out, so its import fails as an unavailable module, not as a coding error.
"""

from __future__ import annotations

import ast
import base64
import configparser
import hashlib
import os
import shlex
import stat
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

# Hidden, so pytest never collects tests from it.
DEPENDENCY_DIR = ".sandbox-deps"
# The interpreter of the pinned Sandbox image.
_SITE_PACKAGES = "lib/python3.12/site-packages"
_COMPILED_SUFFIXES = (".so", ".pyd", ".dylib", ".pyc", ".pyo", ".a")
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
        if relative.endswith(_COMPILED_SUFFIXES) or not rules.admits_path(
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


def _configured_pythonpath(snapshot: list[dict[str, object]]) -> list[str] | None:
    """The project's own pytest ``pythonpath``; None when it cannot be read."""

    contents = {
        str(entry["path"]): base64.b64decode(str(entry["content"]))
        for entry in snapshot
        if "/" not in str(entry["path"])
    }
    # pytest uses the first of these files that configures it.
    for name, section in (
        ("pytest.ini", "pytest"),
        (".pytest.ini", "pytest"),
        ("pyproject.toml", None),
        ("tox.ini", "pytest"),
        ("setup.cfg", "tool:pytest"),
    ):
        if name not in contents:
            continue
        try:
            text = contents[name].decode("utf-8")
            if section is None:
                tables = tomllib.loads(text).get("tool", {}).get("pytest", {})
                options = tables.get("ini_options")
                if options is None:
                    if "pythonpath" in tables:
                        return None
                    continue
                value = options.get("pythonpath", [])
            else:
                parser = configparser.ConfigParser(interpolation=None, strict=False)
                parser.read_string(text)
                if not parser.has_section(section):
                    if section == "pytest" and name.endswith("pytest.ini"):
                        return []
                    continue
                value = parser.get(section, "pythonpath", fallback="")
            return shlex.split(value) if isinstance(value, str) else [*map(str, value)]
        except (UnicodeError, ValueError, AttributeError, configparser.Error):
            return None
    return []


def dependency_pytest_arguments(
    snapshot: list[dict[str, object]], *, src_layout: bool
) -> list[str] | None:
    """Put the dependencies last on the test path, after the project's own."""

    if any(str(entry["path"]) in {"pytest.toml", ".pytest.toml"} for entry in snapshot):
        return None
    configured = ["src"] if src_layout else _configured_pythonpath(snapshot)
    if configured is None:
        return None
    path = shlex.join([*configured, DEPENDENCY_DIR])
    return [f"--override-ini=pythonpath={path}"]
