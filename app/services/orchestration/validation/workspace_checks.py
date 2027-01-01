"""Workspace materialization checks for orchestration validation."""

from __future__ import annotations

import ast
import re
import shlex
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from app.source_languages import OTHER_PROGRAM_EXTENSIONS

from .placeholder_policy import path_allows_placeholder_fixture_content

SOURCE_EXTENSIONS = {
    *OTHER_PROGRAM_EXTENSIONS,
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".html",
    ".css",
    ".scss",
    ".svg",
    ".sh",
}
DOC_NAMES = {"readme.md", "notes.md", "summary.md"}
ROOT_LEVEL_EXPECTED_DIRS = {
    "src",
    "tests",
    "test",
    "fixtures",
    "config",
    "docs",
    "scripts",
    "lib",
    "app",
    "spec",
    "frontend",
    "backend",
    "assets",
    "public",
    "static",
    "images",
    "img",
    "css",
    "js",
    ".github",
}
NESTED_PROJECT_STRUCTURAL_DIRS = {
    "src",
    "app",
    "public",
    "static",
    "assets",
    "frontend",
    "backend",
    "tests",
    "test",
    "docs",
    "scripts",
    "lib",
    "spec",
}


def _path_allows_fixture_placeholder_content(path: Path) -> bool:
    return path_allows_placeholder_fixture_content(path)


def _path_allows_todo_fixme_literals(path: Path) -> bool:
    lowered_name = path.name.lower()
    return "todo" in lowered_name or "fixme" in lowered_name


class _PythonStructure:
    """Scopes and stub declarations of one parsed Python source.

    Scope names give a placeholder an identity that does not depend on its line
    number or on how often the same marker text occurs in the file.
    """

    def __init__(self, tree: ast.Module) -> None:
        self.scopes: set[str] = set()
        self._scope_by_line: Dict[int, str] = {}
        self._function_bodies: Dict[str, List[ast.stmt]] = {}
        self.pass_stubs: Counter[str] = Counter()
        self.raise_stubs: Counter[str] = Counter()
        # Lines whose NotImplemented text is a complete language construct.
        self.protocol_lines: set[int] = set()
        pending: List[tuple[ast.AST, str, ast.AST]] = [(tree, "", tree)]
        while pending:
            node, scope, owner = pending.pop()
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = f"{scope}.{node.name}" if scope else node.name
                owner = node
                self.scopes.add(scope)
                if not isinstance(node, ast.ClassDef):
                    self._function_bodies[scope] = node.body
                # A parent is visited first, so the innermost scope remains.
                for line in range(node.lineno, node.end_lineno + 1):
                    self._scope_by_line[line] = scope
            if node is owner:
                self._record_stub(node, scope)
            self._record_protocol_use(node, owner)
            pending.extend(
                (child, scope, owner) for child in ast.iter_child_nodes(node)
            )

    @classmethod
    def parse(cls, content: str) -> Optional["_PythonStructure"]:
        try:
            return cls(ast.parse(content))
        except (SyntaxError, ValueError):
            return None

    def scope_at(self, line: int) -> str:
        return self._scope_by_line.get(line, "")

    def function_body(self, scope: str) -> str:
        """The statements of one function, whatever its name; ``""`` if none."""

        return "\n".join(map(ast.dump, self._function_bodies.get(scope, ())))

    def _record_protocol_use(self, node: ast.AST, owner: ast.AST) -> None:
        if _is_abstract(owner) and _raises_not_implemented(node):
            self.protocol_lines.update(range(node.lineno, node.end_lineno + 1))
        if (
            isinstance(node, ast.Return)
            and isinstance(node.value, ast.Name)
            and node.value.id == "NotImplemented"
            and re.fullmatch(r"__\w+__", getattr(owner, "name", ""))
        ):
            self.protocol_lines.add(node.lineno)

    def _record_stub(self, node: Any, scope: str) -> None:
        if _is_abstract(node) or _is_exception_declaration(node):
            return
        body = node.body
        if len(body) == 1 and isinstance(body[0], ast.Pass):
            self.pass_stubs[scope] += 1
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if ast.get_docstring(node) is not None:
                body = body[1:]
            if len(body) == 1 and _raises_not_implemented(body[0]):
                self.raise_stubs[scope] += 1


