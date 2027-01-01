"""Verification integrity checks for task completion."""

from __future__ import annotations

import ast
import builtins
import dis
import fnmatch
import re
import shlex
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from types import CodeType
from typing import Any, Iterable, Iterator, Literal, Optional

from app.source_languages import OTHER_PROGRAM_EXTENSIONS

CommandQuality = Literal[
    "behavioral", "regression_test", "smoke_only", "insufficient", "missing"
]

TEST_FILE_PATTERN = re.compile(r"(^|/)(test_[^/]+|[^/]+_test|tests)\.py$")
SKIP_PATTERN = re.compile(
    r"pytest\.mark\.(?:skip|xfail)|unittest\.skip|@skip(?:if|unless)?\b"
)
ASSERT_TEXT_PATTERN = re.compile(
    r"\bassert\b|\bself\.assert[A-Z]\w*\(|\bpytest\.raises\("
)
FILE_EXISTENCE_PATTERN = re.compile(
    r"\b(?:os\.path\.)?(?:exists|isfile|isdir)\(|\.exists\(\)"
)
_PYTEST_KNOWN_GLOBALS = {
    "capsys",
    "capfd",
    "caplog",
    "monkeypatch",
    "tmp_path",
    "tmpdir",
    "pytestconfig",
    "request",
    "mocker",
}
_BUILTIN_NAMES = set(dir(builtins))


@dataclass(frozen=True)
class IntegrityFinding:
    code: str
    message: str
    path: Optional[str] = None
    line: Optional[int] = None
    severity: str = "warning"
    confidence: str = "medium"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def describe(self, project_dir: str | Path) -> str:
        """The message with its place and the line itself, so it can be corrected."""

        if not self.path:
            return self.message
        if not self.line:
            return f"{self.message} ({self.path})"
        try:
            lines = (Path(project_dir) / self.path).read_text("utf-8").splitlines()
            source = f": {lines[self.line - 1].strip()[:200]}"
        except (OSError, UnicodeDecodeError, IndexError):
            source = ""
        return f"{self.message} ({self.path}:{self.line}{source})"


def is_python_test_path(path: str | Path, *roots: str | Path) -> bool:
    """Whether ``path`` is a test file, by pytest's usual names.

    A project may name its test files differently. With ``roots``, states of the
    project that may hold the file, one also counts when it defines tests and is
    in a test folder or matches the project's own ``python_files``.
    """

    normalized = str(path).replace("\\", "/").lstrip("./")
    return bool(TEST_FILE_PATTERN.search(normalized)) or any(
        _holds_project_tests(Path(root), normalized) for root in roots
    )


_TEST_FOLDERS = frozenset({"test", "tests"})


def _holds_project_tests(root: Path, path: str) -> bool:
    from app.services.orchestration.execution.sandbox_dependencies import (
        pytest_file_patterns,
    )

    *folders, name = path.split("/")
    if not name.endswith(".py") or name == "conftest.py":
        return False
    return (
        bool(_TEST_FOLDERS.intersection(folders))
        or any(
            fnmatch.fnmatch(path if "/" in pattern else name, pattern)
            for pattern in pytest_file_patterns(root)
        )
    ) and _defines_tests(_snapshot_text(root, path) or "")


def _defines_tests(text: str) -> bool:
    """Whether pytest finds a test in this file when the file is named."""

    if "test" not in text:
        return False
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return False

    def is_test(node: ast.stmt) -> bool:
        return (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test")
            and not any("fixture" in ast.dump(item) for item in node.decorator_list)
        )

    return any(
        is_test(node)
        or (
            isinstance(node, ast.ClassDef)
            and (node.bases or node.name.startswith("Test"))
            and any(map(is_test, node.body))
        )
        for node in tree.body
    )


def is_main_guard(node: ast.AST) -> bool:
    """Whether a statement is ``if __name__ == "__main__":``."""

    from .rules.contract_python import _is_main_guard

    return _is_main_guard(node)


