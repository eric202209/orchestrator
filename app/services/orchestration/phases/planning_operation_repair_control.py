"""Bounded operation-level Planning repair orchestration control."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.phases.plan_target_refinement import (
    admit_repair_rendered_sources,
)
from app.services.orchestration.phases.planning_guidance_enforcement import (
    collect_repair_guidance_block as _collect_repair_guidance,
)
from app.services.orchestration.phases.planning_support import (
    BLOCKING_IMMEDIATE_REPAIR_ISSUE_KEYS,
    _PlanningRetryState,
    _finalize_planning_terminal_failure,
    _terminal_planning_root_cause,
    _validate_planning_plan,
)
from app.services.orchestration.planning.operation_repair import (
    OperationRepairError,
    build_operation_repair_prompt,
    merge_and_validate_operation_repairs,
    select_operation_repair_route,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.source_materialization import (
    materialized_source_file,
)
from app.services.orchestration.planning.source_operation_verification import (
    FAILURE_STALE_OLD_TEXT,
)
from app.services.orchestration.prompt_templates import OrchestrationStatus
from app.services.orchestration.types import OrchestrationRunContext


def _operation_scoped_findings(
    plan_verdict: Any, blocking_repair_issues: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Findings that explain the whole rejection, or none."""

    details = plan_verdict.details or {}
    findings = list(details.get("source_operation_findings") or [])
    if not details.get("operation_scoped_rejection"):
        return []
    if blocking_repair_issues is not None and (
        set(blocking_repair_issues) != {"stale_replace_ops_steps"}
        or not set(blocking_repair_issues["stale_replace_ops_steps"])
        <= {item.get("step_number") for item in findings}
    ):
        return []
    return findings


def _with_rendered_rewrite_sources(
    materialization: Any, findings: list[dict[str, Any]]
) -> Any | None:
    """Show the complete source of rejected whole-file rewrites, or None.

    The repair request renders these records in full, so the existing
    repair-rendered admission decides whether they become Planning-visible.
    """

    paths = {
        item.get("relative_path")
        for item in findings
        if item.get("failure_code") != FAILURE_STALE_OLD_TEXT
    }
    if not paths:
        return materialization
    records = [
        materialized_source_file(materialization, str(path or "")) for path in paths
    ]
    if any(record is None or record.content is None for record in records):
        return None
    materialization, admitted = admit_repair_rendered_sources(
        materialization,
        {
            "entering_materialization": [
                {
                    "relative_path": record.relative_path,
                    "provider_rendering": "complete_record",
                    "content_hash": record.content_hash,
                    "version_identity": record.version_identity,
                    "provider_rendered_sha256": hashlib.sha256(
                        record.content.encode("utf-8")
                    ).hexdigest(),
                }
                for record in records
            ]
        },
    )
    return materialization if set(admitted) == paths else None


def _complete_plan_fallback(
    ctx: OrchestrationRunContext,
    reason: str,
    plan_verdict: Any,
    blocking_repair_issues: dict[str, Any] | None,
) -> dict[str, Any]:
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message="[ORCHESTRATION] Planning repair needs the complete Plan",
        details={
            "repair_lane": "complete_plan",
            "reason": reason[:300],
            "validation_reasons": [
                str(item)[:300] for item in (plan_verdict.reasons or [])[:8]
            ],
            "blocking_issues": sorted(blocking_repair_issues or {}),
        },
    )
    return {"action": "fallback"}