def _last_name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _is_abstract(node: ast.AST) -> bool:
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
        _last_name(decorator) == "abstractmethod" for decorator in node.decorator_list
    )


def _is_exception_declaration(node: ast.AST) -> bool:
    return isinstance(node, ast.ClassDef) and any(
        _last_name(base).endswith(("Error", "Exception", "Warning"))
        for base in node.bases
    )


def _raises_not_implemented(node: ast.AST) -> bool:
    if not isinstance(node, ast.Raise) or node.exc is None:
        return False
    raised = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    return _last_name(raised) == "NotImplementedError"


def uses_brittle_python_inline_command(command: str) -> bool:
    """Shared brittle-inline-Python detection (validator rule + bootstrap-contract normalization)."""

    raw = str(command or "").strip()
    lowered = raw.lower()
    if "python -c" not in lowered and "python3 -c" not in lowered:
        return False
    if "stdin.read(" in lowered and not re.search(r"(^|[^<>])\|([^|]|$)|<", raw):
        return True

    quote_chars = raw.count('"') + raw.count("'")
    has_nested_python_content = any(
        marker in raw
        for marker in (
            "f'",
            'f"',
            "json.dumps(",
            "assert ",
            "{",
            "}",
        )
    )
    return quote_chars >= 4 and has_nested_python_content


def extract_inline_python_dash_c_script(command: str) -> Optional[str]:
    """Return the script text from a bare `python[3] -c "<script>"` command.

    Returns ``None`` when the command is not exactly `<interpreter> -c <script>`
    (e.g. it has extra CLI arguments after the script, or fails to shell-parse),
    so callers can conservatively skip rewriting anything they cannot losslessly
    reconstruct.
    """

    raw = str(command or "").strip()
    lowered = raw.lower()
    if not lowered.startswith(("python -c", "python3 -c")):
        return None
    try:
        parts = shlex.split(raw)
    except ValueError:
        return None
    if len(parts) != 3 or parts[1] != "-c":
        return None
    return parts[2]


def iter_candidate_files(project_dir: Path, file_paths: Iterable[str]) -> List[Path]:
    candidates: List[Path] = []
    for raw_path in file_paths:
        relative = str(raw_path or "").strip().rstrip("/")
        if not relative:
            continue
        candidate = (project_dir / relative).resolve()
        if candidate.exists() and candidate.is_file():
            candidates.append(candidate)
    return candidates


def find_nested_expected_file_matches(
    project_dir: Path, file_paths: Iterable[str]
) -> Dict[str, List[str]]:
    """Look one project-folder level deeper for misplaced generated files."""

    nested_matches: Dict[str, List[str]] = {}
    expected_top_levels = {
        Path(str(raw_path or "").strip().rstrip("/")).parts[0]
        for raw_path in file_paths
        if str(raw_path or "").strip().rstrip("/")
        and len(Path(str(raw_path or "").strip().rstrip("/")).parts) > 1
    }
    top_level_dirs = (
        [
            child
            for child in project_dir.iterdir()
            if child.is_dir()
            and child.name not in ROOT_LEVEL_EXPECTED_DIRS
            and child.name not in expected_top_levels
            and not child.name.startswith(".")
        ]
        if project_dir.exists()
        else []
    )

    for raw_path in file_paths:
        relative = str(raw_path or "").strip().rstrip("/")
        if not relative:
            continue
        for candidate_root in top_level_dirs:
            nested_candidate = (candidate_root / relative).resolve()
            if nested_candidate.exists() and nested_candidate.is_file():
                nested_matches.setdefault(candidate_root.name, []).append(relative)
    return nested_matches


