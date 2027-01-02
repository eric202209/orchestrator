"""Verification command helpers for planning-phase step contracts."""

from __future__ import annotations

from pathlib import Path
import re
import shlex
from typing import Any

# P48-ARCH-01: the Planning verification builders and the route predicate have
# one owner, the Plan Sanitizer; this module re-exports them for its callers.
from app.services.orchestration.planning.orientation_import_facts import is_test_path
from app.services.orchestration.planning.plan_sanitizer import (
    _contained_verification_route,
    _python_exists_verification_command,
    _python_file_contains_verification_command,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)


def _grep_quiet_verification_target(command: str) -> tuple[str, str] | None:
    try:
        tokens = shlex.split(str(command or ""), posix=True)
    except ValueError:
        return None
    if len(tokens) < 4 or tokens[0] != "grep" or "-q" not in tokens:
        return None
    quiet_index = tokens.index("-q")
    if quiet_index + 2 >= len(tokens):
        return None
    needle = tokens[quiet_index + 1]
    path = tokens[quiet_index + 2]
    if not needle or not path or path.startswith("-"):
        return None
    return strip_current_directory_prefix(path), needle


def _test_exists_verification_targets(command: str) -> list[str] | None:
    try:
        segments = re.split(r"\s*(?:&&|\|\|)\s*", str(command or "").strip())
    except re.error:
        return None
    if not segments:
        return None
    targets: list[str] = []
    for segment in segments:
        try:
            tokens = shlex.split(segment, posix=True)
        except ValueError:
            return None
        if len(tokens) != 3 or tokens[0] != "test" or tokens[1] not in {"-f", "-d"}:
            return None
        target = str(tokens[2] or "").strip()
        if not target or target.startswith("-"):
            return None
        targets.append(strip_current_directory_prefix(target))
    return targets or None


def _commands_are_weak_expected_file_verification(commands: Any) -> bool:
    if not isinstance(commands, list) or not commands:
        return False
    normalized_commands = [
        str(command or "").strip() for command in commands if str(command or "").strip()
    ]
    if len(normalized_commands) != len(commands):
        return False
    return all(
        ValidatorService._verification_is_weak(command)
        or " ".join(command.split()).startswith(("grep ", "test "))
        for command in normalized_commands
    )


