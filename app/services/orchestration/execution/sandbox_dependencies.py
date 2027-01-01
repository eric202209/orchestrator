"""The project's installed environment for the contained pytest run.

The Sandbox has no network and its image holds only pytest. A project whose own
virtualenv (``.venv`` or ``venv`` beside its source) already has its packages
can still be tested: the ones it imports, and the pytest plugins it names,
travel inside the same bounded, digest-bound snapshot. Pure Python packages
share one compressed archive; compiled ones travel as plain files. Nothing is
installed, downloaded or executed here. Whatever does not fit is left out, so
its import fails as an unavailable module, not as a coding error.
"""

from __future__ import annotations

import ast
import base64
import configparser
import hashlib
import io
import json
import logging
import os
import re
import shlex
import stat
import sys
import tomllib
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Collection, Iterable, Mapping

logger = logging.getLogger(__name__)

# Hidden, so pytest never collects tests from it.
DEPENDENCY_DIR = ".sandbox-deps"
# The interpreter of the pinned Sandbox image.
_SANDBOX_PYTHON = "python3.12"
_LOADABLE_EXTENSION = re.compile(r"\.(?:cpython-312-[\w-]+|abi3)\.so$|^[^.]+\.so$")
_UNUSED_SUFFIXES = (".pyd", ".dylib", ".pyc", ".pyo", ".a")
_SKIPPED_DIRS = frozenset({"__pycache__", "tests", "test"})
# JSON framing per entry also counts against the wire limit.
_BYTES_RESERVED_PER_FILE = 256
# Headers of one archive member, besides twice its path.
_BYTES_RESERVED_PER_MEMBER = 140
_ARCHIVE = "packages.zip"
# What the archive may unpack to: well below the Sandbox's 64 MB temporary
# folder, which the project's own tests use too.
MAX_UNPACKED_BYTES = 32 * 1024 * 1024
MAX_UNPACKED_FILES = 8192


@dataclass(frozen=True)
class SnapshotRules:
    """The Gateway's own snapshot limits; dependencies get no others."""

    max_files: int
    max_bytes: int
    max_file_bytes: int
    admits: Callable[[str, bytes], bool]


def project_site_packages(project_root: Path | None) -> Path | None:
    """The project virtualenv's packages; those for the Sandbox's Python first."""

    if project_root is None:
        return None
    for name in (".venv", "venv"):
        library = Path(project_root) / name / "lib"
        found = sorted(
            library.glob("python3.*/site-packages"),
            key=lambda path: (path.parent.name != _SANDBOX_PYTHON, path),
        )
        for candidate in found:
            expected = Path(project_root).resolve() / candidate.relative_to(
                project_root
            )
            if candidate.is_dir() and candidate.resolve() == expected:
                return candidate
    return None


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass(frozen=True)
class Distribution:
    """One installed distribution, read from its ``dist-info``."""

    name: str
    directory: Path
    modules: frozenset[str]
    entry_points: str
    # Installed from a local folder, as the project itself is.
    from_folder: bool

    def group(self, name: str) -> dict[str, str]:
        return _entry_point_group(self.entry_points, name)


def _distributions(site: Path, limit: int) -> list[Distribution]:
    found = []
    for directory in sorted(site.glob("*.dist-info")):
        if directory.is_symlink():
            continue

        def read(name: str) -> str:
            return (_read_file(directory / name, limit) or b"").decode(
                "utf-8", errors="replace"
            )

        modules = set()
        for line in read("RECORD").splitlines():
            top, _, rest = line.partition(",")[0].partition("/")
            if rest or top.endswith((".py", ".so")):
                modules.add(top if rest else top.partition(".")[0])
        found.append(
            Distribution(
                _normalized(directory.name.partition("-")[0]),
                directory,
                frozenset(name for name in modules if name.isidentifier()),
                read("entry_points.txt"),
                '"dir_info"' in read("direct_url.json"),
            )
        )
    return found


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


