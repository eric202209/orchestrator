"""The contained TypeScript type check of a candidate (P52-VERIFY-27).

What ``tsc --noEmit`` reports for the candidate, compared with what it reports for
the attempt's original project. It is type verification: that it passes says
nothing about what the program does, and no change is published because of it.

Everything around the run is shared with the Python checks: authorization,
snapshot, limits, cancellation, deadline and evidence belong to the Gateway. Here
are only the parts that are TypeScript's own: which configuration applies, which
installed declaration files and compiler the run needs, and how to read its errors.

The compiler is the project's installed ``typescript``. It runs in the Sandbox
only; here installed packages are read, never executed. Its report is therefore only
as trustworthy as that package: it is read as untrusted text, and a manipulated
compiler could still report no errors.
"""

from __future__ import annotations

import base64
import difflib
import gzip
import json
import os
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Optional, Sequence

from app.services.orchestration.execution.sandbox_dependencies import _read_file

_TYPESCRIPT = frozenset({".ts", ".tsx", ".mts", ".cts"})
_PROGRAM = _TYPESCRIPT | {".js", ".jsx", ".mjs", ".cjs"}
_DECLARATIONS = (".d.ts", ".d.mts", ".d.cts")
_LOCK_FILES = frozenset({"package-lock.json", "npm-shrinkwrap.json"})
# These have the compiler interface that the Launcher's program uses. Version 7
# is a native program without it.
_SUPPORTED_MAJOR_VERSIONS = (5, 6)
_MAX_PACKAGE_FILE_BYTES = 16 * 1024 * 1024
# What the packages unpack to, well below the Sandbox's 64 MB temporary folder.
_MAX_UNPACKED_BYTES = 36 * 1024 * 1024
_MAX_CONFIGURATIONS = 3
_MAX_NAMED = 20
_MAX_MESSAGE_CHARS = 300
_MAX_SOURCE_BYTES = 8 * 1024 * 1024
_REPORT = re.compile(r"^type-check-report:(\{.*\})$", re.MULTILINE)
_IMPORTED = re.compile(
    r"""(?:\bfrom|\bimport|\b(?:import|require)\s*\(|\btypes\s*=)\s*["']([^"'\n]+)["']"""
)
_QUOTED = re.compile(r'"([^"\n]+)"')
_PACKAGE = re.compile(r"(?:@[\w.~-]+/)?[\w~-][\w.~-]*")
# A module, type library or JSX runtime that was not found.
_NOT_FOUND = frozenset({2307, 2688, 2792, 2875, 7016})
_REFERENCE_NOT_BUILT = 6305

Error = dict[str, Any]


class Unavailable(Exception):
    """The check has no result, for a named cause."""

    def __init__(self, cause: str, message: str):
        super().__init__(message)
        self.cause = cause


def _is_configuration(path: str) -> bool:
    name = path.rpartition("/")[2]
    return name.startswith("tsconfig") and name.endswith(".json")


def _sent(folder: str) -> Any:
    """Which workspace files a check of the configuration in ``folder`` reads."""

    def admits(path: str) -> bool:
        parts = path.split("/")
        if "node_modules" in parts or parts[-1] in _LOCK_FILES:
            return False
        if PurePosixPath(path).suffix.lower() in _PROGRAM:
            return True
        return path.endswith(".json") and (
            path.startswith(f"{folder}/" if folder else "")
            or parts[-1] == "package.json"
            or _is_configuration(path)
        )

    return admits


def _configuration_of(path: str, places: Sequence[Path]) -> Optional[str]:
    """The nearest ``tsconfig.json`` at or above ``path``, as editors find it."""

    for folder in PurePosixPath(path).parents:
        name = (folder / "tsconfig.json").as_posix()
        if any((place / name).is_file() for place in places):
            return name
    return None


# ------------------------------------------------- what the project has installed


