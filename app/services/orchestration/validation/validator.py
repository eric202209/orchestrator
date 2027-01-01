"""Rule-first orchestration validation helpers."""

from __future__ import annotations

import copy
import hashlib
import re
import shlex
import stat
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from ..policy import apply_validation_policy
from ..types import (
    CandidateFinding,
    PlanAccepted,
    PlanOutcome,
    PlanRejected,
    PlanRepairRequired,
    ValidationVerdict,
)

from app.services.agents.agent_backends import ExecutionTopology
from app.services.orchestration.operations.file_ops_contract import (
    ReplaceOperationMode,
    SemanticReplaceIntent,
    SemanticReplaceProjectionError,
    classify_replace_operation,
    normalize_file_op_shape,
    strip_current_directory_prefix,
)
from app.services.orchestration.workflow_profiles import (
    get_implementation_intent_markers,
    get_mutation_build_intent_markers,
)
from .workspace_checks import (
    SOURCE_EXTENSIONS,
    assess_plan_workspace_compatibility as _assess_plan_workspace_compatibility,
    candidate_introduced_lines,
    core_expected_files as _core_expected_files,
    detect_placeholder_content as _detect_placeholder_content,
    detect_placeholder_text,
    find_nested_expected_file_matches as _find_nested_expected_file_matches,
    iter_candidate_files as _iter_candidate_files,
    split_content_issue_severity as _split_content_issue_severity,
)
from .workspace_guard import (
    TaskWorkspaceViolationError,
    normalize_path_reference,
)
from .accepted_path_authority import (
    ACCEPTED_PLAN_STATUSES,
    accepted_plan_identity,
    build_accepted_path_authority,
    operator_deletion_declaration,
    plan_deletion_paths,
    plan_mutation_paths,
)
from .task_scope_authority import TaskScopeAuthority
from .path_authority import (
    GrantClass,
    PathAuthorityError,
    PathDeclarationError,
    publication_scope_violations,
    declare,
    observe,
)
from .candidate_checks import (
    candidate_observed_paths,
    candidate_delta_identity,
    validate_candidate_delta,
)
from .integrity import (
    PROGRAM_SOURCE_SUFFIXES,
    changed_original_tests,
    check_test_preservation,
    classify_verification_command,
    is_product_source_path,
    is_python_test_path,
    pre_existing_python_test_files,
    pre_existing_source_files,
    retired_added_tests,
    scan_test_file_changes,
)
from app.services.orchestration.planning.behavioral_repair_contract import (
    BEHAVIORAL_REPAIR_MISSING_IMPLEMENTATION_CHANGE,
    evaluate_behavioral_repair_contract,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    BootstrapTaskType,
    explicit_test_writing_requirement,
    _has_explicit_new_test_writing_intent,
    requirement_satisfying_test_paths,
    build_task1_bootstrap_contract,
    validate_task1_bootstrap_contract,
)
from app.services.orchestration.planning.planner_contract_registry import (
    planner_contract_source_paths,
    planner_contract_test_paths,
)
from app.services.orchestration.planning.repair_faithfulness import (
    extract_required_file_paths,
)
from app.services.orchestration.planning.source_materialization import (
    SOURCE_STATUS_EXISTING,
    SOURCE_STATUS_NEW,
    current_source_version_identity,
    materialize_planner_source_context,
    materialized_source_file,
)
from app.task_intent import (
    TaskIntentMode,
    normalize_task_intent,
)
from app.services.orchestration.planning.source_operation_verification import (
    FAILURE_STALE_OLD_TEXT,
    SOURCE_EVIDENCE_UNVERIFIED,
    ResolvedSource,
    resolve_version_fenced_source,
    verify_replace_operation,
)
from app.services.orchestration.planning.workspace_identity import (
    PlannerWorkspaceIdentity,
)
from app.services.workspace.workspace_paths import is_hydration_excluded_path
from .rules.contract_placeholders import (
    PLAN_STRUCTURAL_PLACEHOLDER_MARKER_PATTERN,
    PLAN_TODO_FIXME_MARKER_PATTERN,
    _command_write_targets,
    _plan_contains_placeholder_intent,
    _plan_fake_verification_artifact_steps,
    _plan_materialized_file_targets,
    _plan_placeholder_source_write_ops,
    _step_uses_fake_verification_artifact,
    _write_file_content_has_placeholder_implementation,
)
from .rules.contract_python import (
    _expected_source_files_not_materialized,
    _plan_physical_src_python_import_details,
    _plan_python_result_issues,
    _plan_writes_import_time_python_parse_args,
    _plan_writes_physical_src_python_imports,
    _plan_verification_internal_contradiction,
    _python_package_root_contract_violation,
)
from .rules.contract_frontend import (
    _frontend_wrong_stack_materializations,
    _infer_stack_from_plan,
    _plan_contains_stack_conflict,
    _plan_static_site_off_root_mutations,
    _plan_writes_obvious_undefined_js_identifiers,
    _task_allows_multiple_stacks,
)
from .rules.contract_commands import (
    _heredoc_target_is_unsafe,
    _plan_command_budget_diagnostics,
    _plan_contains_background_processes,
    _plan_contains_non_runnable_commands,
    _shadow_rule_warnings,
    _single_file_write_heredoc_targets,
    _uses_brittle_python_inline_command,
    _uses_looped_heredoc,
)
from .rules.contract_verification import (
    _command_source_read_targets,
    _plan_missing_verification_steps,
    _verification_is_weak,
    _verification_plan_creates_new_source_assets,
    _verification_plan_missing_workspace_files,
    _verification_plan_mutates_app_source_assets,
)
from .rules.core_schema import (
    _infer_workflow_phase_for_step,
    _plan_failable_review_probe_steps,
    _plan_has_invalid_step_sequence,
    _plan_missing_required_fields,
    _workflow_phase_order_violations,
    planning_response_json_schema,
    validate_plan_schema,
)
from .rules.core_file_ops import (
    _file_op_alias_issue,
    _nested_file_op_issue,
    _plan_empty_replace_old_text_steps,
    _plan_invalid_file_ops_paths,
    _plan_mutating_steps_for_read_only_stage,
    _plan_replace_ops_missing_targets,
    _read_only_stage_allows_report_write,
    _replace_in_file_has_repairable_old_text_issue,
    _step_is_readonly_inspection,
)
from .rules.core_execution_capability import (
    c2_sandbox_route_admits_step_commands,
    c2_sandbox_route_admits_verification,
    command_requires_mutation,
    describe_unsupported_step_commands,
    plan_steps_with_unsupported_commands,
    plan_steps_with_unsupported_verification,
    plan_steps_without_execution_channel,
    render_planning_execution_capability_contract,
)
from .rules.core_paths import (
    _plan_contains_duplicated_path_roots,
    _plan_contains_unsafe_command_paths,
    _plan_contains_unsafe_paths,
    _plan_creates_nested_project_root,
    _plan_negative_existing_file_checks,
    _plan_nested_project_root_evidence,
    _plan_nested_project_root_names,
    _plan_nested_workspace_aliases,
    _plan_nested_workspace_corrected_fragments,
    _plan_nested_workspace_offending_fragments,
    _plan_nests_task_workspace,
    _resolve_existing_static_site_mentions,
    _source_path_mentions,
    _strip_heredoc_bodies_for_command_scanning,
)


def _apa_mutation_scope(accepted_path_authority: Any) -> tuple[str, ...]:
    """Project only mutation grants from the persisted APA."""

    return tuple(
        sorted(
            str(grant.path)
            for grant in accepted_path_authority.grants
            if grant.grant_class
            in {
                GrantClass.EXISTING_MUTABLE,
                GrantClass.CREATION_AUTHORIZED,
                GrantClass.DELETION_AUTHORIZED,
            }
        )
    )


def _candidate_verification_scope(
    authorized_scope: tuple[str, ...], observed_scope: tuple[str, ...]
) -> tuple[str, ...]:
    """Include observed authorized paths and authorized-but-missing mutations."""

    observed_authorized = set(authorized_scope).intersection(observed_scope)
    missing_expected = set(authorized_scope).difference(observed_scope)
    return tuple(sorted(observed_authorized | missing_expected))


# GR9: structured ops that change file content.  ``mkdir`` alone changes no
# behavior and does not invalidate earlier verification.
_CANDIDATE_MUTATING_FILE_OPS = frozenset(
    {"write_file", "append_file", "replace_in_file", "delete_file"}
)


def _plan_step_mutation_flags(
    plan: Optional[List[Dict[str, Any]]],
    step_changed_files: Any,
) -> List[bool]:
    """Per Plan step (in Plan order): whether the step mutated the workspace.

    A step mutates when its accepted Plan carries a content-changing structured
    op, or when Execution recorded ``files_changed`` for it.  Execution runs
    Plan steps sequentially and runs each step's declared ``verification``
    after that step's ops and runtime commands, so Plan order is the runtime
    order for Plan steps.  Runtime ``files_changed`` is reported/coerced
    evidence, not an observed workspace diff.
    """

    runtime_mutated = {
        entry.get("step_number")
        for entry in (step_changed_files or [])
        if isinstance(entry, dict)
        and entry.get("step_number") is not None
        and entry.get("files_changed")
    }
    flags: List[bool] = []
    for step in plan or []:
        has_mutating_op = any(
            isinstance(op, dict)
            and str(op.get("op") or "") in _CANDIDATE_MUTATING_FILE_OPS
            for op in (step.get("ops") or [])
        )
        step_number = step.get("step_number")
        flags.append(
            has_mutating_op
            or (step_number is not None and step_number in runtime_mutated)
        )
    return flags


def is_orchestration_internal_path(relative_path: str) -> bool:
    """True when a canonical-relative path is an Orchestrator-owned artifact.

    Phase 32J-1R3: change-set capture writes `.agent/change-sets/<id>/…` into
    the canonical root *before* publication preflight runs, so a recursive
    regular-file walk counted internal metadata as product baseline content and
    an empty (or emptied) product baseline passed preflight.  Ownership is
    decided by the same `HYDRATION_EXCLUDED_NAMES` authority that change-set
    capture (`ChangeSetService._path_is_safe_relative`) and canonical baseline
    counting (`count_baseline_files`) already use, so preflight and
    post-promotion validation agree on what a product file is.  This is
    ownership-based, not a hidden-file or ignore rule: `.github/**`,
    `.flake8`, `.env.example` and other legitimate repository dotfiles are not
    orchestration-owned and still count.
    """

    return is_hydration_excluded_path(Path(relative_path))


def _product_baseline_paths(paths: set[str]) -> set[str]:
    return {path for path in paths if not is_orchestration_internal_path(path)}


def _trusted_baseline_inventory(baseline_dir: Path) -> tuple[set[str], set[str]]:
    """Enumerate a pre-existing canonical baseline without resolving targets.

    Phase 33C-1: a baseline entry is *trusted filesystem observation*, not a
    candidate-declared path, so it must not be pushed through the
    filesystem-resolving `normalize_path_reference` primitive.  Doing so made an
    ordinary hydrated toolchain symlink (`venv/bin/python3 ->
    /usr/bin/python3.12`) look like an escaping candidate path and aborted
    publication preflight with `TaskWorkspaceViolationError` before the
    orchestration-internal filter ever ran (Product Attempt 16).

    Ownership is therefore classified *first*, by the same
    `is_orchestration_internal_path` / `HYDRATION_EXCLUDED_NAMES` authority the
    rest of publication already uses, and the entry type is read with `lstat`
    semantics so a symlink is observed as a symlink rather than followed.  No
    allowlist is involved: `venv/`, `node_modules/` and `.agent/` are excluded
    because they are not product content, not because of what they point at.

    Returns `(product_paths, excluded_paths)`; both are canonical relative POSIX
    strings and neither has had any target resolved.
    """

    product_paths: set[str] = set()
    excluded_paths: set[str] = set()
    for path in baseline_dir.rglob("*"):
        relative = path.relative_to(baseline_dir).as_posix()
        excluded = is_orchestration_internal_path(relative)
        try:
            mode = path.lstat().st_mode
        except OSError:
            continue
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            continue
        if excluded:
            excluded_paths.add(relative)
        else:
            product_paths.add(relative)
    return product_paths, excluded_paths


def _declared_candidate_paths(paths: Any) -> set[str]:
    declared: set[str] = set()
    for path in paths or []:
        raw_path = str(path)
        # Ownership/exclusion is distinct from declaration syntax. Internal
        # capture metadata and trusted toolchain paths remain ignorable
        # observations; product declarations use the canonical lexical
        # contract below.
        if is_orchestration_internal_path(raw_path):
            continue
        try:
            declared.add(declare(raw_path).value)
        except PathDeclarationError as exc:
            raise TaskWorkspaceViolationError(
                f"Invalid candidate path declaration ({exc.code}): {raw_path}"
            ) from exc
    return _product_baseline_paths(declared)


MIXED_LANGUAGE_WORKSPACE_ISSUE = (
    "Workspace contains both Python and Node/JS implementation artifacts"
)


def _mixed_language_attribution(
    *,
    canonical_paths: set[str],
    added_paths: set[str],
    modified_paths: set[str],
    projected_paths: set[str],
) -> Dict[str, Any]:
    """Attribute a mixed-stack workspace to the baseline or to the candidate.

    Pre-existing mixed state that the candidate neither introduces nor worsens
    is baseline debt, not a candidate defect.  Deleted paths only ever shrink
    the projected set; they never contribute a candidate stack.
    """

    # Deferred: `phases` imports the execution flow, which imports this module.
    from app.services.orchestration.phases.completion_workspace import (
        _stack_set_for_paths,
    )

    baseline_stacks = _stack_set_for_paths(sorted(canonical_paths))
    candidate_stacks = _stack_set_for_paths(sorted(added_paths | modified_paths))
    projected_stacks = _stack_set_for_paths(sorted(projected_paths))
    baseline_present = len(baseline_stacks) > 1
    projected_present = len(projected_stacks) > 1
    candidate_introduced = projected_present and not baseline_present
    candidate_worsened = projected_present and len(candidate_stacks) > 1
    if not projected_present:
        severity = "resolved"
    elif candidate_introduced or candidate_worsened:
        severity = "repair_required"
    else:
        severity = "warning"
    return {
        "baseline_present": baseline_present,
        "projected_present": projected_present,
        "candidate_introduced": candidate_introduced,
        "candidate_worsened": candidate_worsened,
        "candidate_improved": baseline_present and not projected_present,
        "authority": "baseline_publish_candidate_projection",
        "severity": severity,
        "baseline_stacks": sorted(baseline_stacks),
        "candidate_stacks": sorted(candidate_stacks),
        "projected_stacks": sorted(projected_stacks),
    }


def _expected_file_attribution(
    *,
    expected_files: List[Dict[str, Any]],
    canonical_paths: set[str],
    projected_paths: set[str],
    added_paths: set[str],
    modified_paths: set[str],
    deleted_paths: set[str],
    authority: str,
) -> Dict[str, Any]:
    """Project expected-file obligations without assigning severity to callers."""

    obligations: Dict[str, List[Dict[str, Any]]] = {}
    for expected_file in expected_files:
        path = expected_file.get("path")
        if not path:
            continue
        obligations.setdefault(path, []).append(expected_file)

    paths = []
    for path in sorted(obligations):
        baseline_present = path in canonical_paths
        projected_present = path in projected_paths
        paths.append(
            {
                "path": path,
                "baseline_present": baseline_present,
                "projected_present": projected_present,
                "candidate_added": path in added_paths,
                "candidate_modified": path in modified_paths,
                "candidate_deleted": path in deleted_paths,
                "candidate_introduced": not baseline_present and projected_present,
                "candidate_worsened": baseline_present and not projected_present,
                "candidate_improved": not baseline_present and projected_present,
                "candidate_owned_obligation": baseline_present
                and not projected_present,
                "owners": obligations[path],
            }
        )

    missing_paths = [path for path in paths if not path["projected_present"]]
    worsened_paths = [path for path in missing_paths if path["candidate_worsened"]]
    improved_paths = [path for path in paths if path["candidate_improved"]]
    return {
        "baseline_present": all(path["baseline_present"] for path in paths),
        "projected_present": all(path["projected_present"] for path in paths),
        "candidate_introduced": any(path["candidate_introduced"] for path in paths),
        "candidate_worsened": bool(worsened_paths),
        "candidate_improved": bool(improved_paths),
        "candidate_owned_obligation": bool(worsened_paths),
        "authority": authority,
        "paths": paths,
        "owners": [owner for path in paths for owner in path["owners"]],
        "missing_paths": [path["path"] for path in missing_paths],
    }


def _workspace_file_identity(value: Any) -> str:
    """Workspace-relative identity for a filesystem check; ``""`` when invalid.

    P48-ARCH-04: only a literal ``./`` prefix is removed, so ``.env`` keeps its
    name, and an absolute or parent path identifies no workspace file instead
    of becoming a different one.
    """

    text = strip_current_directory_prefix(str(value or "").strip().replace("\\", "/"))
    if text.startswith("/") or ".." in text.split("/"):
        return ""
    return text


def _plan_target_paths(plan: List[Dict[str, Any]]) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for step in plan or []:
        for value in step.get("expected_files") or []:
            normalized = strip_current_directory_prefix(
                str(value or "").strip().replace("\\", "/")
            )
            if normalized and normalized not in seen:
                seen.add(normalized)
                paths.append(normalized)
        for operation in step.get("ops") or []:
            if not isinstance(operation, dict):
                continue
            normalized = strip_current_directory_prefix(
                str(operation.get("path") or "").strip().replace("\\", "/")
            )
            if normalized and normalized not in seen:
                seen.add(normalized)
                paths.append(normalized)
    return paths


def _explicit_task_scope_paths(*values: Any) -> set[str]:
    scope_paths: set[str] = set()
    # Each field is scanned on its own so a scope clause cannot absorb paths
    # from the next concatenated field (the prompt often repeats the
    # description).
    for value in values:
        for match in re.finditer(
            # Not the word in "keyword-only" or "read-only".
            r"(?<!-)\b(?P<keyword>only|hard\s+scope\s*:)\b(?P<body>.{0,320})",
            str(value or ""),
            flags=re.IGNORECASE | re.DOTALL,
        ):
            body = re.split(
                r"\b(?:may\s+change|may\s+modify|do\s+not)\b",
                match.group("body"),
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0]
            if match.group("keyword").lower() == "only":
                # An "only" clause ends with its sentence; prose such as
                # "ids differ only by case." must not scope later paths.
                body = re.split(r"\.(?=\s|$)", body, maxsplit=1)[0]
            scope_paths.update(extract_required_file_paths(body))
    return {
        strip_current_directory_prefix(path.replace("\\", "/")) for path in scope_paths
    }


def _whole_file_replacement_intent(operation: Mapping[str, Any]) -> bool:
    """Return the typed whole-file intent carried by a complete write op.

    ``write_file`` is the Plan contract's complete-content materialization
    operation. This answers intent only; source grounding and accepted-path
    authority remain separate checks in ``_source_operation_contract_issues``
    and ``build_accepted_path_authority``.
    """

    return str(operation.get("op") or "").strip() == "write_file" and isinstance(
        operation.get("content"), str
    )


_TRUNCATING_REDIRECT_RE = re.compile(r"^\d*>(?![>&|])(?P<target>.*)$")


def _shell_truncating_write_targets(command: Any) -> list[str]:
    """Return targets a bounded shell shape replaces wholesale (``>``, ``tee``).

    Appends (``>>``, ``tee -a``) and in-place edits (``sed -i``) are not
    whole-file replacements and are deliberately excluded.
    """

    rendered = str(command or "")
    try:
        tokens = shlex.split(rendered, posix=True)
    except ValueError:
        tokens = rendered.split()
    targets: list[str] = []
    for index, token in enumerate(tokens):
        match = _TRUNCATING_REDIRECT_RE.match(token)
        if match:
            target = match.group("target")
            if not target and index + 1 < len(tokens):
                target = tokens[index + 1]
            if target:
                targets.append(target)
            continue
        if token != "tee":
            continue
        arguments = []
        for candidate in tokens[index + 1 :]:
            if candidate in {"|", ";", "&&", "||"}:
                break
            arguments.append(candidate)
        if any(option in {"-a", "--append"} for option in arguments):
            continue
        targets.extend(value for value in arguments if not value.startswith("-"))
    return list(dict.fromkeys(targets))


def _existing_file_rewrite_evidence_failure(
    record: Any, resolved: ResolvedSource | None
) -> str | None:
    """Return why Planning evidence cannot authorize a whole-file rewrite.

    PHASE36-MAINT-GR2: replacing an existing file's entire content requires
    that the complete current content was the Planning-visible record for the
    exact path, and that the fenced current file still equals it.  A later
    read, a filename, a grant, or the file's presence is never evidence.
    """

    if record is None or getattr(record, "status", None) != SOURCE_STATUS_EXISTING:
        return "source_not_materialized"
    if not getattr(record, "planning_visible", True):
        return "source_not_visible_to_planning"
    content = getattr(record, "content", None)
    if not isinstance(content, str) or not getattr(record, "content_hash", None):
        return "source_content_not_supplied"
    if (
        getattr(record, "truncated", False)
        or getattr(record, "truncated_before", False)
        or getattr(record, "truncated_after", False)
    ):
        return "source_materialization_truncated"
    content_bytes = content.encode("utf-8")
    full_bytes = getattr(record, "full_source_bytes", None)
    if full_bytes is None or full_bytes != len(content_bytes):
        return "source_materialization_incomplete"
    if hashlib.sha256(content_bytes).hexdigest() != record.content_hash:
        return "source_materialization_hash_mismatch"
    if resolved is None:
        return "source_version_unverified"
    if resolved.failure_code is not None:
        return resolved.failure_code
    if resolved.full_content != content:
        return "source_materialization_differs_from_current_source"
    return None


def _observed_mutation_source_hashes(
    plan: Any, source_materialization: Any
) -> dict[str, str]:
    """Return the whole-file SHA-256 of each existing mutation target.

    P47-CORE-24: observed by the Engine through the canonical path observation,
    and only while the source version its materialization record captured
    still holds on both sides of the read.  A path whose version moved, or
    which cannot be observed, gets no entry, and Path Authority construction
    then fails closed for a record that is not complete.
    """

    workspace = str(getattr(source_materialization, "workspace_identity", "") or "")
    root = Path(workspace)
    if not workspace or not root.is_absolute():
        return {}
    # P50-CORE-20-R1: a deletion grant needs the same whole-file baseline.
    mutation_paths = plan_mutation_paths(plan) | plan_deletion_paths(plan)
    hashes: dict[str, str] = {}
    for item in getattr(source_materialization, "files", ()) or ():
        relative_path = str(getattr(item, "relative_path", "") or "")
        version = getattr(item, "version_identity", None)
        if (
            getattr(item, "status", None) != SOURCE_STATUS_EXISTING
            or relative_path not in mutation_paths
            or not version
        ):
            continue
        try:
            canonical = declare(relative_path)
            target = root / canonical.value
            if current_source_version_identity(target) != version:
                continue
            observation = observe(root, canonical)
        except PathAuthorityError:
            continue
        if (
            observation.symlink_segment
            or observation.content_sha256 is None
            or current_source_version_identity(target) != version
        ):
            continue
        hashes[relative_path] = observation.content_sha256
    return hashes


