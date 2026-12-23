"""Verification integrity checks for task completion."""

from __future__ import annotations

import ast
import builtins
import dis
import hashlib
import re
import shlex
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import CodeType
from typing import Any, Iterable, Literal, Optional

CommandQuality = Literal[
    "behavioral", "regression_test", "smoke_only", "insufficient", "missing"
]

TEST_FILE_PATTERN = re.compile(r"(^|/)(test_[^/]+|[^/]+_test)\.py$")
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


@dataclass(frozen=True)
class ValidationEvidence:
    command: Optional[str] = None
    command_quality: CommandQuality = "missing"
    stdout_fingerprint: Optional[str] = None
    stderr_fingerprint: Optional[str] = None
    integrity_findings: list[IntegrityFinding] = field(default_factory=list)
    promotion_blockers: list[str] = field(default_factory=list)
    verification_insufficient: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["integrity_findings"] = [
            finding.to_dict() for finding in self.integrity_findings
        ]
        return payload


def output_fingerprint(text: str) -> str:
    normalized = "\n".join(line.rstrip() for line in str(text or "").splitlines())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def capture_baseline_result(
    *,
    command: str,
    returncode: Optional[int],
    stdout: str = "",
    stderr: str = "",
) -> dict[str, Any]:
    return {
        "command": str(command or ""),
        "returncode": returncode,
        "stdout_fingerprint": output_fingerprint(stdout),
        "stderr_fingerprint": output_fingerprint(stderr),
        "stdout_preview": str(stdout or "")[:500],
        "stderr_preview": str(stderr or "")[:500],
    }


def compare_baseline(
    before: Optional[dict[str, Any]],
    after: Optional[dict[str, Any]],
    policy: str = "pass_fail_transition",
) -> dict[str, Any]:
    if not before or not after:
        return {
            "policy": policy,
            "status": "missing",
            "passed": False,
            "reason": "before/after baseline evidence is incomplete",
        }
    before_code = before.get("returncode")
    after_code = after.get("returncode")
    if policy == "pass_fail_transition":
        passed = before_code not in (0, "0", None) and after_code in (0, "0")
        return {
            "policy": policy,
            "status": "passed" if passed else "failed",
            "passed": passed,
            "reason": (
                "failing command passed after repair"
                if passed
                else "command did not show a fail-to-pass transition"
            ),
            "before": before,
            "after": after,
        }
    if policy == "exact_match":
        passed = (
            before.get("stdout_fingerprint") == after.get("stdout_fingerprint")
            and before.get("stderr_fingerprint") == after.get("stderr_fingerprint")
            and before_code == after_code
        )
        return {
            "policy": policy,
            "status": "passed" if passed else "failed",
            "passed": passed,
            "reason": (
                "output fingerprints match"
                if passed
                else "output fingerprints changed unexpectedly"
            ),
            "before": before,
            "after": after,
        }
    return {
        "policy": policy,
        "status": "unsupported",
        "passed": False,
        "reason": f"unsupported baseline comparison policy: {policy}",
        "before": before,
        "after": after,
    }


def is_python_test_path(path: str | Path) -> bool:
    normalized = str(path).replace("\\", "/").lstrip("./")
    return bool(TEST_FILE_PATTERN.search(normalized))


def python_test_files(project_dir: str | Path) -> list[str]:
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
        rel_text = str(rel).replace("\\", "/")
        if is_python_test_path(rel_text):
            results.append(rel_text)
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


_PRE_EXISTING_SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx"}


def is_product_source_path(path: str | Path) -> bool:
    """Non-test source path, by the same rule as ``pre_existing_source_files``."""

    normalized = str(path).replace("\\", "/").lstrip("./")
    if is_python_test_path(normalized):
        return False
    return Path(normalized).suffix.lower() in _PRE_EXISTING_SOURCE_SUFFIXES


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
        if path.suffix.lower() not in _PRE_EXISTING_SOURCE_SUFFIXES:
            continue
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        if set(rel.parts) & ignored_parts:
            continue
        rel_text = str(rel).replace("\\", "/")
        if is_python_test_path(rel_text):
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
    """Scan changed test files; ``change_set`` names the pre-run snapshot, if any."""

    root = Path(project_dir)
    snapshot_raw = str((change_set or {}).get("snapshot_path") or "").strip()
    findings: list[IntegrityFinding] = []
    seen: set[str] = set()
    for raw_path in changed_files:
        rel_path = str(raw_path).replace("\\", "/").lstrip("./")
        if rel_path in seen or not is_python_test_path(rel_path):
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
        file_findings = _scan_test_text(text, rel_path)
        if any(item.code == "skip_added" for item in file_findings) and snapshot_raw:
            # A marker the project already had is not one the candidate added.
            before = _skip_marker_lines(Path(snapshot_raw), rel_path)
            if not _marker_lines(text) - before:
                file_findings = [
                    item for item in file_findings if item.code != "skip_added"
                ]
        findings.extend(file_findings)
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