def python_test_files(project_dir: str | Path) -> list[str]:
    return [
        path
        for path in python_files(project_dir)
        if is_python_test_path(path, project_dir)
    ]


def python_files(project_dir: str | Path) -> list[str]:
    root = Path(project_dir)
    if not root.exists():
        return []
    results: list[str] = []
    ignored_parts = {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".agent",
    }
    for path in root.rglob("*.py"):
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        if set(rel.parts) & ignored_parts:
            continue
        results.append(str(rel).replace("\\", "/"))
    return sorted(results)


def pre_existing_python_test_files(
    project_dir: str | Path,
    change_set: Optional[dict[str, Any]],
) -> list[str]:
    added = {
        str(path).replace("\\", "/").lstrip("./")
        for path in ((change_set or {}).get("added_files") or [])
    }
    return [path for path in python_test_files(project_dir) if path not in added]


PROGRAM_SOURCE_SUFFIXES = {
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    *OTHER_PROGRAM_EXTENSIONS,
}


def is_product_source_path(path: str | Path, *roots: str | Path) -> bool:
    """Non-test source path, by the same rule as ``pre_existing_source_files``."""

    normalized = str(path).replace("\\", "/").lstrip("./")
    if is_python_test_path(normalized, *roots):
        return False
    return Path(normalized).suffix.lower() in PROGRAM_SOURCE_SUFFIXES


def pre_existing_source_files(
    project_dir: str | Path,
    change_set: Optional[dict[str, Any]],
) -> list[str]:
    """Non-test source files that already existed before this change set.

    Mirrors ``pre_existing_python_test_files``: everything in the workspace
    with a source suffix that this change set did not add. An empty result
    means the task materialized all source from scratch — there was no
    pre-existing implementation whose behavior independent evidence could
    protect.
    """

    root = Path(project_dir)
    if not root.exists():
        return []
    added = {
        str(path).replace("\\", "/").lstrip("./")
        for path in ((change_set or {}).get("added_files") or [])
    }
    ignored_parts = {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".agent",
    }
    results: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() not in PROGRAM_SOURCE_SUFFIXES:
            continue
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        if set(rel.parts) & ignored_parts:
            continue
        rel_text = str(rel).replace("\\", "/")
        if is_python_test_path(rel_text, root):
            continue
        if rel_text not in added:
            results.append(rel_text)
    return sorted(results)


_PYTHON_EXECUTABLE = re.compile(r"(?:^|/)python(?:3(?:\.\d+)?)?$")
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _is_inline_python_import_observation(command: str) -> bool:
    """GR10: a lone ``python -c`` whose program only imports and prints.

    Such a command demonstrates loadability, not behavior (Phase 10L:
    ``smoke_only`` is an import check).  The program is parsed, never run;
    any other statement (assert, raise, conditional, other call) leaves the
    command to the existing rules.
    """

    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    while tokens and _ENV_ASSIGNMENT.match(tokens[0]):
        tokens = tokens[1:]
    if len(tokens) != 3 or tokens[1] != "-c":
        return False
    if not _PYTHON_EXECUTABLE.search(tokens[0]):
        return False
    try:
        body = ast.parse(tokens[2]).body
    except (SyntaxError, ValueError):
        return False
    has_import = False
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            has_import = True
            continue
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "print"
        ):
            continue
        return False
    return has_import