def _imported_modules(source: bytes) -> set[str]:
    """Every module this file may import absolutely, by its dotted name."""

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return set()
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            named = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            named = [f"{node.module}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in named:
            parts = name.split(".")
            found.update(".".join(parts[:end]) for end in range(1, len(parts) + 1))
    return found


def _read_file(path: Path, limit: int) -> bytes | None:
    try:
        # A pipe in place of a file must not block the Worker.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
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


def _package_files(
    site: Path, name: str, rules: SnapshotRules, imported: Collection[str] = ()
) -> tuple[dict[str, bytes], list[str]]:
    """Every sendable file of one top-level module, and extensions too large.

    A package's own tests stay out, but a folder with such a name that the
    project imports (``imported``) is part of the package.
    """

    package = site / name
    if package.is_dir() and not package.is_symlink():
        paths = []
        for directory, children, files in os.walk(package):
            module = ".".join(Path(directory).relative_to(site).parts)
            children[:] = sorted(
                child
                for child in children
                if child not in _SKIPPED_DIRS or f"{module}.{child}" in imported
            )
            paths.extend(Path(directory) / item for item in sorted(files))
    elif (site / f"{name}.py").is_file():
        paths = [site / f"{name}.py"]
    else:
        # A compiled module without a package, such as ``_cffi_backend``.
        paths = sorted(site.glob(f"{name}.*.so"))
    present = set(paths)
    contents: dict[str, bytes] = {}
    too_large: list[str] = []
    for path in paths:
        relative = path.relative_to(site).as_posix()
        if relative.endswith(_UNUSED_SUFFIXES):
            continue
        if relative.endswith(".so"):
            module = path.name.partition(".")[0]
            if (
                # The compiled form of a module whose source is beside it.
                path.with_name(f"{module}.py") in present
                or module.endswith("__mypyc")
                or not _LOADABLE_EXTENSION.search(path.name)
            ):
                continue
        data = _read_file(path, rules.max_file_bytes)
        if data is not None:
            if rules.admits(f"{DEPENDENCY_DIR}/{relative}", data):
                contents[relative] = data
        elif relative.endswith(".so") and not path.is_symlink():
            too_large.append(relative)
    return contents, too_large


# Plugins that report on, reorder or spread a run. The Sandbox reads pytest's
# own report of one process in the project's order; no test needs them.
_RUNNER_PLUGINS = frozenset(
    "pytest-cov pytest-xdist pytest-html pytest-sugar pytest-pretty pytest-tap "
    "pytest-instafail pytest-randomly pytest-random-order pytest-json-report "
    "pytest-reportlog pytest-github-actions-annotate-failures".split()
)
_REQUIREMENT_FILES = re.compile(
    r"(?:pyproject\.toml|setup\.(?:cfg|py)|tox\.(?:ini|toml)|\.?pytest\.(?:ini|toml)|"
    r"noxfile\.py|Pipfile|(?:[\w.-]+/)?[\w.-]*(?:requirements|constraints)[\w.-]*"
    r"|requirements/[\w.-]+)"
)
_DISTRIBUTION_NAME = re.compile(rb"[A-Za-z0-9][\w.-]*[A-Za-z0-9]")
_GENERATED_MODULE = re.compile(rb"[\"'=\s]((?:\w[\w-]*/)+\w+\.py)(?=[\"'\s])")
_USED_MARKER = re.compile(rb"\bmark\.(\w+)")


def required_plugins(
    contents: Mapping[str, bytes], installed: Iterable[Distribution]
) -> set[str]:
    """Installed pytest plugins this project asks for, by distribution name.

    Asking means: its configuration or requirement files name the plugin, a
    file imports it, or a test carries its marker. Any other installed plugin
    stays unloaded.
    """

    named: set[str] = set()
    imported: set[str] = set()
    markers: set[str] = set()
    for path, data in contents.items():
        if _REQUIREMENT_FILES.fullmatch(path):
            named.update(
                _normalized(item.decode()) for item in _DISTRIBUTION_NAME.findall(data)
            )
        if path.endswith(".py"):
            imported |= _imported_names(data)
            markers.update(item.decode() for item in _USED_MARKER.findall(data))
    return {
        item.name
        for item in installed
        if (plugins := item.group("pytest11"))
        and item.name not in _RUNNER_PLUGINS
        and (
            item.name in named
            or item.modules & imported
            or markers.intersection(plugins)
        )
    }


def _selected_files(contents: Mapping[str, bytes], targets: Iterable[str]) -> set[str]:
    """Python files the selected tests reach by import, with their conftests.

    Everything, when the selection does not name existing files or folders.
    """

    python = {path for path in contents if path.endswith(".py")}
    pending: set[str] = set()
    named = [target.partition("::")[0].rstrip("/") for target in targets]
    for name in named:
        found = {path for path in python if path == name or path.startswith(f"{name}/")}
        if not found:
            return python
        pending |= found
    if not pending:
        return python
    reached: set[str] = set()
    while pending:
        path = pending.pop()
        reached.add(path)
        folders = path.split("/")[:-1]
        parents = ["/".join(folders[:end]) for end in range(len(folders), -1, -1)]
        found = {f"{folder}/conftest.py".lstrip("/") for folder in parents}
        # A module may be found from the root, ``src`` or a folder above the file.
        roots = {"", "src", *parents}
        for module in _project_modules(contents[path], folders):
            place = module.replace(".", "/")
            for root in roots:
                full = f"{root}/{place}".lstrip("/")
                found |= {f"{full}.py", f"{full}/__init__.py"}
        pending |= (found & python) - reached
    return reached


def _project_modules(source: bytes, folders: list[str]) -> set[str]:
    """Imported modules, relative ones included, and modules named as text."""

    found = _imported_modules(source)
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return found
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            base = folders[: len(folders) - node.level + 1]
            module = [*base, *(node.module or "").split(".")]
            for name in ("", *(alias.name for alias in node.names)):
                found.add(".".join(filter(None, [*module, name])))
        elif (
            # ``pytest_plugins`` and ``import_module`` name modules as text.
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and re.fullmatch(r"\w+(?:\.\w+)*", node.value)
        ):
            found.add(node.value)
    return found


_WORD = re.compile(rb"\w+")
_AUTOUSE = re.compile(rb"\bautouse\s*=\s*True")
_PLUGIN_SETTING = re.compile(rb"addini\(\s*[\"'](\w+)")


def _tests_may_need(
    plugin: Distribution, site: Path, contents: Mapping[str, bytes], used: set[str]
) -> bool:
    """Whether anything speaks for these tests needing this pytest plugin.

    They name it, one of its modules or fixtures, or carry a marker it knows;
    the project configures it; or it acts on every test by itself.
    """

    from app.services.orchestration.execution.structured_op_repair import fixture_names

    sources = [
        data
        for name in {_target_module(v) for v in plugin.group("pytest11").values()}
        for path in (
            sorted((site / name).rglob("*.py"))
            if (site / name).is_dir()
            else [site / f"{name}.py"]
        )
        if (data := _read_file(path, 1024 * 1024)) is not None
    ]
    if not sources or any(map(_AUTOUSE.search, sources)):
        return True
    words: set[bytes] = set()
    markers: set[bytes] = set()
    for path in used:
        words.update(_WORD.findall(contents[path]))
        markers.update(_USED_MARKER.findall(contents[path]))
    names = {*plugin.modules, *plugin.group("pytest11"), plugin.name.replace("-", "_")}
    names |= fixture_names(sources) - fixture_names(())
    if words & {name.encode() for name in names}:
        return True
    known = {word for data in sources for word in _WORD.findall(data)}
    if (markers - _PYTEST_MARKERS) & known:
        return True
    settings = "\n".join(
        pytest_configuration(path, data) or ""
        for path, data in contents.items()
        if "/" not in path and path.endswith((".toml", ".ini", ".cfg"))
    ).encode()
    return bool(
        set(_WORD.findall(settings))
        & {
            *(name.encode() for name in names),
            *(item for data in sources for item in _PLUGIN_SETTING.findall(data)),
        }
    )


_PYTEST_MARKERS = frozenset(
    {b"parametrize", b"skip", b"skipif", b"xfail", b"usefixtures", b"filterwarnings"}
)


def _target_module(target: str) -> str:
    return target.partition(":")[0].partition(".")[0].strip()


def _archived_size(path: str, data: bytes) -> int:
    return len(zlib.compress(data)) + 2 * len(path) + _BYTES_RESERVED_PER_MEMBER


def _archive(files: Mapping[str, bytes]) -> bytes:
    """The same bytes for the same files, so equal environments stay equal."""

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(files):
            member = zipfile.ZipInfo(path)
            member.compress_type = zipfile.ZIP_DEFLATED
            member.external_attr = 0o644 << 16
            archive.writestr(member, files[path])
    return buffer.getvalue()


@dataclass(frozen=True)
class _Packages:
    plain: Mapping[str, bytes]
    archived: Mapping[str, bytes]
    distributions: tuple[Distribution, ...]
    # Needed, but without room beside the rest.
    left_out: frozenset[str] = frozenset()


def _select_packages(
    snapshot: list[dict[str, object]],
    site: Path,
    rules: SnapshotRules,
    image_modules: Iterable[str],
    targets: Iterable[str] = (),
) -> _Packages:
    """The installed packages the project needs, as far as they fit.

    Required plugins come first, then what the selected tests (``targets``)
    reach, then the rest of the project; each with everything it imports.
    """

    contents = {
        str(entry["path"]): base64.b64decode(str(entry["content"]))
        for entry in snapshot
    }
    known = set(sys.stdlib_module_names) | set(image_modules)
    for path in contents:
        for prefix in ("", "src/"):
            if path.startswith(prefix):
                name = path[len(prefix) :].partition("/")[0]
                known.add(name.removesuffix(".py"))

    installed = _distributions(site, rules.max_file_bytes)
    plugins = required_plugins(contents, installed)
    own = [item for item in installed if item.from_folder]
    metadata: dict[Path, dict[str, bytes]] = {}
    for item in installed:
        # Its version, and what it registers with other packages. pytest loads
        # every plugin registered here, so only the required ones are.
        text = item.entry_points
        if item.name not in plugins and item not in own:
            text = _without_group(text, "pytest11")
        files = {"METADATA": _read_file(item.directory / "METADATA", 262_144) or b""}
        if text.strip():
            files["entry_points.txt"] = text.encode("utf-8")
        metadata[item.directory] = {
            f"{item.directory.name}/{name}": data for name, data in files.items()
        }

    plain: dict[str, bytes] = {}
    archived: dict[str, bytes] = {}
    for item in own:
        archived.update(metadata[item.directory])
    # The plugin file, the declaration and the archive's last, partial piece.
    count = len(snapshot) + 3
    size = sum(int(entry["size"]) + _BYTES_RESERVED_PER_FILE for entry in snapshot)
    size += 16_384 + sum(_archived_size(*item) for item in archived.items())
    unpacked = 0
    used = _selected_files(contents, targets)
    imported = {
        module
        for path, data in contents.items()
        if path.endswith(".py")
        for module in _imported_modules(data)
    }
    names: dict[bool, set[str]] = {True: set(), False: set()}
    for path, data in contents.items():
        if path.endswith(".py"):
            names[path in used] |= _imported_names(data)
    # Without a required plugin pytest may not start at all.
    queues = [
        [
            _target_module(target)
            for item in installed
            if item.name in plugins
            for target in item.group("pytest11").values()
        ],
        sorted(names[True]),
        sorted(names[False]),
    ]
    imports: dict[str, set[str]] = {}
    left_out: set[str] = set()
    incomplete: set[str] = set()
    while queue := next(filter(None, queues), None):
        name = queue.pop(0)
        if name in known:
            continue
        known.add(name)
        files, too_large = _package_files(site, name, rules, imported)
        if too_large:
            incomplete.add(name)
        if not files:
            continue
        imports[name] = set().union(
            *(_imported_names(data) for p, data in files.items() if p.endswith(".py"))
        )
        compiled = any(path.endswith(".so") for path in files)
        target = plain if compiled else archived
        added = dict(files)
        about = {
            path: data
            for item in installed
            if name in item.modules
            for path, data in metadata[item.directory].items()
            if path not in archived
        }
        smaller = about if compiled else {**about, **added}
        cost = sum(_archived_size(*item) for item in smaller.items())
        if compiled:
            cost += sum(len(data) + _BYTES_RESERVED_PER_FILE for data in added.values())
        volume = sum(map(len, smaller.values()))
        if (
            count + (len(added) if compiled else 0) > rules.max_files
            or size + cost > rules.max_bytes
            or unpacked + volume > MAX_UNPACKED_BYTES
            or len(archived) + len(smaller) > MAX_UNPACKED_FILES
        ):
            left_out.add(name)
            continue
        count += len(added) if compiled else 0
        size += cost
        unpacked += volume
        target.update(added)
        archived.update(about)
        queue.extend(sorted(imports[name]))
    for item in installed:
        # Registered but unable to load, it would stop pytest, not one test.
        needed = {_target_module(value) for value in item.group("pytest11").values()}
        reached: set[str] = set()
        while pending := needed - reached:
            reached |= pending
            needed |= set().union(*(imports.get(name, set()) for name in pending))
        if item.name in plugins and (
            reached & left_out
            or (
                reached & incomplete and not _tests_may_need(item, site, contents, used)
            )
        ):
            logger.info("[C2_SANDBOX] pytest plugin %s cannot load", item.name)
            archived.pop(f"{item.directory.name}/entry_points.txt", None)
    sent = tuple(
        item
        for item in installed
        if f"{item.directory.name}/METADATA" in archived and item not in own
    )
    return _Packages(plain, archived, sent, frozenset(left_out))


def unavailable_dependency(
    project_root: Path | None, name: str, rules: SnapshotRules
) -> str:
    """Why a module of the project's environment is missing in the Sandbox."""

    site = project_site_packages(project_root)
    if site is None:
        return "the project has no .venv or venv folder with its packages"
    installed = _distributions(site, rules.max_file_bytes)
    if name.startswith("-"):
        unused = sorted(item.name for item in installed if item.group("pytest11"))
        return "no loaded pytest plugin has this option" + (
            f"; installed plugins: {', '.join(unused)}" if unused else ""
        )
    files, too_large = _package_files(site, name, rules)
    if too_large:
        limit = rules.max_file_bytes // (1024 * 1024)
        return f"its compiled file {too_large[0]} is larger than {limit} MiB"
    if not files:
        return "it is not installed in the project's virtualenv"
    return "it does not fit beside the project's own files"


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


def configured_test_path(snapshot: list[dict[str, object]]) -> list[str] | None:
    """The project's own ``pythonpath`` for pytest; None when unreadable."""

    return _pytest_setting(_root_files(snapshot), "pythonpath")


def pytest_file_patterns(root: Path) -> list[str]:
    """The names the project gives its test files; empty for pytest's own."""

    contents = {
        name: data
        for name in (
            *("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini"),
            *("pyproject.toml", "tox.ini", "setup.cfg"),
        )
        if (data := _read_file(root / name, 1024 * 1024)) is not None
    }
    return _pytest_setting(contents, "python_files") or []


def pytest_configuration(path: str, data: bytes | None) -> str | None:
    """What one configuration file tells pytest; None when it says nothing."""

    if data is None:
        return None
    name, text = path.rpartition("/")[2], data.decode("utf-8", errors="replace")
    try:
        if name == "pyproject.toml":
            options = tomllib.loads(text).get("tool", {}).get("pytest")
            return repr(options) if options else None
        if name in {"tox.ini", "setup.cfg"}:
            section = "pytest" if name == "tox.ini" else "tool:pytest"
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            parser.read_string(text)
            return repr(parser.items(section)) if parser.has_section(section) else None
    except (ValueError, AttributeError, configparser.Error):
        pass
    # A file of pytest's own counts by being there, also when it is empty.
    return text


# Options of common plugins that report on or parallelise a run. Without the
# plugin pytest refuses to start. No single test's result depends on them. A
# coverage threshold is a requirement, not a report: see
# ``unenforced_coverage_threshold``. Report files cannot be written: the project
# is read-only in the Sandbox, and pytest would end without a result.
_RUNNER_OPTIONS = (
    *("--cov", "--no-cov", "--numprocesses", "--dist", "--html"),
    *("--junit", "--log-file", "--report-log", "--resultlog"),
    *("--random-order", "--randomly", "--json-report", "--force-sugar"),
    # The Sandbox keeps no cache between runs.
    *("--cache-clear", "--last-failed", "--lf", "--failed-first", "--ff"),
    *("--new-first", "--nf"),
)
_RUNNER_FLAGS = (
    *("--cov-append", "--cov-branch", "--no-cov", "--no-cov-on-fail"),
    *("--random-order", "--randomly-dont-reorganize", "--force-sugar"),
    *("--randomly-dont-reset-seed", "--json-report"),
    *("--cache-clear", "--last-failed", "--lf", "--failed-first", "--ff"),
    *("--new-first", "--nf"),
)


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

    configured = configured_test_path(snapshot)
    if configured is None:
        return None
    if src_layout:
        configured = [*configured, "src"]
    path = shlex.join([*configured, DEPENDENCY_DIR])
    return [f"--override-ini=pythonpath={path}"]


ENVIRONMENT_PLUGIN = "sandbox_project_environment"
_COMMAND_NAME = re.compile(r"[A-Za-z0-9][\w.-]*")
_COMMAND_TARGET = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_][\w.]*")


