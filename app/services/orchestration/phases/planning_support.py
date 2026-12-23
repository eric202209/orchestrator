"""Planning retry, diagnostics, and failure helpers."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Dict

from app.models import LogEntry, TaskExecution, TaskStatus
from app.services.orchestration.context.assembly import compress_orchestration_context
from app.services.orchestration.lifecycle.transitions import (
    LifecycleTransitionError,
    assert_expected_lifecycle_identity,
)
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.planning.normalization import (
    normalize_blank_line_divergent_replace_anchors,
)
from app.services.orchestration.planning.planner import (
    PlannerService,
    PlanningRepairNoOutputTimeout,
)
from app.services.orchestration.planning.source_materialization import (
    materialized_source_file,
    observed_candidate_paths,
    plan_has_concrete_source_materialization,
    repair_context_requires_source_materialization,
)
from app.services.orchestration.planning.semantic_target_inventory import (
    build_semantic_target_inventory,
)
from app.services.orchestration.planning.planner_contract_registry import (
    planner_contract_source_paths,
)
from app.services.orchestration.planning.workspace_identity import (
    PlannerWorkspaceIdentity,
    planner_workspace_identity_for_context,
)
from app.services.orchestration.phases.planning_guidance_enforcement import (
    collect_repair_guidance_block as _collect_repair_guidance,
)
from app.services.orchestration.phases.post_plan_source_grounding import (
    DETAIL_REPLACE_OLD_TEXT_ABSENT,
    FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE,
    POST_PLAN_GROUNDING_CAPACITY_EXCEEDED,
    ground_post_plan_source_materialization,
)
from app.services.orchestration.run_state import mark_task_attempt_failed
from app.services.orchestration.state.persistence import append_orchestration_event
from app.services.orchestration.types import OrchestrationRunContext, ReasoningArtifact
from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.validation.validator import (
    MAX_PLANNING_COMMAND_CHARS,
    READ_ONLY_WORKFLOW_STAGES,
    ValidatorService,
)
from app.services.orchestration.prompt_templates import OrchestrationStatus

MAX_PLANNING_RETRIES = 3
STALE_REPLACE_TEXT_MAX_CHARS = 4096
_STALE_REPLACE_TRUNCATION_MARKER = "\n...[truncated]...\n"
TRUNCATED_PLAN_REPAIR_REJECTION_REASON = (
    "Output was cut off mid-stream. Ignore the broken output above. "
    "Produce a complete new JSON array from scratch."
)
PROVIDER_OUTPUT_LENGTH_LIMITED = "provider_output_length_limited"


def _provider_prompt_observability(
    planning_result: Dict[str, Any],
) -> Dict[str, Any]:
    diagnostics = planning_result.get("runtime_diagnostics") or {}
    return {
        key: diagnostics[key]
        for key in (
            "prompt_stage",
            "provider_bound_prompt_sha256_12",
            "prompt_sha256",
            "provider_bound_prompt_chars",
            "prompt_chars",
            "provider_bound_prompt_token_estimate",
            "prompt_token_estimate",
            "attempt_id",
            "task_execution_id",
            "model",
            "provider_endpoint_class",
            "provider_started_at",
            "provider_ended_at",
            "elapsed_seconds",
            "effective_timeout_seconds",
            "transport_timeout_seconds",
            "provider_invocation_started",
            "provider_response_received",
            "response_received",
            "visible_chars",
            "reasoning_chars",
            "usage",
            "finish_reason",
            "exception_type",
            "evidence_artifact",
        )
        if key in diagnostics
    }


def reject_length_limited_plan(
    planning_result: Dict[str, Any], parse_metadata: Dict[str, Any]
) -> bool:
    """Mark a response cut by the provider output limit as a rejected parse."""

    if not PlannerService.response_was_length_limited(planning_result):
        return False
    parse_metadata.update(
        status="rejected",
        failure_category=PROVIDER_OUTPUT_LENGTH_LIMITED,
        normalized_structure_type=None,
        normalized_structure_sha256=None,
        parser_strategy="rejected",
    )
    return True


def record_planning_parse_result(
    *,
    ctx: OrchestrationRunContext,
    planning_result: Dict[str, Any],
    parse_metadata: Dict[str, Any],
    parsed_plan: Any,
    success: bool,
    strategy_info: str,
) -> None:
    """Persist parse evidence and emit a bounded parse-result event."""

    PlannerService.record_planning_parse_evidence(
        planning_result,
        parse_metadata=parse_metadata,
        parsed_plan=parsed_plan if success else None,
    )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="INFO" if success else "WARN",
        phase="planning",
        message="[ORCHESTRATION] Planning JSON parse evidence recorded",
        details={
            "phase_state": "planning_json_parse_result",
            "parse_status": parse_metadata.get("status"),
            "parse_failure_category": parse_metadata.get("failure_category"),
            "serialization_normalization_applied": bool(
                parse_metadata.get("serialization_normalization_applied")
            ),
            "normalized_structure_type": parse_metadata.get(
                "normalized_structure_type"
            ),
            "normalized_structure_sha256": parse_metadata.get(
                "normalized_structure_sha256"
            ),
            "parser_strategy": str(
                parse_metadata.get("parser_strategy") or strategy_info or ""
            )[:240],
        },
    )


def _usable_knowledge_context(knowledge_context: Any) -> Any:
    return (
        knowledge_context
        if knowledge_context and knowledge_context.retrieved_items
        else None
    )


def _planning_validation_profile(ctx: OrchestrationRunContext) -> str:
    try:
        return ValidatorService.infer_validation_profile(
            ctx.prompt,
            ctx.execution_profile,
            title=ctx.task.title if ctx.task else None,
            description=ctx.task.description if ctx.task else None,
        )
    except Exception:
        return ""


def _planner_workspace_identity(
    ctx: OrchestrationRunContext,
) -> PlannerWorkspaceIdentity:
    return planner_workspace_identity_for_context(ctx)


def build_context_semantic_target_inventory(ctx: OrchestrationRunContext):
    observation = getattr(ctx, "read_only_observation", None)
    return build_semantic_target_inventory(
        ctx.planner_source_materialization,
        additional_candidate_paths=observed_candidate_paths(observation),
    )


# Qwen3.5-35B has a 128 k context window; 2200 tokens is far too conservative.
# Use 8000 tokens (~6000 words) as the boundary so normal project contexts get
# the full planning prompt.
MINIMAL_PROMPT_TOKEN_THRESHOLD = 8000


def apply_replace_anchor_realignment(
    ctx: OrchestrationRunContext, plan: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Restore the file's own blank lines into legacy replace anchors, and report it.

    Placed here under the Phase 10T ``planning_flow`` line gate (retired by
    P48-ARCH-05); its only caller is Planning.
    """

    plan, report = normalize_blank_line_divergent_replace_anchors(
        plan,
        project_dir=ctx.orchestration_state.project_dir,
        source_materialization=ctx.planner_source_materialization,
    )
    if report.get("changed"):
        ctx.logger.info(
            "[ORCHESTRATION] Realigned replace anchors onto current source: %s",
            report,
        )
        emit_phase_event(
            ctx.orchestration_state,
            ctx.emit_live,
            level="INFO",
            phase="planning",
            message="[ORCHESTRATION] Realigned replace anchors onto current source",
            details=report,
        )
    return plan


def select_minimal_prompt_first_strategy(
    *,
    ctx: OrchestrationRunContext,
    workspace_review: dict,
    planning_prompt_tokens: int,
    compress_project_context: Any,
) -> tuple[bool, str | None]:
    """Decide whether Planning starts on the minimal prompt, and say why.

    ``retry_with_minimal_prompt`` takes a fixed ``dense_planning_context``
    reason because that value also selects the minimal timeout limit, so the
    condition that actually selected the minimal prompt has to be reported
    separately or the evidence reads as a density decision it usually is not.
    """

    start = PlannerService.should_start_with_minimal_prompt(
        ctx.prompt,
        ctx.orchestration_state.project_context,
    )
    trigger = "planner_heuristic" if start else None
    if planning_prompt_tokens > MINIMAL_PROMPT_TOKEN_THRESHOLD:
        start = True
        trigger = "dense_planning_context"
        # Always compress project_context when the prompt is dense.  Later
        # tasks in a session accumulate workspace files that inflate the
        # project_context even when no debug/completed steps exist, causing
        # dense_planning_context failures for beta-python and gamma-docs tasks.
        compressed = compress_project_context(ctx.orchestration_state)
        if compressed:
            ctx.orchestration_state.project_context = compressed
            ctx.logger.info(
                "[ORCHESTRATION] Context compressed for dense planning (%d chars)",
                len(compressed),
            )
    return start, trigger


def _retry_with_minimal_prompt(
    *,
    ctx: OrchestrationRunContext,
    planning_timeout_seconds: int,
    reason: str,
    prompt_profile: str = "default",
    knowledge_context: Any | None = None,
) -> Dict[str, Any]:
    return PlannerService.retry_with_minimal_prompt(
        runtime_service=ctx.runtime_service,
        task_description=ctx.prompt,
        project_dir=ctx.orchestration_state.project_dir,
        timeout_seconds=planning_timeout_seconds,
        logger=ctx.logger,
        emit_live=ctx.emit_live,
        reason=reason,
        prompt_profile=prompt_profile,
        workflow_profile=ctx.workflow_profile,
        workflow_phases=getattr(ctx, "workflow_phases", []),
        workspace_has_existing_files=getattr(
            ctx, "workspace_has_existing_files", False
        ),
        knowledge_context=_usable_knowledge_context(knowledge_context),
        validation_profile=_planning_validation_profile(ctx),
        project_context=ctx.orchestration_state.project_context,
        workspace_identity=_planner_workspace_identity(ctx),
        planner_contract=ctx.planner_contract,
        source_materialization=getattr(ctx, "planner_source_materialization", None),
        read_only_observation=getattr(ctx, "read_only_observation", None),
        intent_mode=getattr(ctx, "intent_mode", "default"),
    )


def _repair_planning_output(
    *,
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState | None = None,
    planning_timeout_seconds: int,
    malformed_output: str,
    reason: str,
    rejection_reasons: list[str] | None = None,
    prompt_profile: str = "default",
    knowledge_context: Any | None = None,
) -> Dict[str, Any]:
    """Dispatch one Planning repair generation.

    PER1: this is the single funnel every Planning repair dispatch goes
    through, so it mints the one evidence identity for the candidate this call
    produces.  ``planning_repair_evidence_seq`` is carried on the run context
    and consumed by the arbitration writer that persists the failed triplet for
    that same candidate, which is always the most recent generation. Immutable
    caller-owned failures are settled before a candidate identity is minted.
    """
    refusal = refuse_immutable_planner_contract(ctx)
    if refusal is not None:
        raise RuntimeError(refusal["reason"])

    from app.task_intent import render_create_only_guidance

    ctx.planning_repair_evidence_seq = (
        int(getattr(ctx, "planning_repair_evidence_seq", 0) or 0) + 1
    )

    guidance_block = _collect_repair_guidance(ctx)
    intent_guidance = render_create_only_guidance(
        getattr(ctx, "intent_mode", "default")
    )
    if intent_guidance:
        guidance_block = "\n\n".join(
            block for block in (guidance_block, intent_guidance) if block
        )
    if retry_state and repair_context_requires_source_materialization(
        execution_profile=ctx.execution_profile,
        reason=reason,
        rejection_reasons=rejection_reasons,
    ):
        retry_state.source_materialization_required_after_repair = True
    repair_source_evidence: dict[str, Any] = {}
    result = PlannerService.repair_output(
        runtime_service=ctx.runtime_service,
        task_description=ctx.prompt,
        malformed_output=malformed_output,
        project_dir=ctx.orchestration_state.project_dir,
        timeout_seconds=planning_timeout_seconds,
        logger=ctx.logger,
        emit_live=ctx.emit_live,
        reason=reason,
        rejection_reasons=rejection_reasons,
        prompt_profile=prompt_profile,
        workflow_profile=ctx.workflow_profile,
        workflow_phases=getattr(ctx, "workflow_phases", []),
        workspace_has_existing_files=getattr(
            ctx, "workspace_has_existing_files", False
        ),
        knowledge_context=knowledge_context,
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        repair_evidence_attempt=ctx.planning_repair_evidence_seq,
        guidance_block=guidance_block,
        workspace_identity=_planner_workspace_identity(ctx),
        planner_contract=ctx.planner_contract,
        source_materialization=getattr(ctx, "planner_source_materialization", None),
        read_only_observation=getattr(ctx, "read_only_observation", None),
        repair_source_evidence_sink=repair_source_evidence,
        **PlannerService.planning_response_evidence_kwargs(ctx.runtime_service),
    )
    if isinstance(result, dict) and result.get("status") == "completed":
        # The provider request completed. The caller may still reject an
        # empty, malformed or structurally unusable payload, but that semantic
        # failure must not renew the whole Planning invocation.
        ctx.planning_repair_response_completed = True
    if repair_source_evidence:
        from app.services.orchestration.phases.plan_target_refinement import (
            admit_repair_rendered_sources,
        )

        materialization, admitted = admit_repair_rendered_sources(
            getattr(ctx, "planner_source_materialization", None),
            repair_source_evidence.get("evidence"),
        )
        if admitted:
            ctx.planner_source_materialization = materialization
            emit_phase_event(
                ctx.orchestration_state,
                ctx.emit_live,
                level="INFO",
                phase="planning",
                message=(
                    "[ORCHESTRATION] Repair-rendered complete source is "
                    "Planning-visible for the repaired Plan"
                ),
                details={"repair_rendered_paths": admitted},
            )
    return result


def _coerce_output_text(
    *,
    ctx: OrchestrationRunContext,
    planning_result: Any,
    output_result: Any,
    extract_structured_text: Callable[[Any], str],
) -> str:
    ctx.logger.info(
        "[ORCHESTRATION] Planning output type: %s, preview: %s",
        type(output_result),
        str(output_result)[:1500],
    )
    output_text = extract_structured_text(output_result)
    if not output_text.strip() and isinstance(output_result, dict):
        output_text = json.dumps(output_result)
        ctx.logger.info(
            "[ORCHESTRATION] Structured text extraction empty; using full JSON"
        )
    if not output_text.strip():
        fallback_text = extract_structured_text(planning_result)
        if fallback_text.strip():
            output_text = fallback_text
            ctx.logger.info(
                "[ORCHESTRATION] Output field was empty; recovered planning text from full result payload"
            )
    if (
        not output_text.strip()
        and isinstance(planning_result, dict)
        and planning_result
    ):
        output_text = json.dumps(planning_result)
        ctx.logger.info(
            "[ORCHESTRATION] Using serialized full planning result payload as final fallback"
        )
    elif isinstance(output_result, str):
        ctx.logger.info("[ORCHESTRATION] Raw string response")
    else:
        ctx.logger.info(
            "[ORCHESTRATION] Structured text extracted from %s",
            type(output_result),
        )
    if isinstance(output_text, str):
        output_text = re.sub(r"^\s*```(?:json)?\s*|\s*```$", "", output_text.strip())
    return output_text


def refuse_immutable_planner_contract(
    ctx: OrchestrationRunContext,
) -> dict[str, Any] | None:
    """Settle an applicable caller-owned blocker before any model dispatch."""
    # Ordinary Repair contexts need not carry bootstrap Task metadata.
    if ctx.planner_contract is None:
        return None

    from app.services.orchestration.phases.planning_task1_bootstrap import (
        is_first_ordered_task,
    )
    from app.services.orchestration.planning.task_bootstrap_contract import (
        immutable_planner_contract_failure,
    )

    if (
        not is_first_ordered_task(ctx.task)
        or _planning_validation_profile(ctx) != "implementation"
        or ctx.workflow_stage in READ_ONLY_WORKFLOW_STAGES
        or (ctx.workflow_stage is None and ctx.execution_profile == "review_only")
    ):
        return None
    resolution = immutable_planner_contract_failure(ctx.planner_contract)
    if resolution is None:
        return None
    reason = "repair_candidate_rejected_by_bootstrap_contract"
    message = (
        "Task 1 bootstrap requires a registered planner contract with explicit "
        "source/test facts: " + resolution["reason"]
    )
    ctx.orchestration_state.plan = []
    ctx.orchestration_state.status = OrchestrationStatus.ABORTED
    ctx.orchestration_state.abort_reason = message
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="ERROR",
        phase="planning",
        message=message,
        details={"reason": reason, "planner_contract_resolution": resolution},
    )
    _finalize_planning_terminal_failure(
        ctx=ctx, failure_type=reason, failure_reason=message
    )
    return {"status": "failed", "reason": reason}


