"""Phase 7F debug feedback envelope helpers.

These helpers capture execution/completion failures as structured evidence.
They do not decide retry policy or execute repair; orchestration callers remain
responsible for those control decisions.
"""

from __future__ import annotations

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
from app.services.orchestration.execution.sandbox_gateway import (
    PYTEST_CONFIG_FILES,
)
from app.services.orchestration.planning.orientation_import_facts import (
    GENERATED_SEGMENTS,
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
from app.services.orchestration.validation.parsing import (
    parse_planning_json_document,
)

# Nothing ran, so no edit of the change can answer it.
_VERIFICATION_REFUSED = "verification_refused_"


_BOUNDED_DEBUG_REPAIR_DIAGNOSIS_MAX_CHARS = 1200
_PYTEST_EXCERPT_MAX_CHARS = 3000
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
        return not self.failure_class.startswith(_VERIFICATION_REFUSED)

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


def pytest_failure_excerpt(*outputs: str) -> str:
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
    """Name the kind of failure; it chooses the evidence Repair is shown."""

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
        # The tool itself, not "fixture 'x' not found" from a pytest run.
        or re.search(r"\b(?:pytest|jest|vitest|mocha)\b[^\n]{0,40}not found", combined)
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
    # The line of its own file where each failing test stopped, when all are shown.
    stopped_at: Mapping[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "collected": self.collected,
            "failing": sorted(self.failing),
            "unreached": None if self.unreached is None else sorted(self.unreached),
            "stopped_at": dict(self.stopped_at),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RepairProgress":
        unreached = value.get("unreached")
        return cls(
            bool(value.get("collected")),
            frozenset(value.get("failing") or ()),
            None if unreached is None else frozenset(unreached),
            dict(value.get("stopped_at") or {}),
        )

    def improves_on(
        self,
        earlier: Optional["RepairProgress"],
        repaired_paths: Optional[Iterable[str]] = None,
    ) -> bool:
        """Collection now works, fewer tests fail, or more reach their check.

        Or the same tests fail, but further down: a check that failed before now
        holds. Lines are only compared in files that the repair is known not to
        have changed (``repaired_paths``). In that order, so every improvement
        is strict and cannot repeat.
        """

        if earlier is None or not self.collected:
            return False
        if not earlier.collected or self.failing < earlier.failing:
            return True
        if (
            self.failing != earlier.failing
            or self.unreached is None
            or earlier.unreached is None
        ):
            return False
        if self.unreached != earlier.unreached:
            return self.unreached < earlier.unreached
        now, before = self.stopped_at, earlier.stopped_at
        return (
            repaired_paths is not None
            and set(now) == set(before) == self.failing
            and not {test.partition("::")[0] for test in now} & set(repaired_paths)
            and all(now[test] >= before[test] for test in now)
            and now != before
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
    lines = {
        (failure.locations[0][0], failure.name): failure.locations[0][1]
        for failure in _pytest_failures(text)
        if failure.locations
    }
    stopped_at = {
        test: lines[place]
        for test in names
        if (
            place := (
                test.partition("::")[0],
                test.partition("::")[2].replace("::", "."),
            )
        )
        in lines
    }
    return RepairProgress(True, names, unreached, stopped_at)


# The Sandbox starts pytest from a ``-c`` script; the traceback of an exception
# that left pytest begins there, unlike one that a test or its process printed.
_LEFT_PYTEST_RE = re.compile(
    r'^Traceback \(most recent call last\):\n  File "<string>", line \d+, in <module>\n'
    r'  File "[^"\n]*/_pytest/config/__init__\.py"',
    re.MULTILINE,
)
_TRACE_FRAME_RE = re.compile(r'^\s*File "([^"\n]+)", line \d+, in (\w+)', re.MULTILINE)
_AFTER_TESTS = {"pytest_sessionfinish", "pytest_terminal_summary", "pytest_unconfigure"}
_BEFORE_TESTS = {
    *("_prepareconfig", "pytest_cmdline_parse", "pytest_load_initial_conftests"),
    *("_do_configure", "pytest_configure", "pytest_sessionstart"),
}


@dataclass(frozen=True)
class PytestStop:
    """pytest itself ended by an error, not by the result of a test."""

    # ``at its start``, ``while running`` or ``after the tests``.
    phase: str
    error: str
    # The installed package that raised it; empty for the project's own code.
    package: str = ""


def pytest_stopped(output: str) -> Optional[PytestStop]:
    """How pytest itself ended, when it did; its exit code is often still 1."""

    text = str(output or "")
    prefix = "INTERNALERROR>"
    trace = "\n".join(
        line.removeprefix(prefix).removeprefix(" ")
        for line in text.splitlines()
        if line.startswith(prefix)
    )
    if not trace:
        starts = [match.start() for match in _LEFT_PYTEST_RE.finditer(text)]
        if not starts:
            return None
        trace = text[starts[-1] :]
    error = next(
        (
            line.strip()
            for line in trace.splitlines()
            if re.match(r"[A-Za-z_][\w.]*(?::|$)", line)
        ),
        "",
    )
    frames = _TRACE_FRAME_RE.findall(trace)
    functions = {function for _path, function in frames}
    phase = "while running"
    if functions & _AFTER_TESTS:
        phase = "after the tests"
    elif functions & _BEFORE_TESTS:
        phase = "at its start"
    raised_in = frames[-1][0] if frames else ""
    project = [
        path for path, _function in frames if not path.startswith(("/", ".", "<"))
    ]
    package = ""
    if raised_in.startswith(f"{DEPENDENCY_DIR}/") and not project:
        package = raised_in.split("/")[1].removesuffix(".py")
    return PytestStop(phase, error[:300], package)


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
    installed package. A plugin that ended pytest this way counts too when no
    test failed. Anything else returns ``[]``: an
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
    stop = pytest_stopped(output)
    if stop and stop.package and not _pytest_failures(output):
        # A plugin, not a test, needed what the Sandbox does not have.
        if not modules and stop.error.startswith(
            ("ModuleNotFoundError:", "ImportError:")
        ):
            modules.append(stop.package)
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
    whatever its message says, and it is never eligible for repair.
    ``baseline_comparison`` is the one recorded with the failed run; it never
    changes the class or eligibility.
    """

    reasons = [str(reason) for reason in (validator_reasons or []) if str(reason)]
    stdout_excerpt = _excerpt(stdout)
    stderr_excerpt = _excerpt(stderr)
    combined_output = "\n".join(part for part in [stdout, stderr, *reasons] if part)
    failure_excerpt = pytest_failure_excerpt(stdout, stderr)
    failure_class = (
        f"{_VERIFICATION_REFUSED}{verification_refusal.get('refusal_class')}"
        if verification_refusal
        else classify_debug_failure(
            failed_command=failed_command,
            stdout=stdout_excerpt,
            # The start of a long run shows no failure at all.
            stderr=f"{stderr_excerpt}\n{failure_excerpt}",
            validator_reasons=reasons,
            return_code=return_code,
        )
    )
    if (
        failure_phase == "step_validation"
        and reasons
        and not return_code
        and not failure_excerpt
        and failure_class in {"unknown", "pytest_failure", "runtime_assertion_failure"}
    ):
        # P51-CORE-55: no run failed, the validator refused the change and says
        # why. Words of the refused line do not make it a test failure. Repair
        # needs the changed files for it, which the general prompt lacks.
        failure_class = "completion_validation_failed"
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
        failure_class=failure_class,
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


def _workspace_relative_path(raw_path: str, project_dir: Path) -> str:
    try:
        root = project_dir.resolve()
        return (root / raw_path).resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return ""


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


def debug_repair_source_path(raw_path: Any, project_dir: Optional[Path] = None) -> str:
    """Canonical workspace-relative path of a file Repair may correct, else ``""``.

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
    if not relative.startswith("src/") and not is_import_fact_source(relative):
        # Data, templates and other text a Plan may write as well. What decides
        # how the tests run is not corrected because they fail.
        *folders, name = relative.split("/")
        if name in PYTEST_CONFIG_FILES or GENERATED_SEGMENTS.intersection(folders):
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


def _without_surrounding_prose(text: str) -> str:
    """The one JSON array of an answer that also has a sentence around it.

    ``text`` unchanged unless exactly one place in it reads as a repair, so
    nothing is chosen between two answers and nothing is completed.
    """

    decoder = json.JSONDecoder()
    found: list[str] = []
    position = text.find("[")
    while position >= 0:
        try:
            value, end = decoder.raw_decode(text, position)
        except json.JSONDecodeError:
            end = position + 1
        else:
            # Not a list inside an answer that is itself incomplete.
            if (
                isinstance(value, list)
                and value
                and isinstance(value[0], dict)
                and "diagnosis" in value[0]
            ):
                found.append(text[position:end])
        position = text.find("[", end)
    return found[0] if len(found) == 1 else text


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
    # The reader of every Plan answer; what it cannot read says why.
    document = parse_planning_json_document(text)
    if document.failure_category in {"invalid_value", "extra_data"}:
        document = parse_planning_json_document(_without_surrounding_prose(text))
    if not document.success:
        rejected = _debug_repair_normalization_rejected(text, "json_parse_failed")
        rejected.parsed_shape["parse_failure"] = document.failure_category
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            rejected.parsed_shape["parse_failure_at"] = exc.pos
            rejected.parsed_shape["parse_failure_text"] = text[
                max(0, exc.pos - 80) : exc.pos + 40
            ]
        return rejected
    parsed_data = document.parsed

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
