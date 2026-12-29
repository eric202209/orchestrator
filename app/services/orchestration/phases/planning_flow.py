"""Planning-phase orchestration flow."""

from __future__ import annotations

import json
from functools import partial
from typing import Any, Callable, Dict

from celery.exceptions import SoftTimeLimitExceeded

from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.state.persistence import (
    append_orchestration_event,
    maybe_emit_divergence_detected,
    record_validation_verdict,
    write_orchestration_state_snapshot,
)
from app.services.orchestration.planning.planner import (
    PlannerService,
    PlanningRepairBudgetExceeded,
    PlanningRepairOutputContractViolation,
)
from app.services.orchestration.planning.planner_contract_registry import (
    planner_grounding_evidence,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.planning import read_only_discovery
from app.services.orchestration.phases.planning_grounding_integration import (
    prepare_planning_source_context as _prepare_planning_source_context,
)
from app.services.orchestration.policy import clamp_planning_timeout
from app.services.orchestration.task_rules import get_workflow_profile
from app.services.orchestration.workflow_profiles import get_workflow_phases
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.validation.validator import (
    ValidatorService,
)
from app.services.orchestration.validation.workspace_guard import (
    TaskOperationContractViolation,
)
from app.services.orchestration.prompt_templates import OrchestrationStatus
from app.services.orchestration.phases.planning_verification import (
    admit_baseline_verification,
    baseline_unusable_repair_verdict,
)
from app.services.orchestration.phases.planning_knowledge import (
    _log_knowledge_usage,
    _retrieve_knowledge,
)
from app.services.orchestration.phases.planning_task1_bootstrap import (
    emit_task1_bootstrap_contract_event as _emit_task1_bootstrap_contract_event,
)
from app.services.orchestration.phases.planning_correction import (
    correction_problems,
    request_plan_correction,
)
from app.services.orchestration.phases.planning_judgement import (
    INVALID_COMMANDS,
    PlanRejected,
    check_plan,
    ground_plan,
    normalize_plan,
    read_plan,
    reject_verdict,
    validate_plan,
)
from app.services.orchestration.phases.reviewed_change import (
    request_reviewed_correction,
    reviewed_change,
    show_known_source,
)
from app.services.orchestration.planning.repair_evidence import (
    write_failed_planning_repair_triplet,
)
from app.services.orchestration.phases.planning_phase_persistence import (
    emit_planning_phase_ended,
    emit_planning_phase_finished as _emit_planning_phase_finished,
)
from app.services.orchestration.phases.planning_support import (  # noqa: F401 - Worker entry point
    refuse_without_generated_code_execution,
    refuse_without_required_tests,
)
from app.services.orchestration.phases.planning_support import (
    _PlanningRetryState,
    _build_reasoning_artifact,
    _classify_planning_timeout_failure,
    classify_planning_failure_taxonomy,
    _compress_project_context_for_planning,
    _coerce_output_text as __coerce_output_text,
    _count_prior_failed_planning_executions,
    _emit_planning_diagnostics_contract_violation,
    _finalize_planning_terminal_failure,
    refuse_immutable_planner_contract,
    _planning_invalid_commands_after_repair_details,
    _plan_contract_diagnostics,
    _planning_root_cause_from_immediate_repair_issues,
    _planning_root_cause_from_plan_verdict,
    _record_planning_root_cause,
    request_plan,
    _terminal_validation_failure_details,
    _terminalize_open_planning_circuit,
    _usable_knowledge_context,
    _provider_prompt_observability,
)

# One Plan is corrected at most twice, and only while the correction changes
# what is wrong.
MAX_PLAN_CORRECTIONS = 2

prepare_discovery_context = read_only_discovery.prepare_discovery_context


class _PlanningStopped(Exception):
    """Planning ended; ``result`` is what the phase returns."""

    def __init__(self, result: Dict[str, Any]):
        super().__init__(str(result.get("reason")))
        self.result = result


def _abort_planning(
    ctx: OrchestrationRunContext,
    *,
    failure_type: str,
    failure_reason: str,
    planning_root_cause: str | None = None,
    details: Dict[str, Any] | None = None,
    finished_status: str | None = None,
    parent_event: Any = None,
    summarize: bool = False,
) -> Dict[str, Any]:
    """End Planning without a Plan: state, event, attempt row, workspace."""

    ctx.logger.error(
        "[ORCHESTRATION] Planning ended (%s): %s", failure_type, failure_reason
    )
    ctx.orchestration_state.status = OrchestrationStatus.ABORTED
    ctx.orchestration_state.abort_reason = failure_reason
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="ERROR",
        phase="planning",
        message=f"[ORCHESTRATION] Planning ended without a Plan: {failure_reason}",
        details={
            "reason": failure_type,
            "planning_root_cause": planning_root_cause or "unknown",
            **(details or {}),
        },
    )
    if finished_status is not None:
        emit_planning_phase_ended(
            ctx,
            details={
                "status": finished_status,
                "planning_root_cause": planning_root_cause or "unknown",
            },
            planning_phase_event=parent_event,
        )
    _finalize_planning_terminal_failure(
        ctx=ctx,
        failure_type=failure_type,
        failure_reason=failure_reason,
        planning_root_cause=planning_root_cause,
        generate_failure_summary=summarize,
    )
    if ctx.restore_workspace_snapshot_if_needed:
        ctx.restore_workspace_snapshot_if_needed(
            f"planning ended: {failure_type.replace('_', ' ')}"
        )
    return {"status": "failed", "reason": failure_type}