def _skip_marker_lines(snapshot_root: Path, rel_path: str) -> Counter[tuple[str, str]]:
    """Marker lines of the pre-run file; none when it is absent or unreadable."""

    before = (snapshot_root / rel_path).resolve()
    if not before.is_relative_to(snapshot_root.resolve()) or not before.is_file():
        return Counter()
    try:
        return _marker_lines(before.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        return Counter()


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
) -> list[IntegrityFinding]:
    payload = change_set or {}
    added = [str(path) for path in payload.get("added_files") or []]
    modified = [str(path) for path in payload.get("modified_files") or []]
    deleted = [str(path) for path in payload.get("deleted_files") or []]

    findings: list[IntegrityFinding] = []
    for path in deleted:
        if is_python_test_path(path):
            findings.append(
                IntegrityFinding(
                    code="test_weakened_or_removed",
                    message="Repair deleted an existing Python test file",
                    path=path,
                    severity="error",
                    confidence="high",
                )
            )

    findings.extend(scan_test_file_changes([*added, *modified], project_dir, payload))
    findings.extend(_scan_assertion_drops(payload, project_dir))
    return findings


def _scan_test_text(text: str, rel_path: str) -> list[IntegrityFinding]:
    findings: list[IntegrityFinding] = []
    if SKIP_PATTERN.search(text):
        findings.append(
            IntegrityFinding(
                code="skip_added",
                message="Test file contains skip or xfail markers",
                path=rel_path,
                severity="error",
                confidence="high",
            )
        )

    has_assertion_text = bool(ASSERT_TEXT_PATTERN.search(text))
    has_file_existence = bool(FILE_EXISTENCE_PATTERN.search(text))
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return findings + [
            IntegrityFinding(
                code="test_parse_failed",
                message="Python test file could not be parsed for integrity checks",
                path=rel_path,
                line=exc.lineno,
                severity="warning",
                confidence="medium",
            )
        ]

    test_functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test")
    ]
    if test_functions and not has_assertion_text:
        findings.append(
            IntegrityFinding(
                code="import_only_verification",
                message="Test file defines tests without assertions or exception checks",
                path=rel_path,
                severity="error",
                confidence="high",
            )
        )
    if test_functions and has_file_existence and _only_file_existence_assertions(tree):
        findings.append(
            IntegrityFinding(
                code="file_existence_only",
                message="Test assertions only verify file existence",
                path=rel_path,
                severity="error",
                confidence="high",
            )
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            if _is_tautological_assert(node.test):
                findings.append(
                    IntegrityFinding(
                        code="tautological_assertion",
                        message="Test contains an assertion that cannot fail meaningfully",
                        path=rel_path,
                        line=node.lineno,
                        severity="error",
                        confidence="high",
                    )
                )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test") and _has_self_derived_expected_value(node):
                findings.append(
                    IntegrityFinding(
                        code="self_derived_expected_value",
                        message=(
                            "Test computes an expected value from the same call "
                            "pattern it verifies"
                        ),
                        path=rel_path,
                        line=node.lineno,
                        severity="error",
                        confidence="high",
                    )
                )
    findings.extend(_undefined_test_name_findings(tree, rel_path))
    return findings


def _undefined_test_name_findings(
    tree: ast.Module, rel_path: str
) -> list[IntegrityFinding]:
    findings: list[IntegrityFinding] = []
    seen: set[str] = set()
    unresolved = unresolved_python_names(tree) or frozenset()
    for name, line in undefined_test_names(tree, unresolved):
        if name in seen:
            continue
        seen.add(name)
        findings.append(
            IntegrityFinding(
                code="undefined_test_name",
                message=f"Python test references an obvious undefined name: {name}",
                path=rel_path,
                line=line,
                severity="error",
                confidence="high",
            )
        )
    return findings


def _scan_assertion_drops(
    change_set: dict[str, Any],
    project_dir: str | Path,
) -> list[IntegrityFinding]:
    snapshot_raw = str(change_set.get("snapshot_path") or "").strip()
    if not snapshot_raw:
        return []
    snapshot_root = Path(snapshot_raw)
    target_root = Path(str(change_set.get("target_path") or project_dir))
    if not snapshot_root or not snapshot_root.exists():
        return []

    findings: list[IntegrityFinding] = []
    for raw_path in change_set.get("modified_files") or []:
        rel_path = str(raw_path).replace("\\", "/").lstrip("./")
        if not is_python_test_path(rel_path):
            continue
        before_path = (snapshot_root / rel_path).resolve()
        after_path = (target_root / rel_path).resolve()
        try:
            if not before_path.is_relative_to(snapshot_root.resolve()):
                continue
            if not after_path.is_relative_to(target_root.resolve()):
                continue
        except ValueError:
            continue
        if not before_path.is_file() or not after_path.is_file():
            continue

        before_counts = _assertion_counts_by_test(before_path)
        after_counts = _assertion_counts_by_test(after_path)
        for test_name, before_count in sorted(before_counts.items()):
            after_count = after_counts.get(test_name, 0)
            if before_count > after_count:
                findings.append(
                    IntegrityFinding(
                        code="test_weakened_or_removed",
                        message=(
                            f"Test {test_name} has fewer assertions after repair "
                            f"({before_count} -> {after_count})"
                        ),
                        path=rel_path,
                        severity="error",
                        confidence="high",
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