def classify_verification_command(command: Optional[str]) -> CommandQuality:
    text = str(command or "").strip().lower()
    if not text:
        return "missing"

    if re.search(r"(?:^|[;&|()\n])\s*(?:echo|ls|cat|find|wc\s+-l)\b", text):
        return "insufficient"
    if re.search(r"(?:^|[;&|()\n])\s*grep\s+-q\b", text):
        return "insufficient"
    if re.search(r"(?:^|[;&|()\n])\s*test\s+-\w\b", text):
        return "smoke_only"
    if re.search(r"\bpy_compile\b|\bpython(?:3)?\s+-c\s+['\"]\s*import\b", text):
        if "unittest.main" in text and "discover" not in text:
            return "insufficient"
        return "smoke_only"
    if _is_inline_python_import_observation(str(command)):
        return "smoke_only"
    if "python -m unittest" in text or "python3 -m unittest" in text:
        return "regression_test"
    if "pytest" in text or "npm test" in text or "pnpm test" in text:
        return "regression_test"
    if "cargo test" in text or "go test" in text:
        return "regression_test"
    if (
        "npm run build" in text
        or "pnpm build" in text
        or "yarn build" in text
        or re.search(r"\btsc\b", text)
    ):
        return "behavioral"
    if re.search(r"\b(?:python3?|node)\s+\S+", text):
        return "behavioral"
    if "uv run" in text:
        return "behavioral"
    return "insufficient"


def scan_test_file_changes(
    changed_files: Iterable[str | Path],
    project_dir: str | Path,
    change_set: Optional[dict[str, Any]] = None,
) -> list[IntegrityFinding]:
    """Scan changed test files; ``change_set`` names the pre-run snapshot, if any.

    A defect the pre-run file already had in the same place is not one the
    candidate introduced and is left out. Without a snapshot, or for a file the
    snapshot does not hold, attribution is unknown and every defect is reported.
    """

    root = Path(project_dir)
    snapshot_raw = str((change_set or {}).get("snapshot_path") or "").strip()
    findings: list[IntegrityFinding] = []
    seen: set[str] = set()
    for raw_path in changed_files:
        rel_path = str(raw_path).replace("\\", "/").lstrip("./")
        if rel_path in seen or not is_python_test_path(rel_path, root):
            continue
        seen.add(rel_path)
        path = (root / rel_path).resolve()
        try:
            if not path.is_relative_to(root.resolve()):
                continue
        except ValueError:
            continue
        if not path.exists() or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = path.read_text(encoding="utf-8", errors="ignore")
        scanned = _scan_test_evidence(text, rel_path)
        before = (
            _snapshot_text(Path(snapshot_raw), rel_path)
            if scanned and snapshot_raw
            else None
        )
        known: Counter[Any] = Counter()
        for _finding, evidence in _scan_test_evidence(before or "", rel_path):
            known.update(evidence)
        for finding, evidence in scanned:
            if not evidence or evidence - known:
                findings.append(finding)
            known -= evidence
    return findings


def _marker_lines(text: str) -> Counter[tuple[str, str]]:
    """Each skip/xfail line with the definition it precedes, so a move counts."""

    lines = [line.strip() for line in text.splitlines()]
    return Counter(
        (
            line,
            next(
                (
                    later
                    for later in lines[index + 1 :]
                    if later.startswith(("def ", "async def ", "class "))
                ),
                "",
            ),
        )
        for index, line in enumerate(lines)
        if SKIP_PATTERN.search(line)
    )