def _plan_creation_authorized_paths(
    plan: List[Dict[str, Any]],
) -> set[str]:
    paths: set[str] = set()
    target_paths = set(_plan_target_paths(plan))
    for step in plan or []:
        for operation in step.get("ops") or []:
            if not isinstance(operation, dict):
                continue
            if str(operation.get("op") or "").strip() in {
                "write_file",
                "create_file",
                "append_file",
            }:
                path = strip_current_directory_prefix(
                    str(operation.get("path") or "").strip().replace("\\", "/")
                )
                if path:
                    paths.add(path)
        for command in step.get("commands") or []:
            rendered = str(command or "")
            if ">" not in rendered and not re.search(r"\b(?:touch|tee)\b", rendered):
                continue
            paths.update(path for path in target_paths if path in rendered)
            paths.update(
                path
                for path in extract_required_file_paths(rendered)
                if path in target_paths
            )
    return paths


_STRUCTURED_MUTATION_OPS = frozenset(
    {"write_file", "append_file", "replace_in_file", "create_file"}
)


def _shell_mutation_targets(command: Any) -> list[str]:
    """Return targets written by the bounded shell-write shapes."""

    rendered = str(command or "")
    targets = list(_command_write_targets(rendered))
    try:
        tokens = shlex.split(rendered, posix=True)
    except ValueError:
        tokens = rendered.split()

    for index, token in enumerate(tokens):
        if token != "touch" or (
            index > 0 and tokens[index - 1] not in {";", "&&", "||", "|"}
        ):
            continue
        for candidate in tokens[index + 1 :]:
            if not candidate.startswith("-"):
                targets.append(candidate)
    return list(dict.fromkeys(targets))


def _create_only_plan_violations(
    plan: List[Dict[str, Any]],
    project_dir: Path,
    source_materialization: Any = None,
) -> list[Dict[str, Any]]:
    """Find plan operations that mutate baseline-existing project state."""

    baseline_existing_paths = {
        strip_current_directory_prefix(
            str(getattr(item, "relative_path", "")).replace("\\", "/")
        )
        for item in (getattr(source_materialization, "files", ()) or ())
        if getattr(item, "status", None) == SOURCE_STATUS_EXISTING
    }

    def normalize_candidate(raw_path: Any) -> str | None:
        try:
            relative = normalize_path_reference(str(raw_path or ""), project_dir)
        except TaskWorkspaceViolationError:
            return None
        return None if relative == "." else relative

    def is_baseline_existing(relative_path: str) -> bool:
        return relative_path in baseline_existing_paths or (
            (project_dir / relative_path).exists()
            or (project_dir / relative_path).is_symlink()
        )

    def add_protected_violation(
        relative_path: str | None, step_number: Any, operation: str
    ) -> None:
        if not relative_path:
            return
        try:
            declare(relative_path)
        except PathDeclarationError as exc:
            if exc.code == "path_protected_root":
                add_violation(
                    "path_protected_root", relative_path, step_number, operation
                )

    def shell_command_targets(command: str, names: set[str]) -> list[str]:
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError:
            tokens = command.split()
        targets: list[str] = []
        separators = {";", "&&", "||", "|"}
        for index, token in enumerate(tokens):
            previous = tokens[index - 1] if index else None
            if token not in names or (index and previous not in separators):
                continue
            for candidate in tokens[index + 1 :]:
                if candidate in separators:
                    break
                if not candidate.startswith("-"):
                    targets.append(candidate)
        return targets

    violations: list[Dict[str, Any]] = []
    seen: set[tuple[str, str, int, str]] = set()

    def add_violation(
        code: str, path: str | None, step_number: Any, operation: str
    ) -> None:
        key = (code, path or "", int(step_number), operation)
        if key in seen:
            return
        seen.add(key)
        violations.append(
            {
                "failure_code": code,
                "path": path,
                "step_number": int(step_number),
                "operation": operation,
            }
        )

    for step_index, step in enumerate(plan or [], start=1):
        if not isinstance(step, dict):
            continue
        step_number = step.get("step_number", step_index)
        for raw_operation in step.get("ops") or []:
            if not isinstance(raw_operation, dict):
                continue
            operation = normalize_file_op_shape(raw_operation)
            operation_name = str(operation.get("op") or "").strip()
            relative_path = normalize_candidate(operation.get("path"))
            add_protected_violation(
                relative_path, step_number, operation_name or "file_operation"
            )
            if operation_name == "delete_file":
                add_violation(
                    "create_only_task_delete",
                    relative_path,
                    step_number,
                    operation_name,
                )
            elif operation_name == "replace_in_file":
                add_violation(
                    "create_only_task_existing_path_mutation",
                    relative_path,
                    step_number,
                    operation_name,
                )
            elif operation_name in {"write_file", "append_file", "create_file"}:
                if relative_path and is_baseline_existing(relative_path):
                    add_violation(
                        "create_only_task_existing_path_mutation",
                        relative_path,
                        step_number,
                        operation_name,
                    )

        for command in step.get("commands") or []:
            rendered = str(command or "")
            if not rendered.strip():
                continue
            shell_write = bool(
                re.search(
                    r"(?:>>?|\btee\b|\btouch\b|\bsed\s+-i\b|\bperl\s+-i\b|"
                    r"\bwrite_(?:text|bytes)\b|\bopen\s*\([^)]*['\"](?:w|a))",
                    rendered,
                    flags=re.IGNORECASE,
                )
            )
            shell_delete = bool(
                re.search(
                    r"(?:^|[;&|]\s*)(?:rm|unlink|rmdir)\b|"
                    r"\.(?:unlink|remove)\s*\(|shutil\.(?:rmtree|remove)\s*\(",
                    rendered,
                    flags=re.IGNORECASE,
                )
            )
            if shell_write:
                targets = _shell_mutation_targets(rendered)
                targets.extend(
                    shell_command_targets(rendered, {"tee", "touch", "sed", "perl"})
                )
                targets.extend(extract_required_file_paths(rendered))
                for raw_target in dict.fromkeys(targets):
                    relative_path = normalize_candidate(raw_target)
                    add_protected_violation(relative_path, step_number, "shell_write")
                    if relative_path and is_baseline_existing(relative_path):
                        add_violation(
                            "create_only_task_existing_path_shell_write",
                            relative_path,
                            step_number,
                            "shell_write",
                        )
            if shell_delete:
                targets = extract_required_file_paths(rendered)
                targets.extend(
                    shell_command_targets(rendered, {"rm", "unlink", "rmdir"})
                )
                for raw_target in dict.fromkeys(targets):
                    relative_path = normalize_candidate(raw_target)
                    if relative_path:
                        add_protected_violation(
                            relative_path, step_number, "shell_delete"
                        )
                        add_violation(
                            "create_only_task_delete",
                            relative_path,
                            step_number,
                            "shell_delete",
                        )

    return violations


def _plan_incompatible_same_path_mutation_sequences(
    plan: List[Dict[str, Any]], project_dir: Path
) -> list[Dict[str, Any]]:
    """Find absent paths mutated more than once in accepted-plan order.

    A creation grant is intentionally a one-time grant. Existing mutable
    authority is available only when the path was already present at
    admission. Keeping this rule at validation prevents the APA and the
    Task.steps projection from accepting a deterministic create-then-mutate
    dead end.
    """

    events_by_path: Dict[str, list[Dict[str, Any]]] = {}
    for step_index, step in enumerate(plan or [], start=1):
        if not isinstance(step, dict):
            continue
        step_number = step.get("step_number", step_index)
        for operation_index, raw_operation in enumerate(step.get("ops") or [], start=1):
            if not isinstance(raw_operation, dict):
                continue
            operation = normalize_file_op_shape(raw_operation)
            if str(operation.get("op") or "").strip() not in _STRUCTURED_MUTATION_OPS:
                continue
            raw_path = str(operation.get("path") or "").strip()
            if not raw_path:
                continue
            try:
                relative_path = normalize_path_reference(raw_path, project_dir)
            except TaskWorkspaceViolationError:
                continue
            if relative_path == ".":
                continue
            events_by_path.setdefault(relative_path, []).append(
                {
                    "step_number": step_number,
                    "operation_index": operation_index,
                    "operation": str(operation.get("op") or ""),
                    "source": "structured_op",
                }
            )

        for command_index, command in enumerate(step.get("commands") or [], start=1):
            for target in _shell_mutation_targets(command):
                try:
                    relative_path = normalize_path_reference(str(target), project_dir)
                except TaskWorkspaceViolationError:
                    continue
                if relative_path == ".":
                    continue
                events_by_path.setdefault(relative_path, []).append(
                    {
                        "step_number": step_number,
                        "command_index": command_index,
                        "operation": "shell_write",
                        "source": "command",
                    }
                )

    conflicts: list[Dict[str, Any]] = []
    for relative_path, events in sorted(events_by_path.items()):
        target = project_dir / relative_path
        if len(events) < 2 or target.exists() or target.is_symlink():
            continue
        conflicts.append({"path": relative_path, "events": events})
    return conflicts


# Reasons that name only operations listed in ``source_operation_findings``.
OPERATION_SCOPED_REASONS = (
    "stale_replace:",
    "existing_file_rewrite_requires_complete_planning_source:",
)


def _source_operation_contract_issues(
    plan: List[Dict[str, Any]],
    *,
    task_text: str,
    project_dir: Path,
    source_materialization: Any,
) -> Dict[str, Any]:
    details: Dict[str, Any] = {
        "stale_replace_materialization": [],
        "missing_source_materialization": [],
        "existing_file_write_without_authorization": [],
        "existing_file_rewrite_without_full_source": [],
        "new_file_write_without_creation_authorization": [],
        "source_materialization_unavailable": [],
        "source_operation_verdicts": [],
        "accepted_creation_paths": [],
        "accepted_existing_mutation_paths": [],
        "semantic_replace_contract_issues": [],
        "semantic_replace_version_mismatches": [],
        "semantic_replace_mixed_operations": [],
    }
    unavailable = list(getattr(source_materialization, "unavailable_reasons", ()) or ())
    if unavailable:
        details["source_materialization_unavailable"] = unavailable[:20]

    # The in-plan buffer holds the complete current file whenever the captured
    # version identity still holds, so a byte-perfect edit outside the visible
    # span is verifiable without widening the model-visible prompt.
    current_content: dict[str, str] = {}
    resolved_sources: dict[str, ResolvedSource] = {}
    for item in getattr(source_materialization, "files", ()) or ():
        if getattr(item, "status", None) != SOURCE_STATUS_EXISTING:
            continue
        relative = str(getattr(item, "relative_path", ""))
        resolved = resolve_version_fenced_source(
            source_materialization, relative, project_dir
        )
        resolved_sources[relative] = resolved
        if resolved.failure_code is None and resolved.full_content is not None:
            current_content[relative] = resolved.full_content

    for index, step in enumerate(plan or [], start=1):
        for command_index, command in enumerate(step.get("commands") or [], start=1):
            for target in _shell_truncating_write_targets(command):
                try:
                    relative_path = normalize_path_reference(str(target), project_dir)
                except TaskWorkspaceViolationError:
                    continue
                target_path = project_dir / relative_path
                if (
                    relative_path == "."
                    or target_path.suffix.lower() not in SOURCE_EXTENSIONS
                    or target_path.is_symlink()
                    or not target_path.is_file()
                ):
                    continue
                evidence_failure = _existing_file_rewrite_evidence_failure(
                    materialized_source_file(source_materialization, relative_path),
                    resolved_sources.get(relative_path),
                )
                if evidence_failure is not None:
                    details["existing_file_rewrite_without_full_source"].append(
                        {
                            "label": f"step {index} command {command_index} ({relative_path})",
                            "path": relative_path,
                            "operation": "shell_overwrite",
                            "reason": evidence_failure,
                        }
                    )
                    # No operation identity: a command is not repairable as one.
                    details["source_operation_verdicts"].append(
                        {
                            "path": relative_path,
                            "step_index": index,
                            "failure_code": evidence_failure,
                            "visibility": SOURCE_EVIDENCE_UNVERIFIED,
                            "recorded_version_identity": None,
                        }
                    )
        for operation_index, operation in enumerate(step.get("ops") or [], start=1):
            if not isinstance(operation, dict):
                continue
            operation = normalize_file_op_shape(operation)
            op_name = str(operation.get("op") or "").strip()
            if op_name not in {"write_file", "append_file", "replace_in_file"}:
                continue
            relative_path = strip_current_directory_prefix(
                str(operation.get("path") or "").strip().replace("\\", "/")
            )
            if not relative_path:
                continue
            record = materialized_source_file(source_materialization, relative_path)
            label = f"step {index} op {operation_index} ({relative_path})"
            if op_name == "write_file":
                if record is None:
                    content = operation.get("content")
                    expected_in_step = relative_path in {
                        strip_current_directory_prefix(
                            str(value or "").strip().replace("\\", "/")
                        )
                        for value in step.get("expected_files") or []
                    }
                    if (
                        expected_in_step
                        and isinstance(content, str)
                        and not (project_dir / relative_path).exists()
                    ):
                        current_content[relative_path] = content
                        details["accepted_creation_paths"].append(relative_path)
                        continue
                    details["new_file_write_without_creation_authorization"].append(
                        label
                    )
                    continue
                if record.status == SOURCE_STATUS_EXISTING:
                    if not _whole_file_replacement_intent(operation):
                        details["existing_file_write_without_authorization"].append(
                            label
                        )
                        continue
                    # Hash-less evidence is owned by accepted-path authority,
                    # which fails closed (existing_mutation_source_evidence_missing).
                    evidence_failure = (
                        _existing_file_rewrite_evidence_failure(
                            record, resolved_sources.get(relative_path)
                        )
                        if record.content_hash
                        else None
                    )
                    if evidence_failure is not None:
                        details["existing_file_rewrite_without_full_source"].append(
                            {
                                "label": label,
                                "path": relative_path,
                                "operation": op_name,
                                "reason": evidence_failure,
                            }
                        )
                        details["source_operation_verdicts"].append(
                            {
                                "path": relative_path,
                                "step_index": index,
                                "operation_index": operation_index,
                                "failure_code": evidence_failure,
                                "visibility": SOURCE_EVIDENCE_UNVERIFIED,
                                "recorded_version_identity": record.version_identity,
                            }
                        )
                        continue
                elif record.status != SOURCE_STATUS_NEW:
                    details["new_file_write_without_creation_authorization"].append(
                        label
                    )
                    continue
                content = operation.get("content")
                if isinstance(content, str):
                    current_content[relative_path] = content
                continue

            if op_name == "append_file":
                content = operation.get("content")
                if relative_path not in current_content:
                    if record is None or record.status not in {
                        SOURCE_STATUS_EXISTING,
                        SOURCE_STATUS_NEW,
                    }:
                        details["missing_source_materialization"].append(label)
                        continue
                    if record.status == SOURCE_STATUS_NEW:
                        current_content[relative_path] = ""
                if isinstance(content, str):
                    current_content[relative_path] = (
                        current_content.get(relative_path, "") + content
                    )
                continue

            replace_mode = classify_replace_operation(operation)
            if replace_mode is ReplaceOperationMode.INVALID_MIXED_REPLACE:
                details["semantic_replace_mixed_operations"].append(label)
                continue
            if replace_mode is ReplaceOperationMode.SEMANTIC_REPLACE:
                if record is None or record.status != SOURCE_STATUS_EXISTING:
                    details["semantic_replace_contract_issues"].append(
                        f"{label}: semantic replace requires existing source materialization"
                    )
                    continue
                try:
                    intent = SemanticReplaceIntent.from_operation(operation)
                    operation_path = declare(relative_path)
                except (SemanticReplaceProjectionError, PathAuthorityError) as exc:
                    details["semantic_replace_contract_issues"].append(
                        f"{label}: {getattr(exc, 'code', 'selector_invalid')}"
                    )
                    continue
                if intent.selector.canonical_path != operation_path:
                    details["semantic_replace_contract_issues"].append(
                        f"{label}: selector_path_mismatch"
                    )
                    continue
                if intent.selector.expected_source_version != record.version_identity:
                    details["semantic_replace_version_mismatches"].append(
                        {
                            "label": label,
                            "expected_source_version": intent.selector.expected_source_version,
                            "accepted_source_version": record.version_identity,
                        }
                    )
                continue

            old_text = operation.get("old")
            if old_text is None:
                old_text = operation.get("old_text")
            if not isinstance(old_text, str) or not old_text:
                continue
            content = current_content.get(relative_path)
            verdict = verify_replace_operation(
                resolved_sources.get(relative_path),
                old_text,
                relative_path=relative_path,
                simulated_content=content,
                step_index=index,
                operation_index=operation_index,
            )
            if len(details["source_operation_verdicts"]) < 20:
                details["source_operation_verdicts"].append(verdict.to_dict())
            if verdict.failure_code == FAILURE_STALE_OLD_TEXT:
                details["stale_replace_materialization"].append(label)
            elif verdict.failure_code is not None:
                details["missing_source_materialization"].append(label)
            elif content is not None:
                new_text = operation.get("new")
                if isinstance(new_text, str):
                    current_content[relative_path] = content.replace(
                        old_text, new_text, 1
                    )
    return details


MAX_PLANNING_COMMAND_CHARS = 900
# PHASE36-MAINT-OAD (OBS-1): restoration requests are mutation intent just like
# "fix"/"repair", so a trailing "verify it" must not turn them read-only.  Only
# clause-initial imperatives count, so noun or adjective uses ("Verify the
# restore script", "Make sure ... again") keep their current profile.
_RESTORATIVE_MUTATION_INTENT_RE = re.compile(
    r"(?:^|[.!?;:]\s+|\n\s*)"
    r"(?:(?:restore|re-?enable|reinstate|prevent)\b"
    r"|make\s+(?!sure\b|certain\b)[^.!?;:\n]*\bagain\b)"
)
# A Task that names pytest or asks to run tests or checks wants that evidence.
_REQUESTED_CHECK_RE = re.compile(
    r"\b(?:pytest|unittest)\b|(?<!not )(?<!n't )"
    r"\b(?:re-?run|run|execute|verify|confirm)\b[^.\n]*"
    r"\b(?:tests?|suite|checks?|verification)\b",
    re.IGNORECASE,
)
READ_ONLY_WORKFLOW_STAGES = {
    "diagnose",
    "plan",
    "review",
    "validate",
    "validation",
    "complete",
}


def _observed_baseline_transition(
    *,
    admission: Any,
    focused_result: Any,
    project_dir: Path,
    task_execution_id: Any,
    plan: Any,
    observed_scope: tuple[str, ...],
    candidate_identity: Any,
) -> dict[str, Any] | None:
    """Compare one already executed candidate check with its admitted baseline.

    This records an observation, not Task acceptance. Missing or incomplete
    observations produce no transition and never become a negative result.
    """
    from app.services.orchestration.diagnostics.debug_feedback import (
        observed_pytest_case_count,
        pytest_totals,
        observed_pytest_failures,
    )
    from app.services.orchestration.execution.sandbox_gateway import (
        sandbox_pytest_arguments,
    )

    if not isinstance(admission, Mapping) or not isinstance(focused_result, Mapping):
        return None
    if (
        admission.get("status") != "checked"
        or not admission.get("snapshot_sha256")
        or not task_execution_id
        or admission.get("task_execution_id") != task_execution_id
        or admission.get("accepted_plan_identity") != accepted_plan_identity(plan)
        or not candidate_identity
        or focused_result.get("returncode") != 0
    ):
        return None
    command = str(focused_result.get("command") or "")
    args = sandbox_pytest_arguments(command, project_dir)
    output = str(focused_result.get("output") or "")
    totals = pytest_totals(output) or {}
    if not args or not totals.get("passed"):
        return None
    if totals.keys() & {"skipped", "deselected", "xfailed", "xpassed"}:
        return None
    candidate_observation = observed_pytest_failures(output)
    if candidate_observation.get("failure_count") != 0:
        return None
    candidate_case_count = observed_pytest_case_count(output)
    for entry in admission.get("commands") or []:
        if not isinstance(entry, Mapping) or entry.get("outcome") != "tests_failed":
            continue
        before_args = sandbox_pytest_arguments(
            str(entry.get("command") or ""), project_dir
        )
        failures = entry.get("failures")

        # Quiet/verbose flags change reporting, not the selected tests.
        def equivalent(values: Any) -> list[str]:
            return [
                value
                for value in (values or [])
                if value not in {"-q", "-v", "--quiet", "--verbose"}
            ]

        if (
            equivalent(before_args) != equivalent(args)
            or entry.get("exit_code") != 1
            or entry.get("failure_count") != len(failures or [])
            or not isinstance(entry.get("pytest_case_count"), int)
            or entry.get("pytest_case_count") != candidate_case_count
            or not failures
            or entry.get("environment_probe")
        ):
            continue
        if any(
            not isinstance(row, Mapping)
            or not row.get("file")
            or row.get("error") not in {"AssertionError", "assert"}
            or str(row["file"]).removeprefix("./") in observed_scope
            for row in failures
        ):
            continue
        return {
            "status": "baseline_failure_resolved",
            "baseline_snapshot_sha256": admission["snapshot_sha256"],
            "candidate_identity": candidate_identity,
            "task_execution_id": task_execution_id,
            "accepted_plan_identity": admission["accepted_plan_identity"],
            "command": entry["command"],
            "failures": failures,
        }
    return None


def _generated_test_limitation(observation: Any) -> str | None:
    if not isinstance(observation, dict):
        return None
    if observation["status"] == "fails_on_baseline":
        return (
            "a generated test fails on the original code and passes on the "
            "candidate, which does not establish full Task acceptance"
        )
    if observation["status"] == "passes_on_baseline":
        return (
            "the generated tests also pass on the original code, so they do not "
            "show that the requested behavior changed"
        )
    return (
        "whether the generated tests detect the original defect could not be "
        f"established ({observation.get('cause')})"
    )


def _original_versions_limitation(observed: Any) -> str:
    """What the original version of edited tests shows, for the reviewer."""

    if not isinstance(observed, dict) or observed.get("status") == "not_established":
        return (
            "whether their original version passes on the changed code is not "
            "established"
        )
    if observed["status"] == "pass":
        return "their original version still passes on the changed code"
    return (
        f"{observed['count']} original test(s) fail on the changed code in their "
        "original version. Either the Task asks for the new behavior or the change "
        f"is wrong: {', '.join(observed['tests'][:5])}"
    )


