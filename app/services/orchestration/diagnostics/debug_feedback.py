"""Phase 7F debug feedback envelope helpers.

These helpers capture execution/completion failures as structured evidence.
They do not decide retry policy or execute repair; orchestration callers remain
responsible for those control decisions.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy.orm import Session

from app.models import LogEntry
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.execution.sandbox_dependencies import DEPENDENCY_DIR
from app.services.orchestration.execution.structured_op_repair import (
    AttemptAppendedTest,
    normalize_replacement_ops,
    replace_in_attempt_appended_test,
)
from app.services.orchestration.execution.step_support import (
    is_runnable_shell_command_fix,
)
from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.state.persistence import append_orchestration_event
from app.services.orchestration.planning.direct_import_grounding import (
    direct_first_party_imports,
)
from app.services.orchestration.planning.orientation_import_facts import (
    is_import_fact_source,
    is_test_path,
)
from app.services.orchestration.validation.path_authority import (
    GrantClass,
    GrantProvenance,
    PathAuthorityError,
    TrustClass,
    classify_trust,
    declare,
    observe,
)
from app.services.workspace.path_display import render_workspace_path_for_prompt

ELIGIBLE_DEBUG_FAILURE_CLASSES = frozenset(
    {
        "pytest_failure",
        "import_error",
        "module_not_found",
        "runtime_assertion_failure",
        "completion_validation_failed",
        "missing_dependency",
        "syntax_error",
        "source_step_validation",
    }
)

_SOURCE_REPAIR_FAILURE_CLASSES = ELIGIBLE_DEBUG_FAILURE_CLASSES - {"missing_dependency"}

_DEBUG_SOURCE_CONTRACT_MAX_CHARS = 1100
_SOURCE_STEP_EXCERPT_MAX_FILES = 4
_SOURCE_STEP_EXCERPT_PER_FILE_CHARS = 900
_SOURCE_STEP_EXCERPT_TOTAL_CHARS = 2600
_BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_MAX_FILES = 3
_BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_PER_FILE_CHARS = 1200
_BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_MAX_CHARS = 3000
# P43-REPAIR-01: a traceback-implicated file whose failure spans several
# frames may show the call chain within these larger, still fixed, bounds.
_BOUNDED_DEBUG_REPAIR_CALL_CHAIN_PER_FILE_CHARS = 2400
_BOUNDED_DEBUG_REPAIR_CALL_CHAIN_MAX_CHARS = 5000
_BOUNDED_DEBUG_REPAIR_TASK_CONTRACT_MAX_CHARS = 1200
_BOUNDED_DEBUG_REPAIR_FAILURE_EXCERPT_MAX_CHARS = 1800
_BOUNDED_DEBUG_REPAIR_DIAGNOSIS_MAX_CHARS = 1200
_PYTEST_EXCERPT_MAX_CHARS = 1200
_PYTEST_SECTION_RE = re.compile(r"=+ (?:(FAILURES|ERRORS)|.+) =+$")
_PYTEST_RECORD_RE = re.compile(r"_+ (.*[A-Za-z0-9].*) _+$")
# A count may have two words: "158 subtests passed".
_PYTEST_TOTALS_RE = re.compile(r"=* ?((?:\d+ [a-z]+(?: [a-z]+)*(?:, )?)+) in [\d.]+s\b")
_FAILURE_LOCATION_RE = re.compile(
    r"((?:[A-Za-z]:)?[^\s:'\"]+\.py)(?::|\", line )(\d+)\b"
)
BOUNDED_DEBUG_REPAIR_SUPPORTED_SHAPES = (
    "object: fix_type in {code_fix, command_fix, ops_fix} "
    "with expected_files, verification, or ops",
    "list: exactly one object with command and verification_command, or "
    "one source ops_fix object (verification_command only when the accepted "
    "step has no check of its own)",
)

_CANNOT_IMPORT_FROM_FILE_RE = re.compile(
    r"cannot import name '([A-Za-z_][A-Za-z0-9_]*)' from '([A-Za-z_][A-Za-z0-9_.]*)'"
    r"(?: \(([^)]+\.py)\))?",
    flags=re.IGNORECASE,
)


@dataclass
class DebugFeedbackEnvelope:
    """Structured runtime failure evidence for bounded debug repair."""

    task_execution_id: Optional[int]
    task_id: int
    step_index: Optional[int]
    failure_phase: str
    failed_command: str = ""
    return_code: Optional[int] = None
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    pytest_excerpt: str = ""
    validator_reasons: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    expected_files: list[str] = field(default_factory=list)
    workspace_path: str = ""
    failure_class: str = "unknown"
    schema_version: int = 1
    baseline_comparison: Optional[dict[str, Any]] = None

    @property
    def eligible_for_debug_repair(self) -> bool:
        return self.failure_class in ELIGIBLE_DEBUG_FAILURE_CLASSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "task_execution_id": self.task_execution_id,
            "task_id": self.task_id,
            "step_index": self.step_index,
            "failure_phase": self.failure_phase,
            "failed_command": self.failed_command,
            "return_code": self.return_code,
            "stdout_excerpt": self.stdout_excerpt,
            "stderr_excerpt": self.stderr_excerpt,
            "pytest_excerpt": self.pytest_excerpt,
            "validator_reasons": list(self.validator_reasons),
            "changed_files": list(self.changed_files),
            "expected_files": list(self.expected_files),
            "workspace_path": self.workspace_path,
            "failure_class": self.failure_class,
            "eligible_for_debug_repair": self.eligible_for_debug_repair,
            **(
                {"baseline_comparison": dict(self.baseline_comparison)}
                if self.baseline_comparison is not None
                else {}
            ),
        }


@dataclass(frozen=True)
class DebugRepairNormalizationResult:
    """Phase 7F repair normalization outcome with rejection observability."""

    payload: Optional[dict[str, Any]]
    rejection_reason: Optional[str]
    parsed_shape: dict[str, Any]


@dataclass(frozen=True)
class DebugRepairPromptBuildResult:
    """Bounded debug repair prompt plus non-sensitive build metadata."""

    prompt: str
    metadata: dict[str, Any] = field(default_factory=dict)


def _excerpt(value: Any, max_chars: int = 1200) -> str:
    text = str(value or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


@dataclass
class _PytestFailure:
    """One failure or error block of pytest output.

    ``lines`` holds ``(priority, text)`` in output order; priority 0 lines are
    the innermost and the first captured location.
    """

    name: str
    lines: list[tuple[int, str]] = field(default_factory=list)

    @property
    def locations(self) -> list[tuple[str, int]]:
        return [
            (match.group(1), int(match.group(2)))
            for _priority, text in self.lines
            if (match := _location_line(text))
        ]


def _location_line(text: str) -> Optional[re.Match[str]]:
    stripped = text.strip()
    match = _FAILURE_LOCATION_RE.search(stripped)
    if match and stripped[: match.start()] in {"", 'File "'}:
        return match
    return None


def _pytest_failures(text: str) -> list[_PytestFailure]:
    """Failure blocks of pytest output, or of an excerpt rendered from it.

    Only pytest's own failure lines are kept: the failing statement (``>``, or
    the line under a location), ``E`` lines and locations.  Nothing is inferred
    for a block whose output was cut.
    """

    failures: list[_PytestFailure] = []
    in_section = False
    current: Optional[_PytestFailure] = None
    statement_lines = 0
    for raw in str(text or "").splitlines():
        line = raw.rstrip()[:240]
        section = _PYTEST_SECTION_RE.match(line)
        if section:
            in_section, current = bool(section.group(1)), None
            continue
        header = _PYTEST_RECORD_RE.match(raw.rstrip()) if in_section else None
        if header:
            current = _PytestFailure(header.group(1)[:200])
            failures.append(current)
            statement_lines = 0
        elif re.match(r"-+ Captured ", line):
            current = None
        elif current is None:
            continue
        elif re.match(r"E\s", line):
            if line[1:].strip():
                first = not any(text[0] == "E" for _, text in current.lines)
                current.lines.append((1 if first else 3, line))
            statement_lines = 0
        elif line.startswith(">"):
            current.lines.append((2, line))
            statement_lines = 3
        elif _location_line(line):
            current.lines.append((4, line))
            # Short and native tracebacks print the statement below it.
            statement_lines = 1 if re.search(r"\bin \S", line) else 0
        elif line.strip() and not line.strip(" ^~"):
            continue
        elif line.strip() and statement_lines:
            current.lines.append((3, line))
            statement_lines -= 1
        else:
            statement_lines = 0
    for failure in failures:
        located = [i for i, (_, t) in enumerate(failure.lines) if _location_line(t)]
        for index in {*located[:1], *located[-1:]}:
            failure.lines[index] = (0, failure.lines[index][1])
    return failures


def failure_reports(output: str) -> dict[str, tuple[str, ...]]:
    """What each failed test reported, by name; no name that occurs twice."""

    failures = _pytest_failures(output)
    names = [failure.name for failure in failures]
    return {
        failure.name: report
        for failure in failures
        if names.count(failure.name) == 1
        and (report := tuple(t for _, t in failure.lines if t.startswith("E")))
    }


def _pytest_failure_excerpt(*outputs: str) -> str:
    """Every captured pytest failure within the excerpt limit, else ``""``.

    Identity and location of each failure are placed before any detail, then
    the limit is filled by detail priority across all failures.  A closing note
    says when the output or this excerpt is incomplete.
    """

    captured: list[_PytestFailure] = []
    reported: Optional[int] = None
    for output in outputs:
        for failure in _pytest_failures(output):
            # stdout and stderr usually carry the same output, sometimes cut.
            for index, known in enumerate(captured):
                shared = min(len(known.locations), len(failure.locations))
                if (
                    known.name == failure.name
                    and known.locations[:shared] == failure.locations[:shared]
                ):
                    captured[index] = max(known, failure, key=lambda f: len(f.lines))
                    break
            else:
                captured.append(failure)
        totals = pytest_totals(output)
        if totals is not None:
            failed = totals.get("failed", 0) + totals.get("error", 0)
            reported = max(reported or 0, failed)
    if not captured:
        return ""
    note = ""
    if reported is None:
        note = (
            "[captured output ends before the pytest totals; "
            "other failures may be missing]"
        )
    elif reported > len(captured):
        note = f"[{len(captured)} of {reported} reported failures captured]"

    opening = "= FAILURES ="
    hidden_reserve = len("\n[0000 more captured failures not shown]")
    remaining = _PYTEST_EXCERPT_MAX_CHARS - len(opening) - len(note) - 1
    remaining -= hidden_reserve
    chosen: list[set[int]] = []
    for failure in captured:
        identity = {i for i, (priority, _) in enumerate(failure.lines) if not priority}
        size = len(f"\n_ {failure.name} _") + sum(
            len(failure.lines[i][1]) + 1 for i in identity
        )
        if size > remaining:
            break
        remaining -= size
        chosen.append(identity)
    details = sorted(
        (priority, index, position)
        for index, failure in enumerate(captured[: len(chosen)])
        for position, (priority, _text) in enumerate(failure.lines)
        if priority
    )
    for _priority, index, position in details:
        size = len(captured[index].lines[position][1]) + 1
        if size <= remaining:
            remaining -= size
            chosen[index].add(position)
    rendered = [opening]
    for failure, positions in zip(captured, chosen):
        rendered.append(f"_ {failure.name} _")
        rendered.extend(failure.lines[i][1] for i in sorted(positions))
    if len(chosen) < len(captured):
        rendered.append(
            f"[{len(captured) - len(chosen)} more captured failures not shown]"
        )
    if note:
        rendered.append(note)
    return "\n".join(rendered)


def _first_pytest_excerpt(text: str) -> str:
    """Line-based excerpt for output without pytest failure blocks."""

    lines = str(text or "").splitlines()
    selected: list[str] = []
    markers = (
        "failed",
        "error",
        "assert",
        "traceback",
        "expected",
        "received",
        "no module named",
        "module not found",
    )
    for line in lines:
        lowered = line.lower()
        if any(marker in lowered for marker in markers):
            selected.append(line[:240])
        if len(selected) >= 12:
            break
    return _excerpt("\n".join(selected), 1200)


def classify_debug_failure(
    *,
    failed_command: str = "",
    stdout: str = "",
    stderr: str = "",
    validator_reasons: Optional[Iterable[str]] = None,
    return_code: Optional[int] = None,
) -> str:
    """Map runtime evidence to the Phase 7F eligible failure taxonomy."""

    reasons = "\n".join(str(reason or "") for reason in (validator_reasons or []))
    combined = "\n".join(
        part
        for part in [failed_command, stdout, stderr, reasons, str(return_code or "")]
        if str(part or "").strip()
    ).lower()
    if not combined:
        return "unknown"

    if _is_source_step_validation_failure(reasons):
        return "source_step_validation"
    if "syntaxerror" in combined or "syntax error" in combined:
        return "syntax_error"
    if "modulenotfounderror" in combined or "no module named" in combined:
        return "module_not_found"
    if "importerror" in combined or "cannot import name" in combined:
        return "import_error"
    if (
        "command not found" in combined
        or "not found" in combined
        and any(tool in combined for tool in ("pytest", "jest", "vitest", "mocha"))
        or "cannot find module" in combined
    ):
        return "missing_dependency"
    if (
        "step verification command failed" in combined
        or "completion verification command failed" in combined
        or "enoent:" in combined
        or "no such file or directory" in combined
    ):
        return "completion_validation_failed"
    if "pytest" in combined and (
        " failed" in combined
        or " failures" in combined
        or "failed tests" in combined
        or "== fail" in combined
        or "test session starts" in combined
        or "assertionerror" in combined
        or re.search(r"\bassert\b", combined)
    ):
        return "pytest_failure"
    if "assertionerror" in combined or re.search(r"\bassert\b", combined):
        return "runtime_assertion_failure"
    if "completion_validation_failed" in combined or (
        "completion" in combined and "validation" in combined
    ):
        return "completion_validation_failed"
    return "unknown"


_OBSERVED_FAILURE_LIMIT = 20


def pytest_totals(output: str) -> Optional[dict[str, int]]:
    """The counts of pytest's closing line; None when the output has none."""

    totals = None
    for line in str(output or "").splitlines():
        match = _PYTEST_TOTALS_RE.match(line)
        if match:
            totals = {
                name.removesuffix("s") if name == "errors" else name: int(number)
                for number, name in re.findall(r"(\d+) ([a-z]+(?: [a-z]+)*)", match[1])
            }
    return totals


def observed_pytest_failures(output: str) -> dict[str, Any]:
    """P48-ARCH-05-R1: the failures one pytest run reported, as observed.

    ``failures`` lists each failure block's file (its first, outermost
    location; ``""`` when the block shows none), test name and exception type
    (its first ``E`` line), at most 20; ``failure_count`` is the failed + error
    total of pytest's own totals line, or None when the output has none (cut,
    or not pytest). Nothing is inferred from the exit code.
    """

    failures: list[dict[str, str]] = []
    for failure in _pytest_failures(output):
        first_error = next(
            (text[1:].strip() for _p, text in failure.lines if text[:1] == "E"), ""
        )
        error = re.match(r"[A-Za-z_][\w.]*", first_error)
        locations = failure.locations
        item = {
            "file": locations[0][0] if locations else "",
            "test": failure.name,
            "error": error.group(0) if error else "",
        }
        if item not in failures:
            failures.append(item)
    totals = pytest_totals(output)
    count = None if totals is None else totals.get("failed", 0) + totals.get("error", 0)
    return {"failures": failures[:_OBSERVED_FAILURE_LIMIT], "failure_count": count}


def observed_pytest_case_count(output: str) -> Optional[int]:
    """Number of cases in pytest's final totals line, when observable."""

    outcomes = ("passed", "failed", "error", "skipped", "deselected", "xfailed")
    totals = pytest_totals(output) or {}
    counts = [totals[name] for name in (*outcomes, "xpassed") if name in totals]
    return sum(counts) if counts else None


def accepted_baseline_admission(
    orchestration_state: Any,
    *,
    task_execution_id: Optional[int],
    accepted_plan_identity: Optional[str],
) -> Optional[Mapping[str, Any]]:
    """The baseline admission record of the Plan this execution runs, or None.

    Only the accepted Plan verdict's own record, produced for this
    TaskExecution and this accepted Plan identity, is returned; anything from
    another attempt, Plan or an unchecked admission is not evidence here.
    """

    verdict = getattr(orchestration_state, "last_plan_validation", None)
    if not isinstance(verdict, Mapping) or verdict.get("status") not in {
        "accepted",
        "warning",
    }:
        return None
    record = (verdict.get("details") or {}).get("baseline_verification_admission")
    if (
        not isinstance(record, Mapping)
        or record.get("status") != "checked"
        or task_execution_id is None
        or record.get("task_execution_id") != task_execution_id
        or not accepted_plan_identity
        or record.get("accepted_plan_identity") != accepted_plan_identity
    ):
        return None
    return record