def _source_lines(text: str) -> List[str]:
    # Same line numbering as ``ast``; ``str.splitlines`` also splits on form feeds.
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _moved_to_other_implementation(
    old: str, new: str, baseline: _PythonStructure, current: _PythonStructure
) -> bool:
    """Whether an equal line now belongs to a different implementation."""

    if old == new or (old and old not in current.scopes):
        return False  # Same scope, or the scope was renamed around the line.
    body = baseline.function_body(old)
    if body and body == current.function_body(new):
        name = new.rpartition(".")[2]
        if re.search(rf"(?:id|attr)='{name}'", current.function_body(old)):
            return False  # Renamed unchanged, and the old name now calls it.
    # A comment at the edge of a block can change between the block and its
    # parent when a neighbouring statement changes; that is not a move.
    nested = f"{new}.".startswith(f"{old}." if old else "") or f"{old}.".startswith(
        f"{new}." if new else ""
    )
    return not nested or bool(new and new not in baseline.scopes)


def candidate_introduced_lines(
    baseline_text: str,
    current_text: str,
    *,
    baseline: Optional[_PythonStructure] = None,
    current: Optional[_PythonStructure] = None,
) -> Dict[int, str]:
    """Lines of ``current_text`` the candidate added or rewrote, by line number.

    An unchanged line belongs to the baseline. With both Python structures, an
    equal line that moved into another scope while its old scope still exists is
    also introduced: the old placeholder was removed and a different
    implementation now carries the same text.
    """

    current_lines = _source_lines(current_text)
    matcher = SequenceMatcher(
        a=_source_lines(baseline_text), b=current_lines, autojunk=False
    )
    introduced: Dict[int, str] = {}
    for tag, i1, _, j1, j2 in matcher.get_opcodes():
        for index in range(j1, j2):
            if tag == "equal":
                if baseline is None or current is None:
                    continue
                if not _moved_to_other_implementation(
                    baseline.scope_at(i1 + index - j1 + 1),
                    current.scope_at(index + 1),
                    baseline,
                    current,
                ):
                    continue
            introduced[index + 1] = current_lines[index]
    return introduced


def _has_broken_main_check(content: str) -> bool:
    # The name compared without quotes. Anything else is a syntax error, or a
    # file that only mentions ``__main__``, such as a test importing it.
    return bool(re.search(r"(?m)^\s*if\s+__name__\s*==\s*__main__\b", content))


def detect_placeholder_content(
    path: Path,
    *,
    baseline_text: Optional[str] = None,
) -> List[str]:
    """Scan the file at ``path``; see :func:`detect_placeholder_text`."""

    try:
        content = path.read_text(encoding="utf-8")
    except Exception:
        return []
    return detect_placeholder_text(path, content, baseline_text=baseline_text)


