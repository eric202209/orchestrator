"""Planning retry, diagnostics, and failure helpers."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Dict

from app.models import LogEntry, TaskExecution, TaskStatus
from app.services.orchestration.context.assembly import compress_orchestration_context
from app.services.orchestration.lifecycle.transitions import (
    LifecycleTransitionError,
    assert_expected_lifecycle_identity,
)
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
)
from app.services.orchestration.planning.workspace_identity import (
    PlannerWorkspaceIdentity,
    planner_workspace_identity_for_context,
)
from app.services.orchestration.run_state import mark_task_attempt_failed
from app.services.orchestration.types import OrchestrationRunContext, ReasoningArtifact
from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.validation.validator import (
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


def request_plan(
    ctx: OrchestrationRunContext,
    *,
    timeout_seconds: int,
    knowledge_context: Any | None = None,
) -> Dict[str, Any]:
    return PlannerService.request_plan(
        runtime_service=ctx.runtime_service,
        task_description=ctx.prompt,
        project_dir=ctx.orchestration_state.project_dir,
        timeout_seconds=timeout_seconds,
        logger=ctx.logger,
        emit_live=ctx.emit_live,
        knowledge_context=_usable_knowledge_context(knowledge_context),
        validation_profile=_planning_validation_profile(ctx),
        project_context=ctx.orchestration_state.project_context,
        planner_contract=ctx.planner_contract,
        source_materialization=getattr(ctx, "planner_source_materialization", None),
        read_only_observation=getattr(ctx, "read_only_observation", None),
        intent_mode=getattr(ctx, "intent_mode", "default"),
    )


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
        details.get("undefined_python_names")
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


def _record_planning_root_cause(retry_state: Any, root_cause: Any) -> str:
    normalized = _normalize_planning_root_cause(root_cause)
    if normalized != "unknown":
        retry_state.planning_root_cause = normalized
    return getattr(retry_state, "planning_root_cause", "unknown")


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
            f"{blocking_repair_issues['weak_verification_steps'][:5]}: a check runs the "
            "changed code, normally `python -m pytest -q <test file>`"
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
    source_materialization: Any,
) -> dict[str, Any]:
    stale_steps = blocking_repair_issues.get("stale_replace_ops_steps")
    details: dict[str, Any] = {"blocking_repair_issues": blocking_repair_issues}
    evidence = _extract_stale_replace_evidence_from_plan(
        plan,
        stale_steps,
        source_operation_findings=None,
        source_materialization=source_materialization,
    )
    if evidence:
        details["stale_old_text"] = _extract_stale_old_text_from_plan(plan, stale_steps)
        details["stale_replace_evidence"] = evidence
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
        self.corrections = 0
        self.last_repair_reason = ""
        self.planning_root_cause = "unknown"

    @property
    def circuit_open(self) -> bool:
        return (
            self.consecutive_failures + self.persisted_failures >= MAX_PLANNING_RETRIES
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


def _classify_planning_timeout_failure(
    exc: Exception,
    retry_state: _PlanningRetryState | None,
) -> str:
    message = str(exc).lower()
    if PlannerService.is_openclaw_lock_contention(message):
        return "planning_openclaw_lock_contention"
    if "context" in message or "context overflow" in message:
        return "planning_context_overflow"
    if retry_state and "repair" in message and bool(retry_state.last_repair_reason):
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
    parse_success: bool | None = None,
    repair_attempted: bool = False,
) -> str:
    normalized = str(failure_type or "").strip().lower()
    if normalized in {"planning_json_error", "planning_parse_error"}:
        if repair_attempted:
            return (
                "PLAN_REPAIR_INVALID_JSON"
                if parse_success is False
                else "PLAN_VALIDATOR_REJECTED"
            )
        return "PLAN_FORMAT_INVALID"
    if normalized in {"debug_parse_error"}:
        return "PLAN_DEBUG_REPAIR_FAILED"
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


def refuse_without_required_tests(ctx: Any) -> None:
    """Refuse before Discovery or Planning sends a request.

    Without a snapshot to look at, Completion decides alone, as it does about
    everything else that concerns the required tests.
    """

    from app.services.orchestration.execution.runtime import pre_run_baseline
    from app.services.orchestration.validation.candidate_checks import (
        missing_required_acceptance_files,
    )

    recorded = pre_run_baseline(
        ctx.orchestration_state.project_dir, ctx.task_id, ctx.task_execution_id
    )
    snapshot = Path(recorded["snapshot_path"]) if recorded else None
    if snapshot is None or not snapshot.is_dir():
        return
    text = getattr(ctx, "acceptance_task_prompt", None) or ctx.prompt or ""
    missing = missing_required_acceptance_files(text, snapshot)
    if missing:
        raise FileNotFoundError(
            "The Task requires a test that the project does not have: "
            f"{', '.join(missing)}. Add it to the project, then start the Task again."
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