class _Packages:
    """Declaration files of installed packages, at their own places."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.files: dict[str, bytes] = {}
        self.links: dict[str, str] = {}
        self._size = 0
        self._seen: set[tuple[str, Path]] = set()

    def _add(self, path: Path) -> str:
        name = path.relative_to(self.root).as_posix()
        if name not in self.files:
            # ``path`` starts at a resolved package; a linked folder inside it could
            # lead out of the project.
            if path.parent.resolve() != path.parent:
                return ""
            data = _read_file(path, _MAX_PACKAGE_FILE_BYTES)
            if data is None:
                return ""
            self._size += len(data)
            if self._size > _MAX_UNPACKED_BYTES:
                raise Unavailable(
                    "dependencies_too_large",
                    "the type files of the installed packages are too large to send",
                )
            self.files[name] = data
        return self.files[name].decode("utf-8", errors="replace")

    def find(self, name: str, folder: Path) -> Optional[Path]:
        """Where a package imported in ``folder`` is installed."""

        while folder == self.root or self.root in folder.parents:
            found = folder / "node_modules" / name
            if found.is_dir():
                place = found.resolve()
                if self.root not in place.parents:
                    return None
                if found.is_symlink():
                    self.links[found.relative_to(self.root).as_posix()] = (
                        os.path.relpath(place, found.parent.resolve())
                    )
                return place
            folder = folder.parent
        return None

    def add_imports(self, pending: list[tuple[str, Path]]) -> None:
        """Every package these names reach, by what their declarations import."""

        while pending:
            wanted, folder = pending.pop()
            parts = wanted.split("/")
            name = "/".join(parts[: 2 if wanted.startswith("@") else 1])
            if not _PACKAGE.fullmatch(name) or (name, folder) in self._seen:
                continue
            self._seen.add((name, folder))
            typed = "@types/" + name.removeprefix("@").replace("/", "__")
            for package in {name, typed}:
                place = self.find(package, folder)
                # A package of the project's own workspace is in the snapshot.
                if place is None or "node_modules" not in place.parts:
                    continue
                if (package, place) in self._seen:
                    continue
                self._seen.add((package, place))
                pending += self._declarations(place)

    def _declarations(self, place: Path) -> list[tuple[str, Path]]:
        found, scripts = [], []
        declared = False
        for folder, folders, names in os.walk(place):
            folders[:] = sorted(item for item in folders if item != "node_modules")
            for item in sorted(names):
                path = Path(folder) / item
                if item.endswith(_DECLARATIONS):
                    declared = True
                    text = self._add(path)
                    found += [(name, place) for name in _IMPORTED.findall(text)]
                elif item.endswith(".json") and (
                    item == "package.json" or _is_configuration(item)
                ):
                    self._add(path)
                elif item.endswith((".js", ".cjs", ".mjs")):
                    scripts.append(path.relative_to(self.root).as_posix())
        if not declared:
            # The compiler only asks whether they exist: "has no types" is not
            # "is not installed".
            self.files.update(dict.fromkeys(scripts, b""))
        return found

    def add_compiler(self, folder: Path) -> str:
        place = self.find("typescript", folder)
        if place is None:
            raise Unavailable(
                "compiler_not_installed",
                "the project has no installed typescript package",
            )
        try:
            version = str(json.loads(self._add(place / "package.json"))["version"])
            major = int(version.partition(".")[0])
        except (ValueError, LookupError, TypeError, RecursionError):
            version, major = "unknown", 0
        if major not in _SUPPORTED_MAJOR_VERSIONS:
            supported = " and ".join(map(str, _SUPPORTED_MAJOR_VERSIONS))
            raise Unavailable(
                "compiler_unsupported",
                f"TypeScript {version} is installed; versions {supported} are supported",
            )
        for path in [place / "lib/typescript.js", *place.glob("lib/lib*.d.ts")]:
            self._add(path)
        return place.relative_to(self.root).as_posix()


def _packed(
    installed: Path,
    config: str,
    sources: Iterable[tuple[str, bytes]],
    ask: Sequence[str],
) -> bytes:
    """Compiler and declaration files for one configuration, as one archive."""

    packages = _Packages(installed)
    folder = packages.root / PurePosixPath(config).parent
    compiler = packages.add_compiler(folder)
    pending: list[tuple[str, Path]] = []
    for path, data in sources:
        text = data.decode("utf-8", errors="replace")
        place = (packages.root / path).parent
        names = _QUOTED if _is_configuration(path) else _IMPORTED
        pending += [(name, place) for name in names.findall(text)]
    # Included without an import, unless the configuration names some.
    while folder == packages.root or packages.root in folder.parents:
        for typed in (folder / "node_modules/@types").glob("[!.]*"):
            pending.append((f"@types/{typed.name}", folder))
        folder = folder.parent
    packages.add_imports(pending)
    files = sorted(packages.files.items())
    header = {
        "ask": list(ask),
        "compiler": compiler,
        "files": [[name, len(data)] for name, data in files],
        "links": dict(sorted(packages.links.items())),
    }
    return gzip.compress(
        b"\n".join([json.dumps(header).encode(), b"".join(data for _, data in files)]),
        mtime=0,
    )


# ------------------------------------------------------- what the compiler reports


def _text(value: str, limit: int = _MAX_MESSAGE_CHARS) -> str:
    """Bounded, and storable: JSON can hold characters that UTF-8 cannot."""

    return value[:limit].encode("utf-8", errors="replace").decode("utf-8")


def _inside(path: str) -> bool:
    """A plain path below the project, or none. Files are read by these names."""

    parts = path.split("/")
    return not path or ("\0" not in path and not {"", ".", ".."} & set(parts))


def read_report(exit_code: int | None, output: str) -> dict[str, Any]:
    """The one complete report of a run, or why there is none."""

    if exit_code is None:
        raise Unavailable("time_limit", "the type check did not finish in time")
    if exit_code == 137 or "heap out of memory" in output:
        raise Unavailable("out_of_memory", "the type check needs more memory")
    lines = _REPORT.findall(output)
    try:
        report = json.loads(lines[0]) if len(lines) == 1 else {}
        found = [
            {
                "path": _text(path, 1_000),
                "line": line,
                "code": code,
                "message": _text(message),
            }
            for path, line, code, message in report["found"]
            if (type(path), type(line), type(code), type(message))
            == (str, int, int, str)
            and _inside(path)
        ]
        if len(found) != len(report["found"]) or exit_code != (2 if found else 0):
            raise ValueError
        if report["files"] < 0 or report["left_out"] < 0:
            raise ValueError
        return {
            "version": _text(str(report["version"]), 40),
            "files": int(report["files"]),
            "unchecked": {str(path) for path in report["unchecked"]},
            "found": found,
            "left_out": int(report["left_out"]),
        }
    except (ValueError, LookupError, TypeError, RecursionError):
        raise Unavailable(
            "no_report",
            f"the compiler ended without a usable result (exit code {exit_code})",
        ) from None


def _key(error: Mapping[str, Any]) -> tuple[str, int, str]:
    return error["path"], error["code"], error["message"]


def compare(
    before: Sequence[Error],
    after: Sequence[Error],
    unchanged_line: Any,
) -> dict[str, list[Error]]:
    """Errors by what the change did to them.

    The line is no part of an error's identity, because edits above move it. One
    whose text differs is the same error only where the same code was reported on
    the same, unedited line. Any other difference is a new error.
    """

    known = Counter(map(_key, before))
    older, rest = [], []
    for error in after:
        if known[_key(error)]:
            known[_key(error)] -= 1
            older.append(error)
        else:
            rest.append(error)
    gone = []
    for error in reversed(before):
        if known[_key(error)]:
            known[_key(error)] -= 1
            gone.append(error)
    changed, new = [], []
    for error in rest:
        line = unchanged_line(error["path"], error["line"])
        same = next(
            (
                item
                for item in gone
                if line
                and (item["path"], item["line"], item["code"])
                == (error["path"], line, error["code"])
            ),
            None,
        )
        if same is not None:
            gone.remove(same)
        (new if same is None else changed).append(error)
    return {"older": older, "changed": changed, "new": new, "resolved": gone[::-1]}


def _source(place: Path, path: str) -> bytes:
    """A project file by a name from the compiler's report; empty if it is none."""

    file = place / path
    if file.parent.resolve() != file.parent:
        return b""
    return _read_file(file, _MAX_SOURCE_BYTES) or b""