def _validate_planning_plan(
    ctx: OrchestrationRunContext,
    plan: list[dict[str, Any]],
    output_text: str,
):
    from app.services.agents.agent_runtime import resolve_execution_topology_for_role
    from app.services.orchestration.phases.planning_task1_bootstrap import (
        is_first_ordered_task as _is_first_ordered_task,
    )

    return ValidatorService.validate_plan(
        plan,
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
        workspace_identity=_planner_workspace_identity(ctx),
        planner_contract=ctx.planner_contract,
        source_materialization=getattr(ctx, "planner_source_materialization", None),
        execution_topology=resolve_execution_topology_for_role(
            getattr(ctx, "db", None)
        ),
        intent_mode=getattr(ctx, "intent_mode", "default"),
    )


def _truncated_multistep_collapse_diagnostics(
    *,
    output_text: str,
    extracted_plan: Any,
    repair_stage: str,
) -> dict[str, Any]:
    """Describe a collapsed multi-step response without changing policy."""

    text = output_text or ""
    raw_step_mentions = re.findall(
        r'(?:\\)?["\']step_number(?:\\)?["\']\s*:\s*(\d+)',
        text,
        flags=re.IGNORECASE,
    )
    step_mentions: list[int] = []
    for raw_step in raw_step_mentions:
        try:
            step_mentions.append(int(raw_step))
        except (TypeError, ValueError):
            continue

    description_mentions = len(
        re.findall(
            r'(?:\\)?["\']description(?:\\)?["\']\s*:',
            text,
            flags=re.IGNORECASE,
        )
    )
    original_step_count = max(
        len(set(step_mentions)),
        max(step_mentions) if step_mentions else 0,
        description_mentions,
        len(extracted_plan or []) if isinstance(extracted_plan, list) else 0,
    )

    absorbing_step = None
    if isinstance(extracted_plan, list) and extracted_plan:
        first_step = extracted_plan[0]
        if isinstance(first_step, dict):
            try:
                absorbing_step = int(first_step.get("step_number") or 1)
            except (TypeError, ValueError):
                absorbing_step = 1
        else:
            absorbing_step = 1

    subcodes = [
        (
            f"original_steps_detected_{original_step_count}"
            if original_step_count > 1
            else "original_steps_unknown"
        ),
        (
            f"absorbed_into_step_{absorbing_step}"
            if absorbing_step is not None
            else "absorbed_step_unknown"
        ),
        (
            "collapse_after_first_repair"
            if repair_stage == "after_first_repair"
            else "collapse_before_first_repair"
        ),
    ]
    return {
        "truncated_multistep_subcodes": subcodes,
        "truncated_multistep_original_step_count": (
            original_step_count if original_step_count > 1 else None
        ),
        "truncated_multistep_absorbing_step": absorbing_step,
        "truncated_multistep_repair_stage": repair_stage,
    }


def _normalized_step_numbers(raw_steps: Any) -> list[int]:
    step_numbers: list[int] = []
    if isinstance(raw_steps, dict):
        raw_iterable = raw_steps.keys()
    else:
        raw_iterable = raw_steps or []
    for raw_step in raw_iterable:
        try:
            step_numbers.append(int(raw_step))
        except (TypeError, ValueError):
            continue
    return sorted(set(step_numbers))


def _build_repair_rejection_reasons(
    reasons: list[str],
    verdict_details: Dict[str, Any] | None,
) -> list[str]:
    """Add precise validator diagnostics to repair without changing verdicts."""

    base_reasons = list(reasons or [])
    details = verdict_details or {}
    subcodes = set(details.get("brittle_command_subcodes") or [])
    targeted_reasons: list[str] = []

    step_lengths = details.get("brittle_command_step_command_lengths") or {}
    raw_steps = details.get("oversized_command_steps") or []
    step_numbers: list[int] = []
    if "oversized_command_length" in subcodes:
        step_numbers = _normalized_step_numbers(raw_steps)
    if not step_numbers:
        step_numbers = _normalized_step_numbers(step_lengths)
    if "oversized_command_length" in subcodes and step_numbers:
        lengths_by_step: list[str] = []
        for step_number in step_numbers:
            raw_lengths = step_lengths.get(step_number) or step_lengths.get(
                str(step_number)
            )
            lengths: list[int] = []
            for raw_length in raw_lengths or []:
                try:
                    lengths.append(int(raw_length))
                except (TypeError, ValueError):
                    continue
            if lengths:
                rendered_lengths = ", ".join(
                    str(length) for length in sorted(set(lengths))
                )
                lengths_by_step.append(f"step {step_number}: {rendered_lengths} chars")

        if lengths_by_step:
            length_clause = "; ".join(lengths_by_step)
        else:
            length_clause = (
                f"steps {step_numbers} exceed {MAX_PLANNING_COMMAND_CHARS} chars"
            )

        targeted_reasons.append(
            f"Step {step_numbers}: command body too long "
            f"(oversized_command_length; {length_clause}; max "
            f"{MAX_PLANNING_COMMAND_CHARS}). Rewrite as short printf/file edit "
            "commands. No heredoc."
        )

    if "multiple_heredoc_across_plan" in subcodes:
        try:
            heredoc_count = int(details.get("heredoc_command_count") or 0)
        except (TypeError, ValueError):
            heredoc_count = 0
        count_clause = (
            f"{heredoc_count} heredoc blocks found"
            if heredoc_count
            else "multiple heredoc blocks found"
        )
        targeted_reasons.append(
            f"Plan: {count_clause} (multiple_heredoc_across_plan). Rewrite file "
            "writes with printf. No heredoc."
        )

    step_details = details.get("brittle_command_step_details") or {}
    heredoc_subcodes = subcodes.intersection(
        {
            "disallowed_heredoc_shape",
            "multiple_heredoc_in_command",
            "looped_heredoc",
            "unsafe_heredoc_target",
            "markdown_wrapped_heredoc",
        }
    )
    if heredoc_subcodes:
        heredoc_steps = sorted(
            {
                step_number
                for step_number in _normalized_step_numbers(step_details)
                if heredoc_subcodes.intersection(
                    set(
                        step_details.get(step_number)
                        or step_details.get(str(step_number))
                        or []
                    )
                )
            }
        )
        step_label = f"Step {heredoc_steps}" if heredoc_steps else "Plan"
        targeted_reasons.append(
            f"{step_label}: invalid heredoc shape "
            f"({', '.join(sorted(heredoc_subcodes))}). Rewrite file writes with "
            "printf. No heredoc."
        )

    if "brittle_inline_python" in subcodes:
        inline_python_steps = sorted(
            {
                step_number
                for step_number in _normalized_step_numbers(step_details)
                if "brittle_inline_python"
                in set(
                    step_details.get(step_number)
                    or step_details.get(str(step_number))
                    or []
                )
            }
        )
        step_label = f"Step {inline_python_steps}" if inline_python_steps else "Plan"
        targeted_reasons.append(
            f"{step_label}: brittle inline Python (brittle_inline_python). "
            "Use ops for file content and verify Python with python -m py_compile, "
            "python -m unittest, or python -m pytest. If an import assertion is "
            "needed, create a tiny test file with ops instead of inline python -c."
        )

    if details.get("placeholder_only_implementation"):
        targeted_reasons.append(
            "placeholder_only_implementation: implementation steps look like stubs "
            "or placeholders. Replace TODO/pass/stub/touch-only content with real "
            "minimal behavior and verify it."
        )
        placeholder_ops = [
            item
            for item in (details.get("placeholder_source_write_ops") or [])
            if isinstance(item, dict)
        ]
        for item in placeholder_ops[:3]:
            path = str(item.get("path") or "").strip()
            excerpt = " ".join(str(item.get("content_excerpt") or "").split())[:220]
            if not path:
                continue
            targeted_reasons.append(
                "placeholder_only_implementation source write: preserve source "
                f"write path `{path}`; replace placeholder/stub content with real "
                "implementation; do not convert package imports to `src.*` imports; "
                "do not remove materializing source operations. "
                f"Offending content excerpt: {excerpt}"
            )

    if "too_many_lines" in subcodes:
        too_many_line_steps = [
            step_number
            for step_number in _normalized_step_numbers(step_details)
            if "too_many_lines"
            in set(
                step_details.get(step_number)
                or step_details.get(str(step_number))
                or []
            )
        ]
        if too_many_line_steps:
            targeted_reasons.append(
                f"Step {too_many_line_steps}: command body too long "
                "(too_many_lines). Use ops write_file for file bodies. No heredoc."
            )

    weak_verification_steps = _normalized_step_numbers(
        details.get("weak_verification_steps") or []
    )
    if weak_verification_steps:
        targeted_reasons.append(
            f"weak_verification_steps: steps {weak_verification_steps} use weak "
            "verification commands; replace with pytest, python -m, or npm run build; "
            "python -c file/content assertion is also valid for static HTML."
        )

    missing_verification_steps = _normalized_step_numbers(
        details.get("missing_verification_steps") or []
    )
    if missing_verification_steps:
        semantic_violation_codes = {
            str(code or "").strip()
            for code in details.get("semantic_violation_codes") or []
            if str(code or "").strip()
        }
        if not semantic_violation_codes or semantic_violation_codes == {
            "missing_verification_command"
        }:
            targeted_reasons.append(
                "validator_issue: code=missing_verification_command; "
                "field=verification; steps="
                f"[{','.join(str(step) for step in missing_verification_steps)}]; "
                "require=nonempty project verification; output=full_plan"
            )
        targeted_reasons.append(
            "missing_verification_steps: steps "
            f"{missing_verification_steps} are missing verification commands; "
            "add pytest, python -m, npm run build, or an equivalent project test "
            "command that proves behavior for each implementation-heavy step."
        )

    if details.get("missing_materialization_for_implementation"):
        targeted_reasons.append(
            "missing_source_materialization: implementation-heavy plans must "
            "include at least one concrete source edit in the existing package. "
            "Use ops write_file or replace_in_file for the real source file named "
            "by tests/source context; inspect/test-only steps are not enough."
        )

    task1_bootstrap_contract = details.get("task1_bootstrap_contract")
    if isinstance(task1_bootstrap_contract, dict):
        required_artifacts = [
            str(path or "").strip()
            for path in task1_bootstrap_contract.get("required_artifacts") or []
            if str(path or "").strip()
        ]
        required_source_files = [
            str(path or "").strip()
            for path in task1_bootstrap_contract.get("required_source_files") or []
            if str(path or "").strip()
        ]
        required_test_files = [
            str(path or "").strip()
            for path in task1_bootstrap_contract.get("required_test_files") or []
            if str(path or "").strip()
        ]
        required_verification = [
            str(command or "").strip()
            for command in task1_bootstrap_contract.get("required_verification") or []
            if str(command or "").strip()
        ]
        package_markers = [
            str(path or "").strip()
            for path in task1_bootstrap_contract.get("python_package_markers") or []
            if str(path or "").strip()
        ]
        forbidden_src_imports = [
            str(import_name or "").strip()
            for import_name in (
                task1_bootstrap_contract.get("forbidden_python_src_imports") or []
            )
            if str(import_name or "").strip()
        ]
        violation_codes = [
            str(code or "").strip()
            for code in task1_bootstrap_contract.get("violation_codes") or []
            if str(code or "").strip()
        ]
        if violation_codes:
            targeted_reasons.append(
                "task1_bootstrap_contract: Repair must satisfy the same "
                "TaskBootstrapContract payload that caused validation rejection; "
                f"violation_codes={violation_codes[:8]}; "
                f"required_artifacts={required_artifacts[:8]}; "
                f"required_source_files={required_source_files[:8]}; "
                f"required_test_files={required_test_files[:8]}; "
                f"required_verification={required_verification[:4]}; "
                f"python_package_markers={package_markers[:8]}; "
                f"forbidden_python_src_imports={forbidden_src_imports[:8]}. "
                "Do not drop required tests or package markers. For Python "
                "src-layout tests, import the package namespace, not `src.*`."
            )

    missing_commands_steps = _normalized_step_numbers(
        details.get("missing_commands_steps") or []
    )
    if missing_commands_steps:
        targeted_reasons.append(
            "missing_commands_steps: steps "
            f"{missing_commands_steps} have no runnable command or file op; "
            "add a bounded shell command such as python -c, python -m, node -e, "
            "npm run, pytest, or an ops write_file/replace_in_file operation. "
            "If the step already has a valid verification command, copy that "
            "same command into commands instead of leaving commands empty."
        )

    physical_src_details = [
        item
        for item in (details.get("physical_src_import_details") or [])
        if isinstance(item, dict)
    ]
    if details.get("physical_src_import_materializations"):
        invalid_lines: list[str] = []
        for item in physical_src_details[:5]:
            for line in item.get("invalid_imports") or []:
                line_text = str(line or "").strip()
                if line_text and line_text not in invalid_lines:
                    invalid_lines.append(line_text)
        invalid_clause = (
            " Invalid import line(s): " + "; ".join(invalid_lines[:5])
            if invalid_lines
            else ""
        )
        targeted_reasons.append(
            "physical_src_import: Do not use `src.` as a Python import prefix in "
            "src-layout projects. Keep tests importing package paths such as "
            "`from math_tools.operations import add`; create or edit "
            "`src/math_tools/operations.py` instead of rewriting tests to "
            "`from src.math_tools import ...`." + invalid_clause
        )

    undefined_python_test_files = [
        str(path or "").strip()
        for path in (details.get("undefined_python_test_name_materializations") or [])
        if str(path or "").strip()
    ]
    if undefined_python_test_files:
        targeted_reasons.append(
            "undefined_python_test_names: Keep the intended tests and existing "
            "assertions; correct only the undefined names. Every name must be "
            "imported, defined, or provided by pytest fixtures, without "
            "`src.`-prefixed imports. Offending "
            f"test file(s): {undefined_python_test_files[:5]}"
        )

    undefined_python_decorator_files = [
        str(path or "").strip()
        for path in (details.get("undefined_python_decorator_materializations") or [])
        if str(path or "").strip()
    ]
    if undefined_python_decorator_files:
        targeted_reasons.append(
            "framework_mismatch: Plan writes Python decorators whose root name is "
            "undefined. Preserve the framework already present in existing source "
            "and tests; for argparse CLIs, implement behavior in the existing "
            "parser/build_parser/main flow instead of inventing Typer/Click/"
            "FastAPI/Django decorators such as @app.command or @router.*. "
            "Offending source file(s): "
            f"{undefined_python_decorator_files[:5]}"
        )

    nested_workspace_steps = _normalized_step_numbers(
        details.get("nested_workspace_steps") or []
    )
    if nested_workspace_steps:
        workspace_name = str(details.get("nested_workspace_name") or "").strip()
        workspace_prefix = str(details.get("nested_workspace_prefix") or "").strip()
        offending_fragments = details.get("nested_workspace_offending_fragments") or {}
        fragment_clauses: list[str] = []
        for step_number in nested_workspace_steps:
            fragments = offending_fragments.get(step_number) or offending_fragments.get(
                str(step_number)
            )
            if fragments:
                fragment_clauses.append(
                    f"step {step_number}: {', '.join(str(f) for f in fragments[:4])}"
                )
        fragments_clause = (
            "; ".join(fragment_clauses)
            if fragment_clauses
            else f"steps {nested_workspace_steps}"
        )
        offending_alias = str(details.get("offending_root_alias") or "").strip()
        logical_name = str(details.get("logical_project_name") or "").strip()
        physical_basename = str(details.get("physical_runtime_basename") or "").strip()
        corrected_fragments = details.get("corrected_fragments") or {}
        corrected_clause = ""
        if corrected_fragments:
            corrected_values = corrected_fragments.get(
                nested_workspace_steps[0]
            ) or corrected_fragments.get(str(nested_workspace_steps[0]))
            if corrected_values:
                corrected_clause = (
                    " Corrected forms: "
                    + "; ".join(str(value) for value in corrected_values[:4])
                    + "."
                )
        if offending_alias and logical_name and physical_basename:
            targeted_reasons.append(
                "nested_workspace_violation: "
                f'offending alias "{offending_alias}" duplicates the logical '
                f'project root "{logical_name}" or physical runtime root; '
                f'physical runtime directory "{physical_basename}" is not a '
                "semantic project name. "
                f"Offending text: {fragments_clause}. "
                f"Remove any `mkdir {offending_alias}` / `cd {offending_alias}` "
                f"step and strip the `{offending_alias}/` prefix from paths and "
                f"commands so they are relative to the current root.{corrected_clause} "
                "Preserve all other valid steps unchanged."
            )
        else:
            targeted_reasons.append(
                "nested_workspace_violation: "
                f'You are already inside workspace "{workspace_name}"; do not '
                f"recreate or enter it. Offending text: {fragments_clause}. "
                f"Remove any `mkdir {workspace_name}` / `cd {workspace_name}` step "
                f"and strip the `{workspace_prefix}` prefix from paths and commands "
                "so they are relative to the workspace root "
                f'(e.g. "{workspace_prefix}app.py" becomes "app.py"). '
                "Preserve all other valid steps unchanged."
            )

    nested_project_root_steps = _normalized_step_numbers(
        details.get("nested_project_root_steps") or []
    )
    if nested_project_root_steps:
        root_names = details.get("nested_project_root_names") or {}
        name_clauses: list[str] = []
        for step_number in nested_project_root_steps:
            root_name = root_names.get(step_number) or root_names.get(str(step_number))
            if root_name:
                name_clauses.append(f'step {step_number}: "{root_name}"')
        names_clause = (
            "; ".join(name_clauses)
            if name_clauses
            else f"steps {nested_project_root_steps}"
        )
        targeted_reasons.append(
            "nested_project_root_violation: Plan materializes the deliverable "
            f"under a new top-level folder instead of the task workspace root "
            f"({names_clause}). Write files directly at the workspace root "
            "(or under an existing in-place directory) instead of scaffolding "
            "a new nested project folder. Preserve all other valid steps "
            "unchanged."
        )

    truncated_subcodes = details.get("truncated_multistep_subcodes") or []
    if truncated_subcodes:
        original_step_count = details.get("truncated_multistep_original_step_count")
        absorbing_step = details.get("truncated_multistep_absorbing_step")
        step_clause = (
            f"step {absorbing_step}" if absorbing_step is not None else "one step"
        )
        return_clause = (
            f"Return {original_step_count} separate step objects"
            if original_step_count
            else "Return separate step objects"
        )
        targeted_reasons.append(
            f"{return_clause}; do not merge into {step_clause}. "
            "truncated_multistep_subcodes: "
            f"{', '.join(str(code) for code in truncated_subcodes)}."
        )

    # The verdict reasons describe only the first unsupported-command step.
    unsupported_step_reasons = details.get("unsupported_step_command_reasons") or {}
    for step_number in _normalized_step_numbers(unsupported_step_reasons):
        step_reason = str(
            unsupported_step_reasons.get(str(step_number))
            or unsupported_step_reasons.get(step_number)
            or ""
        )
        if (
            step_reason
            and step_reason not in base_reasons
            and step_reason not in targeted_reasons
        ):
            targeted_reasons.append(step_reason)

    return targeted_reasons + base_reasons