def _older_failures_together(
    known: Optional[Dict[str, Any]], later: Dict[str, Any], resolved: set[str]
) -> Dict[str, Any]:
    """Two comparisons of one attempt; a narrower one does not hide the wider."""

    if not known:
        return later
    tests = [test for test in known["tests"] if test not in resolved]
    tests = list(dict.fromkeys([*tests, *later["tests"]]))
    together: Dict[str, Any] = {
        # Only the first tests of a record are named; its count is complete.
        "count": max(known["count"] - len(resolved), later["count"], len(tests)),
        "tests": tests[:20],
    }
    for name in ("missing", "may_be_affected"):
        found = [*(known.get(name) or ()), *(later.get(name) or ())]
        found = [item for item in dict.fromkeys(found) if item not in resolved]
        if found:
            together[name] = found
    return together


def _earlier_failures_limitation(observed: Any) -> str | None:
    """Failures of the change this one continues that a pass did not settle."""

    if not isinstance(observed, dict):
        return None
    attempts = {
        test: item["task_execution_id"]
        for item in reversed(observed["attempts"])
        for test in item["tests"]
    }
    found = [
        f"{len(tests)} test(s) that failed in an earlier attempt {what}: "
        + ", ".join(f"{test} (attempt {attempts[test]})" for test in tests[:5])
        for name, what in (
            ("still_fail", "still fail"),
            ("not_known", "gave no result on this change"),
        )
        if (tests := observed[name])
    ]
    unnamed = observed.get("unnamed")
    if unnamed and not unnamed["run_again"]:
        found.append(
            "an earlier attempt had more failures than its record names, or a run "
            "without a complete result, and these tests have no complete result on "
            f"this change: {', '.join(unnamed['files'][:5])}"
        )
    return "; ".join(found) or None


