"""HG-P2b guidance enforcement hook for the planning loop.

Extracted from planning_flow.py (under the Phase 10T line gate, retired by P48-ARCH-05).
Called once per planning answer, before ValidatorService.validate_plan().
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from app.services.human_guidance.plan_validator import (
    check_plan_guidance_violations_if_enabled as _check_plan_violations,
)

logger = logging.getLogger(__name__)


def _guidance_target_kwargs(ctx: Any) -> Dict[str, str]:
    """Return explicit runtime target kwargs without leaking MagicMock fallbacks."""
    out: Dict[str, str] = {}
    for attr, kwarg in (
        ("guidance_backend", "backend"),
        ("guidance_model_family", "model_family"),
    ):
        value = getattr(ctx, attr, None)
        if isinstance(value, str) and value.strip():
            out[kwarg] = value.strip()
    return out


def emit_hg_p2b_worker_coverage(
    *,
    execution_backend: str,
    resolved_planning_backend: Optional[str],
    use_configured_planning_runtime: bool,
    hg_table_enabled: bool,
    logger: Any,
) -> None:
    """Emit one [HG_COVERAGE] line at worker level before execute_planning_phase.

    Purely diagnostic — no side effects.
    """
    if execution_backend == "local_openclaw" and not use_configured_planning_runtime:
        eligible = False
        reason = "backend_bypasses_python_planning"
    elif not hg_table_enabled:
        eligible = False
        reason = "flags_off"
    else:
        eligible = True
        reason = "structured_plan_expected"
    logger.info(
        "[HG_COVERAGE] execution_backend=%s planning_backend=%s"
        " separate_runtime=%s hg_p2b_eligible=%s reason=%s",
        execution_backend,
        resolved_planning_backend or execution_backend,
        use_configured_planning_runtime,
        eligible,
        reason,
    )


def collect_repair_guidance_block(ctx: Any) -> str:
    """Return the active guidance block for inclusion in planning repair prompts.

    Prepends faithfulness instructions when the task description names specific
    artifacts (typed function signatures, class names).  Returns empty string
    when HG is disabled, no guidance exists, or any error occurs.
    """
    from app.services.human_guidance.plan_validator import (
        render_active_guidance_for_repair as _render,
    )
    from app.services.orchestration.planning.repair_faithfulness import (
        build_faithfulness_prompt_block,
    )

    guidance = _render(
        ctx.db,
        project_id=getattr(ctx.project, "id", None),
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        user_id=getattr(ctx.project, "user_id", None),
        **_guidance_target_kwargs(ctx),
    )
    faithfulness = build_faithfulness_prompt_block(
        str(getattr(ctx, "prompt", "") or "")
    )
    source_materialization = getattr(ctx, "planner_source_materialization", None)
    source_block = (
        source_materialization.to_prompt_block()
        if source_materialization is not None
        else ""
    )
    if not isinstance(source_block, str):
        source_block = ""
    blocks = [
        block
        for block in (faithfulness, source_block, guidance)
        if block and block.strip()
    ]
    return "\n\n".join(blocks)


def plan_guidance_violations(ctx: Any) -> List[str]:
    """Name each active guidance rule the current Plan does not follow."""

    plan_steps = ctx.orchestration_state.plan or []
    if not plan_steps:
        return []
    return _check_plan_violations(
        ctx.db,
        project_id=getattr(ctx.project, "id", None),
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        user_id=getattr(ctx.project, "user_id", None),
        plan_steps=plan_steps,
        **_guidance_target_kwargs(ctx),
    )
