"""Candidate-owned focused verification selection and execution."""

from __future__ import annotations

import configparser
import difflib
from dataclasses import dataclass, field, replace
import errno
import hashlib
from functools import partial
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Sequence

from app.services.orchestration.execution.python_resolution import (
    ProjectPythonResolutionError,
    resolve_project_python,
)
from app.services.orchestration.types import CandidateFinding
from app.services.orchestration.validation.integrity import is_python_test_path

from .integrity import generated_tests, is_product_source_path
from .path_authority import (
    EntryType,
    PathAuthorityError,
    PathDeclarationError,
    declare,
    observe,
)
from .workspace_guard import TaskWorkspaceViolationError, normalize_path_reference


@dataclass(frozen=True)
class CandidateVerificationSelection:
    command: str
    source: str
    paths: tuple[str, ...]
    fallback: bool = False


@dataclass(frozen=True)
class CandidateStaticPolicy:
    """Project-owned admission for optional candidate style tools."""

    black_admitted: bool = False
    black_source: str | None = None
    flake8_admitted: bool = False
    flake8_source: str | None = None

    def to_dict(self) -> dict[str, dict[str, Any]]:
        return {
            "black": {
                "admitted": self.black_admitted,
                "source": self.black_source,
            },
            "flake8": {
                "admitted": self.flake8_admitted,
                "source": self.flake8_source,
            },
        }


@dataclass(frozen=True)
class CandidateCheckRun:
    selection: CandidateVerificationSelection
    findings: tuple[CandidateFinding, ...]
    commands_run: tuple[str, ...]
    static_policy: CandidateStaticPolicy = field(default_factory=CandidateStaticPolicy)
    # PR20-A1: present only when task acceptance verification is enabled.
    task_acceptance: dict[str, Any] | None = None
    focused_pytest_result: dict[str, Any] | None = None
    # Subset of commands_run answered by an identical earlier contained run.
    commands_reused: tuple[str, ...] = ()
    # What the candidate's own new or edited tests did on the unfixed baseline.
    generated_test_baseline: dict[str, Any] | None = None
    # Changed statements that none of the candidate's selected tests executes.
    untested_changes: dict[str, Any] | None = None
    # What the original version of edited or removed tests says of the change.
    original_test_versions: dict[str, Any] | None = None
    # Tests that failed on the changes this candidate continues, and now.
    earlier_failures: dict[str, Any] | None = None
    # What the TypeScript compiler reports for the candidate and the original.
    type_check: dict[str, Any] | None = None


@dataclass(frozen=True)
class TaskAcceptanceCommand:
    text: str
    pytest_args: tuple[str, ...]


@dataclass(frozen=True)
class TaskAcceptanceExtraction:
    """Pytest commands stated in one task-owned acceptance section."""

    section_found: bool
    extracted: tuple[str, ...]
    admitted: tuple[TaskAcceptanceCommand, ...]
    refused: tuple[dict[str, str], ...]
    ignored: tuple[dict[str, str], ...]
    required: bool = False


_ACCEPTANCE_HEADING = re.compile(r"^\s*acceptance criteria:(.*)$", re.IGNORECASE)
_INDEPENDENT_ACCEPTANCE_HEADING = re.compile(
    r"^\s*independent acceptance contract\s*\(required\)\s*:(.*)$",
    re.IGNORECASE,
)
# A later unindented, non-list "Heading:" line closes the acceptance section.
_SECTION_HEADING = re.compile(r"^[A-Za-z][^`]*:\s*$")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_PYTEST_WORD = re.compile(r"(?<![\w.-])pytest(?![\w./-])")
_DECLARED_FORM_ORDER = (
    "planner",
    "markdown",
    "bold",
    "bullet",
    "no_colon",
    "parenthetical",
    "singular",
    "inline",
)
_REQUEST_CHANGES_FEEDBACK_HEADING = re.compile(
    r"^\s*Operator request-changes feedback \(not acceptance criteria\):\s*$",
    re.IGNORECASE,
)
_DECLARED_ACCEPTANCE_HEADINGS = (
    (
        "planner",
        re.compile(
            r"^\s*planner\s+acceptance\s+criteria\s*:(?P<content>.*)$",
            re.IGNORECASE,
        ),
    ),
    (
        "markdown",
        re.compile(
            r"^\s*#{1,6}[ \t]+acceptance\s+criteria"
            r"(?:(?:[ \t]*:)(?P<content>.*))?[ \t]*$",
            re.IGNORECASE,
        ),
    ),
    (
        "bold",
        re.compile(
            r"^\s*\*\*[ \t]*acceptance\s+criteria:[ \t]*\*\*" r"(?P<content>.*)$",
            re.IGNORECASE,
        ),
    ),
    (
        "bullet",
        re.compile(
            r"^\s*[-*+][ \t]+acceptance\s+criteria"
            r"(?:(?:[ \t]*:)(?P<content>.*))?[ \t]*$",
            re.IGNORECASE,
        ),
    ),
    (
        "no_colon",
        re.compile(r"^\s*acceptance\s+criteria\s*$", re.IGNORECASE),
    ),
    (
        "parenthetical",
        re.compile(
            r"^\s*acceptance\s+criteria[ \t]*\([^()\n]+\)" r"[ \t]*:(?P<content>.*)$",
            re.IGNORECASE,
        ),
    ),
    (
        "singular",
        re.compile(
            r"^\s*acceptance\s+criterion[ \t]*:(?P<content>.*)$",
            re.IGNORECASE,
        ),
    ),
    (
        "inline",
        re.compile(
            r"^[^\n]*[.!?][ \t]+acceptance\s+criteria[ \t]*:" r"(?P<content>.*)$",
            re.IGNORECASE,
        ),
    ),
)
_DECLARED_MARKDOWN_SECTION_HEADING = re.compile(r"^\s*#{1,6}(?:\s|$)")
_SHELL_METACHARACTERS = frozenset(";&|<>$`(){}[]*?!~#\\'\"\n")
_PYTEST_FLAGS = frozenset(
    {
        "-q",
        "-qq",
        "-v",
        "-vv",
        "-x",
        "-s",
        "-ra",
        "--quiet",
        "--verbose",
        "--exitfirst",
        "--tb=auto",
        "--tb=long",
        "--tb=short",
        "--tb=line",
        "--tb=native",
        "--tb=no",
    }
)


def _sections_for_heading(task_prompt: str, heading_pattern: re.Pattern) -> list[str]:
    sections: list[str] = []
    current: list[str] | None = None
    for line in str(task_prompt or "").splitlines():
        heading = heading_pattern.match(line)
        if heading:
            if current is not None:
                sections.append("\n".join(current))
            current = [heading.group(1)]
        elif current is not None:
            if _SECTION_HEADING.match(line):
                sections.append("\n".join(current))
                current = None
            else:
                current.append(line)
    if current is not None:
        sections.append("\n".join(current))
    return sections


def _acceptance_sections(task_prompt: str) -> list[str]:
    return _sections_for_heading(task_prompt, _ACCEPTANCE_HEADING)


def _independent_acceptance_sections(task_prompt: str) -> list[str]:
    return _sections_for_heading(task_prompt, _INDEPENDENT_ACCEPTANCE_HEADING)


def task_prompt_requires_independent_acceptance(task_prompt: str) -> bool:
    """Return whether the persisted task explicitly requires its contract."""

    return bool(_independent_acceptance_sections(task_prompt))


def _declared_acceptance_heading(line: str) -> tuple[str, str] | None:
    if _REQUEST_CHANGES_FEEDBACK_HEADING.match(line):
        return None
    for form, pattern in _DECLARED_ACCEPTANCE_HEADINGS:
        match = pattern.match(line)
        if match:
            return form, match.groupdict().get("content") or ""
    return None


def declared_acceptance_forms(task_prompt: str) -> tuple[dict, ...]:
    """Observe non-canonical acceptance declarations without granting authority.

    Each recognized form is returned once, in stable form order. Repeated
    declarations of the same form aggregate their pytest-span counts. A span
    is counted when it is a single-line backtick span containing the same
    pytest word accepted by the canonical extractor; it is never admitted,
    refused, or executed here.
    """

    counts: dict[str, int] = {}
    current_form: str | None = None
    current_lines: list[str] = []

    def finish_current() -> None:
        if current_form is None:
            return
        counts[current_form] = counts.get(current_form, 0) + sum(
            1
            for span in _CODE_SPAN.findall("\n".join(current_lines))
            if _PYTEST_WORD.search(span.strip())
        )

    for line in str(task_prompt or "").splitlines():
        heading = _declared_acceptance_heading(line)
        if heading is not None:
            finish_current()
            current_form, content = heading
            current_lines = [content]
            continue

        if current_form is not None and (
            _ACCEPTANCE_HEADING.match(line)
            or _SECTION_HEADING.match(line)
            or _DECLARED_MARKDOWN_SECTION_HEADING.match(line)
        ):
            finish_current()
            current_form = None
            current_lines = []
            continue

        if current_form is not None:
            current_lines.append(line)

    finish_current()
    return tuple(
        {"form": form, "pytest_span_count": counts[form]}
        for form in _DECLARED_FORM_ORDER
        if form in counts
    )


def _admit_pytest_command(
    text: str, project_dir: Path | None
) -> tuple[TaskAcceptanceCommand | None, str]:
    if any(char in _SHELL_METACHARACTERS for char in text):
        return None, "shell_metacharacter"
    tokens = text.split()
    if tokens[:1] == ["pytest"]:
        args = tokens[1:]
    elif tokens[:1] in (["python"], ["python3"]) and tokens[1:3] == ["-m", "pytest"]:
        args = tokens[3:]
    else:
        return None, "unsupported_executable"
    admitted_args: list[str] = []
    for arg in args:
        if arg.startswith("-"):
            if arg not in _PYTEST_FLAGS:
                return None, "unsupported_pytest_option"
            admitted_args.append(arg)
            continue
        raw_path, separator, node = arg.partition("::")
        if "=" in raw_path:
            return None, "unsupported_argument"
        if Path(raw_path).is_absolute():
            return None, "absolute_path"
        if ".." in Path(raw_path).parts:
            return None, "path_traversal"
        path = raw_path
        if project_dir is not None:
            try:
                path = normalize_path_reference(raw_path, project_dir.resolve())
            except TaskWorkspaceViolationError:
                return None, "path_escapes_workspace"
            if Path(path).is_absolute():
                return None, "path_escapes_workspace"
        admitted_args.append(f"{path}{separator}{node}")
    return TaskAcceptanceCommand(text=text, pytest_args=tuple(admitted_args)), ""