def render_baseline_comparison(envelope: "DebugFeedbackEnvelope") -> str:
    comparison = envelope.baseline_comparison or {}
    relation = comparison.get("relation")

    def tests(rows: Iterable[Any]) -> str:
        shown = [
            f"{file}::{test} ({error or 'no exception line'})"
            for file, test, error in rows
        ]
        return ", ".join(shown[:5]) + (" ..." if len(shown) > 5 else "") or "none"

    text = {
        "baseline_passed": "it passed then, so this failure appeared after the "
        "Task's changes.",
        "same_failures": "it failed then with the same failing tests and "
        f"exception types: {tests(comparison.get('failures') or [])}.",
        "changed_failures": "it failed then too, but differently. New: "
        f"{tests(comparison.get('new') or [])}. No longer failing: "
        f"{tests(comparison.get('resolved') or [])}.",
        "indeterminate": "it failed then too; whether this is the same failure "
        "could not be established.",
    }.get(str(relation))
    alike = comparison.get("added_failing_alike") or []
    unaffected = (
        "Added tests that report exactly the same failure when the Task's source "
        f"changes are left out: {', '.join(alike[:5])}. Either the changes do not "
        "reach what they test, or they expect something else of behaviour the "
        "project already had; the reported actual value shows that behaviour.\n"
        if alike
        else ""
    )
    if text is None:
        return unaffected
    return unaffected + (
        "Baseline comparison (this command on the unchanged repository before "
        f"the Task's changes): {text} A failure that already existed may be the "
        "one the Task must fix; it does not make the check optional.\n"
    )


_PYTEST_FRAME_RE = re.compile(r"^([^\s:][^:]*\.py):\d+: in ")
_PYTEST_EXCEPTION_RE = re.compile(r"^E\s+[A-Za-z_][\w.]*(?::|$)")
_IMPORT_ERROR = " ImportError: "
_MISSING_MODULE_RE = re.compile(
    r"^E\s+ModuleNotFoundError: No module named '([A-Za-z_][\w.]*)'"
)


# Errors with which a test reports a result other than the one it expected.
TEST_DISAGREEMENT_ERRORS = frozenset({"AssertionError", "assert", "Failed"})
_COLLECTION_FAILURE_RE = re.compile(
    r"(?m)^ERROR \S+\.py(?: - .*)?$|errors? during collection"
    r"|^ImportError while loading conftest"
)


