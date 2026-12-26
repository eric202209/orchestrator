"""Bounded debug-repair helpers for the execution/debug loop."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from app.config import settings
from app.runtime_naming import (
    BOUNDED_DEBUG_REPAIR_PROMPT_MODE,
    bounded_debug_repair_timeout_alias_details,
    debug_prompt_mode_alias_details,
    is_bounded_debug_repair_mode,
)
from app.services.orchestration.diagnostics.debug_feedback import (
    debug_repair_source_path,
)
from app.services.orchestration.diagnostics.public_api_guard import (
    DEBUG_REPAIR_PUBLIC_API_REMOVED_REASON,
    detect_debug_repair_public_api_removal,
)
from app.services.orchestration.diagnostics.signature_guard import (
    BOUNDED_DEBUG_REPAIR_SIGNATURE_VIOLATION_REASON,
    check_bounded_debug_repair_signature_contract,
)
from app.services.orchestration.execution.runtime import workspace_snapshot_key
from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.execution.structured_op_repair import (
    AttemptAppendedTest,
    fixture_names,
    added_test_names,
)
from app.services.orchestration.validation.integrity import (
    generated_tests,
    python_files,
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
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)
from app.services.orchestration.planning.source_materialization import (
    _independent_acceptance_file_paths,
)
from app.services.orchestration.planning.orientation_import_facts import is_test_path
from app.services.observability.planning_provider_evidence import (
    PlanningRepairResponseEvidence,
    debug_repair_response_evidence_target,
)
from app.services.orchestration.state.execution_states import OrchestrationPhase
from app.services.workspace.workspace_paths import AUTO_SNAPSHOT_ROOT


def _is_source_or_test_path(path: Any) -> bool:
    raw = str(path or "").strip().replace("\\", "/")
    try:
        normalized = declare(strip_current_directory_prefix(raw)).value
    except PathAuthorityError:
        return False
    return normalized.startswith(("src/", "tests/", "test/")) or "/tests/" in normalized


def _is_weak_completion_verifier_failure(envelope: Any) -> bool:
    if envelope is None or getattr(envelope, "failure_class", None) != (
        "completion_validation_failed"
    ):
        return False
    command = str(getattr(envelope, "failed_command", "") or "").strip().lower()
    if not command:
        return False
    if not re.search(r"\b(?:python3?|node)\s+-(?:c|e)\b", command):
        return False
    return bool(
        ("sys.argv" in command or "process.argv" in command)
        and re.search(r"['\"]--[a-z0-9][a-z0-9-]*['\"]", command)
    )


def accepted_step_verification(
    accepted_step: Any, envelope: Any, *, is_verification: Callable[[str], bool]
) -> Optional[str]:
    """The check a source or test repair of this accepted step reruns.

    P46C-05A: the accepted step owns its verification, so the model does not
    regenerate it.  The value is only read from the step; admission, route and
    executor checks still decide whether it may run.

    ``""``: the step declares no command at all and is judged by its expected
    files and later steps.  ``None``: there is nothing to reuse, because the
    failed verifier is itself the defect or the step's only evidence is a
    command that is not a verification.  The answer must then supply one.
    """

    if not isinstance(accepted_step, dict) or _is_weak_completion_verifier_failure(
        envelope
    ):
        return None
    verification = str(accepted_step.get("verification") or "").strip()
    if verification:
        return verification
    commands = [
        str(command).strip()
        for command in accepted_step.get("commands") or []
        if str(command or "").strip()
    ]
    if not commands:
        return "" if accepted_step.get("ops") else None
    if len(commands) == 1 and is_verification(commands[0]):
        return commands[0]
    return None


def _command_fix_materially_targets_source_or_tests(command: str) -> bool:
    lowered = str(command or "").strip().lower().replace("\\", "/")
    if not any(marker in lowered for marker in ("src/", "tests/", "test/")):
        return False
    return bool(
        re.search(
            r"\b(?:sed|perl)\b|>>?|write_text|replace\(|open\(|path\(",
            lowered,
        )
    )


def bounded_debug_repair_command_authority_rejection(
    debug_data: Any,
    accepted_step: Any,
    *,
    command_is_admitted: Optional[Callable[[str], bool]] = None,
) -> Optional[str]:
    """Reject DEBUG repair commands unless the accepted step or executor admits them.

    DEBUG repair may update source operations under its separate APA/GR2
    contract. A changed command is eligible only when the caller rechecks it
    against the same local executor admission used for Plan execution.
    """

    if not isinstance(debug_data, dict) or not isinstance(accepted_step, dict):
        return "debug_repair_command_not_authorized: accepted step is unavailable"

    approved: set[str] = set()
    accepted_commands = accepted_step.get("commands")
    if isinstance(accepted_commands, list):
        approved.update(
            str(command).strip()
            for command in accepted_commands
            if str(command or "").strip()
        )
    for key in ("verification", "rollback"):
        value = accepted_step.get(key)
        if isinstance(value, str) and value.strip():
            approved.add(value.strip())

    proposed: list[str] = []
    if str(debug_data.get("fix_type") or "").strip() == "command_fix":
        value = debug_data.get("fix")
        if isinstance(value, str) and value.strip():
            proposed.append(value.strip())
    for key in ("verification", "verification_command"):
        value = debug_data.get(key)
        if isinstance(value, str) and value.strip():
            proposed.append(value.strip())

    for command in proposed:
        if command in approved:
            continue
        admitted = False
        if command_is_admitted is not None:
            try:
                admitted = bool(command_is_admitted(command))
            except Exception:
                admitted = False
        if not admitted:
            return f"debug_repair_command_not_authorized: {command}"
    return None


def _debug_repair_materially_changes_source_or_tests(
    debug_data: dict[str, Any]
) -> bool:
    fix_type = str((debug_data or {}).get("fix_type") or "").strip()
    if fix_type == "ops_fix":
        return any(
            isinstance(op, dict) and _is_source_or_test_path(op.get("path"))
            for op in (debug_data.get("ops") or [])
        )
    if fix_type == "code_fix":
        return any(
            _is_source_or_test_path(path)
            for path in (debug_data.get("expected_files") or [])
        )
    if fix_type == "command_fix":
        return _command_fix_materially_targets_source_or_tests(
            str(debug_data.get("fix") or "")
        )
    return fix_type == "revise_plan"


def _bounded_debug_repair_source_edit_context(
    step: dict[str, Any], envelope: Any
) -> bool:
    # Phase 40C-2: source is recognized by the canonical product-source rule,
    # so flat-layout packages count like ``src/`` ones; tests never do.
    ops = step.get("ops") if isinstance(step, dict) else []
    if isinstance(ops, list) and any(
        isinstance(op, dict) and debug_repair_source_path(op.get("path")) for op in ops
    ):
        return True
    expected_files = step.get("expected_files") if isinstance(step, dict) else []
    if isinstance(expected_files, list) and any(
        debug_repair_source_path(path) for path in expected_files
    ):
        return True
    changed_files = (
        getattr(envelope, "changed_files", []) if envelope is not None else []
    )
    return any(debug_repair_source_path(path) for path in changed_files)


def _bounded_debug_repair_prior_source_paths(
    orchestration_state: Any,
    failed_step_index: int,
) -> list[str]:
    """Return ordered source paths written before the failed execution step."""

    paths: list[str] = []
    seen: set[str] = set()

    def add_path(path: Any) -> None:
        normalized = debug_repair_source_path(path)
        if normalized and normalized.endswith(".py") and normalized not in seen:
            seen.add(normalized)
            paths.append(normalized)

    for result in getattr(orchestration_state, "execution_results", []) or []:
        step_number = getattr(result, "step_number", 0) or 0
        if step_number <= failed_step_index:
            for path in getattr(result, "files_changed", []) or []:
                add_path(path)

    for prior_step in (getattr(orchestration_state, "plan", []) or [])[
        :failed_step_index
    ]:
        if not isinstance(prior_step, dict):
            continue
        for operation in prior_step.get("ops") or []:
            if isinstance(operation, dict) and operation.get("op") in {
                "write_file",
                "append_file",
                "replace_in_file",
            }:
                add_path(operation.get("path"))
    return paths


def _bounded_debug_repair_accepted_operations(
    orchestration_state: Any,
    failed_step_index: int,
) -> list[dict[str, Any]]:
    """File ops of the Plan up to and including the failed step, in order.

    P44-CORE-03 (G2): they locate the changed region of a truncated source
    window when the failure output names no line of it.  They select what is
    shown only; they grant no authority.
    """

    return [
        operation
        for step in (getattr(orchestration_state, "plan", []) or [])[
            : failed_step_index + 1
        ]
        if isinstance(step, dict)
        for operation in step.get("ops") or []
        if isinstance(operation, dict)
        and operation.get("op") in {"write_file", "append_file", "replace_in_file"}
    ]


def _bounded_debug_repair_prompt_manifest(metadata: dict[str, Any]) -> dict[str, Any]:
    """Select non-sensitive changed-file context fields for prompt observability."""

    return {
        "bounded_execution_debug_repair_changed_file_context_present": bool(
            metadata.get("bounded_execution_debug_repair_changed_file_context_present")
        ),
        "bounded_execution_debug_repair_changed_file_context_paths": list(
            metadata.get("bounded_execution_debug_repair_changed_file_context_paths")
            or []
        ),
        "bounded_execution_debug_repair_changed_file_context_chars": int(
            metadata.get("bounded_execution_debug_repair_changed_file_context_chars")
            or 0
        ),
    }


def _bounded_debug_repair_output_observability(
    repair_output: str,
    debug_data: dict[str, Any],
) -> dict[str, Any]:
    paths: list[str] = []
    for operation in debug_data.get("ops") or []:
        if not isinstance(operation, dict):
            continue
        path = _safe_relative_op_path(operation.get("path"))
        if path and path not in paths:
            paths.append(path)
    return {
        "repair_output_sha256": hashlib.sha256(
            str(repair_output or "").encode("utf-8")
        ).hexdigest(),
        "repair_output_changed_paths": paths,
    }


def _is_low_value_weak_verifier_command_fix(
    envelope: Any, debug_data: dict[str, Any]
) -> bool:
    if not _is_weak_completion_verifier_failure(envelope):
        return False
    if str((debug_data or {}).get("fix_type") or "") != "command_fix":
        return False
    if _debug_repair_materially_changes_source_or_tests(debug_data):
        return False
    command = str((debug_data or {}).get("fix") or "").strip().lower()
    if re.match(r"^echo\s+['\"]?--[a-z0-9][a-z0-9-]*['\"]?", command):
        return True
    verification = str((debug_data or {}).get("verification") or "").strip().lower()
    failed_command = str(getattr(envelope, "failed_command", "") or "").strip().lower()
    return bool(
        ("sys.argv" in failed_command or "process.argv" in failed_command)
        and re.search(r"['\"]--[a-z0-9][a-z0-9-]*['\"]", verification)
    )


def _debug_repair_output_excerpt(value: Any, max_chars: int = 500) -> str:
    text = str(value or "").strip()
    text = re.sub(r"```(?:json|javascript|js|python|bash|sh|shell)?", "", text)
    text = text.replace("```", "").strip()
    text = re.sub(
        r"(?i)(api[_-]?key|access[_-]?token|secret|password|bearer)\s*[:=]\s*"
        r"['\"]?[^'\"\\s,}]+",
        r"\1=<redacted>",
        text,
    )
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _safe_relative_op_path(path_value: Any) -> Optional[str]:
    raw_path = str(path_value or "").strip().replace("\\", "/")
    if not raw_path:
        return None
    # Only a literal ``./`` prefix is dropped, so ``../x`` and ``/x`` stay
    # invalid instead of becoming ``x`` and ``.env`` keeps its name.
    relative = strip_current_directory_prefix(raw_path)
    path = Path(relative)
    if not relative or path.is_absolute() or ".." in path.parts:
        return None
    return relative


def _debug_repair_attempt_binding(
    *,
    accepted_path_authority: Any,
    accepted_plan: Any,
    orchestration_state: Any,
    task_execution_id: Any,
    task_execution_status: Any,
    project_dir: Path,
    task: Any,
) -> Optional[tuple[str, str, set[str]]]:
    """Bind test repair to the running, unpublished attempt; ``None`` refuses.

    Returns the workspace identity, the accepted Plan identity, and the
    independent acceptance paths that no repair may touch.
    """

    def _status(value: Any) -> str:
        value = getattr(value, "value", value)
        return str(value or "").strip().lower()

    if accepted_path_authority is None or task_execution_id is None:
        return None
    if _status(task_execution_status) != "running":
        return None
    if _status(getattr(orchestration_state, "status", None)) in {
        "done",
        "aborted",
    }:
        return None
    if (
        _status(getattr(task, "workspace_status", None))
        in {
            "promoted",
            "published",
        }
        or getattr(task, "promoted_at", None) is not None
    ):
        return None

    try:
        workspace_identity = str(Path(project_dir).resolve())
        if accepted_path_authority.workspace_identity != workspace_identity:
            return None
        plan_identity = accepted_plan_identity(accepted_plan)
        if accepted_path_authority.accepted_plan_identity != plan_identity:
            return None
    except Exception:
        return None

    try:
        protected_acceptance = {
            strip_current_directory_prefix(str(path).strip().replace("\\", "/"))
            for path in _independent_acceptance_file_paths(
                str(getattr(orchestration_state, "task_description", "") or "")
            )
            if str(path).strip()
        }
    except Exception:
        return None

    return workspace_identity, plan_identity, protected_acceptance


def derive_bounded_debug_repair_generated_test_paths(
    *,
    accepted_path_authority: Any,
    accepted_plan: Any,
    orchestration_state: Any,
    current_step_result: Any,
    task_execution_id: Any,
    task_execution_status: Any,
    project_dir: Path,
    task: Any = None,
) -> tuple[str, ...]:
    """Derive exact generated-test paths eligible for this Debug Repair.

    This is an execution-provenance projection, not a new grant source.  Every
    returned path must have the existing APA ``creation_authorized`` grant, an
    accepted-plan creation operation, a current-TaskExecution StepResult with
    ``created_files`` provenance, and a live regular-file observation in the
    APA workspace.  Missing or legacy provenance fails closed.
    """

    binding = _debug_repair_attempt_binding(
        accepted_path_authority=accepted_path_authority,
        accepted_plan=accepted_plan,
        orchestration_state=orchestration_state,
        task_execution_id=task_execution_id,
        task_execution_status=task_execution_status,
        project_dir=project_dir,
        task=task,
    )
    if binding is None:
        return ()
    workspace_identity, plan_identity, protected_acceptance = binding

    plan_creation_paths_by_step: dict[int, set[str]] = {}
    for index, step in enumerate(accepted_plan or [], start=1):
        if not isinstance(step, dict):
            continue
        try:
            step_number = int(step.get("step_number", index))
        except (TypeError, ValueError):
            step_number = index
        paths: set[str] = set()
        for operation in step.get("ops") or []:
            if not isinstance(operation, dict):
                continue
            if str(operation.get("op") or "").strip() not in {
                "write_file",
                "append_file",
            }:
                continue
            relative = _safe_relative_op_path(operation.get("path"))
            if relative:
                paths.add(relative)
        if paths:
            plan_creation_paths_by_step[step_number] = paths

    if not plan_creation_paths_by_step:
        return ()

    execution_results = list(
        getattr(orchestration_state, "execution_results", []) or []
    )
    if current_step_result is not None:
        execution_results.append(current_step_result)

    paths: list[str] = []
    seen: set[str] = set()
    for result in execution_results:
        result_execution_id = getattr(result, "task_execution_id", None)
        if result_execution_id is None and isinstance(result, dict):
            result_execution_id = result.get("task_execution_id")
        if str(result_execution_id) != str(task_execution_id):
            continue

        result_workspace = getattr(result, "workspace_identity", None)
        if result_workspace is None and isinstance(result, dict):
            result_workspace = result.get("workspace_identity")
        if str(result_workspace or "") != workspace_identity:
            continue
        result_plan_identity = getattr(result, "accepted_plan_identity", None)
        if result_plan_identity is None and isinstance(result, dict):
            result_plan_identity = result.get("accepted_plan_identity")
        if str(result_plan_identity or "") != plan_identity:
            continue

        step_number = getattr(result, "step_number", None)
        if step_number is None and isinstance(result, dict):
            step_number = result.get("step_number")
        try:
            creation_paths = plan_creation_paths_by_step[int(step_number)]
        except (KeyError, TypeError, ValueError):
            continue

        created_files = getattr(result, "created_files", None)
        if created_files is None and isinstance(result, dict):
            created_files = result.get("created_files")
        changed_files = getattr(result, "files_changed", None)
        if changed_files is None and isinstance(result, dict):
            changed_files = result.get("files_changed")
        changed = {
            strip_current_directory_prefix(str(path).strip().replace("\\", "/"))
            for path in (changed_files or [])
            if str(path).strip()
        }

        for raw_path in created_files or []:
            relative = _safe_relative_op_path(raw_path)
            if (
                not relative
                or relative not in creation_paths
                or relative not in changed
                or relative in protected_acceptance
                or relative in seen
            ):
                continue
            try:
                declared = declare(relative)
                if classify_trust(declared) is not TrustClass.PRODUCT:
                    continue
                if not is_test_path(declared.value):
                    continue
                grant = accepted_path_authority.grant_for(declared)
                if (
                    grant is None
                    or grant.grant_class is not GrantClass.CREATION_AUTHORIZED
                    or grant.provenance
                    not in {
                        GrantProvenance.ACCEPTED_PLAN,
                        GrantProvenance.TASK_EXPLICIT_SCOPE,
                    }
                ):
                    continue
                observation = observe(Path(project_dir), declared)
            except (PathAuthorityError, OSError):
                continue
            if (
                observation.exists
                and observation.entry_type.value == "regular_file"
                and not observation.symlink_segment
            ):
                seen.add(relative)
                paths.append(relative)
    return tuple(paths)


def derive_bounded_debug_repair_appended_tests(
    *,
    accepted_path_authority: Any,
    accepted_plan: Any,
    orchestration_state: Any,
    current_step_result: Any,
    task_execution_id: Any,
    task_execution_status: Any,
    project_dir: Path,
    task: Any = None,
) -> dict[str, AttemptAppendedTest]:
    """Existing test files whose only change is text this attempt appended.

    P46C-01-C4.  Ownership is proved by bytes, not by position or matching
    text: the current file must equal this TaskExecution's pre-run snapshot
    followed by the content of the accepted ``append_file`` operations this
    attempt executed, in order.  Any other operation on the path, or any
    missing or different evidence, leaves the whole file protected.
    """

    binding = _debug_repair_attempt_binding(
        accepted_path_authority=accepted_path_authority,
        accepted_plan=accepted_plan,
        orchestration_state=orchestration_state,
        task_execution_id=task_execution_id,
        task_execution_status=task_execution_status,
        project_dir=project_dir,
        task=task,
    )
    if binding is None or getattr(task, "id", None) is None:
        return {}
    workspace_identity, plan_identity, protected_acceptance = binding
    root = Path(workspace_identity)
    snapshot = (
        root / AUTO_SNAPSHOT_ROOT / workspace_snapshot_key(task.id, task_execution_id)
    )

    changed_by_step: dict[int, set[str]] = {}
    for result in [
        *(getattr(orchestration_state, "execution_results", None) or []),
        current_step_result,
    ]:
        if (
            str(getattr(result, "task_execution_id", None)) == str(task_execution_id)
            and getattr(result, "workspace_identity", None) == workspace_identity
            and getattr(result, "accepted_plan_identity", None) == plan_identity
        ):
            changed_by_step.setdefault(result.step_number, set()).update(
                result.files_changed or []
            )

    appended: dict[str, str] = {}
    excluded: set[str] = set(protected_acceptance)
    for step_number, step in enumerate(accepted_plan or [], start=1):
        for operation in (step.get("ops") if isinstance(step, dict) else None) or []:
            path = _safe_relative_op_path(
                operation.get("path") if isinstance(operation, dict) else None
            )
            if not path:
                return {}
            content = operation.get("content")
            if operation.get("op") != "append_file" or not isinstance(content, str):
                excluded.add(path)
            elif path in changed_by_step.get(step_number, ()):
                appended[path] = appended.get(path, "") + content

    owned: dict[str, AttemptAppendedTest] = {}
    fixtures = fixture_names(
        (root / path).read_bytes()
        for path in (python_files(root) if appended else ())
        if (root / path).is_file()
    )
    for path, content in appended.items():
        if path in excluded or not path.endswith(".py") or not content:
            continue
        try:
            declared = declare(path)
            grant = accepted_path_authority.grant_for(declared)
            if (
                declared.value != path
                or classify_trust(declared) is not TrustClass.PRODUCT
                or not is_test_path(path)
                or grant is None
                or grant.grant_class is not GrantClass.EXISTING_MUTABLE
            ):
                continue
            before, now = observe(snapshot, declared), observe(root, declared)
            if before.content_sha256 is None or now.content_sha256 is None:
                continue
            baseline_bytes = (snapshot / path).read_bytes()
            appended_bytes = content.encode("utf-8")
            if task_execution_id in (
                getattr(orchestration_state, "debug_repair_task_execution_ids", None)
                or ()
            ) and path in (getattr(current_step_result, "files_changed", None) or ()):
                # This attempt's own repair rewrote its appended text. The
                # original bytes must still be there, unchanged and first.
                live_bytes = (root / path).read_bytes()
                if live_bytes.startswith(baseline_bytes):
                    appended_bytes = live_bytes[len(baseline_bytes) :]
            test = AttemptAppendedTest(
                baseline=baseline_bytes,
                appended=appended_bytes,
                fixtures=fixtures,
            )
        except (PathAuthorityError, OSError, UnicodeEncodeError):
            continue
        # The executor rewrites text files with universal newlines, so a
        # carriage return could not be preserved byte for byte.
        if (
            b"\r" not in test.content
            and hashlib.sha256(test.baseline).hexdigest() == before.content_sha256
            and hashlib.sha256(test.content).hexdigest() == now.content_sha256
        ):
            owned[path] = test
    return owned


def attempt_owned_tests(
    project_dir: Path,
    created_paths: Iterable[str],
    appended_tests: Mapping[str, AttemptAppendedTest],
    still_failing: Iterable[str],
) -> dict[str, AttemptAppendedTest]:
    """Every test file this repair may change, with the tests it may retire.

    ``still_failing`` are the test ids that failed before and after an earlier
    repair of this attempt. A parametrized test is never retired: its other
    cases may pass.
    """

    owned = {
        **{
            path: AttemptAppendedTest(b"", (project_dir / path).read_bytes())
            for path in created_paths
        },
        **appended_tests,
    }
    names: dict[str, set[str]] = {}
    for test_id in still_failing:
        path, _, name = test_id.partition("::")
        if "[" not in name:
            names.setdefault(path, set()).add(name)
    return {
        path: replace(
            test,
            retirable=added_test_names(test) & names.get(path, set()),
        )
        for path, test in owned.items()
    }


def only_added_tests_fail(
    project_dir: Path, baseline: Optional[Mapping[str, Any]], failing: Iterable[str]
) -> bool:
    """Whether every failing test is one this attempt added or edited."""

    snapshot = Path(str((baseline or {}).get("snapshot_path") or ""))
    failed = {
        (path, name.partition("[")[0].replace("::", "."))
        for path, _, name in (test_id.partition("::") for test_id in failing)
    }
    if not failed or not baseline or not snapshot.is_dir():
        return False
    return failed <= generated_tests(
        project_dir, snapshot, {path for path, _name in failed}
    )


def files_before_repair(
    project_dir: Path, paths: Iterable[Any]
) -> dict[str, Optional[bytes]]:
    """What a repair is about to replace; None for a file that does not exist.

    Empty when one of them is not an ordinary file of the project: then the
    candidate from before the repair cannot be put back.
    """

    root = Path(project_dir).resolve()
    found: dict[str, Optional[bytes]] = {}
    for raw in paths:
        path = _safe_relative_op_path(raw)
        target = root / path
        if not path or target.resolve() != target or target.is_dir():
            return {}
        found[path] = target.read_bytes() if target.is_file() else None
    return found


def put_files_back(project_dir: Path, files: Mapping[str, Optional[bytes]]) -> None:
    root = Path(project_dir).resolve()
    for path, content in files.items():
        if content is None:
            (root / path).unlink(missing_ok=True)
        else:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(content)


def candidate_left_to_review(
    context: Any,
    *,
    project_dir: Path,
    command: str,
    before_repair: Mapping[str, Optional[bytes]],
    replace_files: Callable[[Mapping[str, Optional[bytes]]], bool],
) -> Optional[Any]:
    """The comparison of a candidate that only fails tests the attempt added.

    Asked when nothing repairs the attempt any more. A repair that did not help
    may have changed the part that was right, so the candidate from before it
    comes first, and the present one second. ``replace_files`` writes under the
    attempt's mutation authority and says whether it still had it. Without a
    result the workspace is as it was.
    """

    from app.services.orchestration.execution.baseline_comparison import (
        compare_with_original_project,
    )
    from app.services.orchestration.execution.sandbox_gateway import (
        SandboxLateResult,
        sandbox_c2_mode_enabled,
        sandbox_pytest_arguments,
    )

    arguments = sandbox_pytest_arguments(command, project_dir)
    if context is None or not arguments or not sandbox_c2_mode_enabled():
        return None

    def compared() -> Optional[Any]:
        try:
            comparison = compare_with_original_project(
                context,
                project_dir=project_dir,
                pytest_args=arguments,
                repair_is_over=True,
            )
        except SandboxLateResult:
            return None
        return comparison if comparison and comparison.own_failures else None

    present = files_before_repair(project_dir, before_repair)
    if present != before_repair and set(present) == set(before_repair):
        if not replace_files(before_repair):
            return None
        comparison = compared()
        if comparison is not None:
            return comparison
        if not replace_files(present):
            return None
    return compared()


def _bounded_debug_repair_stale_replace_issues(
    ops: Any,
    project_dir: Path,
) -> list[dict[str, Any]]:
    if not isinstance(ops, list):
        return []
    issues: list[dict[str, Any]] = []
    for index, op in enumerate(ops):
        if not isinstance(op, dict):
            continue
        if str(op.get("op") or "").strip() != "replace_in_file":
            continue
        relative = _safe_relative_op_path(op.get("path"))
        old_text = str(op.get("old") or "")
        if not relative:
            issues.append(
                {
                    "index": index,
                    "path": str(op.get("path") or ""),
                    "old": old_text,
                    "reason": "invalid_path",
                    "current_excerpt": "",
                }
            )
            continue
        target = project_dir / relative
        if not target.exists() or not target.is_file():
            issues.append(
                {
                    "index": index,
                    "path": relative,
                    "old": old_text,
                    "reason": "target_missing",
                    "current_excerpt": "",
                }
            )
            continue
        try:
            current_text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            current_text = target.read_text(encoding="utf-8", errors="replace")
        if old_text not in current_text:
            issues.append(
                {
                    "index": index,
                    "path": relative,
                    "old": old_text,
                    "reason": "old_text_not_found",
                    "current_excerpt": current_text[:6000],
                }
            )
    return issues


def debug_repair_contract_issues(
    ops: Any, project_dir: Path, change_set: Optional[Mapping[str, Any]]
) -> tuple[Optional[str], list[dict[str, Any]]]:
    """Why an otherwise applicable repair would break existing definitions.

    The refusal itself is decided later and unchanged; this only lets the one
    correction, which stale text already gets, name the mistake.
    """

    removals = detect_debug_repair_public_api_removal(project_dir=project_dir, ops=ops)
    if removals:
        return DEBUG_REPAIR_PUBLIC_API_REMOVED_REASON, [
            {
                "path": removal.path,
                "reason": "removes names that tests import: "
                + ", ".join(removal.removed_symbols),
                "current_excerpt": _current_definitions(
                    project_dir / removal.path, removal.removed_symbols
                ),
            }
            for removal in removals
        ]
    explained = {
        "duplicate_definition": "defines it a second time; replace the current "
        "definition instead of adding another one",
        "signature_changed": "changes the signature of an existing function",
        "missing_existing_definition": "removes an existing function",
    }
    violations = [
        violation
        for violation in check_bounded_debug_repair_signature_contract(
            project_dir=project_dir, ops=ops, change_set=change_set
        )
        if violation.violation_type in explained
    ]
    return BOUNDED_DEBUG_REPAIR_SIGNATURE_VIOLATION_REASON, [
        {
            "path": violation.path,
            "reason": f"{violation.qualified_name}: "
            f"{explained[violation.violation_type]}",
            "current_excerpt": _current_definitions(
                project_dir / violation.path, [violation.qualified_name]
            ),
        }
        for violation in violations[:5]
    ]


def _current_definitions(path: Path, names: Iterable[str]) -> str:
    """The exact current text of these definitions, by qualified name."""

    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines(keepends=True)
    names = set(names)
    found: list[str] = []

    def visit(body: Iterable[ast.stmt], prefix: str) -> None:
        for node in body:
            if not isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                continue
            if prefix + node.name in names:
                first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                found.append("".join(lines[first - 1 : node.end_lineno]))
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")

    try:
        visit(ast.parse(text).body, "")
    except (SyntaxError, ValueError):
        pass
    return ("\n".join(found) or text)[:6000]


def _build_bounded_debug_repair_stale_replace_correction_prompt(
    *,
    debug_data: dict[str, Any],
    stale_issues: list[dict[str, Any]],
    step_owns_verification: bool = False,
) -> str:
    example_verification = ',"verification_command":"python3 -m pytest -q"'
    if step_owns_verification:
        example_verification = ""
        debug_data = {k: v for k, v in debug_data.items() if k != "verification"}
    return (
        "Return only a bare JSON array containing one source repair object. "
        "No markdown. No prose.\n"
        "The prior repair was not applied, because of the problems listed below. "
        "Correct only the operation(s) that cause them; keep every other operation "
        "and its intent.\n"
        "For each failed target, use either:\n"
        "1. replace_in_file with old copied exactly from the current file excerpt; or\n"
        "2. write_file with complete grounded file content preserving imports and public signatures.\n"
        "Do not infer old signatures from tests. Do not use shell commands, cat, sed, heredocs, or python -c to mutate files.\n"
        "Schema example:\n"
        '[{"repair_type":"ops_fix","ops":[{"op":"replace_in_file","path":"src/...","old":"exact current text","new":"replacement"}]'
        f"{example_verification}}}]\n\n"
        "Prior normalized repair object:\n"
        f"{json.dumps(debug_data, indent=2, sort_keys=True)}\n\n"
        "Problems, with exact current file excerpts:\n"
        f"{json.dumps(stale_issues, indent=2, sort_keys=True)}\n"
    )


def bounded_debug_repair_correction_runtime_refusal(runtime: Any) -> Optional[str]:
    """Refuse a stale-replace correction runtime that could act on the workspace.

    P42-V17-N: correction generation is observational.  It may only run on the
    role-owned DEBUG_REPAIR runtime, and only when that backend declares no
    tool execution.  An absent runtime or undeclared capability fails closed;
    there is no fallback to the Execution runtime.
    """

    if runtime is None:
        return "correction_runtime_unavailable"
    capabilities = getattr(
        getattr(runtime, "backend_descriptor", None), "capabilities", None
    )
    if capabilities is None:
        return "correction_runtime_capability_unknown"
    if getattr(capabilities, "supports_tool_execution", True) is not False:
        return "correction_runtime_tool_capable"
    return None


def bounded_debug_repair_correction_guard_paths(
    debug_data: Any, stale_issues: list[dict[str, Any]]
) -> list[str]:
    """Declared workspace paths whose state the correction must not change."""

    raw_paths = [issue.get("path") for issue in stale_issues or []]
    ops = (debug_data or {}).get("ops") if isinstance(debug_data, dict) else None
    raw_paths.extend(
        op.get("path")
        for op in (ops if isinstance(ops, list) else [])
        if isinstance(op, dict)
    )
    paths: list[str] = []
    for raw_path in raw_paths:
        relative = _safe_relative_op_path(raw_path)
        if not relative:
            continue
        try:
            canonical = declare(relative).value
        except PathAuthorityError:
            # Not a declarable workspace path: nothing in the workspace is
            # identified by it, and the stale check / Path Authority reject it.
            continue
        if canonical not in paths:
            paths.append(canonical)
    return paths


def bounded_debug_repair_target_identities(
    project_dir: Path, paths: list[str]
) -> dict[str, Any]:
    """Observe each guard path without following symlinks.

    Reuses Path Authority observation (segment ``lstat``, ``O_NOFOLLOW`` reads,
    replaced-mid-read detection).  An observation failure is recorded as an
    ``unobservable`` identity so the caller fails closed.
    """

    identities: dict[str, Any] = {}
    for relative in paths:
        try:
            identities[relative] = observe(Path(project_dir), declare(relative))
        except PathAuthorityError as exc:
            identities[relative] = ("unobservable", getattr(exc, "code", "error"))
    return identities


def bounded_debug_repair_target_guard_failures(
    before: dict[str, Any], after: Optional[dict[str, Any]] = None
) -> list[str]:
    """Guard paths that are unobservable, or whose identity changed."""

    failures = [
        path
        for path, identity in before.items()
        if isinstance(identity, tuple)
        or (after is not None and after.get(path) != identity)
    ]
    if after is not None:
        failures.extend(
            path
            for path, identity in after.items()
            if isinstance(identity, tuple) and path not in failures
        )
    return failures


def _mark_bounded_debug_repair_timeout_if_applicable(
    debug_error: Exception,
    *,
    debug_prompt_mode: str,
    debug_failure_class: Optional[str],
) -> None:
    diagnostics = dict(getattr(debug_error, "runtime_diagnostics", None) or {})
    is_timeout = bool(diagnostics.get("timed_out")) or (
        "timed out" in str(debug_error).lower() or "timeout" in str(debug_error).lower()
    )
    if (
        is_timeout
        and is_bounded_debug_repair_mode(debug_prompt_mode)
        and debug_failure_class == "source_step_validation"
    ):
        diagnostics.update(
            {
                "failure_phase": OrchestrationPhase.DEBUG_REPAIR,
                **debug_prompt_mode_alias_details(debug_prompt_mode),
                "debug_failure_class": debug_failure_class,
                **bounded_debug_repair_timeout_alias_details(True),
                "timed_out": True,
            }
        )
        setattr(debug_error, "runtime_diagnostics", diagnostics)


def _debug_prompt_mode_architecture(debug_prompt_mode: str) -> Optional[str]:
    if is_bounded_debug_repair_mode(debug_prompt_mode):
        return BOUNDED_DEBUG_REPAIR_PROMPT_MODE
    return None


def _bounded_debug_repair_rejection_alias_details(
    *,
    rejection_reason: Optional[str],
    parsed_shape: Any,
    raw_output_excerpt: str,
) -> Dict[str, Any]:
    return {
        "bounded_execution_debug_repair_rejection_reason": rejection_reason,
        "bounded_execution_debug_repair_parsed_shape": parsed_shape,
        "bounded_execution_debug_repair_raw_output_excerpt": raw_output_excerpt,
    }


def debug_repair_evidence_options(
    runtime_service: Any, *, task_execution_id: Any, request_id: str
) -> dict[str, str]:
    """Opt-in DEBUG response capture target; empty when disabled or unavailable."""

    if not settings.DEBUG_REPAIR_PROVIDER_RESPONSE_EVIDENCE_CAPTURE:
        return {}
    try:
        target = debug_repair_response_evidence_target(
            runtime_service,
            task_execution_id=task_execution_id,
            request_id=request_id,
        )
    except Exception:
        target = None
    if target is None:
        return {}
    return {
        "provider_response_evidence_path": target[0],
        "provider_response_evidence_correlation_id": target[1],
    }


def record_debug_repair_evidence(
    evidence_path: Optional[str], section: str, values: Dict[str, Any]
) -> Optional[str]:
    """Best-effort update of a retained DEBUG response; returns capture status."""

    if not evidence_path:
        return None
    try:
        evidence = PlanningRepairResponseEvidence.load(evidence_path)
    except FileNotFoundError:
        return "missing"
    except Exception:
        return "incomplete"
    try:
        evidence.record_debug_repair(section, values)
    except Exception:
        return "incomplete"
    if evidence.persistence_errors:
        return "incomplete"
    status = (evidence.document.get("evidence_persistence") or {}).get("status")
    return str(status or "incomplete")


def debug_repair_provider_response_details(
    *,
    evidence_path: Optional[str],
    invocation_path: str,
    result: Any,
    identity: Dict[str, Any],
) -> dict[str, Any]:
    """Per-invocation DEBUG evidence summary bound by explicit request id."""

    details: dict[str, Any] = {
        "phase": "debugging",
        **identity,
        "invocation_path": invocation_path,
        "response_received": isinstance(result, dict),
        "evidence_path": evidence_path,
        "provider_call_id": None,
        "response_content_retained": False,
    }
    if not evidence_path:
        details["capture_status"] = (
            "not_captured:primary_runtime_path"
            if invocation_path != "role_owned_runtime"
            else "not_captured:target_unavailable"
        )
        return details
    details["capture_status"] = record_debug_repair_evidence(
        evidence_path, "identity", identity
    )
    try:
        document = PlanningRepairResponseEvidence.load(evidence_path).document
        details["provider_call_id"] = document["correlation"]["provider_call_id"]
        details["response_content_retained"] = bool(
            document["representations"]["assistant_content"].get("retained")
        )
    except Exception:
        pass
    return details