def _extract_pytest_commands(
    sections: list[str],
    *,
    project_dir: Path | None,
    required: bool,
) -> TaskAcceptanceExtraction:
    extracted: list[str] = []
    admitted: list[TaskAcceptanceCommand] = []
    refused: list[dict[str, str]] = []
    ignored: list[dict[str, str]] = []
    for section in sections:
        for span in _CODE_SPAN.findall(section):
            text = span.strip()
            if not text:
                continue
            if not _PYTEST_WORD.search(text):
                ignored.append({"text": text, "reason": "not_pytest_command"})
                continue
            extracted.append(text)
            command, reason = _admit_pytest_command(text, project_dir)
            if command is None:
                refused.append({"command": text, "reason": reason})
            elif command not in admitted:
                admitted.append(command)
    return TaskAcceptanceExtraction(
        section_found=bool(sections),
        extracted=tuple(extracted),
        admitted=tuple(admitted),
        refused=tuple(refused),
        ignored=tuple(ignored),
        required=required,
    )


def task_acceptance_pytest_commands(
    task_prompt: str, *, project_dir: Path | None = None
) -> TaskAcceptanceExtraction:
    """Extract pytest commands quoted in the task's ordinary acceptance section.

    Only backtick-quoted spans inside an ``Acceptance criteria:`` section are
    considered, and only spans naming ``pytest`` are command candidates.
    Nothing is executed here; with ``project_dir`` path arguments must also
    resolve (symlinks included) inside the workspace.
    """

    return _extract_pytest_commands(
        _acceptance_sections(task_prompt),
        project_dir=project_dir,
        required=False,
    )


def independent_acceptance_pytest_commands(
    task_prompt: str, *, project_dir: Path | None = None
) -> TaskAcceptanceExtraction:
    """Extract the operator-required independent acceptance command(s)."""

    return _extract_pytest_commands(
        _independent_acceptance_sections(task_prompt),
        project_dir=project_dir,
        required=True,
    )


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _has_config_section(path: Path, section: str) -> bool:
    try:
        parser = configparser.ConfigParser(interpolation=None)
        with path.open(encoding="utf-8") as config_file:
            parser.read_file(config_file)
        return parser.has_section(section)
    except (configparser.Error, OSError, UnicodeError):
        return False


def discover_candidate_static_policy(project_dir: Path) -> CandidateStaticPolicy:
    """Admit optional style gates only from root project-owned configuration."""

    black_source: str | None = None
    pyproject = project_dir / "pyproject.toml"
    if _is_file(pyproject):
        try:
            document = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            document = {}
        tool = document.get("tool")
        if isinstance(tool, Mapping) and isinstance(tool.get("black"), Mapping):
            black_source = "pyproject.toml:[tool.black]"

    flake8_source: str | None = None
    flake8_file = project_dir / ".flake8"
    if _is_file(flake8_file):
        flake8_source = ".flake8"
    else:
        for name in ("setup.cfg", "tox.ini"):
            config_path = project_dir / name
            if _is_file(config_path) and _has_config_section(config_path, "flake8"):
                flake8_source = f"{name}:[flake8]"
                break

    return CandidateStaticPolicy(
        black_admitted=black_source is not None,
        black_source=black_source,
        flake8_admitted=flake8_source is not None,
        flake8_source=flake8_source,
    )


def _whitespace_requirement_is_applicable(
    *,
    task_prompt: str,
    acceptance_task_prompt: str | None,
    static_policy: CandidateStaticPolicy,
) -> bool:
    """Admit blocking whitespace only from existing explicit policy signals."""

    task_text = " ".join(
        str(value or "") for value in (task_prompt, acceptance_task_prompt)
    ).lower()
    requirement_markers = (
        "trailing whitespace",
        "trailing spaces",
        "whitespace check",
        "git diff --check",
        "clean diff",
        "format the code",
        "formatting command",
        "formatting requirement",
    )
    if not any(marker in task_text for marker in requirement_markers):
        return bool(static_policy.black_admitted or static_policy.flake8_admitted)

    # A mention is not an admission. Preserve explicit negative instructions
    # and historical/context-only references as non-applicable; interpreting
    # arbitrary natural language beyond these bounded forms belongs to the
    # existing acceptance owner, not Candidate Validation.
    negative_patterns = (
        r"\b(?:do not|don't|never|avoid)\b.{0,100}(?:git diff --check|format|trailing whitespace|whitespace)",
        r"\b(?:preserve|keep)\b.{0,100}(?:trailing spaces|trailing whitespace)",
        r"\b(?:historical|previously|formerly|context only)\b.{0,100}(?:git diff --check|format|trailing whitespace|whitespace)",
        r"(?:git diff --check|format|trailing whitespace|whitespace).{0,100}\b(?:historical|previously|formerly|context only)\b",
    )
    if any(re.search(pattern, task_text) for pattern in negative_patterns):
        return bool(static_policy.black_admitted or static_policy.flake8_admitted)

    positive_patterns = (
        r"\b(?:acceptance|requirement|required|must|strict|enforce)\b.{0,100}(?:git diff --check|format|trailing whitespace|whitespace|clean diff)",
        r"\b(?:run|execute|apply|ensure)\b.{0,60}(?:git diff --check|format the code|clean diff)",
        r"\b(?:no|without)\s+trailing whitespace\b",
    )
    return bool(
        any(re.search(pattern, task_text) for pattern in positive_patterns)
        or static_policy.black_admitted
        or static_policy.flake8_admitted
    )