def detect_placeholder_text(
    path: Path,
    content: str,
    *,
    baseline_text: Optional[str] = None,
) -> List[str]:
    """Report incomplete implementation in ``content``.

    ``baseline_text`` is the pre-candidate content of the same file (``""`` for
    a file the candidate created). When supplied, only incompleteness the
    candidate introduced is reported. ``None`` means the baseline is unknown:
    the whole file is scanned, because absence of evidence does not prove that a
    marker already existed.

    A stub declaration is identified by its scope, so a new stub is found even
    when an identical stub was removed elsewhere, and so is an implementation
    the candidate reduced to a stub. Syntax errors always cover the whole file.
    """

    is_python = path.suffix == ".py"
    current = _PythonStructure.parse(content) if is_python else None
    baseline = (
        _PythonStructure.parse(baseline_text)
        if is_python and baseline_text is not None
        else None
    )
    if baseline_text is None:
        scanned = dict(enumerate(_source_lines(content), start=1))
    elif re.search(
        r"todo|fixme|placeholder|notimplemented|__main__|^\s*pass\s*$",
        content,
        flags=re.IGNORECASE | re.MULTILINE,
    ):
        scanned = candidate_introduced_lines(
            baseline_text, content, baseline=baseline, current=current
        )
    else:
        scanned = {}

    def report(finding: str, scopes: Iterable[str]) -> str:
        reason = f"{path.name} {finding}"
        if baseline_text is None:
            return reason
        names = sorted({scope for scope in scopes if scope})[:3]
        where = f" in {', '.join(f'`{name}`' for name in names)}" if names else ""
        return f"{reason} (introduced by this Task{where})"

    def scopes_of(lines: Iterable[int]) -> List[str]:
        return [current.scope_at(line) for line in lines] if current else []

    def introduced_stubs(kind: str) -> List[str]:
        if current is None:
            return []
        stubs = getattr(current, kind)
        if baseline is not None:
            return list(stubs - getattr(baseline, kind))
        # No baseline structure: unknown, or a baseline that did not parse.
        touched = {current.scope_at(line) for line in scanned}
        return [scope for scope in stubs if scope in touched]

    reasons: List[str] = []

    has_pass_line = re.search(r"^\s*pass\s*$", content, flags=re.MULTILINE)
    pass_stubs = introduced_stubs("pass_stubs")
    if current is not None:
        has_pass = bool(has_pass_line and pass_stubs)
    elif is_python:
        has_pass = bool(has_pass_line)
    else:
        has_pass = any(line.strip() == "pass" for line in scanned.values())
    if has_pass:
        reasons.append(report("still contains `pass` placeholders", pass_stubs))

    markers: tuple[str, ...] = ("todo", "fixme", "placeholder")
    if _path_allows_fixture_placeholder_content(path):
        markers = ()
    elif _path_allows_todo_fixme_literals(path):
        markers = ("placeholder",)
    marked = [
        number
        for number, line in scanned.items()
        if any(marker in line.lower() for marker in markers)
    ]
    if marked:
        reasons.append(
            report("still contains TODO or placeholder markers", scopes_of(marked))
        )

    unimplemented = [
        number
        for number, line in scanned.items()
        if "notimplemented" in line.lower()
        and not (current and number in current.protocol_lines)
    ]
    raise_stubs = introduced_stubs("raise_stubs")
    if unimplemented or raise_stubs:
        reasons.append(
            report(
                "still contains not-implemented markers",
                [*scopes_of(unimplemented), *raise_stubs],
            )
        )

    if _has_broken_main_check(content) and not (
        baseline_text is not None
        and _has_broken_main_check(baseline_text)
        and not any("__main__" in line for line in scanned.values())
    ):
        reasons.append(f"{path.name} has a broken Python __main__ entrypoint check")
    if is_python:
        try:
            ast.parse(content)
        except SyntaxError as exc:
            reasons.append(f"{path.name} has Python syntax errors: {exc.msg}")
    return reasons


def split_content_issue_severity(
    reasons: List[str],
) -> tuple[List[str], List[str]]:
    repairable: List[str] = []
    rejected: List[str] = []
    for reason in reasons:
        lowered = reason.lower()
        if any(
            marker in lowered
            for marker in (
                "`pass` placeholders",
                "not-implemented markers",
                "syntax errors",
                "broken python __main__",
            )
        ):
            rejected.append(reason)
        elif "todo or placeholder markers" in lowered:
            repairable.append(reason)
        else:
            rejected.append(reason)
    return repairable, rejected


def core_expected_files(plan: List[Dict[str, Any]]) -> List[str]:
    files: List[str] = []
    seen = set()
    for step in plan:
        for raw_path in step.get("expected_files", []) or []:
            path_text = str(raw_path or "").strip()
            if (
                not path_text
                or path_text.endswith("/")
                or path_text.lower() in DOC_NAMES
            ):
                continue
            if Path(path_text).suffix.lower() not in SOURCE_EXTENSIONS:
                continue
            if path_text not in seen:
                seen.add(path_text)
                files.append(path_text)
    return files