def _unchanged_lines(original: Path, project: Path) -> Any:
    """Maps a line of a changed file to its number in the original, or None."""

    maps: dict[str, dict[int, int]] = {}

    def original_line(path: str, line: int) -> Optional[int]:
        if path not in maps:
            texts = [_source(place, path) for place in (original, project)]
            lines = [text.decode(errors="replace").splitlines() for text in texts]
            # Frequent lines are no anchors; without that a large repetitive file
            # takes minutes.
            blocks = difflib.SequenceMatcher(None, *lines).get_matching_blocks()
            maps[path] = {
                block.b + offset + 1: block.a + offset + 1
                for block in blocks
                for offset in range(block.size)
            }
        return maps[path].get(line)

    return original_line


def _missing_packages(
    errors: Iterable[Error], project: Path, installed: Path
) -> dict[str, set[str]]:
    """Declared but not installed packages, by the file that needs them.

    A module that no ``package.json`` declares is an error of the code.
    """

    found: dict[str, set[str]] = {}
    packages = _Packages(installed)
    for error in errors:
        named = re.search(r"'([^']+)'", error["message"])
        if error["code"] not in _NOT_FOUND or not named:
            continue
        parts = named[1].split("/")
        name = "/".join(parts[: 2 if named[1].startswith("@") else 1])
        for folder in PurePosixPath(error["path"] or "package.json").parents:
            try:
                declared = json.loads(
                    _source(project, (folder / "package.json").as_posix())
                )
                declared = {
                    item
                    for kind in ("dependencies", "devDependencies", "peerDependencies")
                    for item in declared.get(kind) or ()
                }
            except (ValueError, AttributeError, TypeError, RecursionError):
                continue
            if name in declared and not packages.find(name, packages.root / folder):
                found.setdefault(error["path"], set()).add(name)
                break
    return found