def _brittle_command_diagnostic_details(
    verdict_details: Dict[str, Any] | None,
) -> dict[str, Any]:
    details = verdict_details or {}
    diagnostics: dict[str, Any] = {}
    subcodes = details.get("brittle_command_subcodes") or []
    if not subcodes:
        return diagnostics

    diagnostics["brittle_command_subcodes"] = list(subcodes)
    step_details = details.get("brittle_command_step_details") or {}
    if step_details:
        diagnostics["brittle_command_step_details"] = dict(step_details)
    return diagnostics


def _truncated_multistep_diagnostic_details(
    verdict_details: Dict[str, Any] | None,
) -> dict[str, Any]:
    details = verdict_details or {}
    subcodes = details.get("truncated_multistep_subcodes") or []
    if not subcodes:
        return {}
    return {
        "truncated_multistep_subcodes": list(subcodes),
        "truncated_multistep_original_step_count": details.get(
            "truncated_multistep_original_step_count"
        ),
        "truncated_multistep_absorbing_step": details.get(
            "truncated_multistep_absorbing_step"
        ),
        "truncated_multistep_repair_stage": details.get(
            "truncated_multistep_repair_stage"
        ),
    }


def _shadow_warning_details(
    verdict_details: Dict[str, Any] | None,
) -> dict[str, Any]:
    details = verdict_details or {}
    warnings = details.get("shadow_warnings") or []
    if not isinstance(warnings, list) or not warnings:
        return {}
    return {
        "shadow_warnings": [
            warning for warning in warnings[:10] if isinstance(warning, dict)
        ]
    }


def _plan_contract_diagnostics(
    verdict_details: Dict[str, Any] | None,
) -> dict[str, Any]:
    details = verdict_details or {}
    diagnostics = {
        key: details.get(key)
        for key in (
            "step_count",
            "max_command_length",
            "heredoc_command_count",
            "command_total_chars",
        )
    }
    diagnostics.update(_brittle_command_diagnostic_details(details))
    diagnostics.update(_truncated_multistep_diagnostic_details(details))
    diagnostics.update(_shadow_warning_details(details))
    return diagnostics


def _terminal_validation_failure_details(
    plan_verdict: Any,
    *,
    plan: list | None = None,
    retry_state: Any = None,
    source_materialization: Any = None,
) -> dict[str, Any]:
    details = {
        "reason": "planning_validation_failed_after_repair",
        "validation_reasons": list(plan_verdict.reasons or [])[:5],
        "planning_root_cause": _planning_root_cause_from_plan_verdict(plan_verdict),
    }
    details.update(_brittle_command_diagnostic_details(plan_verdict.details))
    details.update(_truncated_multistep_diagnostic_details(plan_verdict.details))
    details.update(_shadow_warning_details(plan_verdict.details))
    if plan is not None:
        evidence = _extract_stale_replace_evidence_from_plan(
            plan,
            source_operation_findings=(plan_verdict.details or {}).get(
                "source_operation_findings"
            ),
            source_materialization=source_materialization,
        )
        if evidence:
            details["stale_replace_evidence"] = evidence
    if retry_state is not None:
        details["planning_root_cause"] = _terminal_planning_root_cause(retry_state)
    return details


PLANNING_ROOT_CAUSES = {
    "invalid_python",
    "missing_verification",
    "missing_source_materialization",
    "stale_replace",
    "framework_mismatch",
    "retry_exhausted",
    "repair_timeout",
    "unknown",
}


def _normalize_planning_root_cause(value: Any) -> str:
    root_cause = str(value or "").strip()
    return root_cause if root_cause in PLANNING_ROOT_CAUSES else "unknown"


def _planning_root_cause_from_issue_key(issue_key: str | None) -> str:
    if issue_key in ("stale_replace_ops_steps", "empty_replace_old_text_steps"):
        return "stale_replace"
    if issue_key == "weak_verification_steps":
        return "missing_verification"
    return "unknown"


def _planning_root_cause_from_immediate_repair_issues(
    immediate_repair_issues: dict[str, Any] | None,
) -> str:
    issues = immediate_repair_issues or {}
    if issues.get("stale_replace_ops_steps") or issues.get(
        "empty_replace_old_text_steps"
    ):
        return "stale_replace"
    if issues.get("weak_verification_steps"):
        return "missing_verification"
    return "unknown"


def _planning_root_cause_from_plan_verdict(plan_verdict: Any) -> str:
    details = getattr(plan_verdict, "details", None) or {}
    codes = {
        str(code or "").strip().lower()
        for code in details.get("semantic_violation_codes") or []
    }
    reasons = "\n".join(
        str(reason or "") for reason in getattr(plan_verdict, "reasons", []) or []
    )
    text = (json.dumps(details, default=str, sort_keys=True) + "\n" + reasons).lower()
    if "python_source_syntax_invalid" in codes or "python source syntax" in text:
        return "invalid_python"
    if details.get("missing_verification_steps") or "missing verification" in text:
        return "missing_verification"
    if "patch_strategy_fallback_required" in codes or "stale_replace" in text:
        return "stale_replace"
    if (
        details.get("undefined_python_decorator_materializations")
        or "framework_mismatch" in text
        or "undefined decorator" in text
    ):
        return "framework_mismatch"
    if (
        details.get("missing_source_materialization")
        or "missing_source_materialization" in codes
        or "source materialization" in text
    ):
        return "missing_source_materialization"
    return "unknown"


def _repair_root_cause_from_plan_verdict(plan_verdict: Any) -> str:
    details = getattr(plan_verdict, "details", None) or {}
    reasons = "\n".join(
        str(reason or "") for reason in getattr(plan_verdict, "reasons", []) or []
    )
    text = (json.dumps(details, default=str, sort_keys=True) + "\n" + reasons).lower()
    planning_root_cause = _planning_root_cause_from_plan_verdict(plan_verdict)
    if planning_root_cause != "unknown":
        return planning_root_cause
    if "source_api_regression" in text or "missing_required_symbols" in text:
        return "source_api_regression"
    if "placeholder or stub" in text or "placeholder_only_steps" in text:
        return "placeholder_stub"
    return "unknown"


def _repair_root_cause_from_arbitration(arbitration: dict[str, Any]) -> str:
    labels = {
        str(label or "").strip() for label in arbitration.get("regression_labels") or []
    }
    source_api = arbitration.get("source_api_contract") or {}
    python_syntax = arbitration.get("python_syntax") or {}
    if arbitration.get("invalid_output") or python_syntax.get("status") in {
        "regressed",
        "still_invalid",
    }:
        return "invalid_python"
    if (
        "source_api_regression" in labels
        or source_api.get("status") == "regressed"
        or source_api.get("missing_required_symbols")
    ):
        return "source_api_regression"
    if "stale_replace" in labels:
        return "stale_replace"
    if "framework_drift" in labels:
        return "framework_mismatch"
    if "removed_materialization" in labels:
        return "missing_source_materialization"
    if "removed_verification" in labels:
        return "missing_verification"
    return "unknown"


def _record_planning_root_cause(retry_state: Any, root_cause: Any) -> str:
    normalized = _normalize_planning_root_cause(root_cause)
    if normalized != "unknown":
        retry_state.planning_root_cause = normalized
    return getattr(retry_state, "planning_root_cause", "unknown")


def _record_repair_root_cause(
    retry_state: Any,
    *,
    root_cause: Any,
    stage: str,
    progress: bool = False,
) -> None:
    normalized = str(root_cause or "").strip() or "unknown"
    if normalized == "unknown":
        return
    if _normalize_planning_root_cause(normalized) != "unknown":
        _record_planning_root_cause(retry_state, normalized)
    sequence = getattr(retry_state, "repair_root_cause_sequence", [])
    stage_sequence = getattr(retry_state, "repair_stage_sequence", [])
    if not sequence or sequence[-1] != normalized:
        sequence.append(normalized)
        stage_sequence.append(str(stage or "unknown"))
    retry_state.repair_root_cause_sequence = sequence
    retry_state.repair_stage_sequence = stage_sequence
    if progress:
        retry_state.repair_progress_observed = True


def _root_cause_oscillation_details(
    retry_state: Any,
    *,
    latest_progress: bool = False,
) -> dict[str, Any] | None:
    if latest_progress:
        return None
    sequence = [
        str(item)
        for item in getattr(retry_state, "repair_root_cause_sequence", []) or []
        if str(item or "").strip() and str(item or "") != "unknown"
    ]
    distinct = list(dict.fromkeys(sequence))
    if len(distinct) < 2:
        return None
    return {
        "reason": "root_cause_oscillation_no_progress",
        "cross_stage_convergence_class": "root_cause_oscillation",
        "oscillation_detected": True,
        "oscillation_root_causes": distinct,
        "oscillation_stage_sequence": list(
            getattr(retry_state, "repair_stage_sequence", []) or []
        ),
        "oscillation_action": "stop_repair_loop",
    }


def _verifier_failures_decreased_materially(
    *,
    previous_failure_count: int | None,
    current_failure_count: int | None,
) -> bool:
    if previous_failure_count is None or current_failure_count is None:
        return False
    return current_failure_count < previous_failure_count


def _terminal_planning_root_cause(
    retry_state: Any,
    *,
    fallback: str = "retry_exhausted",
) -> str:
    root_cause = _normalize_planning_root_cause(
        getattr(retry_state, "planning_root_cause", None)
    )
    if root_cause != "unknown":
        return root_cause
    return _normalize_planning_root_cause(fallback)


def _repeated_physical_src_import_repair_details(
    plan_verdict: Any,
) -> dict[str, Any] | None:
    details = getattr(plan_verdict, "details", None) or {}
    files = details.get("physical_src_import_materializations") or []
    if not files:
        return None
    invalid_lines: list[str] = []
    for item in details.get("physical_src_import_details") or []:
        if not isinstance(item, dict):
            continue
        for line in item.get("invalid_imports") or []:
            line_text = str(line or "").strip()
            if line_text and line_text not in invalid_lines:
                invalid_lines.append(line_text)
    return {
        "reason": "repeated_physical_src_import",
        "physical_src_import_materializations": list(files)[:10],
        "invalid_imports": invalid_lines[:10],
    }


def _abort_repeated_physical_src_import_repair(
    *,
    ctx: OrchestrationRunContext,
    plan_verdict: Any,
    output_text: str,
) -> dict[str, str] | None:
    details = _repeated_physical_src_import_repair_details(plan_verdict)
    if not details:
        return None

    failure_type = "repeated_physical_src_import"
    ctx.orchestration_state.status = OrchestrationStatus.ABORTED
    ctx.orchestration_state.abort_reason = (
        "Planning repair repeated physical src-prefixed Python imports"
    )
    _emit_planning_diagnostics_contract_violation(
        ctx,
        reason=failure_type,
        contract_violations=plan_verdict.reasons,
        semantic_violation_codes=["physical_src_import"],
        contract_diagnostics=details,
        output_text=output_text,
        strategy_info=failure_type,
    )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="ERROR",
        phase="planning",
        message=(
            "[ORCHESTRATION] Planning repair repeated a physical "
            "src-prefixed Python import"
        ),
        details={
            **details,
            "validation_reasons": list(plan_verdict.reasons or [])[:5],
        },
    )
    invalid_imports = details.get("invalid_imports") or []
    failure_reason = (
        "Planning repair repeated physical src-prefixed Python imports after "
        "explicit repair guidance"
    )
    if invalid_imports:
        failure_reason += ": " + "; ".join(str(line) for line in invalid_imports[:4])
    _finalize_planning_terminal_failure(
        ctx=ctx,
        failure_type=failure_type,
        failure_reason=failure_reason,
    )
    if ctx.restore_workspace_snapshot_if_needed:
        ctx.restore_workspace_snapshot_if_needed("repeated physical src import")
    return {
        "status": "failed",
        "reason": failure_type,
    }


POST_PLAN_GROUNDING_REJECTED_AFTER_REPAIR = "post_plan_grounding_rejected_after_repair"


def _post_plan_grounding_repair_reasons(plan: Any, grounding: Any) -> list[str]:
    """State the admission failure; never name the file or edit to choose."""

    path = grounding.failure_path or "an existing file"
    operations = sorted(
        {
            str(operation.get("op"))
            for step in (plan if isinstance(plan, list) else [])
            if isinstance(step, dict)
            for operation in (step.get("ops") or [])
            if isinstance(operation, dict)
            and operation.get("op")
            and operation.get("path") == grounding.failure_path
        }
    )
    proposed = "/".join(operations) if operations else "mutation"
    # P48-ARCH-03: the second line states the producer's own failure fact.
    # Each line stays within 100 chars (the compact prompt cuts at 180).
    if grounding.failure_code == POST_PLAN_GROUNDING_CAPACITY_EXCEEDED:
        facts = [
            f"{grounding.failure_code}: Plan mutates existing files not yet shown",
            grounding.failure_detail or "grounding exceeds a source bound",
        ]
    elif grounding.failure_detail == DETAIL_REPLACE_OLD_TEXT_ABSENT:
        facts = [
            f"{grounding.failure_code}: Plan mutates {path}",
            "Its replace_in_file old text does not occur in that file's current source",
        ]
    else:
        facts = [
            f"{grounding.failure_code}: Plan mutates {path}",
            f"That existing file has no complete authoritative source; {proposed} cannot be admitted",
        ]
    return facts + [
        "Use a Plan supported by the supplied source evidence, or meet existing grounding requirements",
    ]