@dataclass(frozen=True)
class RepairProgress:
    """How far one failed pytest run got."""

    collected: bool
    failing: frozenset[str] = frozenset()
    # Failing tests that broke before any expectation was checked; None when
    # the output does not show every failure.
    unreached: Optional[frozenset[str]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "collected": self.collected,
            "failing": sorted(self.failing),
            "unreached": None if self.unreached is None else sorted(self.unreached),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RepairProgress":
        unreached = value.get("unreached")
        return cls(
            bool(value.get("collected")),
            frozenset(value.get("failing") or ()),
            None if unreached is None else frozenset(unreached),
        )

    def improves_on(self, earlier: Optional["RepairProgress"]) -> bool:
        """Collection now works, fewer tests fail, or more reach their check.

        In that order, so every improvement is strict and cannot repeat.
        """

        if earlier is None or not self.collected:
            return False
        if not earlier.collected or self.failing < earlier.failing:
            return True
        return (
            self.failing == earlier.failing
            and self.unreached is not None
            and earlier.unreached is not None
            and self.unreached < earlier.unreached
        )


def repair_progress(output: str) -> Optional[RepairProgress]:
    """The progress one failed pytest run shows; None when its list is partial."""

    text = str(output or "")
    if _COLLECTION_FAILURE_RE.search(text):
        return RepairProgress(collected=False)
    names = frozenset(re.findall(r"(?m)^(?:FAILED|ERROR) (\S+::\S+)", text))
    observed = observed_pytest_failures(text)
    failures, count = observed["failures"], observed["failure_count"]
    if not names or count != len(names):
        return None
    unreached = None
    if len(failures) == count and all(item["file"] for item in failures):
        unreached = frozenset(
            f"{item['file']}::{item['test']}"
            for item in failures
            if item["error"] not in TEST_DISAGREEMENT_ERRORS
        )
    return RepairProgress(True, names, unreached)


_UNKNOWN_PYTEST_OPTIONS_RE = re.compile(
    r"(?m)^\S.*: error: unrecognized arguments: (.+)$"
)


def _configures_pytest_options(baseline_root: Path, names: list[str]) -> bool:
    text = ""
    for name in ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"):
        try:
            text += (baseline_root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
    return bool(names) and all(name in text for name in names)


def unavailable_baseline_modules(output: str, baseline_root: Path) -> list[str]:
    """Modules the unchanged project imports and the Sandbox does not have.

    P47-PORTABILITY-02: such a collection error is a property of the
    verification environment, whichever candidate is being checked. Every
    reported exception must be a ``ModuleNotFoundError`` raised from a file
    that already imports the module in ``baseline_root``, for a module with no
    file or directory of its name there, or an ``ImportError`` inside an
    installed package. Anything else returns ``[]``: an
    import the candidate added, or any other error, stays a candidate finding.
    """

    options = _UNKNOWN_PYTEST_OPTIONS_RE.search(str(output or ""))
    if options:
        # The project's own pytest configuration needs a plugin.
        names = [item.partition("=")[0] for item in options.group(1).split()]
        names = [item for item in names if item.startswith("-")]
        return names if _configures_pytest_options(baseline_root, names) else []
    modules: list[str] = []
    frame = ""
    for line in str(output or "").splitlines():
        location = _PYTEST_FRAME_RE.match(line)
        if location:
            frame = location.group(1)
        if not _PYTEST_EXCEPTION_RE.match(line):
            continue
        missing = _MISSING_MODULE_RE.match(line)
        if missing is None:
            parts = Path(frame).parts
            if len(parts) > 1 and parts[0] == DEPENDENCY_DIR and _IMPORT_ERROR in line:
                # The installed package itself does not load in the Sandbox.
                name = parts[1].removesuffix(".py")
                if name not in modules:
                    modules.append(name)
                continue
            return []
        module = missing.group(1).partition(".")[0]
        relative = Path(frame)
        if not frame or relative.is_absolute() or ".." in relative.parts:
            return []
        if relative.parts[0] == DEPENDENCY_DIR:
            # An installed dependency needs a module the Sandbox cannot provide.
            if module not in modules:
                modules.append(module)
            continue
        try:
            source = (baseline_root / relative).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return []
        if not re.search(rf"(?m)^\s*(?:import|from)\s+{module}\b", source):
            return []
        if any(
            path.name in {module, f"{module}.py"} for path in baseline_root.rglob("*")
        ):
            return []
        if module not in modules:
            modules.append(module)
    return modules


def _is_source_step_validation_failure(reasons: str) -> bool:
    lowered = str(reasons or "").lower()
    if not lowered:
        return False
    source_markers = (
        ".py still contains not-implemented markers",
        "not-implemented markers",
        "verification is too weak for implementation-heavy work",
        "weak verification for implementation-heavy work",
    )
    return any(marker in lowered for marker in source_markers)


def build_debug_feedback_envelope(
    *,
    task_execution_id: Optional[int],
    task_id: int,
    step_index: Optional[int],
    failure_phase: str,
    failed_command: str = "",
    return_code: Optional[int] = None,
    stdout: str = "",
    stderr: str = "",
    validator_reasons: Optional[Iterable[str]] = None,
    changed_files: Optional[Iterable[str]] = None,
    expected_files: Optional[Iterable[str]] = None,
    workspace_path: Any = "",
    verification_refusal: Optional[Mapping[str, Any]] = None,
    baseline_comparison: Optional[Mapping[str, Any]] = None,
) -> DebugFeedbackEnvelope:
    """Build the envelope; a typed verification refusal decides the class.

    P44-CORE-01: a verification that never started is not a source defect,
    whatever its message says, so its class is never one of
    ``ELIGIBLE_DEBUG_FAILURE_CLASSES``. ``baseline_comparison`` is the one
    recorded with the failed run; it never changes the class or eligibility.
    """

    reasons = [str(reason) for reason in (validator_reasons or []) if str(reason)]
    stdout_excerpt = _excerpt(stdout)
    stderr_excerpt = _excerpt(stderr)
    combined_output = "\n".join(part for part in [stdout, stderr, *reasons] if part)
    failure_excerpt = _pytest_failure_excerpt(stdout, stderr)
    return DebugFeedbackEnvelope(
        task_execution_id=task_execution_id,
        task_id=task_id,
        step_index=step_index,
        failure_phase=failure_phase,
        failed_command=str(failed_command or ""),
        return_code=return_code,
        stdout_excerpt=stdout_excerpt,
        stderr_excerpt=stderr_excerpt,
        pytest_excerpt=failure_excerpt or _first_pytest_excerpt(combined_output),
        validator_reasons=reasons[:10],
        changed_files=[str(path) for path in (changed_files or []) if str(path)][:20],
        expected_files=[str(path) for path in (expected_files or []) if str(path)][:20],
        workspace_path=str(workspace_path or ""),
        failure_class=(
            f"verification_refused_{verification_refusal.get('refusal_class')}"
            if verification_refusal
            else classify_debug_failure(
                failed_command=failed_command,
                stdout=stdout_excerpt,
                # The start of a long run shows no failure at all.
                stderr=f"{stderr_excerpt}\n{failure_excerpt}",
                validator_reasons=reasons,
                return_code=return_code,
            )
        ),
        baseline_comparison=(
            None
            if verification_refusal or not baseline_comparison
            else dict(baseline_comparison)
        ),
    )


def persist_debug_feedback_envelope(
    *,
    db: Session,
    session_id: int,
    task_id: int,
    session_instance_id: Optional[str],
    project_dir: Any,
    envelope: DebugFeedbackEnvelope,
    parent_event_id: Optional[str] = None,
    evidence_capsule: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    """Store debug feedback in LogEntry metadata and the event journal."""

    payload = envelope.to_dict()
    metadata = {
        "event_type": EventType.DEBUG_FEEDBACK_CAPTURED,
        "debug_feedback_captured": True,
        "debug_failure_class": envelope.failure_class,
        "debug_repair_used": False,
        "debug_repair_attempted": False,
        "debug_feedback_envelope": payload,
        "task_execution_id": envelope.task_execution_id,
        "task_id": task_id,
        "evidence_chars_total": (
            getattr(evidence_capsule, "total_chars", 0) if evidence_capsule else 0
        ),
        "evidence_files_inspected": (
            getattr(evidence_capsule, "files_inspected", []) if evidence_capsule else []
        ),
        "evidence_matched_lines": (
            getattr(evidence_capsule, "matched_line_count", 0)
            if evidence_capsule
            else 0
        ),
        "evidence_capsule_used": evidence_capsule is not None
        and not getattr(evidence_capsule, "is_empty", lambda: True)(),
    }
    db.add(
        LogEntry(
            session_id=session_id,
            task_id=task_id,
            task_execution_id=envelope.task_execution_id,
            level="WARN",
            message=(
                "[ORCHESTRATION] Debug feedback captured "
                f"({envelope.failure_phase}:{envelope.failure_class})"
            ),
            log_metadata=json.dumps(metadata),
            session_instance_id=session_instance_id,
        )
    )
    db.flush()

    try:
        return append_orchestration_event(
            project_dir=project_dir,
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.DEBUG_FEEDBACK_CAPTURED,
            parent_event_id=parent_event_id,
            details={
                **metadata,
                "phase": (
                    "completion"
                    if envelope.failure_phase.startswith("completion")
                    else "execution"
                ),
                "eligible_for_debug_repair": envelope.eligible_for_debug_repair,
            },
        )
    except Exception:
        return None


def build_bounded_debug_repair_prompt(
    envelope: DebugFeedbackEnvelope,
    evidence_capsule: Optional[Any] = None,
    *,
    source_edit_context: bool = False,
    candidate_repair: Optional[Any] = None,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> str:
    """Render the bounded Phase 7F debug repair prompt body."""

    return build_bounded_debug_repair_prompt_with_metadata(
        envelope,
        evidence_capsule,
        source_edit_context=source_edit_context,
        candidate_repair=candidate_repair,
        authorized_generated_test_paths=authorized_generated_test_paths,
    ).prompt


def build_bounded_debug_repair_prompt_with_metadata(
    envelope: DebugFeedbackEnvelope,
    evidence_capsule: Optional[Any] = None,
    *,
    source_edit_context: bool = False,
    candidate_repair: Optional[Any] = None,
    prior_source_paths: Optional[Iterable[str]] = None,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
    appended_tests: Optional[Mapping[str, AttemptAppendedTest]] = None,
    task_description: Optional[str] = None,
    accepted_operations: Optional[Iterable[Mapping[str, Any]]] = None,
    step_owns_verification: bool = False,
    editable_source_paths: Optional[Iterable[str]] = None,
    deleted_source_paths: Iterable[str] = (),
    retirable_tests: Iterable[str] = (),
) -> DebugRepairPromptBuildResult:
    """Render the bounded debug repair prompt with source/API metadata.

    ``editable_source_paths`` (P51-CORE-02) is the accepted Plan's editable
    source from ``debug_repair_editable_source_paths``; other implicated source
    stays visible but is labelled read-only.  ``deleted_source_paths`` are the
    operator-deleted files, which are never offered for recreation.

    ``task_description`` is the accepted Task text of the running execution.
    It is rendered as behavioral context only and grants no authority.
    ``accepted_operations`` only locate changed regions of truncated files.
    ``appended_tests`` are the authorized test paths where only the text this
    attempt appended may be repaired.
    ``step_owns_verification``: a source or test repair reruns the accepted
    step's own checks, so the answer carries no verification command.
    """

    workspace = "current Runtime Workspace"
    example_verification = (
        ""
        if step_owns_verification
        else ',"verification_command":"python3 -m pytest -q"'
    )
    zero_test_collect_only = _is_zero_test_collect_only_failure(envelope)
    missing_module_rule = _missing_module_rule(envelope, deleted_source_paths)
    excerpts = {
        "stdout_excerpt": _model_visible_workspace_relative_paths(
            envelope.stdout_excerpt, envelope
        ),
        "stderr_excerpt": _model_visible_workspace_relative_paths(
            envelope.stderr_excerpt, envelope
        ),
        "pytest_excerpt": _model_visible_workspace_relative_paths(
            envelope.pytest_excerpt, envelope
        ),
    }
    evidence_section = ""
    if evidence_capsule is not None:
        from app.services.orchestration.diagnostics.evidence_capsule import (
            render_evidence_section,
        )

        rendered = render_evidence_section(evidence_capsule)
        if rendered:
            evidence_section = f"\n{rendered}\n"
    source_excerpt_section = build_source_step_validation_excerpt_section(envelope)
    source_contract = build_debug_source_contract(
        envelope,
        evidence_capsule,
        prior_source_paths=prior_source_paths,
        authorized_generated_test_paths=authorized_generated_test_paths,
        editable_source_paths=editable_source_paths,
        deleted_source_paths=deleted_source_paths,
    )
    source_api_contract, source_api_metadata = (
        build_debug_source_api_contract_context_block(
            envelope,
            source_edit_context=source_edit_context,
            candidate_repair=candidate_repair,
        )
    )
    changed_file_context, changed_file_context_metadata = (
        build_bounded_debug_repair_changed_file_context(
            envelope,
            prior_source_paths=prior_source_paths,
            allowed_generated_test_paths=authorized_generated_test_paths,
            appended_test_paths=appended_tests or (),
            accepted_operations=accepted_operations,
            read_only_unless_in=editable_source_paths,
        )
    )
    task_contract, task_contract_metadata = task_contract_section(task_description)
    source_contract_section = f"\n{source_contract}\n" if source_contract else ""
    source_api_contract_section = (
        f"\n{source_api_contract}\n" if source_api_contract else ""
    )
    changed_file_context_section = (
        f"\n{changed_file_context}\n" if changed_file_context else ""
    )
    generated_test_paths = [
        path
        for path in _normalized_generated_test_paths(authorized_generated_test_paths)
        if path not in (appended_tests or {})
    ]
    test_repair = bool(generated_test_paths or appended_tests)
    failure_ownership_section = render_failure_ownership(
        envelope,
        created_test_paths=generated_test_paths,
        appended_tests=appended_tests,
        accepted_operations=accepted_operations,
    )
    if captured_failures_are_visible(envelope, changed_file_context_metadata):
        # The failing tests are shown as current source below; a raw copy of
        # the pytest output would repeat them.
        excerpts = {
            key: value
            for key, value in excerpts.items()
            if key == "pytest_excerpt" or not _pytest_failures(value)
        }
    generated_test_contract_section = render_appended_test_contract(appended_tests)
    if generated_test_paths:
        generated_test_contract_section += (
            "\nAuthorized generated-test repair contract:\n"
            "- The following exact test path(s) were created by this Task Execution "
            "under the accepted Plan and are conditionally repairable before publication:\n"
            + "".join(f"  - {path}\n" for path in generated_test_paths)
            + "- Modify only those exact paths, using replace_in_file with current visible text.\n"
            "- Existing baseline tests, protected acceptance files, and every other test path remain immutable.\n"
            "- Do not remove, rename or skip tests, or remove assertions.\n"
            "- This contract grants no authority to create, delete, or modify any other file.\n"
        )
    generated_test_contract_section += render_test_retirement_rule(retirable_tests)
    structured_source_repair = _structured_source_repair_applies(
        envelope,
        source_edit_context=source_edit_context,
        prior_source_paths=prior_source_paths,
        test_repair=test_repair,
    )
    source_ops_contract_section = ""
    if structured_source_repair:
        source_ops_contract_section = (
            "\nSource-context structured repair contract:\n"
            "- For this source-context failure, return repair_type/fix_type ops_fix with an ops array.\n"
            "- Use structured write_file, append_file, or replace_in_file operations for file changes.\n"
            "- write_file and append_file operations must include content, not new.\n"
            "- replace_in_file operations must include old and new.\n"
            + (
                "- For source_step_validation, prefer write_file with complete grounded file content when replacing function bodies or when exact current old text is not visible.\n"
                if envelope.failure_class == "source_step_validation" or not test_repair
                else ""
            )
            + "- Use replace_in_file only when old is copied exactly from a visible current source excerpt.\n"
            + (
                "- Never infer replace_in_file.old signatures from tests.\n"
                if test_repair
                else "- Never infer replace_in_file.old signatures from tests; tests are not current source text.\n"
            )
            + "- Preserve imports and existing public function/class signatures from source excerpts.\n"
            "- Do not use command_fix for source file changes; command_fix is only for verifier/command-only repairs.\n"
            "- Do not use shell commands, heredocs, cat > file, sed, or python -c to mutate files.\n"
            "- Any shell strings must be runnable shell strings, not prose instructions.\n"
            "- Do not use heredoc rewrites.\n"
            + (
                "- Minimal valid repair example:\n"
                '  {"diagnosis":"...","repair_type":"ops_fix","ops":[{"op":"replace_in_file","path":"...","old":"exact current text","new":"replacement"}]'
                + example_verification
                + "}\n"
                if test_repair
                else "- Minimal valid source repair example:\n"
                '  {"diagnosis":"...","repair_type":"ops_fix","ops":[{"op":"write_file","path":"src/...","content":"complete file content"}]'
                + example_verification
                + "}\n"
            )
        )
    if structured_source_repair:
        if zero_test_collect_only:
            source_rule_11 = (
                "11. Zero tests were collected. The command must create a non-empty "
                "test_*.py file containing a def test_* function and at least one "
                "assertion or target-package import; include that path in "
                "expected_files. An empty file or touch command is invalid. "
                f"{missing_module_rule}\n"
            )
        else:
            source_rule_11 = f"11. {missing_module_rule}\n"
        ops_fields = (
            "and an ops array"
            if step_owns_verification
            else "an ops array, and verification_command"
        )
        rules_section = (
            "Rules:\n"
            "1. Output exactly one JSON array containing one repair object.\n"
            f"2. The repair object must include diagnosis, then repair_type or fix_type set to ops_fix, {ops_fields}.\n"
            "3. ops must contain structured replace_in_file, write_file, or append_file operations.\n"
            "4. write_file/append_file use content; replace_in_file uses old and new.\n"
            f"5. {render_repair_verification_rule(step_owns_verification)}\n"
            "6. Keep the fix atomic; do not rewrite unrelated files.\n"
            "7. Use relative paths only; no absolute paths, `..`, or `~`.\n"
            f"8. Commands execute from the workspace root ({workspace}). Do not cd into the workspace root or any path containing vault/projects; you are already there.\n"
            "9. Do not bypass validators, workspace boundaries, or verification.\n"
            "10. Do not request additional retries or describe policy.\n"
            f"{source_rule_11}"
            "12. If a function whose definition appears in the source excerpts above raises NotImplementedError, implement its body only. Do not change its parameter list, annotations, return annotation, or call convention.\n"
        )
    else:
        zero_test_rule = ""
        if zero_test_collect_only:
            zero_test_rule = (
                "11. Zero tests were collected. The command must create a non-empty "
                "test_*.py file containing a def test_* function and at least one "
                "assertion or target-package import; include that path in "
                "expected_files. An empty file or touch command is invalid.\n"
            )
        _no_src_sig_rule_num = 12 if zero_test_collect_only else 11
        _no_src_sig_rule = (
            f"{_no_src_sig_rule_num}. If a function whose definition appears in the source "
            "excerpts above raises NotImplementedError, implement its body only. Do not change "
            "its parameter list, annotations, return annotation, or call convention.\n"
        )
        rules_section = (
            "Rules:\n"
            "1. Output exactly one JSON array containing one command_fix step object.\n"
            "2. The step object must include diagnosis, title, command, and verification_command.\n"
            "3. command and verification_command must be runnable shell strings, not prose instructions.\n"
            "4. Keep the fix atomic; do not rewrite unrelated files.\n"
            "5. Do not use heredoc rewrites; keep file changes minimal and command-driven.\n"
            "6. Use relative paths only; no absolute paths, `..`, or `~`.\n"
            f"7. Commands execute from the workspace root ({workspace}). Do not cd into the workspace root or any path containing vault/projects; you are already there.\n"
            "8. Do not bypass validators, workspace boundaries, or verification.\n"
            "9. Do not request additional retries or describe policy.\n"
            f"10. {missing_module_rule}\n"
            f"{zero_test_rule}"
            f"{_no_src_sig_rule}"
        )
    prompt = (
        "Return a bare JSON array of one minimal debug repair step. "
        "Do not return prose, markdown, comments, or fenced code outside the JSON.\n\n"
        f"Workspace scope: {workspace}\n"
        f"Failure class: {envelope.failure_class}\n"
        f"Failed command: {envelope.failed_command or '(none recorded)'}\n"
        f"Return code: {envelope.return_code}\n"
        f"{task_contract}"
        "Validator reasons:\n"
        f"{json.dumps(envelope.validator_reasons[:8], ensure_ascii=True)}\n"
        "Failure excerpts:\n"
        f"{_render_bounded_failure_excerpts(excerpts)}\n"
        f"{failure_ownership_section}"
        f"{render_baseline_comparison(envelope)}"
        f"{source_excerpt_section}\n"
        f"{evidence_section}\n"
        f"{source_contract_section}"
        f"{source_ops_contract_section}"
        f"{source_api_contract_section}"
        f"{changed_file_context_section}"
        f"{generated_test_contract_section}"
        f"{render_diagnosis_contract(test_repair=test_repair)}"
        f"{rules_section}"
    )
    return DebugRepairPromptBuildResult(
        prompt=prompt,
        metadata={
            **source_api_metadata,
            **changed_file_context_metadata,
            **task_contract_metadata,
        },
    )


def render_appended_test_contract(
    appended_tests: Optional[Mapping[str, AttemptAppendedTest]],
) -> str:
    """Say which lines of an existing test file this repair may change."""

    if not appended_tests:
        return ""
    return (
        "\nAttempt-appended test repair contract:\n"
        "- This Task Execution appended tests to these existing test file(s). Only "
        "the appended lines are repairable:\n"
        + "".join(
            f"  - {path}: line {test.first_appended_line} to the end of the file\n"
            for path, test in appended_tests.items()
        )
        + "- Every earlier line is a protected baseline test and is immutable.\n"
        "- Use replace_in_file with exact current appended text that occurs only once "
        "in the whole file. Never use write_file or append_file on these paths.\n"
        "- A wrong input or a wrong expectation inside the appended tests may be "
        "corrected. A missing import or helper may be added under a new name. "
        "Do not remove, rename or skip tests, remove assertions, or weaken what "
        "a test requires.\n"
    )


def render_test_retirement_rule(retirable_tests: Iterable[str]) -> str:
    """When this repair may remove a test the attempt itself added."""

    names = sorted(retirable_tests)
    if not names:
        return ""
    return (
        "\nTests added by this attempt that still fail after an earlier repair:\n"
        + "".join(f"  - {name}\n" for name in names)
        + "- Work out from the Task requirements what each should expect, then "
        "correct the implementation or the test.\n"
        "- Only if the requirements do not determine what such a test checks, "
        "remove that whole test function with replace_in_file and an empty new "
        "text. At least one added test must remain. Say in diagnosis which test "
        "was removed and why; the reviewer is told about every removal.\n"
    )


def render_repair_verification_rule(step_owns_verification: bool) -> str:
    """Who supplies the check that runs after a source or test repair."""

    if step_owns_verification:
        return (
            "The accepted step's own checks are rerun after the repair; do not "
            "include a verification command."
        )
    return (
        "verification_command must be a runnable verification shell string, not a "
        "mutation command."
    )


def render_diagnosis_contract(*, test_repair: bool) -> str:
    """The explanation every Debug Repair answer gives before its change."""

    causes = (
        "the implementation, a test input, a test expectation, a baseline regression"
        if test_repair
        else "the implementation, a baseline regression"
    )
    return (
        "\nDiagnosis (explanation only; it grants no authority and replaces no check):\n"
        '- Start the object with "diagnosis": one string of at most 800 characters, '
        "written before the change.\n"
        "- For each captured failure, work out the correct result from the "
        f"requirements and code shown. Say whether {causes} or something else "
        "is wrong, why the change corrects it, and what stays uncertain.\n"
    )


def captured_failure_excerpt(envelope: DebugFeedbackEnvelope) -> str:
    """The extracted pytest failures with model-visible paths, else ``""``."""

    if not _pytest_failures(envelope.pytest_excerpt):
        return ""
    return _model_visible_workspace_relative_paths(envelope.pytest_excerpt, envelope)


def first_captured_failure(envelope: DebugFeedbackEnvelope) -> str:
    """Test, location and error of the first captured failure, else ``""``."""

    for failure in _pytest_failures(captured_failure_excerpt(envelope)):
        located = [text.strip() for _, text in failure.lines if _location_line(text)]
        errors = [text[1:].strip() for _, text in failure.lines if text[0] == "E"]
        return " ".join([failure.name, *located[:1], *errors[:1]])
    return ""


def captured_failures_are_visible(
    envelope: DebugFeedbackEnvelope, context_metadata: Mapping[str, Any]
) -> bool:
    """True when the file context shows the test line of every captured failure."""

    prefix = "bounded_execution_debug_repair_changed_file_context"
    windows = context_metadata.get(f"{prefix}_windows") or {}
    complete = context_metadata.get(f"{prefix}_complete_generated_test_paths") or ()
    project_dir = Path(envelope.workspace_path or ".")
    failures = _pytest_failures(envelope.pytest_excerpt)
    for failure in failures:
        location = _failing_test_location(failure, project_dir)
        if location is None:
            return False
        path, line = location
        shown = (windows.get(path) or {}).get("windows") or ()
        if path not in complete and not any(a <= line <= b for a, b in shown):
            return False
    return bool(failures)


def _modules_of_failing_tests(
    failures: Iterable[_PytestFailure], paths: Iterable[str], project_dir: Path
) -> set[str]:
    """Those of ``paths`` whose module or definitions a failing test uses."""

    involved: set[str] = set()
    trees: dict[str, Optional[ast.Module]] = {}

    def tree_of(path: str) -> Optional[ast.Module]:
        if path not in trees:
            try:
                trees[path] = ast.parse((project_dir / path).read_bytes())
            except (OSError, SyntaxError, ValueError, RecursionError):
                trees[path] = None
        return trees[path]

    for failure in failures:
        location = _failing_test_location(failure, project_dir)
        tree = tree_of(location[0]) if location else None
        name = failure.name.partition("[")[0].rpartition(".")[2]
        tests = [
            node
            for node in ast.walk(tree or ast.Module([], []))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ]
        if not tests:
            continue
        inside = [node for test in tests for node in ast.walk(test)]
        used = {node.id for node in inside if isinstance(node, ast.Name)}
        attributes = {node.attr for node in inside if isinstance(node, ast.Attribute)}
        modules: set[str] = set()
        names = set(attributes)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules |= {
                    alias.name
                    for alias in node.names
                    if (alias.asname or alias.name.partition(".")[0]) in used
                }
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if (alias.asname or alias.name) in used:
                        names.add(alias.name)
                        modules |= {f"{node.module or ''}.{alias.name}".strip(".")}
                        modules |= {node.module} if node.module else set()
        for path in paths:
            module = path.removesuffix(".py").removesuffix("/__init__")
            module = module.removeprefix("src/").replace("/", ".")
            source = tree_of(path)
            defined = {
                node.name
                for node in (source.body if source else ())
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                )
            }
            if module in modules or defined & names:
                involved.add(path)
    return involved


def _failing_test_location(
    failure: _PytestFailure, project_dir: Path
) -> Optional[tuple[str, int]]:
    for raw_path, line in failure.locations:
        path = _workspace_relative_path(raw_path, project_dir)
        if path and is_test_path(path):
            return path, line
    return None


def render_failure_ownership(
    envelope: DebugFeedbackEnvelope,
    *,
    created_test_paths: Iterable[str] = (),
    appended_tests: Optional[Mapping[str, AttemptAppendedTest]] = None,
    accepted_operations: Optional[Iterable[Mapping[str, Any]]] = None,
) -> str:
    """Label each captured failing test line with its P46C-01-C4 ownership.

    Created and appended text is what the C4 derivations proved.  A test file
    the attempt did not touch is baseline; a file it touched without such proof
    is not established.  Labels describe; they grant nothing.
    """

    created = set(created_test_paths)
    touched = (
        None
        if accepted_operations is None
        else {
            str(path or "").strip().removeprefix("./")
            for path in (
                *(operation.get("path") for operation in accepted_operations),
                *envelope.changed_files,
            )
        }
    )
    labels: dict[str, list[str]] = {
        "appended by this attempt": [],
        "created by this attempt": [],
        "baseline (protected)": [],
        "not established (protected)": [],
    }
    project_dir = Path(envelope.workspace_path or ".")
    for failure in _pytest_failures(envelope.pytest_excerpt):
        location = _failing_test_location(failure, project_dir)
        if location is None:
            continue
        path, line = location
        test = (appended_tests or {}).get(path)
        label = "not established (protected)"
        if test is not None:
            if line > test.first_appended_line or (
                line == test.first_appended_line and test.baseline.endswith(b"\n")
            ):
                label = "appended by this attempt"
            elif line < test.first_appended_line:
                label = "baseline (protected)"
        elif path in created:
            label = "created by this attempt"
        elif touched is not None and path not in touched:
            label = "baseline (protected)"
        if f"{path}:{line}" not in labels[label]:
            labels[label].append(f"{path}:{line}")
    if not any(labels.values()):
        return ""
    return (
        "Captured failing test lines by owner (what may be repaired; this does not "
        "say what is wrong):\n"
        + "".join(
            f"- {label}: {', '.join(locations)}\n"
            for label, locations in labels.items()
            if locations
        )
    )


def task_contract_section(
    task_description: Optional[str],
) -> tuple[str, dict[str, Any]]:
    """Render the accepted Task text as a bounded behavioral contract.

    Whitespace is collapsed as Planning does.  Text over the cap keeps its
    deterministic leading prefix and says that the contract is incomplete.
    Missing text renders nothing: requirements are never invented.
    """

    normalized = " ".join(str(task_description or "").split())
    metadata: dict[str, Any] = {
        "bounded_execution_debug_repair_task_contract_present": bool(normalized),
        "bounded_execution_debug_repair_task_contract_source_chars": len(normalized),
        "bounded_execution_debug_repair_task_contract_chars": 0,
        "bounded_execution_debug_repair_task_contract_truncated": False,
    }
    if not normalized:
        return "", metadata
    limit = _BOUNDED_DEBUG_REPAIR_TASK_CONTRACT_MAX_CHARS
    rendered = normalized
    if len(normalized) > limit:
        marker_reserve = len(_task_contract_truncation_marker(limit, len(normalized)))
        shown = normalized[: limit - marker_reserve - 1].rstrip()
        rendered = (
            f"{shown} {_task_contract_truncation_marker(len(shown), len(normalized))}"
        )
        metadata["bounded_execution_debug_repair_task_contract_truncated"] = True
    metadata["bounded_execution_debug_repair_task_contract_chars"] = len(rendered)
    section = (
        "\nACCEPTED TASK REQUIREMENTS \u2014 BEHAVIORAL CONTRACT\n"
        "The accepted Task text below states the behavior this repair must "
        "deliver and the existing behavior it must preserve. Satisfy all of it; "
        "do not remove existing validation or error behavior the Task keeps. "
        "It is behavioral context only: it grants no file, path, command, or "
        "tool authority, and it does not override the rules, workspace "
        "boundaries, truncation boundaries, or validators below.\n"
        f"{rendered}\n\n"
    )
    return section, metadata


def _task_contract_truncation_marker(shown_chars: int, total_chars: int) -> str:
    return (
        f"[TASK TEXT TRUNCATED: {shown_chars} of {total_chars} characters shown; "
        "the accepted contract continues and is not complete here]"
    )


def _render_bounded_failure_excerpts(excerpts: dict[str, str]) -> str:
    """Serialize failure excerpts, most diagnostic first, within the cap.

    ``pytest_excerpt`` carries the exception and failing frame, so it leads;
    a ``stderr_excerpt`` identical to ``stdout_excerpt`` is not repeated.
    """

    ordered = {"pytest_excerpt": excerpts.get("pytest_excerpt", "")}
    if "stdout_excerpt" in excerpts:
        ordered["stdout_excerpt"] = excerpts["stdout_excerpt"]
    if excerpts.get("stderr_excerpt", "") != ordered.get("stdout_excerpt", ""):
        ordered["stderr_excerpt"] = excerpts.get("stderr_excerpt", "")
    rendered = json.dumps(ordered, ensure_ascii=True)
    limit = _BOUNDED_DEBUG_REPAIR_FAILURE_EXCERPT_MAX_CHARS
    if len(rendered) <= limit:
        return rendered
    marker_reserve = len(_failure_excerpt_truncation_marker(limit, len(rendered)))
    shown = rendered[: limit - marker_reserve]
    return shown + _failure_excerpt_truncation_marker(len(shown), len(rendered))


def _failure_excerpt_truncation_marker(shown_chars: int, total_chars: int) -> str:
    return (
        f" [FAILURE EXCERPTS TRUNCATED: {shown_chars} of {total_chars} "
        "characters shown]"
    )


def _model_visible_workspace_relative_paths(
    text: str, envelope: DebugFeedbackEnvelope
) -> str:
    """Keep raw provider paths out of correction prompts, not diagnostics."""

    rendered = str(text or "")
    workspace = str(envelope.workspace_path or "").rstrip("/\\")
    workspace_name = Path(workspace).name if workspace else ""
    relative_paths = list(
        dict.fromkeys(
            str(path or "").strip().replace("\\", "/")
            for path in [*envelope.changed_files, *envelope.expected_files]
            if str(path or "").strip()
        )
    )
    for relative_path in relative_paths:
        variants = [relative_path]
        if workspace_name:
            variants.append(f"{workspace_name}/{relative_path}")
        if workspace:
            variants.extend(
                [
                    f"{workspace}/{relative_path}",
                    f"{workspace}/{workspace_name}/{relative_path}",
                ]
            )
        for variant in sorted(set(variants), key=len, reverse=True):
            rendered = rendered.replace(variant, relative_path)
    if workspace:
        rendered = rendered.replace(workspace, "current Runtime Workspace")
    return rendered


_MODULE_WITHOUT_NAME_RE = re.compile(
    r"module '([A-Za-z_][\w.]*)' has no attribute '|"
    r"cannot import name '\w+' from '([A-Za-z_][\w.]*)'"
)


def _modules_without_name(output: str, project_dir: Path) -> list[str]:
    """Project files of the modules an error says lack a name.

    Python raises where the name is used; the file that should provide it,
    often a package ``__init__``, is in no traceback frame.
    """

    paths: list[str] = []
    for match in _MODULE_WITHOUT_NAME_RE.finditer(str(output or "")):
        relative = (match.group(1) or match.group(2)).replace(".", "/")
        for prefix in ("", "src/"):
            for name in (f"{prefix}{relative}.py", f"{prefix}{relative}/__init__.py"):
                if name not in paths and (project_dir / name).is_file():
                    paths.append(name)
    return paths


_OBJECT_WITHOUT_NAME_RE = re.compile(
    r"(?:'([A-Za-z_]\w*)' object|type object '([A-Za-z_]\w*)') has no attribute '"
)
_PYTEST_LOCATION_RE = re.compile(r"^([\w./-]+\.py):\d+:", re.MULTILINE)
_MAX_CLASS_FACT_CHARS = 700


def _class_lacking_a_name(output: str, project_dir: Path) -> list[str]:
    """The project class an error says lacks an attribute, as prompt lines.

    Often a helper of the project's tests, defined in a file the failing one
    imports and named in no traceback frame. Shown only when it is unambiguous.
    """

    match = _OBJECT_WITHOUT_NAME_RE.search(str(output or ""))
    if match is None:
        return []
    name = match.group(1) or match.group(2)
    anchors = [
        path
        for path in dict.fromkeys(_PYTEST_LOCATION_RE.findall(output))
        if ".." not in path and (project_dir / path).is_file()
    ]
    imported = direct_first_party_imports(
        project_dir, anchors, include_test_anchors=True
    ).resolved
    found: list[tuple[str, str, ast.ClassDef]] = []
    for path in dict.fromkeys([*anchors, *imported]):
        try:
            source = (project_dir / path).read_text(encoding="utf-8")
            tree = ast.parse(source)
        except (OSError, SyntaxError, ValueError, RecursionError):
            continue
        found += [
            (path, source, node)
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == name
        ]
    if len(found) != 1:
        return []
    path, source, node = found[0]
    text = "\n".join(source.splitlines()[node.lineno - 1 : node.end_lineno])
    if len(text) > _MAX_CLASS_FACT_CHARS:
        members = [
            f"{item.name}({ast.unparse(item.args)})"
            for item in node.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        text = _excerpt(f"class {name}: " + ", ".join(members), _MAX_CLASS_FACT_CHARS)
    return [f"--- class {name} in {path} [READ-ONLY]", text]


def build_bounded_debug_repair_changed_file_context(
    envelope: DebugFeedbackEnvelope,
    *,
    prior_source_paths: Optional[Iterable[str]] = None,
    allowed_source_paths: Optional[Iterable[str]] = None,
    allowed_generated_test_paths: Optional[Iterable[str]] = None,
    appended_test_paths: Iterable[str] = (),
    accepted_operations: Optional[Iterable[Mapping[str, Any]]] = None,
    read_only_unless_in: Optional[Iterable[str]] = None,
) -> tuple[str, dict[str, Any]]:
    """Render bounded current source content for a Phase 7F repair prompt.

    P51-CORE-02: with ``read_only_unless_in``, a rendered source file outside
    that editable set keeps its content but is labelled read-only.

    Earlier source writes are supplied by the execution loop because a failing
    verification step normally reports no writes of its own. Traceback paths are
    appended after those prior paths so the prompt retains execution order.

    P44-CORE-03 (G2): when the failure output names no usable line of a
    truncated file, ``accepted_operations`` (the Plan's file ops in accepted
    order) locate its changed region; see ``_accepted_operation_anchor_lines``.

    P46C-01-C4: a failing line in an ``appended_test_paths`` file selects its
    window, because the start of the appended text can hide the failure.

    P46C-02: captured pytest failures are windowed per failure.  Attempt-owned
    test files with a failure follow the first source file, and independent
    failures in one file are never joined into one call chain.  The total bound
    is unchanged.
    """

    editable_render_set = (
        None
        if read_only_unless_in is None
        else {str(path) for path in read_only_unless_in}
    )
    metadata: dict[str, Any] = {
        "bounded_execution_debug_repair_changed_file_context_present": False,
        "bounded_execution_debug_repair_changed_file_context_paths": [],
        "bounded_execution_debug_repair_changed_file_context_chars": 0,
        "bounded_execution_debug_repair_changed_file_context_generated_test_paths": [],
        "bounded_execution_debug_repair_changed_file_context_complete_generated_test_paths": [],
        "bounded_execution_debug_repair_changed_file_context_truncated_generated_test_paths": [],
    }
    project_dir = Path(envelope.workspace_path or ".")
    if not project_dir.is_dir():
        return "", metadata

    allowed = (
        None
        if allowed_source_paths is None
        else {
            normalized
            for raw_path in allowed_source_paths
            if (
                normalized := _normalize_bounded_debug_repair_source_path(
                    raw_path, project_dir
                )
            )
        }
    )
    allowed_generated = tuple(
        dict.fromkeys(
            normalized
            for raw_path in allowed_generated_test_paths or ()
            if (
                normalized := _normalize_bounded_debug_repair_generated_test_path(
                    raw_path, project_dir
                )
            )
        )
    )
    ordered_paths: list[str] = []
    generated_paths: set[str] = set()
    seen: set[str] = set()

    def add_path(raw_path: Any) -> None:
        normalized = _normalize_bounded_debug_repair_source_path(raw_path, project_dir)
        if allowed is not None and normalized not in allowed:
            return
        if normalized and normalized not in seen:
            seen.add(normalized)
            ordered_paths.append(normalized)

    for path in prior_source_paths or ():
        add_path(path)
    for path in envelope.changed_files:
        add_path(path)
    for path in _traceback_python_paths(envelope):
        add_path(path)
    lacking_name = _modules_without_name(envelope.pytest_excerpt, project_dir)
    for path in lacking_name:
        add_path(path)
    for path in allowed_generated:
        if path not in seen:
            seen.add(path)
            ordered_paths.append(path)
            generated_paths.add(path)

    failures = _pytest_failures(envelope.pytest_excerpt)
    line_references = _traceback_line_references(
        envelope, project_dir, allowed_generated if failures else appended_test_paths
    )
    failure_chains = {
        path: _failure_chains(failures, path, project_dir) for path in ordered_paths
    }
    # The budget rarely holds every changed file: the ones the failure is about
    # come first, otherwise the order stays.
    involved = _modules_of_failing_tests(failures, ordered_paths, project_dir)
    involved.update(lacking_name)
    ordered_paths.sort(
        key=lambda path: not (failure_chains.get(path) or path in involved)
    )
    failing_tests = [path for path in allowed_generated if failure_chains.get(path)]
    if failing_tests:
        others = [path for path in ordered_paths if path not in failing_tests]
        ordered_paths = [*others[:1], *failing_tests, *others[1:]]

    lines: list[str] = []
    current_kind: Optional[str] = None

    def add_section(kind: str) -> None:
        nonlocal current_kind
        if kind == current_kind:
            return
        current_kind = kind
        if kind == "generated_test":
            lines.append("## CURRENT CONTENT OF AUTHORIZED GENERATED TEST FILES")
            if not failing_tests:  # else left to the test repair contract
                lines.append(
                    "Only the exact generated-test paths listed in the authorized contract may be repaired. Files labelled [COMPLETE] are full current test truth; [TRUNCATED] content is not sufficient for a whole-file rewrite."
                )
        else:
            lines.extend(
                [
                    "## CURRENT CONTENT OF IMPLICATED SOURCE FILES",
                    "Only files labelled [COMPLETE] are full current source truth. A [TRUNCATED] file shows only an excerpt: never construct replace_in_file old text across a truncation boundary, and never write_file it. Existing function signatures shown here are authoritative. Do not change parameter names, types, order, or count unless the task explicitly requests an API change. If a function body raises NotImplementedError, implement the body while keeping the exact signature. Do not redesign the API.",
                ]
            )

    included_paths: list[str] = []
    complete_paths: list[str] = []
    truncated_paths: list[str] = []
    path_operations: dict[str, list[Mapping[str, Any]]] = {}
    for operation in accepted_operations or ():
        if not isinstance(operation, Mapping):
            continue
        operation_path = _normalize_bounded_debug_repair_source_path(
            operation.get("path"), project_dir
        ) or _normalize_bounded_debug_repair_generated_test_path(
            operation.get("path"), project_dir
        )
        if operation_path:
            path_operations.setdefault(operation_path, []).append(operation)
    windows: dict[str, dict[str, Any]] = {}
    # P43-REPAIR-01: chars a call-chain window adds over the single-frame
    # window it replaces.  Every other file keeps the legacy total budget.
    call_chain_credit = 0
    # Shown last, but its space is set aside before less relevant files use it.
    class_fact = _class_lacking_a_name(envelope.pytest_excerpt, project_dir)
    reserved = len("\n".join(["", *class_fact]))

    def total_cap() -> int:
        return (
            min(
                _BOUNDED_DEBUG_REPAIR_CALL_CHAIN_MAX_CHARS,
                _BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_MAX_CHARS
                + call_chain_credit,
            )
            - reserved
        )

    for relative_path in ordered_paths:
        if len(included_paths) >= _BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_MAX_FILES:
            break
        path = project_dir / relative_path
        add_section("generated_test" if relative_path in generated_paths else "source")
        try:
            resolved = path.resolve()
            resolved.relative_to(project_dir.resolve())
            if not resolved.is_file():
                continue
            content = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue

        section_header = f"--- {relative_path}"
        if (
            editable_render_set is not None
            and relative_path not in generated_paths
            and relative_path not in editable_render_set
        ):
            section_header += " [READ-ONLY: no edit grant in the accepted Plan]"
        current_length = len("\n".join(lines))
        remaining = total_cap() - current_length
        # P42-V17-N: visibility labels are charged to the existing budgets;
        # neither the per-file nor the total limit grows.
        complete_label = f"[COMPLETE: all {len(content)} characters shown]"
        content_limit = min(
            _BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_PER_FILE_CHARS,
            remaining - len(section_header) - len(complete_label) - 3,
        )
        if content_limit < 4:
            break
        if len(content) <= content_limit:
            lines.extend(
                (section_header, complete_label, _excerpt(content, content_limit))
            )
            included_paths.append(relative_path)
            complete_paths.append(relative_path)
            continue
        # Reserve the longest labels (counts at full digit width) before
        # choosing how much of the file is visible.
        label_reserve = len(_truncated_source_label(len(content), len(content)))
        boundary_reserve = len(_truncation_boundary_line(len(content)))
        content_limit = min(
            _BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_PER_FILE_CHARS,
            remaining - len(section_header) - label_reserve - boundary_reserve - 4,
        )
        if content_limit < 4:
            break
        chains = failure_chains[relative_path]
        if len(chains) > 1 or (chains and relative_path in failing_tests):
            independent = _independent_failure_block(
                section_header,
                content,
                chains,
                _BOUNDED_DEBUG_REPAIR_CALL_CHAIN_MAX_CHARS - current_length - 1,
                first_frame_leads=relative_path in failing_tests,
            )
            if independent is not None:
                block, windows[relative_path] = independent
                lines.extend(block)
                call_chain_credit += len("\n".join(block))
                included_paths.append(relative_path)
                truncated_paths.append(relative_path)
                continue
        # P42-V18-D: when verification output names a line of this file, show
        # the exact current bytes around it instead of the leading prefix.
        line_count = content.count("\n") + 1
        window_label_reserve = len(
            _truncated_window_label(len(content), len(content), line_count, line_count)
        )
        frame_lines = line_references.get(relative_path) or []
        window_budget = min(
            content_limit - 3,
            remaining
            - len(section_header)
            - window_label_reserve
            - 2 * boundary_reserve
            - 5,
        )
        window = _traceback_local_source_window(
            content,
            frame_lines[-1] if frame_lines else None,
            window_budget,
        )
        window_metadata: dict[str, Any] = {"selection": "traceback_local"}
        changed_region_fallback: Optional[str] = None
        if window is None and relative_path in path_operations:
            anchor_lines, changed_region_fallback = _accepted_operation_anchor_lines(
                content, path_operations[relative_path]
            )
            if len(anchor_lines) > 1:
                # Same fixed window budget; the earliest ops are dropped first.
                anchor_chain = _traceback_call_chain_source_window(
                    content, anchor_lines, window_budget
                )
                if anchor_chain is not None:
                    window, kept, dropped = anchor_chain
                    window_metadata = {
                        "selection": "changed_region",
                        "operation_lines": kept,
                        "dropped_operation_lines": dropped,
                    }
            if window is None and anchor_lines:
                window = _traceback_local_source_window(
                    content, anchor_lines[-1], window_budget
                )
                window_metadata = {
                    "selection": "changed_region",
                    "operation_lines": anchor_lines[-1:],
                }
                if len(anchor_lines) > 1:
                    window_metadata["dropped_operation_lines"] = anchor_lines[:-1]
            if window is None and anchor_lines:
                changed_region_fallback = "operation_region_not_windowable"
        if window is not None:
            block = _source_window_block(section_header, len(content), window)
            if window_metadata["selection"] == "traceback_local" and any(
                not window[3] <= line <= window[4] for line in frame_lines
            ):
                # P43-REPAIR-01: outer frames lie outside the single-frame
                # window; show the call chain when the larger bound allows.
                call_chain_budget = min(
                    _BOUNDED_DEBUG_REPAIR_CALL_CHAIN_PER_FILE_CHARS,
                    _BOUNDED_DEBUG_REPAIR_CALL_CHAIN_MAX_CHARS
                    - current_length
                    - len(section_header)
                    - window_label_reserve
                    - 2 * boundary_reserve
                    - 5,
                )
                call_chain = _traceback_call_chain_source_window(
                    content, frame_lines, call_chain_budget
                )
                if call_chain is not None:
                    chain_window, kept, dropped = call_chain
                    chain_block = _source_window_block(
                        section_header, len(content), chain_window
                    )
                    call_chain_credit += max(
                        0, len("\n".join(chain_block)) - len("\n".join(block))
                    )
                    window, block = chain_window, chain_block
                    window_metadata = {
                        "selection": "traceback_call_chain",
                        "frame_lines": kept,
                        "dropped_frame_lines": dropped,
                    }
            lines.extend(block)
            windows[relative_path] = {
                **window_metadata,
                "start_line": window[3],
                "end_line": window[4],
            }
            sibling = (
                _registered_sibling(content, window_metadata["operation_lines"][-1])
                if window_metadata["selection"] == "changed_region"
                else None
            )
            if (
                sibling is not None
                and not window[3] <= sibling[0] <= window[4]
                and len("\n".join([*lines, *sibling[1]])) < total_cap()
            ):
                lines.extend(sibling[1])
                windows[relative_path]["sibling_line"] = sibling[0]
            included_paths.append(relative_path)
            truncated_paths.append(relative_path)
            continue
        if changed_region_fallback:
            windows[relative_path] = {
                "selection": "prefix",
                "changed_region": changed_region_fallback,
            }
        # Same visible prefix as ``_excerpt``; the bare "..." suffix is replaced
        # by an explicit boundary line.
        visible = str(content).strip()[: content_limit - 3].rstrip()
        lines.extend(
            (
                section_header,
                _truncated_source_label(len(visible), len(content)),
                visible,
                _truncation_boundary_line(len(content) - len(visible)),
            )
        )
        included_paths.append(relative_path)
        truncated_paths.append(relative_path)

    if not included_paths:
        return "", metadata
    reserved = 0
    if len("\n".join([*lines, *class_fact])) <= total_cap():
        lines.extend(class_fact)
    rendered = _excerpt("\n".join(lines), total_cap())
    metadata.update(
        {
            "bounded_execution_debug_repair_changed_file_context_present": True,
            "bounded_execution_debug_repair_changed_file_context_paths": included_paths,
            "bounded_execution_debug_repair_changed_file_context_complete_paths": (
                [path for path in complete_paths if path not in generated_paths]
                if len(rendered) == len("\n".join(lines))
                else []
            ),
            "bounded_execution_debug_repair_changed_file_context_truncated_paths": (
                truncated_paths
                if len(rendered) == len("\n".join(lines))
                else list(included_paths)
            ),
            "bounded_execution_debug_repair_changed_file_context_generated_test_paths": [
                path for path in included_paths if path in generated_paths
            ],
            "bounded_execution_debug_repair_changed_file_context_complete_generated_test_paths": (
                [path for path in complete_paths if path in generated_paths]
                if len(rendered) == len("\n".join(lines))
                else []
            ),
            "bounded_execution_debug_repair_changed_file_context_truncated_generated_test_paths": (
                [path for path in truncated_paths if path in generated_paths]
                if len(rendered) == len("\n".join(lines))
                else [path for path in included_paths if path in generated_paths]
            ),
            "bounded_execution_debug_repair_changed_file_context_chars": len(rendered),
            "bounded_execution_debug_repair_changed_file_context_windows": windows,
        }
    )
    return rendered, metadata


def _registered_sibling(
    content: str, added_line: int
) -> Optional[tuple[int, list[str]]]:
    """The shortest earlier function registered like the one added at a line.

    ``@cli.command()`` or ``@router.get(...)``: how such a function reaches its
    context is a convention of the file, which an existing one shows.
    """

    try:
        body = ast.parse(content).body
    except (SyntaxError, ValueError, RecursionError):
        return None

    def registrations(node: ast.stmt) -> set[str]:
        """Objects of this file whose attribute decorates the function."""

        calls = (
            item.func if isinstance(item, ast.Call) else item
            for item in node.decorator_list
        )
        return {
            call.value.id
            for call in calls
            if isinstance(call, ast.Attribute) and isinstance(call.value, ast.Name)
        } - imported

    # A decorator of an imported module (``@click.option``) registers nothing.
    imported = {
        alias.asname or alias.name.partition(".")[0]
        for node in body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    functions = [
        node
        for node in body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    added = next((node for node in functions if node.end_lineno >= added_line), None)
    wanted = registrations(added) if added is not None else set()
    text = content.split("\n")
    siblings = []
    for node in functions:
        if node is added or not registrations(node) & wanted:
            continue
        first = min(item.lineno for item in node.decorator_list)
        siblings.append((first, text[first - 1 : node.end_lineno]))
    if not siblings:
        return None
    first, shown = min(siblings, key=lambda item: len("\n".join(item[1])))
    last = first + len(shown) - 1
    return first, [f"[EXISTING, registered the same way: lines {first}-{last}]", *shown]


def _accepted_operation_anchor_lines(
    content: str, operations: list[Mapping[str, Any]]
) -> tuple[list[int], Optional[str]]:
    """Lines where one file's accepted ops start in its current content.

    Only ops after the file's last ``write_file`` count (a whole-file write
    has no region).  ``append_file`` is located by its ``content`` and
    ``replace_in_file`` (legacy or semantic) by its ``new`` text, each only
    when that text occurs exactly once.  If any counted op cannot be located,
    no line is returned, so an excerpt is never presented as the changed
    region on partial evidence.  Returns ``(lines, fallback_reason)`` with the
    lines in accepted order.
    """

    from app.services.orchestration.operations.file_ops_contract import (
        normalize_replace_in_file_aliases,
    )

    counted = list(operations)
    for index in range(len(counted) - 1, -1, -1):
        if counted[index].get("op") == "write_file":
            counted = counted[index + 1 :]
            break
    if not counted:
        return [], None
    lines: list[int] = []
    for operation in counted:
        if operation.get("op") == "append_file":
            text = operation.get("content")
        else:
            text = normalize_replace_in_file_aliases(operation).get("new")
        if not isinstance(text, str) or not text.strip():
            return [], "operation_anchor_unavailable"
        occurrences = content.count(text)
        if occurrences == 0:
            return [], "operation_anchor_not_found"
        if occurrences > 1:
            return [], "operation_anchor_ambiguous"
        start = content.index(text) + len(text) - len(text.lstrip())
        lines.append(content.count("\n", 0, start) + 1)
    return lines, None


def _traceback_line_references(
    envelope: DebugFeedbackEnvelope,
    project_dir: Path,
    appended_test_paths: Iterable[str] = (),
) -> dict[str, list[int]]:
    """Map each product source path to the lines the failure output names.

    pytest and CPython both list the innermost frame last, so each list is in
    traceback order (outermost first) and its last entry is the last line the
    output names.  A repeated line moves to its latest position, so duplicated
    output copies collapse to one call chain.  Paths go through the same
    normalization as context selection, so paths outside the workspace and
    tests other than ``appended_test_paths`` never yield a reference.
    """

    text = "\n".join(
        (
            str(envelope.stdout_excerpt or ""),
            str(envelope.stderr_excerpt or ""),
            str(envelope.pytest_excerpt or ""),
        )
    )
    references: dict[str, list[int]] = {}
    for match in _FAILURE_LOCATION_RE.finditer(text):
        path = _normalize_bounded_debug_repair_source_path(match.group(1), project_dir)
        if not path and match.group(1) in appended_test_paths:
            path = match.group(1)
        if path:
            frames = references.setdefault(path, [])
            line = int(match.group(2))
            if line in frames:
                frames.remove(line)
            frames.append(line)
    return references


def _failure_chains(
    failures: list[_PytestFailure], path: str, project_dir: Path
) -> list[list[int]]:
    """Distinct frame lines of ``path``, one list per captured failure."""

    chains: list[list[int]] = []
    for failure in failures:
        chain = list(
            dict.fromkeys(
                line
                for raw_path, line in failure.locations
                if _workspace_relative_path(raw_path, project_dir) == path
            )
        )
        if chain and chain not in chains:
            chains.append(chain)
    return chains


def _workspace_relative_path(raw_path: str, project_dir: Path) -> str:
    try:
        root = project_dir.resolve()
        return (root / raw_path).resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return ""


def _independent_failure_block(
    section_header: str,
    content: str,
    chains: list[list[int]],
    room: int,
    *,
    first_frame_leads: bool,
) -> Optional[tuple[list[str], dict[str, Any]]]:
    """Exact current text around each independent failure of one file.

    Every failure first gets the largest definition around its leading frame
    (the test body in a test file, the innermost frame in source); remaining
    frames and then the text between windows are added only if they fit.  When
    the definitions do not all fit, the larger ones shrink around their line;
    the last failures are dropped only when no useful window is left.
    """

    lines = content.split("\n")
    offsets = [0]
    for text in lines:
        offsets.append(offsets[-1] + len(text) + 1)
    chains = [
        valid
        for chain in chains
        if (valid := [line for line in chain if 1 <= line <= len(lines)])
    ]
    leads = list(
        dict.fromkeys(chain[0 if first_frame_leads else -1] for chain in chains)
    )
    text_limit = max(
        _BOUNDED_DEBUG_REPAIR_CALL_CHAIN_PER_FILE_CHARS,
        len(leads) * _BOUNDED_DEBUG_REPAIR_CHANGED_FILE_CONTEXT_PER_FILE_CHARS,
    )
    definitions = _definition_spans(content)

    def size(span: tuple[int, int]) -> int:
        return offsets[span[1]] - offsets[span[0] - 1] - 1

    def merged(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
        result: list[tuple[int, int]] = []
        for first, last in sorted(spans):
            if result and not "".join(lines[result[-1][1] : first - 1]).strip():
                result[-1] = (result[-1][0], max(result[-1][1], last))
            else:
                result.append((first, last))
        return result

    def render(spans: list[tuple[int, int]]) -> list[str]:
        shown = sum(map(size, spans))
        block = [section_header, _truncated_windows_label(shown, len(content), spans)]
        position = 0
        for first, last in spans:
            if offsets[first - 1] > position:
                block.append(_window_gap_line(offsets[first - 1] - position))
            block.append("\n".join(lines[first - 1 : last]))
            position = offsets[last]
        if "".join(lines[spans[-1][1] :]).strip():
            block.append(_window_gap_line(len(content) - position))
        return block

    def fits(spans: list[tuple[int, int]]) -> bool:
        return (
            sum(map(size, spans)) <= text_limit
            and len("\n".join(render(spans))) <= room
        )

    def enclosing(line: int) -> tuple[int, int]:
        return max(
            [(line, line)]
            + [
                span
                for span in definitions
                if span[0] <= line <= span[1] and size(span) <= text_limit
            ],
            key=size,
        )

    # Every separate window also costs a gap line and its range in the label.
    overhead = len(_window_gap_line(len(content))) + 20
    budget = min(text_limit, room - len("\n".join(render([(1, 1)]))) - overhead)
    kept = leads[: max(0, budget // (120 + overhead))]
    if not kept:
        return None
    spans = {line: enclosing(line) for line in kept}
    if not fits(merged(spans.values())):
        left, pending = budget, sorted(kept, key=lambda line: size(spans[line]))
        while pending:
            line = pending.pop(0)
            share = left // (len(pending) + 1) - overhead
            if size(spans[line]) > share:
                local = _traceback_local_source_window(content, line, share)
                spans[line] = (local[3], local[4]) if local else (line, line)
            left -= size(spans[line]) + overhead
    while kept and not fits(merged(spans[line] for line in kept)):
        kept.pop()
    if not kept:
        return None
    selected = merged(spans[line] for line in kept)
    for chain in chains:
        for line in chain:
            candidate = merged([*selected, enclosing(line)])
            if fits(candidate):
                selected = candidate
    if fits([(selected[0][0], selected[-1][1])]):
        selected = [(selected[0][0], selected[-1][1])]

    return render(selected), {
        "selection": "independent_failures",
        "failure_lines": sorted(kept),
        "dropped_failure_lines": sorted(set(leads) - set(kept)),
        "windows": [list(span) for span in selected],
        "start_line": selected[0][0],
        "end_line": selected[-1][1],
    }


def _definition_spans(content: str) -> list[tuple[int, int]]:
    """First and last line of every definition, decorators included."""

    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return []
    return [
        (
            min([node.lineno, *(d.lineno for d in node.decorator_list)]),
            node.end_lineno or node.lineno,
        )
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]


def _truncated_windows_label(
    shown_chars: int, total_chars: int, windows: list[tuple[int, int]]
) -> str:
    ranges = ", ".join(f"{first}-{last}" for first, last in windows)
    return (
        f"[TRUNCATED: {shown_chars} of {total_chars} characters shown, lines "
        f"{ranges} only; not complete source truth]"
    )


def _window_gap_line(hidden_chars: int) -> str:
    return f"[TRUNCATION BOUNDARY: {hidden_chars} characters not shown]"


def _source_window_block(
    section_header: str,
    total_chars: int,
    window: tuple[int, str, int, int, int],
) -> list[str]:
    hidden_before, visible, hidden_after, first_line, last_line = window
    block = [
        section_header,
        _truncated_window_label(len(visible), total_chars, first_line, last_line),
    ]
    if hidden_before:
        block.append(_truncation_boundary_line(hidden_before))
    block.append(visible)
    if hidden_after:
        block.append(_truncation_boundary_line(hidden_after))
    return block


def _traceback_call_chain_source_window(
    content: str, frame_lines: list[int], budget: int
) -> Optional[tuple[tuple[int, str, int, int, int], list[int], list[int]]]:
    """Smallest exact window covering the definitions of several frames.

    ``frame_lines`` is in traceback order (outermost first).  Each frame maps
    to its largest enclosing definition that fits ``budget`` (else its own
    line).  Outermost frames are dropped until the union fits; the innermost
    frame is always kept.  Returns ``(window, kept, dropped)`` with ``window``
    shaped like ``_traceback_local_source_window``, or ``None`` when fewer
    than two frames fit, so the caller keeps the single-frame window.
    """

    lines = content.split("\n")
    frames = [line for line in frame_lines if 1 <= line <= len(lines)]
    if len(frames) < 2 or budget < 4:
        return None
    offsets = [0]
    for text in lines:
        offsets.append(offsets[-1] + len(text) + 1)
    definitions = _definition_spans(content)

    def span_chars(first: int, last: int) -> int:
        return offsets[last] - offsets[first - 1] - 1

    spans: list[tuple[int, int]] = []
    for line in frames:
        first, last = line, line
        for start, end in definitions:
            if (
                start <= line <= end
                and end - start > last - first
                and span_chars(start, end) <= budget
            ):
                first, last = start, end
        spans.append((first, last))
    for dropped_count in range(len(frames) - 1):
        kept_spans = spans[dropped_count:]
        first = min(start for start, _end in kept_spans)
        last = max(end for _start, end in kept_spans)
        if span_chars(first, last) > budget:
            continue
        visible = "\n".join(lines[first - 1 : last])
        hidden_before = offsets[first - 1]
        hidden_after = max(0, len(content) - offsets[last])
        return (
            (hidden_before, visible, hidden_after, first, last),
            frames[dropped_count:],
            frames[:dropped_count],
        )
    return None


def _traceback_local_source_window(
    content: str, line: Optional[int], budget: int
) -> Optional[tuple[int, str, int, int, int]]:
    """Exact current bytes around ``line``, line-aligned, within ``budget``.

    The region keeps the largest enclosing definition that fits whole, else
    the referenced line, and is chosen by the Planning source-region selector.
    Returns ``(hidden_before, visible, hidden_after, first_line, last_line)``,
    or ``None`` when the reference is absent or not a line of ``content``.
    """

    from app.services.orchestration.planning.source_materialization import (
        _select_source_region,
    )

    # Newline-delimited, like tracebacks and the region selector; splitlines()
    # would also split on form feeds and shift every later line.
    lines = content.split("\n")
    if not line or not 1 <= line <= len(lines) or budget < 4:
        return None
    offsets = [0]
    for text in lines:
        offsets.append(offsets[-1] + len(text.encode("utf-8")) + 1)
    offsets[-1] = len(content.encode("utf-8"))
    first, last = line, line
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        tree = None
    for node in ast.walk(tree) if tree is not None else ():
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        end = node.end_lineno or node.lineno
        if (
            start <= line <= end
            and end - start > last - first
            and offsets[end] - offsets[start - 1] <= budget
        ):
            first, last = start, end
    region = _select_source_region(
        content,
        budget_bytes=budget,
        match_span=(offsets[first - 1], offsets[last]),
    )
    if region is None:
        return None
    encoded = content.encode("utf-8")
    visible = encoded[region.start_byte : region.end_byte].decode("utf-8")
    if visible.endswith("\n"):
        visible = visible[:-1]
    return (
        len(encoded[: region.start_byte].decode("utf-8")),
        visible,
        len(encoded[region.end_byte :].decode("utf-8")),
        region.start_line,
        region.end_line,
    )


def _truncated_window_label(
    shown_chars: int, total_chars: int, first_line: int, last_line: int
) -> str:
    return (
        f"[TRUNCATED: {shown_chars} of {total_chars} characters shown, lines "
        f"{first_line}-{last_line} only; not complete source truth]"
    )


def _truncated_source_label(shown_chars: int, total_chars: int) -> str:
    return (
        f"[TRUNCATED: {shown_chars} of {total_chars} characters shown; "
        "not complete source truth]"
    )


def _truncation_boundary_line(hidden_chars: int) -> str:
    return (
        f"[TRUNCATION BOUNDARY: {hidden_chars} characters not shown; "
        "do not construct replace_in_file old text across this boundary]"
    )


def _normalize_bounded_debug_repair_source_path(
    raw_path: Any, project_dir: Path
) -> str:
    """Return a safe product Python source path; tests are intentionally excluded."""

    candidate = Path(str(raw_path or "").strip().replace("\\", "/"))
    if not candidate.name or candidate.suffix != ".py":
        return ""
    try:
        resolved = (
            candidate.resolve()
            if candidate.is_absolute()
            else (project_dir / candidate).resolve()
        )
        relative = resolved.relative_to(project_dir.resolve()).as_posix()
    except (OSError, ValueError):
        return ""
    return debug_repair_source_path(relative, project_dir)


def _normalize_bounded_debug_repair_generated_test_path(
    raw_path: Any, project_dir: Path
) -> str:
    """Normalize one already-authorized generated-test path for prompt context."""

    try:
        canonical = declare(raw_path)
        if classify_trust(canonical) is not TrustClass.PRODUCT:
            return ""
        if not is_test_path(canonical.value):
            return ""
        observation = observe(Path(project_dir), canonical)
    except (PathAuthorityError, OSError):
        return ""
    if (
        not observation.exists
        or observation.entry_type.value != "regular_file"
        or observation.symlink_segment
    ):
        return ""
    return canonical.value


def _normalized_generated_test_paths(
    paths: Optional[Iterable[str]],
) -> tuple[str, ...]:
    """Canonicalize the trusted path projection without deriving authority."""

    normalized: list[str] = []
    for raw_path in paths or ():
        try:
            canonical = declare(raw_path)
        except PathAuthorityError:
            continue
        if (
            classify_trust(canonical) is TrustClass.PRODUCT
            and is_test_path(canonical.value)
            and canonical.value not in normalized
        ):
            normalized.append(canonical.value)
    return tuple(normalized)


def debug_repair_editable_grant(grant: Any) -> bool:
    """Whether an Accepted Path Authority grant lets a repair edit the file.

    P51-CORE-02: the executor's rule.  ``existing_readonly`` and
    ``deletion_authorized`` grants are not edit grants.
    """

    return grant is not None and grant.grant_class in {
        GrantClass.EXISTING_MUTABLE,
        GrantClass.CREATION_AUTHORIZED,
    }


def debug_repair_editable_source_paths(
    raw_paths: Iterable[Any], authority: Any, project_dir: Path
) -> list[str]:
    """The one derivation, for every Debug Repair builder, of editable source."""

    editable: list[str] = []
    if authority is None:
        return editable
    for raw_path in raw_paths:
        source_path = debug_repair_source_path(raw_path, project_dir)
        if not source_path or source_path in editable:
            continue
        try:
            declaration = declare(source_path)
        except PathAuthorityError:
            continue
        if debug_repair_editable_grant(authority.grant_for(declaration)):
            editable.append(source_path)
    return editable


def operator_deleted_source_paths(authority: Any) -> tuple[str, ...]:
    """Paths the accepted Plan deletes under the operator's declaration."""

    if authority is None:
        return ()
    return tuple(
        grant.path.value
        for grant in getattr(authority, "grants", ()) or ()
        if grant.grant_class is GrantClass.DELETION_AUTHORIZED
    )


def _missing_module_rule(envelope: Any, deleted_source_paths: Iterable[str]) -> str:
    """The missing-module repair rule, unless the Task deletes that module."""

    deleted = set(deleted_source_paths or ())
    if deleted:
        from app.services.orchestration.diagnostics.evidence_capsule import (
            infer_missing_python_module_target,
        )

        missing = infer_missing_python_module_target(
            "\n".join(
                part
                for part in (envelope.stderr_excerpt, envelope.pytest_excerpt)
                if part
            ),
            Path(envelope.workspace_path or "."),
        )
        if missing in deleted:
            return (
                "If workspace evidence names a missing Python module target that "
                "the Task deletes, do not recreate it; change the code that still "
                "imports it."
            )
    return (
        "If workspace evidence names a missing Python module target, prefer "
        "creating that module file instead of editing only a package __init__.py."
    )


def debug_repair_source_path(raw_path: Any, project_dir: Optional[Path] = None) -> str:
    """Canonical workspace-relative path of a product source file, else ``""``.

    Phase 40C-2: debug repair recognizes source by the repository-wide rules,
    not a ``src/`` prefix, so flat-layout packages (``pkg/mod.py``) count like
    ``src/pkg/mod.py``.  The path must be a canonical Accepted Path Authority
    declaration (no traversal, absolute path, or protected root), classified
    as product content, and not a test.  With ``project_dir``, a symlink in any
    segment also disqualifies it.  Shape only: this grants no authority.
    """

    text = str(raw_path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    try:
        canonical = declare(text)
    except PathAuthorityError:
        return ""
    if classify_trust(canonical) is not TrustClass.PRODUCT:
        return ""
    relative = canonical.value
    if is_test_path(relative):
        return ""
    if not (relative.startswith("src/") or is_import_fact_source(relative)):
        return ""
    if project_dir is not None:
        try:
            if observe(
                Path(project_dir), canonical, include_content=False
            ).symlink_segment:
                return ""
        except (PathAuthorityError, OSError):
            return ""
    return relative


def _traceback_python_paths(envelope: DebugFeedbackEnvelope) -> list[str]:
    text = "\n".join(
        (
            str(envelope.stdout_excerpt or ""),
            str(envelope.stderr_excerpt or ""),
            str(envelope.pytest_excerpt or ""),
        )
    )
    return re.findall(r"(?:[A-Za-z]:)?[^\s:'\"]+\.py", text)


def build_debug_source_api_contract_context_block(
    envelope: DebugFeedbackEnvelope,
    *,
    source_edit_context: bool = False,
    candidate_repair: Optional[Any] = None,
    max_chars: int = 3200,
    compact_max_chars: int = 1500,
) -> tuple[str, dict[str, Any]]:
    """Render the shared source/API capsule for bounded debug source repair."""

    metadata = {
        "source_api_contract_available": False,
        "source_api_contract_included": False,
        "source_api_contract_chars": 0,
        "source_api_contract_compacted": False,
        "source_api_contract_omitted_reason": "not_available",
        "source_api_contract_included_reason": None,
    }
    project_dir = Path(envelope.workspace_path or ".")
    if not project_dir.exists():
        return "", metadata

    try:
        from app.services.orchestration.planning.source_api_contract import (
            build_source_api_contract_capsule,
        )

        capsule = build_source_api_contract_capsule(
            project_dir,
            max_excerpt_chars=450,
        )
    except Exception:
        return "", metadata

    if not capsule.source_modules:
        return "", metadata

    metadata["source_api_contract_available"] = True
    metadata["source_api_contract_omitted_reason"] = None
    included_reason = _debug_repair_source_api_contract_included_reason(
        envelope,
        capsule,
        source_edit_context=source_edit_context,
        candidate_repair=candidate_repair,
    )
    if not included_reason:
        metadata["source_api_contract_omitted_reason"] = "non_python_debug_context"
        return "", metadata

    full_block = _render_debug_source_api_contract_block(capsule, compact=False)
    compact_block = _render_debug_source_api_contract_block(capsule, compact=True)
    block = full_block
    compacted = False
    if len(block) > max_chars and compact_block:
        block = compact_block
        compacted = True
    limit = compact_max_chars if compacted else max_chars
    block = _excerpt(block, limit)
    metadata["source_api_contract_included"] = bool(block)
    metadata["source_api_contract_chars"] = len(block)
    metadata["source_api_contract_compacted"] = compacted
    metadata["source_api_contract_included_reason"] = included_reason
    if not block:
        metadata["source_api_contract_omitted_reason"] = "empty"
    return block, metadata


def _debug_repair_source_api_contract_included_reason(
    envelope: DebugFeedbackEnvelope,
    capsule: Any,
    *,
    source_edit_context: bool,
    candidate_repair: Optional[Any],
) -> Optional[str]:
    if source_edit_context:
        return "source_edit_context"
    if _candidate_repair_touches_python_source(candidate_repair):
        return "python_source_ops"
    if any(_normalize_source_excerpt_path(path) for path in envelope.expected_files):
        return "expected_python_source_files"
    if envelope.failure_class in {"import_error", "module_not_found", "syntax_error"}:
        return "import_error_public_api_risk"
    if any(_normalize_source_excerpt_path(path) for path in envelope.changed_files):
        return "expected_python_source_files"
    context = _debug_failure_context(envelope)
    if _CANNOT_IMPORT_FROM_FILE_RE.search(context):
        return "import_error_public_api_risk"
    if _looks_like_public_api_attribute_error(context):
        return "import_error_public_api_risk"
    lowered_context = context.lower()
    for module, symbols in getattr(capsule, "test_imported_symbols", {}).items():
        if str(module or "").lower() in lowered_context:
            return "import_error_public_api_risk"
        for symbol in symbols:
            if re.search(rf"\b{re.escape(str(symbol))}\b", context):
                return "import_error_public_api_risk"
    return None


def _candidate_repair_touches_python_source(candidate_repair: Optional[Any]) -> bool:
    if candidate_repair is None:
        return False
    if isinstance(candidate_repair, dict):
        path = str(candidate_repair.get("path") or "").strip()
        if _normalize_source_excerpt_path(path):
            return True
        if any(
            _candidate_repair_touches_python_source(candidate_repair.get(key))
            for key in ("ops", "repair", "fix", "candidate")
        ):
            return True
        if len(candidate_repair) == 1:
            value = next(iter(candidate_repair.values()))
            return _candidate_repair_touches_python_source(value)
        return False
    if isinstance(candidate_repair, list):
        return any(
            _candidate_repair_touches_python_source(item) for item in candidate_repair
        )
    return False


def _looks_like_public_api_attribute_error(context: str) -> bool:
    return bool(
        re.search(
            r"AttributeError:\s+module\s+'[A-Za-z_][A-Za-z0-9_.]*'\s+has\s+no\s+attribute\s+'[A-Za-z_][A-Za-z0-9_]*'",
            context,
        )
    )


def _render_debug_source_api_contract_block(capsule: Any, *, compact: bool) -> str:
    lines = [
        "## SOURCE/API CONTRACT CAPSULE",
        "Use this read-only contract to ground bounded debug source repair.",
    ]
    framework_family = getattr(capsule, "framework_family", None)
    if framework_family:
        lines.append(f"framework_family: {framework_family}")
        lines.append(f"- Preserve the detected {framework_family} framework family.")
    lines.extend(
        [
            "- Preserve required public symbols imported by tests.",
            "- Do not add self-imports to restore symbols.",
            "- Do not add physical src. imports inside package code.",
            "- Prefer repairing existing source definitions over re-export hacks.",
            "- Do not rewrite tests unless explicitly requested.",
            "- Prefer canonical source ops under existing source modules.",
        ]
    )
    source_modules = list(getattr(capsule, "source_modules", []) or [])
    if source_modules:
        lines.append("source_modules: " + ", ".join(source_modules[:8]))

    test_imported = dict(getattr(capsule, "test_imported_symbols", {}) or {})
    if test_imported:
        lines.append("test_imported_symbols:")
        for module, symbols in list(test_imported.items())[:8]:
            lines.append(f"- {module}: {', '.join(list(symbols)[:12])}")
        lines.append("required_public_symbols:")
        for module, symbols in list(test_imported.items())[:8]:
            lines.append(f"- {module}: {', '.join(list(symbols)[:12])}")

    public_symbols = dict(getattr(capsule, "public_symbols", {}) or {})
    if public_symbols:
        lines.append("public_symbols:")
        for module, symbols in list(public_symbols.items())[:8]:
            lines.append(f"- {module}: {', '.join(list(symbols)[:12])}")

    if compact:
        return "\n".join(lines).strip()

    source_excerpt = dict(getattr(capsule, "source_excerpt", {}) or {})
    if source_excerpt:
        lines.append("source_excerpt:")
        for module, excerpt in list(source_excerpt.items())[:4]:
            normalized = str(excerpt or "").strip()
            if not normalized:
                continue
            lines.append(f"{module}:")
            lines.append(normalized)
    return "\n".join(lines).strip()


def build_source_step_validation_excerpt_section(
    envelope: DebugFeedbackEnvelope,
    *,
    max_files: int = _SOURCE_STEP_EXCERPT_MAX_FILES,
    per_file_chars: int = _SOURCE_STEP_EXCERPT_PER_FILE_CHARS,
    total_chars: int = _SOURCE_STEP_EXCERPT_TOTAL_CHARS,
) -> str:
    """Render bounded current source excerpts for source-step validation repair."""

    if envelope.failure_class != "source_step_validation":
        return ""

    project_dir = Path(envelope.workspace_path or ".")
    if not project_dir.exists():
        return ""

    excerpts: list[tuple[str, str, bool]] = []
    used_chars = 0
    for raw_path in envelope.changed_files:
        if len(excerpts) >= max_files or used_chars >= total_chars:
            break
        rel_path = _normalize_source_excerpt_path(raw_path)
        if not rel_path:
            continue
        path = project_dir / rel_path
        try:
            resolved = path.resolve()
            resolved.relative_to(project_dir.resolve())
            if not resolved.is_file():
                continue
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        remaining = total_chars - used_chars
        if remaining < 4:
            break
        excerpt_limit = min(per_file_chars, remaining)
        excerpt = _excerpt(text, excerpt_limit)
        if not excerpt:
            continue
        used_chars += len(excerpt)
        excerpts.append((rel_path, excerpt, len(text.strip()) > len(excerpt)))

    if not excerpts:
        return ""

    lines = [
        "Current source excerpts from changed_files:",
        "- Treat these as the current source truth; preserve public imports, classes, and function signatures shown here.",
        "- These current source excerpts have higher priority than inferring source shape from tests alone.",
    ]
    for rel_path, excerpt, truncated in excerpts:
        suffix = " truncated" if truncated else ""
        lines.append(f"--- {rel_path} ({len(excerpt)} chars{suffix})")
        lines.append(excerpt)
    return "\n".join(lines)


def _normalize_source_excerpt_path(path: Any) -> str:
    normalized = _declared_repair_path(path)
    if (
        not normalized
        or normalized.startswith("/")
        or normalized.startswith("~")
        or ".." in Path(normalized).parts
        or not normalized.endswith(".py")
        or normalized.startswith("tests/")
        or normalized.startswith("test/")
    ):
        return ""
    return normalized


def _declared_repair_path(path: Any) -> str:
    """Normalize only a literal ``./`` prefix, then use canonical declaration."""
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    try:
        return declare(strip_current_directory_prefix(raw)).value
    except PathAuthorityError:
        return ""


def _structured_source_repair_applies(
    envelope: DebugFeedbackEnvelope,
    *,
    source_edit_context: bool,
    prior_source_paths: Optional[Iterable[str]],
    test_repair: bool,
) -> bool:
    """Whether this failure must be answered with structured file operations.

    Decided by the failure class and the same accepted scope and source evidence
    the strict parser uses, never by whether optional contract text was rendered.
    """

    if envelope.failure_class not in _SOURCE_REPAIR_FAILURE_CLASSES:
        return False
    return bool(
        envelope.failure_class == "source_step_validation"
        or source_edit_context
        or test_repair
        or any(debug_repair_source_path(path) for path in prior_source_paths or ())
        or _debug_envelope_points_to_source_repair(envelope)
    )


def build_debug_source_contract(
    envelope: DebugFeedbackEnvelope,
    evidence_capsule: Optional[Any] = None,
    *,
    max_chars: int = _DEBUG_SOURCE_CONTRACT_MAX_CHARS,
    prior_source_paths: Optional[Iterable[str]] = None,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
    editable_source_paths: Optional[Iterable[str]] = None,
    deleted_source_paths: Iterable[str] = (),
) -> str:
    """Render the observed source paths and failing assertions of a Python failure.

    ``authorized_generated_test_paths`` is the trusted PRODUCT-06 projection.
    It changes only wording and assertion provenance; it grants no authority.
    With ``editable_source_paths`` (P51-CORE-02) the observed paths are split
    into editable, read-only and operator-deleted; without it the legacy
    "possible" wording is kept.
    """

    if envelope.failure_class not in _SOURCE_REPAIR_FAILURE_CLASSES:
        return ""

    project_dir = Path(envelope.workspace_path or ".")
    context = _debug_failure_context(envelope)
    targets: list[str] = []

    generated_test_paths = _normalized_generated_test_paths(
        authorized_generated_test_paths
    )
    contract = None
    trusted_contract = None
    if project_dir.exists():
        try:
            from app.services.project.source_imports import extract_python_test_contract

            contract = extract_python_test_contract(project_dir)
            # Assertions of a repairable generated test may themselves be the
            # defect, so they are not shown as protected-test evidence.
            trusted_contract = (
                extract_python_test_contract(
                    project_dir, exclude_test_paths=generated_test_paths
                )
                if generated_test_paths
                else contract
            )
        except (OSError, SyntaxError, ValueError):
            contract = None
            trusted_contract = None

    prior_targets: list[str] = []
    for path in prior_source_paths or ():
        normalized = debug_repair_source_path(path, project_dir)
        if normalized:
            _append_unique(prior_targets, normalized, limit=3)

    if prior_targets:
        # The accepted plan's prior source mutations are the strongest target
        # evidence for a verification failure. Package-root imports can make
        # ``extract_python_test_contract`` report ``__init__.py`` even when
        # the implementation under test is a sibling module. Do not let that
        # inferred re-export target override the actual repaired source.
        for path in prior_targets:
            _append_unique(targets, path, limit=3)
    elif contract is not None:
        for path, _reason in list(contract.source_targets) + list(
            contract.missing_source_targets
        ):
            _append_unique(targets, path, limit=3)

    if envelope.failure_class == "source_step_validation":
        for path in envelope.changed_files:
            target = _normalize_source_excerpt_path(path)
            if target:
                _append_unique(targets, target, limit=3)

    for target in _targets_from_evidence(evidence_capsule):
        _append_unique(targets, target, limit=3)

    direct_import_target = _direct_import_error_target(context, project_dir)
    if direct_import_target:
        _append_unique(targets, direct_import_target, limit=3)

    failing_assertions = _captured_failing_assertions(trusted_contract, context)
    if not targets and not failing_assertions:
        return ""

    if generated_test_paths:
        lines = [
            "Debug source contract:",
            "- Existing baseline tests and protected acceptance files are immutable; only the exact authorized generated-test paths below may be repaired.",
            "- A failing authorized generated test is an observation and may itself be incorrect; check it against the source signature and trusted tests.",
            "- Repair the place the evidence shows is wrong: the source, or an input or expectation of an authorized generated test.",
        ]
    else:
        lines = [
            "Debug source contract:",
            "- Existing tests are the failing contract.",
            "- Do not edit tests or verifier commands.",
            "- Repair source code where the evidence shows it is wrong.",
        ]
    if editable_source_paths is not None:
        editable = list(dict.fromkeys(editable_source_paths))
        deleted = set(deleted_source_paths or ())
        lines.append(
            "- Editable source path(s) under the accepted Plan: "
            + (", ".join(editable[:8]) if editable else "none")
        )
        read_only = [p for p in targets if p not in editable and p not in deleted]
        if read_only:
            lines.append(
                "- Read-only source (no edit grant in the accepted Plan; evidence "
                "only, do not change): " + ", ".join(read_only[:3])
            )
        removed = [p for p in targets if p in deleted]
        if removed:
            lines.append(
                "- Deleted by the Task (do not recreate or edit): "
                + ", ".join(removed[:3])
            )
    elif targets:
        lines.append("- Possible source repair path(s):")
        lines.extend(f"  - {target}" for target in targets[:3])
    if failing_assertions:
        lines.append("- Failing assertion(s) from existing or protected tests:")
        lines.extend(f"  - {item}" for item in failing_assertions)
    lines.append("- No placeholder/pass/TODO/export-only fixes.")
    return _excerpt("\n".join(lines), max_chars)


def _debug_failure_context(envelope: DebugFeedbackEnvelope) -> str:
    return "\n".join(
        part
        for part in (
            envelope.failed_command,
            envelope.stdout_excerpt,
            envelope.stderr_excerpt,
            envelope.pytest_excerpt,
            "\n".join(envelope.validator_reasons or []),
        )
        if str(part or "").strip()
    )


def _append_unique(values: list[str], value: str, *, limit: int) -> None:
    cleaned = str(value or "").strip()
    if cleaned and cleaned not in values and len(values) < limit:
        values.append(cleaned)


def _targets_from_evidence(evidence_capsule: Optional[Any]) -> list[str]:
    if evidence_capsule is None:
        return []
    targets: list[str] = []
    results = getattr(evidence_capsule, "results", {}) or {}
    for text in results.values():
        if not isinstance(text, str):
            continue
        for match in re.finditer(r"(?:^|\s)(src/[A-Za-z0-9_./-]+\.py)\b", text):
            _append_unique(targets, match.group(1), limit=3)
    for path in getattr(evidence_capsule, "files_inspected", []) or []:
        cleaned = _declared_repair_path(path)
        if cleaned.startswith("src/") and cleaned.endswith(".py"):
            _append_unique(targets, cleaned, limit=3)
    return targets


def _direct_import_error_target(context: str, project_dir: Path) -> Optional[str]:
    match = _CANNOT_IMPORT_FROM_FILE_RE.search(context)
    if not match:
        return None
    source_path = match.group(3)
    if not source_path:
        return None
    path = Path(source_path)
    try:
        if path.is_absolute():
            return path.resolve().relative_to(project_dir.resolve()).as_posix()
    except (OSError, ValueError):
        return None
    return path.as_posix()


def _captured_failing_assertions(contract: Any, context: str) -> list[str]:
    """Existing-test assertions whose own text appears in the captured failure."""

    lines: list[str] = []
    for assertion in getattr(contract, "assertions", ()) or ():
        rendered = str(assertion or "").strip()
        if rendered and rendered in context:
            _append_unique(lines, rendered, limit=3)
    return lines


def normalize_bounded_debug_repair_payload(
    parsed_data: Any,
    *,
    envelope: Optional[DebugFeedbackEnvelope] = None,
    source_edit_context: bool = False,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> Optional[dict[str, Any]]:
    """Convert a Phase 7F repair array into the legacy debug action shape."""
    return normalize_bounded_debug_repair_payload_detailed(
        parsed_data,
        envelope=envelope,
        source_edit_context=source_edit_context,
        authorized_generated_test_paths=authorized_generated_test_paths,
    ).payload


def parse_bounded_debug_repair_output_strict(
    raw_output: str,
    *,
    envelope: Optional[DebugFeedbackEnvelope] = None,
    source_edit_context: bool = False,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
    accepted_verification: Optional[str] = None,
) -> DebugRepairNormalizationResult:
    """Parse exactly one canonical bounded repair JSON array, once."""

    text = str(raw_output or "")
    try:
        parsed_data = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return _debug_repair_normalization_rejected(text, "json_parse_failed")

    if not isinstance(parsed_data, list) or len(parsed_data) != 1:
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")
    item = parsed_data[0]
    if not isinstance(item, dict):
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")

    fix_type = str(item.get("fix_type") or item.get("repair_type") or "").strip()
    ops_shape = source_edit_context or fix_type == "ops_fix" or "ops" in item
    allowed_keys = (
        {
            "diagnosis",
            "title",
            "repair_type",
            "fix_type",
            "ops",
            "verification_command",
            "expected_files",
        }
        if ops_shape
        else {
            "diagnosis",
            "title",
            "command",
            "verification_command",
            "expected_files",
        }
    )
    if set(item) - allowed_keys:
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_schema")
    if "expected_files" in item and not isinstance(item["expected_files"], list):
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_schema")
    # P46C-02: required explanation.  Only its shape is checked; nothing below
    # or downstream admits an operation because of what it says.
    if "diagnosis" not in item:
        return _debug_repair_normalization_rejected(parsed_data, "missing_diagnosis")
    diagnosis = item["diagnosis"]
    if not isinstance(diagnosis, str) or not diagnosis.strip():
        return _debug_repair_normalization_rejected(parsed_data, "invalid_diagnosis")
    # P51-CORE-18: an over-long explanation is bounded by _repair_explanation,
    # not a reason to discard the operations; raw length stays attributable.
    if ops_shape:
        if fix_type != "ops_fix":
            return _debug_repair_normalization_rejected(
                parsed_data, "unsupported_fix_type"
            )
        if not isinstance(item.get("ops"), list):
            return _debug_repair_normalization_rejected(
                parsed_data, "invalid_ops_fix_ops"
            )
    elif not isinstance(item.get("title"), str) or not item["title"].strip():
        return _debug_repair_normalization_rejected(parsed_data, "missing_title")

    result = normalize_bounded_debug_repair_payload_detailed(
        parsed_data,
        envelope=envelope,
        source_edit_context=source_edit_context,
        authorized_generated_test_paths=authorized_generated_test_paths,
        accepted_verification=accepted_verification,
    )
    if len(diagnosis) > _BOUNDED_DEBUG_REPAIR_DIAGNOSIS_MAX_CHARS:
        result.parsed_shape["diagnosis_chars"] = len(diagnosis)
        result.parsed_shape["diagnosis_truncated_to"] = (
            _BOUNDED_DEBUG_REPAIR_DIAGNOSIS_MAX_CHARS
        )
    return result


def _repair_explanation(item: Mapping[str, Any]) -> str:
    text = item.get("diagnosis") or item.get("title") or "Apply bounded debug repair"
    return str(text)[:_BOUNDED_DEBUG_REPAIR_DIAGNOSIS_MAX_CHARS]


def normalize_bounded_debug_repair_payload_detailed(
    parsed_data: Any,
    *,
    envelope: Optional[DebugFeedbackEnvelope] = None,
    source_edit_context: bool = False,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
    accepted_verification: Optional[str] = None,
) -> DebugRepairNormalizationResult:
    """Convert Phase 7F repair output while preserving invalid-branch details.

    P46C-05A: with ``accepted_verification`` (see ``accepted_step_verification``)
    an ops repair carries that value and the answer's ``verification_command``
    is never read.  With ``None`` the answer must supply it, as before.
    """

    if isinstance(parsed_data, dict):
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")

    if not isinstance(parsed_data, list) or len(parsed_data) != 1:
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")
    item = parsed_data[0]
    if not isinstance(item, dict):
        return _debug_repair_normalization_rejected(parsed_data, "unsupported_shape")

    command = str(item.get("command") or "").strip()
    raw_verification = item.get("verification_command")
    verification_malformed = bool(raw_verification) and not isinstance(
        raw_verification, str
    )
    verification = "" if verification_malformed else str(raw_verification or "").strip()
    unusable_verification = (
        "malformed_verification_command"
        if verification_malformed
        else "missing_verification_command"
    )
    ops = _normalize_durable_source_ops(item.get("ops"))
    item_fix_type = str(item.get("fix_type") or item.get("repair_type") or "").strip()
    explicit_ops_fix = item_fix_type == "ops_fix"
    raw_ops_present = isinstance(item.get("ops"), list)
    if explicit_ops_fix and raw_ops_present and not ops:
        return _debug_repair_normalization_rejected(parsed_data, "invalid_ops_fix_ops")
    if (source_edit_context or explicit_ops_fix) and _ops_have_unauthorized_path(
        ops, authorized_generated_test_paths=authorized_generated_test_paths
    ):
        return _debug_repair_normalization_rejected(
            parsed_data, "unauthorized_source_path"
        )
    if (source_edit_context or explicit_ops_fix) and (
        _ops_touch_source_files(ops)
        or _ops_touch_authorized_generated_tests(
            ops, authorized_generated_test_paths=authorized_generated_test_paths
        )
    ):
        if accepted_verification is not None:
            verification = accepted_verification
        elif not verification:
            return _debug_repair_normalization_rejected(
                parsed_data, unusable_verification
            )
        return DebugRepairNormalizationResult(
            payload={
                "fix_type": "ops_fix",
                "fix": "",
                "analysis": _repair_explanation(item),
                "confidence": "MEDIUM",
                "verification": verification,
                "expected_files": [
                    str(path).strip()
                    for path in _expected_files_from_item(item)
                    if str(path).strip()
                ],
                "ops": ops,
            },
            rejection_reason=None,
            parsed_shape=_debug_repair_parsed_shape(parsed_data),
        )
    if not command:
        return _debug_repair_normalization_rejected(parsed_data, "missing_command")
    if not verification:
        return _debug_repair_normalization_rejected(parsed_data, unusable_verification)

    expected_files = _expected_files_from_item(item)
    if not expected_files:
        expected_files = _derive_zero_test_expected_files(
            command,
            envelope=envelope,
        )

    if not is_runnable_shell_command_fix(command):
        return _debug_repair_normalization_rejected(parsed_data, "non_runnable_command")
    if source_edit_context and not _is_verifier_only_command_fix(command, verification):
        return _debug_repair_normalization_rejected(
            parsed_data, "source_context_command_fix_rejected"
        )
    if _source_repair_command_fix_requires_ops(
        command,
        verification,
        envelope=envelope,
        source_edit_context=source_edit_context,
    ):
        return _debug_repair_normalization_rejected(
            parsed_data, "source_repair_command_fix_rejected"
        )
    if _semantic_pytest_string_edit_repair(command, envelope=envelope):
        return _debug_repair_normalization_rejected(
            parsed_data, "semantic_string_edit_rejected"
        )
    if not _zero_test_repair_creates_semantic_test(
        command,
        expected_files,
        envelope=envelope,
    ):
        return _debug_repair_normalization_rejected(
            parsed_data, "zero_test_repair_missing_semantic_test"
        )

    return DebugRepairNormalizationResult(
        payload={
            "fix_type": "command_fix",
            "fix": command,
            "analysis": _repair_explanation(item),
            "confidence": "MEDIUM",
            "verification": verification,
            "expected_files": [
                str(path).strip() for path in expected_files if str(path).strip()
            ],
        },
        rejection_reason=None,
        parsed_shape=_debug_repair_parsed_shape(parsed_data),
    )


def _expected_files_from_item(item: dict[str, Any]) -> list[Any]:
    expected_files = item.get("expected_files", [])
    if isinstance(expected_files, str):
        expected_files = [expected_files]
    if not isinstance(expected_files, list):
        return []
    return expected_files


def _ops_touch_source_files(ops: Any) -> bool:
    ops = _normalize_durable_source_ops(ops)
    if not isinstance(ops, list):
        return False
    durable_ops = {"replace_in_file", "write_file", "append_file"}
    for op in ops:
        if not isinstance(op, dict):
            continue
        op_name = str(op.get("op") or "").strip()
        if op_name in durable_ops and debug_repair_source_path(op.get("path")):
            return True
    return False


def _ops_have_unauthorized_path(
    ops: Any,
    *,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> bool:
    """True when a durable repair op targets a path no repair may write.

    Traversal, absolute or protected-root paths, orchestration-internal or
    toolchain content, and tests are never debug-repair source targets.
    """

    durable_ops = {"replace_in_file", "write_file", "append_file"}
    generated = set(_normalized_generated_test_paths(authorized_generated_test_paths))
    for op in ops or []:
        if not isinstance(op, dict):
            continue
        if str(op.get("op") or "").strip() not in durable_ops:
            continue
        text = str(op.get("path") or "").strip().replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        try:
            canonical = declare(text)
        except PathAuthorityError:
            return True
        if classify_trust(canonical) is not TrustClass.PRODUCT:
            return True
        if is_test_path(canonical.value) and canonical.value not in generated:
            return True
    return False


def _ops_touch_authorized_generated_tests(
    ops: Any,
    *,
    authorized_generated_test_paths: Optional[Iterable[str]] = None,
) -> bool:
    generated = set(_normalized_generated_test_paths(authorized_generated_test_paths))
    if not generated:
        return False
    for op in ops or []:
        if not isinstance(op, dict):
            continue
        if str(op.get("op") or "").strip() not in {
            "replace_in_file",
            "write_file",
            "append_file",
        }:
            continue
        try:
            canonical = declare(op.get("path"))
        except PathAuthorityError:
            continue
        if canonical.value in generated:
            return True
    return False


def bounded_debug_repair_ops_authority_rejection(
    ops: Any,
    *,
    authority: Any,
    project_dir: Path,
    complete_source_paths: Iterable[str] = (),
    generated_test_paths: Iterable[str] = (),
    appended_test_paths: Iterable[str] = (),
) -> Optional[str]:
    """Reject an accepted ``ops_fix`` that its execution could not justify.

    ``unauthorized_source_path``: the op path is not a recognized source file,
    escapes through a symlink, or the accepted plan's path authority grants no
    access to it.  ``missing_source_provenance``: a ``write_file`` replaces an
    existing file whose complete current content was not in the repair prompt.

    ``appended_test_paths`` admits the path only; the replaced text is bounded
    by ``bounded_debug_repair_effect_rejection`` and again by the executor.
    """

    complete = set(complete_source_paths or ())
    appended = set(_normalized_generated_test_paths(appended_test_paths))
    generated = appended | set(_normalized_generated_test_paths(generated_test_paths))
    for op in ops or []:
        if not isinstance(op, dict):
            continue
        op_name = str(op.get("op") or "").strip()
        if op_name not in {"replace_in_file", "write_file", "append_file"}:
            continue
        relative = debug_repair_source_path(op.get("path"), project_dir)
        if relative:
            if authority is not None and not debug_repair_editable_grant(
                authority.grant_for(declare(relative))
            ):
                return "unauthorized_source_path"
            if (
                op_name == "write_file"
                and (Path(project_dir) / relative).is_file()
                and relative not in complete
            ):
                return "missing_source_provenance"
            continue

        try:
            canonical = declare(op.get("path"))
        except PathAuthorityError:
            return "unauthorized_source_path"
        if (
            canonical.value not in generated
            or not is_test_path(canonical.value)
            or op_name != "replace_in_file"
            or authority is None
        ):
            return "unauthorized_source_path"
        grant = authority.grant_for(canonical)
        if (
            grant is None
            or grant.grant_class
            is not (
                GrantClass.EXISTING_MUTABLE
                if canonical.value in appended
                else GrantClass.CREATION_AUTHORIZED
            )
            or grant.provenance
            not in {
                GrantProvenance.ACCEPTED_PLAN,
                GrantProvenance.TASK_EXPLICIT_SCOPE,
            }
        ):
            return "unauthorized_source_path"
        try:
            observation = observe(project_dir, canonical)
        except (PathAuthorityError, OSError):
            return "unauthorized_source_path"
        if (
            not observation.exists
            or observation.entry_type.value != "regular_file"
            or observation.symlink_segment
        ):
            return "unauthorized_source_path"
    return None


def bounded_debug_repair_effect_rejection(
    ops: Any,
    *,
    project_dir: Path,
    appended_tests: Optional[Mapping[str, AttemptAppendedTest]] = None,
) -> Optional[str]:
    """Reject ops by what they would actually do to the current candidate.

    P46C-01-C4.  An op on an ``appended_tests`` file must stay inside the text
    this attempt wrote and keep what its tests require, and the file must still
    be in the admitted state.
    ``no_content_change``: the ops together leave every file as it is, so a
    rerun could only repeat the failure.  An op whose result is not determined
    here (for example a stale ``old``) is left to the checks that own it.
    """

    def encoded(text: str) -> bytes:
        return text.encode("utf-8", "surrogatepass")

    appended_tests = appended_tests or {}
    before: dict[str, Optional[bytes]] = {}
    after: dict[str, Optional[bytes]] = {}
    undetermined = False
    for op in ops or []:
        try:
            path = declare(op.get("path")).value
            if path not in before:
                target = Path(project_dir) / path
                before[path] = target.read_bytes() if target.is_file() else None
                after[path] = before[path]
                if path in appended_tests and (
                    before[path] != appended_tests[path].content
                ):
                    return "appended_test_candidate_stale"
        except (PathAuthorityError, OSError):
            undetermined = True
            continue
        current, name = after[path], op.get("op")
        if path in appended_tests:
            after[path], rejection = replace_in_attempt_appended_test(
                appended_tests[path], current or b"", op
            )
            if rejection == "appended_test_target_missing":
                undetermined = True
            elif rejection:
                return rejection
            continue
        old, new, content = op.get("old"), op.get("new"), op.get("content")
        if name == "replace_in_file" and isinstance(old, str) and isinstance(new, str):
            if old == new:
                continue
            if current is not None and old and encoded(old) in current:
                after[path] = current.replace(encoded(old), encoded(new), 1)
                continue
        elif name == "write_file" and isinstance(content, str):
            after[path] = encoded(content)
            continue
        elif name == "append_file" and isinstance(content, str):
            after[path] = (current or b"") + encoded(content)
            continue
        undetermined = True
    if before and not undetermined and before == after:
        return "no_content_change"
    return None


def bounded_debug_repair_route_rejection(
    debug_data: Mapping[str, Any], *, project_dir: Path
) -> Optional[str]:
    """Reject a repair whose commands the active execution route cannot run.

    P44-CORE-01: a repair's ``verification`` (and a ``command_fix`` command)
    replaces the step's own, and the retried step applies its ops before that
    verification runs. In C2 mode the same route predicates as Plan admission
    therefore decide here, before any repair mutation. Outside C2 mode both
    predicates admit everything the local executor already admits.
    """

    from app.services.orchestration.validation.validator import ValidatorService

    verification = str(debug_data.get("verification") or "").strip()
    if verification and not ValidatorService._route_admits_verification(
        verification, project_dir
    ):
        return "unsupported_verification_command"
    command = str(debug_data.get("fix") or "").strip()
    if (
        debug_data.get("fix_type") == "command_fix"
        and command
        and not ValidatorService._route_admits_step_commands(
            [command], verification or None, project_dir
        )
    ):
        return "unsupported_step_command"
    return None


def _normalize_durable_source_ops(ops: Any) -> list[dict[str, Any]]:
    if not isinstance(ops, list):
        return []
    return normalize_replacement_ops({"ops": ops})


def _is_verifier_only_command_fix(command: str, verification: Any) -> bool:
    normalized_command = str(command or "").strip()
    normalized_verification = str(verification or "").strip()
    if not normalized_command or normalized_command != normalized_verification:
        return False
    lowered = normalized_command.lower()
    if re.search(
        r"\b(?:sed|perl|tee|cat\s*>|>>?|write_text|replace\(|open\()", lowered
    ):
        return False
    return bool(
        re.search(
            r"\b(?:pytest|python3?\s+-m\s+pytest|npm\s+test|npm\s+run\s+test|make\s+test)\b",
            lowered,
        )
    )


def _source_repair_command_fix_requires_ops(
    command: str,
    verification: Any,
    *,
    envelope: Optional[DebugFeedbackEnvelope],
    source_edit_context: bool,
) -> bool:
    if _is_verifier_only_command_fix(command, verification):
        return False
    if not _command_fix_mutates_source_or_tests(command):
        return False
    return source_edit_context or _debug_envelope_points_to_source_repair(envelope)


def _command_fix_mutates_source_or_tests(command: str) -> bool:
    lowered = str(command or "").strip().lower().replace("\\", "/")
    if not any(marker in lowered for marker in ("src/", "tests/", "test/")):
        return False
    return bool(
        re.search(
            r"\b(?:sed|perl|touch|mkdir|rm|mv|cp|tee)\b|"
            r">>?|write_text|replace\(|open\(|path\(",
            lowered,
        )
    )


def _debug_envelope_points_to_source_repair(
    envelope: Optional[DebugFeedbackEnvelope],
) -> bool:
    if envelope is None:
        return False
    if envelope.failure_class not in {
        "pytest_failure",
        "import_error",
        "module_not_found",
        "runtime_assertion_failure",
        "completion_validation_failed",
        "syntax_error",
    }:
        return False
    context = _debug_failure_context(envelope)
    if re.search(r"\bsrc/[A-Za-z0-9_./-]+\.py\b", context):
        return True
    return bool(
        _direct_import_error_target(context, Path(envelope.workspace_path or "."))
    )


def _debug_repair_normalization_rejected(
    parsed_data: Any,
    reason: str,
) -> DebugRepairNormalizationResult:
    return DebugRepairNormalizationResult(
        payload=None,
        rejection_reason=reason,
        parsed_shape=_debug_repair_parsed_shape(parsed_data),
    )


def _debug_repair_parsed_shape(parsed_data: Any) -> dict[str, Any]:
    shape: dict[str, Any] = {"type": type(parsed_data).__name__}
    if isinstance(parsed_data, dict):
        shape["keys"] = sorted(str(key) for key in parsed_data.keys())[:20]
        fix_type = parsed_data.get("fix_type")
        if fix_type is not None:
            shape["fix_type"] = str(fix_type)
        if "ops" in parsed_data:
            shape["ops_type"] = type(parsed_data.get("ops")).__name__
            if isinstance(parsed_data.get("ops"), list):
                shape["ops_count"] = len(parsed_data.get("ops") or [])
        if "expected_files" in parsed_data:
            shape["expected_files_type"] = type(
                parsed_data.get("expected_files")
            ).__name__
        return shape
    if isinstance(parsed_data, list):
        shape["length"] = len(parsed_data)
        if parsed_data:
            first = parsed_data[0]
            shape["first_item_type"] = type(first).__name__
            if isinstance(first, dict):
                shape["first_item_keys"] = sorted(str(key) for key in first.keys())[:20]
        return shape
    return shape


def _bounded_debug_repair_shape_classification(parsed_data: Any) -> str:
    if isinstance(parsed_data, dict):
        return "top_level_object"
    if isinstance(parsed_data, list):
        if not parsed_data:
            return "empty_list"
        if len(parsed_data) != 1:
            return "multi_repair_item_list"
        if not isinstance(parsed_data[0], dict):
            return "single_item_list_non_object"
        return "single_repair_item_list"
    if parsed_data is None:
        return "null"
    return f"top_level_{type(parsed_data).__name__}"


def _bounded_debug_repair_candidate_operation_count(parsed_data: Any) -> int:
    candidates: list[Any] = []
    if isinstance(parsed_data, dict):
        candidates.append(parsed_data)
    elif isinstance(parsed_data, list):
        candidates.extend(item for item in parsed_data if isinstance(item, dict))
    return sum(
        len(candidate.get("ops") or [])
        for candidate in candidates
        if isinstance(candidate.get("ops"), list)
    )


def build_bounded_debug_repair_observability(
    *,
    request_id: Optional[str],
    provider_response: Any,
    normalized_response: Any,
    parsed_data: Any,
    parser_branch: Optional[str],
    rejection_reason: Optional[str],
    exception_type: Optional[str],
    workspace_mutated: bool,
    parsed_shape: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build bounded, secret-free evidence for a debug-repair rejection."""

    response = provider_response if isinstance(provider_response, dict) else {}
    provider_observability = response.get("provider_response_observability")
    if not isinstance(provider_observability, dict):
        provider_observability = {}
    diagnostics = response.get("diagnostics")
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    parsed_shape = parsed_shape or _debug_repair_parsed_shape(parsed_data)
    normalized_text = str(normalized_response or "")
    provider_classification = (
        provider_observability.get("provider_classification")
        or response.get("backend")
        or diagnostics.get("debug_repair_backend")
        or diagnostics.get("backend")
        or "unknown"
    )
    raw_response_type = provider_observability.get(
        "raw_response_type", type(provider_response).__name__
    )
    raw_response_length = provider_observability.get("raw_response_length")
    if raw_response_length is None:
        raw_response_length = len(str(response.get("output") or ""))
    nested_candidate_keys = parsed_shape.get("first_item_keys", [])
    if not isinstance(nested_candidate_keys, list):
        nested_candidate_keys = []

    return {
        "request_id": str(request_id or "") or None,
        "provider_classification": str(provider_classification),
        "raw_response_type": str(raw_response_type),
        "raw_response_length": int(raw_response_length or 0),
        "raw_top_level_json_type": provider_observability.get(
            "raw_top_level_json_type"
        ),
        "raw_top_level_keys": list(
            provider_observability.get("raw_top_level_keys") or []
        )[:20],
        "raw_nested_candidate_keys": provider_observability.get(
            "raw_nested_candidate_keys", {}
        ),
        "content_type": provider_observability.get(
            "content_type", type(response.get("output")).__name__
        ),
        "parser_branch": str(parser_branch or "unknown"),
        "top_level_json_type": parsed_shape.get("type"),
        "top_level_keys": list(parsed_shape.get("keys") or [])[:20],
        "nested_candidate_keys": list(nested_candidate_keys)[:20],
        "shape_classification": (
            _bounded_debug_repair_shape_classification(parsed_data)
            if parsed_data is not None
            else (
                "empty_list"
                if parsed_shape.get("type") == "list"
                and parsed_shape.get("length") == 0
                else (
                    "multi_repair_item_list"
                    if parsed_shape.get("type") == "list"
                    and int(parsed_shape.get("length") or 0) != 1
                    else str(parsed_shape.get("type") or "unknown")
                )
            )
        ),
        "supported_shapes": list(BOUNDED_DEBUG_REPAIR_SUPPORTED_SHAPES),
        "rejection_code": rejection_reason,
        "exception_type": exception_type,
        "candidate_operations_extracted": _bounded_debug_repair_candidate_operation_count(
            parsed_data
        ),
        "workspace_mutation_occurred": bool(workspace_mutated),
        "normalized_response_type": type(normalized_response).__name__,
        "normalized_response_length": len(normalized_text),
        "normalized_response_sha256": hashlib.sha256(
            normalized_text.encode("utf-8")
        ).hexdigest(),
        "parsed_shape": parsed_shape,
    }


def _semantic_pytest_string_edit_repair(
    command: str,
    *,
    envelope: Optional[DebugFeedbackEnvelope],
) -> bool:
    if envelope is None or envelope.failure_class not in {
        "pytest_failure",
        "completion_validation_failed",
    }:
        return False
    context = " ".join(
        str(part or "")
        for part in (
            envelope.stderr_excerpt,
            envelope.pytest_excerpt,
            envelope.stdout_excerpt,
            " ".join(envelope.validator_reasons or []),
        )
    ).lower()
    if not any(
        marker in context
        for marker in (
            "unrecognized arguments",
            "nameerror",
            "assertionerror",
            "typeerror",
        )
    ):
        return False
    lowered_command = str(command or "").strip().lower()
    if re.search(r"\b(?:pytest|unittest|python3?\s+-m\s+pytest)\b", lowered_command):
        return False
    return bool(
        re.search(
            r"(^|[;&|]\s*)(?:sed|perl)\b|"
            r"\bpython3?\s+-c\s+['\"][^'\"]*(?:replace|write_text|sed)",
            lowered_command,
        )
    )


def _is_zero_test_collect_only_failure(
    envelope: Optional[DebugFeedbackEnvelope],
) -> bool:
    if envelope is None:
        return False
    failed_command = str(envelope.failed_command or "").lower()
    if "pytest" not in failed_command or "--collect-only" not in failed_command:
        return False
    context = " ".join(
        str(part or "")
        for part in (
            envelope.stdout_excerpt,
            envelope.stderr_excerpt,
            envelope.pytest_excerpt,
            " ".join(envelope.validator_reasons or []),
        )
    ).lower()
    return bool(
        envelope.return_code == 5
        or re.search(r"\bcollected\s+0\s+items?\b|\bno tests collected\b", context)
    )


def _zero_test_repair_creates_semantic_test(
    command: str,
    expected_files: Any,
    *,
    envelope: Optional[DebugFeedbackEnvelope],
) -> bool:
    if not _is_zero_test_collect_only_failure(envelope):
        return True

    normalized_command = str(command or "").replace("\\", "/")
    semantic_command = str(command or "").replace("\\n", "\n")
    test_paths = {
        match
        for match in re.findall(
            r"(?:^|[\s'\"=])(tests/test_[A-Za-z0-9_.-]+\.py)\b",
            normalized_command,
        )
    }
    normalized_expected = {
        normalized
        for path in (expected_files or [])
        if (normalized := _declared_repair_path(path))
    }
    declared_test_paths = test_paths.intersection(normalized_expected)
    if not declared_test_paths:
        return False
    if not any(
        re.search(
            rf"(?:>>?|tee(?:\s+-a)?)\s*['\"]?{re.escape(path)}\b",
            normalized_command,
        )
        or re.search(
            rf"(?:path\(\s*['\"]{re.escape(path)}['\"]\s*\)|"
            rf"['\"]{re.escape(path)}['\"])\s*\.write_text\(",
            normalized_command,
            flags=re.IGNORECASE,
        )
        for path in declared_test_paths
    ):
        return False
    if not re.search(r"\bdef\s+test_[A-Za-z0-9_]*\s*\(", semantic_command):
        return False
    return bool(
        re.search(r"\bassert\b", semantic_command)
        or re.search(
            r"\b(?:from\s+[A-Za-z_][A-Za-z0-9_.]*\s+import|"
            r"import\s+[A-Za-z_][A-Za-z0-9_.]*)\b",
            semantic_command,
        )
    )


def _derive_zero_test_expected_files(
    command: str,
    *,
    envelope: Optional[DebugFeedbackEnvelope],
) -> list[str]:
    if not _is_zero_test_collect_only_failure(envelope):
        return []

    normalized_command = str(command or "").replace("\\", "/")
    semantic_command = str(command or "").replace("\\n", "\n")
    test_paths = {
        match
        for match in re.findall(
            r"(?:^|[\s'\"=])(tests/test_[A-Za-z0-9_.-]+\.py)\b",
            normalized_command,
        )
    }
    if len(test_paths) != 1:
        return []

    path = next(iter(test_paths))
    writes_path = bool(
        re.search(
            rf"(?:>>?|tee(?:\s+-a)?)\s*['\"]?{re.escape(path)}\b",
            normalized_command,
        )
        or re.search(
            rf"(?:path\(\s*['\"]{re.escape(path)}['\"]\s*\)|"
            rf"['\"]{re.escape(path)}['\"])\s*\.write_text\(",
            normalized_command,
            flags=re.IGNORECASE,
        )
    )
    if not writes_path:
        return []
    if not re.search(r"\bdef\s+test_[A-Za-z0-9_]*\s*\(", semantic_command):
        return []
    if not (
        re.search(r"\bassert\b", semantic_command)
        or re.search(
            r"\b(?:from\s+[A-Za-z_][A-Za-z0-9_.]*\s+import|"
            r"import\s+[A-Za-z_][A-Za-z0-9_.]*)\b",
            semantic_command,
        )
    ):
        return []
    return [path]
