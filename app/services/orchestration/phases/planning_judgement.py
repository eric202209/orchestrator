"""Decide whether a Planning answer is a Plan that may run.

One answer passes one sequence: read it, normalise it, ground it in the current
source, check it.  The first thing that is wrong ends the sequence with one
``PlanRejected``, which says what is wrong and whether the model may correct it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.phases.plan_target_refinement import (
    show_plan_targets,
)
from app.services.orchestration.phases.planning_guidance_enforcement import (
    plan_guidance_violations,
)
from app.services.orchestration.phases.planning_plan_shape import (
    malformed_verification_reasons,
    prune_unmaterialized_expected_files,
)
from app.services.orchestration.phases.planning_support import (
    BLOCKING_IMMEDIATE_REPAIR_ISSUE_KEYS,
    PROVIDER_OUTPUT_LENGTH_LIMITED,
    TRUNCATED_PLAN_REPAIR_REJECTION_REASON,
    _coerce_output_text,
    _immediate_repair_issue_fragments,
    _is_repairable_malformed_shell_quoting_violation,
    _planner_workspace_identity,
    _semantic_codes_for_immediate_repair_issues,
    _validate_planning_plan,
    apply_replace_anchor_realignment,
    record_planning_parse_result,
    reject_length_limited_plan,
)
from app.services.orchestration.phases.planning_task1_bootstrap import (
    apply_task1_brittle_inline_python_normalization,
    is_first_ordered_task,
    normalize_task1_bootstrap_plan_for_json_stability,
    plan_has_brittle_inline_python_verification,
    reconcile_task1_bootstrap_plan,
    task1_bootstrap_contract_passed,
    task1_plan_failed_only_brittle_command_shape,
)
from app.services.orchestration.phases.planning_verification import (
    _strengthen_weak_expected_file_verifications,
)
from app.services.orchestration.phases.read_only_fallbacks import (
    _read_only_stage_fallback_plan,
)
from app.services.orchestration.planning.normalization import (
    normalize_appends_after_main_guard,
    normalize_insertions_below_decorators,
    normalize_existing_file_target_plan,
    normalize_stale_replace_ops_to_small_file_writes,
)
from app.services.orchestration.planning.plan_checks import settle_plan_checks
from app.services.orchestration.planning.plan_correction import (
    replace_mismatch_reasons,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.semantic_target_inventory import (
    provider_selector_problems,
)
from app.services.orchestration.phases.post_plan_source_grounding import (
    DETAIL_REPLACE_OLD_TEXT_ABSENT,
    FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE,
    ground_post_plan_source_materialization,
)
from app.services.orchestration.types import OrchestrationRunContext

GROUNDING_REJECTED = "post_plan_grounding_rejected_after_repair"
INVALID_COMMANDS = "planning_invalid_commands_after_repair"
VALIDATION_FAILED = "planning_validation_failed_after_repair"

_READ_ONLY_STAGE_DETAILS = (
    "read_only_stage_mutation_steps",
    "missing_workspace_expected_files",
    "unmaterialized_expected_files",
    "read_only_stage_failable_probe_steps",
    "weak_verification_steps",
)
# What the Validator found, for the reasons that do not say it themselves.
_DETAILS_FOR_CORRECTION = {
    "missing_verification_steps": "Steps without any verification",
    "weak_verification_steps": "Steps whose verification proves nothing",
    "missing_commands_steps": "Steps with neither a command nor ops",
    "placeholder_source_write_ops": "Placeholder content instead of real code",
    "physical_src_import_details": "Import the package itself, not `src.`",
    "corrected_fragments": "Paths relative to the workspace root, by step",
    "nested_project_root_names": "Write into the workspace root, not a new folder",
}


@dataclass
class PlanRejected(Exception):
    """One answer that may not run, and why."""

    code: str
    reasons: list[str]
    # How the attempt ends when this is not corrected.
    failure_type: str
    output_text: str = ""
    correctable: bool = True
    # The previous answer still stands as the thing to correct.
    codes: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    verdict: Any = None
    result: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__init__("; ".join(self.reasons[:4]))


@dataclass
class ReadPlan:
    steps: list[dict[str, Any]]
    output_text: str
    strategy: str


def _note(ctx: OrchestrationRunContext, message: str, details: dict[str, Any]) -> None:
    ctx.logger.info("[ORCHESTRATION] %s: %s", message, details)
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message=f"[ORCHESTRATION] {message}",
        details=details,
    )


def read_plan(
    ctx: OrchestrationRunContext,
    planning_result: dict[str, Any],
    *,
    timeout_seconds: int,
    extract_structured_text: Callable[[Any], str],
    extract_plan_steps: Callable[[Any], Any],
    looks_like_truncated_multistep_plan: Callable[[str, Any], bool],
) -> ReadPlan:
    """Parse one answer into steps, or reject it for its form."""

    output_text = _coerce_output_text(
        ctx=ctx,
        planning_result=planning_result,
        output_result=planning_result.get("output", {}),
        extract_structured_text=extract_structured_text,
    )
    success, plan_data, strategy = ctx.error_handler.attempt_json_parsing(
        output_text, context="planning"
    )
    parse_metadata = dict(
        getattr(ctx.error_handler, "last_planning_parse_metadata", {}) or {}
    ) or {
        "status": "accepted" if success else "rejected",
        "failure_category": None,
        "serialization_normalization_applied": False,
        "normalized_structure_sha256": None,
        "parser_strategy": strategy or "strict_json",
    }
    length_limited = reject_length_limited_plan(planning_result, parse_metadata)
    if length_limited:
        success, plan_data, strategy = False, None, PROVIDER_OUTPUT_LENGTH_LIMITED
    record_planning_parse_result(
        ctx=ctx,
        planning_result=planning_result,
        parse_metadata=parse_metadata,
        parsed_plan=plan_data,
        success=success,
        strategy_info=strategy,
    )
    if not success and not length_limited:
        workspace_plan = PlannerService.maybe_load_workspace_plan(
            output_text=output_text,
            project_dir=ctx.orchestration_state.project_dir,
            logger=ctx.logger,
        )
        if workspace_plan is not None:
            success, plan_data = True, workspace_plan
            strategy = "Recovered plan from workspace plan.json"
    if (
        not success
        and PlannerService.reports_timeout_or_overflow(planning_result, output_text)
        and not PlannerService.looks_salvageable_planning_output(output_text)
    ):
        raise TimeoutError(
            "OpenClaw planning failed because the local session file was locked"
            if PlannerService.is_openclaw_lock_contention(planning_result)
            else f"Planning timed out or exceeded context after {timeout_seconds}s"
        )
    if not success:
        raise PlanRejected(
            code="json_parse_failed",
            reasons=(
                [TRUNCATED_PLAN_REPAIR_REJECTION_REASON]
                if length_limited
                else PlannerService.describe_planning_contract_violations(
                    output_text=output_text,
                    parse_success=False,
                    strategy_info=strategy,
                )
            ),
            failure_type="planning_json_error",
            output_text=output_text,
            details={"strategy": strategy},
        )
    steps = extract_plan_steps(plan_data)
    if not isinstance(steps, list) or not steps:
        raise PlanRejected(
            code="unexpected_plan_shape",
            reasons=["The answer is not a JSON array of step objects."],
            failure_type="planning_json_error",
            output_text=output_text,
        )
    if looks_like_truncated_multistep_plan(output_text, steps):
        raise PlanRejected(
            code="truncated_multistep_plan",
            reasons=["Only one of the steps in the answer could be read."],
            failure_type="truncated_multistep_plan_after_retry",
            output_text=output_text,
        )
    shape_errors = malformed_verification_reasons(steps)
    if shape_errors:
        raise PlanRejected(
            code="planning_verification_shape_invalid",
            reasons=shape_errors,
            failure_type=VALIDATION_FAILED,
            output_text=output_text,
        )
    return ReadPlan(steps=steps, output_text=output_text, strategy=strategy)


def normalize_plan(
    ctx: OrchestrationRunContext,
    read: ReadPlan,
    *,
    normalize_plan_with_live_logging: Callable[..., Any],
    workspace_violation_error_cls: type[Exception],
) -> None:
    """Bring the steps into the form execution uses; stores ``state.plan``."""

    from app.services.agents.agent_runtime import resolve_execution_topology_for_role

    project_dir = ctx.orchestration_state.project_dir
    steps, settled = settle_plan_checks(
        read.steps,
        project_dir=Path(project_dir),
        execution_topology=resolve_execution_topology_for_role(
            getattr(ctx, "db", None)
        ),
        # The user's own text, never a reviewer's note: as Completion reads it.
        task_text=str(getattr(ctx, "acceptance_task_prompt", None) or ctx.prompt or ""),
    )
    if settled.get("changed"):
        read.steps, read.output_text = steps, json.dumps(steps, ensure_ascii=False)
        _note(ctx, "Kept the checks of the Plan that can run here", settled)
    if problems := provider_selector_problems(steps):
        # Where an edit applies is never taken from an answer.
        failure_type = "planning_semantic_target_contract_violation"
        raise PlanRejected(
            code=failure_type,
            reasons=problems,
            failure_type=failure_type,
            output_text=read.output_text,
        )
    steps = _strengthen_weak_expected_file_verifications(
        PlannerService.sanitize_common_plan_issues(steps)
    )
    steps, report = normalize_existing_file_target_plan(steps, project_dir=project_dir)
    if report.get("changed"):
        _note(ctx, "Normalized plan file targets to existing paths", report)
    steps, report = normalize_appends_after_main_guard(steps, project_dir=project_dir)
    if report.get("changed"):
        _note(ctx, "Placed added tests before the main guard of their file", report)
    steps, report = normalize_insertions_below_decorators(
        steps, project_dir=project_dir, task_text=str(ctx.prompt or "")
    )
    if report.get("changed"):
        _note(ctx, "Placed added code above the decorators below it", report)
    steps = apply_replace_anchor_realignment(ctx, steps)
    steps, report = normalize_stale_replace_ops_to_small_file_writes(
        steps, project_dir=project_dir
    )
    if report.get("changed"):
        _note(ctx, "Converted stale replace ops to guarded small-file writes", report)
    try:
        ctx.orchestration_state.plan = normalize_plan_with_live_logging(
            ctx.db,
            ctx.session_id,
            ctx.task_id,
            steps,
            project_dir,
            ctx.logger,
            ctx.session_instance_id,
            "Planning output",
        )
    except workspace_violation_error_cls as exc:
        if not _is_repairable_malformed_shell_quoting_violation(exc):
            raise
        raise PlanRejected(
            code="malformed_shell_quoting",
            reasons=[f"A command has unmatched shell quoting: {str(exc)[:300]}"],
            failure_type=INVALID_COMMANDS,
            output_text=read.output_text,
            codes=["malformed_shell_quoting"],
        ) from exc


def ground_plan(ctx: OrchestrationRunContext, read: ReadPlan) -> None:
    """Require authoritative current source for every file the Plan changes."""

    grounding = ground_post_plan_source_materialization(
        ctx.orchestration_state.plan,
        project_dir=ctx.orchestration_state.project_dir,
        source_materialization=ctx.planner_source_materialization,
        workspace_identity=_planner_workspace_identity(ctx),
    )
    if grounding.ok:
        ctx.planner_source_materialization = grounding.materialization
        return
    code = grounding.failure_code or "post_plan_grounding_failed"
    correctable = grounding.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE
    path = grounding.failure_path or "an existing file"
    if correctable:
        # The author of the correction sees the places it meant to change.
        show_plan_targets(ctx)
    if grounding.failure_detail == DETAIL_REPLACE_OLD_TEXT_ABSENT:
        reason = f"The `old` text of a replace_in_file does not occur in {path}."
    else:
        reason = (
            f"The change of {path} cannot be admitted: "
            f"{grounding.failure_detail or 'its current source was not shown'}."
        )
    raise PlanRejected(
        code=code,
        reasons=[reason],
        failure_type=GROUNDING_REJECTED if correctable else code,
        output_text=read.output_text,
        correctable=correctable,
        codes=[code],
        details=grounding.to_dict(),
    )


def check_plan(
    ctx: OrchestrationRunContext, read: ReadPlan, *, guidance_enforced: bool
) -> None:
    """Reject steps that cannot be executed and unheeded Operator Guidance."""

    issues = {
        key: value
        for key, value in PlannerService.find_immediate_repair_step_issues(
            ctx.orchestration_state.plan,
            project_dir=ctx.orchestration_state.project_dir,
            source_materialization=ctx.planner_source_materialization,
        ).items()
        if key in BLOCKING_IMMEDIATE_REPAIR_ISSUE_KEYS and value
    }
    if issues:
        raise PlanRejected(
            code="plan_contains_immediate_repair_issues",
            reasons=_immediate_repair_issue_fragments(ctx, issues),
            failure_type=INVALID_COMMANDS,
            output_text=read.output_text,
            codes=_semantic_codes_for_immediate_repair_issues(issues),
            details=dict(issues),
        )
    # Execution refuses to guess which place is meant, so ask while Planning can
    # still answer.
    ambiguous = replace_mismatch_reasons(
        ctx.orchestration_state.plan,
        Path(ctx.orchestration_state.project_dir),
        ambiguous_only=True,
    )
    if ambiguous:
        raise PlanRejected(
            code="replace_target_ambiguous",
            reasons=ambiguous,
            failure_type=INVALID_COMMANDS,
            output_text=read.output_text,
            codes=["replace_target_ambiguous"],
        )
    violations = plan_guidance_violations(ctx)
    if not violations:
        return
    if not guidance_enforced:
        raise PlanRejected(
            code="guidance_violation",
            reasons=violations,
            failure_type=VALIDATION_FAILED,
            output_text=read.output_text,
        )
    ctx.logger.warning(
        "[GUIDANCE_PLAN_VALIDATION] Plan still violates guidance after "
        "correction (%d rule(s)); proceeding: %s",
        len(violations),
        "; ".join(violations[:2]),
    )


def _correction_reasons(verdict: Any) -> list[str]:
    details = verdict.details or {}
    reasons = [str(reason) for reason in verdict.reasons or []]
    # The verdict's own reason describes only the first unsupported command.
    reasons += [
        str(reason)
        for reason in (details.get("unsupported_step_command_reasons") or {}).values()
    ]
    reasons += [
        f"{label}: {json.dumps(details[key], default=str, ensure_ascii=False)[:500]}"
        for key, label in _DETAILS_FOR_CORRECTION.items()
        if details.get(key)
    ]
    return list(dict.fromkeys(reason for reason in reasons if reason.strip()))


def validate_plan(ctx: OrchestrationRunContext, read: ReadPlan) -> Any:
    """The Validator's verdict, after normalisations that need its findings."""

    def judge() -> Any:
        return _validate_planning_plan(
            ctx, ctx.orchestration_state.plan, read.output_text
        )

    def replace_plan(plan: list[dict[str, Any]]) -> None:
        ctx.orchestration_state.plan = plan
        read.output_text = json.dumps(plan)

    verdict = judge()
    unmaterialized = (verdict.details or {}).get("unmaterialized_expected_files")
    if not verdict.accepted and unmaterialized:
        pruned, report = prune_unmaterialized_expected_files(
            ctx.orchestration_state.plan, unmaterialized
        )
        if report.get("changed"):
            _note(ctx, "Pruned unmaterialized expected_files from plan", report)
            replace_plan(pruned)
            verdict = judge()
    details = verdict.details or {}
    if not verdict.accepted and any(
        details.get(key) for key in _READ_ONLY_STAGE_DETAILS
    ):
        fallback = _read_only_stage_fallback_plan(ctx)
        if fallback:
            _note(
                ctx,
                "Replaced mutating read-only stage plan with an inspection plan",
                {
                    "reason": "read_only_stage_plan_normalized",
                    "workflow_stage": ctx.workflow_stage,
                    **{key: details.get(key) for key in _READ_ONLY_STAGE_DETAILS},
                },
            )
            replace_plan(fallback)
            verdict = judge()
    if not is_first_ordered_task(ctx.task):
        return verdict
    if not verdict.accepted and plan_has_brittle_inline_python_verification(verdict):
        reconciled = apply_task1_brittle_inline_python_normalization(ctx, verdict)
        if reconciled is not None:
            verdict = reconciled
            read.output_text = json.dumps(ctx.orchestration_state.plan)
    if (
        not verdict.accepted
        and task1_bootstrap_contract_passed(verdict)
        and task1_plan_failed_only_brittle_command_shape(verdict)
    ):
        reconciled = reconcile_task1_bootstrap_plan(
            ctx,
            normalize=normalize_task1_bootstrap_plan_for_json_stability,
            reason="task1_bootstrap_json_stability_normalized",
            message=(
                "[ORCHESTRATION] Normalized Task 1 bootstrap plan by preferring "
                "typed file ops over malformed shell command text"
            ),
        )
        if reconciled is not None:
            verdict = reconciled
            read.output_text = json.dumps(ctx.orchestration_state.plan)
    return verdict


def reject_verdict(verdict: Any, read: ReadPlan) -> None:
    if verdict.accepted:
        return
    raise PlanRejected(
        code="plan_validation_failed",
        reasons=_correction_reasons(verdict),
        failure_type=VALIDATION_FAILED,
        output_text=read.output_text,
        codes=list((verdict.details or {}).get("semantic_violation_codes") or []),
        details=dict(verdict.details or {}),
        verdict=verdict,
    )