def _snapshot_text(snapshot_root: Path, rel_path: str) -> Optional[str]:
    """The pre-run content of one file; None when it is absent or unreadable."""

    before = (snapshot_root / rel_path).resolve()
    if not before.is_relative_to(snapshot_root.resolve()) or not before.is_file():
        return None
    try:
        return before.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _python_definitions(tree: ast.Module) -> dict[str, ast.AST]:
    """Module functions and class methods by the name pytest reports."""

    found: dict[str, ast.AST] = {}

    def collect(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found[prefix + node.name] = node
            elif isinstance(node, ast.ClassDef):
                collect(node.body, f"{prefix}{node.name}.")

    collect(tree.body, "")
    return found


def _test_definitions(text: str) -> dict[str, str]:
    """Each test function's content, by the name pytest reports."""

    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    return {
        name: ast.dump(node)
        for name, node in _python_definitions(tree).items()
        if name.rpartition(".")[2].startswith("test")
    }


def generated_tests(
    project_dir: Path, snapshot_root: Path, paths: Iterable[str]
) -> set[tuple[str, str]]:
    """``(file, test)`` for every test the candidate added or edited."""

    generated: set[tuple[str, str]] = set()
    for path in paths:
        after = _snapshot_text(project_dir, path)
        before = _test_definitions(_snapshot_text(snapshot_root, path) or "")
        generated.update(
            (path, name)
            for name, content in _test_definitions(after or "").items()
            if before.get(name) != content
        )
    return generated


_TEST_FUNCTION_RE = re.compile(r"(?m)^\s*(?:async\s+)?def\s+(test\w*)\s*\(")


def retired_added_tests(plan: Any, project_dir: Path) -> list[str]:
    """Tests the accepted Plan wrote that the final candidate no longer has."""

    planned: dict[str, set[str]] = {}
    for step in plan or []:
        for operation in (step.get("ops") if isinstance(step, dict) else None) or []:
            path = operation.get("path") if isinstance(operation, dict) else None
            if not isinstance(path, str) or not is_python_test_path(path):
                continue
            names = planned.setdefault(path.removeprefix("./"), set())
            if operation.get("op") == "write_file":
                names.clear()
            names -= set(_TEST_FUNCTION_RE.findall(str(operation.get("old") or "")))
            for field in ("content", "new"):
                names |= set(_TEST_FUNCTION_RE.findall(str(operation.get(field) or "")))
    return sorted(
        f"{path}::{name}"
        for path, names in planned.items()
        for name in names
        - set(_TEST_FUNCTION_RE.findall(_snapshot_text(project_dir, path) or ""))
    )


def scan_python_test_text(text: str, rel_path: str) -> list[IntegrityFinding]:
    """Scan supplied Python test text without reading it from disk."""

    if not is_python_test_path(rel_path):
        return []
    return _scan_test_text(text, rel_path)


def unresolved_python_names(tree: ast.Module) -> Optional[frozenset[tuple[str, int]]]:
    """``(name, line)`` of loads that no scope of the module binds.

    P47-OPTIMIZATION-01: the compiler resolves the scopes; nothing is executed.
    None when the module does not compile. A star import or a module-level
    ``globals()``/``exec`` makes module names undecidable, so nothing is
    reported. Use before assignment is left to contained verification.
    """

    try:
        module = compile(tree, "<candidate>", "exec", dont_inherit=True, optimize=0)
    except (SyntaxError, ValueError, RecursionError):
        return None

    codes = [module]
    for code in codes:
        codes.extend(const for const in code.co_consts if isinstance(const, CodeType))
    if {"globals", "exec"}.intersection(module.co_names):
        return frozenset()
    bound = set(_BUILTIN_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            bound.update(node.names)
        elif isinstance(node, ast.ImportFrom) and node.names[0].name == "*":
            return frozenset()
    bound.update(_stored_names(module))

    unresolved: set[tuple[str, int]] = set()
    for code in codes:
        # ``co_names`` also lists attributes; it only avoids needless decoding.
        if not any(name not in bound for name in code.co_names):
            continue
        local = _stored_names(code)
        for instruction in dis.get_instructions(code):
            if instruction.opname not in {"LOAD_GLOBAL", "LOAD_NAME"}:
                continue
            name = instruction.argval
            if name in bound or name in local:
                continue
            if name.startswith("__") and name.endswith("__"):
                continue
            if instruction.positions and instruction.positions.lineno:
                unresolved.add((name, instruction.positions.lineno))
    return frozenset(unresolved)


def module_level_names(text: str) -> frozenset[str]:
    """The names a module binds itself: definitions, imports, assignments."""

    try:
        module = compile(text, "<candidate>", "exec", dont_inherit=True, optimize=0)
    except (SyntaxError, ValueError, RecursionError):
        return frozenset()
    return frozenset(_stored_names(module))


def _stored_names(code: CodeType) -> set[str]:
    return {
        instruction.argval
        for instruction in dis.get_instructions(code)
        if instruction.opname == "STORE_NAME"
    }


def undefined_test_names(
    tree: ast.Module, unresolved: frozenset[tuple[str, int]]
) -> list[tuple[str, int]]:
    """Every unresolved name load inside a test function, each node once."""

    occurrences: list[tuple[str, int]] = []
    seen: set[int] = set()
    if not unresolved:
        return occurrences
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test"):
            continue
        for child in ast.walk(node):
            if (
                isinstance(child, ast.Name)
                and isinstance(child.ctx, ast.Load)
                and id(child) not in seen
                and (child.id, child.lineno) in unresolved
                and child.id not in _PYTEST_KNOWN_GLOBALS
                and child.id not in {"self", "cls"}
            ):
                seen.add(id(child))
                occurrences.append((child.id, child.lineno))
    return occurrences


def check_test_preservation(
    change_set: Optional[dict[str, Any]],
    project_dir: str | Path,
    reported_files: Iterable[str | Path] = (),
) -> list[IntegrityFinding]:
    payload = change_set or {}
    added = [str(path) for path in payload.get("added_files") or []]
    modified = [str(path) for path in payload.get("modified_files") or []]
    deleted = [str(path) for path in payload.get("deleted_files") or []]

    snapshot = str(payload.get("snapshot_path") or "").strip()
    findings: list[IntegrityFinding] = []
    for path in deleted:
        if is_python_test_path(path, *([snapshot] if snapshot else [])):
            findings.append(
                IntegrityFinding(
                    code="test_weakened_or_removed",
                    message="An existing Python test file was deleted",
                    path=path,
                    severity="error",
                    confidence="high",
                )
            )

    findings.extend(
        scan_test_file_changes(
            [*added, *modified, *reported_files], project_dir, payload
        )
    )
    findings.extend(_scan_assertion_drops(payload, project_dir))
    return findings


def _scan_test_text(text: str, rel_path: str) -> list[IntegrityFinding]:
    return [finding for finding, _evidence in _scan_test_evidence(text, rel_path)]


def _scan_test_evidence(
    text: str, rel_path: str
) -> list[tuple[IntegrityFinding, Counter[Any]]]:
    """Each defect with what identifies it before and after a change.

    Empty evidence means the defect cannot be compared across versions.
    """

    found: list[tuple[IntegrityFinding, Counter[Any]]] = []

    def report(
        code: str,
        message: str,
        evidence: Iterable[Any] = (),
        *,
        line: Optional[int] = None,
        severity: str = "error",
        confidence: str = "high",
    ) -> None:
        found.append(
            (
                IntegrityFinding(
                    code=code,
                    message=message,
                    path=rel_path,
                    line=line,
                    severity=severity,
                    confidence=confidence,
                ),
                Counter((code, item) for item in evidence),
            )
        )

    if SKIP_PATTERN.search(text):
        report(
            "skip_added",
            "Test file contains skip or xfail markers",
            _marker_lines(text).elements(),
        )
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        report(
            "test_parse_failed",
            "Python test file could not be parsed for integrity checks",
            line=exc.lineno,
            severity="warning",
            confidence="medium",
        )
        return found

    definitions = _python_definitions(tree)

    def owner(line: int) -> str:
        return next(
            (
                name
                for name, node in definitions.items()
                if node.lineno <= line <= (node.end_lineno or node.lineno)
            ),
            "",
        )

    test_functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test")
    ]
    # A file-wide weakness is the project's own only while no test changed.
    every_test = [ast.dump(node) for node in test_functions]
    if test_functions and not ASSERT_TEXT_PATTERN.search(text):
        report(
            "import_only_verification",
            "Test file defines tests without assertions or exception checks",
            every_test,
        )
    if (
        test_functions
        and FILE_EXISTENCE_PATTERN.search(text)
        and _only_file_existence_assertions(tree)
    ):
        report(
            "file_existence_only",
            "Test assertions only verify file existence",
            every_test,
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Assert) and _is_tautological_assert(node.test):
            report(
                "tautological_assertion",
                "Test contains an assertion that cannot fail meaningfully",
                [(owner(node.lineno), ast.dump(node.test))],
                line=node.lineno,
            )
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test")
            and _has_self_derived_expected_value(node)
        ):
            report(
                "self_derived_expected_value",
                "Test computes an expected value from the same call pattern it "
                "verifies",
                [ast.dump(node)],
                line=node.lineno,
                # Comparing two equal calls is also how a test shows that
                # nothing changed; only its reader can tell.
                severity="warning",
                confidence="low",
            )

    # What is appended to a file that ends with ``unittest.main()`` lands inside
    # that block. pytest never sees it, and the other tests still pass.
    for guard in filter(is_main_guard, tree.body):
        # Its ``else`` does run under pytest.
        for node in (item for part in guard.body for item in ast.walk(part)):
            if node in test_functions:
                report(
                    "test_never_runs",
                    f'{node.name} is inside `if __name__ == "__main__":` and never '
                    "runs; it belongs before that line",
                    [ast.dump(node)],
                    line=node.lineno,
                )
    undefined: dict[str, list[int]] = {}
    for name, line in undefined_test_names(
        tree, unresolved_python_names(tree) or frozenset()
    ):
        undefined.setdefault(name, []).append(line)
    for name, lines in undefined.items():
        report(
            "undefined_test_name",
            f"Python test references an obvious undefined name: {name}",
            [(name, owner(line)) for line in lines],
            line=lines[0],
            # Python can bind the name at run time; running the test tells.
            severity="warning",
            confidence="medium",
        )
    return found