def _admit_on_baseline(
    ctx: OrchestrationRunContext, verdict: Any, results_cache: Dict[Any, Any]
) -> Any:
    admission = admit_baseline_verification(
        ctx, ctx.orchestration_state.plan, results_cache=results_cache
    )
    if admission["reason"] not in {
        "no_admitted_pytest_command",
        "contained_route_unavailable",
    }:
        emit_phase_event(
            ctx.orchestration_state,
            ctx.emit_live,
            level="WARN" if admission["unusable"] else "INFO",
            phase="planning",
            message=(
                "[ORCHESTRATION] Baseline verification admission: "
                f"{admission['status']}"
            ),
            details={
                "reason": "baseline_verification_admission",
                "admission": admission,
            },
        )
    if admission["unusable"]:
        return baseline_unusable_repair_verdict(verdict, admission)
    if admission["status"] == "checked":
        verdict.details["baseline_verification_admission"] = admission
    return verdict


def _record_verdict(
    ctx: OrchestrationRunContext,
    planning_result: Dict[str, Any],
    verdict: Any,
    planning_phase_event: Any,
) -> None:
    parent_event_id = (planning_phase_event or {}).get("event_id")
    record_validation_verdict(
        ctx.db,
        ctx.session_id,
        ctx.task_id,
        ctx.orchestration_state,
        verdict.verdict,
        parent_event_id=parent_event_id,
    )
    PlannerService.record_planning_validation_evidence(
        planning_result, plan_verdict=verdict
    )
    _emit_task1_bootstrap_contract_event(ctx, verdict)
    if not verdict.accepted or verdict.warning:
        try:
            maybe_emit_divergence_detected(
                project_dir=ctx.orchestration_state.project_dir,
                session_id=ctx.session_id,
                task_id=ctx.task_id,
                parent_event_id=parent_event_id,
            )
        except Exception as exc:
            ctx.logger.debug(
                "[ORCHESTRATION] Failed to emit planning divergence signal: %s", exc
            )
    ctx.db.commit()
    _emit_planning_phase_finished(
        ctx, plan_verdict=verdict, planning_phase_event=planning_phase_event
    )