# ------------------------------------------------------------------- the check


def _refused(reason: str) -> Unavailable:
    if reason.endswith("launcher_without_type_check"):
        return Unavailable(
            "launcher_without_type_check",
            "the installed Host Launcher does not support type checks",
        )
    if reason.endswith("launcher_unreachable"):
        return Unavailable("launcher_unreachable", "the Host Launcher did not answer")
    if reason.endswith("host_unavailable"):
        return Unavailable(
            "sandbox_unavailable",
            "the Sandbox did not start; the Host may not have the image for type checks",
        )
    if reason.endswith(("snapshot_too_large", "file_count_exceeded", "file_too_large")):
        return Unavailable(
            "project_too_large", "the project and its type files exceed the limits"
        )
    return Unavailable("sandbox_refused", f"the Sandbox did not run it ({reason})")


def _check_configuration(
    context: Any,
    config: str,
    *,
    project: Path,
    original: Path,
    installed: Path,
    ask: Sequence[str],
    timeout_seconds: int,
    cache: Optional[dict],
) -> dict[str, Any]:
    from app.services.orchestration.execution.sandbox_gateway import (
        SandboxSnapshotRejected,
        build_workspace_snapshot,
        run_contained_tool,
    )

    admits = _sent(config.rpartition("/")[0])
    snapshots = {}
    for place in (original, project):
        try:
            snapshots[place] = build_workspace_snapshot(place, only=admits)
        except SandboxSnapshotRejected as exc:
            if exc.reason != "snapshot_empty":
                raise _refused(exc.reason) from exc
    # What either version imports, so that both runs get the same packages.
    packed = _packed(
        installed,
        config,
        (
            (str(entry["path"]), base64.b64decode(str(entry["content"])))
            for entries, _digest in snapshots.values()
            for entry in entries
        ),
        ask,
    )

    def run(place: Path) -> dict[str, Any]:
        key = (snapshots[place][1], f"tsc:{config}:{'|'.join(ask)}")
        if cache is None or key not in cache:
            stage = (
                context
                if place == project
                else replace(context, verification_stage="baseline_comparison")
            )
            try:
                ran = run_contained_tool(
                    stage,
                    "tsc",
                    [config],
                    place,
                    timeout_seconds,
                    command=f"tsc --noEmit -p {config}",
                    packages=packed,
                    only=admits,
                )
            except OSError as exc:
                raise _refused(str(exc)) from exc
            if cache is None:
                return read_report(*ran)
            # Also one without a result: it is not waited for again.
            cache[key] = ran
        return read_report(*cache[key])

    after = run(project)
    if not after["files"]:
        raise Unavailable(
            "configuration_checks_no_file", f"{config} selects no file to check"
        )
    if any(error["code"] == _REFERENCE_NOT_BUILT for error in after["found"]):
        raise Unavailable(
            "project_references_not_built",
            f"{config} needs the build output of another project",
        )
    before: list[Error] = []
    if (original / config).is_file():
        try:
            report = run(original)
            if report["left_out"]:
                raise Unavailable("too_many_errors", "it has too many errors")
            before = report["found"]
        except Unavailable as exc:
            if after["found"]:
                raise Unavailable(
                    "original_not_checked",
                    f"{len(after['found']) + after['left_out']} error(s) were found, "
                    "but whether the original project has them is not known: "
                    f"{exc}",
                ) from exc
    found = compare(before, after["found"], _unchanged_lines(original, project))
    missing = _missing_packages(after["found"], project, installed)
    return {
        **found,
        # A missing package can cause every other error of the file that uses it.
        "new": [item for item in found["new"] if item["path"] not in missing],
        "missing_packages": set().union(*missing.values()),
        "version": after["version"],
        "left_out": after["left_out"],
        "checked": set(ask) - after["unchecked"],
    }