def _strengthen_weak_expected_file_verifications(
    plan: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    strengthened: list[dict[str, Any]] = []
    for step in plan:
        updated = dict(step)
        expected_files = [
            strip_current_directory_prefix(path)
            for path in (updated.get("expected_files") or [])
            if str(path or "").strip()
        ]
        grep_target = None
        if expected_files and ValidatorService._verification_is_weak(
            updated.get("verification")
        ):
            test_targets = _test_exists_verification_targets(
                str(updated.get("verification") or "")
            )
            if test_targets and set(test_targets).issubset(expected_files):
                if not _contained_verification_route():
                    updated["verification"] = _python_exists_verification_command(
                        test_targets
                    )
            grep_target = _grep_quiet_verification_target(
                str(updated.get("verification") or "")
            )
            if (
                grep_target
                and grep_target[0] in expected_files
                and not _contained_verification_route()
            ):
                updated["verification"] = _python_file_contains_verification_command(
                    grep_target[0],
                    grep_target[1],
                )
        if (
            expected_files
            and _commands_are_weak_expected_file_verification(updated.get("commands"))
            and (
                grep_target
                or _test_exists_verification_targets(
                    str(step.get("verification") or "")
                )
            )
        ):
            if not _contained_verification_route():
                updated["commands"] = [str(updated.get("verification") or "").strip()]
        strengthened.append(updated)
    return strengthened


# P47-CORE-22: pre-mutation baseline verification admission ------------------
#
# The model selects verification; the Engine establishes, before Accepted Plan
# persistence and before any mutation, whether an admitted pytest command can
# run on the unchanged baseline.  Execution is only through the existing C2
# Gateway (a digest-bound snapshot copy that never writes back); there is no
# local fallback.  Only a demonstrated, model-correctable outcome changes the
# Validator verdict, and it does so by entering the existing Planning Repair
# funnel; every other outcome is recorded and leaves final verification as is.

BASELINE_VERIFICATION_UNUSABLE = "verification_unusable_on_baseline"
MAX_BASELINE_VERIFICATION_COMMANDS = 3
_BASELINE_EXCERPT_CHARS = 600

BASELINE_PASSED = "passed"
BASELINE_TESTS_FAILED = "tests_failed"
BASELINE_UNUSABLE = "unusable"
SANDBOX_MODULE_UNAVAILABLE = "sandbox_module_unavailable"
PYTEST_STOPPED = "pytest_internal_error"
# The project as it is cannot be sent to the Sandbox, whatever a Task changes.
_PROJECT_REFUSALS = (
    "snapshot_too_large",
    "snapshot_file_too_large",
    "snapshot_file_count_exceeded",
    "snapshot_symlink_rejected",
    "snapshot_shadowed_by_sandbox_image",
)
BASELINE_DEFERRED = "deferred_until_mutation"
BASELINE_INFRASTRUCTURE = "infrastructure_unavailable"
BASELINE_REFUSED = "refused"
BASELINE_INDETERMINATE = "indeterminate"

_CONFIG_OR_DEPENDENCY_FILES = frozenset(
    {
        "conftest.py",
        "pytest.ini",
        "tox.ini",
        "setup.cfg",
        "setup.py",
        "pyproject.toml",
        "Pipfile",
        "poetry.lock",
    }
)
_COLLECTION_ERROR = re.compile(r"ERROR collecting (\S+)")
_CONFTEST_IMPORT_ERROR = "ImportError while loading conftest"
# A traceback frame, the file of an ImportError, the file of a SyntaxError.
_TRACEBACK_FILE = re.compile(
    r"""(?m)(?:^|[("])([^\s:"()]+\.py)(?=:\d+: in |\)$|", line \d+)"""
)
_MISSING_MODULE = re.compile(
    r"(?m)^E\s+ModuleNotFoundError: No module named '([\w.]+)'"
)
_MISSING_NAME = re.compile(
    r"(?m)^E\s+ImportError: cannot import name '(\w+)' from '([\w.]+)'"
)
_TARGET_NOT_FOUND = re.compile(
    r"ERROR: (?:file or directory not found|not found): (\S+)"
)


def _plan_path(value: Any) -> str:
    return strip_current_directory_prefix(
        str(value or "").strip().replace("\\", "/")
    ).rstrip("/")


def _planned_change_paths(plan: list[dict[str, Any]]) -> set[str]:
    """Every path an accepted step operates on or expects to produce."""

    paths: set[str] = set()
    for step in plan or []:
        if not isinstance(step, dict):
            continue
        for operation in step.get("ops") or []:
            if isinstance(operation, dict) and _plan_path(operation.get("path")):
                paths.add(_plan_path(operation.get("path")))
        for expected in step.get("expected_files") or []:
            if _plan_path(expected):
                paths.add(_plan_path(expected))
    return paths


def _touches(path: str, planned: set[str]) -> bool:
    path = _plan_path(path)
    return bool(path) and any(
        item == path or item.startswith(path + "/") or path.startswith(item + "/")
        for item in planned
    )


def _planned_pytest_commands(
    plan: list[dict[str, Any]], project_dir: Path
) -> list[tuple[str, tuple[str, ...], list[int]]]:
    """Distinct admitted pytest commands, in Plan order, with their steps.

    Admission and argument normalization are the C2 Gateway's own
    (``sandbox_pytest_arguments``); no second parser.
    """

    from app.services.orchestration.execution.sandbox_gateway import (
        sandbox_pytest_arguments,
    )

    found: dict[tuple[str, ...], tuple[str, list[int]]] = {}
    for index, step in enumerate(plan or []):
        if not isinstance(step, dict):
            continue
        for command in [*(step.get("commands") or []), step.get("verification")]:
            text = " ".join(str(command or "").split())
            if not text:
                continue
            args = sandbox_pytest_arguments(text, project_dir)
            if not args:
                continue
            key = tuple(args)
            try:
                step_number = int(step.get("step_number") or index + 1)
            except (TypeError, ValueError):
                step_number = index + 1
            if key not in found:
                found[key] = (text, [step_number])
            elif step_number not in found[key][1]:
                found[key][1].append(step_number)
    return [(text, key, steps) for key, (text, steps) in found.items()]


def _pytest_targets_exist(project_dir: Path, pytest_args: tuple[str, ...]) -> bool:
    """Return whether every explicit pytest target exists on the baseline.

    A directory target such as ``tests`` is useful for an environment probe
    even when one file below it is planned.  An explicit new file is not: its
    pre-mutation result cannot say anything about that target yet.
    """

    targets = [
        argument.partition("::")[0] for argument in pytest_args if argument[:1] != "-"
    ]
    if not targets:
        return True
    return all((project_dir / target).resolve().exists() for target in targets)


def _implicates_planned_path(text: str, planned: set[str]) -> bool:
    """Whether a collection traceback runs through something the Plan changes.

    P47-PORTABILITY-02: an unchanged test file can fail to collect because of
    production code the Plan is about to repair or add. The evidence is the
    traceback itself: its frames, the file an import failed in, and the module
    that is missing.
    """

    named = set(_TRACEBACK_FILE.findall(text))
    modules = _MISSING_MODULE.findall(text) + [
        f"{module}.{name}" for name, module in _MISSING_NAME.findall(text)
    ]
    for item in planned:
        # Frames are project-relative; ImportError and SyntaxError paths are not.
        if item in named or any(
            path.startswith("/") and path.endswith(f"/{item}") for path in named
        ):
            return True
        module_path = item.removesuffix(".py").removesuffix("/__init__")
        if module_path.removeprefix("src/").replace("/", ".") in modules:
            return True
    return False


def _sandbox_module_unavailable(text: str, baseline_root: Path | None) -> bool:
    from app.services.orchestration.diagnostics.debug_feedback import (
        unavailable_baseline_modules,
    )

    return baseline_root is not None and bool(
        unavailable_baseline_modules(text, baseline_root)
    )


def _baseline_excerpt(output: str) -> str:
    lines = str(output or "").splitlines()
    picked = [
        line
        for line in lines
        if line.startswith(("E ", "ERROR", "_"))
        or "ERROR collecting" in line
        or "Interrupted" in line
        or "no tests ran" in line
    ]
    text = "\n".join(picked or lines)
    return text[:_BASELINE_EXCERPT_CHARS]


def classify_baseline_pytest_result(
    *,
    return_code: int | None,
    output: str,
    pytest_args: tuple[str, ...],
    planned: set[str],
    baseline_root: Path | None = None,
) -> tuple[str, str]:
    """Attribute one baseline pytest result as ``(outcome, cause)``.

    An exit code alone never establishes a correctable diagnosis: collection,
    missing-target and empty-selection outcomes also need their pytest output
    evidence, and anything the accepted Plan itself changes is deferred.
    """

    from app.services.orchestration.diagnostics.debug_feedback import pytest_stopped

    text = str(output or "")
    if return_code is None:
        return BASELINE_INFRASTRUCTURE, "timeout"
    if return_code == 0:
        return BASELINE_PASSED, "exit_0"
    if return_code == 1:
        if pytest_stopped(text):
            return BASELINE_INDETERMINATE, PYTEST_STOPPED
        return BASELINE_TESTS_FAILED, "exit_1"
    if return_code == 2:
        failing = _COLLECTION_ERROR.findall(text)
        if not failing:
            return BASELINE_INDETERMINATE, "exit_2_without_collection_error"
        if any(_touches(path, planned) for path in failing):
            return BASELINE_DEFERRED, "collection_error_in_planned_file"
        if _implicates_planned_path(text, planned):
            return BASELINE_DEFERRED, "collection_error_in_planned_source"
        if _sandbox_module_unavailable(text, baseline_root):
            return BASELINE_UNUSABLE, SANDBOX_MODULE_UNAVAILABLE
        return BASELINE_UNUSABLE, "collection_error"
    if return_code == 4:
        missing = _TARGET_NOT_FOUND.search(text)
        if (
            not missing
            and (
                _CONFTEST_IMPORT_ERROR in text
                or "error: unrecognized arguments:" in text
            )
            and _sandbox_module_unavailable(text, baseline_root)
            and not _implicates_planned_path(text, planned)
        ):
            return BASELINE_UNUSABLE, SANDBOX_MODULE_UNAVAILABLE
        if not missing:
            return BASELINE_INDETERMINATE, "exit_4_without_missing_target"
        if _touches(missing.group(1).partition("::")[0], planned):
            return BASELINE_DEFERRED, "target_planned"
        return BASELINE_UNUSABLE, "target_not_found"
    if return_code == 5:
        if "no tests ran" not in text:
            return BASELINE_INDETERMINATE, "exit_5_without_empty_run"
        targets = [arg.partition("::")[0] for arg in pytest_args if arg[:1] != "-"]
        if any(is_test_path(path) for path in planned) or any(
            _touches(path, planned) for path in targets
        ):
            return BASELINE_DEFERRED, "tests_planned"
        return BASELINE_UNUSABLE, "no_tests_collected"
    return BASELINE_INDETERMINATE, f"exit_{return_code}"


def _original_project_dir(ctx: Any, project_dir: Path) -> Path | None:
    """The original project of this attempt, or None when it is not proven.

    That is the pre-run snapshot, for a retry as for the first attempt. Without
    one, only the first TaskExecution's workspace counts: a later attempt may
    reuse an interrupted candidate (CORE-13-R1).
    """

    from app.models import TaskExecution
    from app.services.orchestration.execution.runtime import pre_run_baseline

    recorded = pre_run_baseline(
        project_dir, ctx.task_id, getattr(ctx, "task_execution_id", None)
    )
    if recorded and Path(recorded["snapshot_path"]).is_dir():
        return Path(recorded["snapshot_path"]).resolve()
    prior = (
        ctx.db.query(TaskExecution.id)
        .filter(
            TaskExecution.session_id == ctx.session_id,
            TaskExecution.task_id == ctx.task_id,
            TaskExecution.id != ctx.task_execution_id,
        )
        .first()
    )
    return project_dir if prior is None else None


def _baseline_context(ctx: Any) -> Any:
    from app.services.orchestration.execution.sandbox_gateway import (
        SandboxExecutionContext,
    )

    return SandboxExecutionContext(
        db=ctx.db,
        task_execution_id=ctx.task_execution_id,
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        session_instance_id=getattr(ctx.session, "instance_id", None),
        verification_stage="planning_baseline",
    )


_STARTUP_ERROR = re.compile(r"(?m)^[\w.]+(?:Error|Exception|Warning|Failure): .+$")
# An import error inside an installed package: its frame directly precedes it.
_FAILING_PACKAGE = re.compile(
    r'(?m)^  File "\.sandbox-deps/(\w+)[^\n]*\n(?:    [^\n]*\n)*'
    r"(?:ImportError|ModuleNotFoundError): "
)


def explain_missing_environment(ctx: Any, names: list[str]) -> str:
    from app.services.orchestration.execution.sandbox_gateway import (
        explain_unavailable_modules,
    )

    return explain_unavailable_modules(_baseline_context(ctx), names)


def tests_that_cannot_start(ctx: Any, project_dir: Path) -> str | None:
    """Why the tests this Task needs cannot run on the unchanged project.

    Collection in the Sandbox needs no provider request. It decides only for a
    Task that requires test work, or one that already ended this way: another
    Task of the same project may not need the tests at all.
    """

    from sqlalchemy import or_

    from app.models import LogEntry
    from app.services.orchestration.diagnostics.debug_feedback import (
        unavailable_baseline_modules,
    )
    from app.services.orchestration.execution.sandbox_gateway import (
        C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        SandboxLateResult,
        run_contained_tool,
        sandbox_c2_mode_enabled,
        unsent_project_files,
    )
    from app.services.orchestration.planning.orientation_import_facts import (
        is_test_path,
    )
    from app.services.orchestration.planning.repair_faithfulness import (
        extract_required_file_paths,
    )
    from app.services.orchestration.planning.task_bootstrap_contract import (
        explicit_test_writing_requirement,
    )

    if not sandbox_c2_mode_enabled() or not getattr(ctx, "task_execution_id", None):
        return None
    if (
        not explicit_test_writing_requirement(ctx.prompt).required
        and not ctx.db.query(LogEntry.id)
        .filter(
            LogEntry.task_id == ctx.task_id,
            or_(
                *(
                    LogEntry.message.contains(reason, autoescape=True)
                    for reason in (
                        SANDBOX_MODULE_UNAVAILABLE,
                        PYTEST_STOPPED,
                        *_PROJECT_REFUSALS,
                    )
                )
            ),
        )
        .first()
    ):
        return None
    original = _original_project_dir(ctx, project_dir)
    if original is None:
        return None
    project_dir = original
    named = [
        path
        for path in extract_required_file_paths(ctx.prompt)
        if path.endswith(".py")
        and is_test_path(path)
        and ".." not in Path(path).parts
        and (project_dir / path).is_file()
    ]
    try:
        return_code, output = run_contained_tool(
            _baseline_context(ctx),
            "pytest",
            ["-qq", "--collect-only", *named[:8]],
            project_dir,
            C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        )
    except SandboxLateResult:
        return None
    except OSError as exc:
        reason = str(exc).removeprefix("sandbox_gateway_refused:")
        return reason if reason in _PROJECT_REFUSALS else None
    crash = [line for line in output.splitlines() if line.startswith("INTERNALERROR>")]
    if return_code == 1:
        # Collection alone has no failing test: pytest ended while starting.
        crash = _STARTUP_ERROR.findall(output)
        package = _FAILING_PACKAGE.findall(output)
        if crash and package and "ImportError" in crash[0]:
            return f"{SANDBOX_MODULE_UNAVAILABLE}:{package[-1]}"
    if return_code in {1, 3} and crash:
        # pytest itself failed on the unchanged project, whatever the Task names.
        return f"{PYTEST_STOPPED}: {crash[-1].removeprefix('INTERNALERROR>').strip()[:200]}"
    # Exit 4: pytest cannot start at all. Exit 2: some file does not load,
    # which matters only when these are the files the Task names.
    if return_code == 0 and named and unsent_project_files(project_dir):
        return _tests_need_unsent_files(ctx, project_dir, named[:8])
    if return_code != 4 and not (named and return_code == 2):
        return None
    modules = unavailable_baseline_modules(output, project_dir)
    return f"{SANDBOX_MODULE_UNAVAILABLE}:{','.join(modules)}" if modules else None


def _tests_need_unsent_files(
    ctx: Any, project_dir: Path, named: list[str]
) -> str | None:
    """The size refusal, when no named test passes without the unsent files.

    Only asked of a project that is too large to be sent completely. One test
    that passes shows that the rest of the project is enough to run them.
    """

    from app.services.orchestration.execution.baseline_comparison import parse_report
    from app.services.orchestration.execution.sandbox_gateway import (
        C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        SandboxLateResult,
        run_contained_tool,
    )

    try:
        return_code, output = run_contained_tool(
            _baseline_context(ctx),
            "pytest",
            named,
            project_dir,
            C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
            report_outcomes=True,
        )
    except (SandboxLateResult, OSError):
        return None
    report = parse_report(output) if return_code == 1 else None
    failed = report is not None and report.failures and not report.passed
    return "snapshot_too_large" if failed else None


def _run_baseline_pytest(
    ctx: Any, project_dir: Path, command: str
) -> tuple[str, str, int | None, str]:
    """One contained run; returns ``(outcome, cause, return_code, output)``."""

    from app.services.orchestration.execution.sandbox_gateway import (
        C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        SANDBOX_INFRASTRUCTURE_REFUSALS,
        SandboxLateResult,
        bound_sandbox_execution_context,
        execute_candidate_command_in_sandbox,
    )

    try:
        with bound_sandbox_execution_context(_baseline_context(ctx)):
            return_code, output = execute_candidate_command_in_sandbox(
                project_dir=project_dir,
                command=command,
                timeout_seconds=C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
            )
    except SandboxLateResult as exc:
        return BASELINE_REFUSED, str(exc), None, ""
    except OSError as exc:
        reason = str(exc).removeprefix("sandbox_gateway_refused:")
        if reason in SANDBOX_INFRASTRUCTURE_REFUSALS or reason.startswith(
            "bridge_result_invalid"
        ):
            return BASELINE_INFRASTRUCTURE, reason, None, ""
        return BASELINE_REFUSED, reason, None, ""
    return "", "", return_code, output


def admit_baseline_verification(
    ctx: Any,
    plan: list[dict[str, Any]],
    *,
    results_cache: dict[tuple[str, tuple[str, ...]], dict[str, Any]],
) -> dict[str, Any]:
    """Run applicable admitted pytest commands once on the unchanged baseline.

    Returns a JSON-safe record; ``unusable`` lists demonstrated,
    model-correctable findings.  ``results_cache`` is Planning-invocation
    state keyed by (baseline snapshot digest, admitted pytest arguments) and
    holds the observed ``(exit code, output)``, so a repaired Plan never reruns
    an unchanged command on an unchanged baseline and is classified against its
    own planned paths.
    """

    from app.services.orchestration.execution.sandbox_gateway import (
        SandboxSnapshotRejected,
        build_workspace_snapshot,
        sandbox_c2_mode_enabled,
    )

    record: dict[str, Any] = {
        "status": "not_applicable",
        "reason": None,
        "commands": [],
        "unusable": [],
        "gateway_executions": 0,
    }
    if not sandbox_c2_mode_enabled():
        record["reason"] = "contained_route_unavailable"
        return record
    project_dir = Path(str(ctx.orchestration_state.project_dir))
    commands = _planned_pytest_commands(plan, project_dir)
    if not commands:
        record["reason"] = "no_admitted_pytest_command"
        return record
    if not getattr(ctx, "task_execution_id", None):
        record["reason"] = "task_execution_identity_missing"
        return record
    original_dir = _original_project_dir(ctx, project_dir)
    if original_dir is None:
        record["reason"] = "workspace_baseline_unproven"
        return record
    project_dir = original_dir
    try:
        _snapshot, digest = build_workspace_snapshot(project_dir)
    except SandboxSnapshotRejected as exc:
        record.update(status="refused", reason=f"snapshot_refused:{exc.reason}")
        return record
    from app.services.orchestration.diagnostics.debug_feedback import (
        observed_pytest_case_count,
        observed_pytest_failures,
    )
    from app.services.orchestration.validation.accepted_path_authority import (
        accepted_plan_identity,
    )

    try:
        plan_identity: str | None = accepted_plan_identity(plan)
    except Exception:
        plan_identity = None
    # P48-ARCH-05-R1: bound to the attempt and Plan it was observed for, so
    # Execution never reads it for another attempt or Plan.
    record.update(
        status="checked",
        snapshot_sha256=digest,
        task_execution_id=ctx.task_execution_id,
        accepted_plan_identity=plan_identity,
    )
    planned = _planned_change_paths(plan)
    deferred_config = sorted(
        path
        for path in planned
        if path.rsplit("/", 1)[-1] in _CONFIG_OR_DEPENDENCY_FILES
        or path.rsplit("/", 1)[-1].startswith("requirements")
    )
    stop_reason: str | None = None
    for position, (text, args, steps) in enumerate(commands):
        entry: dict[str, Any] = {"command": text, "step_numbers": steps}
        targets = [arg.partition("::")[0] for arg in args if arg[:1] != "-"]
        if position >= MAX_BASELINE_VERIFICATION_COMMANDS:
            entry.update(outcome="not_checked", cause="baseline_command_bound")
        elif stop_reason is not None:
            entry.update(outcome="not_checked", cause=stop_reason)
        elif deferred_config:
            entry.update(outcome=BASELINE_DEFERRED, cause="planned_configuration")
        elif any(
            _touches(path, planned) for path in targets
        ) and not _pytest_targets_exist(project_dir, args):
            entry.update(outcome=BASELINE_DEFERRED, cause="target_planned")
        else:
            environment_probe = any(_touches(path, planned) for path in targets)
            reused = (digest, args) in results_cache
            if reused:
                # P48-ARCH-05-R1: the cache holds the observed run; the
                # classification depends on this Plan's planned paths.
                outcome, cause = None, None
                return_code, output = results_cache[(digest, args)]
            else:
                outcome, cause, return_code, output = _run_baseline_pytest(
                    ctx, project_dir, text
                )
                record["gateway_executions"] += 1
            if not outcome:
                outcome, cause = classify_baseline_pytest_result(
                    return_code=return_code,
                    output=output,
                    pytest_args=args,
                    planned=planned,
                    baseline_root=project_dir,
                )
                if (outcome, cause) == (
                    BASELINE_UNUSABLE,
                    "collection_error",
                ) and _only_required_tests_do_not_load(ctx, project_dir, output):
                    outcome, cause = BASELINE_DEFERRED, "required_test_does_not_load"
            result = {
                "outcome": outcome,
                "cause": cause,
                "exit_code": return_code,
                "excerpt": _baseline_excerpt(output) if output else "",
                **(observed_pytest_failures(output) if output else {}),
                "pytest_case_count": observed_pytest_case_count(output),
            }
            if environment_probe:
                # A pre-mutation pass/failure can establish that the
                # environment collected and executed the existing target, but
                # it cannot establish post-mutation behavior. Preserve that
                # distinction. Environment-only failures are also deferred:
                # rejecting here would spend Planning Repair before the
                # candidate reaches the existing post-mutation environment
                # recovery/Review Hold route. The original classification is
                # retained as compatibility evidence, never as verification
                # success.
                result["environment_probe"] = True
                result["pre_mutation_outcome"] = outcome
                result["pre_mutation_cause"] = cause
                if outcome in {BASELINE_PASSED, BASELINE_TESTS_FAILED}:
                    result["outcome"] = BASELINE_DEFERRED
                    result["cause"] = "target_planned"
                    result["environment_compatibility"] = "supported"
                elif outcome in {BASELINE_DEFERRED, BASELINE_UNUSABLE}:
                    result["outcome"] = BASELINE_DEFERRED
                    result["cause"] = "environment_compatibility_unknown"
                    result["environment_compatibility"] = "unknown"
            if outcome in {BASELINE_INFRASTRUCTURE, BASELINE_REFUSED}:
                # The same Gateway answer applies to every later command.
                stop_reason = f"{outcome}:{cause}"
            elif not reused:
                results_cache[(digest, args)] = (return_code, output)
            entry.update(result, reused=reused)
        record["commands"].append(entry)
        if entry.get("outcome") == BASELINE_UNUSABLE:
            record["unusable"].append(entry)
    return record


def _only_required_tests_do_not_load(ctx: Any, project_dir: Path, output: str) -> bool:
    """Whether every file that fails to load is a test the Task requires.

    It may import what the Task asks for, also through a module the Plan does
    not change. The model did not choose it and cannot choose another.
    """

    from app.services.orchestration.validation.candidate_checks import (
        required_tests,
    )

    text = getattr(ctx, "acceptance_task_prompt", None) or getattr(ctx, "prompt", "")
    required = {
        target.partition("::")[0]
        for target in required_tests(str(text or ""), project_dir)
    }
    failing = set(_COLLECTION_ERROR.findall(output))
    return bool(failing) and failing <= required


def baseline_unusable_repair_verdict(verdict: Any, record: dict[str, Any]) -> Any:
    """The existing Validator verdict, downgraded to ``repair_required``.

    The accepted Plan's authority is withheld: an unresolved unusable Plan
    is never persisted with Accepted Path Authority.
    """

    from dataclasses import replace

    from app.services.orchestration.types import PlanRepairRequired

    reasons = [
        f"{BASELINE_VERIFICATION_UNUSABLE}: step "
        + ", ".join(str(n) for n in item["step_numbers"])
        + f" command `{item['command']}` cannot run on the unchanged repository "
        f"baseline ({item['cause']}, exit {item.get('exit_code')}). "
        f"Baseline verification output: {item.get('excerpt') or 'unavailable'}\n"
        "Select verification that can run on this repository (or a focused "
        "test file the Plan creates); keep a real verification step."
        for item in record["unusable"]
    ]
    details = {
        key: value
        for key, value in dict(verdict.details or {}).items()
        if key != "accepted_path_authority"
    }
    details["semantic_violation_codes"] = list(
        dict.fromkeys(
            [
                *(details.get("semantic_violation_codes") or []),
                BASELINE_VERIFICATION_UNUSABLE,
            ]
        )
    )
    details["baseline_verification_admission"] = record
    return PlanRepairRequired(
        replace(
            verdict.verdict,
            status="repair_required",
            reasons=reasons,
            details=details,
        )
    )
