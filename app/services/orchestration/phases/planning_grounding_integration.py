"""Pre-prompt source-context preparation used by the Planning phase."""

from __future__ import annotations

from typing import Any, Callable, Dict

from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.read_only_discovery import (
    DiscoveryContractError,
    fail_closed_discovery,
    prepare_discovery_context,
)
from app.services.orchestration.prompt_templates import OrchestrationStatus
from app.services.orchestration.types import OrchestrationRunContext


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