def _modified_test_files(
    change_set: dict[str, Any], snapshot_root: Path, target_root: Path
) -> Iterator[tuple[str, Path, Path]]:
    """Each changed test file by name, before and after."""

    for raw_path in change_set.get("modified_files") or []:
        rel_path = str(raw_path).replace("\\", "/").lstrip("./")
        if not is_python_test_path(rel_path, snapshot_root):
            continue
        before_path = (snapshot_root / rel_path).resolve()
        after_path = (target_root / rel_path).resolve()
        if (
            before_path.is_relative_to(snapshot_root.resolve())
            and after_path.is_relative_to(target_root.resolve())
            and before_path.is_file()
            and after_path.is_file()
        ):
            yield rel_path, before_path, after_path


def changed_original_tests(change_set: dict[str, Any], project_dir: Path) -> list[str]:
    """Tests the project already had and the candidate wrote differently or removed.

    Their result says nothing about the behavior they checked before. Whether the
    Task asked for that change is the reviewer's decision.
    """

    def tests(path: Path) -> dict[str, str]:
        try:
            tree = ast.parse(path.read_bytes())
        except (SyntaxError, ValueError):
            return {}
        return {
            node.name: ast.dump(node)
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test")
        }

    snapshot_raw = str(change_set.get("snapshot_path") or "").strip()
    if not snapshot_raw:
        return []
    snapshot = Path(snapshot_raw)
    changed = [
        f"{path}::{test}"
        for path in map(str, change_set.get("deleted_files") or [])
        if is_python_test_path(path, snapshot) and (snapshot / path).is_file()
        for test in tests(snapshot / path)
    ]
    for name, before_path, after_path in _modified_test_files(
        change_set, snapshot, project_dir
    ):
        after = tests(after_path)
        changed += [
            f"{name}::{test}"
            for test, body in tests(before_path).items()
            if after.get(test) != body
        ]
    return changed