def _ground_post_plan_sources_or_abort_missing(
    *,
    ctx: OrchestrationRunContext,
    retry_state: Any,
    output_text: str,
    planning_timeout_seconds: int | None = None,
    prompt_profile: str = "default",
    repair_planning_output: Callable[..., Dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    grounding = ground_post_plan_source_materialization(
        ctx.orchestration_state.plan,
        project_dir=ctx.orchestration_state.project_dir,
        source_materialization=ctx.planner_source_materialization,
        workspace_identity=_planner_workspace_identity(ctx),
    )
    if not grounding.ok:
        failure_type = grounding.failure_code or "post_plan_grounding_failed"
        failure_reason = "Deterministic post-Plan source grounding failed"
        if grounding.failure_path:
            failure_reason += f" for {grounding.failure_path}"
        if grounding.failure_detail:
            failure_reason += f": {grounding.failure_detail}"
        # GR13: a Plan that nominated an ungroundable existing file is a Plan
        # defect.  It stays fail-closed for admission, but owns one pass of the
        # existing bounded repair funnel with the unchanged evidence context.
        # The repaired Plan is re-grounded on the next loop iteration; a second
        # rejection is terminal and deterministic (never a blind task retry).
        plan_target_ungroundable = (
            grounding.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE
        )
        if (
            plan_target_ungroundable
            and repair_planning_output is not None
            and planning_timeout_seconds is not None
            and not retry_state.repair_prompt_used
        ):
            emit_phase_event(
                ctx.orchestration_state,
                ctx.emit_live,
                level="WARN",
                phase="planning",
                message=(
                    "[ORCHESTRATION] Post-Plan source grounding rejected the "
                    "Plan's mutation target; starting bounded repair"
                ),
                details=grounding.to_dict(),
            )
            _emit_planning_diagnostics_contract_violation(
                ctx,
                reason=failure_type,
                contract_violations=[failure_reason],
                semantic_violation_codes=[failure_type],
                contract_diagnostics=grounding.to_dict(),
                output_text=output_text,
                strategy_info="post_plan_source_grounding",
            )
            retry_state.last_repair_reason = failure_type
            _record_repair_target(
                retry_state, codes=[failure_type], details=grounding.to_dict()
            )
            # P47-CORE-14: show the rejected Plan's targets to the repair.
            from app.services.orchestration.phases.plan_target_refinement import (
                refine_plan_target_evidence,
            )

            refinement = refine_plan_target_evidence(
                ctx=ctx,
                retry_state=retry_state,
                planning_timeout_seconds=planning_timeout_seconds,
                emit_phase_event=emit_phase_event,
            )
            operation_repair = _repair_ungrounded_replacements(
                ctx=ctx,
                retry_state=retry_state,
                refinement=refinement,
                output_text=output_text,
                planning_timeout_seconds=planning_timeout_seconds,
            )
            if operation_repair is not None:
                return operation_repair
            planning_result = repair_planning_output(
                ctx=ctx,
                retry_state=retry_state,
                planning_timeout_seconds=planning_timeout_seconds,
                malformed_output=output_text,
                reason=f"{failure_type}: {failure_reason}",
                rejection_reasons=_post_plan_grounding_repair_reasons(
                    ctx.orchestration_state.plan, grounding
                ),
                prompt_profile=prompt_profile,
            )
            retry_state.repair_prompt_used = True
            retry_state.consecutive_failures += 1
            return {"action": "continue", "planning_result": planning_result}
        terminal_failure_type = failure_type
        if plan_target_ungroundable:
            terminal_failure_type = POST_PLAN_GROUNDING_REJECTED_AFTER_REPAIR
            failure_reason = f"{failure_type}: {failure_reason}"
        ctx.orchestration_state.status = OrchestrationStatus.ABORTED
        ctx.orchestration_state.abort_reason = failure_reason
        emit_phase_event(
            ctx.orchestration_state,
            ctx.emit_live,
            level="ERROR",
            phase="planning",
            message="[ORCHESTRATION] Post-Plan source grounding failed closed",
            details=grounding.to_dict(),
        )
        _emit_planning_diagnostics_contract_violation(
            ctx,
            reason=failure_type,
            contract_violations=[failure_reason],
            semantic_violation_codes=[failure_type],
            contract_diagnostics=grounding.to_dict(),
            output_text=output_text,
            strategy_info="post_plan_source_grounding",
        )
        _finalize_planning_terminal_failure(
            ctx=ctx,
            failure_type=terminal_failure_type,
            failure_reason=failure_reason,
        )
        if ctx.restore_workspace_snapshot_if_needed:
            ctx.restore_workspace_snapshot_if_needed(
                "post-Plan source grounding failed"
            )
        return {"status": "failed", "reason": terminal_failure_type}
    ctx.planner_source_materialization = grounding.materialization
    return _abort_missing_source_materialization_repair(
        ctx=ctx,
        retry_state=retry_state,
        output_text=output_text,
    )


def _repair_ungrounded_replacements(
    *,
    ctx: OrchestrationRunContext,
    retry_state: Any,
    refinement: dict[str, Any],
    output_text: str,
    planning_timeout_seconds: int,
) -> dict[str, Any] | None:
    """Correct only the replacements whose target source was just acquired.

    Returns None, with the refined evidence unchanged, whenever the existing
    complete-Plan repair is still needed.
    """

    from app.services.orchestration.phases.planning_operation_repair_control import (
        attempt_operation_level_repair,
    )

    regions = refinement.get("regions") or []
    incomplete = {item["path"] for item in regions if item.get("status") != "complete"}
    newly_visible = frozenset(
        item["path"]
        for item in regions
        if item["path"] in (refinement.get("targets") or [])
        and item["path"] not in incomplete
    )
    if not newly_visible:
        return None
    refined = ctx.planner_source_materialization
    # Ground the other targets against the refined evidence, so that every
    # preserved operation is validated with the source it always needed.
    regrounded = ground_post_plan_source_materialization(
        ctx.orchestration_state.plan,
        project_dir=ctx.orchestration_state.project_dir,
        source_materialization=refined,
        workspace_identity=_planner_workspace_identity(ctx),
    )
    if not (
        regrounded.ok or regrounded.failure_detail == DETAIL_REPLACE_OLD_TEXT_ABSENT
    ):
        return None
    ctx.planner_source_materialization = regrounded.materialization
    control = attempt_operation_level_repair(
        ctx=ctx,
        retry_state=retry_state,
        output_text=output_text,
        planning_timeout_seconds=planning_timeout_seconds,
        newly_visible_paths=newly_visible,
    )
    if control["action"] == "fallback":
        ctx.planner_source_materialization = refined
        return None
    return control["result"] if control["action"] == "return" else control


def _abort_missing_source_materialization_repair(
    *,
    ctx: OrchestrationRunContext,
    retry_state: Any,
    output_text: str,
) -> dict[str, str] | None:
    task_text = " ".join(
        str(value or "")
        for value in (
            getattr(ctx.task, "title", None),
            getattr(ctx.task, "description", None),
            getattr(ctx, "prompt", None),
        )
    ).lower()
    task_is_test_focused = "test" in task_text and not any(
        marker in task_text
        for marker in ("implement", "fix", "build", "add source", "source edit")
    )
    if not (
        retry_state.repair_prompt_used
        and retry_state.source_materialization_required_after_repair
        and not plan_has_concrete_source_materialization(
            ctx.orchestration_state.plan,
            ctx.orchestration_state.project_dir,
            authoritative_source_paths=planner_contract_source_paths(
                getattr(ctx, "planner_contract", None)
            ),
        )
    ):
        return None
    if task_is_test_focused:
        return None

    failure_type = "planning_repair_missing_source_materialization"
    root_cause = _record_planning_root_cause(
        retry_state,
        "missing_source_materialization",
    )
    ctx.orchestration_state.status = OrchestrationStatus.ABORTED
    ctx.orchestration_state.abort_reason = (
        "Planning repair removed required source materialization"
    )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="ERROR",
        phase="planning",
        message=(
            "[ORCHESTRATION] Planning repair did not include a concrete source "
            "materialization"
        ),
        details={
            "reason": failure_type,
            "repair_reason": retry_state.last_repair_reason,
            "planning_root_cause": root_cause,
        },
    )
    _emit_planning_diagnostics_contract_violation(
        ctx,
        reason=failure_type,
        contract_violations=[
            "planning_repair_missing_source_materialization: repaired "
            "implementation-heavy plan must include at least one concrete source "
            "edit under src/ or the existing project package; inspect-only, "
            "test-only, and verification-only repairs are not acceptable"
        ],
        semantic_violation_codes=["missing_source_materialization"],
        contract_diagnostics={
            "repair_reason": retry_state.last_repair_reason,
            "planning_root_cause": root_cause,
        },
        output_text=output_text,
        strategy_info=failure_type,
    )
    _finalize_planning_terminal_failure(
        ctx=ctx,
        failure_type=failure_type,
        failure_reason=(
            "Planning repair for an implementation-heavy task did not include "
            "concrete source materialization under src/ or the existing project "
            "package."
        ),
        planning_root_cause=root_cause,
    )
    if ctx.restore_workspace_snapshot_if_needed:
        ctx.restore_workspace_snapshot_if_needed(
            "planning repair missing source materialization"
        )
    return {"status": "failed", "reason": failure_type}


def _abort_root_cause_oscillation_repair_loop(
    *,
    ctx: OrchestrationRunContext,
    retry_state: Any,
    allow_targeted_repair: bool = False,
) -> dict[str, str] | None:
    # A distinct root cause can be an intentional second-pass target (for
    # example stale replacement followed by missing verification).  That is
    # bounded repair progress, not oscillation; the caller still enforces the
    # per-target repair cap.
    if allow_targeted_repair:
        return None
    details = _root_cause_oscillation_details(retry_state)
    if not details:
        return None

    failure_type = "root_cause_oscillation_no_progress"
    ctx.orchestration_state.status = OrchestrationStatus.ABORTED
    ctx.orchestration_state.abort_reason = (
        "Planning repair root cause oscillated without execution or verifier "
        "progress"
    )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="ERROR",
        phase="planning",
        message=(
            "[ORCHESTRATION] Planning repair root cause oscillated without "
            "progress; stopping repair loop"
        ),
        details={
            **details,
            "planning_root_cause": _terminal_planning_root_cause(retry_state),
        },
    )
    try:
        append_orchestration_event(
            project_dir=ctx.control_state_location,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.CROSS_STAGE_CONVERGENCE,
            details={
                **details,
                "planning_root_cause": _terminal_planning_root_cause(retry_state),
            },
        )
    except Exception as exc:
        ctx.logger.debug(
            "[ORCHESTRATION] Failed to persist root-cause oscillation event: %s",
            exc,
        )
    _finalize_planning_terminal_failure(
        ctx=ctx,
        failure_type=failure_type,
        failure_reason=(
            "Planning repair root cause oscillated without progress: "
            + " -> ".join(details["oscillation_root_causes"])
        ),
        planning_root_cause=_terminal_planning_root_cause(retry_state),
    )
    if ctx.restore_workspace_snapshot_if_needed:
        ctx.restore_workspace_snapshot_if_needed("root cause oscillation")
    return {"status": "failed", "reason": failure_type}


def _post_repair_missing_verification_steps(plan_verdict: Any) -> list[int]:
    details = getattr(plan_verdict, "details", None) or {}
    missing_steps = _normalized_step_numbers(
        details.get("missing_verification_steps") or []
    )
    if not missing_steps:
        return []

    semantic_codes = set(details.get("semantic_violation_codes") or [])
    if semantic_codes and semantic_codes != {"missing_verification_command"}:
        return []

    blocking_detail_keys = (
        "weak_verification_steps",
        "brittle_command_subcodes",
        "placeholder_only_implementation",
        "non_runnable_steps",
        "background_process_steps",
        "nested_workspace_steps",
        "nested_project_root_steps",
        "malformed_shell_quoting_steps",
        "workflow_phase_violations",
        "stack_conflict",
    )
    if any(details.get(key) for key in blocking_detail_keys):
        return []

    reasons = [
        str(reason or "").lower()
        for reason in getattr(plan_verdict, "reasons", []) or []
    ]
    if reasons and any("missing verification" not in reason for reason in reasons):
        return []

    return missing_steps


def _post_repair_missing_command_steps(plan_verdict: Any) -> list[int]:
    details = getattr(plan_verdict, "details", None) or {}
    missing_steps = _normalized_step_numbers(
        details.get("missing_commands_steps") or []
    )
    if not missing_steps:
        return []

    blocking_detail_keys = (
        "missing_verification_steps",
        "weak_verification_steps",
        "brittle_command_subcodes",
        "placeholder_only_implementation",
        "non_runnable_steps",
        "background_process_steps",
        "nested_workspace_steps",
        "nested_project_root_steps",
        "malformed_shell_quoting_steps",
        "workflow_phase_violations",
        "stack_conflict",
    )
    if any(details.get(key) for key in blocking_detail_keys):
        return []

    reasons = [
        str(reason or "").lower()
        for reason in getattr(plan_verdict, "reasons", []) or []
    ]
    if reasons and any("without runnable commands" not in reason for reason in reasons):
        return []

    return missing_steps


def _post_repair_brittle_command_steps(plan_verdict: Any) -> list[int] | None:
    """Return step numbers eligible for brittle second repair, or None if blocked.

    Returns None when no brittle subcodes exist or other major issues are present
    (None = don't second-repair). Returns a list (possibly []) when brittle
    commands are the only remaining issue ([] = plan-level subcode, no step map).
    """

    details = getattr(plan_verdict, "details", None) or {}
    brittle_subcodes = details.get("brittle_command_subcodes") or []
    if not brittle_subcodes:
        return None

    # Don't second-repair for brittle commands when other major issues exist;
    # those need to be fixed first and the model must not be given conflicting instructions.
    blocking_detail_keys = (
        "missing_commands_steps",
        "missing_verification_steps",
        "placeholder_only_implementation",
        "non_runnable_steps",
        "background_process_steps",
        "nested_workspace_steps",
        "nested_project_root_steps",
        "workflow_phase_violations",
        "stack_conflict",
    )
    if any(details.get(key) for key in blocking_detail_keys):
        return None

    step_details = details.get("brittle_command_step_details") or {}
    return _normalized_step_numbers(step_details)