def _correct_or_stop(
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    rejected: PlanRejected,
    *,
    repeated: bool,
    timeout_seconds: int,
) -> Dict[str, Any]:
    """The only answer to a rejected Plan: one correction, or the end."""

    root_cause = _record_planning_root_cause(
        retry_state,
        (
            _planning_root_cause_from_plan_verdict(rejected.verdict)
            if rejected.verdict is not None
            else _planning_root_cause_from_immediate_repair_issues(rejected.details)
        ),
    )
    _emit_planning_diagnostics_contract_violation(
        ctx,
        reason=rejected.code,
        contract_violations=rejected.reasons,
        semantic_violation_codes=rejected.codes,
        contract_diagnostics=_plan_contract_diagnostics(rejected.details),
        output_text=rejected.output_text,
        strategy_info=rejected.code,
    )
    refused = ""
    while (
        rejected.correctable
        and not repeated
        and retry_state.corrections < MAX_PLAN_CORRECTIONS
    ):
        retry_state.last_repair_reason = rejected.code
        retry_state.consecutive_failures += 1
        if retry_state.circuit_open:
            # The answer could not be used, so it is not asked for.
            return {"output": rejected.output_text}
        retry_state.corrections += 1
        try:
            return request_plan_correction(
                ctx,
                previous_output=rejected.output_text,
                reasons=rejected.reasons,
                refused_correction=refused,
                timeout_seconds=timeout_seconds,
            )
        except PlanningRepairOutputContractViolation as exc:
            ctx.logger.warning("[ORCHESTRATION] %s", exc)
            if retry_state.corrections >= MAX_PLAN_CORRECTIONS:
                _persist_failed_correction(ctx, retry_state, rejected)
                raise _PlanningStopped(
                    _abort_planning(
                        ctx,
                        failure_type="repair_output_contract_violation",
                        failure_reason=str(exc),
                        planning_root_cause=root_cause,
                    )
                ) from exc
            refused = str(exc)

    corrected = retry_state.corrections > 0
    if corrected:
        _persist_failed_correction(ctx, retry_state, rejected)
    details = {
        "planning_root_cause": root_cause,
        "code": rejected.code,
        "corrections": retry_state.corrections,
        "failure_taxonomy": classify_planning_failure_taxonomy(
            failure_type=rejected.failure_type,
            parse_success=rejected.failure_type != "planning_json_error",
            repair_attempted=corrected,
        ),
    }
    if rejected.failure_type == INVALID_COMMANDS:
        details.update(
            _planning_invalid_commands_after_repair_details(
                plan=ctx.orchestration_state.plan,
                blocking_repair_issues=rejected.details,
                source_materialization=ctx.planner_source_materialization,
            )
        )
    elif rejected.verdict is not None:
        details.update(
            _terminal_validation_failure_details(
                rejected.verdict,
                plan=ctx.orchestration_state.plan,
                source_materialization=ctx.planner_source_materialization,
            )
        )
    result = _abort_planning(
        ctx,
        failure_type=rejected.failure_type,
        failure_reason=(
            ("The Plan is still rejected after correction: " if corrected else "")
            + "; ".join(rejected.reasons[:4])
        ),
        planning_root_cause=root_cause,
        details=details,
    )
    raise _PlanningStopped({**result, **rejected.result})


def _persist_failed_correction(
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    rejected: PlanRejected,
) -> None:
    """Keep the redacted request and answer; never changes the outcome."""

    try:
        write_failed_planning_repair_triplet(
            project_dir=ctx.orchestration_state.project_dir,
            control_state_location=ctx.control_state_location,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            evidence_seq=ctx.planning_repair_evidence_seq,
            repair_attempt=retry_state.corrections,
            previous_plan=None,
            repaired_plan=ctx.orchestration_state.plan,
            repaired_output_text=rejected.output_text,
            arbitration={"rejected": rejected.code, "reasons": rejected.reasons[:8]},
        )
    except Exception as exc:
        ctx.logger.warning(
            "[ORCHESTRATION] Failed to persist Plan correction evidence: %s", exc
        )