def attempt_operation_level_repair(
    *,
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    output_text: str,
    planning_timeout_seconds: int,
    plan_verdict: Any | None = None,
    blocking_repair_issues: dict[str, Any] | None = None,
    newly_visible_paths: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Attempt the bounded operation lane or leave complete-plan fallback intact."""
    if plan_verdict is None:
        plan_verdict = _validate_planning_plan(
            ctx, ctx.orchestration_state.plan, output_text
        )
    operation_findings = _operation_scoped_findings(
        plan_verdict, blocking_repair_issues
    )
    if not operation_findings:
        return _complete_plan_fallback(
            ctx, "rejection_not_operation_scoped", plan_verdict, blocking_repair_issues
        )
    materialization = _with_rendered_rewrite_sources(
        ctx.planner_source_materialization, operation_findings
    )
    operation_route = select_operation_repair_route(
        findings=operation_findings,
        source_materialization=materialization,
        project_dir=ctx.orchestration_state.project_dir,
    )
    if operation_route.lane != "operation_level":
        return _complete_plan_fallback(
            ctx, operation_route.reason, plan_verdict, blocking_repair_issues
        )

    guidance = _collect_repair_guidance(ctx)
    try:
        operation_prompt = build_operation_repair_prompt(
            task_constraints="\n\n".join(
                block for block in (str(ctx.prompt or ""), guidance) if block
            ),
            original_plan=ctx.orchestration_state.plan,
            rejected_findings=operation_findings,
            source_materialization=materialization,
            project_dir=ctx.orchestration_state.project_dir,
            newly_visible_paths=newly_visible_paths,
        )
    except OperationRepairError as exc:
        return _complete_plan_fallback(
            ctx, str(exc), plan_verdict, blocking_repair_issues
        )
    ctx.planner_source_materialization = materialization

    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="WARN",
        phase="planning",
        message=(
            "[ORCHESTRATION] Starting one bounded operation-level "
            "Planning repair request"
        ),
        details={
            "repair_lane": "operation_level",
            "rejected_operation_identities": list(operation_route.rejected_identities),
            "repair_prompt_chars": len(operation_prompt),
            "repair_prompt_estimated_tokens": (len(operation_prompt) + 3) // 4,
            "max_output_tokens": 2048,
            "provider_call_limit": 1,
        },
    )
    # A provider or budget failure keeps its own classification, as in the
    # complete-Plan repair; only a rejected answer is this lane's failure.
    operation_provider_result = PlannerService.repair_operations(
        runtime_service=ctx.runtime_service,
        repair_prompt=operation_prompt,
        timeout_seconds=planning_timeout_seconds,
    )
    if operation_provider_result.get("status") not in {None, "completed"}:
        # Raised, not looped back: the loop could answer with a new full Plan.
        retry_state.repair_prompt_used = True
        error = str(operation_provider_result.get("error") or "no provider answer")
        if PlannerService.should_retry_with_minimal_prompt(operation_provider_result):
            raise TimeoutError(error)
        raise RuntimeError(error)
    ctx.planning_repair_response_completed = True
    try:
        if PlannerService.response_was_length_limited(operation_provider_result):
            raise OperationRepairError("response reached the provider output limit")
        operation_merge_result = merge_and_validate_operation_repairs(
            original_plan=ctx.orchestration_state.plan,
            rejected_findings=operation_findings,
            response_text=str(operation_provider_result.get("output") or ""),
            source_materialization=ctx.planner_source_materialization,
            project_dir=ctx.orchestration_state.project_dir,
            validate_complete_plan=lambda plan: _validate_planning_plan(
                ctx, plan, json.dumps(plan)
            ),
            newly_visible_paths=newly_visible_paths,
        )
    except OperationRepairError as exc:
        ctx.orchestration_state.status = OrchestrationStatus.ABORTED
        ctx.orchestration_state.abort_reason = (
            "Operation-level Planning repair failed closed"
        )
        _finalize_planning_terminal_failure(
            ctx=ctx,
            failure_type="planning_operation_repair_failed",
            failure_reason=(
                "Operation-level Planning repair failed closed after at most one "
                f"provider request: {type(exc).__name__}: {str(exc)[:500]}"
            ),
            planning_root_cause=_terminal_planning_root_cause(retry_state),
        )
        return {
            "action": "return",
            "result": {
                "status": "failed",
                "reason": "planning_operation_repair_failed",
            },
        }

    ctx.orchestration_state.plan = operation_merge_result.plan
    merged_output_text = json.dumps(operation_merge_result.plan)
    retry_state.repair_prompt_used = True
    setattr(retry_state, "operation_repair_succeeded", True)
    immediate_repair_issues = PlannerService.find_immediate_repair_step_issues(
        ctx.orchestration_state.plan,
        project_dir=ctx.orchestration_state.project_dir,
        source_materialization=ctx.planner_source_materialization,
    )
    remaining_blocking_issues = {
        key: value
        for key, value in immediate_repair_issues.items()
        if key in BLOCKING_IMMEDIATE_REPAIR_ISSUE_KEYS and value
    }
    if remaining_blocking_issues:
        _finalize_planning_terminal_failure(
            ctx=ctx,
            failure_type="planning_operation_repair_failed",
            failure_reason=(
                "Merged operation repair retained blocking findings; "
                "no second repair request is permitted"
            ),
            planning_root_cause=_terminal_planning_root_cause(retry_state),
        )
        return {
            "action": "return",
            "result": {
                "status": "failed",
                "reason": "planning_operation_repair_failed",
            },
        }

    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message=(
            "[ORCHESTRATION] Operation-level repair merged and "
            "complete Plan validation accepted"
        ),
        details={
            "repair_lane": "operation_level",
            "provider_call_count": 1,
            "repair_prompt_chars": len(operation_prompt),
            "repair_output_chars": len(
                str(operation_provider_result.get("output") or "")
            ),
            "validator_status": getattr(
                operation_merge_result.validator_verdict, "status", None
            ),
        },
    )
    return {
        "action": "continue",
        "planning_result": {
            "status": "completed",
            "output": merged_output_text,
        },
    }