def _scan_assertion_drops(
    change_set: dict[str, Any],
    project_dir: str | Path,
) -> list[IntegrityFinding]:
    """Tests with fewer assertions under their name than before.

    A notice for the reviewer, no verdict: a rename, a move, a merge and a helper
    look the same as a weaker test, and some weaker tests do not show up at all.
    Every such candidate is held, and the original version of the tests is run.
    """

    snapshot_raw = str(change_set.get("snapshot_path") or "").strip()
    if not snapshot_raw:
        return []
    snapshot_root = Path(snapshot_raw)
    target_root = Path(str(change_set.get("target_path") or project_dir))
    if not snapshot_root or not snapshot_root.exists():
        return []

    findings: list[IntegrityFinding] = []
    for rel_path, before_path, after_path in _modified_test_files(
        change_set, snapshot_root, target_root
    ):
        before_counts = _assertion_counts_by_test(before_path)
        after_counts = _assertion_counts_by_test(after_path)
        for test_name, before_count in sorted(before_counts.items()):
            after_count = after_counts.get(test_name, 0)
            if before_count > after_count:
                findings.append(
                    IntegrityFinding(
                        code="test_weakened_or_removed",
                        message=(
                            f"Test {test_name} has fewer assertions under its name "
                            f"({before_count} -> {after_count})"
                        ),
                        path=rel_path,
                        severity="warning",
                        confidence="low",
                    )
                )
    return findings