def _finish_planning(
    ctx: OrchestrationRunContext,
    *,
    strategy: str,
    workspace_review: Dict[str, Any],
    planning_phase_event: Any,
) -> Dict[str, Any]:
    """Persist the accepted Plan."""

    plan = ctx.orchestration_state.plan
    artifact = _build_reasoning_artifact(ctx=ctx, workspace_review=workspace_review)
    verdict = ValidatorService.validate_reasoning_artifact(
        artifact, plan=plan, validation_severity=ctx.validation_severity
    )
    parent_event_id = (planning_phase_event or {}).get("event_id")
    record_validation_verdict(
        ctx.db,
        ctx.session_id,
        ctx.task_id,
        ctx.orchestration_state,
        verdict,
        parent_event_id=parent_event_id,
    )
    if not verdict.accepted:
        return _abort_planning(
            ctx,
            failure_type="reasoning_artifact_validation_failed",
            failure_reason="Structured reasoning artifact failed validation: "
            + "; ".join(verdict.reasons[:4]),
        )
    ctx.orchestration_state.reasoning_artifact = artifact
    try:
        append_orchestration_event(
            project_dir=ctx.control_state_location,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.REASONING_ARTIFACT_GENERATED,
            parent_event_id=parent_event_id,
            details={
                "intent": artifact.get("intent"),
                "workspace_fact_count": len(artifact.get("workspace_facts", [])),
                "planned_action_count": len(artifact.get("planned_actions", [])),
                "verification_count": len(artifact.get("verification_plan", [])),
                "validation_status": verdict.status,
            },
        )
    except Exception as exc:
        ctx.logger.debug(
            "[ORCHESTRATION] Failed to persist reasoning artifact event: %s", exc
        )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message=f"[ORCHESTRATION] Generated {len(plan)} steps in plan",
        details={"steps": len(plan), "strategy": strategy},
    )
    ctx.task.steps = json.dumps(plan)
    ctx.task.current_step = 0
    ctx.db.commit()
    return {"status": "completed"}


