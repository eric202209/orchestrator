"""The Debug Repair request.

The attempt changed the project, its tests ran, and some fail.  The model sees
the whole Task, every captured failure, the failing tests, and the definitions
that were changed or that the failure ran through, as they are now.  It answers
with operations.  What may be changed is decided and enforced elsewhere; the
request only says it once.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from app.services.orchestration.diagnostics.debug_feedback import (
    DebugFeedbackEnvelope,
    DebugRepairPromptBuildResult,
    _failing_test_location,
    _model_visible_workspace_relative_paths,
    _pytest_failures,
    _workspace_relative_path,
    render_baseline_comparison,
    render_failure_ownership,
    render_test_retirement_rule,
)
from app.services.orchestration.execution.structured_op_repair import (
    AttemptAppendedTest,
)
from app.services.orchestration.planning.orientation_import_facts import is_test_path
from app.services.orchestration.planning.planner import fits_provider_request
from app.services.orchestration.planning.prompt_contracts import (
    MAX_TASK_CHARS,
    task_as_written,
)
from app.services.orchestration.planning.source_materialization import (
    REGION_ORIGIN_PLAN_TARGET,
    SourceRegionPick,
    project_source_regions,
)

_SOURCE_BYTES = 12_000
_MAX_DEFINITION_LINES = 90
_WINDOW = 20
_UNLOCATED = 200
_CONTEXT = "bounded_execution_debug_repair_changed_file_context"
_LOCATION = re.compile(
    r'File "([^"]+)", line (\d+)|^([\w./-]+\.\w+):(\d+):', re.MULTILINE
)
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


class _Module:
    """One current file and its definitions."""

    def __init__(self, path: Path) -> None:
        self.lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        self.definitions: list[tuple[int, int, Any]] = []
        self.imports: list[int] = []
        try:
            tree = ast.parse("\n".join(self.lines)) if path.suffix == ".py" else None
        except (SyntaxError, ValueError):
            tree = None
        for node in ast.walk(tree) if tree else ():
            if isinstance(node, _DEFINITIONS):
                first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                self.definitions.append((first, node.end_lineno or first, node))
        for node in tree.body if tree else ():
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self.imports.extend(range(node.lineno, (node.end_lineno or 0) + 1))

    def around(self, first: int, last: int) -> tuple[int, ...]:
        """The function these lines are in, or the lines around them."""

        holders = [
            (start, end)
            for start, end, node in self.definitions
            if start <= first
            and last <= end
            and not isinstance(node, ast.ClassDef)
            and end - start < _MAX_DEFINITION_LINES
        ]
        if holders:
            # A nested function is understood with the one it is defined in.
            start, end = min(holders)
            return tuple(range(start, end + 1))
        last = min(last, first + _MAX_DEFINITION_LINES)
        return tuple(
            range(max(1, first - _WINDOW), min(len(self.lines), last + _WINDOW) + 1)
        )

    def named(self, names: set[str]) -> list[tuple[int, ...]]:
        """The definitions with one of ``names``, unless they are very long."""

        return [
            tuple(range(start, end + 1))
            for start, end, node in self.definitions
            if node.name in names and end - start < _MAX_DEFINITION_LINES
        ]

    def used_by(self, shown: Iterable[int]) -> list[tuple[int, ...]]:
        """Fixtures and helpers of this file that the functions at ``shown`` name."""

        shown = set(shown)
        names: set[str] = set()
        for start, _, node in self.definitions:
            if start in shown and not isinstance(node, ast.ClassDef):
                names |= {
                    item.arg for item in ast.walk(node) if isinstance(item, ast.arg)
                }
                names |= {
                    item.id for item in ast.walk(node) if isinstance(item, ast.Name)
                }
        return [
            tuple(range(start, end + 1))
            for start, end, node in self.definitions
            if node.name in names
            and start not in shown
            and end - start < _MAX_DEFINITION_LINES
        ]


def _written_ranges(
    lines: list[str], path: str, operations: Iterable[Mapping[str, Any]]
) -> list[tuple[int, int]]:
    """Where the text this attempt wrote to ``path`` is in the file now."""

    text = "\n".join(lines) + "\n"
    ranges = []
    for operation in operations:
        if str(operation.get("path") or "").removeprefix("./") != path:
            continue
        written = str(operation.get("new") or operation.get("content") or "").strip(
            "\n"
        )
        start = text.find(written) if written.strip() else -1
        if start < 0:
            continue
        first = text.count("\n", 0, start) + 1
        kept = str(operation.get("old") or "").strip("\n").split("\n")
        mine = written.split("\n")
        # The unchanged lines around a replacement are not part of the change.
        while len(mine) > 1 and kept and mine[0] == kept[0]:
            mine, kept, first = mine[1:], kept[1:], first + 1
        while len(mine) > 1 and kept and mine[-1] == kept[-1]:
            mine, kept = mine[:-1], kept[:-1]
        ranges.append((first, first + len(mine) - 1))
    return ranges


def _picks(
    root: Path,
    envelope: DebugFeedbackEnvelope,
    operations: list[Mapping[str, Any]],
    changed: list[str],
) -> tuple[list[SourceRegionPick], int]:
    """Regions to show, the indispensable ones first, and how many those are."""

    modules: dict[str, _Module] = {}

    def module(path: str) -> Optional[_Module]:
        target = (root / path).resolve()
        if path not in modules and target.is_relative_to(root) and target.is_file():
            modules[path] = _Module(target)
        return modules.get(path)

    first: list[tuple[str, tuple[int, ...]]] = []
    then: list[tuple[str, tuple[int, ...]]] = []
    failures = _pytest_failures(envelope.pytest_excerpt)
    explained: set[str] = set()
    for failure in failures:
        located = _failing_test_location(failure, root)
        if not located or not (test := module(located[0])):
            continue
        region = test.around(located[1], located[1])
        # Many tests often fail with one error: one of them shows it.
        error = next((text for _, text in failure.lines if text[0] == "E"), "")
        (then if error in explained else first).append((located[0], region))
        explained.add(error)
        then.extend((located[0], used) for used in test.used_by(region))
    for path in changed:
        source = module(path)
        if source is None:
            continue
        ranges = _written_ranges(source.lines, path, operations)
        regions = [(path, source.around(start, end)) for start, end in ranges]
        is_test = is_test_path(path)
        (then if is_test else first).extend(regions)
        if regions:
            then.append((path, tuple(source.imports)))
    # What the error itself names: "_render() got an unexpected keyword argument".
    reported = {
        word
        for failure in failures
        for _, text in failure.lines
        if text[0] in "E>"
        for word in re.findall(r"[A-Za-z_]\w{2,}", text)
    }
    for path in changed:
        if source := module(path):
            first.extend((path, region) for region in source.named(reported))
    locations = [location for failure in failures for location in failure.locations]
    if not failures:
        # A program or a build that failed, the innermost place first.
        output = f"{envelope.stdout_excerpt}\n{envelope.stderr_excerpt}"
        locations = [
            (match[1] or match[3], int(match[2] or match[4]))
            for match in _LOCATION.finditer(output)
        ][::-1]
    for raw_path, line in locations:
        path = _workspace_relative_path(raw_path, root)
        if path and (source := module(path)):
            then.append((path, source.around(line, line)))
    located = {path for path, region in [*first, *then] if region}
    for path in changed:
        # Nothing says where to look: a file to be corrected is still shown.
        if path not in located and (source := module(path)):
            then.append((path, tuple(range(1, len(source.lines) + 1))[:_UNLOCATED]))
    ordered = [item for item in dict.fromkeys(first) if item[1]]
    count = len(ordered)
    ordered += [item for item in dict.fromkeys(then) if item[1] and item not in ordered]
    return [
        SourceRegionPick(
            path=path, label="", origin=REGION_ORIGIN_PLAN_TARGET, lines=lines
        )
        for path, lines in ordered
    ], count


def _permissions(
    sources: list[str],
    created: list[str],
    appended: Mapping[str, AttemptAppendedTest],
    deleted: list[str],
) -> str:
    lines = [f"- {path}" for path in sources]
    lines += [f"- {path}: the tests you wrote" for path in created]
    lines += [
        f"- {path}: only what you added, from line {test.first_appended_line} on; "
        "imports it needs go there too"
        for path, test in appended.items()
    ]
    text = "## WHAT YOU MAY CHANGE\n" + "\n".join(lines or ["- (nothing)"])
    text += "\nEverything else stays as it is, above all the project's own tests."
    if deleted:
        text += " Deleted on purpose, not to be recreated: " + ", ".join(deleted) + "."
    return text


_ANSWER = """## ANSWER
Answer with ONLY a JSON array that holds one object:
[{"diagnosis": "...", "repair_type": "ops_fix", "ops": [{"op": "replace_in_file", "path": "...", "old": "...", "new": "..."}]}]
- `diagnosis` comes first, at most 800 characters: for each failing test, what the Task and the shown code say the result must be, and so whether the code or the test is wrong.
- Correct the code when it does not do what the Task says. Correct your own test when it expects something that neither the Task nor the existing behaviour gives. Never remove, rename or skip a test, or make it check less.
- `old` is copied exactly from the current source above, only the few lines around the change, and occurs once in the file. Use several small replacements rather than one large one.
- {"op": "append_file", "path": ..., "content": ...} adds to the end of a source file; {"op": "write_file", "path": ..., "content": ...} creates a new one.
- Keep existing functions and their signatures. Correct every failure listed, and change nothing else.
"""

_OWN_CHECK = """- Add `"verification_command": "python -m pytest -q <test file>"` to the object: the check to run after the correction.
"""


def build_change_repair_prompt(
    envelope: DebugFeedbackEnvelope, **facts: Any
) -> DebugRepairPromptBuildResult:
    """The one repair request of a failed change; ``facts`` as ``_build`` takes them.

    A long Task leaves less room for source, never the other way round.
    """

    for source_bytes in (_SOURCE_BYTES, _SOURCE_BYTES // 2, _SOURCE_BYTES // 4):
        result = _build(envelope, source_bytes=source_bytes, **facts)
        if fits_provider_request(result.prompt):
            break
    return result


def _build(
    envelope: DebugFeedbackEnvelope,
    *,
    task_description: str,
    accepted_operations: Iterable[Mapping[str, Any]] = (),
    editable_source_paths: Iterable[str] = (),
    authorized_generated_test_paths: Iterable[str] = (),
    appended_tests: Optional[Mapping[str, AttemptAppendedTest]] = None,
    deleted_source_paths: Iterable[str] = (),
    retirable_tests: Iterable[str] = (),
    step_owns_verification: bool = True,
    evidence: str = "",
    source_bytes: int,
) -> DebugRepairPromptBuildResult:
    root = Path(envelope.workspace_path or ".").resolve()
    operations = [
        item for item in accepted_operations or () if isinstance(item, Mapping)
    ]
    appended = dict(appended_tests or {})
    sources = list(dict.fromkeys(editable_source_paths or ()))
    created = [
        path
        for path in dict.fromkeys(authorized_generated_test_paths or ())
        if path not in appended
    ]
    picks, needed = _picks(root, envelope, operations, [*sources, *created, *appended])
    records, _ = project_source_regions(
        root,
        picks,
        workspace_identity=str(root),
        budget_bytes=source_bytes,
        priority_picks=needed,
    )
    shown = [item for item in records if item.content is not None]
    complete = [
        item.relative_path
        for item in shown
        if not item.truncated and len(item.spans) < 2
    ]
    source = "\n".join(
        f"### {item.relative_path} "
        + ("(the complete file)" if item.relative_path in complete else "(parts)")
        + f"\n{item.content}"
        for item in shown
    )
    failures = envelope.pytest_excerpt or "\n".join(
        part for part in (envelope.stdout_excerpt, envelope.stderr_excerpt) if part
    )
    reasons = "\n".join(
        reason for reason in envelope.validator_reasons[:8] if reason not in failures
    )
    refused = (
        envelope.failure_phase == "step_validation"
        and envelope.failure_class
        in {"completion_validation_failed", "source_step_validation"}
    )
    task = str(task_description or "").strip()
    parts = [
        "You changed a software project for the Task below. "
        + (
            "A check refused the change."
            if refused
            else "Its tests were run and failed."
        )
        + " Correct the change.",
        f"## TASK\n{task_as_written(task)}",
        f"## FAILURES\n{envelope.failed_command}\n"
        + _model_visible_workspace_relative_paths(failures, envelope)
        + (f"\n{reasons}" if reasons else ""),
        render_failure_ownership(
            envelope,
            created_test_paths=created,
            appended_tests=appended,
            accepted_operations=operations,
        ),
        render_baseline_comparison(envelope),
        evidence,
        "## CURRENT SOURCE\nThe files as they are now, with your change. "
        "`... [truncated]` stands for lines that are left out; it is not part of the "
        f"file.\n{source}",
        _permissions(sources, created, appended, list(deleted_source_paths)),
        render_test_retirement_rule(retirable_tests),
        _ANSWER + ("" if step_owns_verification else _OWN_CHECK),
    ]
    return DebugRepairPromptBuildResult(
        prompt="\n\n".join(part.strip() for part in parts if part and part.strip()),
        metadata={
            f"{_CONTEXT}_present": bool(shown),
            f"{_CONTEXT}_paths": [item.relative_path for item in shown],
            f"{_CONTEXT}_complete_paths": complete,
            f"{_CONTEXT}_chars": len(source),
            "bounded_execution_debug_repair_task_contract_present": bool(task),
            "bounded_execution_debug_repair_task_contract_truncated": (
                len(task) > MAX_TASK_CHARS
            ),
        },
    )