def observe_type_check(
    project_dir: Path,
    change_set: Mapping[str, Any],
    changed: Sequence[str],
    *,
    earlier: Sequence[Mapping[str, Any]] = (),
    timeout_seconds: int,
    cache: Optional[dict] = None,
) -> Optional[dict[str, Any]]:
    """The type check record of a candidate, or None when nothing calls for one.

    ``earlier`` are the changes this one continues: a type error found on one of
    them is looked for again, also when this attempt no longer changes its file.
    """

    from app.services.orchestration.execution.sandbox_gateway import (
        _project_root,
        current_sandbox_execution_context,
    )

    context = current_sandbox_execution_context()
    original = Path(str(change_set.get("snapshot_path") or ""))
    if context is None or not original.is_absolute() or not original.is_dir():
        return None
    project, original = project_dir.resolve(), original.resolve()
    places = (project, original)
    open_errors = [error for item in earlier for error in item.get("type_errors") or ()]
    configurations: dict[str, None] = {}
    without = []
    for path in [*changed, *(error["path"] for error in open_errors)]:
        suffix = PurePosixPath(path).suffix.lower()
        if suffix not in _PROGRAM and not _is_configuration(path):
            continue
        config = _configuration_of(path, places)
        if config is not None:
            configurations[config] = None
        elif suffix in _TYPESCRIPT:
            without.append(path)
    if not configurations and not without:
        return None

    programs = [p for p in changed if PurePosixPath(p).suffix.lower() in _PROGRAM]
    ask = [path for path in programs if (project / path).is_file()]
    record: dict[str, Any] = {
        "tool": "tsc --noEmit",
        "configurations": list(configurations),
        "version": None,
        "checked_files": [],
        "missing_packages": [],
        **{f"{kind}_errors": [] for kind in ("new", "changed", "older", "resolved")},
        "not_named": 0,
    }
    problems: list[Unavailable] = []
    if without:
        problems.append(
            Unavailable("no_configuration", "no tsconfig.json applies to these files")
        )
    if len(configurations) > _MAX_CONFIGURATIONS:
        problems.append(
            Unavailable(
                "too_many_configurations",
                f"the change touches {len(configurations)} TypeScript projects; "
                f"{_MAX_CONFIGURATIONS} were checked",
            )
        )
    checked: set[str] = set()
    complete: set[str] = set()
    installed = _project_root(context)
    for config in list(configurations)[:_MAX_CONFIGURATIONS]:
        try:
            if installed is None:
                raise Unavailable("compiler_not_installed", "the project has no folder")
            found = _check_configuration(
                context,
                config,
                project=project,
                original=original,
                installed=installed,
                ask=ask,
                timeout_seconds=timeout_seconds,
                cache=cache,
            )
        except Unavailable as exc:
            problems.append(exc)
            continue
        complete.add(config)
        checked |= found["checked"]
        record["version"] = found["version"]
        record["not_named"] += found["left_out"]
        record["missing_packages"] += sorted(found["missing_packages"])
        for kind in ("new", "changed", "older", "resolved"):
            record[f"{kind}_errors"] += found[kind]
    if record["missing_packages"]:
        named = ", ".join(record["missing_packages"][:5])
        problems.append(
            Unavailable("missing_dependencies", f"these packages are missing: {named}")
        )
    if record["not_named"]:
        problems.append(
            Unavailable(
                "too_many_errors",
                f"{record['not_named']} further error(s) were not compared",
            )
        )
    # A deleted file is checked by what still uses it.
    checked |= {
        path
        for path in programs
        if path not in ask and _configuration_of(path, places) in complete
    }
    record["checked_files"] = sorted(checked)
    still = set(map(_key, record["new_errors"]))
    for kind in ("new", "changed", "older", "resolved"):
        errors = record[f"{kind}_errors"]
        record[f"{kind}_count"] = len(errors)
        record[f"{kind}_errors"] = errors[:_MAX_NAMED]
    settings = [path for path in changed if _is_configuration(path)]
    if settings:
        record["changed_configuration"] = settings[:_MAX_NAMED]
    if problems:
        record["incomplete"] = {
            "causes": [problem.cause for problem in problems],
            "message": "; ".join(map(str, problems)),
        }
    unsettled = [
        error
        for error in open_errors
        if _key(error) not in still
        and (
            record["missing_packages"]
            or _configuration_of(error["path"], places) not in complete
        )
    ]
    if unsettled:
        record["earlier_not_known"] = list(
            {_key(error): error for error in unsettled}.values()
        )[:_MAX_NAMED]
    record["status"] = (
        "new_errors"
        if record["new_count"]
        else (
            "not_established"
            if problems
            else (
                "older_errors_only"
                if record["older_count"] + record["changed_count"]
                else "passed"
            )
        )
    )
    return record


