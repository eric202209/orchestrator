"""Pre-prompt source-context preparation used by the Planning phase."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict

from app.services.orchestration.phases.planning_verification import (
    PYTEST_STOPPED,
    SANDBOX_MODULE_UNAVAILABLE,
    explain_missing_environment,
    tests_that_cannot_start,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.read_only_discovery import (
    DiscoveryContractError,
    fail_closed_discovery,
    prepare_discovery_context,
)
from app.services.orchestration.prompt_templates import OrchestrationStatus
from app.services.orchestration.types import OrchestrationRunContext


def _stop_before_provider_use(
    ctx: OrchestrationRunContext,
    unavailable: str,
    emit_phase_event: Callable[..., Any],
    finalize_failure: Callable[..., Any],
) -> Dict[str, Any]:
    reason = "verification_unsupported_operation"
    if unavailable.startswith(SANDBOX_MODULE_UNAVAILABLE):
        names = unavailable.partition(":")[2].split(",")
        remedy = f"Cause: {explain_missing_environment(ctx, names)}."
    elif unavailable.startswith(PYTEST_STOPPED):
        remedy = (
            "The Sandbox loads a pytest plugin when it is installed in the project's "
            ".venv and the project's configuration or requirements name it."
        )
    else:
        remedy = (
            "The Sandbox accepts a project of up to 1,024 files, 4 MB in total and "
            "1 MiB per file, without credential files or links that lead outside it."
        )
    detail = (
        "Verification environment unsupported: the project's own tests cannot "
        f"start in the Sandbox ({unavailable}), so no change for this Task could "
        f"be verified. No model request was made. {remedy} Once the tests can run "
        "there, start the Task again."
    )
    ctx.orchestration_state.status = OrchestrationStatus.ABORTED
    ctx.orchestration_state.abort_reason = detail
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="ERROR",
        phase="planning",
        message=f"[ORCHESTRATION] {detail}",
        details={"reason": reason, "detail": unavailable, "provider_requests": 0},
    )
    finalize_failure(ctx=ctx, failure_type=reason, failure_reason=detail)
    return {
        "status": "failed",
        "reason": f"{reason}: {detail}",
        # Ends like a failed Discovery: the same attempt would stop here again.
        "failure_category": "discovery_terminal_failure",
        "terminal_failure": True,
    }


def prepare_planning_source_context(
    *,
    ctx: OrchestrationRunContext,
    planning_timeout_seconds: int,
    extract_structured_text: Callable[[Any], str],
    planner_service: type[PlannerService],
    emit_phase_event: Callable[..., Any],
    materialize: Callable[..., Any],
    finalize_failure: Callable[..., Any],
    prepare_discovery: Callable[..., Any] = prepare_discovery_context,
) -> Dict[str, Any] | None:
    """Prepare canonical Discovery source context before Planning."""

    unavailable = tests_that_cannot_start(
        ctx, Path(str(ctx.orchestration_state.project_dir))
    )
    if unavailable is not None:
        return _stop_before_provider_use(
            ctx, unavailable, emit_phase_event, finalize_failure
        )
    try:
        prepare_discovery(
            ctx=ctx,
            planning_timeout_seconds=planning_timeout_seconds,
            extract_structured_text=extract_structured_text,
            planner_service=planner_service,
            emit_phase_event=emit_phase_event,
            materialize=materialize,
            intent_mode=getattr(ctx, "intent_mode", "default"),
        )
    except (DiscoveryContractError, TimeoutError, OSError) as exc:
        return fail_closed_discovery(
            ctx=ctx,
            reason="read_only_discovery_failed_closed",
            detail=str(exc),
            aborted_status=OrchestrationStatus.ABORTED,
            emit_phase_event=emit_phase_event,
            finalize_failure=finalize_failure,
        )
    if not ctx.planner_source_materialization.available:
        return fail_closed_discovery(
            ctx=ctx,
            reason="planning_source_materialization_unavailable",
            detail=", ".join(
                ctx.planner_source_materialization.unavailable_reasons[:8]
            ),
            aborted_status=OrchestrationStatus.ABORTED,
            emit_phase_event=emit_phase_event,
            finalize_failure=finalize_failure,
        )
    return None
