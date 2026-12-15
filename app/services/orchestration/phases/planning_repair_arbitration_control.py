"""Planning repair arbitration behavior controls."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Callable

from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.phases.planning_knowledge import (
    _log_knowledge_usage,
    _retrieve_knowledge,
)
from app.services.orchestration.phases.planning_support import (
    _PlanningRetryState,
    TRUNCATED_PLAN_REPAIR_REJECTION_REASON,
    _build_repair_rejection_reasons,
    _emit_planning_diagnostics_contract_violation,
    _finalize_planning_terminal_failure,
    _get_targeted_second_repair_reason,
    _plan_contract_diagnostics,
    _record_planning_root_cause,
    _record_repair_root_cause,
    _repair_root_cause_from_arbitration,
    _task1_bootstrap_second_repair_rejection_reasons,
    _terminal_validation_failure_details,
    _terminal_planning_root_cause,
    _should_repair_truncated_single_step_plan,
    _truncated_multistep_collapse_diagnostics,
)
from app.services.orchestration.phases.planning_task1_bootstrap import (
    is_first_ordered_task as _is_first_ordered_task,
)
from app.services.orchestration.planning.repair_arbitration import (
    classify_planning_repair_candidate,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.planner import (
    PlanningRepairOutputContractViolation,
)
from app.services.orchestration.operations.file_ops_contract import (
    preserve_replace_operation_modes,
    replace_mode_transitions,
    strip_current_directory_prefix,
)
from app.services.orchestration.validation.path_authority import (
    PathAuthorityError,
    declare,
)
from app.services.orchestration.phases.planning_support import (
    BLOCKING_IMMEDIATE_REPAIR_ISSUE_KEYS,
)
from app.services.orchestration.planning.repair_evidence import (
    write_failed_planning_repair_triplet,
)
from app.services.orchestration.planning.source_api_contract import (
    build_source_api_contract_capsule,
)
from app.services.orchestration.planning.source_materialization import (
    is_concrete_source_materialization_path,
    is_missing_module_the_tests_import,
    plan_source_materialization_paths,
    planner_expected_source_paths,
)
from app.services.orchestration.state.persistence import append_orchestration_event
from app.services.orchestration.types import OrchestrationRunContext, ValidationVerdict
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.prompt_templates import OrchestrationStatus


def _declared_plan_path(raw_path: Any) -> str:
    raw = str(raw_path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    try:
        return declare(strip_current_directory_prefix(raw)).value
    except PathAuthorityError:
        return ""


def handle_initial_truncated_multistep_plan(
    *,
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    output_text: str,
    extracted_plan: Any,
    prompt_profile: str,
    verification_only_task: bool,
    planning_timeout_seconds: int,
    planning_knowledge_ctx: Any,
    looks_like_truncated_multistep_plan: Callable[[str, Any], bool],
    repair_planning_output: Callable[..., Any],
    retry_with_minimal_prompt: Callable[..., Any],
) -> tuple[bool, Any]:
    """Handle the first truncated multi-step response before normal validation."""
    if (
        not looks_like_truncated_multistep_plan(output_text, extracted_plan)
        or retry_state.minimal_prompt_used
    ):
        return False, None

    truncated_diagnostics = _truncated_multistep_collapse_diagnostics(
        output_text=output_text,
        extracted_plan=extracted_plan,
        repair_stage=(
            "after_first_repair"
            if retry_state.repair_prompt_used
            else "before_first_repair"
        ),
    )
    if (
        _should_repair_truncated_single_step_plan(
            prompt_profile=prompt_profile,
            extracted_plan=extracted_plan,
            execution_profile=ctx.execution_profile,
        )
        and not verification_only_task
    ):
        emit_phase_event(
            ctx.orchestration_state,
            ctx.emit_live,
            level="WARN",
            phase="planning",
            message=(
                "[ORCHESTRATION] Planning output collapsed into a "
                "single step on the local model path; starting a "
                "repair pass instead of executing it as-is"
            ),
            details={
                "reason": "truncated_multistep_plan_repair_requested",
                "model_profile": prompt_profile,
            },
        )
        _emit_planning_diagnostics_contract_violation(
            ctx,
            reason="truncated_multistep_plan_detected",
            contract_violations=[
                "truncated multi-step plan collapsed into a single step"
            ],
            contract_diagnostics=truncated_diagnostics,
            output_text=output_text,
            strategy_info="truncated_multistep_plan_repair_requested",
        )
        retry_state.last_repair_reason = "truncated_multistep_plan_detected"
        planning_result = repair_planning_output(
            ctx=ctx,
            planning_timeout_seconds=planning_timeout_seconds,
            malformed_output=output_text,
            reason="truncated_multistep_plan_detected",
            rejection_reasons=_build_repair_rejection_reasons(
                [TRUNCATED_PLAN_REPAIR_REJECTION_REASON],
                truncated_diagnostics,
            ),
            prompt_profile=prompt_profile,
        )
        retry_state.repair_prompt_used = True
        retry_state.consecutive_failures += 1
        return True, planning_result

    _emit_planning_diagnostics_contract_violation(
        ctx,
        reason="truncated_multistep_plan_detected",
        contract_violations=["truncated multi-step plan collapsed into a single step"],
        contract_diagnostics=truncated_diagnostics,
        output_text=output_text,
        strategy_info="truncated_multistep_plan_minimal_retry",
    )
    planning_result = retry_with_minimal_prompt(
        ctx=ctx,
        planning_timeout_seconds=planning_timeout_seconds,
        reason="truncated_multistep_plan_detected",
        prompt_profile=prompt_profile,
        knowledge_context=planning_knowledge_ctx,
    )
    retry_state.minimal_prompt_used = True
    retry_state.consecutive_failures += 1
    return True, planning_result


def handle_truncated_plan_after_minimal_retry(
    *,
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    output_text: str,
    extracted_plan: Any,
    prompt_profile: str,
    planning_timeout_seconds: int,
    looks_like_truncated_multistep_plan: Callable[[str, Any], bool],
    repair_planning_output: Callable[..., Any],
) -> tuple[bool, Any]:
    """Repair a still-truncated response after the minimal-prompt attempt."""
    if (
        not looks_like_truncated_multistep_plan(output_text, extracted_plan)
        or retry_state.repair_prompt_used
    ):
        return False, None

    truncated_diagnostics = _truncated_multistep_collapse_diagnostics(
        output_text=output_text,
        extracted_plan=extracted_plan,
        repair_stage="before_first_repair",
    )
    _emit_planning_diagnostics_contract_violation(
        ctx,
        reason="truncated_multistep_plan_after_minimal",
        contract_violations=["truncated multi-step plan collapsed into a single step"],
        contract_diagnostics=truncated_diagnostics,
        output_text=output_text,
        strategy_info="truncated_multistep_plan_after_minimal",
    )
    retry_state.last_repair_reason = "truncated_multistep_plan_after_minimal"
    planning_result = repair_planning_output(
        ctx=ctx,
        planning_timeout_seconds=planning_timeout_seconds,
        malformed_output=output_text,
        reason="truncated_multistep_plan_after_minimal",
        rejection_reasons=_build_repair_rejection_reasons(
            [TRUNCATED_PLAN_REPAIR_REJECTION_REASON],
            truncated_diagnostics,
        ),
        prompt_profile=prompt_profile,
    )
    retry_state.repair_prompt_used = True
    retry_state.consecutive_failures += 1
    return True, planning_result


def preserve_repair_replace_operation_modes(
    *,
    ctx: OrchestrationRunContext,
    previous_plan: Any,
) -> dict[str, Any]:
    """Keep already-valid semantic replaces immutable across a narrow repair.

    A repair prompt regenerates the whole Plan, so a repair aimed at one
    missing target can also redraft an operation it was never asked to touch.
    Restore those operations from the accepted draft before the repaired Plan
    is arbitrated.  Transitions that cannot be preserved deterministically are
    left in place so ``arbitrate_planning_repair_candidate`` still fails
    closed on them.
    """

    preservation = preserve_replace_operation_modes(
        previous_plan, ctx.orchestration_state.plan
    )
    if not preservation.preserved:
        return {"preserved": [], "unpreserved": list(preservation.unpreserved)}
    ctx.orchestration_state.plan = preservation.plan
    ctx.logger.warning(
        "[ORCHESTRATION] Planning repair drifted replace operation mode; "
        "restored the already-valid operations: %s",
        preservation.preserved,
    )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="WARN",
        phase="planning",
        message=(
            "[ORCHESTRATION] Planning repair kept the already-valid replace "
            "operation mode from the previous draft"
        ),
        details={
            "reason": "repair_replace_mode_preserved",
            "preserved_replace_mode_transitions": list(preservation.preserved),
            "unpreserved_replace_mode_transitions": list(preservation.unpreserved),
        },
    )
    return {
        "preserved": list(preservation.preserved),
        "unpreserved": list(preservation.unpreserved),
    }


def preserve_repair_verification_obligations(
    previous_plan: Any,
    candidate_plan: Any,
) -> dict[str, Any]:
    """Keep explicit step verification when a whole-plan repair drops it.

    Planning Repair may regenerate the complete Plan for a narrow failure.  A
    repaired step may change its verification strategy, but an empty
    ``verification`` field is not a strategy change: it silently removes the
    original obligation.  Restore only obligations whose step number still
    exists in the repaired Plan; unresolved removed steps are reported for the
    caller to fail closed rather than inventing a new verification command.
    """

    if not isinstance(previous_plan, list) or not isinstance(candidate_plan, list):
        return {
            "plan": candidate_plan,
            "restored_steps": [],
            "relocated_steps": [],
            "unresolved_steps": [],
        }

    preserved_plan = copy.deepcopy(candidate_plan)
    candidate_steps = {
        step.get("step_number"): step
        for step in preserved_plan
        if isinstance(step, dict) and step.get("step_number") is not None
    }
    restored_steps: list[Any] = []
    relocated_steps: list[Any] = []
    unresolved_steps: list[Any] = []
    candidate_verifications = {
        str(step.get("verification") or "").strip()
        for step in preserved_plan
        if isinstance(step, dict) and str(step.get("verification") or "").strip()
    }
    for previous_step in previous_plan:
        if not isinstance(previous_step, dict):
            continue
        verification = str(previous_step.get("verification") or "").strip()
        if not verification:
            continue
        step_number = previous_step.get("step_number")
        candidate_step = candidate_steps.get(step_number)
        if candidate_step is None:
            if verification in candidate_verifications:
                relocated_steps.append(step_number)
                continue
            unresolved_steps.append(step_number)
            continue
        if not str(candidate_step.get("verification") or "").strip():
            candidate_step["verification"] = previous_step.get("verification")
            restored_steps.append(step_number)

    return {
        "plan": preserved_plan,
        "restored_steps": restored_steps,
        "relocated_steps": relocated_steps,
        "unresolved_steps": unresolved_steps,
    }


def arbitrate_planning_repair_candidate(
    *,
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    previous_plan: Any,
    immediate_repair_issues: dict[str, list[int]],
    planning_phase_event: dict[str, Any] | None,
    output_text: str,
    planning_timeout_seconds: int,
    prompt_profile: str | None,
    repair_planning_output: Callable[..., Any],
) -> dict[str, Any]:
    source_api_capsule = None
    try:
        source_api_capsule = build_source_api_contract_capsule(
            ctx.orchestration_state.project_dir,
        )
    except Exception as exc:
        ctx.logger.debug(
            "[ORCHESTRATION] Failed to build source/API capsule for "
            "planning repair arbitration: %s",
            exc,
        )
    # A narrow repair may only change the invalid portion of the Plan.  Restore
    # replace operations that were already valid before the repair regenerated
    # the Plan, so the fence below only sees drift that cannot be preserved.
    preservation = preserve_repair_replace_operation_modes(
        ctx=ctx, previous_plan=previous_plan
    )
    verification_preservation = preserve_repair_verification_obligations(
        previous_plan,
        ctx.orchestration_state.plan,
    )
    if verification_preservation["restored_steps"]:
        ctx.orchestration_state.plan = verification_preservation["plan"]
    arbitration = classify_planning_repair_candidate(
        previous_plan=previous_plan,
        repaired_plan=ctx.orchestration_state.plan,
        project_dir=ctx.orchestration_state.project_dir,
        source_api_capsule=source_api_capsule,
        immediate_repair_issues=immediate_repair_issues,
    )
    arbitration["verification_obligation_preservation"] = {
        "restored_steps": list(verification_preservation["restored_steps"]),
        "relocated_steps": list(verification_preservation["relocated_steps"]),
        "unresolved_steps": list(verification_preservation["unresolved_steps"]),
    }
    if verification_preservation["unresolved_steps"]:
        # Existing bootstrap/weak-verification preservation can restore the
        # complete prior Plan while upgrading its weak verification.  Give that
        # established owner the chance to restore the missing step identities
        # before treating the obligation loss as an unrecoverable repair drift.
        preserved_obligation_plan = _preserve_regressed_weak_verification_plan(
            ctx=ctx,
            previous_plan=previous_plan,
            arbitration=arbitration,
        )
        if preserved_obligation_plan is not None:
            ctx.orchestration_state.plan = preserved_obligation_plan
            verification_preservation = preserve_repair_verification_obligations(
                previous_plan,
                preserved_obligation_plan,
            )
            arbitration["verification_obligation_preservation"] = {
                "restored_steps": list(verification_preservation["restored_steps"]),
                "relocated_steps": list(verification_preservation["relocated_steps"]),
                "unresolved_steps": list(verification_preservation["unresolved_steps"]),
            }
            if not verification_preservation["unresolved_steps"]:
                arbitration["reason"] = (
                    "regressed_weak_verification_repair_preserved_original"
                )
                arbitration["arbitration_action"] = (
                    "preserve_original_replace_weak_verification"
                )
                _emit_planning_repair_arbitration(
                    ctx,
                    arbitration=arbitration,
                    planning_phase_event=planning_phase_event,
                )
                return {
                    "action": "replace",
                    "plan": preserved_obligation_plan,
                }
        arbitration["reason"] = "planning_repair_verification_obligation_removed"
        arbitration["arbitration_action"] = "reject_verification_obligation_loss"
        _record_repair_root_cause(
            retry_state,
            root_cause="verification_obligation_loss",
            stage="planning_repair_arbitration",
        )
        _attach_failed_repair_triplet_evidence(
            ctx=ctx,
            arbitration=arbitration,
            previous_plan=previous_plan,
            output_text=output_text,
        )
        _emit_planning_repair_arbitration(
            ctx,
            arbitration=arbitration,
            planning_phase_event=planning_phase_event,
        )
        ctx.orchestration_state.status = OrchestrationStatus.ABORTED
        ctx.orchestration_state.abort_reason = (
            "Planning repair removed an explicit verification obligation"
        )
        _finalize_planning_terminal_failure(
            ctx=ctx,
            failure_type="planning_repair_verification_obligation_removed",
            failure_reason=(
                "Planning repair removed explicit verification for step(s): "
                + ", ".join(
                    str(step) for step in verification_preservation["unresolved_steps"]
                )
            ),
            planning_root_cause=_terminal_planning_root_cause(retry_state),
        )
        if ctx.restore_workspace_snapshot_if_needed:
            ctx.restore_workspace_snapshot_if_needed(
                "planning repair verification obligation removed"
            )
        return {
            "action": "return",
            "result": {
                "status": "failed",
                "reason": "planning_repair_verification_obligation_removed",
            },
        }
    mode_transitions = replace_mode_transitions(
        previous_plan, ctx.orchestration_state.plan
    )
    if mode_transitions:
        # A full-plan repair may fix structural/verification failures, but it
        # is not an implicit contract migration.  Keep legacy and semantic
        # replace operations on their original side of the dual-read seam.
        raise PlanningRepairOutputContractViolation(
            "planning repair changed replace operation mode: "
            + str(list(mode_transitions)[:8])
        )
    arbitration["repair_reason"] = retry_state.last_repair_reason
    arbitration["repair_attempts"] = retry_state.consecutive_failures
    invalid_python_repair_candidate = "invalid_output" in arbitration.get(
        "regression_labels", []
    ) and (arbitration.get("python_syntax") or {}).get("status") in {
        "regressed",
        "still_invalid",
    }
    arbitration["invalid_output"] = invalid_python_repair_candidate
    arbitration["arbitration_action"] = "none"
    _record_repair_root_cause(
        retry_state,
        root_cause=_repair_root_cause_from_arbitration(arbitration),
        stage="planning_repair_arbitration",
    )
    # Attempt weak-verification preservation before accepting a regressed repair.
    # Task-1 bootstrap plans use obligation loss as the damage signal. Later
    # implementation tasks use placeholder-only repaired steps as the signal.
    preserved_weak_verification_plan = _preserve_regressed_weak_verification_plan(
        ctx=ctx,
        previous_plan=previous_plan,
        arbitration=arbitration,
    )
    if preserved_weak_verification_plan is not None:
        ctx.orchestration_state.plan = preserved_weak_verification_plan
        arbitration["reason"] = "regressed_weak_verification_repair_preserved_original"
        arbitration["arbitration_action"] = (
            "preserve_original_replace_weak_verification"
        )
        _emit_planning_repair_arbitration(
            ctx,
            arbitration=arbitration,
            planning_phase_event=planning_phase_event,
        )
        return {
            "action": "replace",
            "plan": preserved_weak_verification_plan,
        }

    materialization_regression_paths = _materialization_regression_paths(
        arbitration,
        ctx.orchestration_state.project_dir,
        task_text=ctx.prompt,
        planner_contract=getattr(ctx, "planner_contract", None),
    )
    if (
        materialization_regression_paths
        and _is_first_ordered_task(ctx.task)
        and not retry_state.vma_repair_triggered
    ):
        preserved_materialization_plan = (
            _preserve_bootstrap_source_materialization_plan(
                previous_plan,
                ctx.orchestration_state.plan,
                required_paths=materialization_regression_paths,
            )
        )
        if preserved_materialization_plan is not None:
            try:
                bootstrap_verdict = ValidatorService.validate_plan(
                    preserved_materialization_plan,
                    output_text=output_text,
                    task_prompt=ctx.prompt,
                    execution_profile=ctx.execution_profile,
                    project_dir=ctx.orchestration_state.project_dir,
                    title=ctx.task.title if ctx.task else None,
                    task_type=getattr(ctx.task, "task_type", None),
                    planner_contract=getattr(ctx, "planner_contract", None),
                    intent_mode=getattr(ctx, "intent_mode", "default"),
                )
            except Exception as exc:
                ctx.logger.debug(
                    "[ORCHESTRATION] Bootstrap source-materialization preservation "
                    "could not be validated: %s",
                    exc,
                )
            else:
                if bootstrap_verdict.passed:
                    ctx.orchestration_state.plan = preserved_materialization_plan
                    arbitration["reason"] = "bootstrap_source_materialization_preserved"
                    arbitration["arbitration_action"] = (
                        "preserve_bootstrap_source_materialization"
                    )
                    arbitration["materialization_regression_paths"] = (
                        materialization_regression_paths[:20]
                    )
                    _emit_planning_repair_arbitration(
                        ctx,
                        arbitration=arbitration,
                        planning_phase_event=planning_phase_event,
                    )
                    return {
                        "action": "replace",
                        "plan": preserved_materialization_plan,
                    }
    # C-1: VMA repairs are expected to remove source-write ops — the repair prompt
    # explicitly instructs the model to do exactly that.  Triggering the terminal
    # abort here would punish a correct repair.  Skip for VMA-triggered repairs;
    # implementation-profile behaviour is unchanged.
    if materialization_regression_paths and not retry_state.vma_repair_triggered:
        root_cause = _record_planning_root_cause(
            retry_state,
            "missing_source_materialization",
        )
        arbitration["reason"] = "planning_repair_materialization_regression"
        arbitration["arbitration_action"] = "reject_materialization_regression"
        arbitration["planning_root_cause"] = root_cause
        arbitration["materialization_regression_paths"] = (
            materialization_regression_paths[:20]
        )
        _attach_failed_repair_triplet_evidence(
            ctx=ctx,
            arbitration=arbitration,
            previous_plan=previous_plan,
            output_text=output_text,
        )
        _emit_planning_repair_arbitration(
            ctx,
            arbitration=arbitration,
            planning_phase_event=planning_phase_event,
        )
        ctx.orchestration_state.status = OrchestrationStatus.ABORTED
        ctx.orchestration_state.abort_reason = (
            "Planning repair moved or removed required source materialization"
        )
        failure_reason = (
            "Planning repair moved or removed required source materialization: "
            + ", ".join(materialization_regression_paths[:4])
        )
        emit_phase_event(
            ctx.orchestration_state,
            ctx.emit_live,
            level="ERROR",
            phase="planning",
            message=(
                "[ORCHESTRATION] Planning repair moved or removed required "
                "source materialization"
            ),
            details={
                "reason": "planning_repair_materialization_regression",
                "planning_root_cause": root_cause,
                "materialization_regression_paths": (
                    materialization_regression_paths[:20]
                ),
                "planning_repair_arbitration": arbitration,
            },
        )
        _finalize_planning_terminal_failure(
            ctx=ctx,
            failure_type="planning_repair_materialization_regression",
            failure_reason=failure_reason,
            planning_root_cause=root_cause,
        )
        if ctx.restore_workspace_snapshot_if_needed:
            ctx.restore_workspace_snapshot_if_needed(
                "planning repair materialization regression"
            )
        return {
            "action": "return",
            "result": {
                "status": "failed",
                "reason": "planning_repair_materialization_regression",
            },
        }
    if not invalid_python_repair_candidate:
        # Acceptance definition: accepted progress = repair improved the plan
        # AND repair produced a Bootstrap Contract-valid plan.
        # Bootstrap Contract must be satisfied before a candidate is classified
        # as accepted progress — not checked separately afterward.
        if _is_first_ordered_task(ctx.task):
            try:
                bootstrap_verdict = ValidatorService.validate_plan(
                    ctx.orchestration_state.plan,
                    output_text=output_text,
                    task_prompt=ctx.prompt,
                    execution_profile=ctx.execution_profile,
                    project_dir=ctx.orchestration_state.project_dir,
                    title=ctx.task.title if ctx.task else None,
                    description=ctx.task.description if ctx.task else None,
                    validation_severity=ctx.validation_severity,
                    workflow_profile=ctx.workflow_profile,
                    workflow_stage=ctx.workflow_stage,
                    is_first_ordered_task=True,
                    planner_contract=getattr(ctx, "planner_contract", None),
                    intent_mode=getattr(ctx, "intent_mode", "default"),
                )
            except Exception as exc:
                ctx.logger.warning(
                    "[ORCHESTRATION] Bootstrap Contract pre-check in arbitration "
                    "raised an exception; rejecting candidate closed: %s",
                    type(exc).__name__,
                )
                failure_reason = (
                    "Bootstrap Contract pre-check failed before a verdict was "
                    f"available ({type(exc).__name__})"
                )
                bootstrap_verdict = ValidationVerdict(
                    stage="planning",
                    status="rejected",
                    profile="implementation",
                    reasons=[failure_reason],
                    details={
                        "task1_bootstrap_contract": {
                            "passed": False,
                            "violation_codes": [
                                "bootstrap_contract_precheck_exception"
                            ],
                            "violations": [failure_reason],
                            "required_artifacts": [],
                            "required_source_files": [],
                            "required_test_files": [],
                            "required_verification": [],
                        }
                    },
                )
            if bootstrap_verdict is not None:
                bootstrap_contract = (bootstrap_verdict.details or {}).get(
                    "task1_bootstrap_contract"
                )
                if (
                    isinstance(bootstrap_contract, dict)
                    and bootstrap_contract.get("passed") is False
                ):
                    return _reject_repair_candidate_by_bootstrap_contract(
                        ctx=ctx,
                        retry_state=retry_state,
                        arbitration=arbitration,
                        previous_plan=previous_plan,
                        bootstrap_verdict=bootstrap_verdict,
                        planning_phase_event=planning_phase_event,
                        output_text=output_text,
                        planning_timeout_seconds=planning_timeout_seconds,
                        prompt_profile=prompt_profile,
                        repair_planning_output=repair_planning_output,
                    )
        _emit_planning_repair_arbitration(
            ctx,
            arbitration=arbitration,
            planning_phase_event=planning_phase_event,
        )
        if preservation["preserved"]:
            # Hand the restored Plan back through the existing replace contract
            # so the caller re-derives its immediate-repair scan from it.
            return {"action": "replace", "plan": ctx.orchestration_state.plan}
        return {"action": "none"}

    arbitration["reason"] = "invalid_python_repair_candidate"
    _record_planning_root_cause(retry_state, "invalid_python")
    arbitration["planning_root_cause"] = _terminal_planning_root_cause(retry_state)
    arbitration_plan_verdict = ValidatorService.validate_plan(
        ctx.orchestration_state.plan,
        output_text=output_text,
        task_prompt=ctx.prompt,
        execution_profile=ctx.execution_profile,
        project_dir=ctx.orchestration_state.project_dir,
        title=ctx.task.title if ctx.task else None,
        description=ctx.task.description if ctx.task else None,
        validation_severity=ctx.validation_severity,
        workflow_profile=ctx.workflow_profile,
        workflow_stage=ctx.workflow_stage,
        is_first_ordered_task=_is_first_ordered_task(ctx.task),
        planner_contract=getattr(ctx, "planner_contract", None),
        intent_mode=getattr(ctx, "intent_mode", "default"),
    )
    second_repair_reason = _get_targeted_second_repair_reason(
        retry_state=retry_state,
        plan_verdict=arbitration_plan_verdict,
        project_dir=ctx.orchestration_state.project_dir,
    )
    if second_repair_reason and not second_repair_reason.cap_used:
        arbitration["arbitration_action"] = "syntax_retry"
        _emit_planning_repair_arbitration(
            ctx,
            arbitration=arbitration,
            planning_phase_event=planning_phase_event,
        )
        issue_fragments = [second_repair_reason.rejection_text]
        contract_diagnostics = _plan_contract_diagnostics(
            arbitration_plan_verdict.details
        )
        _emit_planning_diagnostics_contract_violation(
            ctx,
            reason=second_repair_reason.event_reason,
            contract_violations=arbitration_plan_verdict.reasons,
            semantic_violation_codes=[second_repair_reason.semantic_violation_code],
            contract_diagnostics=contract_diagnostics,
            output_text=output_text,
            strategy_info=second_repair_reason.event_reason,
        )
        emit_phase_event(
            ctx.orchestration_state,
            ctx.emit_live,
            level="WARN",
            phase="planning",
            message=(
                "[ORCHESTRATION] Planning repair arbitration rejected invalid "
                "Python candidate; starting syntax second repair pass"
            ),
            details={
                "reason": "invalid_python_repair_candidate",
                "arbitration_action": "syntax_retry",
                "planning_root_cause": _terminal_planning_root_cause(retry_state),
                "python_syntax": arbitration.get("python_syntax"),
                "validation_reasons": list(arbitration_plan_verdict.reasons or [])[:5],
                "repair_attempts": retry_state.consecutive_failures + 1,
            },
        )
        validation_knowledge_ctx = _retrieve_knowledge(
            ctx,
            trigger_phase="validation",
            knowledge_types=["failure_memory", "format_guide", "debug_case"],
            query="Plan validation failed after repair: "
            + "; ".join(arbitration_plan_verdict.reasons[:3]),
            failure_signature=(
                arbitration_plan_verdict.reasons[0]
                if arbitration_plan_verdict.reasons
                else None
            ),
        )
        if validation_knowledge_ctx:
            _log_knowledge_usage(ctx, validation_knowledge_ctx, used_in_prompt=True)
        retry_state.last_repair_reason = second_repair_reason.event_reason
        # PER1: same reachability rule as the budgeted Bootstrap branch below --
        # this candidate has been generated, parsed and rejected by arbitration,
        # so persist its triplet before the next bounded repair is dispatched.
        # Whether the flow retries is unchanged.
        arbitration["arbitration_action"] = "syntax_retry"
        _attach_failed_repair_triplet_evidence(
            ctx=ctx,
            arbitration=arbitration,
            previous_plan=previous_plan,
            output_text=output_text,
        )
        planning_result = repair_planning_output(
            ctx=ctx,
            retry_state=retry_state,
            planning_timeout_seconds=planning_timeout_seconds,
            malformed_output=output_text,
            reason=f"{second_repair_reason.retry_reason}: "
            + "; ".join(issue_fragments),
            rejection_reasons=issue_fragments,
            prompt_profile=prompt_profile,
            knowledge_context=(
                validation_knowledge_ctx
                if (
                    validation_knowledge_ctx
                    and validation_knowledge_ctx.retrieved_items
                )
                else None
            ),
        )
        setattr(retry_state, second_repair_reason.cap_attribute, True)
        retry_state.consecutive_failures += 1
        return {"action": "continue", "planning_result": planning_result}

    arbitration["arbitration_action"] = "reject_after_retry"
    _attach_failed_repair_triplet_evidence(
        ctx=ctx,
        arbitration=arbitration,
        previous_plan=previous_plan,
        output_text=output_text,
    )
    _emit_planning_repair_arbitration(
        ctx,
        arbitration=arbitration,
        planning_phase_event=planning_phase_event,
    )
    ctx.orchestration_state.status = OrchestrationStatus.ABORTED
    ctx.orchestration_state.abort_reason = (
        "Planning validation failed after repair: "
        + "; ".join(arbitration_plan_verdict.reasons[:3])
    )
    ctx.logger.warning(
        "[ORCHESTRATION] Planning repair arbitration rejected invalid Python "
        "candidate after syntax retry was exhausted"
    )
    failure_details = _terminal_validation_failure_details(arbitration_plan_verdict)
    failure_details["planning_repair_arbitration"] = arbitration
    failure_details["planning_root_cause"] = _terminal_planning_root_cause(retry_state)
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="ERROR",
        phase="planning",
        message="[ORCHESTRATION] Plan validation failed after repair",
        details=failure_details,
    )
    failure_reason = "Plan validation failed after repair: " + "; ".join(
        arbitration_plan_verdict.reasons[:4]
    )
    _finalize_planning_terminal_failure(
        ctx=ctx,
        failure_type="planning_validation_failed_after_repair",
        failure_reason=failure_reason,
        planning_root_cause=_terminal_planning_root_cause(retry_state),
    )
    if ctx.restore_workspace_snapshot_if_needed:
        ctx.restore_workspace_snapshot_if_needed("planning validation failure")
    return {
        "action": "return",
        "result": {
            "status": "failed",
            "reason": "planning_validation_failed_after_repair",
        },
    }


def _preserve_regressed_weak_verification_plan(
    *,
    ctx: OrchestrationRunContext,
    previous_plan: Any,
    arbitration: dict[str, Any],
) -> list[dict[str, Any]] | None:
    if not isinstance(previous_plan, list):
        return None
    bootstrap_regression = _is_first_ordered_task(
        ctx.task
    ) and _repair_drops_bootstrap_obligations(
        previous_plan, ctx.orchestration_state.plan
    )
    placeholder_steps = (arbitration.get("immediate_repair_issues") or {}).get(
        "placeholder_only_steps"
    ) or []
    non_bootstrap_placeholder_regression = not _is_first_ordered_task(
        ctx.task
    ) and bool(placeholder_steps)
    original_issues = PlannerService.find_immediate_repair_step_issues(
        previous_plan,
        project_dir=ctx.orchestration_state.project_dir,
    )
    immediate_issues = arbitration.get("immediate_repair_issues") or {}
    stale_replace_regression = bool(
        immediate_issues.get("stale_replace_ops_steps")
        or immediate_issues.get("empty_replace_old_text_steps")
        or original_issues.get("stale_replace_ops_steps")
        or original_issues.get("empty_replace_old_text_steps")
    )
    if (
        not bootstrap_regression
        and not non_bootstrap_placeholder_regression
        and not stale_replace_regression
    ):
        return None

    blocking_original_issues = {
        key: value
        for key, value in original_issues.items()
        if key in BLOCKING_IMMEDIATE_REPAIR_ISSUE_KEYS and value
    }
    weak_steps = list(blocking_original_issues.get("weak_verification_steps") or [])
    if not weak_steps and stale_replace_regression:
        weak_steps = list(immediate_issues.get("weak_verification_steps") or [])
    allowed_coissues = {
        "weak_verification_steps",
        "stale_replace_ops_steps",
        "empty_replace_old_text_steps",
    }
    if not weak_steps or not set(blocking_original_issues).issubset(allowed_coissues):
        return None

    candidate_plan = ctx.orchestration_state.plan
    if not isinstance(candidate_plan, list):
        return None
    candidate_steps = [
        step
        for step in candidate_plan
        if isinstance(step, dict) and str(step.get("verification") or "").strip()
    ]
    candidate_steps.sort(
        key=lambda step: (
            not bool(step.get("expected_files")),
            not bool(step.get("ops")),
        )
    )
    candidate_verifications = [
        str(step.get("verification") or "").strip() for step in candidate_steps
    ]
    if stale_replace_regression and not candidate_verifications:
        candidate_verifications = [
            str(step.get("verification") or "").strip()
            for step in previous_plan
            if isinstance(step, dict)
            and str(step.get("verification") or "").strip()
            and (step.get("expected_files") or step.get("ops"))
        ]
    if not candidate_verifications:
        return None

    preserved_plan = copy.deepcopy(
        candidate_plan if stale_replace_regression else previous_plan
    )
    for weak_step_number in weak_steps:
        original_step = next(
            (
                step
                for step in preserved_plan
                if isinstance(step, dict)
                and step.get("step_number") == weak_step_number
            ),
            None,
        )
        if original_step is None:
            return None
        replacement_found = False
        matching_candidate = next(
            (
                step
                for step in candidate_steps
                if step.get("step_number") == weak_step_number
            ),
            None,
        )
        matching_verification = str(
            (matching_candidate or {}).get("verification") or ""
        ).strip()
        matching_verification_is_grounded = bool(
            matching_candidate
            and (
                matching_candidate.get("expected_files")
                or matching_candidate.get("ops")
            )
        )
        ordered_verifications = list(
            dict.fromkeys(
                (
                    [matching_verification]
                    if matching_verification and matching_verification_is_grounded
                    else []
                )
                + candidate_verifications
            )
        )
        for verification in ordered_verifications:
            trial_plan = copy.deepcopy(preserved_plan)
            trial_step = next(
                (
                    step
                    for step in trial_plan
                    if isinstance(step, dict)
                    and step.get("step_number") == weak_step_number
                ),
                None,
            )
            if trial_step is None:
                continue
            trial_step["verification"] = verification
            trial_issues = PlannerService.find_immediate_repair_step_issues(
                trial_plan,
                project_dir=ctx.orchestration_state.project_dir,
            )
            if weak_step_number not in (
                trial_issues.get("weak_verification_steps") or []
            ):
                preserved_plan = trial_plan
                replacement_found = True
                break
        if not replacement_found:
            return None
    return preserved_plan


def _preserve_bootstrap_source_materialization_plan(
    previous_plan: Any,
    candidate_plan: Any,
    *,
    required_paths: Any = (),
) -> list[dict[str, Any]] | None:
    """Restore only independently required source-write obligations."""

    if not isinstance(previous_plan, list) or not isinstance(candidate_plan, list):
        return None
    required = {str(path).strip() for path in required_paths if str(path).strip()}
    if not required:
        return None
    previous_paths = plan_source_materialization_paths(previous_plan) & required
    candidate_paths = plan_source_materialization_paths(candidate_plan)
    missing_paths = previous_paths - candidate_paths
    if not missing_paths:
        return None

    preserved_plan = copy.deepcopy(candidate_plan)
    for previous_step in previous_plan:
        if not isinstance(previous_step, dict):
            continue
        missing_operations = [
            copy.deepcopy(operation)
            for operation in previous_step.get("ops") or []
            if isinstance(operation, dict)
            and str(operation.get("op") or "")
            in {"write_file", "append_file", "replace_in_file"}
            and strip_current_directory_prefix(
                str(operation.get("path") or "").strip().rstrip("/")
            )
            in missing_paths
        ]
        if not missing_operations:
            continue
        target_step = next(
            (
                step
                for step in preserved_plan
                if isinstance(step, dict)
                and step.get("step_number") == previous_step.get("step_number")
            ),
            None,
        )
        if target_step is None and preserved_plan:
            target_step = preserved_plan[0]
        if target_step is None:
            return None
        existing_ops = list(target_step.get("ops") or [])
        existing_paths = {
            _declared_plan_path(operation.get("path"))
            for operation in existing_ops
            if isinstance(operation, dict)
        }
        target_step["ops"] = existing_ops + [
            operation
            for operation in missing_operations
            if (
                (path := _declared_plan_path(operation.get("path")))
                and path not in existing_paths
            )
        ]
        expected_files = list(target_step.get("expected_files") or [])
        expected_paths = {
            _declared_plan_path(path) for path in expected_files if str(path).strip()
        }
        for path in previous_step.get("expected_files") or []:
            normalized = _declared_plan_path(path)
            if normalized in required and normalized not in expected_paths:
                expected_files.append(path)
                expected_paths.add(normalized)
        target_step["expected_files"] = expected_files
    return preserved_plan


def _repair_drops_bootstrap_obligations(
    previous_plan: Any,
    candidate_plan: Any,
) -> bool:
    if not isinstance(previous_plan, list) or not isinstance(candidate_plan, list):
        return False

    def _expected_files(plan: list[Any]) -> set[str]:
        return {
            normalized
            for step in plan
            if isinstance(step, dict)
            for path in (step.get("expected_files") or [])
            if (normalized := _declared_plan_path(path))
        }

    def _lifecycle_obligations(plan: list[Any]) -> set[str]:
        commands = "\n".join(
            str(command or "").lower()
            for step in plan
            if isinstance(step, dict)
            for command in (step.get("commands") or [])
        )
        obligations: set[str] = set()
        if " -m venv " in f" {commands} ":
            obligations.add("venv")
        if "pip install" in commands:
            obligations.add("install")
        if "pytest" in commands:
            obligations.add("pytest")
        return obligations

    return bool(
        _expected_files(previous_plan) - _expected_files(candidate_plan)
        or _lifecycle_obligations(previous_plan)
        - _lifecycle_obligations(candidate_plan)
    )


def _reject_repair_candidate_by_bootstrap_contract(
    *,
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    arbitration: dict[str, Any],
    previous_plan: Any,
    bootstrap_verdict: Any,
    planning_phase_event: dict[str, Any] | None,
    output_text: str,
    planning_timeout_seconds: int,
    prompt_profile: str | None,
    repair_planning_output: Callable[..., Any],
) -> dict[str, Any]:
    """Arbitration rejection path: repair candidate fails Bootstrap Contract.

    Emits the repair_candidate_rejected_by_bootstrap_contract diagnostic, then
    either triggers a targeted Bootstrap Contract repair pass (if budget remains)
    or terminates planning with a specific failure reason.
    """
    bootstrap_contract = (bootstrap_verdict.details or {}).get(
        "task1_bootstrap_contract"
    ) or {}
    failed_requirements = bootstrap_contract.get("violation_codes") or []
    bootstrap_task_type = bootstrap_contract.get("bootstrap_task_type")
    expected_test_reason = bootstrap_contract.get("expected_test_reason")

    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="WARN",
        phase="planning",
        message=(
            "[ORCHESTRATION] Repair candidate rejected by Bootstrap Contract; "
            "not classified as accepted progress"
        ),
        details={
            "event": "repair_candidate_rejected_by_bootstrap_contract",
            "bootstrap_contract_passed": bootstrap_contract.get("passed"),
            "bootstrap_task_type": bootstrap_task_type,
            "classification_evidence": bootstrap_contract.get("classification_evidence")
            or {},
            "violations": list(bootstrap_contract.get("violations") or [])[:8],
            "failed_requirements": failed_requirements,
            "expected_test_reason": expected_test_reason,
            "required_artifacts": list(
                bootstrap_contract.get("required_artifacts") or []
            )[:20],
            "required_source_files": list(
                bootstrap_contract.get("required_source_files") or []
            )[:20],
            "required_test_files": list(
                bootstrap_contract.get("required_test_files") or []
            )[:20],
            "required_verification": list(
                bootstrap_contract.get("required_verification") or []
            )[:8],
        },
    )

    second_repair_reason = _get_targeted_second_repair_reason(
        retry_state=retry_state,
        plan_verdict=bootstrap_verdict,
        project_dir=ctx.orchestration_state.project_dir,
    )
    if second_repair_reason and not second_repair_reason.cap_used:
        issue_fragments = _task1_bootstrap_second_repair_rejection_reasons(
            retry_state=retry_state,
            plan_verdict=bootstrap_verdict,
            rejection_text=second_repair_reason.rejection_text,
        )
        arbitration["arbitration_action"] = "bootstrap_contract_repair"
        arbitration["reason"] = "repair_candidate_rejected_by_bootstrap_contract"
        # PER1: this candidate has been generated, parsed and rejected. Persist
        # its triplet now -- the terminal no-budget writer below is not reached
        # when the retry budget opens the planning circuit breaker first, and
        # the next dispatch overwrites nothing because each candidate carries
        # its own repair-attempt identity.  Retry behaviour is unchanged.
        _attach_failed_repair_triplet_evidence(
            ctx=ctx,
            arbitration=arbitration,
            previous_plan=previous_plan,
            output_text=output_text,
        )
        try:
            append_orchestration_event(
                project_dir=ctx.control_state_location,
                session_id=ctx.session_id,
                task_id=ctx.task_id,
                event_type=EventType.PLANNING_REPAIR_ARBITRATION,
                parent_event_id=(planning_phase_event or {}).get("event_id"),
                details=arbitration,
            )
        except Exception as exc:
            ctx.logger.warning(
                "[ORCHESTRATION] Failed to persist Bootstrap Contract "
                "rejection arbitration event: %s",
                exc,
            )
        emit_phase_event(
            ctx.orchestration_state,
            ctx.emit_live,
            level="WARN",
            phase="planning",
            message=(
                "[ORCHESTRATION] Planning repair arbitration starting targeted "
                "Bootstrap Contract repair pass"
            ),
            details={
                "reason": second_repair_reason.event_reason,
                "bootstrap_task_type": bootstrap_task_type,
                "failed_requirements": failed_requirements,
                "expected_test_reason": expected_test_reason,
                "repair_attempts": retry_state.consecutive_failures + 1,
            },
        )
        validation_knowledge_ctx = _retrieve_knowledge(
            ctx,
            trigger_phase="validation",
            knowledge_types=["failure_memory", "format_guide", "debug_case"],
            query="Task 1 Bootstrap Contract failed after repair: "
            + "; ".join(str(f) for f in failed_requirements[:3]),
            failure_signature=(
                second_repair_reason.semantic_violation_code
                or "task1_bootstrap_contract"
            ),
        )
        if validation_knowledge_ctx:
            _log_knowledge_usage(ctx, validation_knowledge_ctx, used_in_prompt=True)
        retry_state.last_repair_reason = second_repair_reason.event_reason
        planning_result = repair_planning_output(
            ctx=ctx,
            retry_state=retry_state,
            planning_timeout_seconds=planning_timeout_seconds,
            malformed_output=output_text,
            reason=f"{second_repair_reason.retry_reason}: "
            + "; ".join(str(f) for f in issue_fragments[:4]),
            rejection_reasons=issue_fragments,
            prompt_profile=prompt_profile,
            knowledge_context=(
                validation_knowledge_ctx
                if (
                    validation_knowledge_ctx
                    and validation_knowledge_ctx.retrieved_items
                )
                else None
            ),
        )
        setattr(retry_state, second_repair_reason.cap_attribute, True)
        retry_state.consecutive_failures += 1
        return {"action": "continue", "planning_result": planning_result}

    # No repair budget for Bootstrap Contract — terminate with specific reason.
    arbitration["arbitration_action"] = "reject_bootstrap_contract_no_budget"
    arbitration["reason"] = "repair_candidate_rejected_by_bootstrap_contract"
    _attach_failed_repair_triplet_evidence(
        ctx=ctx,
        arbitration=arbitration,
        previous_plan=previous_plan,
        output_text=output_text,
    )
    try:
        append_orchestration_event(
            project_dir=ctx.control_state_location,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.PLANNING_REPAIR_ARBITRATION,
            parent_event_id=(planning_phase_event or {}).get("event_id"),
            details=arbitration,
        )
    except Exception as exc:
        ctx.logger.warning(
            "[ORCHESTRATION] Failed to persist Bootstrap Contract "
            "no-budget rejection event: %s",
            exc,
        )
    ctx.orchestration_state.status = OrchestrationStatus.ABORTED
    ctx.orchestration_state.abort_reason = (
        "Repair candidate rejected by Bootstrap Contract: "
        + "; ".join(str(f) for f in failed_requirements[:3])
    )
    failure_reason = (
        "Planning repair produced a Bootstrap Contract-invalid candidate: "
        + "; ".join(str(f) for f in failed_requirements[:4])
    )
    _finalize_planning_terminal_failure(
        ctx=ctx,
        failure_type="repair_candidate_rejected_by_bootstrap_contract",
        failure_reason=failure_reason,
        planning_root_cause=_terminal_planning_root_cause(retry_state),
    )
    if ctx.restore_workspace_snapshot_if_needed:
        ctx.restore_workspace_snapshot_if_needed(
            "repair candidate rejected by Bootstrap Contract"
        )
    return {
        "action": "return",
        "result": {
            "status": "failed",
            "reason": "repair_candidate_rejected_by_bootstrap_contract",
        },
    }


def _attach_failed_repair_triplet_evidence(
    *,
    ctx: OrchestrationRunContext,
    arbitration: dict[str, Any],
    previous_plan: Any,
    output_text: str,
) -> None:
    """Persist the failed repair triplet for the candidate just rejected.

    Diagnostic only: an evidence failure never changes the planning verdict,
    the retry budget, or any arbitration decision.  A missing pending record is
    a join defect, so it is reported explicitly instead of passing silently.
    """
    repair_attempt = int(arbitration.get("repair_attempts") or 1)
    evidence_seq = int(getattr(ctx, "planning_repair_evidence_seq", 0) or 0)
    try:
        artifact_ref = write_failed_planning_repair_triplet(
            project_dir=ctx.orchestration_state.project_dir,
            control_state_location=ctx.control_state_location,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            evidence_seq=evidence_seq,
            repair_attempt=repair_attempt,
            previous_plan=previous_plan,
            repaired_plan=ctx.orchestration_state.plan,
            repaired_output_text=output_text,
            arbitration=arbitration,
        )
    except Exception as exc:
        ctx.logger.warning(
            "[ORCHESTRATION] Failed to persist planning repair triplet evidence: %s",
            exc,
        )
        return
    if artifact_ref:
        arbitration["planning_repair_evidence"] = artifact_ref
        return
    ctx.logger.warning(
        "[ORCHESTRATION] No pending planning repair triplet for "
        "session_id=%s task_id=%s evidence_seq=%s repair_attempt=%s (%s); "
        "failed-repair evidence was not persisted for this candidate.",
        ctx.session_id,
        ctx.task_id,
        evidence_seq,
        repair_attempt,
        arbitration.get("arbitration_action"),
    )
    arbitration["planning_repair_evidence_missing"] = {
        "evidence_seq": evidence_seq,
        "repair_attempt": repair_attempt,
        "reason": "no_pending_planning_repair_triplet",
    }


def _emit_planning_repair_arbitration(
    ctx: OrchestrationRunContext,
    *,
    arbitration: dict[str, Any],
    planning_phase_event: dict[str, Any] | None,
) -> None:
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message=(
            "[ORCHESTRATION] Planning repair arbitration classified "
            "candidate progress"
        ),
        details=arbitration,
    )
    try:
        append_orchestration_event(
            project_dir=ctx.control_state_location,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.PLANNING_REPAIR_ARBITRATION,
            parent_event_id=(planning_phase_event or {}).get("event_id"),
            details=arbitration,
        )
    except Exception as exc:
        ctx.logger.warning(
            "[ORCHESTRATION] Failed to persist planning repair "
            "arbitration event: %s",
            exc,
        )


def _materialization_regression_paths(
    arbitration: dict[str, Any],
    project_dir: str | Path | None = None,
    *,
    task_text: str = "",
    planner_contract: Any = None,
) -> list[str]:
    """Return required source the repair no longer materializes.

    The previous Plan was rejected, so its targets are proposals.  A repair that
    leaves no source change is a regression.  One that moves the change must
    keep a dropped path only if the Task or planner contract names it, or if it
    is a missing module that the project's own tests import (Phase 12H).
    """

    materialization = arbitration.get("source_materialization")
    if not isinstance(materialization, dict):
        return []
    if materialization.get("status") not in {"removed", "moved"}:
        return []
    previous_paths = [
        str(path).strip()
        for path in (materialization.get("previous_paths") or [])
        if str(path).strip()
    ]
    repaired_paths = {
        str(path).strip()
        for path in (materialization.get("repaired_paths") or [])
        if str(path).strip()
    }
    if not previous_paths:
        return []
    dropped = [
        path
        for path in previous_paths
        if path not in repaired_paths
        and _is_required_source_materialization_path(path, project_dir)
    ]
    if not dropped or materialization.get("status") == "removed":
        return dropped
    named = set(
        planner_expected_source_paths(
            task_description=task_text, planner_contract=planner_contract
        )
    )
    root = Path(str(project_dir or "."))
    return [
        path
        for path in dropped
        if path in named or is_missing_module_the_tests_import(root, path)
    ]


def _is_required_source_materialization_path(
    path: str,
    project_dir: str | Path | None = None,
) -> bool:
    normalized = str(path or "").strip()
    if not normalized:
        return False
    root = Path(str(project_dir or "."))
    return is_concrete_source_materialization_path(normalized, root)