def observation(record: Mapping[str, Any]) -> str:
    """For a model that works on the change: the result, and what it has to do."""

    said = []
    if errors := errors_to_correct({"type_check": record}):
        said.append(f"FAILED. {errors}")
    if record.get("incomplete"):
        said.append(f"No complete type check: {record['incomplete']['message']}.")
    if not said:
        said.append("PASSED: no new type errors. Types do not show correct behavior.")
    if older := record["older_count"] + record["changed_count"]:
        said.append(f"{older} error(s) are older than this change; leave them.")
    return "\n".join(said)


def checks_types_of(path: str, place: Path) -> bool:
    """Whether a type check can look at this file."""

    return PurePosixPath(path).suffix.lower() in _TYPESCRIPT and bool(
        _configuration_of(path, [place])
    )


def described(error: Mapping[str, Any]) -> str:
    """One error as the compiler writes it."""

    place = f"{error['path']}({error['line']}): " if error["path"] else ""
    return f"{place}TS{error['code']}: {error['message']}"


def errors_to_correct(behavior: Mapping[str, Any]) -> str:
    """For a model that continues a change: the type errors it introduced."""

    errors = (behavior.get("type_check") or {}).get("new_errors") or []
    if not errors:
        return ""
    return "The type check finds these errors that the change introduced:\n" + (
        "\n".join(map(described, errors))
    )