def _task_behavior_verification_continuity(
    *,
    requirement_present: bool,
    candidate_source_mutation: bool,
    applicable_command_quality: str,
    observed_scope: tuple[str, ...],
    pre_existing_tests: list[str],
    baseline_transition: dict[str, Any] | None,
    candidate_checks: Any = None,
    task_acceptance: Optional[Dict[str, Any]] = None,
    step_verification_results: Any = None,
    environment_blocked: Any = None,
    project_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Classify task-specific evidence without making a semantic oracle.

    A generated test's baseline result only explains the limitation. It never
    changes the status, so it cannot release a review hold.

    The original Task description is the requirement-presence fence.  A
    passed pre-existing test suite is useful execution evidence, but it does
    not become task-specific acceptance merely because a test file exists.
    Candidate-declared tests and behavioral commands remain attributable to
    the model; only explicit task acceptance or a recorded baseline transition
    is classified as task-specific evidence here.
    """

    base = {
        "schema": "task_behavior_verification/v1",
        "requirement_present": bool(requirement_present),
        "candidate_source_mutation": bool(candidate_source_mutation),
        "task_specific": False,
        "model_declared": False,
        "status": "not_applicable",
        "evidence_source": None,
        "verification_command_quality": applicable_command_quality,
        "executed_commands": [],
        "changed_test_paths": [
            path
            for path in observed_scope
            if is_python_test_path(path, *([project_dir] if project_dir else []))
        ],
        "existing_test_paths": list(pre_existing_tests[:20]),
        "limitation": None,
    }
    generated_test_baseline = getattr(candidate_checks, "generated_test_baseline", None)
    if generated_test_baseline:
        base["generated_test_baseline"] = generated_test_baseline
    untested_changes = getattr(candidate_checks, "untested_changes", None)
    if untested_changes:
        base["untested_changes"] = untested_changes
    original_versions = getattr(candidate_checks, "original_test_versions", None)
    if original_versions:
        base["original_test_versions"] = original_versions
    checks_not_executed = [
        finding.source
        for finding in getattr(candidate_checks, "findings", ()) or ()
        if finding.evidence.get("execution_status") == "not_executed"
    ]
    if checks_not_executed:
        base["checks_not_executed"] = checks_not_executed
    for finding in getattr(candidate_checks, "findings", ()) or ():
        if finding.evidence.get("changed_test_support"):
            base["changed_test_support"] = finding.evidence["changed_test_support"]
    earlier_failures = dict(getattr(candidate_checks, "earlier_failures", None) or {})
    earlier_comparison = earlier_failures.pop("baseline_comparison", None)
    earlier_summary = earlier_failures.pop("summary", None)
    earlier_failures.pop("left_to_review", None)
    if earlier_failures:
        base["earlier_failures"] = earlier_failures
    # What a Step's check left open stays open when a later check passes.
    from app.services.orchestration.execution.baseline_comparison import (
        comparison_evidence,
    )

    comparisons = [
        result.get("baseline_comparison")
        for result in (step_verification_results or [])
        if isinstance(result, dict)
    ] + [
        finding.evidence.get("baseline_comparison")
        for finding in getattr(candidate_checks, "findings", ()) or ()
    ]
    comparisons.append(earlier_comparison)
    unsteady: dict[str, None] = {}
    own_failures: list[str] = []
    own_report = ""
    repair_not_applied = ""
    new_failures: dict[str, None] = {}
    no_longer_run: dict[str, None] = {}
    # How many there are at least: records of one attempt may overlap.
    counted: dict[str, int] = {}
    failing_files: set[str] = set()
    for comparison in filter(None, comparisons):
        repair_not_applied = comparison.get("repair_not_applied") or repair_not_applied
        evidence = comparison_evidence(comparison)
        # A record from before this field has none. The last run applies.
        own_failures = evidence.get("own_failing_tests") or own_failures
        own_report = evidence.get("own_failure_report") or own_report
        new_failures.update(dict.fromkeys(evidence.get("new_failures") or ()))
        no_longer_run.update(dict.fromkeys(evidence.get("tests_no_longer_run") or ()))
        for name in ("new_failures", "own_failing_tests", "tests_no_longer_run"):
            if evidence.get(name):
                count = len(evidence[name]) + evidence.get("not_named", {}).get(name, 0)
                known = 0 if name == "own_failing_tests" else counted.get(name, 0)
                counted[name] = max(known, count)
        failing_files.update(evidence.get("failing_files") or ())
        if "incomplete_run" in evidence:
            base["incomplete_run"] = evidence["incomplete_run"]
        if "tests_without_module" in evidence:
            base["tests_without_module"] = evidence["tests_without_module"]
        unsteady.update(
            (f"{path}::{name}", None) for path, name, _error in comparison["unsteady"]
        )
        if "failures_before_task" in evidence:
            base["failures_before_task"] = _older_failures_together(
                base.get("failures_before_task"),
                evidence["failures_before_task"],
                {
                    f"{path}::{name}" if name else path
                    for path, name, _error in comparison.get("resolved") or ()
                },
            )
    if new_failures:
        base["new_failures"] = list(new_failures)
    if no_longer_run:
        base["tests_no_longer_run"] = list(no_longer_run)
    if unsteady:
        base["unsteady_tests"] = list(unsteady)
    if own_failures:
        base["own_failing_tests"] = own_failures
        base["own_failure_report"] = "\n\n".join(
            filter(None, (repair_not_applied, own_report))
        )
    not_named = {
        name: count - len(base[name])
        for name, count in counted.items()
        if count > len(base[name])
    }
    if not_named:
        base["not_named"] = not_named
    if failing_files:
        base["failing_files"] = sorted(failing_files)
    # P50-CORE-13: product-source mutation, not the wording-derived profile,
    # decides applicability. The verification profile has no source mutation.
    if not requirement_present or not candidate_source_mutation:
        return base

    if isinstance(environment_blocked, dict) and environment_blocked:
        return {
            **base,
            "status": "environment_blocked",
            "evidence_source": "contained_verification",
            "limitation": "required verification was blocked by the execution environment",
        }

    candidate_findings = list(getattr(candidate_checks, "findings", ()) or ())
    step_results = [
        result
        for result in (step_verification_results or [])
        if isinstance(result, dict)
    ]
    base["step_verification_results"] = [
        {
            "step_number": result.get("step_number"),
            "status": str(result.get("status") or ""),
            "verification_output": str(result.get("verification_output") or "")[:800],
            "error_message": str(result.get("error_message") or "")[:500],
        }
        for result in step_results[:20]
    ]
    failed_steps = [
        result for result in step_results if str(result.get("status") or "") == "failed"
    ]
    if failed_steps:
        reason = str(failed_steps[-1].get("error_message") or "")
        return {
            **base,
            "status": "verification_failed",
            "evidence_source": "step_execution",
            "limitation": "the declared verification command failed"
            + (f". {reason}" if reason else ""),
        }
    if (
        earlier_comparison
        and comparison_evidence(earlier_comparison).get("new_failures")
        and not any(finding.severity == "error" for finding in candidate_findings)
    ):
        return {
            **base,
            "status": "verification_failed",
            "evidence_source": "earlier_failures",
            "limitation": f"tests that failed in an earlier attempt were run again. "
            f"{earlier_summary}",
        }
    infrastructure_failure = any(
        finding.severity == "error" and finding.category == "infrastructure"
        for finding in candidate_findings
    )
    verification_failure = any(
        finding.severity == "error" and finding.category in {"test", "task_contract"}
        for finding in candidate_findings
    )
    executed_commands = list(getattr(candidate_checks, "commands_run", ()) or ())
    base["executed_commands"] = executed_commands[:10]
    if infrastructure_failure:
        return {
            **base,
            "status": "environment_blocked",
            "evidence_source": "candidate_checks",
            "limitation": "candidate verification could not complete",
        }
    if verification_failure:
        return {
            **base,
            "status": "verification_failed",
            "evidence_source": "candidate_checks",
            "limitation": "task-specific verification did not pass",
        }

    acceptance_results = list((task_acceptance or {}).get("results") or [])
    if acceptance_results:
        acceptance_outcomes = {
            str(result.get("outcome") or "") for result in acceptance_results
        }
        if (
            "infrastructure_failure" in acceptance_outcomes
            or "not_run" in acceptance_outcomes
        ):
            return {
                **base,
                "status": "environment_blocked",
                "evidence_source": "task_acceptance",
                "limitation": "explicit task acceptance was not executable",
            }
        if "failed" in acceptance_outcomes:
            return {
                **base,
                "status": "verification_failed",
                "evidence_source": "task_acceptance",
                "limitation": "explicit task acceptance failed",
            }
        if (
            acceptance_outcomes == {"passed"}
            and not (task_acceptance or {}).get("refused")
            and len(acceptance_results)
            == len((task_acceptance or {}).get("admitted") or [])
            and all(
                result.get("executed") is True and result.get("returncode") == 0
                for result in acceptance_results
            )
        ):
            return {
                **base,
                "status": "explicit_acceptance_passed",
                "evidence_source": "task_acceptance",
                "task_specific": True,
            }

    if own_failures:
        return {
            **base,
            "status": "generated_tests_failing",
            "evidence_source": "candidate_changed_test_and_plan_verification",
            "model_declared": True,
            "limitation": (
                "tests this attempt added still fail; the tests or the change "
                "may be wrong"
            ),
        }

    if baseline_transition:
        return {
            **base,
            "status": "baseline_failure_resolved",
            "evidence_source": "baseline_verification_admission",
            "baseline_transition": baseline_transition,
            "limitation": "observed test improvement does not establish full Task acceptance",
        }

    if (
        applicable_command_quality in {"behavioral", "regression_test"}
        and not step_results
        and not candidate_checks
    ):
        return {
            **base,
            "status": "task_specific_evidence_unavailable",
            "evidence_source": "verification_continuity",
            "limitation": "the declared verification outcome was not retained through Completion",
        }

    changed_test_paths = base["changed_test_paths"]
    if applicable_command_quality == "behavioral":
        return {
            **base,
            "status": "model_declared_behavioral_check_passed",
            "evidence_source": "plan_verification",
            "model_declared": True,
        }
    if applicable_command_quality == "regression_test" and changed_test_paths:
        return {
            **base,
            "status": "model_declared_regression_test_passed",
            "evidence_source": "candidate_changed_test_and_plan_verification",
            "model_declared": True,
            "limitation": _generated_test_limitation(generated_test_baseline),
        }
    if applicable_command_quality == "regression_test" and pre_existing_tests:
        return {
            **base,
            "status": "existing_tests_only",
            "evidence_source": "pre_existing_tests",
            "limitation": "passing existing tests does not establish task-specific behavior",
        }
    return {
        **base,
        "status": "task_specific_evidence_unavailable",
        "evidence_source": "plan_verification",
        "limitation": "no task-specific behavioral evidence was retained",
    }


def _plan_runs_project_tests(
    plan: List[Dict[str, Any]], project_dir: Optional[Path]
) -> bool:
    """Whether a step runs pytest through the contained route."""

    from app.services.orchestration.execution.sandbox_gateway import (
        sandbox_c2_mode_enabled,
        sandbox_pytest_arguments,
    )

    if project_dir is None or not sandbox_c2_mode_enabled():
        return False
    return any(
        sandbox_pytest_arguments(str(command), Path(project_dir)) is not None
        for step in plan
        if isinstance(step, dict)
        for command in [*(step.get("commands") or []), step.get("verification")]
        if command
    )


def _has_implementation_source(project_dir: Path, existing_files: set[str]) -> bool:
    """Whether the project already contains code beyond package markers."""

    from app.services.orchestration.planning.orientation_import_facts import (
        is_test_path,
    )

    return any(
        Path(path).suffix in PROGRAM_SOURCE_SUFFIXES
        and not is_test_path(path)
        and Path(path).name not in {"conftest.py", "setup.py"}
        and (
            Path(path).name != "__init__.py"
            or re.search(
                r"^\s*(?:def|class) ",
                (project_dir / path).read_text(encoding="utf-8", errors="replace"),
                re.MULTILINE,
            )
        )
        and not set(Path(path).parts)
        & {".venv", "venv", "node_modules", ".git", "site-packages"}
        for path in existing_files
    )


class ValidatorService:
    """Deterministic plan and completion validation."""

    _planning_response_json_schema = staticmethod(planning_response_json_schema)
    # P44-CORE-01: the active-route predicates Debug Repair admission reuses.
    _route_admits_verification = staticmethod(c2_sandbox_route_admits_verification)
    _route_admits_step_commands = staticmethod(c2_sandbox_route_admits_step_commands)
    _render_planning_execution_capability_contract = staticmethod(
        render_planning_execution_capability_contract
    )

    _iter_candidate_files = staticmethod(_iter_candidate_files)
    _command_requires_mutation = staticmethod(command_requires_mutation)
    _plan_steps_with_unsupported_commands = staticmethod(
        plan_steps_with_unsupported_commands
    )
    _find_nested_expected_file_matches = staticmethod(
        _find_nested_expected_file_matches
    )
    _detect_placeholder_content = staticmethod(_detect_placeholder_content)
    _split_content_issue_severity = staticmethod(_split_content_issue_severity)
    _core_expected_files = staticmethod(_core_expected_files)
    assess_plan_workspace_compatibility = staticmethod(
        _assess_plan_workspace_compatibility
    )

    # core_invariant rule delegates (app/services/orchestration/validation/rules/).
    validate_plan_schema = staticmethod(validate_plan_schema)
    _plan_missing_required_fields = staticmethod(_plan_missing_required_fields)
    _plan_has_invalid_step_sequence = staticmethod(_plan_has_invalid_step_sequence)
    _plan_failable_review_probe_steps = staticmethod(_plan_failable_review_probe_steps)
    _infer_workflow_phase_for_step = staticmethod(_infer_workflow_phase_for_step)
    _workflow_phase_order_violations = staticmethod(_workflow_phase_order_violations)
    _file_op_alias_issue = staticmethod(_file_op_alias_issue)
    _nested_file_op_issue = staticmethod(_nested_file_op_issue)
    _plan_invalid_file_ops_paths = staticmethod(_plan_invalid_file_ops_paths)
    _plan_replace_ops_missing_targets = staticmethod(_plan_replace_ops_missing_targets)
    _plan_incompatible_same_path_mutation_sequences = staticmethod(
        _plan_incompatible_same_path_mutation_sequences
    )
    _create_only_plan_violations = staticmethod(_create_only_plan_violations)
    _replace_in_file_has_repairable_old_text_issue = staticmethod(
        _replace_in_file_has_repairable_old_text_issue
    )
    _plan_empty_replace_old_text_steps = staticmethod(
        _plan_empty_replace_old_text_steps
    )
    _step_is_readonly_inspection = staticmethod(_step_is_readonly_inspection)
    _plan_mutating_steps_for_read_only_stage = staticmethod(
        _plan_mutating_steps_for_read_only_stage
    )
    _read_only_stage_allows_report_write = staticmethod(
        _read_only_stage_allows_report_write
    )
    _plan_contains_unsafe_paths = staticmethod(_plan_contains_unsafe_paths)
    _plan_contains_unsafe_command_paths = staticmethod(
        _plan_contains_unsafe_command_paths
    )
    _strip_heredoc_bodies_for_command_scanning = staticmethod(
        _strip_heredoc_bodies_for_command_scanning
    )
    _plan_nests_task_workspace = staticmethod(_plan_nests_task_workspace)
    _plan_nested_workspace_offending_fragments = staticmethod(
        _plan_nested_workspace_offending_fragments
    )
    _plan_nested_workspace_aliases = staticmethod(_plan_nested_workspace_aliases)
    _plan_nested_workspace_corrected_fragments = staticmethod(
        _plan_nested_workspace_corrected_fragments
    )
    _plan_creates_nested_project_root = staticmethod(_plan_creates_nested_project_root)
    _plan_nested_project_root_names = staticmethod(_plan_nested_project_root_names)
    _source_path_mentions = staticmethod(_source_path_mentions)
    _resolve_existing_static_site_mentions = staticmethod(
        _resolve_existing_static_site_mentions
    )
    _plan_contains_duplicated_path_roots = staticmethod(
        _plan_contains_duplicated_path_roots
    )
    _plan_negative_existing_file_checks = staticmethod(
        _plan_negative_existing_file_checks
    )

    # workload_contract rule delegates (app/services/orchestration/validation/rules/).
    _plan_contains_placeholder_intent = staticmethod(_plan_contains_placeholder_intent)
    _plan_fake_verification_artifact_steps = staticmethod(
        _plan_fake_verification_artifact_steps
    )
    _plan_materialized_file_targets = staticmethod(_plan_materialized_file_targets)
    _plan_placeholder_source_write_ops = staticmethod(
        _plan_placeholder_source_write_ops
    )
    _step_uses_fake_verification_artifact = staticmethod(
        _step_uses_fake_verification_artifact
    )
    _write_file_content_has_placeholder_implementation = staticmethod(
        _write_file_content_has_placeholder_implementation
    )
    _expected_source_files_not_materialized = staticmethod(
        _expected_source_files_not_materialized
    )
    _plan_physical_src_python_import_details = staticmethod(
        _plan_physical_src_python_import_details
    )
    _plan_python_result_issues = staticmethod(_plan_python_result_issues)
    _plan_writes_import_time_python_parse_args = staticmethod(
        _plan_writes_import_time_python_parse_args
    )
    _plan_writes_physical_src_python_imports = staticmethod(
        _plan_writes_physical_src_python_imports
    )
    _python_package_root_contract_violation = staticmethod(
        _python_package_root_contract_violation
    )
    _plan_verification_internal_contradiction = staticmethod(
        _plan_verification_internal_contradiction
    )
    _frontend_wrong_stack_materializations = staticmethod(
        _frontend_wrong_stack_materializations
    )
    _infer_stack_from_plan = staticmethod(_infer_stack_from_plan)
    _plan_contains_stack_conflict = staticmethod(_plan_contains_stack_conflict)
    _plan_static_site_off_root_mutations = staticmethod(
        _plan_static_site_off_root_mutations
    )
    _plan_writes_obvious_undefined_js_identifiers = staticmethod(
        _plan_writes_obvious_undefined_js_identifiers
    )
    _task_allows_multiple_stacks = staticmethod(_task_allows_multiple_stacks)
    _plan_command_budget_diagnostics = staticmethod(_plan_command_budget_diagnostics)
    _shadow_rule_warnings = staticmethod(_shadow_rule_warnings)
    _plan_contains_background_processes = staticmethod(
        _plan_contains_background_processes
    )
    _plan_contains_non_runnable_commands = staticmethod(
        _plan_contains_non_runnable_commands
    )
    _single_file_write_heredoc_targets = staticmethod(
        _single_file_write_heredoc_targets
    )
    _heredoc_target_is_unsafe = staticmethod(_heredoc_target_is_unsafe)
    _uses_looped_heredoc = staticmethod(_uses_looped_heredoc)
    _uses_brittle_python_inline_command = staticmethod(
        _uses_brittle_python_inline_command
    )
    _verification_is_weak = staticmethod(_verification_is_weak)
    _plan_missing_verification_steps = staticmethod(_plan_missing_verification_steps)
    _verification_plan_missing_workspace_files = staticmethod(
        _verification_plan_missing_workspace_files
    )
    _verification_plan_creates_new_source_assets = staticmethod(
        _verification_plan_creates_new_source_assets
    )
    _verification_plan_mutates_app_source_assets = staticmethod(
        _verification_plan_mutates_app_source_assets
    )
    _command_source_read_targets = staticmethod(_command_source_read_targets)

    @staticmethod
    def _ordered_reasons(
        *,
        warnings: List[str],
        repairable: List[str],
        rejected: List[str],
    ) -> List[str]:
        """Return reasons in severity-first order for stable operator feedback."""

        return rejected + repairable + warnings

    @staticmethod
    def _snake_case_rule_id(value: Any) -> str:
        text = str(value or "").strip().lower()
        text = re.sub(r"[^a-z0-9]+", "_", text)
        return text.strip("_")

    @classmethod
    def _validator_rule_ids_from_details(
        cls,
        *,
        stage: str,
        details: Dict[str, Any],
    ) -> List[str]:
        """Return stable source-level validator rule IDs from detector metadata."""

        ids: List[str] = []

        def add(rule_id: Any) -> None:
            normalized = cls._snake_case_rule_id(rule_id)
            if normalized and normalized not in ids:
                ids.append(normalized)

        for code in details.get("semantic_violation_codes") or []:
            add(code)

        validation_evidence = details.get("validation_evidence")
        if isinstance(validation_evidence, dict):
            for code in validation_evidence.get("semantic_violation_codes") or []:
                add(code)

        if isinstance(details.get("plan_schema"), dict) and not details[
            "plan_schema"
        ].get("valid", True):
            add("plan_schema_invalid")

        detail_rule_ids = {
            "received_type": "reasoning_artifact_invalid_type",
            "read_only_stage_mutation_steps": "read_only_stage_mutation",
            "read_only_stage_failable_probe_steps": "read_only_stage_failable_probe",
            "invalid_ops_path_steps": "invalid_ops_path",
            "missing_replace_in_file_targets": "missing_replace_in_file_target",
            "empty_replace_old_text_steps": "empty_replace_old_text",
            "python_source_syntax_invalid": "python_source_syntax_invalid",
            "static_site_off_root_mutations": "static_site_off_root_mutation",
            "fake_verification_artifact_steps": "fake_verification_artifact",
            "expected_source_file_not_materialized": (
                "expected_source_file_not_materialized"
            ),
            "unmaterialized_expected_files": "unmaterialized_expected_files",
            "steps_without_execution_channel": "step_execution_channel_missing",
            "steps_with_unsupported_commands": "step_command_capability_unsupported",
            "steps_with_unsupported_verification": (
                "step_verification_capability_unsupported"
            ),
            "oversized_command_steps": "oversized_command_length",
            "brittle_command_subcodes": "brittle_command",
            "malformed_shell_quoting_steps": "malformed_shell_quoting",
            "missing_description_steps": "missing_description",
            "missing_commands_steps": "missing_runnable_commands",
            "unsafe_expected_files": "unsafe_expected_file_path",
            "unsafe_command_paths": "unsafe_command_path",
            "non_runnable_steps": "non_runnable_command",
            "background_process_steps": "background_process",
            "nested_workspace_steps": "nested_workspace",
            "nested_project_root_steps": "nested_project_root",
            "duplicated_root_paths": "duplicated_root_path",
            "task1_bootstrap_contract": "task1_bootstrap_contract",
            "negative_existing_file_checks": "negative_existing_file_check",
            "workflow_phase_violations": "workflow_phase_order_violation",
            "missing_workflow_phases": "workflow_phase_missing",
            "missing_materialization_for_implementation": (
                "missing_materialization_for_implementation"
            ),
            "python_package_root_contract": "python_package_root_contract",
            "plan_verification_internal_contradiction": (
                "plan_verification_internal_contradiction"
            ),
            "missing_verification_steps": "missing_verification_command",
            "weak_verification_steps": "weak_verification",
            "placeholder_only_implementation": "placeholder_implementation",
            "frontend_wrong_stack_materializations": "frontend_wrong_stack",
            "undefined_js_identifier_materializations": "undefined_js_identifier",
            "undefined_python_names": "undefined_python_names",
            "physical_src_import_materializations": "physical_src_import",
            "verification_profile_mutated_source_assets": (
                "verification_mutates_source_assets"
            ),
            "missing_workspace_expected_files": "missing_workspace_expected_file",
            "verification_profile_created_source_assets": (
                "verification_creates_source_assets"
            ),
            "stack_conflict": "stack_conflict",
            "missing_expected_files": "missing_expected_files",
            "tool_failures": "tool_failures",
            "reported_changed_files": "reported_changed_files_not_materialized",
            "placeholder_reasons": "placeholder_content",
            "test_integrity_findings": "test_integrity_finding",
            "missing_task_expected_files": "baseline_missing_task_expected_files",
            "missing_prior_expected_files": "baseline_missing_prior_expected_files",
            "consistency_issues": "baseline_consistency_issue",
            "missing_core_files": "missing_core_files",
            "nested_expected_file_matches": "nested_expected_file_match",
            "workspace_consistency": "workspace_consistency",
        }
        for detail_key, rule_id in detail_rule_ids.items():
            value = details.get(detail_key)
            if value:
                add(rule_id)

        if stage and ids:
            return ids
        return ids

    @classmethod
    def _with_validator_rule_ids(
        cls,
        *,
        stage: str,
        details: Dict[str, Any],
    ) -> Dict[str, Any]:
        rule_ids = cls._validator_rule_ids_from_details(stage=stage, details=details)
        if rule_ids:
            details = dict(details)
            details["validator_rule_ids"] = rule_ids
        return details

    @staticmethod
    def _select_status(
        *,
        warnings: List[str],
        repairable: List[str],
        rejected: List[str],
        severity: str = "standard",
        stage: str = "",
    ) -> str:
        if rejected:
            status = "rejected"
        elif repairable:
            status = "repair_required"
        elif warnings:
            status = "warning"
        else:
            status = "accepted"
        return apply_validation_policy(status, severity=severity, stage=stage)

    @classmethod
    def validate_reasoning_artifact(
        cls,
        artifact: Any,
        *,
        plan: Optional[List[Dict[str, Any]]] = None,
        validation_severity: str = "standard",
    ) -> ValidationVerdict:
        warnings: List[str] = []
        repairable: List[str] = []
        rejected: List[str] = []
        details: Dict[str, Any] = {}

        if not isinstance(artifact, dict):
            return ValidationVerdict(
                stage="reasoning_artifact",
                status=apply_validation_policy(
                    "rejected",
                    severity=validation_severity,
                    stage="reasoning_artifact",
                ),
                profile="control_plane",
                reasons=["Reasoning artifact must be a JSON object"],
                details=cls._with_validator_rule_ids(
                    stage="reasoning_artifact",
                    details={"received_type": type(artifact).__name__},
                ),
                confidence="high",
            )

        intent = str(artifact.get("intent") or "").strip()
        workspace_facts = artifact.get("workspace_facts")
        planned_actions = artifact.get("planned_actions")
        verification_plan = artifact.get("verification_plan")

        if not intent:
            rejected.append("Reasoning artifact must include a non-empty intent")
        elif len(intent) < 12:
            warnings.append("Reasoning artifact intent is unusually short")

        for field_name, value in (
            ("workspace_facts", workspace_facts),
            ("planned_actions", planned_actions),
            ("verification_plan", verification_plan),
        ):
            if not isinstance(value, list):
                rejected.append(f"Reasoning artifact {field_name} must be an array")
                continue
            cleaned_items = [
                str(item or "").strip() for item in value if str(item or "").strip()
            ]
            details[f"{field_name}_count"] = len(cleaned_items)
            if not cleaned_items:
                repairable.append(
                    f"Reasoning artifact {field_name} must contain at least one entry"
                )
            elif len(cleaned_items) > 12:
                warnings.append(
                    f"Reasoning artifact {field_name} is longer than needed for checkpoint inspection"
                )

        plan_count = len(plan or [])
        action_count = details.get("planned_actions_count", 0)
        if plan_count and action_count and action_count < min(plan_count, 2):
            repairable.append(
                "Reasoning artifact planned_actions does not cover enough planned steps"
            )

        status = cls._select_status(
            warnings=warnings,
            repairable=repairable,
            rejected=rejected,
            severity=validation_severity,
            stage="reasoning_artifact",
        )
        confidence = "high"
        if repairable:
            confidence = "medium"
        elif warnings:
            confidence = "low"

        return ValidationVerdict(
            stage="reasoning_artifact",
            status=status,
            profile="control_plane",
            reasons=cls._ordered_reasons(
                warnings=warnings,
                repairable=repairable,
                rejected=rejected,
            ),
            details=cls._with_validator_rule_ids(
                stage="reasoning_artifact",
                details=details,
            ),
            confidence=confidence,
        )

    @classmethod
    def infer_validation_profile(
        cls,
        task_prompt: str,
        execution_profile: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
    ) -> str:
        combined = " ".join(
            [task_prompt or "", title or "", description or "", execution_profile or ""]
        ).lower()
        if cls._task_looks_like_mutation_task(
            task_prompt, title=title, description=description
        ):
            return "mutation"
        implementation_markers = get_implementation_intent_markers()
        if execution_profile == "full_lifecycle" and (
            any(
                marker in combined
                for marker in (
                    "fix",
                    "repair",
                    "update",
                    "modify",
                    "write",
                    "change",
                    "preserve",
                )
            )
            or _RESTORATIVE_MUTATION_INTENT_RE.search(combined)
        ):
            return "implementation"
        if any(marker in combined for marker in implementation_markers):
            return "implementation"

        if execution_profile in {"review_only", "test_only"} or any(
            marker in combined
            for marker in ("verify", "verification", "review", "audit", "refine", "qa")
        ):
            return "verification"
        if any(
            marker in combined
            for marker in (
                "inspect",
                "analysis",
                "analyze",
                "architecture",
                "inventory",
                "current project structure",
                "current project architecture",
            )
        ):
            return "verification"
        if any(marker in combined for marker in ("integration", "end-to-end", "e2e")):
            return "integration"
        if any(
            marker in combined
            for marker in ("scaffold", "skeleton", "boilerplate", "initialize only")
        ):
            return "scaffold"
        return "implementation"

    @staticmethod
    def repair_requires_independent_evidence(
        task_prompt: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
    ) -> bool:
        combined = " ".join([task_prompt or "", title or "", description or ""])
        # PHASE36-MAINT-VSA: restoration requests carry the same repair risk,
        # so OAD's restorative mutation intent also requires GR8 evidence.
        return bool(
            re.search(
                r"\b(?:repair|fix|debug|regression|bug|failure|failing|broken)\b",
                combined,
                re.IGNORECASE,
            )
            or _RESTORATIVE_MUTATION_INTENT_RE.search(combined.lower())
        )

    @staticmethod
    def has_explicit_repair_intent(
        task_prompt: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
    ) -> bool:
        combined = " ".join([task_prompt or "", title or "", description or ""])
        return bool(
            re.search(
                r"\b(?:repair|fix|debug|regression|bug|failing|broken)\b",
                combined,
                re.IGNORECASE,
            )
        )

    @staticmethod
    def _normalize_failure_signature_parts(reasons: List[str]) -> List[str]:
        normalized: List[str] = []
        for reason in reasons:
            text = re.sub(r"\s+", " ", str(reason or "").strip().lower())
            if text:
                normalized.append(text)
        return sorted(set(normalized))

    @classmethod
    def build_failure_signature(cls, reasons: List[str]) -> str:
        parts = cls._normalize_failure_signature_parts(reasons)
        return " | ".join(parts[:8])

    @staticmethod
    def _workspace_materialization_summary(project_dir: Path) -> Dict[str, int]:
        file_count = 0
        source_file_count = 0
        config_file_count = 0
        scaffold_only_count = 0

        config_names = {
            "package.json",
            "package-lock.json",
            "pnpm-lock.yaml",
            "yarn.lock",
            "requirements.txt",
            "pyproject.toml",
            "tsconfig.json",
            "vite.config.ts",
            "vite.config.js",
            "jest.config.js",
            "vitest.config.ts",
            ".gitignore",
            ".env.example",
        }
        scaffold_only_names = {"package.json", "requirements.txt", "pyproject.toml"}

        for path in project_dir.rglob("*"):
            if not path.is_file():
                continue
            relative_name = path.name.lower()
            file_count += 1
            if path.suffix.lower() in SOURCE_EXTENSIONS:
                source_file_count += 1
            if relative_name in config_names:
                config_file_count += 1
            if relative_name in scaffold_only_names:
                scaffold_only_count += 1

        return {
            "file_count": file_count,
            "source_file_count": source_file_count,
            "config_file_count": config_file_count,
            "scaffold_only_count": scaffold_only_count,
        }

    @staticmethod
    def _normalize_reported_changed_file(path_text: str) -> str:
        value = str(path_text or "").strip()
        if value.endswith(" (deleted)"):
            value = value[: -len(" (deleted)")].strip()
        return _workspace_file_identity(value)

    @staticmethod
    def _task_looks_like_mutation_task(
        task_prompt: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
    ) -> bool:
        text = " ".join(
            str(value or "") for value in (title, description, task_prompt)
        ).lower()
        build_detection_text = re.sub(
            r"\b(?:do not|don't|without)\s+"
            r"(?:create|build|implement|scaffold|add)\b[^.;\n]*",
            " ",
            text,
        )
        mutation_terms = {
            "append",
            "archive",
            "changelog",
            "config",
            "delete",
            "docs",
            "documentation",
            "manifest",
            "metadata",
            "package.json",
            "readme",
            "release notes",
            "remove",
            "replace",
            "version",
        }
        build_terms = set(get_mutation_build_intent_markers())
        has_mutation_term = any(term in text for term in mutation_terms)
        has_build_term = any(term in build_detection_text for term in build_terms)
        return has_mutation_term and not has_build_term

    @classmethod
    def _mutation_expected_files(cls, plan: List[Dict[str, Any]]) -> List[str]:
        files: List[str] = []
        seen = set()

        def add(path_text: Any) -> None:
            normalized = _workspace_file_identity(
                str(path_text or "").strip().rstrip("/")
            )
            if not normalized or normalized in seen:
                return
            if Path(normalized).suffix.lower() in SOURCE_EXTENSIONS:
                return
            seen.add(normalized)
            files.append(normalized)

        for step in plan:
            for operation in step.get("ops", []) or []:
                if not isinstance(operation, dict):
                    continue
                if str(operation.get("op") or "") in {"delete_file", "mkdir"}:
                    continue
                add(operation.get("path"))
            for raw_path in step.get("expected_files", []) or []:
                add(raw_path)

        return files

    @classmethod
    def _placeholder_delta_baseline(
        cls,
        candidate: Path,
        project_dir: Path,
        change_set: Optional[Dict[str, Any]],
    ) -> tuple[Optional[str], bool]:
        """Pre-candidate content of ``candidate`` plus whether the delta is known.

        Returns ``(baseline_text, delta_available)``.

        ``delta_available`` is ``True`` when the candidate delta for this file
        is established: the file is candidate-added or absent from the
        pre-candidate snapshot (baseline ``""`` — every line is candidate
        authored), or a readable snapshot copy exists. It is ``False`` when no
        change set, no snapshot root, or no readable baseline copy is
        available. Callers still scan the whole file in that case, but must not
        attribute what they find to the candidate.
        """

        if not change_set:
            return None, False
        relative_text = str(candidate.relative_to(project_dir)).replace("\\", "/")
        added_files = {
            str(path).replace("\\", "/").lstrip("./")
            for path in (change_set.get("added_files") or [])
        }
        if relative_text.lstrip("./") in added_files:
            return "", True
        snapshot_raw = str(change_set.get("snapshot_path") or "").strip()
        if not snapshot_raw:
            return None, False
        snapshot_root = Path(snapshot_raw)
        if not snapshot_root.exists():
            return None, False
        baseline_path = (snapshot_root / relative_text).resolve()
        try:
            if not baseline_path.is_relative_to(snapshot_root.resolve()):
                return None, False
        except ValueError:
            return None, False
        if not baseline_path.is_file():
            return "", True
        try:
            return baseline_path.read_text(encoding="utf-8"), True
        except Exception:
            return None, False

    @classmethod
    def _candidate_placeholder_issues(
        cls,
        candidate_files: List[Path],
        project_dir: Path,
        change_set: Optional[Dict[str, Any]],
        details: Dict[str, Any],
    ) -> tuple[List[str], List[str]]:
        """Completeness findings of Step and Completion Validation.

        Both stages compare against the same baseline, the pre-run snapshot of
        the TaskExecution. A marker may only become a repair objective when that
        comparison proves the candidate wrote it. Without a baseline the finding
        still fails the gate, but it is rejected as unattributable.
        """

        repairable: List[str] = []
        rejected: List[str] = []
        reasons: List[str] = []
        unattributable: set[str] = set()
        for candidate in candidate_files:
            baseline_text, delta_available = cls._placeholder_delta_baseline(
                candidate, project_dir, change_set
            )
            file_reasons = cls._detect_placeholder_content(
                candidate, baseline_text=baseline_text
            )
            reasons.extend(file_reasons)
            file_repairable, file_rejected = cls._split_content_issue_severity(
                file_reasons
            )
            rejected.extend(file_rejected)
            if delta_available:
                repairable.extend(file_repairable)
            else:
                rejected.extend(file_repairable)
                unattributable.update(
                    reason for reason in file_reasons if "still contains" in reason
                )
        if reasons:
            details["placeholder_reasons"] = reasons[:20]
        if unattributable:
            details["unattributable_placeholder_reasons"] = sorted(unattributable)[:20]
        return repairable, rejected

    @classmethod
    def _repair_write_has_placeholder(
        cls, path_text: str, content: str, project_dir: Path, change_set: Dict[str, Any]
    ) -> bool:
        """Whether a Debug Repair ``write_file`` introduces a placeholder.

        A full rewrite of an existing file repeats the baseline's own markers;
        only what differs from the baseline is the repair's responsibility.
        """

        if not cls._write_file_content_has_placeholder_implementation(
            path_text, content
        ):
            return False
        try:
            baseline_text, _ = cls._placeholder_delta_baseline(
                project_dir / path_text, project_dir, change_set
            )
        except ValueError:
            baseline_text = None
        if not baseline_text:
            return True
        introduced = candidate_introduced_lines(baseline_text, content).values()
        return bool(
            any(
                PLAN_STRUCTURAL_PLACEHOLDER_MARKER_PATTERN.search(line)
                or PLAN_TODO_FIXME_MARKER_PATTERN.search(line)
                for line in introduced
            )
            or detect_placeholder_text(
                Path(path_text), content, baseline_text=baseline_text
            )
        )

    @classmethod
    def _mutation_completion_evidence(
        cls,
        *,
        project_dir: Path,
        plan: List[Dict[str, Any]],
        task_prompt: str,
        reported_changed_files: List[str],
        title: Optional[str] = None,
        description: Optional[str] = None,
    ) -> Dict[str, Any]:
        expected_files = cls._mutation_expected_files(plan)
        materialized_files = [
            path_text
            for path_text in expected_files
            if (project_dir / path_text).resolve().is_file()
        ]
        normalized_reported = {
            cls._normalize_reported_changed_file(path_text)
            for path_text in reported_changed_files
        }
        matched_reported_files = [
            path_text
            for path_text in materialized_files
            if path_text in normalized_reported
        ]
        mutation_task = cls._task_looks_like_mutation_task(
            task_prompt, title=title, description=description
        )
        supported = bool(
            mutation_task
            and materialized_files
            and (not reported_changed_files or bool(matched_reported_files))
        )
        return {
            "supported": supported,
            "mutation_task": mutation_task,
            "expected_files": expected_files[:20],
            "materialized_files": materialized_files[:20],
            "matched_reported_files": matched_reported_files[:20],
        }

    @classmethod
    def _plan_declared_expected_files(cls, plan: List[Dict[str, Any]]) -> set[str]:
        files: set[str] = set()
        for step in plan:
            for raw_path in step.get("expected_files", []) or []:
                path = strip_current_directory_prefix(
                    str(raw_path or "").strip().rstrip("/")
                )
                if path:
                    files.add(path)
        return files

    @staticmethod
    def _planner_contract_unexpected_materialization_paths(
        plan: List[Dict[str, Any]],
        planner_contract: Mapping[str, Any] | None,
    ) -> list[str]:
        """Return materialized paths outside an explicit registered inventory."""

        if not isinstance(planner_contract, Mapping):
            return []
        allowed_paths = set(planner_contract_source_paths(planner_contract)) | set(
            planner_contract_test_paths(planner_contract)
        )
        if not allowed_paths:
            return []
        materialized_paths = _plan_materialized_file_targets(plan)
        return sorted(materialized_paths.difference(allowed_paths))

    @staticmethod
    def _task_prompt_requires_materialization(
        task_prompt: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
    ) -> bool:
        combined = " ".join(
            str(value or "") for value in (task_prompt, title, description)
        ).lower()
        return any(
            marker in combined
            for marker in (
                "create",
                "build",
                "fix",
                "add",
                "write",
                "modify",
                "implement",
                "generate",
                "scaffold",
                "update",
            )
        )

    @classmethod
    def validate_plan(
        cls,
        plan: List[Dict[str, Any]],
        *,
        output_text: str,
        task_prompt: str,
        execution_profile: str,
        project_dir: Optional[Path] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        validation_severity: str = "standard",
        workflow_profile: Optional[str] = None,
        workflow_stage: Optional[str] = None,
        is_first_ordered_task: bool = False,
        workspace_identity: PlannerWorkspaceIdentity | None = None,
        planner_contract: Mapping[str, Any] | None = None,
        source_materialization: Any = None,
        execution_topology: ExecutionTopology | None = None,
        intent_mode: str = TaskIntentMode.DEFAULT.value,
    ) -> PlanOutcome:
        # The Accepted Path Authority binds the plan the caller holds, which is
        # also what ``_completion_plan_identity`` hashes downstream.
        accepted_plan = plan
        plan = copy.deepcopy(plan)
        profile = cls.infer_validation_profile(
            task_prompt, execution_profile, title=title, description=description
        )
        workflow_stage_was_provided = workflow_stage is not None
        if workflow_stage is None and execution_profile == "review_only":
            workflow_stage = "review"
        if workflow_stage in READ_ONLY_WORKFLOW_STAGES:
            profile = "verification"
        warnings: List[str] = []
        repairable: List[str] = []
        rejected: List[str] = []
        details: Dict[str, Any] = {"plan_length": len(plan)}
        # Opinions about how a Plan is written.  They are recorded, not
        # enforced: only what a Plan may not do, cannot do, or leaves out of
        # the Task sends it back.
        observations: List[str] = []
        verification_enforced = False
        accepted_creation_paths: set[str] = set()
        accepted_existing_mutation_paths: set[str] = set()
        if source_materialization is None and project_dir is not None:
            task_text_for_source = "\n".join(
                [str(task_prompt or ""), str(title or ""), str(description or "")]
            )
            plan_creation_paths = _plan_creation_authorized_paths(plan)
            mentioned_paths = {
                strip_current_directory_prefix(str(path).replace("\\", "/"))
                for path in extract_required_file_paths(task_text_for_source)
            }
            if re.search(
                r"\b(update|edit|modify|replace|change|fix|delete|remove|rename|refactor)\b",
                task_text_for_source,
                flags=re.IGNORECASE,
            ):
                plan_creation_paths = {
                    path for path in plan_creation_paths if path not in mentioned_paths
                }
            source_materialization = materialize_planner_source_context(
                Path(project_dir),
                task_description=task_prompt,
                expected_paths=_plan_target_paths(plan),
                creation_authorized_paths=plan_creation_paths,
            )
            # A stored Plan carries no Planning evidence. Read the source its
            # operations touch the way Planning did, or a file larger than the
            # visible bound would refuse an already accepted Plan on Resume.
            from app.services.orchestration.phases.post_plan_source_grounding import (
                ground_post_plan_source_materialization,
            )

            grounding = ground_post_plan_source_materialization(
                plan,
                project_dir=Path(project_dir),
                source_materialization=source_materialization,
            )
            if grounding.ok:
                source_materialization = grounding.materialization
        if source_materialization is not None:
            details["source_materialization"] = (
                source_materialization.to_metadata()
                if hasattr(source_materialization, "to_metadata")
                else {}
            )
        if project_dir is not None:
            same_path_mutation_conflicts = (
                cls._plan_incompatible_same_path_mutation_sequences(
                    accepted_plan, Path(project_dir)
                )
            )
            if same_path_mutation_conflicts:
                repairable.append("incompatible_same_path_mutation_sequence")
                details["incompatible_same_path_mutation_sequence"] = (
                    same_path_mutation_conflicts[:20]
                )
        schema_validation = cls.validate_plan_schema(plan)
        details["plan_schema"] = schema_validation
        if not schema_validation["valid"]:
            rejected.extend(schema_validation["errors"])
            details.update(schema_validation["details"])

        read_only_stage_mutations = cls._plan_mutating_steps_for_read_only_stage(
            plan, workflow_stage
        )
        if read_only_stage_mutations:
            repairable.append(
                f"Workflow stage '{workflow_stage}' must not mutate files or directories"
            )
            details["read_only_stage_mutation_steps"] = read_only_stage_mutations
        failable_review_probes = cls._plan_failable_review_probe_steps(
            plan, workflow_stage
        )
        if failable_review_probes:
            repairable.append(
                "Review-only plans must not fail execution when an inspected pattern "
                "is absent; absence should be reported as a finding"
            )
            details["read_only_stage_failable_probe_steps"] = failable_review_probes

        if project_dir is not None:
            invalid_ops_path_steps = cls._plan_invalid_file_ops_paths(
                plan, Path(project_dir)
            )
            if invalid_ops_path_steps:
                rejected.append(
                    "Plan write_file operations must stay inside the task workspace; "
                    "other file operations must stay inside the task workspace "
                    f"(steps: {invalid_ops_path_steps[:5]})"
                )
                details["invalid_ops_path_steps"] = invalid_ops_path_steps

            missing_replace_targets = cls._plan_replace_ops_missing_targets(
                plan, Path(project_dir)
            )
            if missing_replace_targets:
                bad_steps = sorted(missing_replace_targets.keys())
                repairable.append(
                    "`replace_in_file` operations must target files that already "
                    "exist in the current workspace or were created by an earlier "
                    f"plan step (steps: {bad_steps[:5]})"
                )
                details["missing_replace_in_file_targets"] = missing_replace_targets

            empty_replace_old_text_steps = cls._plan_empty_replace_old_text_steps(plan)
            if empty_replace_old_text_steps:
                bad_steps = sorted(empty_replace_old_text_steps.keys())
                repairable.append(
                    "`replace_in_file` operations must provide exact non-empty "
                    "`old` text from the current file, or use `write_file` with "
                    "complete grounded file content "
                    f"(empty_replace_old_text_steps: {bad_steps[:5]})"
                )
                details["empty_replace_old_text_steps"] = empty_replace_old_text_steps

            (
                python_source_syntax_issues,
                undefined_python_names,
                unresolved_python_names,
            ) = cls._plan_python_result_issues(plan, Path(project_dir))
            if python_source_syntax_issues:
                files = [
                    str(issue.get("path") or "(missing path)")
                    for issue in python_source_syntax_issues
                ]
                first_issue = python_source_syntax_issues[0]
                location = ""
                if first_issue.get("line") is not None:
                    location = f" line {first_issue.get('line')}"
                    if first_issue.get("offset") is not None:
                        location += f", offset {first_issue.get('offset')}"
                repairable.append(
                    "Plan writes Python source with invalid syntax "
                    "(python_source_syntax_invalid; "
                    f"{files[0]}{location}: {first_issue.get('message')}; "
                    f"files: {files[:5]}). After the Plan the file reads there:\n"
                    f"{first_issue.get('lines') or ''}"
                )
                details["python_source_syntax_invalid"] = python_source_syntax_issues[
                    :20
                ]

            if undefined_python_names:
                named = "; ".join(
                    f"{item['path']}: {', '.join(item['names'])}"
                    for item in undefined_python_names[:5]
                )
                repairable.append(
                    "The Plan removes definitions or imports that these files still "
                    f"use ({named}). Keep them, or change every use"
                )
                details["undefined_python_names"] = undefined_python_names[:20]
            if unresolved_python_names:
                observations.append(
                    "After this Plan these files use names that are not visibly "
                    "defined or imported in them: "
                    + "; ".join(
                        f"{item['path']}: {', '.join(item['names'])}"
                        for item in unresolved_python_names[:5]
                    )
                )

            static_site_off_root_mutations = cls._plan_static_site_off_root_mutations(
                plan,
                Path(project_dir),
                task_prompt,
            )
            if static_site_off_root_mutations:
                repairable.append(
                    "Existing static-site tasks must keep static file edits inside "
                    "the detected static-site root "
                    f"(files: {static_site_off_root_mutations[:5]})"
                )
                details["static_site_off_root_mutations"] = (
                    static_site_off_root_mutations[:20]
                )

        fake_verification_artifact_steps = cls._plan_fake_verification_artifact_steps(
            plan
        )
        if fake_verification_artifact_steps:
            repairable.append(
                "Plan uses invented test output artifacts for verification instead "
                "of relying on pytest/unittest exit codes "
                f"(steps: {fake_verification_artifact_steps[:5]})"
            )
            details["fake_verification_artifact_steps"] = (
                fake_verification_artifact_steps
            )

        declared_expected_files = cls._plan_declared_expected_files(plan)
        materialized_targets = cls._plan_materialized_file_targets(plan)
        unexpected_contract_paths = (
            cls._planner_contract_unexpected_materialization_paths(
                plan, planner_contract
            )
        )
        if unexpected_contract_paths:
            repairable.append(
                "Plan materializes paths outside the registered planner contract "
                f"inventory (paths: {unexpected_contract_paths[:8]})"
            )
            details["unexpected_registered_contract_paths"] = unexpected_contract_paths[
                :20
            ]
        existing_expected_files = {
            path
            for path in declared_expected_files
            if project_dir is not None and (Path(project_dir) / path).exists()
        }
        expected_source_file_not_materialized = (
            cls._expected_source_files_not_materialized(
                declared_expected_files=declared_expected_files,
                materialized_targets=materialized_targets,
                existing_expected_files=existing_expected_files,
            )
        )
        if (
            expected_source_file_not_materialized
            and workflow_stage not in READ_ONLY_WORKFLOW_STAGES
        ):
            repairable.append(
                "Plan declares expected source files that do not exist but are not "
                "materialized by file operations "
                "(expected_source_file_not_materialized; files: "
                f"{expected_source_file_not_materialized[:5]})"
            )
            details["expected_source_file_not_materialized"] = (
                expected_source_file_not_materialized[:20]
            )
        unmaterialized_expected_files = sorted(
            declared_expected_files.difference(
                materialized_targets | existing_expected_files
            )
        )
        if (
            declared_expected_files
            and unmaterialized_expected_files
            and workflow_stage not in READ_ONLY_WORKFLOW_STAGES
        ):
            repairable.append(
                "Plan declares expected files without materializing them through "
                "file operations or shell writes"
            )
            details["unmaterialized_expected_files"] = unmaterialized_expected_files[
                :20
            ]

        if project_dir is not None and source_materialization is not None:
            source_contract_issues = _source_operation_contract_issues(
                plan,
                task_text="\n".join(
                    [str(task_prompt or ""), str(title or ""), str(description or "")]
                ),
                project_dir=Path(project_dir),
                source_materialization=source_materialization,
            )
            accepted_creation_paths.update(
                source_contract_issues["accepted_creation_paths"]
            )
            accepted_existing_mutation_paths.update(
                source_contract_issues["accepted_existing_mutation_paths"]
            )
            if (
                source_contract_issues["source_materialization_unavailable"]
                and workflow_stage not in READ_ONLY_WORKFLOW_STAGES
            ):
                repairable.append(
                    "planning_source_materialization_unavailable: expected source "
                    "could not be grounded within the bounded source contract"
                )
                details["planning_source_materialization_unavailable"] = (
                    source_contract_issues["source_materialization_unavailable"]
                )
            if source_contract_issues["stale_replace_materialization"]:
                repairable.append(
                    "stale_replace: replace_in_file.old_text is absent from the "
                    "materialized current source/version"
                )
                details["stale_replace_materialization"] = source_contract_issues[
                    "stale_replace_materialization"
                ]
            if source_contract_issues["semantic_replace_contract_issues"]:
                rejected.append(
                    "semantic_replace_contract_invalid: selector must bind the exact accepted path and existing source"
                )
                details["semantic_replace_contract_issues"] = source_contract_issues[
                    "semantic_replace_contract_issues"
                ]
            if source_contract_issues["semantic_replace_mixed_operations"]:
                rejected.append(
                    "semantic_replace_mixed_old_selector: semantic replace cannot contain legacy old aliases"
                )
                details["semantic_replace_mixed_operations"] = source_contract_issues[
                    "semantic_replace_mixed_operations"
                ]
            if source_contract_issues["semantic_replace_version_mismatches"]:
                rejected.append(
                    "semantic_replace_version_mismatch: selector version does not match accepted source evidence"
                )
                details["semantic_replace_version_mismatches"] = source_contract_issues[
                    "semantic_replace_version_mismatches"
                ]
            structured_operation_findings = [
                {
                    "step_number": verdict.get("step_index"),
                    "operation_index": verdict.get("operation_index"),
                    "relative_path": verdict.get("path"),
                    "failure_code": verdict.get("failure_code"),
                    "visibility": verdict.get("visibility"),
                    "visible_text_verified": verdict.get(
                        "present_in_visible_span", False
                    ),
                    "full_file_same_version_verified": verdict.get(
                        "present_in_full_file_same_version", False
                    ),
                    "source_version_identity": verdict.get("recorded_version_identity"),
                }
                for verdict in source_contract_issues["source_operation_verdicts"]
                if verdict.get("failure_code")
            ]
            if structured_operation_findings:
                details["source_operation_findings"] = structured_operation_findings
            if source_contract_issues["missing_source_materialization"]:
                repairable.append(
                    "missing_source_materialization: exact file content was not "
                    "materialized for a source-dependent operation"
                )
                details["missing_source_materialization"] = source_contract_issues[
                    "missing_source_materialization"
                ]
            if source_contract_issues["existing_file_write_without_authorization"]:
                repairable.append(
                    "existing_file_write_requires_explicit_replace_authorization"
                )
                details["existing_file_write_without_authorization"] = (
                    source_contract_issues["existing_file_write_without_authorization"]
                )
            if source_contract_issues["existing_file_rewrite_without_full_source"]:
                findings = source_contract_issues[
                    "existing_file_rewrite_without_full_source"
                ]
                repairable.append(
                    "existing_file_rewrite_requires_complete_planning_source: "
                    "an existing file may be replaced wholesale only when its "
                    "complete current content was supplied to Planning "
                    f"(files: {sorted({item['path'] for item in findings})[:5]})"
                )
                details["existing_file_rewrite_without_full_source"] = findings[:20]
            if source_contract_issues["new_file_write_without_creation_authorization"]:
                repairable.append(
                    "new_file_creation_not_authorized: write_file may create only "
                    "a classified new expected file"
                )
                details["new_file_write_without_creation_authorization"] = (
                    source_contract_issues[
                        "new_file_write_without_creation_authorization"
                    ]
                )

            missing_alleged_existing_paths = {
                strip_current_directory_prefix(
                    str(getattr(item, "relative_path", "")).replace("\\", "/")
                )
                for item in (getattr(source_materialization, "files", ()) or ())
                if getattr(item, "status", None) != SOURCE_STATUS_EXISTING
                and getattr(item, "status", None) != SOURCE_STATUS_NEW
                and getattr(item, "expected", False)
            }
            if missing_alleged_existing_paths and re.search(
                r"\b(update|edit|modify|replace|change|fix|delete|remove|rename|refactor)\b",
                "\n".join(
                    [str(task_prompt or ""), str(title or ""), str(description or "")]
                ),
                flags=re.IGNORECASE,
            ):
                missing_edit_targets = []
                for step in plan or []:
                    if not isinstance(step, dict):
                        continue
                    for raw_operation in step.get("ops") or []:
                        if not isinstance(raw_operation, dict):
                            continue
                        operation = normalize_file_op_shape(raw_operation)
                        if str(operation.get("op") or "").strip() not in {
                            "write_file",
                            "append_file",
                            "create_file",
                            "replace_in_file",
                        }:
                            continue
                        relative_path = strip_current_directory_prefix(
                            str(operation.get("path") or "").strip().replace("\\", "/")
                        )
                        if (
                            relative_path in missing_alleged_existing_paths
                            and relative_path.lower()
                            in "\n".join(
                                [
                                    str(task_prompt or ""),
                                    str(title or ""),
                                    str(description or ""),
                                ]
                            ).lower()
                        ):
                            missing_edit_targets.append(relative_path)
                if missing_edit_targets:
                    rejected.append("missing_existing_target_not_creation_authorized")
                    details["missing_existing_target_not_creation_authorized"] = sorted(
                        set(missing_edit_targets)
                    )[:20]

        if (
            project_dir is not None
            and normalize_task_intent(intent_mode) == TaskIntentMode.CREATE_ONLY.value
        ):
            declared_expected_files = cls._plan_declared_expected_files(plan)
            create_only_violations = cls._create_only_plan_violations(
                plan,
                Path(project_dir),
                source_materialization=source_materialization,
            )
            for step in plan or []:
                if not isinstance(step, dict):
                    continue
                for raw_operation in step.get("ops") or []:
                    if not isinstance(raw_operation, dict):
                        continue
                    operation = normalize_file_op_shape(raw_operation)
                    operation_name = str(operation.get("op") or "").strip()
                    if operation_name not in {
                        "write_file",
                        "append_file",
                        "create_file",
                    }:
                        continue
                    relative_path = strip_current_directory_prefix(
                        str(operation.get("path") or "").strip().replace("\\", "/")
                    )
                    if relative_path and relative_path not in declared_expected_files:
                        create_only_violations.append(
                            {
                                "failure_code": (
                                    "create_only_task_creation_requires_expected_files"
                                ),
                                "path": relative_path,
                                "step_number": step.get("step_number"),
                                "operation": operation_name,
                            }
                        )
            if create_only_violations:
                details["create_only_violations"] = create_only_violations[:20]
                rejected.extend(
                    dict.fromkeys(
                        str(item["failure_code"])
                        for item in create_only_violations
                        if item.get("failure_code")
                    )
                )

        scope_paths = _explicit_task_scope_paths(task_prompt, title, description)
        if scope_paths:
            out_of_scope = sorted(
                path for path in _plan_target_paths(plan) if path not in scope_paths
            )
            if out_of_scope:
                repairable.append(
                    "task scope violation: plan targets files outside the explicit "
                    f"scope ({out_of_scope[:8]})"
                )
                details["task_scope_violation_paths"] = out_of_scope[:20]

        # P50-CORE-20-R1: only the operator's explicit declaration in the
        # persisted Task description authorizes (and, for "Delete:", requires)
        # deleting a file. An unusable declaration grants nothing and refuses
        # the Plan; a required deletion the Plan omits is repairable, so a
        # repair cannot turn the omission into an ordinary completion.
        deletion_declaration = operator_deletion_declaration(description)
        if deletion_declaration.refusal:
            rejected.append(deletion_declaration.refusal)
            details["deletion_declaration_refused"] = deletion_declaration.refusal
        missing_required_deletions = sorted(
            deletion_declaration.required - plan_deletion_paths(plan)
        )
        if missing_required_deletions:
            repairable.append(
                "required_deletion_missing: the Task's Delete: declaration requires "
                f"delete_file for {missing_required_deletions[:8]}"
            )
            details["required_deletion_missing"] = missing_required_deletions[:20]

        # Phase 34-A: ACCEPTED_STEP_EXECUTION_CAPABILITY_COMPLETE.  A mutating
        # step is only admissible when a channel that can actually perform the
        # mutation exists under the resolved execution topology.  Callers that
        # have not resolved a topology are unchanged; the production planning
        # path resolves it from the EXECUTION-role backend.
        if execution_topology is not None:
            unexecutable_steps = plan_steps_without_execution_channel(
                plan,
                project_dir=Path(project_dir) if project_dir is not None else None,
                execution_topology=execution_topology,
            )
            if unexecutable_steps:
                repairable.append(
                    "Plan steps mutate the workspace through a shell command this "
                    "execution topology cannot run; express the file change as "
                    "`ops` file operations instead "
                    f"(steps: {sorted(unexecutable_steps)[:5]})"
                )
                details["steps_without_execution_channel"] = {
                    str(step_number): commands[:5]
                    for step_number, commands in sorted(unexecutable_steps.items())
                }
                details["execution_topology"] = execution_topology.value
            # Phase 40C-2: a non-mutating step command the topology cannot run
            # would only be answered by a text-only runtime's self-report.
            unsupported_command_steps = plan_steps_with_unsupported_commands(
                plan,
                project_dir=Path(project_dir) if project_dir is not None else None,
                execution_topology=execution_topology,
            )
            if unsupported_command_steps:
                # The verdict keeps one reason (the first step); every step's
                # reason is kept in details so repair feedback can name them all.
                step_reasons = {
                    str(step_number): describe_unsupported_step_commands(
                        step_number, commands, project_dir=Path(project_dir)
                    )
                    for step_number, commands in sorted(
                        unsupported_command_steps.items()
                    )
                }
                repairable.append(next(iter(step_reasons.values())))
                details["steps_with_unsupported_commands"] = {
                    str(step_number): commands[:5]
                    for step_number, commands in sorted(
                        unsupported_command_steps.items()
                    )
                }
                details["unsupported_step_command_reasons"] = step_reasons
                details["execution_topology"] = execution_topology.value

            unsupported_verification_steps = plan_steps_with_unsupported_verification(
                plan,
                project_dir=(Path(project_dir) if project_dir is not None else None),
                execution_topology=execution_topology,
            )
            if unsupported_verification_steps:
                first_command = sorted(unsupported_verification_steps.items())[0][1]
                reason_prefix = "unsupported_verification_command: rejected "
                reason_suffix = "; structured runtime cannot execute this verification."
                rejected_command = repr(" ".join(first_command.split()))
                command_limit = 180 - len(reason_prefix) - len(reason_suffix)
                if len(rejected_command) > command_limit:
                    rejected_command = (
                        rejected_command[: max(0, command_limit - 3)].rstrip() + "..."
                    )
                repairable.append(f"{reason_prefix}{rejected_command}{reason_suffix}")
                details["steps_with_unsupported_verification"] = {
                    str(step_number): command
                    for step_number, command in sorted(
                        unsupported_verification_steps.items()
                    )
                }
                details["execution_topology"] = execution_topology.value

        command_budget = cls._plan_command_budget_diagnostics(plan, output_text)
        details["step_count"] = command_budget["step_count"]
        details["max_command_length"] = command_budget["max_command_length"]
        details["heredoc_command_count"] = command_budget["heredoc_command_count"]
        details["command_total_chars"] = command_budget["command_total_chars"]
        shadow_warnings = cls._shadow_rule_warnings(command_budget)
        if shadow_warnings:
            details["shadow_warnings"] = shadow_warnings
        if command_budget.get("oversized_command_steps"):
            details["oversized_command_steps"] = command_budget[
                "oversized_command_steps"
            ]
        malformed_shell_quoting_steps = (
            command_budget.get("malformed_shell_quoting_steps") or []
        )
        if malformed_shell_quoting_steps:
            details["malformed_shell_quoting_steps"] = malformed_shell_quoting_steps

        if command_budget.get("has_brittle_commands"):
            repairable.append(
                "Plan contains brittle heredoc-heavy or malformed commands"
            )
            brittle_subcodes = command_budget.get("brittle_command_subcodes") or []
            if brittle_subcodes:
                details["brittle_command_subcodes"] = brittle_subcodes
            brittle_step_details = (
                command_budget.get("brittle_command_step_details") or {}
            )
            if brittle_step_details:
                details["brittle_command_step_details"] = brittle_step_details
            brittle_step_lengths = (
                command_budget.get("brittle_command_step_command_lengths") or {}
            )
            if brittle_step_lengths:
                details["brittle_command_step_command_lengths"] = brittle_step_lengths
        if malformed_shell_quoting_steps:
            repairable.append(
                "Plan contains malformed shell quoting in runnable commands "
                f"(steps: {malformed_shell_quoting_steps[:5]})"
            )

        if cls._plan_has_invalid_step_sequence(plan):
            rejected.append(
                "Plan step numbers must be consecutive integers starting at 1"
            )

        missing_fields = cls._plan_missing_required_fields(plan)
        if missing_fields["missing_description_steps"]:
            rejected.append(
                "Plan contains steps with empty descriptions "
                f"(steps: {missing_fields['missing_description_steps'][:5]})"
            )
            details["missing_description_steps"] = missing_fields[
                "missing_description_steps"
            ]
        if missing_fields["missing_commands_steps"]:
            rejected.append(
                "Plan contains steps without runnable commands "
                f"(steps: {missing_fields['missing_commands_steps'][:5]})"
            )
            details["missing_commands_steps"] = missing_fields["missing_commands_steps"]

        unsafe_paths = cls._plan_contains_unsafe_paths(plan)
        if unsafe_paths:
            rejected.append(
                "Plan references unsafe expected file paths outside the workspace root"
            )
            details["unsafe_expected_files"] = unsafe_paths

        unsafe_command_paths = cls._plan_contains_unsafe_command_paths(plan)
        if unsafe_command_paths:
            bad_steps = sorted(unsafe_command_paths.keys())
            rejected.append(
                "Plan commands reference parent-directory paths outside the task workspace "
                f"(steps: {bad_steps[:5]})"
            )
            details["unsafe_command_paths"] = unsafe_command_paths

        non_runnable_steps = cls._plan_contains_non_runnable_commands(plan)
        if non_runnable_steps:
            repairable.append(
                "Plan contains non-runnable pseudo-commands such as `edit` or prose instructions "
                f"(steps: {non_runnable_steps[:5]})"
            )
            details["non_runnable_steps"] = non_runnable_steps

        background_process_steps = cls._plan_contains_background_processes(plan)
        if background_process_steps:
            repairable.append(
                "Plan contains background processes or long-running dev servers "
                f"(steps: {background_process_steps[:5]})"
            )
            details["background_process_steps"] = background_process_steps

        nested_workspace_steps = cls._plan_nests_task_workspace(
            plan, project_dir, workspace_identity
        )
        if nested_workspace_steps:
            repairable.append(
                "Plan incorrectly recreates the current task workspace as a nested folder "
                f"(steps: {nested_workspace_steps[:5]})"
            )
            details["nested_workspace_steps"] = nested_workspace_steps
            if project_dir is not None:
                offending_fragments = cls._plan_nested_workspace_offending_fragments(
                    plan, project_dir, workspace_identity
                )
                offending_aliases = cls._plan_nested_workspace_aliases(
                    plan, project_dir, workspace_identity
                )
                details["nested_workspace_name"] = next(
                    iter(offending_aliases.values()), Path(project_dir).name
                )
                details["nested_workspace_prefix"] = (
                    f'{details["nested_workspace_name"]}/'
                )
                details["nested_workspace_offending_fragments"] = offending_fragments
                if workspace_identity is not None:
                    corrected_fragments = (
                        cls._plan_nested_workspace_corrected_fragments(
                            offending_fragments, offending_aliases
                        )
                    )
                    details.update(
                        {
                            "physical_runtime_basename": workspace_identity.physical_runtime_basename,
                            "logical_project_name": workspace_identity.logical_project_name,
                            "display_project_path": workspace_identity.display_project_path,
                            "offending_root_alias": next(
                                iter(offending_aliases.values()),
                                workspace_identity.physical_runtime_basename,
                            ),
                            "offending_fragments": offending_fragments,
                            "corrected_fragments": corrected_fragments,
                            "violation_kind": "duplicate_root_alias",
                        }
                    )

        nested_project_root_steps = cls._plan_creates_nested_project_root(
            plan, project_dir
        )
        if nested_project_root_steps:
            repairable.append(
                "Plan appears to generate the deliverable inside a new nested project folder "
                f"instead of the task workspace root (steps: {nested_project_root_steps[:5]})"
            )
            details["nested_project_root_steps"] = nested_project_root_steps
            root_names = cls._plan_nested_project_root_names(
                plan, nested_project_root_steps
            )
            details["nested_project_root_names"] = root_names
            details["violation_kind"] = "duplicate_project_root_scaffold"
            details["offending_root_alias"] = next(iter(root_names.values()), None)
            details["root_intent_evidence"] = _plan_nested_project_root_evidence(
                plan, nested_project_root_steps, root_names
            )

        duplicated_root_paths = cls._plan_contains_duplicated_path_roots(plan)
        if duplicated_root_paths:
            bad_steps = sorted(duplicated_root_paths.keys())
            repairable.append(
                "Plan repeats workspace root segments inside commands or expected files "
                f"(steps: {bad_steps[:5]})"
            )
            details["duplicated_root_paths"] = duplicated_root_paths

        task1_bootstrap_contract = None
        task1_forbidden_path_drift: List[str] = []
        existing_project_files = (
            {
                str(path.relative_to(project_dir))
                for path in project_dir.rglob("*")
                if path.is_file()
            }
            if project_dir is not None
            else set()
        )
        for issue_group in (
            unsafe_paths,
            nested_workspace_steps,
            nested_project_root_steps,
            list(duplicated_root_paths.keys()) if duplicated_root_paths else [],
        ):
            task1_forbidden_path_drift.extend(str(item) for item in issue_group)
        stage_allows_materialization = workflow_stage not in READ_ONLY_WORKFLOW_STAGES
        if (
            is_first_ordered_task
            and profile == "implementation"
            and stage_allows_materialization
            # Nothing is bootstrapped where an implementation already exists;
            # the rules below ask for the change and the tests of the Task.
            and (
                planner_contract is not None
                or project_dir is None
                or not _has_implementation_source(
                    Path(project_dir), existing_project_files
                )
            )
        ):
            task1_bootstrap_contract = validate_task1_bootstrap_contract(
                plan=plan,
                task_prompt=" ".join(
                    str(value or "") for value in (title, description, task_prompt)
                ),
                forbidden_path_drift=task1_forbidden_path_drift,
                existing_files=existing_project_files,
                planner_contract=planner_contract,
                require_registered_contract=is_first_ordered_task,
            )
            details["task1_bootstrap_contract"] = task1_bootstrap_contract.to_dict()
            if not task1_bootstrap_contract.passed:
                repairable.append(
                    "Task 1 bootstrap planning contract failed: "
                    + "; ".join(task1_bootstrap_contract.violations[:4])
                )

        # Phase36-PC1: a grounded behavioral repair cannot be satisfied by tests
        # alone.  Evidence is taken exclusively from executable mutating
        # operations -- never from step descriptions or ``expected_files``.
        behavioral_repair_contract = None
        if profile != "verification" and stage_allows_materialization:
            behavioral_repair_contract = evaluate_behavioral_repair_contract(
                plan=plan,
                task_text=" ".join(
                    str(value or "") for value in (title, description, task_prompt)
                ),
                source_materialization=source_materialization,
                # The validator owns the bounded shell-write vocabulary; the
                # contract only classifies the paths it resolves.
                additional_mutation_paths=sorted(materialized_targets),
            )
            details["behavioral_repair_contract"] = behavioral_repair_contract.to_dict()
            if not behavioral_repair_contract.passed:
                repairable.append(
                    f"{BEHAVIORAL_REPAIR_MISSING_IMPLEMENTATION_CHANGE}: the task "
                    "asks for existing behavior to be corrected and the relevant "
                    "implementation source is grounded, but every mutating "
                    "operation targets a test/verification artifact "
                    "(test_only_mutation_paths: "
                    f"{behavioral_repair_contract.test_only_mutation_paths[:5]}; "
                    "grounded_implementation_paths: "
                    f"{behavioral_repair_contract.grounded_implementation_paths[:5]})"
                )

        # P43-PRODUCT-01: a Task that explicitly asks for new or regression
        # tests needs a planned test mutation, as the Planning prompt already
        # states.  The Task 1 bootstrap contract and registered planner
        # contracts own this decision when they apply.
        requested_test_text = (
            " ".join(str(value or "") for value in (title, description))
            if description is not None
            else str(task_prompt or "")
        )
        if (
            profile != "verification"
            and stage_allows_materialization
            and task1_bootstrap_contract is None
            and planner_contract is None
            and _has_explicit_new_test_writing_intent(requested_test_text)
        ):
            requirement = explicit_test_writing_requirement(requested_test_text)
            test_mutation_paths = requirement_satisfying_test_paths(
                materialized_targets,
                requested_test_text,
                existing_paths=existing_project_files,
            )
            requested_test_deliverable = {
                "requested": True,
                "test_mutation_paths": test_mutation_paths[:20],
                "code": (
                    None
                    if test_mutation_paths
                    else "requested_test_deliverable_missing"
                ),
            }
            if requirement.new_file_required:
                requested_test_deliverable["new_file_required"] = True
            details["requested_test_deliverable"] = requested_test_deliverable
            if not test_mutation_paths:
                repairable.append(
                    (
                        "Task explicitly requested a new test file, but no plan "
                        "operation targets a new test-file path"
                        if requirement.new_file_required
                        else "Task explicitly requested regression or new tests, "
                        "but no plan operation adds or edits a test file "
                        "(use append_file, replace_in_file, or authorized "
                        "write_file on a test path)"
                    )
                )

        negative_existing_checks = cls._plan_negative_existing_file_checks(
            plan, project_dir
        )
        if negative_existing_checks:
            bad_steps = sorted(negative_existing_checks.keys())
            observations.append(
                "Plan checks that expected output files do not exist even though "
                "they are already present in the workspace "
                f"(steps: {bad_steps[:5]})"
            )
            details["negative_existing_file_checks"] = negative_existing_checks

        workflow_phase_check = cls._workflow_phase_order_violations(
            plan, workflow_profile
        )
        if workflow_phase_check:
            details["workflow_phase_sequence"] = workflow_phase_check["phase_sequence"]
            if workflow_phase_check["violating_steps"]:
                observations.append(
                    "Plan violates required workflow phase order "
                    f"for {workflow_profile} (steps: {workflow_phase_check['violating_steps'][:5]})"
                )
                details["workflow_phase_violations"] = workflow_phase_check[
                    "violating_steps"
                ]
            if workflow_phase_check["missing_phases"]:
                observations.append(
                    "Plan does not clearly cover every required workflow phase "
                    f"for {workflow_profile} (missing: {workflow_phase_check['missing_phases'][:4]})"
                )
                details["missing_workflow_phases"] = workflow_phase_check[
                    "missing_phases"
                ]

        if profile == "implementation":
            if (
                cls._task_prompt_requires_materialization(
                    task_prompt, title=title, description=description
                )
                and stage_allows_materialization
            ):
                if not materialized_targets:
                    repairable.append(
                        "Implementation task plan does not materialize any source changes"
                    )
                    details["missing_materialization_for_implementation"] = True

            package_root_violation = cls._python_package_root_contract_violation(
                plan,
                project_dir=project_dir,
                task_prompt=task_prompt,
                title=title,
                description=description,
            )
            if package_root_violation:
                repairable.append(
                    "Python implementation plan changes package roots instead of "
                    "editing the existing package imported by tests"
                )
                details["python_package_root_contract"] = package_root_violation

            # PHASE34-VIC1: a Plan must not knowingly break the verification it
            # itself specifies. Repairable rather than rejected -- it matches how
            # other recoverable contract inconsistencies are graded, keeps the
            # blast radius of a new static rule small, and still escalates to
            # rejected under high validation severity.
            verification_contradiction = cls._plan_verification_internal_contradiction(
                plan, project_dir=project_dir
            )
            if verification_contradiction:
                repairable.append(
                    "Plan mutation contradicts the verification the plan itself "
                    f"runs ({verification_contradiction['contradiction_reason']})"
                )
                details["plan_verification_internal_contradiction"] = (
                    verification_contradiction
                )

            # A Plan that runs project tests is verified by them, whatever its
            # other steps check. On the contained route the Engine adds every test
            # run it can derive, so a gap that is left is no defect of the edits:
            # Completion holds such a change for review. Elsewhere only the Plan
            # can name a check, and each gap is a defect.
            from app.services.orchestration.execution.sandbox_gateway import (
                sandbox_c2_mode_enabled,
            )

            contained = project_dir is not None and sandbox_c2_mode_enabled()
            verification_enforced = not contained
            verification_findings = (
                repairable
                if verification_enforced
                else (
                    observations
                    if _plan_runs_project_tests(plan, project_dir)
                    else warnings
                )
            )
            missing_verification_steps = cls._plan_missing_verification_steps(plan)
            if missing_verification_steps:
                verification_findings.append(
                    "Plan is missing verification commands for implementation-heavy work "
                    f"(steps: {missing_verification_steps[:5]})"
                )
                details["missing_verification_steps"] = missing_verification_steps

            weak_verification_steps = [
                step.get("step_number")
                for step in plan
                if step.get("step_number") not in missing_verification_steps
                and not cls._step_is_readonly_inspection(step)
                and str(step.get("verification") or "").strip()
                and cls._verification_is_weak(step.get("verification"))
            ]
            if weak_verification_steps:
                verification_findings.append(
                    "Plan uses weak verification for implementation-heavy work "
                    f"(steps: {weak_verification_steps[:5]})"
                )
                details["weak_verification_steps"] = weak_verification_steps
                details["verification_command_quality"] = [
                    {
                        "step_number": step.get("step_number"),
                        "command_quality": classify_verification_command(
                            step.get("verification")
                        ),
                    }
                    for step in plan
                    if step.get("step_number") in weak_verification_steps
                ]

            if cls._plan_contains_placeholder_intent(plan, task_prompt):
                repairable.append(
                    "Plan appears to generate placeholder or stub implementations"
                )
                details["placeholder_only_implementation"] = True
                placeholder_source_ops = cls._plan_placeholder_source_write_ops(
                    plan, task_prompt
                )
                if placeholder_source_ops:
                    details["placeholder_source_write_ops"] = placeholder_source_ops[:5]
            frontend_wrong_stack_files = cls._frontend_wrong_stack_materializations(
                plan,
                workflow_profile,
            )
            if frontend_wrong_stack_files:
                observations.append(
                    "Frontend-only plan materializes non-frontend or extensionless source files "
                    f"(files: {frontend_wrong_stack_files[:5]})"
                )
                details["frontend_wrong_stack_materializations"] = (
                    frontend_wrong_stack_files[:20]
                )
            undefined_js_identifier_files = (
                cls._plan_writes_obvious_undefined_js_identifiers(plan)
            )
            if undefined_js_identifier_files:
                repairable.append(
                    "Plan writes JavaScript/TypeScript functions with obvious "
                    "undefined return identifiers "
                    f"(files: {undefined_js_identifier_files[:5]})"
                )
                details["undefined_js_identifier_materializations"] = (
                    undefined_js_identifier_files[:20]
                )
            import_time_parse_args_files = (
                cls._plan_writes_import_time_python_parse_args(plan, project_dir)
            )
            if import_time_parse_args_files:
                observations.append(
                    "Plan writes Python CLI argument parsing that runs at import time "
                    f"(files: {import_time_parse_args_files[:5]})"
                )
                details["import_time_parse_args_materializations"] = (
                    import_time_parse_args_files[:20]
                )
            physical_src_import_files = cls._plan_writes_physical_src_python_imports(
                plan, project_dir
            )
            if physical_src_import_files:
                repairable.append(
                    "Plan writes Python imports using the physical `src.` prefix in "
                    "a src-layout project; use the package import, not the physical "
                    f"src prefix (files: {physical_src_import_files[:5]})"
                )
                details["physical_src_import_materializations"] = (
                    physical_src_import_files[:20]
                )
                details["physical_src_import_details"] = (
                    cls._plan_physical_src_python_import_details(plan, project_dir)[:10]
                )
        elif profile == "verification":
            mutated_source_assets = cls._verification_plan_mutates_app_source_assets(
                plan, project_dir
            )
            if mutated_source_assets:
                repairable.append(
                    "Verification/review plan mutates app source assets instead "
                    "of only verifying the current workspace "
                    f"(files: {mutated_source_assets[:5]})"
                )
                details["verification_profile_mutated_source_assets"] = (
                    mutated_source_assets[:20]
                )
            missing_workspace_files = cls._verification_plan_missing_workspace_files(
                plan,
                project_dir,
                include_expected_files=(
                    workflow_stage not in READ_ONLY_WORKFLOW_STAGES
                    or not workflow_stage_was_provided
                ),
            )
            if missing_workspace_files:
                repairable.append(
                    "Verification/review plan references source files that do not exist in the current workspace "
                    f"(files: {missing_workspace_files[:5]})"
                )
                details["missing_workspace_expected_files"] = missing_workspace_files[
                    :20
                ]
            created_source_assets = cls._verification_plan_creates_new_source_assets(
                plan, project_dir
            )
            if created_source_assets:
                repairable.append(
                    "Verification/review plan creates new app source assets instead "
                    "of verifying the current workspace "
                    f"(files: {created_source_assets[:5]})"
                )
                details["verification_profile_created_source_assets"] = (
                    created_source_assets[:20]
                )

        if cls._plan_contains_stack_conflict(plan, task_prompt):
            observations.append(
                "Plan mixes inconsistent implementation stacks for one task"
            )
            details["stack_conflict"] = True

        if observations:
            details["observations"] = observations
        semantic_violation_codes: List[str] = []
        if non_runnable_steps:
            semantic_violation_codes.append("non_runnable_command")
        if nested_workspace_steps or nested_project_root_steps:
            semantic_violation_codes.append("nested_project_folder_command")
        if verification_enforced and details.get("missing_verification_steps"):
            semantic_violation_codes.append("missing_verification_command")
        if verification_enforced and details.get("weak_verification_steps"):
            semantic_violation_codes.append("weak_verification")
            weak_quality_values = {
                str(entry.get("command_quality") or "")
                for entry in details.get("verification_command_quality", [])
            }
            if "insufficient" in weak_quality_values:
                semantic_violation_codes.append("command_quality_insufficient")
            if "smoke_only" in weak_quality_values:
                semantic_violation_codes.append("command_quality_smoke_only")
        if details.get("malformed_shell_quoting_steps"):
            semantic_violation_codes.append("malformed_shell_quoting")
        if details.get("verification_profile_mutated_source_assets"):
            semantic_violation_codes.append("verification_mutates_source_assets")
        if details.get("fake_verification_artifact_steps"):
            semantic_violation_codes.append("fake_verification_artifact")
        if details.get("unmaterialized_expected_files"):
            semantic_violation_codes.append("unmaterialized_expected_files")
        if details.get("expected_source_file_not_materialized"):
            semantic_violation_codes.append("expected_source_file_not_materialized")
        if details.get("physical_src_import_materializations"):
            semantic_violation_codes.append("physical_src_import")
        if details.get("empty_replace_old_text_steps"):
            semantic_violation_codes.append("empty_replace_old_text")
        if details.get("incompatible_same_path_mutation_sequence"):
            semantic_violation_codes.append("incompatible_same_path_mutation_sequence")
        if details.get("undefined_python_names"):
            semantic_violation_codes.append("undefined_python_names")
        if details.get("python_source_syntax_invalid"):
            semantic_violation_codes.append("python_source_syntax_invalid")
        if task1_bootstrap_contract and task1_bootstrap_contract.violation_codes:
            semantic_violation_codes.extend(task1_bootstrap_contract.violation_codes)
        if behavioral_repair_contract and behavioral_repair_contract.violation_codes:
            semantic_violation_codes.extend(behavioral_repair_contract.violation_codes)
        if semantic_violation_codes:
            details["semantic_violation_codes"] = list(
                dict.fromkeys(semantic_violation_codes)
            )

        status = cls._select_status(
            warnings=warnings,
            repairable=repairable,
            rejected=rejected,
            severity=validation_severity,
            stage="plan",
        )
        # Phase 33C-3: the Plan requests scope; the validator grants it.  The
        # authority is minted only once the plan is authoritative enough to
        # enter Execution, and is frozen as evidence beside — never instead of —
        # the source-materialization record it was derived from.
        if status in ACCEPTED_PLAN_STATUSES:
            if source_materialization is None:
                details["accepted_path_authority_unavailable"] = (
                    "source_materialization_absent"
                )
            else:
                try:
                    authority, undeclarable_paths = build_accepted_path_authority(
                        plan=accepted_plan,
                        source_materialization=source_materialization,
                        task_explicit_scope_paths=scope_paths,
                        creation_requested_paths=_plan_creation_authorized_paths(
                            accepted_plan
                        ),
                        accepted_creation_paths=accepted_creation_paths,
                        accepted_existing_mutation_paths=accepted_existing_mutation_paths,
                        existing_source_hashes=_observed_mutation_source_hashes(
                            accepted_plan, source_materialization
                        ),
                        deletion_authorized_paths=deletion_declaration.authorized,
                    )
                except PathAuthorityError as exc:
                    # A contradictory grant set is not downgraded to a warning
                    # and is never silently omitted: an accepted plan without a
                    # valid authority is not a valid accepted plan.
                    rejected.append(
                        "accepted_path_authority_construction_failed: " f"{exc.code}"
                    )
                    details["accepted_path_authority_error"] = {
                        "code": exc.code,
                        "message": str(exc),
                    }
                    status = cls._select_status(
                        warnings=warnings,
                        repairable=repairable,
                        rejected=rejected,
                        severity=validation_severity,
                        stage="plan",
                    )
                else:
                    details["accepted_path_authority"] = authority.to_dict()
                    if undeclarable_paths:
                        details["accepted_path_authority_undeclarable_paths"] = list(
                            undeclarable_paths[:20]
                        )
        if (
            repairable
            and not rejected
            and all(item.startswith(OPERATION_SCOPED_REASONS) for item in repairable)
            and cls._select_status(
                warnings=warnings,
                repairable=[],
                rejected=[],
                severity=validation_severity,
                stage="plan",
            )
            in ACCEPTED_PLAN_STATUSES
        ):
            # Correcting the operations in ``source_operation_findings`` is all
            # this Plan needs; the operation-level repair route may take it.
            details["operation_scoped_rejection"] = True
        details = cls._with_validator_rule_ids(stage="plan", details=details)
        verdict = ValidationVerdict(
            stage="plan",
            status=status,
            profile=profile,
            reasons=cls._ordered_reasons(
                warnings=warnings, repairable=repairable, rejected=rejected
            ),
            details=details,
        )
        if verdict.rejected:
            return PlanRejected(verdict=verdict)
        if verdict.repairable:
            return PlanRepairRequired(verdict=verdict)
        return PlanAccepted(verdict=verdict)

    @classmethod
    def validate_step_success(
        cls,
        *,
        project_dir: Path,
        step: Dict[str, Any],
        step_output: str,
        missing_expected_files: List[str],
        tool_failures: List[str],
        validation_profile: str,
        reported_changed_files: Optional[List[str]] = None,
        relaxed_mode: bool = False,
        validation_severity: str = "standard",
        change_set: Optional[Dict[str, Any]] = None,
    ) -> ValidationVerdict:
        warnings: List[str] = []
        repairable: List[str] = []
        rejected: List[str] = []
        details: Dict[str, Any] = {}

        if missing_expected_files:
            repairable.append(
                f"Expected files are missing: {', '.join(missing_expected_files[:6])}"
            )
            details["missing_expected_files"] = missing_expected_files[:20]

        if tool_failures:
            repairable.append(
                "Task logs contain tool failures during the successful step window"
            )
            details["tool_failures"] = tool_failures[:10]

        if (
            not relaxed_mode
            and validation_profile == "implementation"
            and cls._verification_is_weak(step.get("verification"))
        ):
            warnings.append(
                "Step verification is too weak for implementation-heavy work"
            )

        candidate_files = cls._iter_candidate_files(
            project_dir,
            step.get("expected_files", []) or [],
        )
        materialized_files = [
            str(path.relative_to(project_dir)) for path in candidate_files
        ]
        reported_changed_files = [
            str(path).strip()
            for path in (reported_changed_files or [])
            if str(path).strip()
        ]
        delete_targets = {
            str(op.get("path", "")).strip().lstrip("./")
            for op in (step.get("ops") or [])
            if isinstance(op, dict)
            and str(op.get("op", "")).strip() == "delete_file"
            and str(op.get("path", "")).strip()
        }
        reported_changed_file_set = {
            str(path).strip().lstrip("./") for path in reported_changed_files
        }
        materialized_file_set = {
            str(path).strip().lstrip("./") for path in materialized_files
        }
        delete_materialized_files = {
            path
            for path in reported_changed_file_set
            if path in delete_targets and not (project_dir / path).exists()
        }
        if reported_changed_files and materialized_files:
            if not (
                (reported_changed_file_set & materialized_file_set)
                | delete_materialized_files
            ):
                repairable.append(
                    "Step reported file changes but none materialized in the expected workspace"
                )
                details["reported_changed_files"] = reported_changed_files[:20]
                details["materialized_files"] = materialized_files[:20]
                if delete_targets:
                    details["delete_targets"] = sorted(delete_targets)[:20]
        if validation_profile == "implementation":
            placeholder_repairable, placeholder_rejected = (
                cls._candidate_placeholder_issues(
                    candidate_files, project_dir, change_set, details
                )
            )
            repairable.extend(placeholder_repairable[:6])
            rejected.extend(placeholder_rejected[:6])

        integrity_findings = scan_test_file_changes(
            materialized_files, project_dir, change_set
        )
        if integrity_findings:
            serialized_findings = [
                finding.to_dict() for finding in integrity_findings[:20]
            ]
            details["test_integrity_findings"] = serialized_findings
            for finding in integrity_findings:
                message = finding.describe(project_dir)
                if finding.severity == "error":
                    repairable.append(message)
                else:
                    warnings.append(message)

        details = cls._with_validator_rule_ids(
            stage="step_completion",
            details=details | {"step_output_preview": step_output[:240]},
        )
        return ValidationVerdict(
            stage="step_completion",
            status=cls._select_status(
                warnings=warnings,
                repairable=repairable,
                rejected=rejected,
                severity=validation_severity,
                stage="step_completion",
            ),
            profile=validation_profile,
            reasons=cls._ordered_reasons(
                warnings=warnings, repairable=repairable, rejected=rejected
            ),
            details=details,
        )

    @classmethod
    def validate_task_completion(
        cls,
        *,
        project_dir: Path,
        plan: List[Dict[str, Any]],
        task_prompt: str,
        execution_profile: str,
        acceptance_task_prompt: Optional[str] = None,
        acceptance_authority_status: Optional[str] = None,
        workspace_consistency: Optional[Dict[str, Any]] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        relaxed_mode: bool = False,
        completion_evidence: Optional[Dict[str, Any]] = None,
        validation_severity: str = "standard",
        workflow_stage: Optional[str] = None,
        is_first_ordered_task: bool = False,
        accepted_path_authority: Any = None,
        accepted_path_authority_error: Optional[Mapping[str, Any]] = None,
        require_accepted_path_authority: bool = False,
    ) -> ValidationVerdict:
        profile = cls.infer_validation_profile(
            task_prompt, execution_profile, title=title, description=description
        )
        if workflow_stage in READ_ONLY_WORKFLOW_STAGES:
            profile = "verification"
        completion_evidence = completion_evidence or {}
        if completion_evidence.get("candidate_delta_required") and not isinstance(
            completion_evidence.get("change_set"), dict
        ):
            finding = CandidateFinding(
                rule_id="candidate_delta_unavailable",
                source="change_set",
                category="infrastructure",
                severity="error",
                attribution="unknown",
                repairable=False,
                message="Trustworthy candidate delta is unavailable",
                evidence={"change_set_present": False},
            )
            return ValidationVerdict(
                stage="task_completion",
                status="unknown",
                profile=profile,
                reasons=[finding.message],
                details={
                    "validated_files": [],
                    "validator_rule_ids": [finding.rule_id],
                    "evidence_failure": True,
                },
                findings=[finding],
            )
        bootstrap_contract = build_task1_bootstrap_contract(
            plan=plan,
            task_prompt=" ".join(
                str(value or "") for value in (title, description, task_prompt)
            ),
            existing_files={
                str(path.relative_to(project_dir))
                for path in project_dir.rglob("*")
                if path.is_file()
            },
        )
        bootstrap_task_type = bootstrap_contract.bootstrap_task_type
        artifact_only_completion = (
            bootstrap_task_type == BootstrapTaskType.ARTIFACT_ONLY
            and profile in {"implementation", "integration"}
        )
        expected_core_files = list(
            dict.fromkeys(
                cls._core_expected_files(plan)
                + cls._source_path_mentions(title, description, task_prompt)
            )
        )
        expected_core_files = cls._resolve_existing_static_site_mentions(
            project_dir,
            expected_core_files,
            title,
            description,
            task_prompt,
        )
        # P50-CORE-20-R1: a file the operator declared for deletion is not a
        # core file that must exist (the required-deletion check below owns it).
        declared_deletions = operator_deletion_declaration(description).authorized
        expected_core_files = [
            path_text
            for path_text in expected_core_files
            if strip_current_directory_prefix(path_text) not in declared_deletions
        ]
        candidate_files = cls._iter_candidate_files(project_dir, expected_core_files)
        nested_matches = cls._find_nested_expected_file_matches(
            project_dir, expected_core_files
        )

        missing_core = [
            path_text
            for path_text in expected_core_files
            if not (project_dir / path_text).resolve().exists()
        ]
        warnings: List[str] = []
        repairable: List[str] = []
        rejected: List[str] = []
        details: Dict[str, Any] = {
            "expected_core_files": expected_core_files[:20],
            "validated_files": [
                str(path.relative_to(project_dir)) for path in candidate_files[:20]
            ],
        }
        workspace_summary = cls._workspace_materialization_summary(project_dir)
        details["workspace_materialization"] = workspace_summary
        reported_changed_files = [
            str(path).strip()
            for path in (completion_evidence.get("reported_changed_files") or [])
            if str(path).strip()
        ]
        mutation_completion = cls._mutation_completion_evidence(
            project_dir=project_dir,
            plan=plan,
            task_prompt=task_prompt,
            reported_changed_files=reported_changed_files,
            title=title,
            description=description,
        )
        contract = {
            "execution_profile": execution_profile,
            "validation_profile": profile,
            "summary_generated": bool(completion_evidence.get("summary_generated")),
            "execution_results_count": int(
                completion_evidence.get("execution_results_count") or 0
            ),
            "requires_source_outputs": profile in {"implementation", "integration"},
            "bootstrap_task_type": str(bootstrap_task_type),
            "artifact_only_completion": artifact_only_completion,
        }
        details["completion_contract"] = contract
        details["bootstrap_task_classification"] = {
            "bootstrap_task_type": str(bootstrap_task_type),
            "classification_evidence": dict(bootstrap_contract.classification_evidence),
            "required_artifacts": list(bootstrap_contract.required_artifacts),
            "required_source_files": list(bootstrap_contract.required_source_files),
            "minimum_artifact_evidence": bootstrap_contract.minimum_artifact_evidence,
            "minimum_implementation_evidence": (
                bootstrap_contract.minimum_implementation_evidence
            ),
        }
        details["mutation_completion"] = mutation_completion
        command_quality_rank = {
            "missing": 0,
            "insufficient": 1,
            "smoke_only": 2,
            "behavioral": 3,
            "regression_test": 4,
        }
        command_quality_by_step: List[Dict[str, Any]] = []
        # GR9: a step's verification applies to the Candidate only when no
        # later Plan step mutated the workspace before Candidate capture.
        plan_steps = list(plan or [])
        step_mutation_flags = _plan_step_mutation_flags(
            plan_steps, completion_evidence.get("step_changed_files")
        )
        for index, step in enumerate(plan_steps):
            command = str(step.get("verification") or "").strip()
            quality = classify_verification_command(command)
            later_mutations = [
                plan_steps[later].get("step_number")
                for later in range(index + 1, len(plan_steps))
                if step_mutation_flags[later]
            ]
            command_quality_by_step.append(
                {
                    "step_number": step.get("step_number"),
                    "command": command,
                    "command_quality": quality,
                    "applies_to_candidate": not later_mutations,
                    "invalidated_by_step": (
                        later_mutations[-1] if later_mutations else None
                    ),
                }
            )
        completion_verification_command = str(
            completion_evidence.get("completion_verification_command")
            or completion_evidence.get("verification_command")
            or ""
        ).strip()
        if completion_verification_command:
            command_quality_by_step.append(
                {
                    "step_number": None,
                    "source": "completion_verification",
                    "command": completion_verification_command,
                    "command_quality": classify_verification_command(
                        completion_verification_command
                    ),
                    "applies_to_candidate": True,
                    "invalidated_by_step": None,
                }
            )
        best_command_quality = max(
            (entry["command_quality"] for entry in command_quality_by_step),
            key=lambda quality: command_quality_rank.get(str(quality), 0),
            default="missing",
        )
        # GR9: raw quality stays the historical best-declared quality;
        # sufficiency is judged only from verification that applies to the
        # Candidate.
        applicable_command_quality = max(
            (
                entry["command_quality"]
                for entry in command_quality_by_step
                if entry["applies_to_candidate"]
            ),
            key=lambda quality: command_quality_rank.get(str(quality), 0),
            default="missing",
        )
        verification_invalidated_by_later_mutation = command_quality_rank.get(
            applicable_command_quality, 0
        ) < command_quality_rank.get(best_command_quality, 0)
        repair_keyword_match = cls.repair_requires_independent_evidence(
            task_prompt, title=title, description=description
        )
        explicit_repair_intent = cls.has_explicit_repair_intent(
            "", title=title, description=description
        )
        change_set = completion_evidence.get("change_set")
        integrity_findings = (
            check_test_preservation(change_set, project_dir, reported_changed_files)
            if isinstance(change_set, dict)
            else scan_test_file_changes(reported_changed_files, project_dir)
        )
        # A successful mutation operation is not evidence of a delivered
        # implementation. The baseline-aware Change Set is the authority for
        # effective changes; an already-satisfied requirement needs separate
        # task-grounded evidence, which this contract does not currently carry.
        effective_change_count: Optional[int] = None
        if isinstance(change_set, dict):
            if "changed_count" in change_set:
                effective_change_count = int(change_set.get("changed_count") or 0)
            elif any(
                key in change_set
                for key in ("added_files", "modified_files", "deleted_files")
            ):
                # Partial projections without the producer's count: derive
                # the count from the effective path lists, never assume zero.
                effective_change_count = len(
                    {
                        str(path)
                        for key in ("added_files", "modified_files", "deleted_files")
                        for path in (change_set.get(key) or [])
                    }
                )
        if (
            profile == "implementation"
            and not artifact_only_completion
            and effective_change_count == 0
        ):
            rejected.append(
                "No effective implementation change was produced relative to the baseline"
            )
            details["effective_change_count"] = 0
        # Authority from the Task instead of a Plan: permission to change a file
        # says nothing about whether it was or should be changed.
        task_scoped = isinstance(accepted_path_authority, TaskScopeAuthority)
        observed_scope: tuple[str, ...] = ()
        authorized_scope: tuple[str, ...] = ()
        verification_scope: tuple[str, ...] = ()
        authority_scope_violation: Optional[CandidateFinding] = None
        authority_invariant_failure: Optional[CandidateFinding] = None
        if isinstance(change_set, dict):
            observed_scope = candidate_observed_paths(change_set)
            details["candidate_observed_paths"] = list(observed_scope)
            details["observed_scope"] = list(observed_scope)
            if accepted_path_authority is not None:
                authorized_scope = _apa_mutation_scope(accepted_path_authority)
                # Mutable APA grants are the deterministic expected-mutation
                # boundary.  Read-only source grants are intentionally absent.
                verification_scope = (
                    observed_scope
                    if task_scoped
                    else _candidate_verification_scope(authorized_scope, observed_scope)
                )
                details["accepted_path_authority_identity"] = (
                    accepted_path_authority.authority_identity
                )
                # A Task scope is every file of the project, on its own record.
                details["authorized_scope"] = (
                    [] if task_scoped else list(authorized_scope)
                )
                details["verification_scope"] = list(verification_scope)
                if not task_scoped:
                    details["missing_authorized_paths"] = sorted(
                        set(authorized_scope).difference(observed_scope)
                    )
                try:
                    if (
                        bool(plan)
                        if task_scoped
                        else accepted_plan_identity(plan)
                        != accepted_path_authority.accepted_plan_identity
                    ):
                        authority_invariant_failure = CandidateFinding(
                            rule_id="candidate_authority_plan_identity_mismatch",
                            source="accepted_path_authority",
                            category="scope",
                            severity="error",
                            attribution="unknown",
                            repairable=False,
                            message=(
                                "Candidate Validator received an authority for a "
                                "different accepted Plan"
                            ),
                        )
                except PathAuthorityError as exc:
                    authority_invariant_failure = CandidateFinding(
                        rule_id="candidate_authority_plan_identity_invalid",
                        source="accepted_path_authority",
                        category="scope",
                        severity="error",
                        attribution="unknown",
                        repairable=False,
                        message=f"Accepted Plan identity is invalid: {exc.code}",
                    )
                unauthorized_observed = sorted(
                    set(observed_scope).difference(authorized_scope)
                )
                if task_scoped:
                    # Also the kind of change: a file that may be edited may not
                    # be deleted. A Plan's operations settle that earlier.
                    details["authority_violations"] = list(
                        publication_scope_violations(
                            accepted_path_authority,
                            added_paths=change_set.get("added_files") or [],
                            modified_paths=change_set.get("modified_files") or [],
                            deleted_paths=change_set.get("deleted_files") or [],
                        )
                    )[:20]
                    unauthorized_observed = sorted(
                        {item["path"] for item in details["authority_violations"]}
                    )
                if unauthorized_observed:
                    details["candidate_authority_invariant_failed"] = True
                    details["candidate_authority_invariant_role"] = (
                        "defensive_consistency_assertion"
                    )
                    authority_scope_violation = CandidateFinding(
                        rule_id="candidate_observed_scope_outside_accepted_authority",
                        source="accepted_path_authority",
                        category="scope",
                        severity="error",
                        attribution="unknown",
                        repairable=False,
                        message=(
                            "Candidate observed paths are outside the accepted "
                            "mutation authority: "
                            + ", ".join(unauthorized_observed[:10])
                        ),
                        evidence={
                            "observed_scope": list(observed_scope),
                            "authorized_scope": details["authorized_scope"],
                            "unauthorized_observed_paths": unauthorized_observed[:20],
                            "enforcement_owner": "execution",
                            "validator_role": "defensive_invariant_check",
                        },
                    )
            elif require_accepted_path_authority:
                details["candidate_authority_invariant_failed"] = True
                authority_invariant_failure = CandidateFinding(
                    rule_id="candidate_accepted_path_authority_missing",
                    source="accepted_path_authority",
                    category="scope",
                    severity="error",
                    attribution="unknown",
                    repairable=False,
                    message="Candidate Validator could not load the accepted Path Authority",
                    evidence=dict(accepted_path_authority_error or {}),
                )
        else:
            change_set = None
            if require_accepted_path_authority and accepted_path_authority is None:
                details["candidate_authority_invariant_failed"] = True
                authority_invariant_failure = CandidateFinding(
                    rule_id="candidate_accepted_path_authority_missing",
                    source="accepted_path_authority",
                    category="scope",
                    severity="error",
                    attribution="unknown",
                    repairable=False,
                    message="Candidate Validator could not load the accepted Path Authority",
                    evidence=dict(accepted_path_authority_error or {}),
                )
        if authority_scope_violation is not None:
            rejected.append(authority_scope_violation.message)
        if authority_invariant_failure is not None:
            details["candidate_authority_invariant_failed"] = True
            rejected.append(authority_invariant_failure.message)
        if accepted_path_authority is not None and not isinstance(change_set, dict):
            authorized_scope = _apa_mutation_scope(accepted_path_authority)
            verification_scope = _candidate_verification_scope(
                authorized_scope, observed_scope
            )
            details["accepted_path_authority_identity"] = (
                accepted_path_authority.authority_identity
            )
            details["authorized_scope"] = list(authorized_scope)
            details["verification_scope"] = list(verification_scope)
        candidate_checks = None
        if completion_evidence.get("run_candidate_checks") and change_set is not None:
            candidate_checks = validate_candidate_delta(
                project_dir=project_dir,
                change_set=change_set,
                plan=plan,
                task_prompt=task_prompt,
                acceptance_task_prompt=acceptance_task_prompt,
                acceptance_authority_status=acceptance_authority_status,
                include_static_checks=bool(
                    completion_evidence.get("include_static_checks", True)
                ),
                allow_broad_fallback=bool(
                    completion_evidence.get("allow_broad_verification_fallback", False)
                ),
                observed_scope=observed_scope,
                verification_scope=(
                    verification_scope
                    if accepted_path_authority is not None
                    else observed_scope
                ),
                task_acceptance_enabled=bool(
                    completion_evidence.get("run_task_acceptance_checks", False)
                ),
                results_cache=completion_evidence.get("candidate_results_cache"),
                always_reviewed=task_scoped,
                earlier_failures=completion_evidence.get("earlier_failures") or (),
            )
        if task_scoped:
            # No Plan declares a check. What ran on this candidate and passed is
            # the evidence; anything else is none.
            focused = getattr(candidate_checks, "focused_pytest_result", None)
            best_command_quality = applicable_command_quality = (
                classify_verification_command(focused["command"])
                if focused and focused["returncode"] == 0
                else "missing"
            )
        pre_existing_tests = pre_existing_python_test_files(project_dir, change_set)
        pre_existing_sources = pre_existing_source_files(project_dir, change_set)
        has_independent_regression_test = (
            applicable_command_quality == "regression_test" and bool(pre_existing_tests)
        )
        added_files = {
            str(path).replace("\\", "/").lstrip("./")
            for path in ((change_set or {}).get("added_files") or [])
        }
        required_bootstrap_files = set(bootstrap_contract.required_source_files) | set(
            bootstrap_contract.required_test_files
        )
        fresh_bootstrap_generated_test_evidence = bool(
            repair_keyword_match
            # Explicit repair intent normally demands independent pre-existing
            # evidence — unless the workspace contained no source at all, in
            # which case the demanded evidence cannot exist: the first-task
            # bootstrap materialized both the implementation and its tests
            # from scratch, and those are the only obtainable evidence. Any
            # pre-existing source file keeps the strict requirement.
            and (not explicit_repair_intent or not pre_existing_sources)
            and is_first_ordered_task
            and bootstrap_task_type
            in {BootstrapTaskType.SOURCE_CODE, BootstrapTaskType.MIXED}
            and bootstrap_contract.minimum_implementation_evidence
            and bootstrap_contract.required_source_files
            and bootstrap_contract.required_test_files
            and not pre_existing_tests
            and required_bootstrap_files.issubset(added_files)
            and best_command_quality == "regression_test"
        )
        # P46D-05-R2: "do not fix the code" is not repair work.  The captured
        # Candidate decides: a review that delivers only its report has no
        # behavior to verify, unless the Task asks for a check to be run.
        report_only_review = (
            isinstance(change_set, dict)
            and not change_set.get("deleted_files")
            and bool(observed_scope)
            and (
                workflow_stage
                or ("review" if execution_profile == "review_only" else None)
            )
            == "review"
            and all(
                _read_only_stage_allows_report_write("review", "write_file", path)
                for path in observed_scope
            )
            and not any(
                _REQUESTED_CHECK_RE.search(str(text or ""))
                for text in (task_prompt, title, description)
            )
        )
        requires_independent_evidence = bool(
            repair_keyword_match
            and not fresh_bootstrap_generated_test_evidence
            and not report_only_review
        )
        # PHASE36-MAINT-VSA: the Candidate's own changed paths (the Change Set
        # when present, otherwise the reported files) decide whether a
        # mutation-capable task changed Product source.
        candidate_paths = (
            observed_scope
            if isinstance(change_set, dict)
            else tuple(
                # Keep leading dots: ``.agent/`` must stay orchestration-internal.
                path.removesuffix(" (deleted)").strip().removeprefix("./")
                for path in reported_changed_files
            )
        )
        source_mutation_paths = sorted(
            {
                path
                for path in candidate_paths
                if is_product_source_path(path, project_dir)
                and not is_orchestration_internal_path(path)
            }
        )
        candidate_source_mutation = profile != "verification" and bool(
            source_mutation_paths
        )
        integrity_payload = [finding.to_dict() for finding in integrity_findings]
        integrity_blockers = [
            finding
            for finding in integrity_findings
            if finding.severity == "error" and finding.confidence == "high"
        ]
        if task_scoped:
            # The operator's own declaration covers deleting a test file.
            declared = operator_deletion_declaration(description).authorized
            integrity_blockers = [
                finding
                for finding in integrity_blockers
                if finding.path not in declared
                or finding.path not in (change_set or {}).get("deleted_files", ())
            ]
        verification_insufficient = False
        semantic_violation_codes: List[str] = []
        if best_command_quality == "missing":
            semantic_violation_codes.append("command_quality_missing")
        elif best_command_quality == "insufficient":
            semantic_violation_codes.append("command_quality_insufficient")
        elif best_command_quality == "smoke_only":
            semantic_violation_codes.append("command_quality_smoke_only")
        semantic_violation_codes.extend(
            sorted({finding.code for finding in integrity_findings})
        )
        if integrity_blockers:
            semantic_violation_codes.append("test_preservation_violation")
        details["validation_evidence"] = {
            "command_quality": best_command_quality,
            "applicable_command_quality": applicable_command_quality,
            "verification_invalidated_by_later_mutation": (
                verification_invalidated_by_later_mutation
            ),
            "command_quality_by_step": command_quality_by_step[:20],
            "integrity_findings": integrity_payload[:50],
            "semantic_violation_codes": sorted(set(semantic_violation_codes)),
            "repair_keyword_match": repair_keyword_match,
            "explicit_repair_intent": explicit_repair_intent,
            "is_first_ordered_task": is_first_ordered_task,
            "fresh_bootstrap_generated_test_evidence": (
                fresh_bootstrap_generated_test_evidence
            ),
            "report_only_review": report_only_review,
            "requires_independent_evidence": requires_independent_evidence,
            "candidate_source_mutation": candidate_source_mutation,
            "source_mutation_paths": source_mutation_paths[:20],
            "pre_existing_test_files": pre_existing_tests[:20],
            "pre_existing_source_files": pre_existing_sources[:20],
            "has_independent_regression_test": has_independent_regression_test,
            "verification_insufficient": False,
        }
        # P50-CORE-20-R1: a "Delete:" declaration is a deterministic
        # obligation; a candidate that does not delete the file is not done.
        if isinstance(change_set, dict):
            candidate_deletions = {
                strip_current_directory_prefix(str(path).replace("\\", "/"))
                for path in change_set.get("deleted_files") or []
            }
            missing_deletions = sorted(
                operator_deletion_declaration(description).required
                - candidate_deletions
            )
            if missing_deletions:
                details["required_deletion_not_in_candidate"] = missing_deletions[:20]
                rejected.append(
                    "required_deletion_not_in_candidate: the Task's Delete: "
                    f"declaration requires deleting {missing_deletions[:8]}"
                )
        if not contract["summary_generated"]:
            rejected.append("Completion contract requires a generated task summary")
        if (
            contract["requires_source_outputs"]
            and contract["execution_results_count"] <= 0
        ):
            rejected.append(
                "Completion contract requires at least one recorded execution result"
            )
        if (
            artifact_only_completion
            and not bootstrap_contract.minimum_artifact_evidence
        ):
            rejected.append("Artifact completion lacks substantive artifact evidence")
        if requires_independent_evidence:
            if applicable_command_quality in {"missing", "insufficient"}:
                # Missing evidence says nothing against the change. It is held
                # for review and never published without one.
                verification_insufficient = True
                warnings.append(
                    "Repair task verification is insufficient: verification ran only before a later mutation of the Candidate"
                    if verification_invalidated_by_later_mutation
                    else "Repair task verification is insufficient: no meaningful independent verification command ran"
                )
            elif applicable_command_quality == "smoke_only":
                verification_insufficient = True
                warnings.append(
                    "Repair task verification is smoke-only; independent behavioral evidence is weak"
                )
            elif (
                applicable_command_quality == "regression_test"
                and not has_independent_regression_test
            ):
                verification_insufficient = True
                warnings.append(
                    "Repair task verification is insufficient: regression tests appear to be newly generated without pre-existing test coverage"
                )
            if integrity_blockers:
                verification_insufficient = True
                for finding in integrity_blockers[:5]:
                    rejected.append(
                        f"Verification integrity blocker: {finding.message}"
                    )
        elif integrity_blockers:
            for finding in integrity_blockers[:5]:
                # A test file that is gone without the operator's declaration.
                if task_scoped and finding.code == "test_weakened_or_removed":
                    rejected.append(
                        f"Verification integrity blocker: {finding.message}"
                    )
                else:
                    warnings.append(
                        f"Verification integrity warning: {finding.message}"
                    )
        # PHASE36-MAINT-VSA: minimum evidence floor.  Source mutation without
        # applicable verification may complete but must not auto-promote.
        # Smoke-only stays governed by the repair class above (Phase 10L).
        if (
            candidate_source_mutation
            and not verification_insufficient
            and applicable_command_quality in {"missing", "insufficient"}
        ):
            verification_insufficient = True
            warnings.append(
                "Source mutation verification is insufficient: no meaningful "
                "verification applies to the Candidate"
            )
        details["validation_evidence"][
            "verification_insufficient"
        ] = verification_insufficient

        if missing_core:
            repairable.append(
                f"Core implementation files are missing: {', '.join(missing_core[:6])}"
            )
            details["missing_core_files"] = missing_core[:20]

        if reported_changed_files:
            materialized_reported_files = [
                cls._normalize_reported_changed_file(path_text)
                for path_text in reported_changed_files
                if (project_dir / cls._normalize_reported_changed_file(path_text))
                .resolve()
                .is_file()
            ]
            details["materialized_reported_files"] = materialized_reported_files[:20]
        else:
            materialized_reported_files = []

        if (
            reported_changed_files
            and candidate_files
            and not materialized_reported_files
        ):
            materialized_files = [
                str(path.relative_to(project_dir)) for path in candidate_files
            ]
            if not set(reported_changed_files) & set(materialized_files):
                repairable.append(
                    "Completion evidence reported changed files, but none materialized in the canonical workspace"
                )
                details["reported_changed_files"] = reported_changed_files[:20]
                details["materialized_files"] = materialized_files[:20]

        if nested_matches:
            details["nested_expected_file_matches"] = {
                key: value[:10] for key, value in nested_matches.items()
            }
            dominant_root = max(
                nested_matches.items(),
                key=lambda item: len(item[1]),
                default=(None, []),
            )[0]
            if dominant_root:
                if relaxed_mode:
                    warnings.append(
                        "Implementation appears to have been generated inside nested folder "
                        f"`{dominant_root}/` instead of the task workspace root"
                    )
                else:
                    repairable.append(
                        "Implementation appears to have been generated inside nested folder "
                        f"`{dominant_root}/` instead of the task workspace root"
                    )

        if profile == "implementation":
            placeholder_repairable, placeholder_rejected = (
                cls._candidate_placeholder_issues(
                    candidate_files, project_dir, change_set, details
                )
            )
            repairable.extend(placeholder_repairable[:10])
            rejected.extend(placeholder_rejected[:10])

        if (
            profile == "implementation"
            and not (
                # What was changed, not what the Task or a Plan names. A test, a
                # document or a setting can be the whole Task: nothing here knows
                # better, and a person reviews every such change.
                any(not is_orchestration_internal_path(p) for p in observed_scope)
                if task_scoped
                else candidate_files
            )
            and not mutation_completion["supported"]
            and not artifact_only_completion
        ):
            if nested_matches:
                target = warnings if relaxed_mode else repairable
                target.append(
                    "No core implementation files were found at the workspace root, but nested generated files were detected"
                )
            else:
                rejected.append("No core implementation source files were produced")

        if profile == "implementation":
            if workspace_summary["file_count"] <= 0:
                rejected.append("Workspace is empty after completion")
            elif (
                workspace_summary["source_file_count"] <= 0
                and workspace_summary["config_file_count"] > 0
                and not mutation_completion["supported"]
                and not artifact_only_completion
            ):
                rejected.append(
                    "Workspace contains only framework/config scaffolding without any implementation source files"
                )

        workspace_consistency = workspace_consistency or {}
        plan_stack = cls._infer_stack_from_plan(plan)
        allows_multiple_stacks = cls._task_allows_multiple_stacks(
            task_prompt, title=title, description=description
        )
        details["workspace_consistency"] = workspace_consistency

        if profile == "implementation":
            if workspace_consistency.get("mixed_stack") and not allows_multiple_stacks:
                if plan_stack in {"node", "python"}:
                    target = warnings if relaxed_mode else repairable
                    target.append(
                        "Workspace mixes Python and Node/JS artifacts even though the accepted plan targets a single "
                        f"{plan_stack} stack"
                    )
                else:
                    target = warnings if relaxed_mode else repairable
                    target.append(
                        "Workspace contains mixed Python and Node/JS implementation artifacts for one task"
                    )

        # P50-CORE-11: evidence only. It never rejects; below it can only keep
        # a candidate from publishing without review.
        from app.services.orchestration.validation.completion_symbol_check import (
            observe_requested_symbols,
            unsettled_symbol_limitation,
        )

        symbol_observation = observe_requested_symbols(
            task_description=" ".join(
                str(v or "") for v in (task_prompt, title, description)
            ),
            reported_changed_files=reported_changed_files,
            project_dir=project_dir,
            execution_profile=execution_profile,
        )
        details["requested_symbol_observation"] = symbol_observation

        candidate_findings: List[CandidateFinding] = [
            finding
            for finding in (authority_scope_violation, authority_invariant_failure)
            if finding is not None
        ]
        structured_rule_ids = cls._validator_rule_ids_from_details(
            stage="task_completion", details=details
        )
        unattributable_messages = set(
            details.get("unattributable_placeholder_reasons") or []
        )
        for index, message in enumerate(rejected):
            unattributable_message = message in unattributable_messages
            candidate_findings.append(
                CandidateFinding(
                    rule_id=(
                        structured_rule_ids[index]
                        if index < len(structured_rule_ids)
                        else f"candidate_contract_rejected_{index + 1}"
                    ),
                    source="task_contract",
                    category="task_contract",
                    severity="error",
                    attribution=(
                        "unknown" if unattributable_message else "candidate_introduced"
                    ),
                    repairable=False,
                    message=message,
                    evidence=(
                        {"delta_evidence": "unavailable"}
                        if unattributable_message
                        else {}
                    ),
                )
            )
        for index, message in enumerate(repairable):
            candidate_findings.append(
                CandidateFinding(
                    rule_id=(
                        structured_rule_ids[index]
                        if index < len(structured_rule_ids)
                        else f"candidate_contract_repairable_{index + 1}"
                    ),
                    source="task_contract",
                    category="task_contract",
                    severity="error",
                    attribution="candidate_introduced",
                    repairable=True,
                    message=message,
                )
            )
        for index, message in enumerate(warnings):
            candidate_findings.append(
                CandidateFinding(
                    rule_id=f"candidate_warning_{index + 1}",
                    source="task_contract",
                    category="task_contract",
                    severity="warning",
                    attribution="unknown",
                    repairable=False,
                    message=message,
                )
            )
        candidate_identity = None
        if candidate_checks is not None:
            candidate_identity = candidate_delta_identity(
                change_set, project_dir=project_dir
            )
            candidate_findings.extend(candidate_checks.findings)
            details["focused_test_selection"] = {
                "command": candidate_checks.selection.command,
                "source": candidate_checks.selection.source,
                "paths": list(candidate_checks.selection.paths),
                "fallback": candidate_checks.selection.fallback,
            }
            if candidate_checks.task_acceptance is not None:
                details["task_acceptance_verification"] = (
                    candidate_checks.task_acceptance
                )
            details["candidate_commands"] = list(candidate_checks.commands_run)
            details["candidate_commands_reused"] = list(
                candidate_checks.commands_reused
            )
            details["candidate_static_policy"] = (
                candidate_checks.static_policy.to_dict()
            )
            details["test_findings"] = [
                finding.to_dict()
                for finding in candidate_checks.findings
                if finding.category == "test"
            ]
            details["static_findings"] = [
                finding.to_dict()
                for finding in candidate_checks.findings
                if finding.category == "static"
            ]
            for finding in candidate_checks.findings:
                if finding.severity != "error":
                    if not (
                        finding.evidence.get("classification") == "generic_whitespace"
                        and finding.evidence.get("whitespace_blocking") is False
                    ):
                        warnings.append(finding.message)
                elif finding.repairable:
                    repairable.append(finding.message)
                else:
                    rejected.append(finding.message)

        baseline_transition = _observed_baseline_transition(
            admission=completion_evidence.get("baseline_verification_admission"),
            focused_result=(
                candidate_checks.focused_pytest_result if candidate_checks else None
            ),
            project_dir=project_dir,
            task_execution_id=completion_evidence.get("task_execution_id"),
            plan=plan,
            observed_scope=observed_scope,
            candidate_identity=candidate_identity,
        )
        task_behavior_verification = _task_behavior_verification_continuity(
            requirement_present=(
                acceptance_task_prompt is not None or bool((description or "").strip())
            ),
            candidate_source_mutation=candidate_source_mutation,
            applicable_command_quality=applicable_command_quality,
            observed_scope=observed_scope,
            pre_existing_tests=pre_existing_tests,
            baseline_transition=baseline_transition,
            candidate_checks=candidate_checks,
            task_acceptance=details.get("task_acceptance_verification"),
            step_verification_results=completion_evidence.get(
                "step_verification_results"
            ),
            environment_blocked=completion_evidence.get(
                "verification_environment_blocked"
            ),
            project_dir=project_dir,
        )
        details["validation_evidence"][
            "task_behavior_verification"
        ] = task_behavior_verification
        if (
            task_behavior_verification["status"]
            in {
                "existing_tests_only",
                "baseline_failure_resolved",
                "task_specific_evidence_unavailable",
                "environment_blocked",
                "model_declared_regression_test_passed",
                "model_declared_behavioral_check_passed",
            }
            and not verification_insufficient
            # P50-CORE-20: a fresh bootstrap's generated tests stay acceptable
            # Completion evidence (requires_independent_evidence above), but
            # they are model-declared, not independent acceptance, so they no
            # longer release this hold. fresh_bootstrap_generated_test_evidence
            # remains recorded as a diagnostic.
        ):
            verification_insufficient = True
            limitation = task_behavior_verification.get("limitation") or (
                "Task-specific behavioral verification remains unresolved"
            )
            message = (
                f"Task-specific behavioral verification is insufficient: {limitation}"
            )
            warnings.append(message)
            candidate_findings.append(
                CandidateFinding(
                    rule_id="task_specific_behavioral_verification_unresolved",
                    source="task_requirement_continuity",
                    category="task_contract",
                    severity="warning",
                    attribution="unknown",
                    repairable=False,
                    message=message,
                    evidence={
                        "task_behavior_verification": task_behavior_verification,
                    },
                )
            )
        if task_scoped and task_behavior_verification["status"] == (
            "verification_failed"
        ):
            # The Step loop ends such an attempt earlier; here nothing did.
            verification_insufficient = True
            warnings.append(
                "Verification failed: " + str(task_behavior_verification["limitation"])
            )
        # P51-CORE-40: an admitted style gate that was not executed is missing
        # verification, so it must not release automatic promotion.
        # Tests that failed before the Task as well were not judged at all, and
        # one that both failed and passed settles nothing.
        if any(
            task_behavior_verification.get(name)
            for name in (
                "checks_not_executed",
                "failures_before_task",
                "incomplete_run",
                "new_failures",
                "tests_no_longer_run",
                "tests_without_module",
                "unsteady_tests",
                "own_failing_tests",
                "changed_test_support",
            )
        ):
            verification_insufficient = True
        details["validation_evidence"][
            "verification_insufficient"
        ] = verification_insufficient

        # Task-specific acceptance settles the request; model-declared checks do
        # not. This is not a warning, so a strict profile cannot turn an
        # unsettled name back into a refusal.
        symbol_limitation = unsettled_symbol_limitation(symbol_observation)
        # A test Repair removed is named to the reviewer and never released
        # without one.
        retired_tests = retired_added_tests(plan, project_dir)
        if retired_tests:
            task_behavior_verification["retired_tests"] = retired_tests[:20]
            symbol_limitation = "; ".join(
                text
                for text in (
                    "Repair removed test(s) this attempt had added because they "
                    "kept failing: " + ", ".join(retired_tests[:5]),
                    symbol_limitation,
                )
                if text
            )
        rewritten_tests = (
            changed_original_tests(change_set, project_dir)
            if isinstance(change_set, dict)
            else []
        )
        if rewritten_tests:
            task_behavior_verification["changed_original_tests"] = rewritten_tests[:20]
            symbol_limitation = "; ".join(
                text
                for text in (
                    "the candidate changed test(s) the project already had, so they "
                    "no longer show the original behavior: "
                    + ", ".join(rewritten_tests[:5]),
                    _original_versions_limitation(
                        task_behavior_verification.get("original_test_versions")
                    ),
                    symbol_limitation,
                )
                if text
            )
        earlier_limitation = _earlier_failures_limitation(
            task_behavior_verification.get("earlier_failures")
        )
        symbol_limitation = "; ".join(
            filter(None, (earlier_limitation, symbol_limitation))
        )
        if symbol_limitation and (
            retired_tests
            or earlier_limitation
            or rewritten_tests
            or not task_behavior_verification["task_specific"]
        ):
            details["validation_evidence"]["verification_insufficient"] = True
            details["validation_evidence"]["task_behavior_verification"] = {
                **task_behavior_verification,
                "limitation": "; ".join(
                    text
                    for text in (
                        task_behavior_verification.get("limitation"),
                        symbol_limitation,
                    )
                    if text
                ),
            }

        failure_signature = cls.build_failure_signature(
            rejected + repairable + warnings
        )
        if failure_signature:
            details["failure_signature"] = failure_signature

        details = cls._with_validator_rule_ids(
            stage="task_completion",
            details=details,
        )
        return ValidationVerdict(
            stage="task_completion",
            status=cls._select_status(
                warnings=warnings,
                repairable=repairable,
                rejected=rejected,
                severity=validation_severity,
                stage="task_completion",
            ),
            profile=profile,
            reasons=cls._ordered_reasons(
                warnings=warnings, repairable=repairable, rejected=rejected
            ),
            details=details,
            findings=candidate_findings,
            candidate_identity=candidate_identity,
        )

    @staticmethod
    def validate_baseline_publish(
        *,
        validation_profile: str,
        baseline_path: str,
        baseline_file_count: int,
        missing_task_expected_files: List[str],
        missing_prior_expected_files: List[Dict[str, Any]],
        consistency_issues: Optional[List[str]] = None,
        consistency_details: Optional[Dict[str, Any]] = None,
        relaxed_mode: bool = False,
        validation_severity: str = "standard",
        candidate_change_set: Optional[Dict[str, Any]] = None,
        prior_expected_files: Optional[List[Dict[str, Any]]] = None,
        current_expected_files: Optional[List[str]] = None,
        accepted_path_authority: Any = None,
        accepted_path_authority_error: Optional[Dict[str, str]] = None,
        require_accepted_path_authority: bool = False,
        validated_candidate_identity: Optional[str] = None,
    ) -> ValidationVerdict:
        warnings: List[str] = []
        repairable: List[str] = []
        rejected: List[str] = []
        details: Dict[str, Any] = {
            "baseline_path": baseline_path,
            "baseline_file_count": baseline_file_count,
        }

        baseline_dir = Path(baseline_path).resolve()
        # Phase 33C-1: two trust classes, two primitives.  Pre-existing baseline
        # entries are trusted observation (classified before any target is
        # followed); Change Set entries are untrusted declarations (validated
        # lexically, never resolved).
        canonical_paths, excluded_baseline_paths = _trusted_baseline_inventory(
            baseline_dir
        )
        added_paths = _declared_candidate_paths(
            (candidate_change_set or {}).get("added_files")
        )
        modified_paths = _declared_candidate_paths(
            (candidate_change_set or {}).get("modified_files")
        )
        deleted_paths = _declared_candidate_paths(
            (candidate_change_set or {}).get("deleted_files")
        )
        if require_accepted_path_authority:
            if accepted_path_authority is None:
                authority_error = accepted_path_authority_error or {
                    "code": "authority_record_missing",
                    "message": "accepted path authority was not supplied",
                }
                rejected.append(
                    "Publication Accepted Path Authority unavailable: "
                    + str(authority_error.get("code") or "authority_loader_failure")
                )
                details["accepted_path_authority_error"] = authority_error
            else:
                details["accepted_path_authority"] = {
                    "authority_identity": accepted_path_authority.authority_identity,
                    "accepted_plan_identity": accepted_path_authority.accepted_plan_identity,
                }
                violations = publication_scope_violations(
                    accepted_path_authority,
                    added_paths=(candidate_change_set or {}).get("added_files") or [],
                    modified_paths=(candidate_change_set or {}).get("modified_files")
                    or [],
                    deleted_paths=(candidate_change_set or {}).get("deleted_files")
                    or [],
                )
                if violations:
                    rejected.append(
                        "Publication observed scope is outside the accepted path authority"
                    )
                    details["publication_authority_violations"] = list(violations)[:20]
                if candidate_change_set is not None:
                    candidate_identity = candidate_delta_identity(candidate_change_set)
                    if (
                        not validated_candidate_identity
                        or validated_candidate_identity != candidate_identity
                    ):
                        rejected.append(
                            "Publication candidate identity does not match the validated candidate"
                        )
                        details["publication_candidate_identity"] = {
                            "validated": validated_candidate_identity,
                            "observed": candidate_identity,
                        }
        projected_paths = canonical_paths | added_paths | modified_paths
        projected_paths.difference_update(deleted_paths)
        projected_file_count = len(projected_paths)
        if candidate_change_set is not None:
            details["preflight_candidate_projection"] = {
                "mode": "candidate_aware",
                "canonical_paths": sorted(canonical_paths)[:20],
                "canonical_raw_paths": sorted(
                    canonical_paths | excluded_baseline_paths
                )[:20],
                "orchestration_internal_paths": sorted(excluded_baseline_paths)[:20],
                "added_paths": sorted(added_paths)[:20],
                "modified_paths": sorted(modified_paths)[:20],
                "deleted_paths": sorted(deleted_paths)[:20],
                "projected_paths": sorted(projected_paths)[:20],
                "projected_file_count": projected_file_count,
            }

        if (candidate_change_set is not None and not projected_file_count) or (
            candidate_change_set is None and baseline_file_count <= 0
        ):
            repairable.append("Canonical baseline is empty after publish")

        current_expected_attribution = _expected_file_attribution(
            expected_files=[
                {"path": path}
                for path in (current_expected_files or missing_task_expected_files)
            ],
            canonical_paths=canonical_paths,
            projected_paths=projected_paths,
            added_paths=added_paths,
            modified_paths=modified_paths,
            deleted_paths=deleted_paths,
            authority="baseline_publish_candidate_projection",
        )
        if current_expected_attribution["missing_paths"]:
            repairable.append(
                "Published baseline is missing current task files: "
                + ", ".join(current_expected_attribution["missing_paths"][:6])
            )
            details["missing_task_expected_files"] = current_expected_attribution[
                "missing_paths"
            ][:20]
        if current_expected_files or missing_task_expected_files:
            current_expected_attribution["severity"] = (
                "repair_required"
                if current_expected_attribution["missing_paths"]
                else "resolved"
            )
            details.setdefault("baseline_condition_attribution", {})[
                "missing_current_task_expected_files"
            ] = current_expected_attribution

        prior_expected_attribution = _expected_file_attribution(
            expected_files=prior_expected_files or missing_prior_expected_files,
            canonical_paths=canonical_paths,
            projected_paths=projected_paths,
            added_paths=added_paths,
            modified_paths=modified_paths,
            deleted_paths=deleted_paths,
            authority="task_service_prior_expected_files",
        )
        if prior_expected_attribution["missing_paths"]:
            if prior_expected_attribution["candidate_worsened"]:
                repairable.append(
                    "Canonical baseline is missing previously completed task files"
                )
                prior_expected_attribution["severity"] = "repair_required"
            else:
                warnings.append(
                    "Canonical baseline is missing previously completed task files"
                )
                prior_expected_attribution["severity"] = "warning"
            details["missing_prior_expected_files"] = missing_prior_expected_files[:20]
        elif prior_expected_files or missing_prior_expected_files:
            prior_expected_attribution["severity"] = "resolved"
        if prior_expected_files or missing_prior_expected_files:
            details.setdefault("baseline_condition_attribution", {})[
                "missing_prior_expected_files"
            ] = prior_expected_attribution
        if consistency_issues:
            mixed_attribution = _mixed_language_attribution(
                canonical_paths=canonical_paths,
                added_paths=added_paths,
                modified_paths=modified_paths,
                projected_paths=projected_paths,
            )
            target = warnings if relaxed_mode else repairable
            for issue in consistency_issues[:4]:
                if issue != MIXED_LANGUAGE_WORKSPACE_ISSUE:
                    target.append(issue)
                elif mixed_attribution["severity"] == "repair_required":
                    target.append(issue)
                elif mixed_attribution["severity"] == "warning":
                    warnings.append(issue)
            details["consistency_issues"] = consistency_issues[:10]
            if MIXED_LANGUAGE_WORKSPACE_ISSUE in consistency_issues:
                details.setdefault("baseline_condition_attribution", {})[
                    "mixed_language_workspace"
                ] = mixed_attribution
        if consistency_details:
            details["consistency"] = consistency_details

        details = ValidatorService._with_validator_rule_ids(
            stage="baseline_publish",
            details=details,
        )
        return ValidationVerdict(
            stage="baseline_publish",
            status=ValidatorService._select_status(
                warnings=warnings,
                repairable=repairable,
                rejected=rejected,
                severity=validation_severity,
                stage="baseline_publish",
            ),
            profile=validation_profile,
            reasons=ValidatorService._ordered_reasons(
                warnings=warnings, repairable=repairable, rejected=rejected
            ),
            details=details,
        )