def _compress_project_context_for_planning(
    orchestration_state: Any,
    *,
    max_chars: int = 2800,
) -> str:
    current_context = str(getattr(orchestration_state, "project_context", "") or "")
    if len(current_context) <= max_chars:
        return current_context

    compact_state_summary = compress_orchestration_context(
        orchestration_state, max_chars=max_chars // 2
    )
    if compact_state_summary and compact_state_summary != "Step progress: 0/0":
        return compact_state_summary

    normalized = " ".join(current_context.split())
    if len(normalized) <= max_chars:
        return normalized

    head = normalized[: max_chars // 2].rstrip()
    tail = normalized[-(max_chars // 3) :].lstrip()
    return f"{head}\n...\n{tail}"


def _build_reasoning_artifact(
    *,
    ctx: OrchestrationRunContext,
    workspace_review: Dict[str, Any],
) -> Dict[str, Any]:
    plan = list(ctx.orchestration_state.plan or [])
    workspace_facts = [
        f"project_dir={ctx.orchestration_state.project_dir}",
        f"execution_profile={ctx.execution_profile}",
        f"workflow_profile={ctx.workflow_profile}",
    ]
    if workspace_review.get("has_existing_files"):
        workspace_facts.append("workspace already contains project files")
    file_count = int(workspace_review.get("file_count") or 0)
    source_file_count = int(workspace_review.get("source_file_count") or 0)
    if file_count or source_file_count:
        workspace_facts.append(
            f"workspace inventory shows {file_count} files and {source_file_count} source files"
        )
    review_summary = str(workspace_review.get("summary") or "").strip()
    if review_summary:
        workspace_facts.append(review_summary[:180])

    planned_actions = [
        str(step.get("description") or f"Step {index + 1}").strip()
        for index, step in enumerate(plan[:8])
        if str(step.get("description") or "").strip()
    ]
    verification_plan = []
    for step in plan[:8]:
        verification = str(step.get("verification") or "").strip()
        if verification:
            verification_plan.append(verification)
        elif step.get("expected_files"):
            verification_plan.append(
                "materialize expected files: "
                + ", ".join(
                    str(item) for item in (step.get("expected_files") or [])[:4]
                )
            )

    artifact = ReasoningArtifact(
        intent=" ".join(str(ctx.prompt or "").split())[:220],
        workspace_facts=workspace_facts[:8],
        planned_actions=planned_actions[:8],
        verification_plan=verification_plan[:8] or ["verify each planned step outcome"],
    )
    return artifact.to_dict()


def _should_repair_truncated_single_step_plan(
    *,
    prompt_profile: str,
    extracted_plan: list[dict[str, Any]] | None,
    execution_profile: str,
) -> bool:
    """Route compressed local-Qwen plans into repair instead of execution."""

    return (
        prompt_profile == "local_qwen_json_array"
        and execution_profile == "full_lifecycle"
        and isinstance(extracted_plan, list)
        and len(extracted_plan) == 1
    )


def _normalize_contract_violation_type(
    contract_violations: list[str] | None, default: str
) -> str:
    if not contract_violations:
        return default
    first = str(contract_violations[0] or "").strip().lower()
    if "multi-step prose" in first or "multi_step_prose" in first:
        return "multi_step_prose_summary"
    if "markdown" in first:
        return "markdown_wrapped_json"
    if "object wrapper" in first:
        return "object_wrapper_instead_of_top_level_array"
    if "extra keys" in first:
        return "extra_step_keys"
    if "missing" in first and "required" in first:
        return "missing_required_fields"
    if "background process" in first:
        return "background_process_command"
    if "non-runnable" in first:
        return "non_runnable_command"
    if "placeholder" in first:
        return "placeholder_only_step"
    normalized = re.sub(r"[^a-z0-9]+", "_", first).strip("_")
    return normalized[:80] or default


def _record_pending_repair_outcome(
    retry_state: _PlanningRetryState,
    *,
    attempt_number: int,
    original_violation_codes: list[str],
    targeted_violation_code: str | None,
    validator_details: dict[str, Any] | None = None,
) -> None:
    """Remember what a just-fired repair attempt targeted.

    Consumed by ``_emit_repair_outcome_if_pending`` on the next validation
    pass so repair effectiveness is queryable per category without a
    parallel metrics subsystem (reuses the existing ``emit_live`` event
    journal).
    """

    retry_state.pending_repair_outcome_attempt_number = attempt_number
    retry_state.pending_repair_outcome_targeted_violation_code = targeted_violation_code
    retry_state.pending_repair_outcome_original_violation_codes = list(
        original_violation_codes or []
    )[:8]
    details = validator_details or {}
    retry_state.pending_repair_outcome_identity = {
        key: details.get(key)
        for key in (
            "physical_runtime_basename",
            "logical_project_name",
            "display_project_path",
            "offending_root_alias",
            "offending_fragments",
            "corrected_fragments",
            "violation_kind",
        )
        if details.get(key) is not None
    }


def _emit_repair_outcome_if_pending(
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    plan_verdict: Any,
) -> None:
    """Emit a structured repair-outcome event for the most recent repair attempt.

    No-op when no repair is pending. Always clears the pending marker so a
    single validation pass cannot double-report.
    """

    if not retry_state.pending_repair_outcome_attempt_number:
        return
    attempt_number = retry_state.pending_repair_outcome_attempt_number
    original_codes = retry_state.pending_repair_outcome_original_violation_codes
    targeted_code = retry_state.pending_repair_outcome_targeted_violation_code
    retry_state.pending_repair_outcome_attempt_number = 0
    retry_state.pending_repair_outcome_targeted_violation_code = None
    retry_state.pending_repair_outcome_original_violation_codes = []

    post_repair_codes = list(
        (getattr(plan_verdict, "details", None) or {}).get("semantic_violation_codes")
        or []
    )
    target_violation_resolved = (
        targeted_code is not None and targeted_code not in post_repair_codes
    )
    same_violation_repeated = (
        targeted_code is not None and targeted_code in post_repair_codes
    )
    identity_metadata = dict(
        getattr(retry_state, "pending_repair_outcome_identity", {}) or {}
    )
    retry_state.pending_repair_outcome_identity = {}
    # Authoritative per-attempt record. Appended (never overwritten) so a
    # later attempt targeting a different violation cannot erase this
    # attempt's evidence; `compute_final_repair_outcome` reconciles all
    # attempts against the final authoritative violation codes at planning
    # exit instead of trusting any single attempt's resolved/repeated flags.
    retry_state.repair_attempt_outcomes.append(
        {
            "repair_attempt_number": attempt_number,
            "targeted_violation_code": targeted_code,
            "pre_repair_violation_codes": list(original_codes[:8]),
            "post_repair_violation_codes": list(post_repair_codes[:8]),
            "target_violation_resolved": target_violation_resolved,
            "same_violation_repeated": same_violation_repeated,
        }
    )
    ctx.emit_live(
        "WARN" if same_violation_repeated else "INFO",
        "[OPENCLAW][PLANNING_REPAIR_OUTCOME] repair effectiveness",
        metadata={
            "session_id": ctx.session_id,
            "task_id": ctx.task_id,
            "repair_attempt_number": attempt_number,
            "original_violation_codes": original_codes[:8],
            "targeted_violation_code": targeted_code,
            "repair_completed": True,
            "post_repair_violation_codes": post_repair_codes[:8],
            "target_violation_resolved": target_violation_resolved,
            "same_violation_repeated": same_violation_repeated,
            **identity_metadata,
            "repair_guidance_identity": identity_metadata,
        },
    )


def compute_final_repair_outcome(
    attempt_records: list[dict[str, Any]],
    final_violation_codes: list[str],
) -> dict[str, dict[str, Any]]:
    """Reconcile every recorded repair attempt against the final verdict.

    This is the single authoritative source for repair-outcome status: no
    attempt's own ``target_violation_resolved``/``same_violation_repeated``
    flags (recorded at attempt time, against that attempt's own post-repair
    codes) are trusted for the final claim. Instead, each targeted violation
    code is checked against ``final_violation_codes`` — the codes from the
    final authoritative planning verdict (acceptance or terminal abort) — so
    a violation that looked resolved after one attempt but was reintroduced
    by a later, differently-targeted attempt is never reported as resolved.

    Returns one entry per distinct ``targeted_violation_code`` seen across
    ``attempt_records``, keyed by that code.
    """

    final_codes = set(final_violation_codes or [])
    by_code: dict[str, list[dict[str, Any]]] = {}
    for record in attempt_records or []:
        code = record.get("targeted_violation_code")
        if not code:
            continue
        by_code.setdefault(code, []).append(record)

    summary: dict[str, dict[str, Any]] = {}
    for code, records in by_code.items():
        attempts = len(records)
        recoveries = sum(
            1 for record in records if record.get("target_violation_resolved")
        )
        present_in_final = code in final_codes
        last_record = records[-1]
        if not present_in_final:
            status = "RESOLVED"
        elif last_record.get("same_violation_repeated"):
            status = "REPEATED_AND_EXHAUSTED"
        elif last_record.get("target_violation_resolved"):
            # Resolved at attempt time, but the code is present again in the
            # final authoritative verdict: a later attempt (targeting a
            # different violation) reintroduced it. Never claim success here.
            status = "OUTCOME_INCONSISTENT"
        else:
            status = "REPEATED_AND_EXHAUSTED"
        summary[code] = {
            "target_repair_attempts": attempts,
            "target_repair_recoveries": recoveries,
            "target_present_in_final_verdict": present_in_final,
            "target_final_status": status,
            "repair_outcome_consistent": status != "OUTCOME_INCONSISTENT",
        }
    return summary


def emit_final_repair_outcome_summary(
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    plan_verdict: Any,
) -> None:
    """Emit the authoritative per-task repair-outcome aggregate, if any repair ran.

    Must be called at a terminal planning exit (acceptance or abort) so the
    final codes are authoritative. No-op if no repair attempt was recorded.
    """

    attempt_records = list(getattr(retry_state, "repair_attempt_outcomes", []) or [])
    if not attempt_records:
        return
    final_codes = list(
        (getattr(plan_verdict, "details", None) or {}).get("semantic_violation_codes")
        or []
    )
    summary = compute_final_repair_outcome(attempt_records, final_codes)
    any_unresolved = any(
        entry["target_final_status"] != "RESOLVED" for entry in summary.values()
    )
    ctx.emit_live(
        "WARN" if any_unresolved else "INFO",
        "[OPENCLAW][PLANNING_REPAIR_OUTCOME_FINAL] repair outcome summary",
        metadata={
            "session_id": ctx.session_id,
            "task_id": ctx.task_id,
            "repair_attempt_count": len(attempt_records),
            "final_violation_codes": final_codes[:8],
            "target_outcomes": summary,
        },
    )


def _record_repair_target(
    retry_state: _PlanningRetryState,
    *,
    codes: list[str] | None = None,
    reason: "_SecondRepairReason | None" = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Record pending repair-outcome tracking for a first or second repair.

    Pass ``codes`` (the full semantic_violation_codes list) for a first,
    non-targeted repair, or ``reason`` (a resolved ``_SecondRepairReason``)
    for a targeted second repair.
    """

    if reason is not None:
        _record_pending_repair_outcome(
            retry_state,
            attempt_number=retry_state.consecutive_failures + 1,
            original_violation_codes=[reason.semantic_violation_code],
            targeted_violation_code=reason.semantic_violation_code,
            validator_details=details,
        )
        return
    codes = codes or []
    _record_pending_repair_outcome(
        retry_state,
        attempt_number=retry_state.consecutive_failures + 1,
        original_violation_codes=codes,
        targeted_violation_code=(
            "nested_project_folder_command"
            if "nested_project_folder_command" in codes
            else None
        ),
        validator_details=details,
    )


def _emit_planning_diagnostics_contract_violation(
    ctx: OrchestrationRunContext,
    *,
    reason: str,
    contract_violations: list[str] | None = None,
    semantic_violation_codes: list[str] | None = None,
    contract_diagnostics: dict[str, Any] | None = None,
    output_text: str = "",
    strategy_info: str = "",
) -> None:
    diagnostics = dict(contract_diagnostics or {})
    violation_type = _normalize_contract_violation_type(
        contract_violations, reason or "planning_contract_violation"
    )
    metadata = {
        "session_id": ctx.session_id,
        "task_id": ctx.task_id,
        "task_execution_id": ctx.task_execution_id,
        "contract_violation_type": violation_type,
        "reason": reason,
        "strategy_info": strategy_info,
        "output_chars": len(output_text or ""),
        "truncated_output_detected": (
            "truncated" in str(output_text or "").lower()
            or "truncated_multistep_plan" in str(reason or "")
        ),
        "contract_violations": list(contract_violations or [])[:8],
        "semantic_violation_codes": list(semantic_violation_codes or [])[:8],
        "step_count": diagnostics.get("step_count"),
        "max_command_length": diagnostics.get("max_command_length"),
        "heredoc_command_count": diagnostics.get("heredoc_command_count"),
        "command_total_chars": diagnostics.get("command_total_chars"),
    }
    metadata.update(_brittle_command_diagnostic_details(diagnostics))
    metadata.update(_truncated_multistep_diagnostic_details(diagnostics))
    metadata.update(_shadow_warning_details(diagnostics))
    ctx.emit_live(
        "WARN",
        "[OPENCLAW][PLANNING_DIAGNOSTICS] contract violation detected",
        metadata=metadata,
    )


def _immediate_repair_issue_fragments(
    ctx: OrchestrationRunContext, blocking_repair_issues: dict[str, Any]
) -> list[str]:
    """Describe blocking immediate-repair issues for the first repair prompt."""

    issue_fragments: list[str] = []
    if blocking_repair_issues.get("non_runnable_steps"):
        issue_fragments.append(
            "non-runnable pseudo-commands in steps "
            f"{blocking_repair_issues['non_runnable_steps'][:5]}"
        )
    if blocking_repair_issues.get("background_process_steps"):
        issue_fragments.append(
            "background processes in steps "
            f"{blocking_repair_issues['background_process_steps'][:5]}"
        )
    if blocking_repair_issues.get("placeholder_only_steps"):
        issue_fragments.append(
            "placeholder-only implementation steps in steps "
            f"{blocking_repair_issues['placeholder_only_steps'][:5]}"
        )
    if blocking_repair_issues.get("weak_verification_steps"):
        issue_fragments.append(
            "weak verification commands in steps "
            f"{blocking_repair_issues['weak_verification_steps'][:5]}"
        )
    if blocking_repair_issues.get("stale_replace_ops_steps"):
        issue_fragments.append(
            "replace_in_file old text not found in workspace in steps "
            f"{blocking_repair_issues['stale_replace_ops_steps'][:5]}"
        )
        issue_fragments.extend(
            PlannerService.stale_replace_repair_hints(
                ctx.orchestration_state.plan,
                ctx.orchestration_state.project_dir,
            )
        )
    if blocking_repair_issues.get("empty_replace_old_text_steps"):
        issue_fragments.append(
            "replace_in_file without old text in steps "
            f"{blocking_repair_issues['empty_replace_old_text_steps'][:5]}"
        )
    if blocking_repair_issues.get("test_assertion_loss_ops_steps"):
        issue_fragments.append(
            "test file rewrite would remove existing assertions in steps "
            f"{blocking_repair_issues['test_assertion_loss_ops_steps'][:5]}; "
            "preserve existing tests and assertion intent"
        )
    if blocking_repair_issues.get("test_deletion_ops_steps"):
        issue_fragments.append(
            "test file deletion in steps "
            f"{blocking_repair_issues['test_deletion_ops_steps'][:5]}; "
            "do not delete existing tests during fallback repair"
        )
    return issue_fragments


def _semantic_codes_for_immediate_repair_issues(
    issues: dict[str, list[int]] | None,
) -> list[str]:
    codes: list[str] = []
    issue_map = {
        "non_runnable_steps": "non_runnable_command",
        "nested_workspace_steps": "nested_project_folder_command",
        "nested_project_root_steps": "nested_project_folder_command",
        "weak_verification_steps": "weak_verification",
        "missing_verification_steps": "missing_verification_command",
        "stale_replace_ops_steps": "stale_replace_in_file_old_text",
        "empty_replace_old_text_steps": "empty_replace_old_text",
        "test_assertion_loss_ops_steps": "test_assertion_preservation_failed",
        "test_deletion_ops_steps": "test_preservation_violation",
    }
    for issue_key, code in issue_map.items():
        if (issues or {}).get(issue_key) and code not in codes:
            codes.append(code)
    return codes


def _model_lane_limitation_for_invalid_planning_commands(
    issues: dict[str, list[int]] | None,
) -> dict[str, object] | None:
    if not (issues or {}).get("stale_replace_ops_steps"):
        return None
    return {
        "model_lane_limitation": "repeated_stale_exact_patch_after_capsule",
        "failure_cause_bucket": "model_lane_repeated_stale_exact_patch",
        "runtime_rewrite_added": False,
        "recommended_action": (
            "Treat as planner/model-lane limitation. Use better planning context "
            "or scoped prompt guidance; do not add another runtime normalizer."
        ),
    }


def _bounded_stale_replace_text(value: Any) -> dict[str, Any]:
    """Return a bounded, hashable representation of submitted operation text."""

    if not isinstance(value, str):
        return {
            "text": None,
            "length": None,
            "sha256": None,
            "truncated": False,
        }
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    if len(value) <= STALE_REPLACE_TEXT_MAX_CHARS:
        bounded = value
        truncated = False
    else:
        keep = max(
            0,
            STALE_REPLACE_TEXT_MAX_CHARS - len(_STALE_REPLACE_TRUNCATION_MARKER),
        )
        prefix_length = keep // 2
        suffix_length = keep - prefix_length
        bounded = (
            value[:prefix_length]
            + _STALE_REPLACE_TRUNCATION_MARKER
            + value[-suffix_length:]
        )
        truncated = True
    return {
        "text": bounded,
        "length": len(value),
        "sha256": digest,
        "truncated": truncated,
    }


def _extract_stale_replace_evidence_from_plan(
    plan: list | None,
    stale_step_numbers: list[int] | None = None,
    *,
    source_operation_findings: list[dict[str, Any]] | None = None,
    source_materialization: Any = None,
) -> list[dict[str, Any]]:
    """Retain bounded operation facts at the stale-old failure boundary."""

    if not plan:
        return []
    stale_steps = {str(value) for value in stale_step_numbers or []}
    findings_by_operation: dict[tuple[int, int], dict[str, Any]] = {}
    for finding in source_operation_findings or []:
        if not isinstance(finding, dict):
            continue
        if not str(finding.get("failure_code") or "").startswith("stale_old_text"):
            continue
        try:
            key = (int(finding["step_number"]), int(finding["operation_index"]))
        except (KeyError, TypeError, ValueError):
            continue
        findings_by_operation[key] = finding

    evidence: list[dict[str, Any]] = []
    for step_index, step in enumerate(plan, start=1):
        if not isinstance(step, dict):
            continue
        declared_step_number = str(step.get("step_number") or step_index)
        step_is_stale = declared_step_number in stale_steps
        for operation_index, operation in enumerate(step.get("ops") or [], start=1):
            if not isinstance(operation, dict):
                continue
            finding = findings_by_operation.get((step_index, operation_index))
            if finding is None and findings_by_operation:
                continue
            if finding is None and not step_is_stale:
                continue
            if str(operation.get("op") or "").strip() != "replace_in_file":
                continue

            old_text = operation.get("old")
            if old_text is None and "old_text" in operation:
                old_text = operation.get("old_text")
            new_text = operation.get("new")
            if new_text is None and "new_text" in operation:
                new_text = operation.get("new_text")
            path = strip_current_directory_prefix(
                str(operation.get("path") or "").strip().replace("\\", "/")
            )
            record = materialized_source_file(source_materialization, path)
            old_fields = _bounded_stale_replace_text(old_text)
            new_fields = _bounded_stale_replace_text(new_text)
            evidence.append(
                {
                    "operation_index": operation_index,
                    "step_number": step.get("step_number") or step_index,
                    "normalized_relative_path": path or None,
                    "submitted_old": old_fields["text"],
                    "submitted_new": new_fields["text"],
                    "submitted_old_length": old_fields["length"],
                    "submitted_new_length": new_fields["length"],
                    "submitted_old_sha256": old_fields["sha256"],
                    "submitted_new_sha256": new_fields["sha256"],
                    "submitted_old_truncated": old_fields["truncated"],
                    "submitted_new_truncated": new_fields["truncated"],
                    "source_version_identity": (
                        (finding or {}).get("source_version_identity")
                        or getattr(record, "version_identity", None)
                    ),
                    "source_status": getattr(record, "status", None),
                    "semantic_target_id_present": bool(
                        str(operation.get("target_id") or "").strip()
                    ),
                    "semantic_selector_present": bool(
                        str(operation.get("selector") or "").strip()
                    ),
                    "stale_old_failure_code": "stale_replace_in_file_old_text",
                }
            )
    return evidence


def _planning_invalid_commands_after_repair_details(
    *,
    plan: list | None,
    blocking_repair_issues: dict[str, list[int]],
    blocking_plan_verdict: Any,
    retry_state: Any,
    model_lane_limitation: dict[str, Any],
    source_materialization: Any,
) -> dict[str, Any]:
    details = {
        "reason": "planning_invalid_commands_after_repair",
        "blocking_repair_issues": blocking_repair_issues,
        "planning_root_cause": _terminal_planning_root_cause(retry_state),
        "stale_old_text": _extract_stale_old_text_from_plan(
            plan, blocking_repair_issues.get("stale_replace_ops_steps")
        ),
    }
    evidence = _extract_stale_replace_evidence_from_plan(
        plan,
        blocking_repair_issues.get("stale_replace_ops_steps"),
        source_operation_findings=(blocking_plan_verdict.details or {}).get(
            "source_operation_findings"
        ),
        source_materialization=source_materialization,
    )
    if evidence:
        details["stale_replace_evidence"] = evidence
    details.update(model_lane_limitation)
    return details


def _extract_stale_old_text_from_plan(
    plan: list | None,
    stale_step_numbers: list[int] | None,
) -> list[str]:
    """Return the `old` text values from stale replace_in_file ops in the plan.

    Used only to surface operator evidence in the rerun payload.
    Must not be injected into model prompts.
    """
    return [
        item["submitted_old"]
        for item in _extract_stale_replace_evidence_from_plan(plan, stale_step_numbers)
        if item["submitted_old"] is not None
        and not item["semantic_target_id_present"]
        and not item["semantic_selector_present"]
    ]


def _is_repairable_malformed_shell_quoting_violation(exc: Exception) -> bool:
    message = str(exc).lower()
    return "malformed shell quoting" in message


class _PlanningRetryState:
    """Track retry/repair attempts to implement circuit breaking.

    persisted_failures: count of prior TaskExecutions for this task/session
    that failed in Planning, loaded from DB at planning start.  Survives worker
    restarts so the circuit breaker cannot be reset to zero by a crash.
    """

    def __init__(self, persisted_failures: int = 0):
        self.consecutive_failures = 0
        self.persisted_failures = persisted_failures
        self.minimal_prompt_used = False
        self.repair_prompt_used = False
        # P47-CORE-14: one bounded Plan-target selection per Planning
        # invocation; never renewed by repair or automatic recovery.
        self.plan_target_selection_used = False
        self.hg_repair_prompt_used = False
        self.post_repair_blocking_second_repair_used = False
        self.post_repair_stale_replace_second_repair_used = False
        self.post_repair_validation_second_repair_used = False
        self.post_repair_malformed_shell_second_repair_used = False
        self.post_repair_python_source_syntax_second_repair_used = False
        self.post_repair_framework_second_repair_used = False
        self.post_repair_task1_bootstrap_second_repair_used = False
        self.post_repair_nested_workspace_second_repair_used = False
        self.pending_repair_outcome_attempt_number = 0
        self.pending_repair_outcome_targeted_violation_code: str | None = None
        self.pending_repair_outcome_original_violation_codes: list[str] = []
        self.pending_repair_outcome_identity: dict[str, Any] = {}
        self.repair_attempt_outcomes: list[dict[str, Any]] = []
        self.task1_bootstrap_rejection_contract: dict[str, Any] | None = None
        self.source_materialization_required_after_repair = False
        self.vma_repair_triggered = False
        self.last_repair_reason = ""
        self.last_multistep_plan_step_count = 0
        self.planning_root_cause = "unknown"
        self.repair_root_cause_sequence: list[str] = []
        self.repair_stage_sequence: list[str] = []
        self.repair_progress_observed = False

    @property
    def circuit_open(self) -> bool:
        return (
            self.consecutive_failures + self.persisted_failures >= MAX_PLANNING_RETRIES
        )

    @property
    def next_failure_opens_circuit(self) -> bool:
        return (
            self.consecutive_failures + 1 + self.persisted_failures
            >= MAX_PLANNING_RETRIES
        )


def _refuse_discarded_planning_requests(
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    send: Callable[..., Any],
) -> Callable[..., Any]:
    """Do not send an in-run request whose response the breaker would discard.

    Every in-run caller counts the failure that caused its request before the
    next response is read.  When that count opens the breaker the request is
    not sent; the caller counts as before and the loop ends at the breaker.
    """

    def request(**kwargs: Any) -> Any:
        if not retry_state.next_failure_opens_circuit:
            return send(**kwargs)
        ctx.logger.warning(
            "[ORCHESTRATION] Planning request not sent: this failure opens the "
            "circuit breaker (persisted=%d in_run=%d)",
            retry_state.persisted_failures,
            retry_state.consecutive_failures + 1,
        )
        return {"output": kwargs.get("malformed_output") or kwargs["reason"]}

    return request


@dataclass(frozen=True)
class _SecondRepairReason:
    issue_key: str
    issue_label: str
    retry_reason: str
    event_reason: str
    semantic_violation_code: str
    step_numbers: list[int]
    rejection_text: str
    cap_used: bool
    cap_attribute: str


@dataclass(frozen=True)
class _SecondRepairPolicy:
    issue_key: str
    issue_label: str
    retry_reason: str
    event_reason: str
    semantic_violation_code: str
    cap_attribute: str
    rejection_template: str


_SECOND_REPAIR_BLOCKING_POLICIES: dict[str, _SecondRepairPolicy] = {
    "weak_verification_steps": _SecondRepairPolicy(
        issue_key="weak_verification_steps",
        issue_label="weak verification",
        retry_reason="post_repair_weak_verification_steps",
        event_reason="post_repair_weak_verification_second_pass",
        semantic_violation_code="weak_verification",
        cap_attribute="post_repair_blocking_second_repair_used",
        rejection_template=(
            "weak_verification_steps: steps {steps} still use weak verification "
            "after repair; replace each with pytest, python -m, or npm run build "
            "that proves behavior for the files changed in that step"
        ),
    ),
    "background_process_steps": _SecondRepairPolicy(
        issue_key="background_process_steps",
        issue_label="background process commands",
        retry_reason="post_repair_background_process_steps",
        event_reason="post_repair_background_process_second_pass",
        semantic_violation_code="background_process_command",
        cap_attribute="post_repair_blocking_second_repair_used",
        rejection_template=(
            "background_process_steps: steps {steps} still start background or "
            "long-running processes after repair; replace each with bounded "
            "foreground commands that terminate"
        ),
    ),
    "stale_replace_ops_steps": _SecondRepairPolicy(
        issue_key="stale_replace_ops_steps",
        issue_label="stale replace_in_file operations",
        retry_reason="post_repair_stale_replace_fallback",
        event_reason="post_repair_stale_replace_fallback_pass",
        semantic_violation_code="patch_strategy_fallback_required",
        cap_attribute="post_repair_stale_replace_second_repair_used",
        rejection_template=(
            "stale_replace_ops_steps: steps {steps} still use replace_in_file "
            "with old text absent from the current workspace. Do not reuse that "
            "stale text. For a localized edit, prefer a listed semantic "
            "target_id; otherwise use exact current same-path old text only when "
            "it occurs uniquely in the complete source. A partial excerpt cannot "
            "ground a whole-file rewrite. Use ops.write_file only when the task "
            "requires a full rewrite and complete current source and replacement "
            "are grounded; preserve imports, helpers, definitions, and behavior "
            "unless authorized to change them, and state whole-file intent. "
            "write_file.content must be a JSON string; "
            "escape newline characters as \\n; do not use raw triple-quoted Python "
            "blocks; do not place bare multiline code outside JSON string quotes; "
            "the output must remain a valid JSON array"
        ),
    ),
    "empty_replace_old_text_steps": _SecondRepairPolicy(
        issue_key="empty_replace_old_text_steps",
        issue_label="replace_in_file operations with missing old text",
        retry_reason="post_repair_empty_replace_fallback",
        event_reason="post_repair_empty_replace_fallback_pass",
        semantic_violation_code="patch_strategy_fallback_required",
        cap_attribute="post_repair_stale_replace_second_repair_used",
        rejection_template=(
            "empty_replace_old_text_steps: steps {steps} use replace_in_file "
            "without specifying old text to search for. For a localized edit, "
            "prefer a listed semantic target_id; otherwise use exact current "
            "same-path old text only when it occurs uniquely in the complete "
            "source. A partial excerpt cannot ground a whole-file rewrite. Use "
            "ops.write_file only for a task-required full rewrite with complete "
            "grounded source and replacement; preserve imports, helpers, "
            "definitions, and behavior unless authorized to change them, and "
            "state whole-file intent. write_file.content must be a "
            "JSON string; escape newline characters as \\n; do not use raw "
            "triple-quoted Python blocks; do not place bare multiline code outside "
            "JSON string quotes; the output must remain a valid JSON array"
        ),
    ),
    "test_assertion_loss_ops_steps": _SecondRepairPolicy(
        issue_key="test_assertion_loss_ops_steps",
        issue_label="test assertion loss",
        retry_reason="post_repair_test_assertion_preservation",
        event_reason="post_repair_test_assertion_preservation_pass",
        semantic_violation_code="test_assertion_preservation_failed",
        cap_attribute="post_repair_blocking_second_repair_used",
        rejection_template=(
            "test_assertion_loss_ops_steps: steps {steps} rewrite an existing "
            "Python test file with fewer assertions. Preserve existing tests and "
            "assertion intent; do not replace behavioral checks with pass, stubs, "
            "tautologies, or weaker smoke checks"
        ),
    ),
    "test_deletion_ops_steps": _SecondRepairPolicy(
        issue_key="test_deletion_ops_steps",
        issue_label="test deletion",
        retry_reason="post_repair_test_deletion_preservation",
        event_reason="post_repair_test_deletion_preservation_pass",
        semantic_violation_code="test_preservation_violation",
        cap_attribute="post_repair_blocking_second_repair_used",
        rejection_template=(
            "test_deletion_ops_steps: steps {steps} delete existing Python test "
            "files. Do not delete tests during fallback repair; preserve the file "
            "and update only the minimal assertions/imports needed for the task"
        ),
    ),
}

_SECOND_REPAIR_VALIDATOR_POLICIES: dict[str, _SecondRepairPolicy] = {
    "missing_verification_steps": _SecondRepairPolicy(
        issue_key="missing_verification_steps",
        issue_label="missing verification",
        retry_reason="post_repair_missing_verification_steps",
        event_reason="post_repair_missing_verification_second_pass",
        semantic_violation_code="missing_verification_command",
        cap_attribute="post_repair_validation_second_repair_used",
        rejection_template=(
            "validator_issue: code=missing_verification_command; "
            "field=verification; steps={steps}; require=nonempty project "
            "verification; output=full_plan; missing_verification_steps: steps "
            "{steps} are still missing verification after repair; add pytest, "
            "python -m, npm run build, or an equivalent project test command "
            "that proves behavior for each implementation-heavy step"
        ),
    ),
    "missing_commands_steps": _SecondRepairPolicy(
        issue_key="missing_commands_steps",
        issue_label="missing runnable commands",
        retry_reason="post_repair_missing_commands_steps",
        event_reason="post_repair_missing_commands_second_pass",
        semantic_violation_code="missing_runnable_command",
        cap_attribute="post_repair_validation_second_repair_used",
        rejection_template=(
            "missing_commands_steps: steps {steps} still have no runnable command "
            "or file op after repair; add a bounded command such as python -c, "
            "python -m, node -e, npm run, pytest, or an ops write_file/replace_in_file "
            "operation"
        ),
    ),
    "brittle_commands": _SecondRepairPolicy(
        issue_key="brittle_commands",
        issue_label="brittle heredoc or oversized commands",
        retry_reason="post_repair_brittle_commands",
        event_reason="post_repair_brittle_commands_second_pass",
        semantic_violation_code="brittle_heredoc_command",
        cap_attribute="post_repair_validation_second_repair_used",
        rejection_template=(
            "brittle_commands: steps {steps} still contain heredoc or oversized "
            "commands after repair; replace ALL file content writes with structured "
            'ops: [{{"op":"write_file","path":"...","content":"..."}}] — '
            "no cat heredoc, no printf multiline, no python -c with nested quotes"
        ),
    ),
    "task1_bootstrap_contract": _SecondRepairPolicy(
        issue_key="task1_bootstrap_contract",
        issue_label="Task-1 bootstrap contract",
        retry_reason="post_repair_task1_bootstrap_contract",
        event_reason="post_repair_task1_bootstrap_contract_second_pass",
        semantic_violation_code="task1_bootstrap_contract",
        cap_attribute="post_repair_task1_bootstrap_second_repair_used",
        rejection_template=(
            "task1_bootstrap_contract: repaired Task 1 still violates the "
            "bootstrap contract. Preserve or restore every required source file, "
            "test file, package marker, and verification command. Python "
            "src-layout tests must import the package namespace, not `src.*`"
        ),
    ),
    "nested_workspace_violation": _SecondRepairPolicy(
        issue_key="nested_workspace_violation",
        issue_label="nested workspace recreation",
        retry_reason="post_repair_nested_workspace_violation",
        event_reason="post_repair_nested_workspace_second_pass",
        semantic_violation_code="nested_project_folder_command",
        cap_attribute="post_repair_nested_workspace_second_repair_used",
        rejection_template=(
            "nested_workspace_violation: steps {steps} still recreate or enter "
            "the current task workspace after repair. Remove any `mkdir "
            "<workspace-name>` / `cd <workspace-name>` step and strip the "
            "`<workspace-name>/` prefix from every path and command so they "
            "are relative to the workspace root"
        ),
    ),
}

_SECOND_REPAIR_WORKSPACE_POLICIES: dict[str, _SecondRepairPolicy] = {
    "malformed_shell_quoting": _SecondRepairPolicy(
        issue_key="malformed_shell_quoting",
        issue_label="malformed shell quoting",
        retry_reason="post_repair_malformed_shell_quoting",
        event_reason="post_repair_malformed_shell_quoting_second_pass",
        semantic_violation_code="malformed_shell_quoting",
        cap_attribute="post_repair_malformed_shell_second_repair_used",
        rejection_template=(
            "Malformed shell quoting: emit one valid shell command string; "
            "avoid unmatched quotes, mixed quote escaping, and python -c "
            "snippets with nested quotes"
        ),
    ),
}


def _second_repair_reason_from_policy(
    retry_state: _PlanningRetryState,
    policy: _SecondRepairPolicy,
    step_numbers: list[int],
) -> _SecondRepairReason:
    issue_steps = step_numbers[:5]
    return _SecondRepairReason(
        issue_key=policy.issue_key,
        issue_label=policy.issue_label,
        retry_reason=policy.retry_reason,
        event_reason=policy.event_reason,
        semantic_violation_code=policy.semantic_violation_code,
        step_numbers=issue_steps,
        rejection_text=policy.rejection_template.format(steps=issue_steps),
        cap_used=bool(getattr(retry_state, policy.cap_attribute)),
        cap_attribute=policy.cap_attribute,
    )


# Replace-fallback keys and which co-occurring blocking issues prevent it.
# stale + empty can trigger patch_strategy_fallback_required even alongside
# compatible co-issues (weak verification, background process). They are blocked
# only when incompatible structural issues coexist that require different repair.
_REPLACE_FALLBACK_KEYS: frozenset[str] = frozenset(
    {"stale_replace_ops_steps", "empty_replace_old_text_steps"}
)
_REPLACE_FALLBACK_INCOMPATIBLE_KEYS: frozenset[str] = frozenset(
    {
        "non_runnable_steps",
        "placeholder_only_steps",
        "test_assertion_loss_ops_steps",
        "test_deletion_ops_steps",
    }
)

BLOCKING_IMMEDIATE_REPAIR_ISSUE_KEYS: tuple[str, ...] = (
    "non_runnable_steps",
    "background_process_steps",
    "placeholder_only_steps",
    "weak_verification_steps",
    "stale_replace_ops_steps",
    "empty_replace_old_text_steps",
    "test_assertion_loss_ops_steps",
    "test_deletion_ops_steps",
)


def _get_targeted_second_repair_reason(
    *,
    retry_state: _PlanningRetryState,
    blocking_repair_issues: dict[str, list[int]] | None = None,
    plan_verdict: Any | None = None,
    malformed_shell_quoting_violation: bool = False,
    project_dir: Path | None = None,
) -> _SecondRepairReason | None:
    if not retry_state.repair_prompt_used:
        return None

    if malformed_shell_quoting_violation:
        policy = _SECOND_REPAIR_WORKSPACE_POLICIES["malformed_shell_quoting"]
        return _second_repair_reason_from_policy(retry_state, policy, [])

    framework_mismatch_reason = _post_repair_argparse_framework_mismatch_reason(
        retry_state, plan_verdict, project_dir
    )
    if framework_mismatch_reason:
        return framework_mismatch_reason

    issue_keys = set((blocking_repair_issues or {}).keys())
    if len(issue_keys) == 1:
        issue_key = next(iter(issue_keys))
        policy = _SECOND_REPAIR_BLOCKING_POLICIES.get(issue_key)
        if policy:
            return _second_repair_reason_from_policy(
                retry_state,
                policy,
                (blocking_repair_issues or {}).get(issue_key) or [],
            )

    # Allow replace fallback when co-occurring with compatible issues.
    # Fires only when no incompatible structural issue is present.
    replace_keys_present = issue_keys & _REPLACE_FALLBACK_KEYS
    if replace_keys_present and not (issue_keys & _REPLACE_FALLBACK_INCOMPATIBLE_KEYS):
        # stale_replace_ops_steps takes priority over empty_replace_old_text_steps
        # since it has more specific workspace context to include in the prompt.
        issue_key = (
            "stale_replace_ops_steps"
            if "stale_replace_ops_steps" in replace_keys_present
            else "empty_replace_old_text_steps"
        )
        policy = _SECOND_REPAIR_BLOCKING_POLICIES[issue_key]
        return _second_repair_reason_from_policy(
            retry_state,
            policy,
            (blocking_repair_issues or {}).get(issue_key) or [],
        )

    missing_verification_steps = (
        _post_repair_missing_verification_steps(plan_verdict) if plan_verdict else []
    )
    if missing_verification_steps:
        policy = _SECOND_REPAIR_VALIDATOR_POLICIES["missing_verification_steps"]
        return _second_repair_reason_from_policy(
            retry_state,
            policy,
            missing_verification_steps,
        )

    missing_command_steps = (
        _post_repair_missing_command_steps(plan_verdict) if plan_verdict else []
    )
    if missing_command_steps:
        policy = _SECOND_REPAIR_VALIDATOR_POLICIES["missing_commands_steps"]
        return _second_repair_reason_from_policy(
            retry_state,
            policy,
            missing_command_steps,
        )

    python_source_syntax_reason = _post_repair_python_source_syntax_reason(
        retry_state, plan_verdict
    )
    if python_source_syntax_reason:
        return python_source_syntax_reason

    brittle_steps = (
        _post_repair_brittle_command_steps(plan_verdict) if plan_verdict else None
    )
    if brittle_steps is not None:
        # None = blocked (other issues exist or no brittle subcodes).
        # [] = plan-level brittle subcode with no per-step map; still trigger repair.
        # [1, 2] = specific steps with brittle commands.
        policy = _SECOND_REPAIR_VALIDATOR_POLICIES["brittle_commands"]
        return _second_repair_reason_from_policy(
            retry_state,
            policy,
            brittle_steps,
        )

    task1_bootstrap_reason = _post_repair_task1_bootstrap_contract_reason(
        retry_state,
        plan_verdict,
    )
    if task1_bootstrap_reason:
        return task1_bootstrap_reason

    nested_workspace_reason = _post_repair_nested_workspace_reason(
        retry_state,
        plan_verdict,
    )
    if nested_workspace_reason:
        return nested_workspace_reason

    return None


def _post_repair_task1_bootstrap_contract_reason(
    retry_state: _PlanningRetryState,
    plan_verdict: Any | None,
) -> _SecondRepairReason | None:
    if not plan_verdict:
        return None
    details = getattr(plan_verdict, "details", None) or {}
    contract = details.get("task1_bootstrap_contract")
    if not isinstance(contract, dict) or contract.get("passed") is not False:
        return None

    policy = _SECOND_REPAIR_VALIDATOR_POLICIES["task1_bootstrap_contract"]
    return _second_repair_reason_from_policy(retry_state, policy, [])


def _task1_bootstrap_second_repair_rejection_reasons(
    *,
    retry_state: _PlanningRetryState,
    plan_verdict: Any,
    rejection_text: str,
) -> list[str]:
    details = dict(getattr(plan_verdict, "details", None) or {})
    details["task1_bootstrap_contract"] = (
        retry_state.task1_bootstrap_rejection_contract
        or details.get("task1_bootstrap_contract")
    )
    return _build_repair_rejection_reasons(
        [rejection_text, *list(getattr(plan_verdict, "reasons", []) or [])],
        details,
    )


def _post_repair_nested_workspace_reason(
    retry_state: _PlanningRetryState,
    plan_verdict: Any | None,
) -> _SecondRepairReason | None:
    """Targeted second repair for a nested-workspace violation that survives repair.

    Fires only when the nested-workspace category is the sole remaining
    blocker (Task-1 bootstrap already covers nested-workspace path drift for
    the first ordered task through its own contract) and only once per plan.
    """

    if not plan_verdict:
        return None
    details = getattr(plan_verdict, "details", None) or {}
    nested_workspace_steps = _normalized_step_numbers(
        details.get("nested_workspace_steps") or []
    )
    nested_project_root_steps = _normalized_step_numbers(
        details.get("nested_project_root_steps") or []
    )
    if not (nested_workspace_steps or nested_project_root_steps):
        return None
    if isinstance(details.get("task1_bootstrap_contract"), dict):
        return None

    blocking_detail_keys = (
        "non_runnable_steps",
        "background_process_steps",
        "placeholder_only_implementation",
        "test_assertion_loss_ops_steps",
        "test_deletion_ops_steps",
        "stale_replace_ops_steps",
        "empty_replace_old_text_steps",
        "brittle_command_subcodes",
        "malformed_shell_quoting_steps",
    )
    if any(details.get(key) for key in blocking_detail_keys):
        return None

    step_numbers = sorted(set(nested_workspace_steps + nested_project_root_steps))
    workspace_name = str(details.get("nested_workspace_name") or "").strip()
    workspace_prefix = str(details.get("nested_workspace_prefix") or "").strip()
    offending_fragments = details.get("nested_workspace_offending_fragments") or {}
    fragment_clauses = []
    for step_number in nested_workspace_steps:
        values = offending_fragments.get(step_number) or offending_fragments.get(
            str(step_number)
        )
        if values:
            fragment_clauses.append(
                f"step {step_number}: {', '.join(str(value) for value in values[:4])}"
            )
    repeated_fragments = (
        "; ".join(fragment_clauses) if fragment_clauses else "the quoted root alias"
    )
    identity_clause = ""
    if details.get("logical_project_name") and details.get("physical_runtime_basename"):
        identity_clause = (
            f' The logical project is "{details["logical_project_name"]}"; '
            f'physical runtime directory "{details["physical_runtime_basename"]}" '
            "is not a semantic project name."
        )

    if nested_workspace_steps and workspace_name:
        rejection_text = (
            "nested_workspace_violation: steps "
            f"{nested_workspace_steps} still recreate or enter workspace "
            f'"{workspace_name}" after repair. Remove any `mkdir {workspace_name}` '
            f"/ `cd {workspace_name}` step and strip the `{workspace_prefix}` "
            "prefix from every path and command so they are relative to the "
            f"workspace root. Offending text: {repeated_fragments}.{identity_clause}"
        )
    else:
        rejection_text = (
            "nested_project_root_violation: steps "
            f"{nested_project_root_steps} still materialize the deliverable "
            "under a new top-level scaffold folder after repair. Write files "
            "directly at the workspace root or under an existing in-place "
            "directory instead."
        )

    policy = _SECOND_REPAIR_VALIDATOR_POLICIES["nested_workspace_violation"]
    return _SecondRepairReason(
        issue_key=policy.issue_key,
        issue_label=policy.issue_label,
        retry_reason=policy.retry_reason,
        event_reason=policy.event_reason,
        semantic_violation_code=policy.semantic_violation_code,
        step_numbers=step_numbers[:5],
        rejection_text=rejection_text,
        cap_used=retry_state.post_repair_nested_workspace_second_repair_used,
        cap_attribute=policy.cap_attribute,
    )


def _post_repair_argparse_framework_mismatch_reason(
    retry_state: _PlanningRetryState,
    plan_verdict: Any | None,
    project_dir: Path | None,
) -> _SecondRepairReason | None:
    if not plan_verdict or project_dir is None:
        return None
    details = getattr(plan_verdict, "details", None) or {}
    paths = [
        strip_current_directory_prefix(path)
        for path in (details.get("undefined_python_decorator_materializations") or [])
        if str(path or "").strip()
    ]
    if not paths:
        return None

    root = Path(project_dir).resolve()
    for path in paths:
        if not path.endswith(".py"):
            continue
        source_path = (root / path).resolve()
        try:
            if not source_path.is_relative_to(root):
                continue
            source_text = source_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not _source_text_is_argparse_cli(source_text):
            continue
        excerpt = _framework_source_excerpt(source_text)
        required_symbols = _argparse_public_symbols_to_preserve(source_text)
        symbol_clause = (
            ", ".join(required_symbols)
            if required_symbols
            else "existing public CLI symbols"
        )
        rejection_text = (
            "framework_mismatch: repaired Python source introduced decorator-style "
            "CLI code into an argparse module. "
            f"Affected file: {path}. detected framework: argparse. "
            f"Required public symbols to preserve when present: {symbol_clause}. "
            f"Source excerpt showing current argparse flow: {excerpt} "
            "Return a valid JSON array only. Use canonical ops.write_file with "
            "complete valid Python source content or ops.replace_in_file with exact "
            "current text. Do not introduce @cli.command, @click.command, "
            "@click.option, @app.command, @router.*, click.echo, or typer.*. "
            "Modify build_parser() and main(argv=None) only, or use complete "
            "write_file preserving the existing public API. add a summary subparser "
            'and handle args.command == "summary" in main(argv=None). '
            "The resulting Python source must pass compile(content, path, 'exec'). "
            "Preserve concrete source materialization and preserve existing tests; "
            "do not fix implementation work by editing tests only."
        )
        return _SecondRepairReason(
            issue_key="framework_mismatch",
            issue_label="framework mismatch",
            retry_reason="post_repair_framework_mismatch",
            event_reason="post_repair_framework_mismatch_second_pass",
            semantic_violation_code="framework_mismatch",
            step_numbers=[],
            rejection_text=rejection_text,
            cap_used=retry_state.post_repair_framework_second_repair_used,
            cap_attribute="post_repair_framework_second_repair_used",
        )
    return None


def _source_text_is_argparse_cli(source_text: str) -> bool:
    lowered = source_text.lower()
    return (
        "import argparse" in lowered
        and "def build_parser" in source_text
        and "def main(" in source_text
        and ("add_subparsers" in source_text or "add_argument" in source_text)
    )


def _argparse_public_symbols_to_preserve(source_text: str) -> list[str]:
    candidates = [
        "build_parser",
        "build_store",
        "main",
        "TaskStore",
        "format_task_line",
        "format_summary",
    ]
    return [symbol for symbol in candidates if re.search(rf"\b{symbol}\b", source_text)]


def _framework_source_excerpt(source_text: str) -> str:
    lines = []
    for line in source_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(
            token in stripped
            for token in (
                "import argparse",
                "def build_parser",
                "add_subparsers",
                "add_argument",
                "def build_store",
                "TaskStore",
                "format_task_line",
                "format_summary",
                "def main(",
                "args.command",
            )
        ):
            lines.append(stripped)
        if len(lines) >= 14:
            break
    return " ".join(lines)[:900]


def _line_numbered_source_excerpt(
    source_text: str,
    *,
    error_line: Any,
    max_chars: int = 2400,
    context_lines: int = 8,
) -> str:
    if not source_text:
        return ""
    lines = source_text.splitlines()
    if not lines:
        return ""
    try:
        line_number = int(error_line)
    except (TypeError, ValueError):
        line_number = 1
    line_number = max(1, min(line_number, len(lines)))

    candidate = "\n".join(
        f"{index:>4}: {line}" for index, line in enumerate(lines, start=1)
    )
    if len(candidate) <= max_chars:
        return candidate

    start = max(1, line_number - context_lines)
    end = min(len(lines), line_number + context_lines)
    while start < end:
        window = "\n".join(
            f"{index:>4}: {lines[index - 1]}" for index in range(start, end + 1)
        )
        if len(window) <= max_chars:
            prefix = "... preceding lines omitted ...\n" if start > 1 else ""
            suffix = "\n... following lines omitted ..." if end < len(lines) else ""
            return f"{prefix}{window}{suffix}"
        if end - line_number >= line_number - start and end > line_number:
            end -= 1
        elif start < line_number:
            start += 1
        else:
            break
    return "\n".join(
        f"{index:>4}: {lines[index - 1]}"
        for index in range(line_number, line_number + 1)
    )[:max_chars]


def _post_repair_python_source_syntax_reason(
    retry_state: _PlanningRetryState,
    plan_verdict: Any | None,
) -> _SecondRepairReason | None:
    if not plan_verdict:
        return None
    details = getattr(plan_verdict, "details", None) or {}
    issues = [
        issue
        for issue in (details.get("python_source_syntax_invalid") or [])
        if isinstance(issue, dict) and str(issue.get("path") or "").strip()
    ]
    if not issues:
        return None

    first_issue = issues[0]
    path = str(first_issue.get("path") or "").strip()
    line = first_issue.get("line")
    offset = first_issue.get("offset")
    message = str(first_issue.get("message") or "invalid Python syntax").strip()
    raw_candidate = str(first_issue.get("candidate_content") or "")
    # Bounded so the error-centred window fits the repair prompt's per-reason
    # cap for excerpt-bearing reasons (1200 chars, after this header).
    line_numbered_excerpt = _line_numbered_source_excerpt(
        raw_candidate,
        error_line=line,
        max_chars=800,
    )
    compact_excerpt = " ".join(
        str(first_issue.get("candidate_content_excerpt") or "").split()
    )[:500]
    location = ""
    if line is not None:
        location = f" line {line}"
        if offset is not None:
            location += f", offset {offset}"
    if line_numbered_excerpt:
        excerpt_clause = (
            " Candidate source excerpt with real newlines preserved:\n"
            f"{line_numbered_excerpt}\n"
            "End candidate source excerpt."
        )
        if first_issue.get("candidate_content_truncated"):
            excerpt_clause += " Candidate content was truncated before prompting."
    else:
        excerpt_clause = (
            f" Candidate content excerpt: {compact_excerpt}" if compact_excerpt else ""
        )
    rejection_text = (
        "python_source_syntax_invalid: repaired Python source is still invalid. "
        f"Affected file: {path}{location}. Syntax error: {message}."
        f"{excerpt_clause} Return a valid JSON array only. Use canonical "
        "`ops.write_file` with complete valid Python source content or "
        "`ops.replace_in_file` with exact current text. write_file.content must "
        "be a JSON string that decodes to real newline characters; do not emit "
        "broken triple-quoted source or literal source-level \\n artifacts. "
        "The resulting Python source must pass compile(content, path, 'exec'). "
        "Preserve concrete source materialization and preserve existing tests; "
        "do not fix implementation work by editing tests only."
    )

    return _SecondRepairReason(
        issue_key="python_source_syntax_invalid",
        issue_label="Python source syntax",
        retry_reason="post_repair_python_source_syntax_invalid",
        event_reason="post_repair_python_source_syntax_second_pass",
        semantic_violation_code="python_source_syntax_invalid",
        step_numbers=[],
        rejection_text=rejection_text,
        cap_used=retry_state.post_repair_python_source_syntax_second_repair_used,
        cap_attribute="post_repair_python_source_syntax_second_repair_used",
    )


def _classify_planning_timeout_failure(
    exc: Exception,
    retry_state: _PlanningRetryState | None,
) -> str:
    message = str(exc).lower()
    if PlannerService.is_openclaw_lock_contention(message):
        return "planning_openclaw_lock_contention"
    if "context" in message or "context overflow" in message:
        return "planning_context_overflow"
    if (
        retry_state
        and "repair" in message
        and (retry_state.repair_prompt_used or bool(retry_state.last_repair_reason))
    ):
        if isinstance(exc, PlanningRepairNoOutputTimeout) or "no output" in message:
            return "planning_repair_no_output_timeout"
        if any(
            marker in (retry_state.last_repair_reason or "")
            for marker in (
                "json_parse_failed",
                "unexpected_plan_shape",
                "truncated_multistep_plan",
                "plan_contains_immediate_repair_issues",
            )
        ):
            return "malformed_planning_output_repair_timeout"
        return "planning_repair_timeout"
    return "planning_timeout"


def classify_planning_failure_taxonomy(
    *,
    failure_type: str,
    retry_state: _PlanningRetryState | None = None,
    parse_success: bool | None = None,
    repair_attempted: bool = False,
    repair_prompt_used: bool = False,
) -> str:
    normalized = str(failure_type or "").strip().lower()
    if normalized in {"planning_json_error", "planning_parse_error"}:
        if repair_attempted and repair_prompt_used and parse_success is False:
            return "PLAN_REPAIR_INVALID_JSON"
        if repair_attempted and repair_prompt_used and parse_success is True:
            return "PLAN_REPAIR_UNFAITHFUL"
        if repair_attempted:
            return "PLAN_VALIDATOR_REJECTED"
        return "PLAN_FORMAT_INVALID"
    if normalized in {"debug_parse_error"}:
        return "PLAN_DEBUG_REPAIR_FAILED"
    if retry_state and getattr(retry_state, "repair_prompt_used", False):
        return "PLAN_REPAIR_TIMEOUT"
    return "PLAN_VALIDATOR_REJECTED"


def _planning_dispatch_owns_generation(ctx: OrchestrationRunContext) -> bool:
    """Whether this dispatch may still write the shared Task/SessionTask rows.

    ER8: operator pause/resume can admit a successor while the old worker is
    still in Planning.  The ER4 conditional ``UPDATE`` on the claimed
    generation is left uncommitted until the finalizer commit, so a successor
    rotation cannot commit in between.  The attempt's own TaskExecution is
    always finalized.
    """

    claimed_instance_id = getattr(ctx, "claimed_session_instance_id", None)
    if claimed_instance_id is None:
        return True
    try:
        assert_expected_lifecycle_identity(
            ctx.db,
            ctx.session,
            expected_instance_id=claimed_instance_id,
        )
        return True
    except LifecycleTransitionError as fence_error:
        ctx.logger.warning(
            "[ER8] Stale Planning finalizer left successor Task/SessionTask "
            "unchanged session_id=%s task_id=%s task_execution_id=%s: %s",
            ctx.session_id,
            ctx.task_id,
            ctx.task_execution_id,
            fence_error.reason,
        )
        return False


def _finalize_planning_terminal_failure(
    *,
    ctx: OrchestrationRunContext,
    failure_type: str,
    failure_reason: str,
    generate_failure_summary: bool = False,
    planning_root_cause: str | None = None,
) -> bool:
    root_cause = _normalize_planning_root_cause(planning_root_cause)
    completed_at = datetime.now(UTC)
    task_execution = None
    if ctx.task_execution_id:
        task_execution = (
            ctx.db.query(TaskExecution)
            .filter(TaskExecution.id == ctx.task_execution_id)
            .first()
        )
    owns_shared_rows = _planning_dispatch_owns_generation(ctx)
    mark_task_attempt_failed(
        task=ctx.task if owns_shared_rows else None,
        session_task_link=ctx.session_task_link if owns_shared_rows else None,
        task_execution=task_execution,
        error_message=failure_reason,
        completed_at=completed_at,
    )
    # Planning owns the exhausted-attempt evidence, not the Execution Session
    # outcome.  The worker raises the terminal Planning result through the
    # outer FailureCoordinator, which alone decides recovery, intentional
    # operator pause, or logical failure.  Committing ``paused`` here used to
    # make that later canonical recovery transition illegal (CA1/ER2).
    ctx.db.commit()
    if generate_failure_summary:
        try:
            from app.services.session.replan_service import (
                get_or_generate_failure_summary,
            )

            get_or_generate_failure_summary(ctx.db, ctx.session_id)
        except Exception as summary_exc:
            ctx.logger.debug(
                "[ORCHESTRATION] Failed to create/update failure summary for session=%s: %s",
                ctx.session_id,
                summary_exc,
            )

    knowledge_recorded = False
    try:
        from app.services.orchestration.phases.failure_flow import (
            record_failure_knowledge_for_stopped_session,
        )

        knowledge_recorded = bool(
            record_failure_knowledge_for_stopped_session(
                db=ctx.db,
                session_id=ctx.session_id,
                task_id=ctx.task_id,
                failure_reason=failure_type,
                logger=ctx.logger,
            )
        )
    except Exception as knowledge_exc:
        ctx.logger.warning(
            "[ORCHESTRATION] session_id=%s task_id=%s failure_type=%s "
            "planning_root_cause=%s handle_task_failure_called=False "
            "knowledge_recorded=False error=%s",
            ctx.session_id,
            ctx.task_id,
            failure_type,
            root_cause,
            knowledge_exc,
        )
        return False

    ctx.logger.warning(
        "[ORCHESTRATION] session_id=%s task_id=%s failure_type=%s "
        "planning_root_cause=%s handle_task_failure_called=False "
        "knowledge_recorded=%s",
        ctx.session_id,
        ctx.task_id,
        failure_type,
        root_cause,
        knowledge_recorded,
    )
    return knowledge_recorded


def _finalize_planning_timeout_failure(
    *,
    ctx: OrchestrationRunContext,
    failure_type: str,
    failure_reason: str,
    planning_root_cause: str | None = None,
) -> bool:
    return _finalize_planning_terminal_failure(
        ctx=ctx,
        failure_type=failure_type,
        failure_reason=failure_reason,
        generate_failure_summary=True,
        planning_root_cause=planning_root_cause,
    )


def _last_plan_output_snippet(planning_result: dict, max_chars: int = 400) -> str:
    output = planning_result.get("output", "")
    if isinstance(output, dict):
        text = str(output.get("text", "") or output.get("content", "") or "")
    else:
        text = str(output or "")
    text = text.strip()
    if len(text) > max_chars:
        text = text[:max_chars] + "…"
    return text


def _terminalize_open_planning_circuit(
    *,
    ctx: OrchestrationRunContext,
    retry_state: _PlanningRetryState,
    planning_result: dict[str, Any],
) -> dict[str, Any]:
    """Refuse or end Planning at the open breaker (admission and in-run)."""

    has_persisted = retry_state.persisted_failures > 0
    cb_reason = (
        "planning_circuit_breaker_opened_persisted_attempts"
        if has_persisted
        else "planning_circuit_breaker_opened"
    )
    total_failures = retry_state.consecutive_failures + retry_state.persisted_failures
    root_cause = _terminal_planning_root_cause(retry_state)
    ctx.orchestration_state.status = OrchestrationStatus.ABORTED
    ctx.orchestration_state.abort_reason = (
        f"Planning failed {total_failures} time(s) "
        f"({retry_state.persisted_failures} prior + "
        f"{retry_state.consecutive_failures} this run); "
        "circuit breaker opened to prevent infinite retry loop"
    )
    emit_phase_event(
        ctx.orchestration_state,
        ctx.emit_live,
        level="ERROR",
        phase="planning",
        message=(
            f"[ORCHESTRATION] Planning circuit breaker opened after "
            f"{total_failures} failure(s) "
            f"({retry_state.persisted_failures} persisted + "
            f"{retry_state.consecutive_failures} in-session)"
        ),
        details={
            "reason": cb_reason,
            "persisted_failures": retry_state.persisted_failures,
            "consecutive_failures": retry_state.consecutive_failures,
            "total_failures": total_failures,
            "terminal_state": cb_reason,
            "planning_root_cause": root_cause,
        },
    )
    last_snippet = _last_plan_output_snippet(planning_result)
    last_repair = retry_state.last_repair_reason or "none"
    cb_failure_reason = (
        f"Planning failed {total_failures} time(s) "
        f"({retry_state.persisted_failures} prior + "
        f"{retry_state.consecutive_failures} this run). "
        f"Last repair reason: {last_repair}. "
        + (
            f"Last plan output: {last_snippet}"
            if last_snippet
            else "No plan output was produced."
        )
    )
    _finalize_planning_terminal_failure(
        ctx=ctx,
        failure_type=cb_reason,
        failure_reason=cb_failure_reason,
        generate_failure_summary=True,
        planning_root_cause=root_cause,
    )
    if ctx.restore_workspace_snapshot_if_needed:
        ctx.restore_workspace_snapshot_if_needed("planning circuit breaker opened")
    return {
        "status": "failed",
        "reason": cb_reason,
        "planning_root_cause": root_cause,
    }


def refuse_without_generated_code_execution(
    execution_profile: str, *, emit_live: Callable[..., Any]
) -> None:
    """P48-ARCH-02: refuse before Discovery or Planning sends a request.

    A Task whose profile needs generated-code execution is refused when this
    deployment is already known to lack a contained route. ``review_only`` is
    the inspection-only profile and needs none. The refusal is the existing
    typed containment terminal (no retry, recovery or repair); the execution
    route still enforces containment on its own.
    """

    if execution_profile == "review_only":
        return
    from app.services.orchestration.execution.sandbox_gateway import (
        SandboxLocalExecutionRefused,
        generated_code_execution_unavailable_reason,
    )

    reason = generated_code_execution_unavailable_reason()
    if reason is None:
        return
    emit_live(
        "ERROR",
        "[ORCHESTRATION] Task refused before Planning: this deployment cannot "
        f"run generated code ({reason})",
        metadata={
            "event_type": "execution_capability_refused",
            "phase": "admission",
            "reason": reason,
            "execution_profile": execution_profile,
        },
    )
    raise SandboxLocalExecutionRefused(
        f"generated_code_execution_unavailable:{reason}:"
        f"execution_profile={execution_profile}"
    )


def _attempt_failed_in_planning(records: list[dict[str, Any]]) -> bool:
    """Whether one FAILED attempt's structured log evidence is a Planning failure.

    The last marker wins, because a Celery retry reruns the same TaskExecution:
    entering Planning qualifies it, reaching execution (an accepted Plan) or
    being refused by the already-open breaker does not.  An attempt without
    usable evidence (legacy, or past log retention) still counts; one whose
    recorded phases never include Planning does not.
    """

    qualifies: bool | None = None
    phases: set[str] = set()
    for record in records:
        phases.add(str(record.get("phase") or ""))
        grounding = record.get("planner_grounding")
        runtime_context = (
            grounding.get("runtime_planner_context")
            if isinstance(grounding, dict)
            else None
        )
        if record.get("event_type") in {
            "planner_execution_start",
            # P48-ARCH-02: refused before Planning; no Planning request ran.
            "execution_capability_refused",
        }:
            qualifies = False
        elif (
            isinstance(runtime_context, dict)
            and runtime_context.get("stage") == "planning_phase_start"
        ):
            qualifies = True
        elif (
            record.get("reason") == "planning_circuit_breaker_opened_persisted_attempts"
            and record.get("consecutive_failures") == 0
        ):
            qualifies = False
    if qualifies is None:
        phases.discard("")
        return not phases or "planning" in phases
    return qualifies


def _count_prior_failed_planning_executions(ctx: OrchestrationRunContext) -> int:
    """Count earlier attempts of this Task and Session that failed in Planning."""

    if not ctx.db or not ctx.task_id or not ctx.session_id:
        return 0
    try:
        query = ctx.db.query(TaskExecution.id).filter(
            TaskExecution.task_id == ctx.task_id,
            TaskExecution.session_id == ctx.session_id,
            TaskExecution.status == TaskStatus.FAILED,
        )
        if ctx.task_execution_id:
            query = query.filter(TaskExecution.id < ctx.task_execution_id)
        evidence: dict[int, list[dict[str, Any]]] = {row.id: [] for row in query}
        if not evidence:
            return 0
        for execution_id, log_metadata in (
            ctx.db.query(LogEntry.task_execution_id, LogEntry.log_metadata)
            .filter(
                LogEntry.task_execution_id.in_(list(evidence)),
                LogEntry.log_metadata.isnot(None),
            )
            .order_by(LogEntry.id)
        ):
            try:
                record = json.loads(log_metadata)
            except ValueError:
                continue
            if isinstance(record, dict):
                evidence[execution_id].append(record)
        return sum(map(_attempt_failed_in_planning, evidence.values()))
    except Exception:
        return 0