def candidate_delta_identity(
    change_set: Mapping[str, Any], *, project_dir: Path | None = None
) -> str:
    """Stable identity for the exact candidate file delta."""

    target_root = project_dir
    if target_root is None and change_set.get("target_path"):
        target_root = Path(str(change_set["target_path"]))
    content_digests: dict[str, str] = {}
    if target_root is not None:
        target_root = target_root.resolve()
        for key in ("added_files", "modified_files"):
            for raw_path in change_set.get(key) or []:
                try:
                    path = normalize_path_reference(str(raw_path), target_root)
                except TaskWorkspaceViolationError:
                    content_digests[str(raw_path)] = "invalid_path"
                    continue
                candidate = target_root / path
                content_digests[path] = (
                    hashlib.sha256(candidate.read_bytes()).hexdigest()
                    if candidate.is_file()
                    else "missing"
                )
    identity_payload = {
        key: sorted(str(path) for path in (change_set.get(key) or []))
        for key in ("added_files", "modified_files", "deleted_files")
    }
    identity_payload["content_sha256"] = content_digests
    digest = hashlib.sha256(
        json.dumps(identity_payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"sha256:{digest}"


def candidate_observed_paths(change_set: Mapping[str, Any]) -> tuple[str, ...]:
    """Return canonical paths observed by the Change Set.

    This is an observation projection only.  It deliberately has no
    authorization vocabulary and cannot consult or manufacture a grant.
    Accepted Path Authority is supplied separately by the Candidate Validator.
    """

    paths: list[str] = []
    for key in ("added_files", "modified_files", "deleted_files"):
        for raw_path in change_set.get(key) or []:
            try:
                path = declare(str(raw_path)).value
            except PathDeclarationError:
                continue
            if path != "." and path not in paths:
                paths.append(path)
    return tuple(paths)


def _pytest_selection(
    project_dir: Path,
    paths: Sequence[str],
    *,
    source: str,
    fallback: bool = False,
) -> CandidateVerificationSelection:
    python = shlex.quote(_candidate_python(project_dir))
    quoted_paths = " ".join(shlex.quote(path) for path in paths)
    return CandidateVerificationSelection(
        command=f"{python} -m pytest {quoted_paths}".rstrip(),
        source=source,
        paths=tuple(paths),
        fallback=fallback,
    )


def _candidate_python(project_dir: Path) -> str:
    """Use candidate-local Python, otherwise the running Orchestrator environment."""

    return resolve_project_python(project_dir)


def _python_unavailable_finding(exc: ProjectPythonResolutionError) -> CandidateFinding:
    return CandidateFinding(
        rule_id="candidate_python_unavailable",
        source="python_resolution",
        category="infrastructure",
        severity="error",
        attribution="unknown",
        repairable=False,
        message="Candidate verification interpreter could not be resolved",
        evidence={"error": str(exc)},
    )


def existing_regression_tests(
    project_dir: Path, changed_paths: Sequence[str]
) -> list[str]:
    """The project's own test files named after the changed source files."""

    found: list[str] = []
    for changed_path in changed_paths:
        path = Path(changed_path)
        if path.suffix != ".py" or is_python_test_path(changed_path, project_dir):
            continue
        test_name = f"test_{path.stem}.py"
        for candidate in (
            path.parent / "tests" / test_name,
            Path("tests") / test_name,
            path.parent / test_name,
        ):
            text = candidate.as_posix()
            if (project_dir / candidate).is_file() and text not in found:
                found.append(text)
    return found


def select_candidate_verification(
    *,
    project_dir: Path,
    change_set: Mapping[str, Any],
    plan: Sequence[Mapping[str, Any]],
    task_prompt: str,
    allow_broad_fallback: bool = False,
    observed_scope: Sequence[str] | None = None,
    verification_scope: Sequence[str] | None = None,
    without_plan: bool = False,
) -> CandidateVerificationSelection:
    """Select the smallest deterministic test scope owned by the candidate.

    A Plan's own steps ran the project's tests of the changed source.
    ``without_plan`` nothing did, so they run beside the tests that changed.
    """

    observed_paths = tuple(
        candidate_observed_paths(change_set)
        if observed_scope is None
        else (str(path) for path in observed_scope)
    )
    scoped_paths = tuple(
        observed_paths
        if verification_scope is None
        else (str(path) for path in verification_scope)
    )
    changed_python_tests = tuple(
        path
        for path in observed_paths
        if is_python_test_path(path, project_dir) and (project_dir / path).is_file()
    )
    if changed_python_tests:
        beside = (
            existing_regression_tests(project_dir, scoped_paths) if without_plan else []
        )
        return _pytest_selection(
            project_dir,
            tuple(dict.fromkeys((*changed_python_tests, *beside))),
            source="candidate_changed_python_tests",
        )

    declared_tests: list[str] = []
    for step in plan:
        verification = str(step.get("verification") or "")
        try:
            tokens = shlex.split(verification)
        except ValueError:
            tokens = []
        for token in tokens:
            raw_path = token.split("::", 1)[0]
            if not raw_path.endswith(".py"):
                continue
            try:
                path = normalize_path_reference(raw_path, project_dir)
            except TaskWorkspaceViolationError:
                continue
            if not is_python_test_path(path, project_dir):
                continue
            if (project_dir / path).is_file() and path not in declared_tests:
                declared_tests.append(path)
    if declared_tests:
        return _pytest_selection(
            project_dir,
            declared_tests,
            source="plan_declared_focused_tests",
        )

    regression_tests = existing_regression_tests(project_dir, scoped_paths)
    if regression_tests:
        return _pytest_selection(
            project_dir,
            regression_tests,
            source="deterministic_existing_regression_tests",
        )

    if allow_broad_fallback and (
        (project_dir / "pytest.ini").is_file() or (project_dir / "tests").is_dir()
    ):
        return _pytest_selection(
            project_dir,
            (),
            source="explicit_repository_pytest_fallback",
            fallback=True,
        )

    return CandidateVerificationSelection(
        command="",
        source="no_trustworthy_focused_tests",
        paths=(),
        fallback=False,
    )


_COMMAND_OUTPUT_LIMIT = 12000
_MIDDLE_LEFT_OUT = "\n[middle left out]\n"


def _run_command(
    *, project_dir: Path, command: str, timeout_seconds: int
) -> tuple[int | None, str]:
    returncode, output = _execute_command(
        project_dir=project_dir, command=command, timeout_seconds=timeout_seconds
    )
    if returncode is None:
        return returncode, _with_timeout_marker(output, timeout_seconds)
    if len(output) > _COMMAND_OUTPUT_LIMIT:
        # pytest names the failures and its result last.
        half = _COMMAND_OUTPUT_LIMIT // 2
        output = f"{output[:half]}{_MIDDLE_LEFT_OUT}{output[-half:]}"
    return returncode, output


def _contained_snapshot_digest(project_dir: Path) -> str | None:
    """Identity of everything a contained run would read, or None without one."""

    from app.services.orchestration.execution.sandbox_gateway import (
        SandboxSnapshotRejected,
        build_workspace_snapshot,
        sandbox_c2_mode_enabled,
    )

    if not sandbox_c2_mode_enabled():
        return None
    try:
        return build_workspace_snapshot(project_dir)[1]
    except (SandboxSnapshotRejected, OSError):
        return None


def _with_timeout_marker(output: str, timeout_seconds: int) -> str:
    return (output + f"\nTimed out after {timeout_seconds}s").strip()


def _combined_output(stdout: str | bytes | None, stderr: str | bytes | None) -> str:
    # TimeoutExpired carries raw bytes even in text mode; decode, never repr.
    parts = (
        part.decode("utf-8", errors="replace") if isinstance(part, bytes) else part
        for part in (stdout, stderr)
    )
    return "\n".join(part.strip() for part in parts if part and part.strip())


def _execute_command(
    *,
    project_dir: Path,
    command: str,
    timeout_seconds: int,
    report_outcomes: bool = False,
) -> tuple[int | None, str]:
    """Run ``command`` and return its complete combined output (uncapped).

    A None returncode means the command timed out; the output is then only what
    was captured before the deadline, without the runner's timeout marker.
    ``report_outcomes`` asks a contained pytest run for each test's outcome.
    """
    from app.services.orchestration.execution.sandbox_gateway import (
        LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE,
        execute_candidate_command_in_sandbox,
        local_workspace_execution_admitted,
        sandbox_c2_mode_enabled,
    )

    if sandbox_c2_mode_enabled():
        # P43-PRODUCT-23A: contained, never local; see the Gateway contract.
        return execute_candidate_command_in_sandbox(
            project_dir=project_dir,
            command=command,
            timeout_seconds=timeout_seconds,
            report_outcomes=report_outcomes,
        )
    if not local_workspace_execution_admitted():
        # P46B-01: no containment boundary; same contract as a Gateway refusal
        # (OSError = never started: a failed check, never a pass or fallback).
        raise OSError(f"{LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE}:candidate_validation")
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTEST_ADDOPTS"] = (
        str(env.get("PYTEST_ADDOPTS") or "") + " -p no:cacheprovider"
    ).strip()
    # A cleanup failure after the process ran must not discard its real result;
    # creation failures still raise (the process never started).
    with tempfile.TemporaryDirectory(
        prefix="candidate-validation-pycache-", ignore_cleanup_errors=True
    ) as cache:
        env["PYTHONPYCACHEPREFIX"] = cache
        try:
            completed = subprocess.run(
                shlex.split(command),
                cwd=project_dir,
                shell=False,
                capture_output=True,
                # Same UTF-8 replacement decoding as the timeout path: invalid
                # output bytes never mask the process's real return code.
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            return None, _combined_output(exc.stdout, exc.stderr)
    return completed.returncode, _combined_output(completed.stdout, completed.stderr)


def _known_endless_run(project_dir: Path, command: str) -> tuple[None, str] | None:
    """The stopped run, when a Step saw it end so on this very candidate."""

    from app.services.orchestration.execution.baseline_comparison import (
        known_endless_run,
    )
    from app.services.orchestration.execution.sandbox_gateway import (
        current_sandbox_execution_context,
        sandbox_c2_mode_enabled,
        sandbox_pytest_arguments,
    )

    context = current_sandbox_execution_context()
    arguments = sandbox_pytest_arguments(command, project_dir)
    if context is None or not arguments or not sandbox_c2_mode_enabled():
        return None
    record = known_endless_run(context, project_dir=project_dir, pytest_args=arguments)
    return (None, record) if record else None


def _ended_by_environment(
    returncode: int | None, output: str, original: Path
) -> tuple[str, str] | None:
    """Why the Sandbox, not a test or the project, ended this run: kind and text.

    Nothing is concluded from output with a part left out: it may hold a failure.
    """

    from app.services.orchestration.diagnostics.debug_feedback import (
        observed_pytest_failures,
        pytest_stopped,
        unavailable_baseline_modules,
    )

    if returncode in {0, None} or _MIDDLE_LEFT_OUT in output:
        return None
    stopped = pytest_stopped(output)
    if returncode in {2, 4} or stopped:
        modules = unavailable_baseline_modules(output, original)
        if modules:
            return "module_unavailable", (
                "pytest could not run these tests: the Sandbox does not have "
                f"{', '.join(modules)}, which the project already used"
            )
    if not stopped or not stopped.package:
        return None
    if observed_pytest_failures(output)["failures"]:
        return None
    return "pytest_stopped", (
        f"pytest itself ended {stopped.phase} in the installed package "
        f"{stopped.package}: {stopped.error}"
    )


def _compared_failures(
    project_dir: Path, command: str, output: str, *, always_reviewed: bool = False
) -> dict[str, Any]:
    """The comparison, and whether it leaves the failures to the review.

    That is so when every failure is older, the attempt's own or gone. Nothing is
    repaired after Completion, so a failing test the candidate added is left to
    the review here. The absence of new failures is not evidence for the change:
    Completion holds every such candidate for review, as it does one that no test
    covers. Otherwise the run failed. Empty when nothing could be compared.

    ``always_reviewed``: nothing publishes this candidate without a reviewer. Then
    failures that are all as old as the project are named to the reviewer, also
    without an added test and also when the change may reach them.
    """

    from app.services.orchestration.execution.baseline_comparison import (
        compare_with_original_project,
        describe_comparison,
    )
    from app.services.orchestration.execution.sandbox_gateway import (
        current_sandbox_execution_context,
        sandbox_c2_mode_enabled,
        sandbox_pytest_arguments,
    )

    context = current_sandbox_execution_context()
    arguments = sandbox_pytest_arguments(command, project_dir)
    if context is None or not arguments or not sandbox_c2_mode_enabled():
        return {}
    comparison = compare_with_original_project(
        context,
        project_dir=project_dir,
        pytest_args=arguments,
        output=output,
        repair_is_over=True,
    )
    if comparison is None:
        return {}
    return {
        "summary": describe_comparison(comparison),
        "left_to_review": comparison.may_continue
        or (always_reviewed and comparison.only_older_failures),
        "baseline_comparison": comparison.to_dict(),
    }


def earlier_failures_record(
    earlier: Sequence[Mapping[str, Any]],
    *,
    passed: Collection[str] = (),
    failing: Collection[str] = (),
    files_run_again: bool = False,
) -> dict[str, Any]:
    """Failures of the changes this one continues, by what is known of them now."""

    tests = list(dict.fromkeys(test for item in earlier for test in item["tests"]))
    files = sorted({path for item in earlier for path in item.get("files") or ()})
    return {
        # Files with failures that no record names, or with no complete result.
        **(
            {"unnamed": {"files": files, "run_again": files_run_again}} if files else {}
        ),
        "attempts": [dict(item) for item in earlier],
        "pass_now": [test for test in tests if test in passed],
        "still_fail": [test for test in tests if test in failing],
        "not_known": [
            test for test in tests if test not in passed and test not in failing
        ],
    }


def _observe_earlier_failures(
    project_dir: Path,
    earlier: Sequence[Mapping[str, Any]],
    run: Callable[[str, Path], tuple[int | None, str]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run them on this candidate: their record, and a comparison of what fails.

    A pass counts only when this run reports it. A test that is gone, or a run
    without a result, leaves the earlier failure open.
    """

    from app.services.orchestration.execution.baseline_comparison import (
        comparison_evidence,
        parse_report,
    )

    tests = {test for item in earlier for test in item["tests"]}
    unnamed = {path for item in earlier for path in item.get("files") or ()}
    files = sorted({*(test.partition("::")[0] for test in tests), *unnamed})
    files = [path for path in files if (project_dir / path).exists()]
    if not files:
        return earlier_failures_record(earlier), {}
    command = _pytest_selection(project_dir, files, source="earlier_failures").command
    returncode, output = run(command, project_dir)
    report = parse_report(output) if returncode in {0, 1} else None
    passed = set(report.passed) if report else set()
    failing = set(report.failures) if report else set()
    # A file that could not be imported before is named without a test.
    passed |= {
        path
        for path in files
        if path not in failing and any(t.startswith(f"{path}::") for t in passed)
    }
    compared: dict[str, Any] = {}
    if returncode not in {0, 5}:
        compared = _compared_failures(
            project_dir, command, output, always_reviewed=True
        )
        evidence = comparison_evidence(compared.get("baseline_comparison") or {})
        failing |= {
            *evidence.get("new_failures", ()),
            *evidence.get("own_failing_tests", ()),
            *(evidence.get("failures_before_task") or {}).get("tests", ()),
        }
    return (
        earlier_failures_record(
            earlier,
            passed=passed - failing,
            failing=failing,
            files_run_again=report is not None and unnamed <= set(files),
        ),
        compared,
    )


def _baseline_observation_context():
    """The bound attempt, with its run labelled as a baseline observation."""

    from app.services.orchestration.execution.sandbox_gateway import (
        bound_sandbox_execution_context,
        current_sandbox_execution_context,
    )

    context = current_sandbox_execution_context()
    if context is not None:
        context = replace(context, verification_stage="generated_test_baseline")
    return bound_sandbox_execution_context(context)


def _observe_generated_tests_on_baseline(
    *,
    project_dir: Path,
    change_set: Mapping[str, Any],
    selection: CandidateVerificationSelection,
    run: Callable[[str, Path], tuple[int | None, str]],
) -> dict[str, Any] | None:
    """Run the candidate's generated tests on the pre-run snapshot, contained.

    Only the changed test files are added to a copy of the baseline; no
    implementation change is. The result is an observation, never a check: it
    produces no finding and grants nothing. None means there is nothing to
    compare (no generated test, no source change or no snapshot).
    """

    from app.services.orchestration.diagnostics.debug_feedback import (
        TEST_DISAGREEMENT_ERRORS,
    )
    from app.services.orchestration.execution.baseline_comparison import (
        original_with_tests,
        parse_report,
    )

    snapshot_path = change_set.get("snapshot_path")
    if (
        selection.source != "candidate_changed_python_tests"
        or not isinstance(snapshot_path, str)
        or not Path(snapshot_path).is_dir()
        or not any(
            is_product_source_path(path, project_dir)
            for path in candidate_observed_paths(change_set)
        )
    ):
        return None
    snapshot = Path(snapshot_path)
    generated = generated_tests(project_dir, snapshot, selection.paths)
    if not generated:
        return None
    record: dict[str, Any] = {
        "status": "not_established",
        "generated_tests": sorted(f"{path}::{name}" for path, name in generated)[:20],
    }
    try:
        with original_with_tests(snapshot, project_dir, selection.paths) as root:
            returncode, output = run(selection.command, root)
    except OSError as exc:
        return {**record, "cause": f"not_executed: {str(exc)[:200]}"}
    record["exit_code"] = returncode
    if returncode not in {0, 1}:
        causes = {None: "timeout", 2: "collection_error", 5: "no_tests_collected"}
        return {**record, "cause": causes.get(returncode, "pytest_did_not_run")}
    report = parse_report(output)
    if report is None:
        return {**record, "cause": "report_incomplete"}

    def is_generated(test: str) -> bool:
        path, _, name = test.partition("[")[0].partition("::")
        return (path, name.replace("::", ".")) in generated

    failed = {
        test: {error for _outcome, error in found}
        for test, found in report.failures.items()
        if is_generated(test)
    }
    detecting = sorted(
        {
            test.partition("[")[0]
            for test, errors in failed.items()
            if errors & TEST_DISAGREEMENT_ERRORS
        }
    )
    if detecting:
        return {**record, "status": "fails_on_baseline", "detecting_tests": detecting}
    if failed:
        # For example an interface that only the candidate introduces.
        errors = ", ".join(
            sorted({e or "unknown" for found in failed.values() for e in found})
        )
        return {**record, "cause": f"tests_could_not_run: {errors}"}
    passed = {
        (path, name.replace("::", "."))
        for path, _, name in (
            test.partition("[")[0].partition("::") for test in report.passed
        )
    }
    not_passed = {test.partition("[")[0] for test in report.other if is_generated(test)}
    if not_passed or not generated <= passed:
        return {**record, "cause": "not_every_generated_test_ran_and_passed"}
    return {**record, "status": "passes_on_baseline"}


def _observe_untested_changes(
    *,
    project_dir: Path,
    change_set: Mapping[str, Any],
    selection: CandidateVerificationSelection,
    tests_seconds: float,
) -> dict[str, Any] | None:
    """The changed statements the passing tests never ran, as an observation."""

    from app.services.orchestration.execution.sandbox_gateway import (
        current_sandbox_execution_context,
        sandbox_pytest_arguments,
    )
    from app.services.orchestration.execution.untested_changes import untested_changes

    context = current_sandbox_execution_context()
    snapshot_path = change_set.get("snapshot_path")
    arguments = sandbox_pytest_arguments(selection.command, project_dir)
    if (
        context is None
        or not arguments
        or not isinstance(snapshot_path, str)
        or not Path(snapshot_path).is_dir()
    ):
        return None
    return untested_changes(
        context,
        project_dir=project_dir.resolve(),
        original=Path(snapshot_path).resolve(),
        sources=[
            path
            for path in candidate_observed_paths(change_set)
            if is_product_source_path(path, project_dir)
        ],
        tests=selection.paths,
        pytest_args=arguments,
        tests_seconds=tests_seconds,
    )


# A Task that asks for work on the tests' surroundings names them.
_TEST_SUPPORT_REQUEST = re.compile(
    r"\bconftest|\bfixtures?\b|\bautouse\b|\bpytest\.ini\b|\btest helpers?\b"
    r"|\b(?:pytest|test)[ _-]+(?:config\w*|settings?|plugins?|options?|setup"
    r"|infrastructure)\b",
    re.IGNORECASE,
)


def _changed_test_support_finding(
    *,
    project_dir: Path,
    change_set: Mapping[str, Any],
    task_text: str,
    run: Callable[[str, Path], tuple[int | None, str]],
) -> CandidateFinding | None:
    """Original tests that the candidate's own test support made pass."""

    from app.services.orchestration.execution.baseline_comparison import (
        original_tests_with_original_support,
    )

    snapshot_path = change_set.get("snapshot_path")
    if not isinstance(snapshot_path, str) or not Path(snapshot_path).is_dir():
        return None

    def run_tests(paths: tuple[str, ...], root: Path) -> tuple[int | None, str]:
        command = _pytest_selection(project_dir, paths, source="original_tests").command
        return run(command, root)

    observed = original_tests_with_original_support(
        Path(snapshot_path).resolve(),
        project_dir.resolve(),
        candidate_observed_paths(change_set),
        run_tests,
    )
    if observed is None:
        return None
    support = ", ".join(observed["paths"][:3])
    tests = ", ".join(observed["tests"][:5])
    refused = observed["status"] == "hidden" and not _TEST_SUPPORT_REQUEST.search(
        task_text
    )
    if observed["status"] == "hidden":
        message = f"Original test(s) pass or are skipped only because of {support}"
    else:
        message = f"The effect of {support} on the original tests is not established"
    return CandidateFinding(
        rule_id="original_tests_depend_on_changed_support",
        source="pytest",
        category="test",
        severity="error" if refused else "warning",
        attribution="candidate_introduced",
        repairable=refused,
        message=message + (f": {tests}" if tests else ""),
        evidence={"changed_test_support": observed},
    )


def _process_start_failure_evidence(exc: OSError) -> dict[str, Any]:
    # The process never started: no return code or output exists.  Never
    # str(exc): it names host paths (executable, shebang target, cwd).
    return {
        "returncode": None,
        "output": "",
        "infrastructure_failure": "process_start_failure",
        "error": {"type": type(exc).__name__, "errno": errno.errorcode.get(exc.errno)},
    }


# P46C-01-C2: contained mode cannot run ``git diff --check``. The C2 route
# admits only pytest/compileall, and local git on a candidate worktree would
# honour candidate-controlled attributes and filters. So the default rules of
# that command are applied in process, to inert bytes: the pre-run snapshot
# (the Change Set's own baseline) against the candidate. The rules are
# core.whitespace defaults (blank-at-eol, space-before-tab, blank-at-eof) plus
# leftover conflict markers of git's default size, on lines added relative to
# the baseline. Like git on an untracked path, files with no baseline are not
# checked, and binary files (NUL in the first 8000 bytes) are skipped.
# Configured core.whitespace and whitespace/conflict-marker-size attributes
# are not consulted.
DIFF_CHECK_CONTRACT = "git-default-diff-check/1"
_DIFF_CHECK_SPACE = frozenset(b" \t\n\r")  # git's isspace()
_DIFF_CHECK_BINARY_PROBE_BYTES = 8000
_DIFF_CHECK_MARKER_SIZE = 7
_DIFF_CHECK_MAX_ALIGNED_LINES = 5000


class _DiffCheckInputError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _diff_check_lines(data: bytes) -> list[bytes]:
    """Split into records keeping ``\\n`` (never on a bare ``\\r``)."""

    parts = data.split(b"\n")
    lines = [part + b"\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _diff_check_line_errors(line: bytes) -> list[str]:
    """git's checkdiff errors for one added line (record keeps its ``\\n``)."""

    errors = []
    size = _DIFF_CHECK_MARKER_SIZE
    if (
        len(line) >= size
        and line[:1] in (b"<", b"=", b">", b"|")
        and line[:size] == line[:1] * size
        # An unterminated last record ends where git sees whitespace.
        and (len(line) == size or line[size] in _DIFF_CHECK_SPACE)
    ):
        errors.append("leftover conflict marker")
    content = line[:-1] if line.endswith(b"\n") else line
    whitespace = []
    if content and content[-1] in _DIFF_CHECK_SPACE:
        whitespace.append("trailing whitespace")
    written = 0
    for index, char in enumerate(content):
        if char == 0x20:
            continue
        if char != 0x09:
            break
        if written < index:
            whitespace.append("space before tab in indent")
            break
        written = index + 1
    if whitespace:
        errors.append(", ".join(whitespace) + ".")
    return errors


def _diff_check_line_report(path: str, number: int, line: bytes) -> list[str]:
    """git's per-line report: messages, echoing the line after whitespace errors."""

    report = []
    for error in _diff_check_line_errors(line):
        report.append(f"{path}:{number}: {error}")
        if error.endswith("."):
            text = line.decode("utf-8", errors="replace")
            report.append("+" + (text[:-1] if text.endswith("\n") else text))
    return report


def _classify_diff_check_output(output: str) -> str:
    """Classify complete diff-check diagnostics before display truncation."""

    classifications: set[str] = set()
    for line in str(output or "").splitlines():
        # In-process output echoes the offending source line with ``+``.
        # It is evidence, not a second diagnostic, and may resemble one.
        if not line or line.startswith("+"):
            continue
        if "leftover conflict marker" in line:
            classifications.add("conflict_marker")
        elif any(
            marker in line
            for marker in (
                "trailing whitespace.",
                "space before tab in indent.",
                "new blank line at EOF.",
            )
        ):
            classifications.add("generic_whitespace")
        else:
            return "unknown"
    if classifications == {"generic_whitespace"}:
        return "generic_whitespace"
    if classifications == {"conflict_marker"}:
        return "conflict_marker"
    if classifications:
        return "mixed_blocking"
    return "unknown"


def _diff_check_finding(
    *,
    output: str,
    evidence: Mapping[str, Any],
    whitespace_blocking: bool = False,
) -> CandidateFinding:
    classification = _classify_diff_check_output(output)
    advisory = classification == "generic_whitespace" and not whitespace_blocking
    return CandidateFinding(
        rule_id=(
            "candidate_diff_check_whitespace_advisory"
            if advisory
            else "candidate_diff_check_failed"
        ),
        source="git_diff_check",
        category="static",
        severity="warning" if advisory else "error",
        attribution="candidate_introduced",
        repairable=not advisory,
        message=(
            "Candidate-scoped diff check found advisory whitespace findings"
            if advisory
            else "Candidate-scoped git diff check failed"
        ),
        evidence={
            **evidence,
            "classification": classification,
            "whitespace_blocking": whitespace_blocking,
            "output": str(output or "")[:_COMMAND_OUTPUT_LIMIT],
            "output_truncated": len(str(output or "")) > _COMMAND_OUTPUT_LIMIT,
        },
    )


def _diff_check_trailing_blank(data: bytes) -> int:
    """Port of git diff.c ``count_trailing_blank`` (default rules)."""

    count = 0
    if not data:
        return count
    end = len(data) - 1
    if data[end] == 0x0A:
        end -= 1
    while 0 < end:
        previous = end
        while previous >= 0 and data[previous] != 0x0A:
            previous -= 1
        if any(char not in _DIFF_CHECK_SPACE for char in data[previous + 1 : end + 1]):
            break
        count += 1
        end = previous - 1
    return count


def diff_check_problems(path: str, before: bytes, after: bytes) -> list[str]:
    """``git diff --check`` output lines for one tracked path (inert bytes)."""

    if b"\0" in after[:_DIFF_CHECK_BINARY_PROBE_BYTES]:
        return []  # git skips only a binary postimage
    old_lines, new_lines = _diff_check_lines(before), _diff_check_lines(after)
    defective = {
        index: errors
        for index, line in enumerate(new_lines)
        if (errors := _diff_check_line_errors(line))
    }
    problems: list[str] = []
    if defective:
        baseline = set(old_lines)
        if any(new_lines[index] in baseline for index in defective):
            # Only a defect whose exact line also exists in the baseline can
            # be unchanged. Like xdiff, trim the common ends first, then align
            # the bounded middle (SequenceMatcher is quadratic in the worst case).
            limit = min(len(old_lines), len(new_lines))
            head = 0
            while head < limit and old_lines[head] == new_lines[head]:
                head += 1
            tail = 0
            while tail < limit - head and old_lines[-1 - tail] == new_lines[-1 - tail]:
                tail += 1
            old_mid = old_lines[head : len(old_lines) - tail]
            new_mid = new_lines[head : len(new_lines) - tail]
            if max(len(old_mid), len(new_mid)) > _DIFF_CHECK_MAX_ALIGNED_LINES:
                raise _DiffCheckInputError("diff_check_alignment_bound_exceeded")
            matcher = difflib.SequenceMatcher(None, old_mid, new_mid, False)
            added = {
                head + index
                for tag, _i1, _i2, j1, j2 in matcher.get_opcodes()
                if tag in ("insert", "replace")
                for index in range(j1, j2)
            }
        else:
            added = set(defective)
        for index in sorted(defective):
            if index in added:
                problems.extend(
                    _diff_check_line_report(path, index + 1, new_lines[index])
                )
    old_blank = _diff_check_trailing_blank(before)
    new_blank = _diff_check_trailing_blank(after)
    if new_blank > old_blank:
        line = len(new_lines) - new_blank + 1
        problems.append(f"{path}:{line}: new blank line at EOF.")
    return problems


def _read_observed_file(root: Path, path: Any, sha256: str, length: int) -> bytes:
    """Read exactly the regular file ``observe`` just measured and hashed."""

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(root.joinpath(*path.segments), flags)
    try:
        chunks, total = [], 0
        while chunk := os.read(descriptor, 64 * 1024):
            total += len(chunk)
            if total > length:
                break
            chunks.append(chunk)
    finally:
        os.close(descriptor)
    data = b"".join(chunks)
    if total != length or hashlib.sha256(data).hexdigest() != sha256:
        raise _DiffCheckInputError("diff_check_input_changed")
    return data


def _diff_check_inputs(
    snapshot_root: Path, candidate_root: Path, relative_path: str
) -> tuple[bytes, bytes] | None:
    """Baseline and candidate bytes, or None where git checks nothing."""

    try:
        declared = declare(relative_path)
        baseline = observe(snapshot_root, declared)
        candidate = observe(candidate_root, declared)
    except (PathAuthorityError, PathDeclarationError) as exc:
        raise _DiffCheckInputError(getattr(exc, "code", "diff_check_path_invalid"))
    if baseline.symlink_segment or candidate.symlink_segment:
        raise _DiffCheckInputError("diff_check_path_symlink")
    if EntryType.MISSING in (baseline.entry_type, candidate.entry_type):
        # Deleted (nothing added) or new (untracked for git): not checked.
        return None
    observations = (baseline, candidate)
    if any(item.entry_type is not EntryType.REGULAR_FILE for item in observations):
        raise _DiffCheckInputError("diff_check_input_not_regular_file")
    if any(item.content_sha256 is None for item in observations):
        raise _DiffCheckInputError("diff_check_input_too_large")
    try:
        return tuple(  # type: ignore[return-value]
            _read_observed_file(
                root, declared, item.content_sha256, int(item.byte_length or 0)
            )
            for root, item in ((snapshot_root, baseline), (candidate_root, candidate))
        )
    except OSError:
        raise _DiffCheckInputError("diff_check_input_unreadable")


def _in_process_diff_check(
    *,
    project_dir: Path,
    change_set: Mapping[str, Any],
    paths: Sequence[str],
    whitespace_blocking: bool = False,
) -> CandidateFinding | None:
    """Contained-mode ``git diff --check``: one finding, or None when clean."""

    snapshot_path = change_set.get("snapshot_path")
    evidence: dict[str, Any] = {
        "check": "in_process_diff_check",
        "contract": DIFF_CHECK_CONTRACT,
        "paths": list(paths),
    }
    problems: list[str] = []
    try:
        if not isinstance(snapshot_path, str) or not snapshot_path.strip():
            raise _DiffCheckInputError("diff_check_baseline_missing")
        snapshot_root = Path(snapshot_path)
        if not snapshot_root.is_dir() or snapshot_root.is_symlink():
            raise _DiffCheckInputError("diff_check_baseline_missing")
        for relative_path in paths:
            inputs = _diff_check_inputs(snapshot_root, project_dir, relative_path)
            if inputs is not None:
                problems.extend(diff_check_problems(relative_path, *inputs))
    except _DiffCheckInputError as exc:
        return CandidateFinding(
            rule_id="git_diff_check_infrastructure_failure",
            source="git_diff_check",
            category="infrastructure",
            severity="error",
            attribution="unknown",
            repairable=False,
            message="Candidate-scoped git diff check could not be performed",
            evidence={**evidence, "infrastructure_failure": exc.reason},
        )
    if not problems:
        return None
    return _diff_check_finding(
        output="\n".join(problems),
        evidence=evidence,
        whitespace_blocking=whitespace_blocking,
    )


def _acceptance_output_metadata(output: str, *, retained: bool) -> dict[str, Any]:
    # Measured over the decoded, combined stdout/stderr text the command produced
    # (never raw process bytes, never runner-added markers).  ``retained_chars``
    # is the excerpt the checkpoint finding keeps; 0 with ``chars`` > 0 and
    # ``truncated`` false means the output was intentionally not retained.
    encoded = output.encode("utf-8", errors="replace")
    retained_chars = min(len(output), _COMMAND_OUTPUT_LIMIT) if retained else 0
    return {
        "scope": "combined_stdout_stderr_text",
        "chars": len(output),
        "bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "retained_chars": retained_chars,
        "truncated": retained and retained_chars < len(output),
    }


def _task_acceptance_finding(
    *,
    rule_id: str,
    category: str,
    message: str,
    evidence: dict[str, Any],
    severity: str = "error",
) -> CandidateFinding:
    # No baseline differential exists for task-wide acceptance commands, so a
    # failure cannot be attributed to the candidate and stays fail-closed.
    return CandidateFinding(
        rule_id=rule_id,
        source="task_acceptance",
        category=category,
        severity=severity,
        attribution="unknown",
        repairable=False,
        message=message,
        evidence=evidence,
    )


def _independent_acceptance_file_paths(
    extraction: TaskAcceptanceExtraction,
) -> tuple[tuple[str, ...], tuple[dict[str, str], ...]]:
    """Return the exact file paths required acceptance commands name.

    A required contract must identify files, not only a pytest directory or a
    broad discovery command.  Without a file identity there is no bounded
    pre-execution object to protect from candidate mutation.
    """

    paths: list[str] = []
    failures: list[dict[str, str]] = []
    for command in extraction.admitted:
        command_paths = [
            argument.partition("::")[0]
            for argument in command.pytest_args
            if not argument.startswith("-")
        ]
        if not command_paths:
            failures.append(
                {
                    "code": "acceptance_file_path_missing",
                    "command": command.text,
                }
            )
            continue
        for path in command_paths:
            if path not in paths:
                paths.append(path)
    return tuple(paths), tuple(failures)


def _verify_independent_acceptance_files(
    *,
    project_dir: Path,
    change_set: Mapping[str, Any] | None,
    extraction: TaskAcceptanceExtraction,
) -> dict[str, Any]:
    """Bind required acceptance files to the pre-execution snapshot.

    The snapshot is the existing attempt-bound source identity.  Path
    Authority observation supplies the regular-file and symlink checks; the
    content hashes ensure a replacement with a passing file cannot silently
    become the authoritative acceptance test.
    """

    paths, path_failures = _independent_acceptance_file_paths(extraction)
    if path_failures:
        return {"status": "failed", "paths": [], "failures": list(path_failures)}

    snapshot_path = (change_set or {}).get("snapshot_path")
    if not isinstance(snapshot_path, str) or not snapshot_path.strip():
        return {
            "status": "failed",
            "paths": [],
            "failures": [{"code": "acceptance_baseline_missing"}],
        }

    candidate_root = Path(project_dir).resolve()
    snapshot_root = Path(snapshot_path).expanduser().resolve()
    verified_paths: list[dict[str, str]] = []
    failures: list[dict[str, str]] = []
    for relative_path in paths:
        try:
            declared = declare(relative_path)
            baseline = observe(snapshot_root, declared)
            candidate = observe(candidate_root, declared)
        except (PathAuthorityError, PathDeclarationError) as exc:
            failures.append(
                {
                    "code": getattr(exc, "code", "acceptance_path_invalid"),
                    "path": relative_path,
                }
            )
            continue

        if baseline.symlink_segment or candidate.symlink_segment:
            failures.append({"code": "acceptance_path_symlink", "path": relative_path})
            continue
        if (
            baseline.entry_type is not EntryType.REGULAR_FILE
            or candidate.entry_type is not EntryType.REGULAR_FILE
        ):
            failures.append(
                {"code": "acceptance_file_not_regular", "path": relative_path}
            )
            continue
        if not baseline.content_sha256 or not candidate.content_sha256:
            failures.append(
                {"code": "acceptance_file_identity_unavailable", "path": relative_path}
            )
            continue
        if baseline.content_sha256 != candidate.content_sha256:
            failures.append(
                {"code": "acceptance_file_identity_mismatch", "path": relative_path}
            )
            continue
        verified_paths.append(
            {
                "path": relative_path,
                "baseline_sha256": baseline.content_sha256,
                "candidate_sha256": candidate.content_sha256,
            }
        )

    return {
        "status": "verified" if not failures else "failed",
        "paths": verified_paths,
        "failures": failures,
    }


def missing_required_acceptance_files(task_text: str, snapshot: Path) -> list[str]:
    """Required acceptance files that the pre-run snapshot does not have.

    The model cannot supply them: Completion accepts only what was there before.
    """

    integrity = _verify_independent_acceptance_files(
        project_dir=snapshot,
        change_set={"snapshot_path": str(snapshot)},
        extraction=independent_acceptance_pytest_commands(task_text),
    )
    return [
        failure["path"]
        for failure in integrity["failures"]
        if failure["code"] == "acceptance_file_not_regular"
    ]


def required_tests(task_text: str, project_dir: Path) -> list[str]:
    """What the Task's required acceptance commands run, as far as it can run here.

    Completion runs these commands itself and decides; it also reports a file
    that is missing or was changed.
    """

    from app.services.orchestration.execution.sandbox_gateway import (
        sandbox_pytest_arguments,
    )

    targets = [
        argument
        for command in independent_acceptance_pytest_commands(task_text).admitted
        for argument in command.pytest_args
        if not argument.startswith("-")
    ]
    return [
        target
        for target in targets
        if (project_dir / target.partition("::")[0]).is_file()
        and sandbox_pytest_arguments(f"python -m pytest {target}", project_dir)
        is not None
    ]


def _run_task_acceptance(
    *,
    project_dir: Path,
    task_prompt: str,
    acceptance_task_prompt: str | None = None,
    acceptance_authority_status: str | None = None,
    candidate_change_set: Mapping[str, Any] | None = None,
    focused_command: str,
    focused_returncode: int | None,
    timeout_seconds: int,
    findings: list[CandidateFinding],
    commands_run: list[str],
) -> dict[str, Any]:
    """Run task-declared acceptance pytest commands in addition to focused tests.

    ``acceptance_task_prompt`` can preserve the trusted Task description when
    ``task_prompt`` also contains non-authoritative retry feedback.
    """

    if acceptance_authority_status not in {
        None,
        "verified_request_changes",
        "verified_ordinary",
        "verified_legacy_ordinary",
        "verified_recovery_legacy",
        "unverified_legacy",
    }:
        findings.append(
            _task_acceptance_finding(
                rule_id="task_acceptance_provenance_refused",
                category="task_contract",
                message="Task acceptance provenance is unsupported or refused",
                evidence={"authority_status": acceptance_authority_status},
            )
        )
        return {
            "status": "blocked_provenance_refused",
            "authority_status": acceptance_authority_status,
            "section_found": False,
            "extracted": [],
            "admitted": [],
            "refused": [],
            "ignored": [],
            "results": [],
            "declared_forms": [],
        }
    if acceptance_authority_status == "unverified_legacy":
        findings.append(
            _task_acceptance_finding(
                rule_id="task_acceptance_provenance_unverified",
                category="task_contract",
                message=(
                    "Task acceptance was not verified because this execution "
                    "has no trusted persisted acceptance provenance"
                ),
                evidence={"authority_status": acceptance_authority_status},
            )
        )
        return {
            "status": "blocked_unverified_provenance",
            "authority_status": acceptance_authority_status,
            "section_found": False,
            "extracted": [],
            "admitted": [],
            "refused": [],
            "ignored": [],
            "results": [],
            "declared_forms": [],
        }
    if acceptance_authority_status == "verified_request_changes" and not (
        isinstance(acceptance_task_prompt, str) and acceptance_task_prompt.strip()
    ):
        findings.append(
            _task_acceptance_finding(
                rule_id="task_acceptance_trusted_source_missing",
                category="task_contract",
                message=(
                    "Request-changes acceptance was not verified because its "
                    "persisted Operator description is unavailable"
                ),
                evidence={"authority_status": acceptance_authority_status},
            )
        )
        return {
            "status": "blocked_missing_trusted_source",
            "authority_status": acceptance_authority_status,
            "section_found": False,
            "extracted": [],
            "admitted": [],
            "refused": [],
            "ignored": [],
            "results": [],
            "declared_forms": [],
        }

    source_prompt = (
        task_prompt if acceptance_task_prompt is None else acceptance_task_prompt
    )
    independent_required = task_prompt_requires_independent_acceptance(source_prompt)
    extraction = (
        independent_acceptance_pytest_commands(
            source_prompt,
            # Keep the operator-declared path lexical.  Resolving it through
            # the live candidate before Path Authority observes it would turn
            # a symlink replacement into a different apparent test path.
            project_dir=None,
        )
        if independent_required
        else task_acceptance_pytest_commands(source_prompt, project_dir=project_dir)
    )
    acceptance_integrity = None
    if extraction.required:
        acceptance_integrity = _verify_independent_acceptance_files(
            project_dir=project_dir,
            change_set=candidate_change_set,
            extraction=extraction,
        )
        if acceptance_integrity["status"] != "verified":
            findings.append(
                _task_acceptance_finding(
                    rule_id="independent_acceptance_integrity_failed",
                    category="task_contract",
                    message=(
                        "Required independent acceptance file identity is not "
                        "bound to the pre-execution candidate"
                    ),
                    evidence={"integrity": acceptance_integrity},
                )
            )
            return {
                "status": "blocked_integrity",
                "section_found": extraction.section_found,
                "extracted": list(extraction.extracted),
                "admitted": [command.text for command in extraction.admitted],
                "refused": [dict(refusal) for refusal in extraction.refused],
                "ignored": [dict(item) for item in extraction.ignored],
                "required": True,
                "contract_kind": "independent",
                "integrity": acceptance_integrity,
                "results": [],
                "declared_forms": list(declared_acceptance_forms(task_prompt)),
            }
    for refusal in extraction.refused:
        findings.append(
            _task_acceptance_finding(
                rule_id="task_acceptance_command_refused",
                category="task_contract",
                message=(
                    "Task acceptance command was refused and cannot be verified: "
                    f"{refusal['command']}"
                ),
                evidence=dict(refusal),
            )
        )
    if extraction.section_found and not (extraction.admitted or extraction.refused):
        # Ordinary acceptance remains warning-only for compatibility. An
        # explicitly required independent contract fails closed when it has no
        # runnable command to produce authoritative evidence.
        if extraction.required:
            findings.append(
                _task_acceptance_finding(
                    rule_id="independent_acceptance_command_missing",
                    category="task_contract",
                    message=(
                        "Required independent acceptance contract names no "
                        "verifiable pytest command"
                    ),
                    evidence={
                        "section_found": True,
                        "required": True,
                        "extracted_count": len(extraction.extracted),
                        "admitted_count": 0,
                        "refused_count": 0,
                        "ignored_count": len(extraction.ignored),
                    },
                )
            )
        else:
            # Policy B: declared acceptance that names no verifiable pytest
            # command is visible but not blocking. A missing section stays
            # silent.
            findings.append(
                _task_acceptance_finding(
                    rule_id="task_acceptance_no_verifiable_commands",
                    category="task_contract",
                    severity="warning",
                    message=(
                        "Task acceptance criteria name no verifiable pytest command; "
                        "acceptance was not verified"
                    ),
                    evidence={
                        "section_found": True,
                        "extracted_count": len(extraction.extracted),
                        "admitted_count": 0,
                        "refused_count": 0,
                        "ignored_count": len(extraction.ignored),
                    },
                )
            )
    results: list[dict[str, Any]] = []
    python = None
    if extraction.admitted:
        try:
            python = shlex.quote(_candidate_python(project_dir))
        except ProjectPythonResolutionError as exc:
            if not any(
                finding.rule_id == "candidate_python_unavailable"
                for finding in findings
            ):
                findings.append(_python_unavailable_finding(exc))
    for admitted in extraction.admitted:
        if python is None:
            results.append(
                {
                    "command": admitted.text,
                    "executed": False,
                    "outcome": "not_run",
                    "infrastructure_failure": "candidate_python_unavailable",
                }
            )
            continue
        command = " ".join(
            [python, "-m", "pytest", *(shlex.quote(a) for a in admitted.pytest_args)]
        )
        result: dict[str, Any] = {
            "command": admitted.text,
            "executed_command": command,
        }
        if focused_command and command == focused_command:
            # Identical argv already ran as the focused selection; reuse its
            # result instead of running the command again.
            returncode = focused_returncode
            result["covered_by"] = "focused_test_selection"
            output = ""
        else:
            commands_run.append(command)
            try:
                returncode, full_output = _execute_command(
                    project_dir=project_dir,
                    command=command,
                    timeout_seconds=timeout_seconds,
                )
            except OSError as exc:
                # The process never started: no return code or output exists.
                result.update(
                    executed=False,
                    returncode=None,
                    outcome="infrastructure_failure",
                    infrastructure_failure="process_start_failure",
                )
                results.append(result)
                findings.append(
                    _task_acceptance_finding(
                        rule_id="task_acceptance_pytest_infrastructure_failure",
                        category="infrastructure",
                        message="Task acceptance pytest could not be started",
                        evidence={
                            "command": command,
                            "task_command": admitted.text,
                            "returncode": None,
                            "output": "",
                            "infrastructure_failure": "process_start_failure",
                            # Never str(exc): it names the host executable path.
                            "error": {
                                "type": type(exc).__name__,
                                "errno": errno.errorcode.get(exc.errno),
                            },
                        },
                    )
                )
                continue
            # Passing output is not retained; failure output is capped.
            result["output"] = _acceptance_output_metadata(
                full_output, retained=returncode != 0
            )
            output = full_output[: result["output"]["retained_chars"]]
            if returncode is None:
                output = _with_timeout_marker(output, timeout_seconds)
        result["executed"] = True
        result["returncode"] = returncode
        if returncode == 0:
            result["outcome"] = "passed"
        elif returncode is None:
            result["outcome"] = "infrastructure_failure"
            # Only a timeout yields None here: a never-started focused run is
            # not reused and a never-started acceptance run returned above.
            result["infrastructure_failure"] = "timeout"
        else:
            result["outcome"] = "failed"
        results.append(result)
        if returncode == 0 or ("covered_by" in result and returncode is None):
            # A reused timeout is already the focused infrastructure finding.
            continue
        evidence = {
            "command": command,
            "task_command": admitted.text,
            "returncode": returncode,
            "output": output,
        }
        if "covered_by" in result:
            # Same classification as an independent failure; the output stays
            # on the focused finding.
            evidence["covered_by"] = result["covered_by"]
        if returncode is None:
            findings.append(
                _task_acceptance_finding(
                    rule_id="task_acceptance_pytest_infrastructure_failure",
                    category="infrastructure",
                    message="Task acceptance pytest did not complete",
                    evidence=evidence,
                )
            )
        else:
            findings.append(
                _task_acceptance_finding(
                    rule_id="task_acceptance_pytest_failed",
                    category="test",
                    message=f"Task acceptance pytest failed: {admitted.text}",
                    evidence=evidence,
                )
            )
    result = {
        "section_found": extraction.section_found,
        "extracted": list(extraction.extracted),
        "admitted": [command.text for command in extraction.admitted],
        "refused": [dict(refusal) for refusal in extraction.refused],
        "ignored": [dict(item) for item in extraction.ignored],
        "results": results,
        "declared_forms": list(declared_acceptance_forms(task_prompt)),
    }
    if extraction.required:
        result["required"] = True
        result["contract_kind"] = "independent"
        result["integrity"] = acceptance_integrity
    if acceptance_authority_status is not None:
        result["authority_status"] = acceptance_authority_status
    return result


def validate_candidate_delta(
    *,
    project_dir: Path,
    change_set: Mapping[str, Any],
    plan: Sequence[Mapping[str, Any]],
    task_prompt: str,
    acceptance_task_prompt: str | None = None,
    acceptance_authority_status: str | None = None,
    include_static_checks: bool = True,
    allow_broad_fallback: bool = False,
    timeout_seconds: int = 180,
    observed_scope: Sequence[str] | None = None,
    verification_scope: Sequence[str] | None = None,
    task_acceptance_enabled: bool = False,
    results_cache: dict[tuple[str, str], Any] | None = None,
    always_reviewed: bool = False,
    earlier_failures: Sequence[Mapping[str, Any]] = (),
) -> CandidateCheckRun:
    """Run candidate-owned checks and return typed, attributed findings.

    ``results_cache`` belongs to one Completion.  Like the Planning baseline
    cache it is keyed by the contained snapshot digest and the command, so a
    completed check is reused only for a byte-identical candidate.
    """

    from app.services.orchestration.execution.sandbox_gateway import (
        sandbox_c2_mode_enabled,
        sandbox_candidate_operation,
    )

    commands_reused: list[str] = []
    snapshot_digest = (
        _contained_snapshot_digest(project_dir) if results_cache is not None else None
    )

    def run_check(command: str) -> tuple[int | None, str]:
        key = (snapshot_digest or "", command)
        if snapshot_digest and results_cache is not None and key in results_cache:
            commands_reused.append(command)
            return results_cache[key]
        returncode, output = _run_command(
            project_dir=project_dir, command=command, timeout_seconds=timeout_seconds
        )
        if snapshot_digest and results_cache is not None and returncode is not None:
            results_cache[key] = (returncode, output)
        return returncode, output

    def run_on_baseline(
        command: str, root: Path, seconds: int = timeout_seconds
    ) -> tuple[int | None, str]:
        # Keyed by the baseline copy's own content, never the candidate's. The
        # output is not cut: the outcomes it was asked for come last.
        digest = _contained_snapshot_digest(root) if results_cache is not None else None
        key = (digest or "", f"outcomes:{command}")
        if digest and results_cache is not None and key in results_cache:
            return results_cache[key]
        with _baseline_observation_context():
            returncode, output = _execute_command(
                project_dir=root,
                command=command,
                timeout_seconds=seconds,
                report_outcomes=True,
            )
        if digest and results_cache is not None:
            # Only an observation: one that never ended is not waited for again.
            results_cache[key] = (returncode, output)
        return returncode, output

    findings: list[CandidateFinding] = []
    try:
        selection = select_candidate_verification(
            project_dir=project_dir,
            change_set=change_set,
            plan=plan,
            task_prompt=task_prompt,
            allow_broad_fallback=allow_broad_fallback,
            observed_scope=observed_scope,
            verification_scope=verification_scope,
            without_plan=always_reviewed,
        )
    except ProjectPythonResolutionError as exc:
        findings.append(_python_unavailable_finding(exc))
        selection = CandidateVerificationSelection(
            command="", source="candidate_python_unavailable", paths=()
        )
    static_policy = discover_candidate_static_policy(project_dir)
    whitespace_blocking = _whitespace_requirement_is_applicable(
        task_prompt=task_prompt,
        acceptance_task_prompt=acceptance_task_prompt,
        static_policy=static_policy,
    )
    commands_run: list[str] = []
    focused_returncode: int | None = None
    focused_pytest_result: dict[str, Any] | None = None
    start_error: OSError | None = None
    focused_seconds = 0.0
    left_to_review = False
    compared: dict[str, Any] = {}
    if selection.command:
        commands_run.append(selection.command)
        started = time.monotonic()
        try:
            returncode, output = _known_endless_run(
                project_dir, selection.command
            ) or run_check(selection.command)
        except OSError as exc:
            start_error, returncode, output = exc, None, ""
        focused_returncode = returncode
        focused_seconds = time.monotonic() - started
        # Retain only the observed outcome needed to compare this contained
        # candidate run with the already recorded baseline admission.
        if start_error is None:
            focused_pytest_result = {
                "command": selection.command,
                "returncode": returncode,
                "output": output[-2000:],
            }
        if start_error is None and returncode in {None, 1}:
            compared = _compared_failures(
                project_dir,
                selection.command,
                output,
                always_reviewed=always_reviewed,
            )
            left_to_review = bool(compared) and compared.pop("left_to_review")
        if start_error is not None:
            findings.append(
                CandidateFinding(
                    rule_id="focused_pytest_infrastructure_failure",
                    source="pytest",
                    category="infrastructure",
                    severity="error",
                    attribution="unknown",
                    repairable=False,
                    message="Focused candidate pytest could not be started",
                    evidence={
                        "command": selection.command,
                        **_process_start_failure_evidence(start_error),
                    },
                )
            )
        elif returncode is None and not (
            left_to_review and compared["baseline_comparison"]["own_failures"]
        ):
            left_to_review = False
            findings.append(
                CandidateFinding(
                    rule_id="focused_pytest_infrastructure_failure",
                    source="pytest",
                    category="infrastructure",
                    severity="error",
                    attribution="unknown",
                    repairable=False,
                    message="Focused candidate pytest did not complete",
                    evidence={
                        "command": selection.command,
                        "returncode": None,
                        "output": output,
                    },
                )
            )
        elif left_to_review:
            unsteady = bool(compared["baseline_comparison"]["unsteady"])
            own = bool(compared["baseline_comparison"]["own_failures"])
            findings.append(
                CandidateFinding(
                    rule_id=(
                        "focused_pytest_results_inconsistent"
                        if unsteady
                        else (
                            "focused_pytest_added_tests_fail"
                            if own
                            else "focused_pytest_failures_predate_candidate"
                        )
                    ),
                    source="pytest",
                    category="test",
                    severity="warning",
                    attribution="unknown" if unsteady or own else "pre_existing",
                    repairable=False,
                    message=f"Focused candidate pytest: {compared['summary']}",
                    evidence={
                        "command": selection.command,
                        "returncode": returncode,
                        **compared,
                    },
                )
            )
        elif ended := _ended_by_environment(
            returncode, output, Path(str(change_set.get("snapshot_path") or ""))
        ):
            findings.append(
                CandidateFinding(
                    rule_id="focused_pytest_infrastructure_failure",
                    source="pytest",
                    category="infrastructure",
                    severity="error",
                    attribution="unknown",
                    repairable=False,
                    message=f"No test result is established: {ended[1]}",
                    evidence={
                        "command": selection.command,
                        "returncode": returncode,
                        "infrastructure_failure": ended[0],
                        "output": output,
                    },
                )
            )
        elif returncode != 0:
            findings.append(
                CandidateFinding(
                    rule_id="focused_pytest_failed",
                    source="pytest",
                    category="test",
                    severity="error",
                    attribution="candidate_introduced",
                    repairable=True,
                    message="Focused candidate pytest failed"
                    + (f": {compared['summary']}" if compared else ""),
                    evidence={
                        "command": selection.command,
                        "returncode": returncode,
                        "output": output,
                        **compared,
                    },
                )
            )

    if focused_returncode is not None and sandbox_c2_mode_enabled():
        from app.services.orchestration.execution.sandbox_dependencies import (
            unenforced_coverage_threshold,
        )

        # The original configuration: a candidate cannot drop its own gate.
        original = Path(str(change_set.get("snapshot_path") or project_dir))
        threshold = unenforced_coverage_threshold(
            original if original.is_dir() else project_dir
        )
        if threshold is not None:
            findings.append(
                CandidateFinding(
                    rule_id="coverage_threshold_not_executed_under_containment",
                    source="coverage_threshold",
                    category="test",
                    severity="warning",
                    attribution="unknown",
                    repairable=False,
                    message=(
                        f"The project requires {threshold}% test coverage, which "
                        "contained execution cannot measure; it was not checked"
                    ),
                    evidence={
                        "execution_status": "not_executed",
                        "capability_reason": "coverage_plugin_unavailable",
                        "required_percent": threshold,
                    },
                )
            )
        from app.services.orchestration.execution.sandbox_gateway import (
            unsent_project_files,
        )

        unsent = unsent_project_files(project_dir)
        if unsent:
            shown = ", ".join(unsent[:3]) + (", ..." if len(unsent) > 3 else "")
            findings.append(
                CandidateFinding(
                    rule_id="project_files_not_available_under_containment",
                    source="project_files",
                    category="test",
                    severity="warning",
                    attribution="unknown",
                    repairable=False,
                    message=(
                        f"The tests ran without {len(unsent)} project file(s) that "
                        f"are too large or may hold credentials: {shown}"
                    ),
                    evidence={
                        "execution_status": "not_executed",
                        "capability_reason": "project_files_not_sent",
                        "file_count": len(unsent),
                        "files": unsent[:20],
                    },
                )
            )

    # Also without a focused run: a Step's check may have passed that way.
    if sandbox_c2_mode_enabled() and not any(
        finding.severity == "error" for finding in findings
    ):
        support_finding = _changed_test_support_finding(
            project_dir=project_dir,
            change_set=change_set,
            task_text=acceptance_task_prompt or task_prompt,
            run=run_on_baseline,
        )
        if support_finding is not None:
            findings.append(support_finding)

    original_test_versions = None
    snapshot_path = change_set.get("snapshot_path")
    if (
        sandbox_c2_mode_enabled()
        and isinstance(snapshot_path, str)
        and Path(snapshot_path).is_dir()
        and not any(finding.severity == "error" for finding in findings)
    ):
        from app.services.orchestration.execution.baseline_comparison import (
            original_versions_of_changed_tests,
        )

        original_test_versions = original_versions_of_changed_tests(
            Path(snapshot_path).resolve(),
            project_dir.resolve(),
            candidate_observed_paths(change_set),
            lambda paths, root: run_on_baseline(
                _pytest_selection(project_dir, paths, source="original_tests").command,
                root,
            ),
        )

    type_check = None
    if sandbox_c2_mode_enabled() and not any(
        finding.severity == "error" for finding in findings
    ):
        from app.services.orchestration.execution.type_check import observe_type_check

        type_check = observe_type_check(
            project_dir,
            change_set,
            candidate_observed_paths(change_set),
            earlier=earlier_failures,
            timeout_seconds=timeout_seconds,
            cache=results_cache,
        )

    earlier_observed = None
    earlier_failures = [
        item for item in earlier_failures if item["tests"] or item.get("files")
    ]
    if earlier_failures:
        earlier_observed = earlier_failures_record(earlier_failures)
        if sandbox_c2_mode_enabled() and not any(
            finding.severity == "error" for finding in findings
        ):
            earlier_observed, compared_now = _observe_earlier_failures(
                project_dir, earlier_failures, run_on_baseline
            )
            earlier_observed.update(compared_now)

    generated_test_baseline = None
    if (focused_returncode == 0 or left_to_review) and sandbox_c2_mode_enabled():
        generated_test_baseline = _observe_generated_tests_on_baseline(
            project_dir=project_dir,
            change_set=change_set,
            selection=selection,
            # Tests of something the original lacks may wait for it forever. A
            # few times what they needed here is enough to observe them.
            run=partial(
                run_on_baseline,
                seconds=min(
                    timeout_seconds,
                    (
                        15
                        if focused_returncode is None
                        else max(15, 4 * math.ceil(focused_seconds))
                    ),
                ),
            ),
        )
    untested = None
    # Only for a candidate that can reach a reviewer: not when it is refused.
    if (
        focused_returncode == 0
        and sandbox_c2_mode_enabled()
        and not any(finding.severity == "error" for finding in findings)
    ):
        key = (snapshot_digest or "", "untested_changes")
        if snapshot_digest and results_cache is not None and key in results_cache:
            untested = results_cache[key]
        else:
            untested = _observe_untested_changes(
                project_dir=project_dir,
                change_set=change_set,
                selection=selection,
                tests_seconds=focused_seconds,
            )
            if snapshot_digest and results_cache is not None:
                results_cache[key] = untested

    task_acceptance = None
    if task_acceptance_enabled:
        task_acceptance = _run_task_acceptance(
            project_dir=project_dir,
            task_prompt=task_prompt,
            acceptance_task_prompt=acceptance_task_prompt,
            acceptance_authority_status=acceptance_authority_status,
            candidate_change_set=change_set,
            # A never-started focused run is not reusable acceptance evidence.
            focused_command=selection.command if start_error is None else "",
            focused_returncode=focused_returncode,
            timeout_seconds=timeout_seconds,
            findings=findings,
            commands_run=commands_run,
        )
    elif acceptance_authority_status is not None:
        task_acceptance = {
            "status": "disabled_by_configuration",
            "authority_status": acceptance_authority_status,
        }

    if include_static_checks:
        contained = sandbox_c2_mode_enabled()
        observed_paths = tuple(
            candidate_observed_paths(change_set)
            if observed_scope is None
            else (str(path) for path in observed_scope)
        )
        python_paths = tuple(
            path
            for path in observed_paths
            if path.endswith(".py") and (project_dir / path).is_file()
        )
        quoted_python = None
        if python_paths:
            try:
                quoted_python = shlex.quote(_candidate_python(project_dir))
            except ProjectPythonResolutionError as exc:
                if not any(
                    finding.rule_id == "candidate_python_unavailable"
                    for finding in findings
                ):
                    findings.append(_python_unavailable_finding(exc))
        if quoted_python is not None:
            quoted_paths = " ".join(shlex.quote(path) for path in python_paths)
            static_commands = [
                (
                    "compileall",
                    "candidate_python_compile_failed",
                    f"{quoted_python} -m compileall -q {quoted_paths}",
                )
            ]
            if static_policy.black_admitted:
                static_commands.append(
                    (
                        "black",
                        "candidate_black_failed",
                        f"{quoted_python} -m black --check {quoted_paths}",
                    )
                )
            if static_policy.flake8_admitted:
                static_commands.append(
                    (
                        "flake8",
                        "candidate_flake8_failed",
                        f"{quoted_python} -m flake8 {quoted_paths}",
                    )
                )
            for source, rule_id, command in static_commands:
                if (
                    contained
                    and source in {"black", "flake8"}
                    and sandbox_candidate_operation(command, project_dir) is None
                ):
                    # P51-CORE-40: an optional project style gate the Sandbox
                    # cannot run is not dispatched. It stays visible as not
                    # executed (never passed) and keeps Review required.
                    findings.append(
                        CandidateFinding(
                            rule_id=f"{source}_not_executed_under_containment",
                            source=source,
                            category="static",
                            severity="warning",
                            attribution="unknown",
                            repairable=False,
                            message=(
                                f"Candidate-scoped {source} was not executed: "
                                "unsupported by contained execution"
                            ),
                            evidence={
                                "command": command,
                                "paths": list(python_paths),
                                "execution_status": "not_executed",
                                "capability_reason": (
                                    "sandbox_gateway_unsupported_operation"
                                ),
                                "policy_source": static_policy.to_dict()[source][
                                    "source"
                                ],
                            },
                        )
                    )
                    continue
                commands_run.append(command)
                try:
                    returncode, output = run_check(command)
                except OSError as exc:
                    findings.append(
                        CandidateFinding(
                            rule_id=f"{source}_infrastructure_failure",
                            source=source,
                            category="infrastructure",
                            severity="error",
                            attribution="unknown",
                            repairable=False,
                            message=f"Candidate-scoped {source} could not be started",
                            evidence={
                                "command": command,
                                **_process_start_failure_evidence(exc),
                                "paths": list(python_paths),
                            },
                        )
                    )
                    continue
                if returncode == 0:
                    continue
                tool_unavailable = (
                    returncode is not None and f"No module named {source}" in output
                )
                findings.append(
                    CandidateFinding(
                        rule_id=(
                            f"{source}_infrastructure_failure"
                            if returncode is None or tool_unavailable
                            else rule_id
                        ),
                        source=source,
                        category=(
                            "infrastructure"
                            if returncode is None or tool_unavailable
                            else "static"
                        ),
                        severity="error",
                        attribution=(
                            "unknown"
                            if returncode is None or tool_unavailable
                            else "candidate_introduced"
                        ),
                        repairable=not (returncode is None or tool_unavailable),
                        message=(
                            f"Candidate-scoped {source} did not complete"
                            if returncode is None or tool_unavailable
                            else f"Candidate-scoped {source} failed"
                        ),
                        evidence={
                            "command": command,
                            "returncode": returncode,
                            "output": output,
                            "paths": list(python_paths),
                        },
                    )
                )

        if (project_dir / ".git").exists() and contained:
            if observed_paths:
                diff_finding = _in_process_diff_check(
                    project_dir=project_dir,
                    change_set=change_set,
                    paths=observed_paths,
                    whitespace_blocking=whitespace_blocking,
                )
                if diff_finding is not None:
                    findings.append(diff_finding)
        elif (project_dir / ".git").exists():
            changed_paths = observed_paths
            if changed_paths:
                quoted_paths = " ".join(shlex.quote(path) for path in changed_paths)
                command = f"git diff --check -- {quoted_paths}"
                commands_run.append(command)
                start_error = None
                try:
                    # Classification must see the complete diagnostic.  Only
                    # the retained evidence excerpt is capped by
                    # ``_diff_check_finding``; classifying ``_run_command``'s
                    # excerpt would allow a blocking finding beyond the
                    # display limit to become an ambiguous result.
                    returncode, full_output = _execute_command(
                        project_dir=project_dir,
                        command=command,
                        timeout_seconds=timeout_seconds,
                    )
                except OSError as exc:
                    start_error = exc
                if start_error is not None:
                    findings.append(
                        CandidateFinding(
                            rule_id="git_diff_check_infrastructure_failure",
                            source="git_diff_check",
                            category="infrastructure",
                            severity="error",
                            attribution="unknown",
                            repairable=False,
                            message=(
                                "Candidate-scoped git diff check could not be started"
                            ),
                            evidence={
                                "command": command,
                                **_process_start_failure_evidence(start_error),
                                "paths": list(changed_paths),
                            },
                        )
                    )
                elif returncode is None:
                    timed_out_output = _with_timeout_marker(
                        full_output, timeout_seconds
                    )
                    findings.append(
                        CandidateFinding(
                            rule_id="git_diff_check_infrastructure_failure",
                            source="git_diff_check",
                            category="infrastructure",
                            severity="error",
                            attribution="unknown",
                            repairable=False,
                            message=(
                                "Candidate-scoped git diff check did not complete"
                            ),
                            evidence={
                                "command": command,
                                "returncode": None,
                                "paths": list(changed_paths),
                                "output": timed_out_output[:_COMMAND_OUTPUT_LIMIT],
                                "output_truncated": len(timed_out_output)
                                > _COMMAND_OUTPUT_LIMIT,
                                "infrastructure_failure": "timeout",
                            },
                        )
                    )
                elif returncode != 0:
                    findings.append(
                        _diff_check_finding(
                            output=full_output,
                            whitespace_blocking=whitespace_blocking,
                            evidence={
                                "command": command,
                                "returncode": returncode,
                                "paths": list(changed_paths),
                            },
                        )
                    )
    return CandidateCheckRun(
        selection=selection,
        findings=tuple(findings),
        commands_run=tuple(commands_run),
        static_policy=static_policy,
        task_acceptance=task_acceptance,
        focused_pytest_result=focused_pytest_result,
        commands_reused=tuple(commands_reused),
        generated_test_baseline=generated_test_baseline,
        untested_changes=untested,
        original_test_versions=original_test_versions,
        earlier_failures=earlier_observed,
        type_check=type_check,
    )
