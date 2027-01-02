"""Ask the model once to correct a rejected Plan, and merge its answer."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Iterable

from app.services.orchestration.context.assembly import _recent_operator_guidance
from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.phases.plan_target_refinement import (
    admit_repair_rendered_sources,
)
from app.services.orchestration.planning.change_prompt import (
    render_observation_for_change,
)
from app.services.orchestration.planning.plan_correction import (
    PlanCorrectionError,
    build_plan_correction_prompt,
    dropped_change_paths,
    leading_steps,
    fold_edits_of_own_text,
    merge_plan_correction,
    named_paths,
    numbered_plan,
    replace_mismatch_reasons,
)
from app.services.orchestration.planning.planner import (
    PlannerService,
    PlanningRepairBudgetExceeded,
    PlanningRepairOutputContractViolation,
    PlanningRepairTimeout,
    fits_provider_request,
)
from app.services.orchestration.planning.repair_evidence import (
    record_pending_planning_repair_triplet,
)
from app.services.orchestration.planning.repair_faithfulness import (
    build_faithfulness_prompt_block,
)
from app.services.orchestration.planning.source_materialization import (
    describe_provider_visible_source,
)
from app.services.orchestration.types import OrchestrationRunContext
from app.task_intent import render_create_only_guidance

_STALE_REPLACE_MARKERS = ("old text", "`old`", "stale", "replace_in_file")


def readable_plan(output: str) -> list[dict[str, Any]] | None:
    """The Plan in a model answer, or None when there is nothing to correct."""

    text = PlannerService.normalize_plan_array_output(output)
    if text is None:
        return None
    steps = json.loads(text)
    if not steps or not all(isinstance(step, dict) for step in steps):
        return None
    return steps


def correction_problems(ctx: OrchestrationRunContext, rejected: Any) -> list[str]:
    """What is wrong with a rejected Plan, exactly enough to see it change.

    The same sentence may stand for another operation once the first is
    corrected: then the correction worked, and the next one is worth asking.
    """

    plan = readable_plan(rejected.output_text)
    mismatches = (
        replace_mismatch_reasons(plan, ctx.orchestration_state.project_dir)
        if plan
        else []
    )
    return list(dict.fromkeys([*rejected.reasons, *mismatches]))


def _correction_prompt(
    ctx: OrchestrationRunContext,
    plan: Any,
    previous_output: str,
    reasons: list[str],
    *,
    reviewed: bool = False,
) -> str:
    """The most informative correction request the provider accepts."""

    project_dir = ctx.orchestration_state.project_dir
    materialization = getattr(ctx, "planner_source_materialization", None)
    observation = render_observation_for_change(
        getattr(ctx, "read_only_observation", None), materialization
    )
    remarks = _recent_operator_guidance(
        ctx.db, session_id=ctx.session_id, task_id=ctx.task_id
    )
    fixed = [
        build_faithfulness_prompt_block(ctx.prompt or ""),
        # The current source the attempt has seen.
        materialization.to_prompt_block() if materialization is not None else "",
        remarks and f"Remarks of the operator:\n{remarks}",
        render_create_only_guidance(getattr(ctx, "intent_mode", "default")),
        PlannerService._execution_capability_contract(
            runtime_service=ctx.runtime_service, project_dir=project_dir
        ),
    ]
    for observed, without_bodies in ((observation, False), ("", False), ("", True)):
        prompt = build_plan_correction_prompt(
            task=ctx.prompt or "",
            context="\n\n".join(block for block in (*fixed, observed) if block),
            plan=plan,
            unreadable_answer=previous_output,
            reasons=reasons,
            without_bodies=without_bodies,
            reviewed=reviewed,
        )
        if reviewed and without_bodies and not named_paths(plan, reasons):
            # Text that is not shown cannot be corrected.
            break
        if fits_provider_request(prompt):
            return prompt
    raise PlanningRepairBudgetExceeded("plan_correction_exceeds_provider_request_bound")


def request_plan_correction(
    ctx: OrchestrationRunContext,
    *,
    previous_output: str,
    reasons: Iterable[str],
    timeout_seconds: int,
    refused_correction: str = "",
    reviewed: bool = False,
) -> dict[str, Any]:
    """Spend one request on the named problems; return the complete merged Plan.

    ``refused_correction`` tells the model why its last answer was not used. It
    is no reason to drop anything, so it is kept apart from ``reasons``.
    ``reviewed`` says that the Plan was carried out and a reviewer sent it back.

    The result has the shape of a provider result, so the merged Plan is parsed,
    grounded and validated exactly like a first one.
    """

    project_dir = ctx.orchestration_state.project_dir
    ctx.planning_repair_evidence_seq = (
        int(getattr(ctx, "planning_repair_evidence_seq", 0) or 0) + 1
    )
    plan = readable_plan(previous_output)
    listed = [str(reason) for reason in reasons if str(reason or "").strip()]
    if plan is None:
        complete, rest = leading_steps(previous_output)
        if complete:
            plan = numbered_plan(complete)
            listed = [
                f"Your answer could not be read after step {len(plan)}. The steps "
                f"above are kept. Give the missing steps, from step_number "
                f"{len(plan) + 1} on, each complete. The unreadable part began: "
                f"{rest.strip()[:600]}"
            ]
    objections = listed
    mismatches = replace_mismatch_reasons(plan, project_dir) if plan else []
    if mismatches:
        # The exact operation and the text at that place say more than the
        # rejection that announced them.
        objections = [
            reason
            for reason in listed
            if reason not in mismatches
            and not any(marker in reason.lower() for marker in _STALE_REPLACE_MARKERS)
        ]
        listed = mismatches + objections
    if refused_correction:
        listed = [*listed, refused_correction]
    prompt = _correction_prompt(ctx, plan, previous_output, listed, reviewed=reviewed)
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="WARN",
        phase="planning",
        message="[ORCHESTRATION] Asking the model to correct its Plan",
        details={
            "reason": "plan_correction",
            "problems": [reason[:300] for reason in listed[:8]],
            "readable_plan": plan is not None,
            "prompt_chars": len(prompt),
        },
    )
    started = time.monotonic()
    try:
        result = PlannerService.request_correction(
            runtime_service=ctx.runtime_service,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
        )
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise PlanningRepairTimeout(
            f"Plan correction timed out after {time.monotonic() - started:.0f}s",
            PlannerService._get_runtime_diagnostics(exc),
        ) from exc
    ctx.planning_repair_response_completed = True
    output = str(result.get("output") or "")
    # Kept for a terminal rejection, also when the answer proves unusable.
    record_pending_planning_repair_triplet(
        project_dir=project_dir,
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        evidence_seq=ctx.planning_repair_evidence_seq,
        previous_plan_text=previous_output,
        repair_prompt=prompt,
        repaired_plan_text=output,
        metadata={"problems": listed[:8]},
    )
    limited = PlannerService.response_was_length_limited(result)
    answer = None if limited else readable_plan(output)
    try:
        if answer is None:
            raise PlanCorrectionError(
                "the answer reached the output limit"
                if limited
                else "the answer is not a JSON array of steps"
            )
        corrected, changed = merge_plan_correction(plan or [], answer)
        corrected = fold_edits_of_own_text(corrected, project_dir)
    except PlanCorrectionError as exc:
        raise PlanningRepairOutputContractViolation(
            f"Plan correction is not usable: {exc}",
            {"output_contract_violated": True, "output_chars": len(output)},
        ) from exc
    dropped = dropped_change_paths(
        plan, corrected, project_dir=project_dir, reasons=objections
    )
    if dropped:
        raise PlanningRepairOutputContractViolation(
            "The correction gave up changes the Plan needs, instead of correcting them: "
            + ", ".join(dropped[:4]),
            {"dropped_change_paths": dropped[:8]},
        )
    ctx.planner_source_materialization, admitted = admit_repair_rendered_sources(
        getattr(ctx, "planner_source_materialization", None),
        {
            "entering_materialization": describe_provider_visible_source(
                prompt,
                getattr(ctx, "planner_source_materialization", None),
                origin="entering_planning_materialization",
            )
        },
    )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO",
        phase="planning",
        message="[ORCHESTRATION] The model corrected its Plan",
        details={
            "changed_steps": changed,
            "steps": len(corrected),
            "seconds": round(time.monotonic() - started, 2),
            "output_chars": len(output),
            "newly_visible_sources": admitted,
        },
    )
    return {**result, "output": json.dumps(corrected, ensure_ascii=False)}