def execute_planning_phase(
    *,
    ctx: OrchestrationRunContext,
    workspace_review: Dict[str, Any],
    extract_structured_text: Callable[[Any], str],
    extract_plan_steps: Callable[[Any], Any],
    looks_like_truncated_multistep_plan: Callable[[str, Any], bool],
    normalize_plan_with_live_logging: Callable[..., Any],
    workspace_violation_error_cls: type[Exception],
) -> Dict[str, Any]:
    ctx.logger.info("[ORCHESTRATION] Phase 1: PLANNING - generating step plan")
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message="[ORCHESTRATION] Phase 1: PLANNING - generating step plan",
        details={
            "project_context_chars": len(ctx.orchestration_state.project_context or ""),
            "task_chars": len(ctx.prompt or ""),
            "planner_grounding": planner_grounding_evidence(
                ctx.planner_contract,
                runtime_context={
                    "session_id": ctx.session_id,
                    "task_id": ctx.task_id,
                    "task_execution_id": ctx.task_execution_id,
                    "stage": "planning_phase_start",
                },
            ),
        },
    )
    planning_phase_event = None
    try:
        planning_phase_event = append_orchestration_event(
            project_dir=ctx.control_state_location,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.PHASE_STARTED,
            details={"phase": "planning"},
        )
        write_orchestration_state_snapshot(
            project_dir=ctx.orchestration_state.project_dir,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            orchestration_state=ctx.orchestration_state,
            trigger="phase_started",
            related_event_id=planning_phase_event.get("event_id"),
        )
    except Exception as exc:
        ctx.logger.debug(
            "[ORCHESTRATION] Failed to persist planning phase start event/snapshot: %s",
            exc,
        )

    # Persisted failures are settled before this attempt starts, so an already
    # open breaker is refused before Discovery or Planning spends a request.
    persisted_failures = _count_prior_failed_planning_executions(ctx)
    retry_state = _PlanningRetryState(persisted_failures=persisted_failures)
    if persisted_failures > 0:
        ctx.logger.warning(
            "[ORCHESTRATION] session_id=%s task_id=%s "
            "persisted_planning_failures=%d — circuit breaker seeded from DB",
            ctx.session_id,
            ctx.task_id,
            persisted_failures,
        )
    if retry_state.circuit_open:
        return _terminalize_open_planning_circuit(
            ctx=ctx, retry_state=retry_state, planning_result={}
        )

    contract_refusal = refuse_immutable_planner_contract(ctx)
    if contract_refusal is not None:
        return contract_refusal

    ctx.workflow_profile = get_workflow_profile(
        ctx.execution_profile,
        getattr(ctx.task, "title", None),
        getattr(ctx.task, "description", None),
    )
    _tmpl_id = getattr(ctx.task, "template_id", None)
    if _tmpl_id:
        try:
            from app.services.orchestration.workflow_templates import (
                get_template as _gt,
            )

            _tmpl = _gt(_tmpl_id)
            if _tmpl:
                ctx.workflow_profile = _tmpl.workflow_profile
        except Exception:
            pass
    ctx.workflow_phases = get_workflow_phases(ctx.workflow_profile)
    ctx.workspace_has_existing_files = bool(workspace_review.get("has_existing_files"))
    planning_timeout_seconds = clamp_planning_timeout(ctx.timeout_seconds)
    reviewed = reviewed_change(ctx)
    source_preparation_failure = _prepare_planning_source_context(
        ctx=ctx,
        planning_timeout_seconds=planning_timeout_seconds,
        extract_structured_text=extract_structured_text,
        planner_service=PlannerService,
        emit_phase_event=emit_phase_event,
        materialize=materialize_planner_source_context,
        finalize_failure=_finalize_planning_terminal_failure,
        # The files of a reviewed change are known; nothing has to be searched.
        prepare_discovery=(
            partial(show_known_source, reviewed)
            if reviewed is not None
            else prepare_discovery_context
        ),
    )
    if source_preparation_failure is not None:
        return source_preparation_failure
    if len(ctx.orchestration_state.project_context or "") > 3500:
        compressed_context = _compress_project_context_for_planning(
            ctx.orchestration_state
        )
        if compressed_context != (ctx.orchestration_state.project_context or ""):
            ctx.orchestration_state.project_context = compressed_context
            ctx.logger.info(
                "[ORCHESTRATION] Compressed oversized planning context before first prompt (%d chars)",
                len(compressed_context),
            )
    planning_knowledge_ctx = _retrieve_knowledge(
        ctx, trigger_phase="planning", knowledge_types=["format_guide", "task_example"]
    )
    runtime_metadata = (
        ctx.runtime_service.get_backend_metadata()
        if ctx.runtime_service and hasattr(ctx.runtime_service, "get_backend_metadata")
        else {}
    )
    model_capability_label = PlannerService.model_capability_label(
        runtime_metadata.get("backend"),
        runtime_metadata.get("model_family"),
    )
    usable_knowledge = _usable_knowledge_context(planning_knowledge_ctx)
    if planning_knowledge_ctx:
        _log_knowledge_usage(
            ctx, planning_knowledge_ctx, used_in_prompt=bool(usable_knowledge)
        )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message="[ORCHESTRATION] Planning context is ready",
        details={
            "project_context_chars": len(ctx.orchestration_state.project_context or ""),
            "task_chars": len(ctx.prompt or ""),
            "planner_grounding": planner_grounding_evidence(
                ctx.planner_contract,
                runtime_context={
                    "session_id": ctx.session_id,
                    "task_id": ctx.task_id,
                    "task_execution_id": ctx.task_execution_id,
                    "stage": "planning_context",
                },
            ),
            "source_materialization": ctx.planner_source_materialization.to_metadata(),
            "model_capability_label": model_capability_label,
        },
    )
    planning_result = None
    if reviewed is not None:
        try:
            planning_result = request_reviewed_correction(
                ctx, reviewed, timeout_seconds=planning_timeout_seconds
            )
        except PlanningRepairBudgetExceeded:
            # Too large to show in one request: planned anew from its files.
            ctx.orchestration_state.plan = []
        except (PlanningRepairOutputContractViolation, TimeoutError) as exc:
            return _abort_planning(
                ctx,
                failure_type="reviewed_change_correction_failed",
                failure_reason=str(exc),
                summarize=True,
            )
    if planning_result is None:
        planning_result = request_plan(
            ctx,
            timeout_seconds=planning_timeout_seconds,
            knowledge_context=usable_knowledge,
        )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message="[ORCHESTRATION] Planning response received; parsing and validating plan",
        details={
            "phase_state": "planning_response_received",
            "provider_prompt_observability": _provider_prompt_observability(
                planning_result
            ),
        },
    )
    initial_output_text = __coerce_output_text(
        ctx=ctx,
        planning_result=planning_result,
        output_result=planning_result.get("output", ""),
        extract_structured_text=extract_structured_text,
    )
    if PlannerService.reports_timeout_or_overflow(
        planning_result, initial_output_text
    ) and not PlannerService.looks_salvageable_planning_output(initial_output_text):
        locked = PlannerService.is_openclaw_lock_contention(planning_result)
        return _abort_planning(
            ctx,
            failure_type=(
                "planning_openclaw_lock_contention" if locked else "planning_timeout"
            ),
            failure_reason=(
                "OpenClaw planning failed because the local session file was locked"
                if locked
                else "Planning timed out or exceeded context after "
                f"{planning_timeout_seconds}s"
            ),
            summarize=True,
        )

    baseline_results: dict[Any, dict[str, Any]] = {}
    last_problems: list[str] = []
    guidance_enforced = False
    try:
        while True:
            # Persisted failures of prior executions count too, so a worker
            # restart cannot reset the breaker.
            if retry_state.circuit_open:
                return _terminalize_open_planning_circuit(
                    ctx=ctx, retry_state=retry_state, planning_result=planning_result
                )
            try:
                read = read_plan(
                    ctx,
                    planning_result,
                    timeout_seconds=planning_timeout_seconds,
                    extract_structured_text=extract_structured_text,
                    extract_plan_steps=extract_plan_steps,
                    looks_like_truncated_multistep_plan=(
                        looks_like_truncated_multistep_plan
                    ),
                )
                normalize_plan(
                    ctx,
                    read,
                    normalize_plan_with_live_logging=normalize_plan_with_live_logging,
                    workspace_violation_error_cls=workspace_violation_error_cls,
                )
                ground_plan(ctx, read)
                check_plan(ctx, read, guidance_enforced=guidance_enforced)
                verdict = validate_plan(ctx, read)
                if verdict.accepted:
                    # Acceptance is final only after the pre-mutation baseline
                    # verification admission.
                    verdict = _admit_on_baseline(ctx, verdict, baseline_results)
                _record_verdict(ctx, planning_result, verdict, planning_phase_event)
                reject_verdict(verdict, read)
            except PlanRejected as rejected:
                problems = correction_problems(ctx, rejected)
                planning_result = _correct_or_stop(
                    ctx,
                    retry_state,
                    rejected,
                    repeated=problems == last_problems,
                    timeout_seconds=planning_timeout_seconds,
                )
                last_problems = problems
                guidance_enforced |= rejected.code == "guidance_violation"
                continue
            return _finish_planning(
                ctx,
                strategy=read.strategy,
                workspace_review=workspace_review,
                planning_phase_event=planning_phase_event,
            )
    except _PlanningStopped as stopped:
        return stopped.result
    except PlanningRepairBudgetExceeded as exc:
        return _abort_planning(
            ctx,
            failure_type="planning_repair_prompt_too_large",
            failure_reason=str(exc),
            summarize=True,
        )
    except TaskOperationContractViolation as exc:
        return _abort_planning(
            ctx, failure_type="op_contract_violation", failure_reason=str(exc)
        )
    except workspace_violation_error_cls as exc:
        return _abort_planning(
            ctx, failure_type="workspace_isolation_violation", failure_reason=str(exc)
        )
    except (TimeoutError, SoftTimeLimitExceeded) as exc:
        soft_limit = isinstance(exc, SoftTimeLimitExceeded)
        failure_type = _classify_planning_timeout_failure(exc, retry_state)
        in_correction = "repair" in failure_type
        return _abort_planning(
            ctx,
            failure_type=failure_type,
            failure_reason=(
                "Planning exceeded the worker soft time limit before a valid plan "
                "was produced"
                if soft_limit
                else str(exc)
            ),
            planning_root_cause="repair_timeout" if in_correction else "unknown",
            finished_status=(
                "soft_time_limit_exceeded"
                if soft_limit
                else (
                    "repair_timeout" if in_correction else "timeout_or_context_overflow"
                )
            ),
            parent_event=planning_phase_event,
            summarize=True,
        )
    except Exception as exc:
        result = _abort_planning(
            ctx,
            failure_type="planning_parse_error",
            failure_reason=str(exc),
            finished_status="parse_error",
            parent_event=planning_phase_event,
        )
        if getattr(exc, "failure_category", None) == "resource_exhaustion":
            # No request is left, so a retry could only hide this reason.
            return {
                "status": "failed",
                "reason": str(exc),
                "failure_category": "resource_exhaustion",
            }
        return result