def _entry_point_parser(text: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(
        interpolation=None, strict=False, delimiters=("=",)
    )
    parser.optionxform = str
    try:
        parser.read_string(text)
    except configparser.Error:
        parser.clear()
    return parser


def _entry_point_group(text: str, group: str) -> dict[str, str]:
    """One group of an ``entry_points`` text in the packaging format."""

    parser = _entry_point_parser(text)
    return dict(parser.items(group)) if parser.has_section(group) else {}


def _without_group(text: str, group: str) -> str:
    parser = _entry_point_parser(text)
    parser.remove_section(group)
    buffer = io.StringIO()
    parser.write(buffer)
    return buffer.getvalue()


def _console_scripts(text: str) -> dict[str, str]:
    return _entry_point_group(text, "console_scripts")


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


_DOCUMENTATION = ("docs", "doc")
_LOCK_FILES = frozenset({"uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock"})


def _files_no_test_reads(
    contents: Mapping[str, bytes], targets: Iterable[str]
) -> set[str]:
    """Documentation and lock files that no code or pytest setting mentions."""

    texts = [data for path, data in contents.items() if path.endswith(".py")]
    texts += [
        (pytest_configuration(path, data) or "").encode()
        for path, data in contents.items()
        if "/" not in path and path.endswith((".toml", ".ini", ".cfg"))
    ]
    texts.append(" ".join(targets).encode())
    mentioned = {word for data in texts for word in _PATH_PART.findall(data)}
    return {
        path
        for path in contents
        if not path.endswith((".py", ".pyi"))
        and (
            path in _LOCK_FILES
            or ("/" in path and path.partition("/")[0] in _DOCUMENTATION)
        )
        and path.partition("/")[0].encode() not in mentioned
    }


_PATH_PART = re.compile(rb"(?<![\w.-])[\w-]+(?:\.\w+)?(?![\w-])")


def _generated_modules(
    snapshot: list[dict[str, object]], project_root: Path | None, rules: SnapshotRules
) -> dict[str, bytes]:
    """Python files the project's build writes, such as ``_version.py``.

    Git ignores them, so a workspace made from a commit lacks them. Only one
    the project's own metadata names, in a folder that is already sent.
    """

    paths = {str(entry["path"]) for entry in snapshot}
    folders = {path.rpartition("/")[0] for path in paths}
    metadata = _root_files(snapshot)
    found: dict[str, bytes] = {}
    for name in ("pyproject.toml", "setup.cfg", "setup.py"):
        for item in _GENERATED_MODULE.findall(metadata.get(name, b"")):
            path = item.decode()
            if project_root is None or path in paths:
                continue
            if path.rpartition("/")[0] not in folders:
                continue
            data = _read_file(Path(project_root) / path, 65_536)
            if data is not None and rules.admits(path, data):
                found[path] = data
    return found


def project_environment(
    snapshot: list[dict[str, object]],
    project_root: Path | None,
    rules: SnapshotRules,
    *,
    image_modules: Iterable[str] = (),
    src_layout: bool = False,
    targets: Iterable[str] = (),
) -> tuple[list[dict[str, object]], list[str], set[str]]:
    """Snapshot entries and pytest options that stand for an installed project.

    Empty when the project needs neither an installed package nor a command.
    Last, the project's files that make room for packages: they are not sent.
    """

    targets = [item for item in targets if not item.startswith("-")]
    unread: set[str] = set()

    paths = {str(entry["path"]) for entry in snapshot}
    path_option = dependency_pytest_arguments(snapshot, src_layout=src_layout)
    site = project_site_packages(project_root)
    if f"{ENVIRONMENT_PLUGIN}.py" in paths or any(
        path.startswith(f"{DEPENDENCY_DIR}/") for path in paths
    ):
        return [], [], unread
    packages = _Packages({}, {}, ())
    if site is not None and path_option is not None:
        packages = _select_packages(snapshot, site, rules, image_modules, targets)
        if packages.left_out:
            unread = _files_no_test_reads(
                {
                    str(entry["path"]): base64.b64decode(str(entry["content"]))
                    for entry in snapshot
                },
                targets,
            )
        if unread:
            snapshot = [entry for entry in snapshot if entry["path"] not in unread]
            packages = _select_packages(snapshot, site, rules, image_modules, targets)

    starts_processes = any(
        b"subprocess" in base64.b64decode(str(entry["content"]))
        for entry in snapshot
        if str(entry["path"]).endswith(".py")
    )
    commands: dict[str, str] = {}
    if starts_processes:
        declared = _declared_commands(_root_files(snapshot))
        for item in packages.distributions:
            for command, target in item.group("console_scripts").items():
                declared.setdefault(command, target)
        for command, target in declared.items():
            target = str(target).partition("[")[0].strip()
            if _COMMAND_NAME.fullmatch(str(command)) and _COMMAND_TARGET.fullmatch(
                target
            ):
                commands[str(command)] = target
    generated = _generated_modules(snapshot, project_root, rules)
    needs_plugin = bool(packages.plain or packages.archived or commands)
    if not (needs_plugin or generated):
        return [], [], set()

    archive = _archive(packages.archived) if packages.archived else b""
    pieces = {
        f"{_ARCHIVE}.{number}": archive[start : start + rules.max_file_bytes]
        for number, start in enumerate(range(0, len(archive), rules.max_file_bytes))
    }
    own = [*(configured_test_path(snapshot) or [])]
    own += ["src"] if src_layout else []
    environment = {
        "archives": list(pieces),
        "commands": dict(sorted(commands.items())),
        "paths": [*(own or ["."]), DEPENDENCY_DIR] if starts_processes else [],
    }
    plugin = Path(__file__).with_name(f"{ENVIRONMENT_PLUGIN}.py").read_bytes()
    files = {
        **{f"{DEPENDENCY_DIR}/{path}": data for path, data in packages.plain.items()},
        **{f"{DEPENDENCY_DIR}/{path}": data for path, data in pieces.items()},
        **generated,
    }
    if needs_plugin:
        files[f"{DEPENDENCY_DIR}/environment.json"] = json.dumps(environment).encode()
        files[f"{ENVIRONMENT_PLUGIN}.py"] = plugin
    entries: list[dict[str, object]] = [
        {
            "path": path,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "content": base64.b64encode(data).decode("ascii"),
        }
        for path, data in files.items()
    ]
    needs_path = bool(packages.plain or packages.archived)
    return (
        entries,
        [
            *((path_option or []) if needs_path else []),
            *(["-p", ENVIRONMENT_PLUGIN] if needs_plugin else []),
        ],
        unread,
    )