def assess_plan_workspace_compatibility(
    *,
    project_dir: Path,
    plan: List[Dict[str, Any]],
    completed_step_count: int = 0,
    completed_step_results: List[Any] | None = None,
) -> Dict[str, Any]:
    """Check whether a saved plan's completed portion still matches the current workspace."""

    if completed_step_count <= 0:
        return {
            "compatible": True,
            "completed_step_count": completed_step_count,
            "expected_core_count": 0,
            "matched_core_count": 0,
            "nested_match_count": 0,
            "workspace_source_count": 0,
            "expected_core_files": [],
            "matched_core_files": [],
            "nested_matches": {},
        }

    scoped_plan = plan[:completed_step_count]
    # Checkpoints persist the cursor and step results, but not the resulting
    # source contents. A successful step with a persisted empty files_changed
    # list establishes that it left no source mutation to carry forward. A
    # changed path, missing field, failed result, or missing result does not
    # establish continuity; workspace identity is not a content receipt.
    mutation_reasons: list[str] = []
    if completed_step_results is not None:
        results = completed_step_results
        if completed_step_count > len(results):
            mutation_reasons.append("completed_step_results_missing")
        for index, step in enumerate(scoped_plan):
            if not isinstance(step, dict):
                mutation_reasons.append(f"step_{index + 1}_evidence_invalid")
                continue
            result = results[index] if index < len(results) else None
            if result is None:
                continue
            if isinstance(result, dict):
                result_status = result.get("status")
                has_changed_files = "files_changed" in result
                changed_files = result.get("files_changed")
            else:
                result_status = getattr(result, "status", None)
                has_changed_files = hasattr(result, "files_changed")
                changed_files = getattr(result, "files_changed", None)
            if result_status != "success":
                mutation_reasons.append(f"step_{index + 1}_result_not_successful")
            elif not has_changed_files or changed_files is None:
                mutation_reasons.append(f"step_{index + 1}_mutation_evidence_missing")
            elif changed_files:
                mutation_reasons.append(f"step_{index + 1}_source_continuity_unproven")
    if mutation_reasons:
        return {
            "compatible": False,
            "disposition": "checkpoint_incompatible_source_continuity_unproven",
            "reason": "completed_step_source_state_not_persisted",
            "completed_step_count": completed_step_count,
            "source_continuity_proven": False,
            "unproven_steps": mutation_reasons[:20],
            "expected_core_files": [],
            "matched_core_files": [],
            "nested_matches": {},
        }
    expected_core_files = core_expected_files(scoped_plan)
    candidate_files = iter_candidate_files(project_dir, expected_core_files)
    nested_matches = find_nested_expected_file_matches(project_dir, expected_core_files)

    project_dir = project_dir.resolve()
    workspace_source_files = [
        path
        for path in project_dir.rglob("*")
        if path.is_file()
        and path.suffix.lower() in SOURCE_EXTENSIONS
        and not any(
            part in {"node_modules", "__pycache__", ".openclaw", ".agent"}
            for part in path.relative_to(project_dir).parts
        )
    ]
    nested_match_count = sum(len(matches) for matches in nested_matches.values())
    expected_count = len(expected_core_files)
    matched_count = len(candidate_files)
    compatible = not (
        workspace_source_files
        and expected_count > 0
        and matched_count == 0
        and nested_match_count == 0
    )

    return {
        "compatible": compatible,
        "completed_step_count": completed_step_count,
        "expected_core_count": expected_count,
        "matched_core_count": matched_count,
        "nested_match_count": nested_match_count,
        "workspace_source_count": len(workspace_source_files),
        "expected_core_files": expected_core_files[:20],
        "matched_core_files": [
            str(path.relative_to(project_dir)) for path in candidate_files[:20]
        ],
        "nested_matches": {key: value[:10] for key, value in nested_matches.items()},
    }