def _assertion_counts_by_test(path: Path) -> dict[str, int]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        text = path.read_text(encoding="utf-8", errors="ignore")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}

    counts: dict[str, int] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("test"):
            continue
        counts[node.name] = sum(
            1
            for child in ast.walk(node)
            if isinstance(child, ast.Assert) or _is_unittest_assert_call(child)
        )
    return counts


def _is_unittest_assert_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr.startswith("assert")
    )


def _has_self_derived_expected_value(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    assigned_calls: dict[str, str] = {}
    for child in ast.walk(node):
        if isinstance(child, ast.Assign) and len(child.targets) == 1:
            target = child.targets[0]
            if isinstance(target, ast.Name) and isinstance(child.value, ast.Call):
                assigned_calls[target.id] = ast.dump(
                    child.value, include_attributes=False
                )

    if len(assigned_calls) < 2:
        return False

    for child in ast.walk(node):
        if not isinstance(child, ast.Assert):
            continue
        for compare in ast.walk(child.test):
            if not (
                isinstance(compare, ast.Compare)
                and len(compare.ops) == 1
                and isinstance(compare.ops[0], (ast.Eq, ast.Is))
                and len(compare.comparators) == 1
            ):
                continue
            left_call = _comparison_call_fingerprint(compare.left, assigned_calls)
            right_call = _comparison_call_fingerprint(
                compare.comparators[0], assigned_calls
            )
            if left_call and right_call and left_call == right_call:
                return True
    return False


def _comparison_call_fingerprint(
    node: ast.AST,
    assigned_calls: dict[str, str],
) -> Optional[str]:
    if isinstance(node, ast.Name):
        return assigned_calls.get(node.id)
    if isinstance(node, ast.Call):
        return ast.dump(node, include_attributes=False)
    return None


def _only_file_existence_assertions(tree: ast.AST) -> bool:
    assertions = [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]
    if not assertions:
        return False
    return all(_contains_file_existence_call(node.test) for node in assertions)


def _contains_file_existence_call(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        func = child.func
        if isinstance(func, ast.Attribute) and func.attr in {
            "exists",
            "isfile",
            "isdir",
        }:
            return True
        if isinstance(func, ast.Name) and func.id in {"exists", "isfile", "isdir"}:
            return True
    return False


def _is_tautological_assert(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return bool(node.value) is True
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and len(node.comparators) == 1
    ):
        left = ast.dump(node.left, include_attributes=False)
        right = ast.dump(node.comparators[0], include_attributes=False)
        if left == right and isinstance(node.ops[0], (ast.Eq, ast.Is)):
            return True
        if (
            isinstance(node.left, ast.Constant)
            and isinstance(node.comparators[0], ast.Constant)
            and isinstance(node.ops[0], (ast.Eq, ast.Is))
            and node.left.value == node.comparators[0].value
        ):
            return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return False
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return any(_is_tautological_assert(value) for value in node.values)
    return False
