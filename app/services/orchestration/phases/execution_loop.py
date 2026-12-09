"""Execution/debug loop for step-by-step orchestration."""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from app.config import settings
from sqlalchemy import update

from app.models import Session as SessionModel, Task, TaskExecution, TaskStatus
from app.services.orchestration.context.assembly import (
    DebugPromptInputs,
    assemble_debugging_prompt,
    assemble_execution_prompt,
    assemble_plan_revision_prompt,
    render_knowledge_references_block,
)
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.diagnostics.debug_feedback import (
    _debug_repair_normalization_rejected,
    bounded_debug_repair_effect_rejection,
    bounded_debug_repair_ops_authority_rejection,
    bounded_debug_repair_route_rejection,
    build_bounded_debug_repair_prompt_with_metadata,
    build_bounded_debug_repair_changed_file_context,
    build_bounded_debug_repair_observability,
    build_debug_feedback_envelope,
    debug_repair_source_path,
    normalize_bounded_debug_repair_payload_detailed,
    parse_bounded_debug_repair_output_strict,
    persist_debug_feedback_envelope,
)
from app.services.orchestration.diagnostics.diff_capsule import (
    build_bounded_diff_repair_prompt,
    build_diff_capsule,
    snapshot_file_contents,
)
from app.services.orchestration.diagnostics.evidence_capsule import (
    collect_workspace_evidence,
)
from app.services.orchestration.diagnostics.public_api_guard import (
    DEBUG_REPAIR_PUBLIC_API_REMOVED_REASON,
    detect_debug_repair_public_api_removal,
    public_api_removal_event_details,
)
from app.services.orchestration.diagnostics.signature_guard import (
    BOUNDED_DEBUG_REPAIR_SIGNATURE_VIOLATION_REASON,
    build_duplicate_definition_retry_instruction,
    check_bounded_debug_repair_signature_contract,
    signature_violation_event_details,
)
from app.services.orchestration.execution import ExecutorService
from app.services.agents.agent_backends import ExecutionTopology
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxExecutionContext,
    refuse_local_execution,
)
from app.services.orchestration.execution.path_guard import (
    detect_advisory_nested_scaffold,
)
from app.services.orchestration.execution.execution_flow import (
    assess_step_execution,
    determine_step_timeout,
    repeated_tool_path_failure_decision,
)
from app.services.orchestration.execution.runtime import pre_run_baseline
from app.services.orchestration.execution.step_assessment import (
    _is_terminal_verification_only_failure,
    _persist_terminal_execution_failure,
    _same_declared_command,
)
from app.services.orchestration.execution.step_dispatch import (
    _get_task_execution,
    _normalize_runtime_execution_result,
    _persist_runtime_backend_result,
    _run_coroutine,
    dispatch_execution_runtime_step,
)
from app.services.orchestration.execution.step_support import (
    coerce_debug_step_result,
    coerce_execution_step_result,
    is_runnable_shell_command_fix,
    repair_step_commands_with_self_correction,
    step_needs_command_repair,
)
from app.services.orchestration.prompt_optimization import optimize_prompt
from app.services.orchestration.policy import (
    DEBUG_TIMEOUT_SECONDS,
    MAX_STEP_ATTEMPTS,
)
from app.runtime_naming import (
    BOUNDED_DEBUG_REPAIR_CONTEXT,
    BOUNDED_DEBUG_REPAIR_DIAGNOSTIC_LABEL,
    BOUNDED_DEBUG_REPAIR_OPS_FIX_STALE_REPLACE_REASON,
    BOUNDED_DEBUG_REPAIR_OUTPUT_INVALID_REASON,
    BOUNDED_DEBUG_REPAIR_PROMPT_MODE,
    BOUNDED_DEBUG_REPAIR_STALE_REPLACE_CORRECTION_CONTEXT,
    DIFF_SCOPED_DEBUG_REPAIR_PROMPT_MODE,
    bounded_debug_repair_timeout_alias_details,
    diagnostic_label_alias_details,
    debug_prompt_mode_alias_details,
    is_bounded_debug_repair_mode,
    is_diff_scoped_debug_repair_mode,
)
from app.services.orchestration.run_state import (
    mark_task_attempt_cancelled,
    mark_task_attempt_failed,
    refresh_task_execution_lease,
)
from app.services.orchestration.state.execution_states import (
    OrchestrationPhase,
    TerminalReason,
)
from app.services.orchestration.state.persistence import (
    append_orchestration_event,
    append_verification_execution_evidence,
    attach_failure_envelope,
    emit_intent_outcome_mismatch,
    maybe_emit_divergence_detected,
    load_accepted_path_authority,
    read_orchestration_events,
    record_validation_verdict,
    save_orchestration_checkpoint,
    write_orchestration_state_snapshot,
    VerificationEvidencePersistenceError,
)
from app.services.orchestration.state.session_state import (
    mark_session_paused,
)
from app.services.orchestration.types import (
    FailureEnvelope,
    OrchestrationRunContext,
    classify_failure_root_cause,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.validation.path_authority import (
    GrantClass,
    PathAuthorityError,
    declare,
)
from app.services.orchestration.validation.workspace_guard import (
    TaskOperationContractViolation,
    compute_workspace_checksum,
    detect_post_structured_op_mutations,
    detect_scope_violations,
    summarize_step_changes,
)
from app.services.orchestration.context.hitl_sentinel import (
    parse as _parse_hitl_sentinel,
)
from app.services.orchestration.phases.execution_local_steps import (
    _debug_ops_have_placeholder_content,
    _execute_local_shell_commands_step,
    _execute_read_only_inspection_step,
    _execute_simple_verification_step,
    _is_read_only_inspection_command,
    _is_safe_local_shell_command,
    _is_simple_verification_command,
    local_step_commands_are_executable,
    _patch_python_verification_cmd,
    _same_simple_verification_command,
    _verification_can_replace_stale_commands,
)
from app.services.orchestration.phases.execution_debug_repair import (
    _bounded_debug_repair_output_observability,
    _bounded_debug_repair_accepted_operations,
    _bounded_debug_repair_prior_source_paths,
    debug_repair_evidence_options,
    debug_repair_provider_response_details,
    record_debug_repair_evidence,
    _bounded_debug_repair_prompt_manifest,
    _bounded_debug_repair_rejection_alias_details,
    _bounded_debug_repair_source_edit_context,
    _bounded_debug_repair_stale_replace_issues,
    _build_bounded_debug_repair_stale_replace_correction_prompt,
    accepted_step_verification,
    bounded_debug_repair_correction_guard_paths,
    bounded_debug_repair_correction_runtime_refusal,
    bounded_debug_repair_target_guard_failures,
    bounded_debug_repair_target_identities,
    _command_fix_materially_targets_source_or_tests,
    bounded_debug_repair_command_authority_rejection,
    _debug_prompt_mode_architecture,
    _debug_repair_materially_changes_source_or_tests,
    _debug_repair_output_excerpt,
    _is_low_value_weak_verifier_command_fix,
    _is_source_or_test_path,
    _is_weak_completion_verifier_failure,
    _mark_bounded_debug_repair_timeout_if_applicable,
    _safe_relative_op_path,
    derive_bounded_debug_repair_appended_tests,
    derive_bounded_debug_repair_generated_test_paths,
)
from app.services.orchestration.prompt_templates import OrchestrationStatus, StepResult
from app.schemas.knowledge import KnowledgeContext
from app.services.orchestration.recovery.execution_recovery_evidence import (
    build_step_recovery_evidence,
)
from app.services.orchestration.recovery.recovery_context import RecoveryContext
from app.services.orchestration.recovery.recovery_strategy_registry import (
    RecoveryStrategyRegistry,
)
from app.services.workspace.control_state_paths import control_state_of

_DEBUG_KNOWLEDGE_MIN_CONFIDENCE = 0.85


def _creation_authorized_files_from_structured_ops(
    ops: Any,
    files_changed: Any,
    accepted_path_authority: Any,
) -> list[str]:
    """Record only files actually created under an accepted creation grant."""

    changed = {
        str(path).strip().replace("\\", "/").lstrip("./")
        for path in files_changed or []
        if str(path).strip()
    }
    created: list[str] = []
    for operation in ops or []:
        if not isinstance(operation, dict):
            continue
        if str(operation.get("op") or "").strip() not in {
            "write_file",
            "append_file",
        }:
            continue
        try:
            declared = declare(operation.get("path"))
        except PathAuthorityError:
            continue
        if (
            declared.value in changed
            and accepted_path_authority is not None
            and (grant := accepted_path_authority.grant_for(declared)) is not None
            and grant.grant_class is GrantClass.CREATION_AUTHORIZED
        ):
            created.append(declared.value)
    return list(dict.fromkeys(created))


def _persist_step_verification_evidence_records(
    *,
    raw_records: Any,
    project: Any,
    orchestration_state: Any,
    task_execution_id: Optional[int],
    session_id: int,
    task_id: int,
    step: Dict[str, Any],
    step_index: int,
    step_attempt: int,
) -> tuple[Optional[str], list[Dict[str, Any]]]:
    if isinstance(raw_records, dict):
        records = [raw_records]
    elif isinstance(raw_records, list):
        records = raw_records
    else:
        records = []

    evidence_ref = None
    summaries: list[Dict[str, Any]] = []
    for evidence_index, raw_evidence in enumerate(records):
        if not isinstance(raw_evidence, dict):
            continue
        evidence_record = {
            **raw_evidence,
            "project_id": project.id,
            "task_execution_id": task_execution_id,
            "session_id": session_id,
            "task_id": task_id,
            "plan_step_id": next(
                (
                    step.get(key)
                    for key in ("step_id", "id", "step_number")
                    if step.get(key) is not None
                ),
                None,
            ),
            "plan_step_index": step_index + 1,
            "step_attempt": step_attempt,
            "verification_invocation_index": evidence_index + 1,
        }
        evidence_ref = append_verification_execution_evidence(
            project_dir=control_state_of(orchestration_state),
            project_id=project.id,
            session_id=session_id,
            task_id=task_id,
            task_execution_id=task_execution_id,
            evidence=evidence_record,
        )
        summary = {
            key: value
            for key, value in evidence_record.items()
            if key != "bounded_output"
        }
        summary["bounded_output_ref"] = evidence_ref
        summaries.append(summary)
    return evidence_ref, summaries


_SESSION_STOP_STATUSES = ("stopped", "paused", "awaiting_input")


def _committed_session_stop_status(db: Any, session_id: int) -> Optional[str]:
    """P41-G2-B: the Session stop state as committed, or None if still running.

    Column query, so the Worker's stale ORM ``session`` instance (and any
    unflushed state on it) is neither trusted nor overwritten.
    """

    row = (
        db.query(SessionModel.status, SessionModel.is_active)
        .filter(SessionModel.id == session_id)
        .first()
    )
    if row is None:
        return "missing"
    if row.status in _SESSION_STOP_STATUSES or not row.is_active:
        return str(row.status)
    return None


def _reserve_mutation_authority(
    db: Any, session_id: int, task_id: int
) -> Optional[str]:
    """Serialize mutation with cancellation using the caller-owned transaction.

    As in G1 completion reservation, the unchanged Task update holds a row
    write lock (SQLite: database writer lock) until caller commit/rollback.
    No filesystem atomicity is implied. Never commit inside this helper.
    Database errors propagate before mutation; the Worker owns rollback.
    """
    with db.no_autoflush:
        result = db.execute(
            update(Task)
            .where(Task.id == task_id, Task.status == TaskStatus.RUNNING)
            .values(status=Task.status, updated_at=Task.updated_at)
            .execution_options(synchronize_session=False)
        )
    if result.rowcount != 1:
        return "task_authority_lost"
    return _committed_session_stop_status(db, session_id)


def _sandbox_execution_context(
    db: Any, ctx: Any, session: Any, session_id: int, task_id: int
) -> Optional[SandboxExecutionContext]:
    """Trusted attempt identifiers for the C2 Gateway and file-op admission."""

    if not ctx.task_execution_id:
        return None
    return SandboxExecutionContext(
        db=db,
        task_execution_id=ctx.task_execution_id,
        session_id=session_id,
        task_id=task_id,
        session_instance_id=session.instance_id,
    )


def _debug_repair_command_is_admitted(command: str, project_dir: Any) -> bool:
    """Whether a Debug Repair's changed command or verification can run.

    P44-CORE-01-R1: the local executor admission alone let a legacy repair
    write a verification or command the active C2 route refuses, so the step
    was mutated and retried before the refusal. The active-route predicate
    (true outside C2) is checked here, before any repair mutation, for both
    bounded and legacy repairs.
    """

    return local_step_commands_are_executable(
        project_dir=project_dir,
        commands=[command],
        verification_command=command,
    ) and ValidatorService._route_admits_step_commands(
        [command], command, Path(project_dir)
    )


def _execution_topology_for_runtime(runtime_service: Any) -> Any:
    """Resolve the dispatching runtime's execution topology (deferred import).

    ``agent_runtime`` imports the orchestration package, so this import stays
    inside the call, as the other runtime imports in this module already do.
    """

    from app.services.agents.agent_runtime import execution_topology_for_runtime

    return execution_topology_for_runtime(runtime_service)


def _fail_unsupported_step_commands(
    *,
    db: Any,
    session: Any,
    project: Any,
    task: Any,
    session_task_link: Any,
    session_id: int,
    task_id: int,
    prompt: str,
    task_execution_id: Optional[int],
    orchestration_state: Any,
    step_index: int,
    step_commands: list[Any],
    emit_live: Any,
    write_project_state_snapshot_fn: Any,
) -> dict[str, Any]:
    """Fail a step whose commands no channel of this topology can execute.

    Phase 40C-2 execution-time guard behind the plan-admission rule.  A
    ``STRUCTURED_ORCHESTRATOR`` runtime has no command tools, so dispatching the
    step would only produce the model's self-report of a command it never ran.
    The command is not executed and no runtime call is made.
    """

    unsupported = [
        str(command or "").strip()
        for command in step_commands or []
        if str(command or "").strip()
    ]
    terminal_message = (
        f"Execution capability unsupported on step {step_index + 1}: the "
        "execution runtime has no command tools and no Orchestrator executor "
        f"admits the step command(s) {unsupported[:3]}; nothing was executed"
    )
    step_record = StepResult(
        step_number=step_index + 1,
        status="failed",
        output="",
        verification_output="",
        files_changed=[],
        task_execution_id=task_execution_id,
        workspace_identity=str(Path(orchestration_state.project_dir).resolve()),
        error_message=terminal_message,
        attempt=1,
    )
    orchestration_state.status = OrchestrationStatus.ABORTED
    orchestration_state.abort_reason = terminal_message
    orchestration_state.record_failure(step_record)
    save_orchestration_checkpoint(db, session_id, task_id, prompt, orchestration_state)
    _persist_terminal_execution_failure(
        db=db,
        session=session,
        task=task,
        session_task_link=session_task_link,
        task_execution_id=task_execution_id,
        error_message=terminal_message,
        failure_category="validation_failure",
    )
    emit_live(
        "ERROR",
        terminal_message,
        metadata={
            "phase": "execution",
            "step_index": step_index + 1,
            "failure_category": "validation_failure",
            "unsupported_commands": unsupported[:5],
        },
    )
    write_project_state_snapshot_fn(db, project, task, session_id)
    return {
        "status": "failed",
        "reason": "execution_capability_unsupported",
        "failure_category": "validation_failure",
        "unsupported_commands": unsupported[:5],
    }


# P44-CORE-01: terminal outcome per refusal class of a never-started
# verification: (TaskExecution failure_category, terminal reason).
_VERIFICATION_REFUSAL_TERMINALS = {
    "unsupported_operation": (
        "validation_failure",
        "verification_unsupported_operation",
    ),
    "workspace_boundary": (
        "workspace_contract_failure",
        "verification_workspace_boundary_refused",
    ),
    "authority": ("runtime_error", "verification_authority_refused"),
    "runtime_admission": ("runtime_error", "verification_runtime_admission_refused"),
    "infrastructure": ("runtime_error", "verification_infrastructure_unavailable"),
}


def _fail_verification_not_started(
    *,
    db: Any,
    session: Any,
    project: Any,
    task: Any,
    session_task_link: Any,
    session_id: int,
    task_id: int,
    prompt: str,
    task_execution_id: Optional[int],
    orchestration_state: Any,
    step_index: int,
    step_record: Any,
    refusal: dict[str, str],
    emit_live: Any,
    restore_workspace_snapshot_if_needed: Any,
    write_project_state_snapshot_fn: Any,
) -> dict[str, Any]:
    """End the attempt after a verification without an accepted result.

    P44-CORE-01: the refusal is typed by the producer's evidence record, so
    neither source-editing Debug Repair nor a legacy debugging prompt runs.
    The workspace is restored, as for any terminal step failure.
    """

    refusal_class = str(refusal.get("refusal_class") or "runtime_admission")
    failure_category, reason = _VERIFICATION_REFUSAL_TERMINALS.get(
        refusal_class, _VERIFICATION_REFUSAL_TERMINALS["runtime_admission"]
    )
    outcome = {
        "host_sandbox": "Verification result discarded",
        "unknown": "Verification result unavailable",
    }.get(refusal.get("execution_kind", ""), "Verification not started")
    terminal_message = (
        f"{outcome} on step {step_index + 1}: the execution route "
        f"refused `{refusal.get('command', '')[:200]}` "
        f"({refusal_class}: {refusal.get('reason', '')}); no repair can run it"
    )
    step_record.error_message = terminal_message
    orchestration_state.status = OrchestrationStatus.ABORTED
    orchestration_state.abort_reason = terminal_message
    orchestration_state.record_failure(step_record)
    save_orchestration_checkpoint(db, session_id, task_id, prompt, orchestration_state)
    _persist_terminal_execution_failure(
        db=db,
        session=session,
        task=task,
        session_task_link=session_task_link,
        task_execution_id=task_execution_id,
        error_message=terminal_message,
        failure_category=failure_category,
    )
    emit_live(
        "ERROR",
        terminal_message,
        metadata={
            "phase": "execution",
            "step_index": step_index + 1,
            "failure_category": failure_category,
            "reason": reason,
            "verification_refusal": dict(refusal),
        },
    )
    try:
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.PHASE_FINISHED,
            details={
                "phase": "executing",
                "status": outcome.lower().replace(" ", "_"),
                "step_index": step_index + 1,
                "failure_category": failure_category,
                "reason": reason,
                "verification_refusal": dict(refusal),
            },
        )
    except Exception:
        pass
    restore_workspace_snapshot_if_needed(reason)
    write_project_state_snapshot_fn(db, project, task, session_id)
    return {
        "status": "failed",
        "reason": reason,
        "failure_category": failure_category,
        "verification_refusal": dict(refusal),
    }


def _restore_authority_bound_step(
    plan: list[dict[str, Any]],
    accepted_plan: list[dict[str, Any]],
    *,
    step_index: int,
) -> bool:
    """Restore one execution-retried step to the accepted Plan projection.

    Debug retries may need a transient command/verification/operation shape to
    rerun a step.  Those fields must not remain in the Plan that Candidate
    validation uses to reload the APA.  The accepted Plan remains the one
    authority-bound projection; the retry mutation is disposable execution
    state and is restored after the step succeeds.
    """

    if not (0 <= step_index < len(plan) and step_index < len(accepted_plan)):
        return False
    plan[step_index] = deepcopy(accepted_plan[step_index])
    return True


def _debug_knowledge_ref_allowed(item: Any, retrieval_reason: str) -> bool:
    knowledge_type = str(getattr(item, "knowledge_type", "") or "")
    if knowledge_type not in {"failure_memory", "debug_case"}:
        return False
    if retrieval_reason == "failure_signature_match":
        return True
    try:
        confidence = float(getattr(item, "confidence", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    return confidence >= _DEBUG_KNOWLEDGE_MIN_CONFIDENCE


def _filter_debug_knowledge_context_for_prompt(
    knowledge_ctx: Any,
) -> Optional[KnowledgeContext]:
    retrieved_items = list(getattr(knowledge_ctx, "retrieved_items", []) or [])
    if not retrieved_items:
        return None

    retrieval_reason = str(getattr(knowledge_ctx, "retrieval_reason", "") or "")
    filtered_items = [
        item
        for item in retrieved_items
        if _debug_knowledge_ref_allowed(item, retrieval_reason)
    ]
    if not filtered_items:
        return None

    confidence = round(
        sum(float(getattr(item, "confidence", 0.0) or 0.0) for item in filtered_items)
        / len(filtered_items),
        4,
    )
    return KnowledgeContext(
        retrieved_items=filtered_items,
        query=getattr(knowledge_ctx, "query", None),
        trigger_phase=getattr(knowledge_ctx, "trigger_phase", "failure"),
        retrieval_reason=retrieval_reason,
        confidence=confidence,
        matched_failure_memory=any(
            str(getattr(item, "knowledge_type", "") or "") == "failure_memory"
            for item in filtered_items
        ),
        recommended_action=getattr(knowledge_ctx, "recommended_action", "none"),
    )


def _retrieve_debug_repair_knowledge(
    ctx: OrchestrationRunContext,
    debug_inputs: DebugPromptInputs,
    logger: logging.Logger,
) -> Optional[KnowledgeContext]:
    db = getattr(ctx, "db", None)
    if db is None:
        return None

    try:
        from app.config import settings
        from app.services.knowledge import failure_signature_service
        from app.services.knowledge.knowledge_service import KnowledgeService

        failure_text = "\n".join(
            str(item or "")
            for item in (
                debug_inputs.error_message,
                debug_inputs.command_output,
                debug_inputs.verification_output,
            )
            if str(item or "").strip()
        )[:4000]
        if not failure_text:
            failure_text = debug_inputs.step_description
        sig = failure_signature_service.extract(
            exc=RuntimeError(failure_text),
            phase="execution",
            tool_name=None,
            retry_count=debug_inputs.attempt_number,
        )
        knowledge_ctx = KnowledgeService(
            qdrant_url=settings.QDRANT_URL,
            collection_name=settings.QDRANT_COLLECTION_NAME,
        ).retrieve(
            query=sig.normalized_message or failure_text,
            trigger_phase="failure",
            knowledge_types=["failure_memory", "debug_case"],
            failure_signature=sig.signature_hash(),
            db=db,
        )
        return _filter_debug_knowledge_context_for_prompt(knowledge_ctx)
    except Exception as exc:
        logger.debug("[KNOWLEDGE] Debug repair knowledge retrieval skipped: %s", exc)
        return None


def _log_debug_repair_knowledge_usage(
    ctx: OrchestrationRunContext,
    knowledge_ctx: Optional[KnowledgeContext],
    logger: logging.Logger,
) -> None:
    if knowledge_ctx is None or not knowledge_ctx.retrieved_items:
        return
    try:
        from app.services.knowledge import usage_log_service

        usage_log_service.log_usage(
            context=knowledge_ctx,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            used_in_prompt=True,
            db=ctx.db,
        )
    except Exception as exc:
        logger.debug("[KNOWLEDGE] Debug repair knowledge usage log skipped: %s", exc)


def _prepend_debug_knowledge_block(
    prompt: str, knowledge_ctx: Optional[KnowledgeContext]
) -> str:
    knowledge_block = render_knowledge_references_block(knowledge_ctx)
    if not knowledge_block:
        return prompt
    return knowledge_block + "\n" + prompt


def execute_step_loop(
    *,
    ctx: OrchestrationRunContext,
    extract_structured_text: Callable[[Any], str],
    normalize_step: Callable[..., Dict[str, Any]],
    normalize_plan_with_live_logging: Callable[..., Any],
    workspace_violation_error_cls: type[Exception],
    write_project_state_snapshot_fn: Callable[..., None],
    record_live_log_fn: Callable[..., None],
) -> Dict[str, Any]:
    db = ctx.db
    session = ctx.session
    project = ctx.project
    task = ctx.task
    session_task_link = ctx.session_task_link
    session_id = ctx.session_id
    task_id = ctx.task_id
    prompt = ctx.prompt
    timeout_seconds = ctx.timeout_seconds
    execution_profile = ctx.execution_profile
    validation_profile = ctx.validation_profile
    orchestration_state = ctx.orchestration_state
    runtime_service = ctx.runtime_service
    task_service = ctx.task_service
    logger = ctx.logger
    emit_live = ctx.emit_live
    error_handler = ctx.error_handler
    restore_workspace_snapshot_if_needed = ctx.restore_workspace_snapshot_if_needed

    try:
        accepted_path_authority = load_accepted_path_authority(
            db,
            task_id=task_id,
            session_id=session_id,
            task_execution_id=ctx.task_execution_id,
            plan=orchestration_state.plan,
            workspace_identity=str(Path(orchestration_state.project_dir).resolve()),
        )
    except PathAuthorityError as exc:
        error_message = f"Execution authority admission failed: {exc}"
        orchestration_state.status = OrchestrationStatus.ABORTED
        orchestration_state.abort_reason = error_message
        save_orchestration_checkpoint(
            db, session_id, task_id, prompt, orchestration_state
        )
        _persist_terminal_execution_failure(
            db=db,
            session=session,
            task=task,
            session_task_link=session_task_link,
            task_execution_id=ctx.task_execution_id,
            error_message=error_message,
            failure_category="validation_failure",
        )
        emit_live(
            "ERROR",
            error_message,
            metadata={
                "phase": "execution_admission",
                "failure_category": "validation_failure",
                "authority_error": {
                    "code": exc.code,
                    "message": exc.message,
                },
            },
        )
        write_project_state_snapshot_fn(db, project, task, session_id)
        return {
            "status": "failed",
            "reason": "execution_authority_admission_failed",
            "failure_category": "validation_failure",
            "authority_error": {"code": exc.code, "message": exc.message},
        }

    # Keep the exact Plan projection that admitted the APA.  Execution/debug
    # retries may temporarily rewrite a step to rerun a command, but Candidate
    # must receive this same accepted projection after the step succeeds.
    accepted_plan_snapshot = deepcopy(orchestration_state.plan)
    execution_workspace_identity = str(Path(orchestration_state.project_dir).resolve())
    execution_plan_identity = accepted_path_authority.accepted_plan_identity
    debug_repair_generated_test_paths_by_step: dict[int, tuple[str, ...]] = {}
    debug_repair_appended_tests_by_step: dict[int, dict[str, Any]] = {}

    # Synthesize a minimal artifact when resuming from an old checkpoint that
    # predates the reasoning_artifact field (stored None).
    if getattr(orchestration_state, "reasoning_artifact", None) is None:
        orchestration_state.reasoning_artifact = {
            "schema_version": 1,
            "intent": " ".join(str(ctx.prompt or "").split())[:220],
            "workspace_facts": [f"project_dir={orchestration_state.project_dir}"],
            "planned_actions": [
                str(step.get("description") or f"Step {i + 1}")
                for i, step in enumerate(orchestration_state.plan[:8])
            ],
            "verification_plan": ["verify each planned step outcome"],
        }

    reasoning_verdict = ValidatorService.validate_reasoning_artifact(
        getattr(orchestration_state, "reasoning_artifact", None),
        plan=orchestration_state.plan,
        validation_severity=ctx.validation_severity,
    )
    if not reasoning_verdict.accepted:
        orchestration_state.status = OrchestrationStatus.ABORTED
        orchestration_state.abort_reason = (
            "Structured reasoning artifact is missing or invalid for execution"
        )
        record_validation_verdict(
            db,
            session_id,
            task_id,
            orchestration_state,
            reasoning_verdict,
        )
        error_message = (
            "Execution blocked before step 1 because the reasoning artifact is invalid: "
            + "; ".join(reasoning_verdict.reasons[:4])
        )
        mark_task_attempt_failed(
            task=task,
            session_task_link=session_task_link,
            task_execution=_get_task_execution(db, ctx.task_execution_id),
            error_message=error_message,
            completed_at=datetime.now(timezone.utc),
        )
        if session:
            mark_session_paused(
                session, alert_level="error", alert_message=error_message[:2000]
            )
        db.commit()
        restore_workspace_snapshot_if_needed("reasoning artifact gate failed")
        write_project_state_snapshot_fn(db, project, task, session_id)
        return {
            "status": "failed",
            "reason": TerminalReason.REASONING_ARTIFACT_GATE_FAILED,
        }

    orchestration_state.status = OrchestrationStatus.EXECUTING
    logger.info(
        "[ORCHESTRATION] Phase 2: EXECUTING - executing %s steps",
        len(orchestration_state.plan),
    )
    emit_phase_event(
        orchestration_state,
        emit_live,
        level="INFO",
        phase="executing",
        message=f"[ORCHESTRATION] Phase 2: EXECUTING - executing {len(orchestration_state.plan)} steps",
        details={"steps": len(orchestration_state.plan)},
    )
    executing_phase_event = None
    try:
        executing_phase_event = append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.PHASE_STARTED,
            details={"phase": "executing", "steps": len(orchestration_state.plan)},
        )
        write_orchestration_state_snapshot(
            project_dir=orchestration_state.project_dir,
            session_id=session_id,
            task_id=task_id,
            orchestration_state=orchestration_state,
            trigger="phase_started",
            related_event_id=executing_phase_event.get("event_id"),
        )
    except Exception:
        pass

    # Mutation authorization reserves the Task in the existing Worker
    # transaction. Cancellation cannot commit until that transaction ends.
    def _cancel_for_session_stop(session_status: str, boundary: str) -> Dict[str, Any]:
        logger.info(
            "[ORCHESTRATION] Session %s marked %s; stopping task execution %s",
            session_id,
            session_status,
            boundary,
        )
        save_orchestration_checkpoint(
            db, session_id, task_id, prompt, orchestration_state
        )
        task_execution = (
            db.query(TaskExecution)
            .filter(TaskExecution.id == ctx.task_execution_id)
            .first()
            if ctx.task_execution_id
            else None
        )
        mark_task_attempt_cancelled(
            task=task,
            session_task_link=session_task_link,
            task_execution=task_execution,
            completed_at=datetime.now(timezone.utc),
        )
        db.commit()
        restore_workspace_snapshot_if_needed(f"session {session_status}")
        write_project_state_snapshot_fn(db, project, task, session_id)
        return {
            "status": "cancelled",
            "task_id": task_id,
            "session_id": session_id,
            "reason": f"session_{session_status}",
        }

    plan_revision_count = 0
    while orchestration_state.current_step_index < len(orchestration_state.plan):
        step_index = orchestration_state.current_step_index
        step = orchestration_state.plan[step_index]
        db.refresh(session)
        if session.status in _SESSION_STOP_STATUSES or not session.is_active:
            return _cancel_for_session_stop(
                session.status, f"before step {step_index + 1}"
            )

        orchestration_state.current_step_index = step_index
        task.current_step = step_index + 1
        current_task_execution = _get_task_execution(db, ctx.task_execution_id)
        refresh_task_execution_lease(current_task_execution)
        save_orchestration_checkpoint(
            db, session_id, task_id, prompt, orchestration_state
        )
        db.commit()

        step_description = step.get("description", f"Step {step_index + 1}")
        accepted_step_snapshot = deepcopy(step)
        step_commands = step.get("commands", [])
        step_ops = step.get("ops", [])
        verification_command = step.get("verification")
        rollback_command = step.get("rollback")
        expected_files = step.get("expected_files", [])

        if step_needs_command_repair(step):
            repaired_step = None
            for repair_attempt in range(1, 3):
                emit_live(
                    "WARN",
                    (
                        f"[ORCHESTRATION] Step {step_index + 1} has no runnable commands; "
                        f"attempting self-correction ({repair_attempt}/2)"
                    ),
                    metadata={
                        "phase": "step_validation",
                        "step_index": step_index + 1,
                        "attempt": repair_attempt,
                    },
                )
                repaired_step = repair_step_commands_with_self_correction(
                    runtime_service=runtime_service,
                    db=db,
                    session_id=session_id,
                    task_id=task_id,
                    session_instance_id=session.instance_id if session else None,
                    task_prompt=prompt,
                    step=step,
                    step_index=step_index,
                    project_dir=orchestration_state.project_dir,
                    prior_results_summary=orchestration_state.prior_results_summary(),
                    project_context=orchestration_state.project_context,
                    logger_obj=logger,
                    extract_structured_text=extract_structured_text,
                    normalize_step=normalize_step,
                    record_live_log=record_live_log_fn,
                    failure_envelope=FailureEnvelope(
                        session_id=session_id,
                        task_id=task_id,
                        phase="step_validation",
                        step_index=step_index + 1,
                        root_cause="malformed_prompt_output",
                        input={"step": dict(step or {})},
                        output={},
                    ),
                )
                if repaired_step is not None:
                    orchestration_state.plan[step_index] = repaired_step
                    step = repaired_step
                    task.steps = json.dumps(orchestration_state.plan)
                    save_orchestration_checkpoint(
                        db, session_id, task_id, prompt, orchestration_state
                    )
                    db.commit()
                    break

            if repaired_step is None:
                manual_gate_message = (
                    f"Step {step_index + 1} generated empty or invalid commands twice. "
                    "Manual review is required before execution can continue."
                )
                orchestration_state.status = OrchestrationStatus.ABORTED
                orchestration_state.abort_reason = manual_gate_message
                mark_task_attempt_failed(
                    task=task,
                    session_task_link=session_task_link,
                    task_execution=_get_task_execution(db, ctx.task_execution_id),
                    error_message=manual_gate_message,
                    completed_at=datetime.now(timezone.utc),
                )
                mark_session_paused(
                    session,
                    alert_level="error",
                    alert_message=manual_gate_message,
                )
                db.commit()
                restore_workspace_snapshot_if_needed("manual review gate")
                write_project_state_snapshot_fn(db, project, task, session_id)
                return {
                    "status": "failed",
                    "reason": TerminalReason.MANUAL_REVIEW_REQUIRED,
                }

            step_description = step.get("description", f"Step {step_index + 1}")
            step_commands = step.get("commands", [])
            step_ops = step.get("ops", [])
            verification_command = step.get("verification")
            rollback_command = step.get("rollback")
            expected_files = step.get("expected_files", [])

        scope_violations: list = []
        post_structured_op_mutations: list = []
        pre_step_checksum: dict = {}
        pre_step_file_snapshot: dict = {}

        logger.info(
            "[ORCHESTRATION] Executing step %s/%s: %s...",
            step_index + 1,
            len(orchestration_state.plan),
            step_description[:80],
        )
        emit_phase_event(
            orchestration_state,
            emit_live,
            level="INFO",
            phase="executing",
            message=f"[ORCHESTRATION] Executing step {step_index + 1}/{len(orchestration_state.plan)}: {step_description}",
            details={
                "step_index": step_index + 1,
                "step_total": len(orchestration_state.plan),
            },
        )
        step_started_event = None
        try:
            step_started_event = append_orchestration_event(
                project_dir=control_state_of(orchestration_state),
                session_id=session_id,
                task_id=task_id,
                event_type=EventType.STEP_STARTED,
                parent_event_id=(executing_phase_event or {}).get("event_id"),
                details={
                    "step_index": step_index + 1,
                    "step_total": len(orchestration_state.plan),
                    "description": step_description[:240],
                },
            )
        except Exception:
            pass

        logger.info(
            "[ORCHESTRATION] Step data: ops=%s, commands=%s, verification=%s",
            step_ops,
            step_commands,
            verification_command,
        )

        # Pre-task audit: snapshot workspace before the step runs
        runtime_provenance_context = dict(
            getattr(runtime_service, "_runtime_provenance_context", {}) or {}
        )
        runtime_phase_timestamps = dict(
            runtime_provenance_context.get("phase_timestamps") or {}
        )
        runtime_phase_timestamps["T0"] = datetime.now(timezone.utc).isoformat()
        runtime_provenance_context.update(
            {
                "execution_step": step_index + 1,
                "phase": "provider_initialization",
                "phase_timestamps": runtime_phase_timestamps,
            }
        )
        if runtime_service is not None:
            setattr(
                runtime_service,
                "_runtime_provenance_context",
                runtime_provenance_context,
            )
        pre_step_checksum = compute_workspace_checksum(orchestration_state.project_dir)
        pre_step_file_snapshot = snapshot_file_contents(
            orchestration_state.project_dir, expected_files
        )

        generated_test_paths_for_execution = (
            debug_repair_generated_test_paths_by_step.get(step_index, ())
        )
        ops_result = ExecutorService.execute_file_ops(
            Path(orchestration_state.project_dir),
            step_ops,
            accepted_path_authority=accepted_path_authority,
            debug_repair_generated_test_paths=generated_test_paths_for_execution,
            debug_repair_appended_tests=debug_repair_appended_tests_by_step.get(
                step_index
            ),
            authority_check=lambda: _reserve_mutation_authority(
                db, session_id, task_id
            ),
            attempt_context=_sandbox_execution_context(
                db, ctx, session, session_id, task_id
            ),
        )
        # P41-G2-B boundary A: a stop committed mid-step leaves the op unapplied.
        if ops_result.get("failure_category") == "execution_authority_lost":
            return _cancel_for_session_stop(
                ops_result["authority_lost"],
                f"before step {step_index + 1} structured file ops",
            )
        runtime_phase_timestamps["T1"] = datetime.now(timezone.utc).isoformat()
        if not ops_result.get("success", False):
            step_result = {
                "status": "failed",
                "output": ops_result.get("output", ""),
                "error": ops_result.get("output", "write_file operation failed"),
                "files_changed": ops_result.get("files_changed", []),
            }
            step_started_at = datetime.now(timezone.utc)
        else:
            if ops_result.get("files_changed"):
                emit_live(
                    "INFO",
                    (
                        f"[ORCHESTRATION] Applied {len(ops_result['files_changed'])} "
                        "structured file operation(s)"
                    ),
                    metadata={
                        "phase": "executing",
                        "step_index": step_index + 1,
                        "ops": "write_file",
                        "files_changed": ops_result["files_changed"][:20],
                    },
                )
                # Phase 1 advisory: detect new top-level scaffold dirs created by
                # structured ops. Advisory only — does not block or alter outcomes.
                for _advisory in detect_advisory_nested_scaffold(
                    pre_step_checksum, ops_result["files_changed"]
                ):
                    logger.warning(
                        "[PATH_GUARD] Step %s created new top-level directory %r via "
                        "structured ops that looks like a nested project scaffold: %s "
                        "(advisory — not blocking)",
                        step_index + 1,
                        _advisory.new_top_dir,
                        ", ".join(_advisory.files_written[:6]),
                    )
                    emit_live(
                        "WARN",
                        (
                            f"[PATH_GUARD] Step {step_index + 1} created new top-level "
                            f"directory {_advisory.new_top_dir!r} via structured ops that "
                            f"looks like a nested project scaffold: "
                            f"{', '.join(_advisory.files_written[:6])} "
                            "(advisory — not blocking)"
                        ),
                        metadata={
                            "phase": "executing",
                            "step_index": step_index + 1,
                            "new_top_dir": _advisory.new_top_dir,
                            "files_written": _advisory.files_written[:20],
                            "mode": _advisory.mode,
                            "contract_violation_type": _advisory.contract_violation_type,
                        },
                    )

        structured_created_files = _creation_authorized_files_from_structured_ops(
            step_ops,
            ops_result.get("files_changed", []),
            accepted_path_authority,
        )
        step_started_at = datetime.now(timezone.utc)
        if (
            not ops_result.get("success", False)
            and ops_result.get("failure_category") == "validation_failure"
        ):
            authority_error = ops_result.get("authority_error") or {}
            terminal_message = (
                f"Structured mutation denied before filesystem mutation on step "
                f"{step_index + 1}: {ops_result.get('output', '')}"
            )
            step_result["error"] = terminal_message
            step_record = StepResult(
                step_number=step_index + 1,
                status="failed",
                output=str(ops_result.get("output", ""))[:1000],
                verification_output="",
                files_changed=[],
                created_files=structured_created_files,
                task_execution_id=ctx.task_execution_id,
                workspace_identity=execution_workspace_identity,
                accepted_plan_identity=execution_plan_identity,
                error_message=terminal_message,
                attempt=1,
            )
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = terminal_message
            orchestration_state.record_failure(step_record)
            save_orchestration_checkpoint(
                db, session_id, task_id, prompt, orchestration_state
            )
            _persist_terminal_execution_failure(
                db=db,
                session=session,
                task=task,
                session_task_link=session_task_link,
                task_execution_id=ctx.task_execution_id,
                error_message=terminal_message,
                failure_category="validation_failure",
            )
            try:
                phase_finished_event = append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.PHASE_FINISHED,
                    parent_event_id=(step_started_event or {}).get("event_id"),
                    details={
                        "phase": "executing",
                        "status": "structured_mutation_denied",
                        "step_index": step_index + 1,
                        "failure_category": "validation_failure",
                        "authority_error": authority_error,
                    },
                )
                write_orchestration_state_snapshot(
                    project_dir=orchestration_state.project_dir,
                    session_id=session_id,
                    task_id=task_id,
                    orchestration_state=orchestration_state,
                    trigger="phase_finished",
                    related_event_id=phase_finished_event.get("event_id"),
                )
            except Exception:
                pass
            emit_live(
                "ERROR",
                terminal_message,
                metadata={
                    "phase": "execution",
                    "step_index": step_index + 1,
                    "failure_category": "validation_failure",
                    "authority_identity": accepted_path_authority.authority_identity,
                    "authority_error": authority_error,
                },
            )
            write_project_state_snapshot_fn(db, project, task, session_id)
            return {
                "status": "failed",
                "reason": "execution_mutation_authority_denied",
                "failure_category": "validation_failure",
                "authority_identity": accepted_path_authority.authority_identity,
                "authority_error": authority_error,
                "execution_output": ops_result.get("output", ""),
            }
        if ops_result.get("success", False):
            if any(str(command or "").strip() for command in (step_commands or [])):
                # P41-G2-B boundary B: no step command, verification, or
                # runtime dispatch after a committed operator stop.
                lost_status = _reserve_mutation_authority(db, session_id, task_id)
                if lost_status is not None:
                    return _cancel_for_session_stop(
                        lost_status, f"before step {step_index + 1} commands"
                    )
                local_inspection_result = _execute_read_only_inspection_step(
                    project_dir=orchestration_state.project_dir,
                    commands=step_commands,
                    execution_topology=_execution_topology_for_runtime(runtime_service),
                )
                if local_inspection_result is not None:
                    step_result = local_inspection_result
                else:
                    local_verification_result = _execute_simple_verification_step(
                        project_dir=orchestration_state.project_dir,
                        commands=step_commands,
                        verification_command=verification_command,
                        execution_topology=_execution_topology_for_runtime(
                            runtime_service
                        ),
                        sandbox_context=_sandbox_execution_context(
                            db, ctx, session, session_id, task_id
                        ),
                    )
                    if local_verification_result is not None:
                        step_result = local_verification_result
                    else:
                        local_shell_result = _execute_local_shell_commands_step(
                            project_dir=orchestration_state.project_dir,
                            commands=step_commands,
                            verification_command=verification_command,
                            execution_topology=_execution_topology_for_runtime(
                                runtime_service
                            ),
                        )
                        if local_shell_result is not None:
                            step_result = local_shell_result
                        elif (
                            _execution_topology_for_runtime(runtime_service)
                            is ExecutionTopology.STRUCTURED_ORCHESTRATOR
                        ):
                            return _fail_unsupported_step_commands(
                                db=db,
                                session=session,
                                project=project,
                                task=task,
                                session_task_link=session_task_link,
                                session_id=session_id,
                                task_id=task_id,
                                prompt=prompt,
                                task_execution_id=ctx.task_execution_id,
                                orchestration_state=orchestration_state,
                                step_index=step_index,
                                step_commands=step_commands,
                                emit_live=emit_live,
                                write_project_state_snapshot_fn=(
                                    write_project_state_snapshot_fn
                                ),
                            )
                        else:
                            # GR11: the structured ops are this step's mutation
                            # authority.  Unless a command is itself an explicit
                            # mutation form, the free-form runtime must not
                            # change the workspace after them.
                            post_structured_op_checksum = (
                                compute_workspace_checksum(
                                    orchestration_state.project_dir
                                )
                                if step_ops
                                and not any(
                                    ValidatorService._command_requires_mutation(command)
                                    for command in step_commands
                                )
                                else None
                            )
                            execution_prompt = assemble_execution_prompt(ctx, step)
                            step_timeout_seconds = determine_step_timeout(
                                timeout_seconds=timeout_seconds,
                                total_steps=len(orchestration_state.plan),
                                execution_profile=execution_profile,
                                step_description=step_description,
                                task_prompt=prompt,
                            )
                            dispatch_outcome = dispatch_execution_runtime_step(
                                runtime_service=runtime_service,
                                prompt=execution_prompt,
                                timeout_seconds=step_timeout_seconds,
                                db=db,
                                task_execution_id=ctx.task_execution_id,
                                execution_step=step_index + 1,
                            )
                            step_result = dispatch_outcome.step_result
                            runtime_backend_result = (
                                dispatch_outcome.runtime_backend_result
                            )
                            if runtime_service.reports_context_overflow(step_result):
                                logger.warning(
                                    "[ORCHESTRATION] Execution prompt exceeded context window at step %s; "
                                    "retrying with compact prompt",
                                    step_index + 1,
                                )
                                emit_live(
                                    "WARN",
                                    f"[ORCHESTRATION] Step {step_index + 1} execution prompt exceeded context window; retrying compact",
                                    metadata={
                                        "phase": "executing",
                                        "step_index": step_index + 1,
                                        "compact_retry": True,
                                    },
                                )
                                compact_execution_prompt = assemble_execution_prompt(
                                    ctx, step, compact=True
                                )
                                dispatch_outcome = dispatch_execution_runtime_step(
                                    runtime_service=runtime_service,
                                    prompt=compact_execution_prompt,
                                    timeout_seconds=step_timeout_seconds,
                                    db=db,
                                    task_execution_id=ctx.task_execution_id,
                                    execution_step=step_index + 1,
                                )
                                step_result = dispatch_outcome.step_result
                                runtime_backend_result = (
                                    dispatch_outcome.runtime_backend_result
                                )
                            if post_structured_op_checksum is not None:
                                post_structured_op_mutations = (
                                    detect_post_structured_op_mutations(
                                        orchestration_state.project_dir,
                                        post_structured_op_checksum,
                                    )
                                )
                            # P44-CORE-06: only the runtime's reply may be model
                            # prose. Local channels and structured ops above own
                            # their status; output text never re-labels it.
                            step_result = coerce_execution_step_result(
                                step_result,
                                expected_files=expected_files,
                                extract_structured_text=extract_structured_text,
                            )
            else:
                step_result = {
                    "status": "completed",
                    "output": ops_result.get("output", ""),
                    "verification_output": "",
                    "files_changed": ops_result.get("files_changed", []),
                }
        step_result["created_files"] = list(
            dict.fromkeys(
                [*structured_created_files, *generated_test_paths_for_execution]
            )
        )
        if ops_result.get("files_changed"):
            merged_files_changed = list(
                dict.fromkeys(
                    list(ops_result.get("files_changed") or [])
                    + list(step_result.get("files_changed") or [])
                )
            )
            step_result["files_changed"] = merged_files_changed

        # Agent-initiated HITL: detect sentinel before assessment so the step
        # does not count as failed. The sentinel means "I need operator
        # confirmation before I proceed." We pause the session here; on resume
        # the operator's decision will be in context["human_guidance"] and the
        # agent retries the same step with that guidance.
        hitl_request = _parse_hitl_sentinel(step_result.get("output", ""))
        if hitl_request:
            intervention_type = hitl_request.get("intervention_type", "approval")
            if intervention_type not in {"guidance", "approval", "information"}:
                intervention_type = "approval"
            hitl_prompt = hitl_request.get("prompt") or (
                f"Agent requested {intervention_type} at step {step_index + 1}: "
                f"{step_description}"
            )
            hitl_context = dict(hitl_request.get("context") or {})
            hitl_context.update(
                {"step_index": step_index + 1, "step_description": step_description}
            )
            try:
                from app.services.session.intervention_service import (
                    create_intervention_request,
                )

                create_intervention_request(
                    db,
                    session_id=session_id,
                    project_id=project.id,
                    intervention_type=intervention_type,
                    prompt=hitl_prompt,
                    task_id=task_id,
                    context_snapshot=hitl_context,
                    initiated_by="ai",
                    revoke_running_tasks=False,  # we are the running task — stopping ourselves
                )
                emit_live(
                    "INFO",
                    f"[HITL] Agent requested {intervention_type} at step {step_index + 1}: "
                    f"{hitl_prompt[:200]}",
                    metadata={
                        "phase": "human_intervention",
                        "step_index": step_index + 1,
                        "intervention_type": intervention_type,
                    },
                )
            except Exception as _hitl_exc:
                logger.error(
                    "[HITL] Failed to create intervention request: %s", _hitl_exc
                )
            save_orchestration_checkpoint(
                db, session_id, task_id, prompt, orchestration_state
            )
            db.commit()
            return {
                "status": "awaiting_input",
                "task_id": task_id,
                "session_id": session_id,
                "step_index": step_index,
                "reason": "agent_requested_human_intervention",
            }

        step_debug_attempts = [
            da
            for da in orchestration_state.debug_attempts
            if da.get("attempt") is not None and da.get("step_index", -1) == step_index
        ]
        current_attempt = len(step_debug_attempts) + 1
        max_attempts = MAX_STEP_ATTEMPTS + (
            1 if orchestration_state.relaxed_mode else 0
        )

        # Assessment can launch the declared verification even when commands
        # are empty. Reserve again in case an intervening checkpoint committed.
        lost_status = _reserve_mutation_authority(db, session_id, task_id)
        if lost_status is not None:
            return _cancel_for_session_stop(lost_status, "before step verification")
        assessment = assess_step_execution(
            db=db,
            session_id=session_id,
            task_id=task_id,
            project_dir=orchestration_state.project_dir,
            step=step,
            step_result=step_result,
            step_started_at=step_started_at,
            validation_profile=validation_profile,
            validation_severity=ctx.validation_severity,
            relaxed_mode=orchestration_state.relaxed_mode,
            execution_topology=_execution_topology_for_runtime(runtime_service),
            sandbox_context=_sandbox_execution_context(
                db, ctx, session, session_id, task_id
            ),
            task_execution_id=ctx.task_execution_id,
        )
        step_output = assessment.step_output
        step_status = assessment.step_status
        missing_files = assessment.missing_files
        stub_files = assessment.stub_files
        tool_failures = assessment.tool_failures
        correction_hints = assessment.correction_hints
        step_result["error"] = assessment.error_message
        verification_evidence_ref, verification_evidence_summaries = (
            _persist_step_verification_evidence_records(
                raw_records=step_result.get("_verification_evidence"),
                project=project,
                orchestration_state=orchestration_state,
                task_execution_id=ctx.task_execution_id,
                session_id=session_id,
                task_id=task_id,
                step=step,
                step_index=step_index,
                step_attempt=current_attempt,
            )
        )

        # Audit-on-write: flag files created/modified outside the declared scope
        scope_violations = detect_scope_violations(
            orchestration_state.project_dir,
            expected_files,
            pre_step_checksum,
            accepted_path_authority=accepted_path_authority,
        )
        if scope_violations:
            emit_live(
                "ERROR",
                (
                    f"[WORKSPACE_GUARD] Step {step_index + 1} wrote "
                    f"{len(scope_violations)} file(s) outside accepted authority: "
                    f"{', '.join(scope_violations[:6])}"
                ),
                metadata={
                    "phase": "executing",
                    "step_index": step_index + 1,
                    "scope_violations": scope_violations[:20],
                    "authority_identity": accepted_path_authority.authority_identity,
                    "failure_category": "validation_failure",
                },
            )

        if missing_files:
            emit_live(
                "WARN",
                (
                    f"[ORCHESTRATION] Step {step_index + 1} reported success but "
                    f"did not materialize expected files: {', '.join(missing_files[:6])}"
                ),
                metadata={
                    "phase": "executing",
                    "step_index": step_index + 1,
                    "missing_expected_files": missing_files[:20],
                },
            )

        if stub_files:
            emit_live(
                "WARN",
                (
                    f"[ORCHESTRATION] Step {step_index + 1} created empty/stub files "
                    f"(exist on disk but have no content): {', '.join(stub_files[:6])}"
                ),
                metadata={
                    "phase": "executing",
                    "step_index": step_index + 1,
                    "stub_files": stub_files[:20],
                },
            )

        if tool_failures:
            emit_live(
                "WARN",
                (
                    f"[ORCHESTRATION] Step {step_index + 1} reported success but "
                    "task logs contain tool failures"
                ),
                metadata={
                    "phase": "executing",
                    "step_index": step_index + 1,
                    "tool_failures": tool_failures[:10],
                    "correction_hints": correction_hints[:10],
                    "path_diagnostics": ExecutorService.tool_failure_path_diagnostics(
                        tool_failures[:10], orchestration_state.project_dir
                    ),
                },
            )

        if assessment.validation_verdict:
            record_validation_verdict(
                db,
                session_id,
                task_id,
                orchestration_state,
                assessment.validation_verdict,
                step_number=step_index + 1,
                parent_event_id=(step_started_event or {}).get("event_id"),
            )
            db.commit()
            if (
                not assessment.validation_verdict.accepted
                or assessment.validation_verdict.warning
            ):
                try:
                    maybe_emit_divergence_detected(
                        project_dir=orchestration_state.project_dir,
                        session_id=session_id,
                        task_id=task_id,
                        parent_event_id=(step_started_event or {}).get("event_id"),
                    )
                except Exception:
                    pass
            if assessment.validation_verdict.warning:
                emit_live(
                    "WARN",
                    f"[ORCHESTRATION] Step {step_index + 1} completed with validator warnings",
                    metadata={
                        "phase": "step_validation",
                        "step_index": step_index + 1,
                        "validation_status": assessment.validation_verdict.status,
                        "reasons": assessment.validation_verdict.reasons[:10],
                        "relaxed_mode": orchestration_state.relaxed_mode,
                    },
                )
            elif not assessment.validation_verdict.accepted:
                emit_live(
                    "WARN",
                    f"[ORCHESTRATION] Step {step_index + 1} failed validation after execution",
                    metadata={
                        "phase": "step_validation",
                        "step_index": step_index + 1,
                        "validation_status": assessment.validation_verdict.status,
                        "reasons": assessment.validation_verdict.reasons[:10],
                    },
                )

        if scope_violations or post_structured_op_mutations:
            if scope_violations:
                authority_error = {
                    "code": "observed_path_outside_authority",
                    "message": "Execution mutated a path absent from AcceptedPathAuthority",
                    "paths": scope_violations[:20],
                }
                terminal_message = (
                    f"Execution observed mutation outside accepted authority on step "
                    f"{step_index + 1}: {', '.join(scope_violations[:20])}"
                )
                terminal_status = "observed_scope_violation"
                terminal_reason = "execution_observed_scope_violation"
                observed_paths = scope_violations
            else:
                authority_error = {
                    "code": "runtime_mutation_after_structured_ops",
                    "message": (
                        "Free-form runtime changed the workspace after this "
                        "step's admitted structured operations"
                    ),
                    "paths": post_structured_op_mutations[:20],
                }
                terminal_message = (
                    f"Execution runtime mutated the workspace after the admitted "
                    f"structured operations on step {step_index + 1}: "
                    f"{', '.join(post_structured_op_mutations[:20])}"
                )
                terminal_status = "post_structured_op_mutation"
                terminal_reason = "execution_post_structured_op_mutation"
                observed_paths = post_structured_op_mutations
            observed_files = sorted(
                set(step_result.get("files_changed", []) or []) | set(observed_paths)
            )
            step_result["error"] = terminal_message
            step_record = StepResult(
                step_number=step_index + 1,
                status="failed",
                output=step_output[:1000],
                verification_output=assessment.verification_output,
                files_changed=observed_files,
                created_files=step_result.get("created_files", []),
                task_execution_id=ctx.task_execution_id,
                workspace_identity=execution_workspace_identity,
                accepted_plan_identity=execution_plan_identity,
                error_message=terminal_message,
                attempt=current_attempt,
                verification_evidence_ref=verification_evidence_ref,
            )
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = terminal_message
            orchestration_state.record_failure(step_record)
            save_orchestration_checkpoint(
                db, session_id, task_id, prompt, orchestration_state
            )
            _persist_terminal_execution_failure(
                db=db,
                session=session,
                task=task,
                session_task_link=session_task_link,
                task_execution_id=ctx.task_execution_id,
                error_message=terminal_message,
                failure_category="validation_failure",
            )
            try:
                phase_finished_event = append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.PHASE_FINISHED,
                    parent_event_id=(step_started_event or {}).get("event_id"),
                    details={
                        "phase": "executing",
                        "status": terminal_status,
                        "step_index": step_index + 1,
                        "failure_category": "validation_failure",
                        "authority_identity": accepted_path_authority.authority_identity,
                        "observed_scope_violations": scope_violations[:20],
                        "post_structured_op_mutations": post_structured_op_mutations[
                            :20
                        ],
                        **(
                            {
                                "verification_evidence_ref": verification_evidence_ref,
                                "verification_evidence_records": verification_evidence_summaries,
                            }
                            if verification_evidence_ref
                            else {}
                        ),
                    },
                )
                write_orchestration_state_snapshot(
                    project_dir=orchestration_state.project_dir,
                    session_id=session_id,
                    task_id=task_id,
                    orchestration_state=orchestration_state,
                    trigger="phase_finished",
                    related_event_id=phase_finished_event.get("event_id"),
                )
            except Exception as event_error:
                if verification_evidence_ref:
                    raise VerificationEvidencePersistenceError(
                        "Could not link verification evidence from the failed step event"
                    ) from event_error
                pass
            emit_live(
                "ERROR",
                terminal_message,
                metadata={
                    "phase": "execution",
                    "step_index": step_index + 1,
                    "failure_category": "validation_failure",
                    "authority_identity": accepted_path_authority.authority_identity,
                    "authority_error": authority_error,
                },
            )
            write_project_state_snapshot_fn(db, project, task, session_id)
            return {
                "status": "failed",
                "reason": terminal_reason,
                "failure_category": "validation_failure",
                "authority_identity": accepted_path_authority.authority_identity,
                "authority_error": authority_error,
                "execution_output": step_output,
                "observed_scope_violations": scope_violations,
                "post_structured_op_mutations": post_structured_op_mutations,
            }

        step_record = StepResult(
            step_number=step_index + 1,
            status=step_status,
            output=step_output[:1000],
            verification_output=assessment.verification_output,
            files_changed=step_result.get(
                "files_changed", expected_files if step_ops else []
            ),
            created_files=step_result.get("created_files", []),
            task_execution_id=ctx.task_execution_id,
            workspace_identity=execution_workspace_identity,
            accepted_plan_identity=execution_plan_identity,
            error_message=step_result.get("error", ""),
            attempt=current_attempt,
            verification_evidence_ref=verification_evidence_ref,
        )
        runtime_metadata = (
            runtime_service.get_backend_metadata()
            if runtime_service and hasattr(runtime_service, "get_backend_metadata")
            else {}
        )
        failure_envelope = FailureEnvelope(
            session_id=session_id,
            task_id=task_id,
            phase="debugging",
            step_index=step_index + 1,
            model_id=":".join(
                part
                for part in [
                    str(runtime_metadata.get("backend") or "").strip(),
                    str(runtime_metadata.get("model_family") or "").strip(),
                ]
                if part
            ),
            input={
                "step_description": step_description,
                "commands": list(step_commands or []),
                "verification": verification_command,
                "expected_files": list(expected_files or []),
            },
            output={
                "step_status": step_status,
                "files_changed": list(step_record.files_changed or []),
                "tool_failures": list(assessment.tool_failures or [])[:10],
            },
            stderr="\n".join(
                part
                for part in [
                    step_record.error_message,
                    step_record.verification_output,
                ]
                if part
            )[:1200],
            root_cause=classify_failure_root_cause(
                error_message=step_record.error_message,
                verification_output=step_record.verification_output,
                tool_failures=assessment.tool_failures,
            ),
        )
        debug_feedback_envelope = None
        if step_status == "failed":
            debug_feedback_envelope = build_debug_feedback_envelope(
                task_execution_id=ctx.task_execution_id,
                task_id=task_id,
                step_index=step_index + 1,
                failure_phase=(
                    "step_validation"
                    if assessment.validation_verdict
                    and not assessment.validation_verdict.accepted
                    else "execution"
                ),
                failed_command=(
                    str(verification_command or "").strip()
                    or " && ".join(str(command) for command in (step_commands or []))
                ),
                return_code=step_result.get("returncode"),
                stdout=step_output,
                stderr="\n".join(
                    part
                    for part in [
                        step_record.error_message,
                        step_record.verification_output,
                    ]
                    if part
                ),
                validator_reasons=(
                    assessment.validation_verdict.reasons
                    if assessment.validation_verdict
                    else []
                ),
                changed_files=step_record.files_changed,
                expected_files=expected_files,
                workspace_path=orchestration_state.project_dir,
                verification_refusal=assessment.verification_refusal,
            )
        step_finished_event = None
        try:
            step_finished_details = {
                "step_index": step_index + 1,
                "step_total": len(orchestration_state.plan),
                "status": step_status,
                "error": step_record.error_message[:240],
            }
            if verification_evidence_ref:
                step_finished_details["verification_evidence_ref"] = (
                    verification_evidence_ref
                )
                step_finished_details["verification_evidence_records"] = (
                    verification_evidence_summaries
                )
            runtime_result_payload = step_result.get("_runtime_backend_result") or {}
            if runtime_result_payload.get("runtime_pollution"):
                step_finished_details["runtime_pollution"] = runtime_result_payload[
                    "runtime_pollution"
                ]
            step_finished_event = append_orchestration_event(
                project_dir=control_state_of(orchestration_state),
                session_id=session_id,
                task_id=task_id,
                event_type=EventType.STEP_FINISHED,
                parent_event_id=(step_started_event or {}).get("event_id"),
                details=step_finished_details,
            )
        except Exception as event_error:
            if verification_evidence_ref:
                raise VerificationEvidencePersistenceError(
                    "Could not link verification evidence from the durable step event"
                ) from event_error
            pass

        if step_status == "success":
            # Chain-of-Verification: confirm and surface the actual workspace changes
            cove_changes = summarize_step_changes(
                pre_step_checksum, orchestration_state.project_dir
            )
            if cove_changes:
                emit_live(
                    "INFO",
                    (
                        f"[WORKSPACE_GUARD] CoVe: step {step_index + 1} verified "
                        f"{len(cove_changes)} change(s): {', '.join(cove_changes[:8])}"
                    ),
                    metadata={
                        "phase": "executing",
                        "step_index": step_index + 1,
                        "cove_changes": cove_changes[:20],
                    },
                )
            if plan_revision_count == 0 and _restore_authority_bound_step(
                orchestration_state.plan,
                accepted_plan_snapshot,
                step_index=step_index,
            ):
                task.steps = json.dumps(orchestration_state.plan)
            orchestration_state.record_success(step_record)
            tool_events = [
                event
                for event in (
                    read_orchestration_events(
                        control_state_of(orchestration_state),
                        session_id,
                        task_id,
                    )
                )[-20:]
                if event.get("event_type") == EventType.TOOL_INVOKED
            ]
            try:
                emit_intent_outcome_mismatch(
                    project_dir=orchestration_state.project_dir,
                    session_id=session_id,
                    task_id=task_id,
                    step_index=step_index + 1,
                    step_description=step_description,
                    expected_files=expected_files,
                    actual_files=step_record.files_changed,
                    actual_tool_calls=[
                        str((event.get("details") or {}).get("tool_name") or "")
                        for event in tool_events
                    ],
                    parent_event_id=(step_finished_event or {}).get("event_id"),
                )
            except Exception:
                pass
            save_orchestration_checkpoint(
                db, session_id, task_id, prompt, orchestration_state
            )
            logger.info(
                "[ORCHESTRATION] Step %s completed successfully", step_index + 1
            )
            emit_live(
                "INFO",
                f"[ORCHESTRATION] Step {step_index + 1} completed successfully",
                metadata={"phase": "executing", "step_index": step_index + 1},
            )
            continue

        if step_status == "failed" and assessment.verification_refusal:
            # P44-CORE-01: the verification never started, so no source edit
            # can resolve it. Keep cancellation first, as at every boundary.
            lost_status = _reserve_mutation_authority(db, session_id, task_id)
            if lost_status is not None:
                return _cancel_for_session_stop(
                    lost_status, f"after step {step_index + 1} verification refusal"
                )
            return _fail_verification_not_started(
                db=db,
                session=session,
                project=project,
                task=task,
                session_task_link=session_task_link,
                session_id=session_id,
                task_id=task_id,
                prompt=prompt,
                task_execution_id=ctx.task_execution_id,
                orchestration_state=orchestration_state,
                step_index=step_index,
                step_record=step_record,
                refusal=assessment.verification_refusal,
                emit_live=emit_live,
                restore_workspace_snapshot_if_needed=(
                    restore_workspace_snapshot_if_needed
                ),
                write_project_state_snapshot_fn=write_project_state_snapshot_fn,
            )

        if _is_terminal_verification_only_failure(
            step=step,
            step_result=step_result,
            step_status=step_status,
        ) and not (
            debug_feedback_envelope is not None
            and debug_feedback_envelope.eligible_for_debug_repair
        ):
            terminal_message = (
                f"Verification command failed for standalone execution step "
                f"{step_index + 1}: {step_record.error_message[:500]}"
            )
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = terminal_message
            orchestration_state.record_failure(step_record)
            save_orchestration_checkpoint(
                db, session_id, task_id, prompt, orchestration_state
            )
            _persist_terminal_execution_failure(
                db=db,
                session=session,
                task=task,
                session_task_link=session_task_link,
                task_execution_id=ctx.task_execution_id,
                error_message=terminal_message,
                failure_category="execution_failure",
            )
            try:
                phase_finished_event = append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.PHASE_FINISHED,
                    parent_event_id=(
                        step_finished_event or step_started_event or {}
                    ).get("event_id"),
                    details={
                        "phase": "executing",
                        "status": "verification_failed",
                        "step_index": step_index + 1,
                        "failure_category": "execution_failure",
                        "reason": TerminalReason.VERIFICATION_FAILED,
                    },
                )
                write_orchestration_state_snapshot(
                    project_dir=orchestration_state.project_dir,
                    session_id=session_id,
                    task_id=task_id,
                    orchestration_state=orchestration_state,
                    trigger="phase_finished",
                    related_event_id=phase_finished_event.get("event_id"),
                )
            except Exception:
                pass
            restore_workspace_snapshot_if_needed("standalone verification failed")
            write_project_state_snapshot_fn(db, project, task, session_id)
            return {
                "status": "failed",
                "reason": TerminalReason.VERIFICATION_FAILED,
            }

        extra_context = ""
        if step_status == "failed":
            cleanup_summary = ExecutorService.cleanup_failed_step_artefacts(
                project_dir=orchestration_state.project_dir,
                step=step,
                logger=logger,
                emit_live=emit_live,
            )

            # Surface the cleanup info in the debug prompt so the model knows
            # which files it must re-generate from scratch.
            if cleanup_summary["removed_files"]:
                extra_context = (
                    "\\n\\nNote: the following files were empty/stub after the failed step "
                    "and have been removed so you must regenerate their full content: "
                    + ", ".join(cleanup_summary["removed_files"][:10])
                )

            if scope_violations:
                extra_context += (
                    "\\n\\nNote: these files were written outside the step's declared "
                    "expected_files scope (unexpected side effects to be aware of): "
                    + ", ".join(scope_violations[:10])
                )

        orchestration_state.record_failure(step_record)
        save_orchestration_checkpoint(
            db, session_id, task_id, prompt, orchestration_state
        )

        logger.info(
            "[ORCHESTRATION] Step %s failed, entering DEBUGGING phase",
            step_index + 1,
        )
        emit_live(
            "WARN",
            f"[ORCHESTRATION] Step {step_index + 1} failed, entering DEBUGGING phase",
            metadata={"phase": "debugging", "step_index": step_index + 1},
        )
        debugging_phase_event = None
        try:
            debugging_phase_event = append_orchestration_event(
                project_dir=control_state_of(orchestration_state),
                session_id=session_id,
                task_id=task_id,
                event_type=EventType.PHASE_STARTED,
                parent_event_id=(step_finished_event or step_started_event or {}).get(
                    "event_id"
                ),
                details={
                    "phase": "debugging",
                    "step_index": step_index + 1,
                    "attempt": current_attempt,
                },
            )
        except Exception:
            pass
        try:
            retry_event = append_orchestration_event(
                project_dir=control_state_of(orchestration_state),
                session_id=session_id,
                task_id=task_id,
                event_type=EventType.RETRY_ENTERED,
                parent_event_id=(step_finished_event or step_started_event or {}).get(
                    "event_id"
                ),
                details=attach_failure_envelope(
                    {
                        "step_index": step_index + 1,
                        "attempt": current_attempt,
                        "reason": step_record.error_message[:240],
                    },
                    failure_envelope,
                ),
            )
            write_orchestration_state_snapshot(
                project_dir=orchestration_state.project_dir,
                session_id=session_id,
                task_id=task_id,
                orchestration_state=orchestration_state,
                trigger="retry_entered",
                related_event_id=retry_event.get("event_id"),
            )
            maybe_emit_divergence_detected(
                project_dir=orchestration_state.project_dir,
                session_id=session_id,
                task_id=task_id,
                parent_event_id=retry_event.get("event_id"),
            )
        except Exception:
            pass

        if ExecutorService.is_repeated_tool_path_failure(
            orchestration_state.debug_attempts, step_record.error_message
        ):
            decision = repeated_tool_path_failure_decision(
                step_index=step_index,
                execution_profile=execution_profile,
                validation_profile=validation_profile,
                expected_files=expected_files,
                step=step,
                project_dir=orchestration_state.project_dir,
                error_message=step_record.error_message,
                relaxed_mode=orchestration_state.relaxed_mode,
            )
            if decision.action == "rewrite_step":
                rewritten_step = decision.rewritten_step or step
                orchestration_state.plan[step_index] = rewritten_step
                task.steps = json.dumps(orchestration_state.plan)
                orchestration_state.debug_attempts.append(
                    {
                        "attempt": len(orchestration_state.debug_attempts) + 1,
                        "step_index": step_index,
                        "fix_type": "command_fix",
                        "fix": "Rewrote inspection step into workspace discovery commands after repeated guessed-path failures",
                        "analysis": step_record.error_message[:500],
                        "confidence": "HIGH",
                        "error": step_record.error_message,
                    }
                )
                save_orchestration_checkpoint(
                    db, session_id, task_id, prompt, orchestration_state
                )
                db.commit()
                emit_live(
                    "WARN",
                    f"[ORCHESTRATION] {decision.message}",
                    metadata={
                        "phase": "debugging",
                        "step_index": step_index + 1,
                        "reason": "repeated_tool_path_failure_rewritten_step",
                        "relaxed_mode": orchestration_state.relaxed_mode,
                    },
                )
                continue

            manual_gate_message = decision.message
            logger.warning("[ORCHESTRATION] %s", manual_gate_message)
            emit_live(
                "ERROR",
                f"[ORCHESTRATION] {manual_gate_message}",
                metadata={
                    "phase": "debugging",
                    "step_index": step_index + 1,
                    "manual_review_required": True,
                    "reason": "repeated_tool_path_failure",
                },
            )
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = manual_gate_message
            mark_task_attempt_failed(
                task=task,
                session_task_link=session_task_link,
                task_execution=_get_task_execution(db, ctx.task_execution_id),
                error_message=manual_gate_message,
                completed_at=datetime.now(timezone.utc),
            )
            db.commit()
            try:
                phase_finished_event = append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.PHASE_FINISHED,
                    parent_event_id=(debugging_phase_event or {}).get("event_id"),
                    details={
                        "phase": "debugging",
                        "status": "manual_review_required",
                        "step_index": step_index + 1,
                    },
                )
                write_orchestration_state_snapshot(
                    project_dir=orchestration_state.project_dir,
                    session_id=session_id,
                    task_id=task_id,
                    orchestration_state=orchestration_state,
                    trigger="phase_finished",
                    related_event_id=phase_finished_event.get("event_id"),
                )
            except Exception:
                pass
            mark_session_paused(
                session,
                alert_level="error",
                alert_message=manual_gate_message,
            )
            restore_workspace_snapshot_if_needed("repeated tool/path failures")
            write_project_state_snapshot_fn(db, project, task, session_id)
            return {"status": "failed", "reason": TerminalReason.MANUAL_REVIEW_REQUIRED}

        if (
            step_status == "failed"
            and current_attempt == 1
            and tool_failures
            and ExecutorService.should_short_circuit_to_workspace_discovery(
                tool_failures, orchestration_state.project_dir
            )
        ):
            decision = repeated_tool_path_failure_decision(
                step_index=step_index,
                execution_profile=execution_profile,
                validation_profile=validation_profile,
                expected_files=expected_files,
                step=step,
                project_dir=orchestration_state.project_dir,
                error_message=step_record.error_message,
                relaxed_mode=orchestration_state.relaxed_mode,
            )
            if decision.action == "rewrite_step":
                rewritten_step = decision.rewritten_step or step
                orchestration_state.plan[step_index] = rewritten_step
                task.steps = json.dumps(orchestration_state.plan)
                orchestration_state.debug_attempts.append(
                    {
                        "attempt": len(orchestration_state.debug_attempts) + 1,
                        "step_index": step_index,
                        "fix_type": "command_fix",
                        "fix": "Rewrote inspection step into workspace discovery commands after directory-read tool failure",
                        "analysis": step_record.error_message[:500],
                        "confidence": "HIGH",
                        "error": step_record.error_message,
                    }
                )
                save_orchestration_checkpoint(
                    db, session_id, task_id, prompt, orchestration_state
                )
                db.commit()
                emit_live(
                    "WARN",
                    (
                        f"[ORCHESTRATION] Step {step_index + 1} hit a directory-read "
                        "tool failure and was rewritten into a workspace-discovery step"
                    ),
                    metadata={
                        "phase": "debugging",
                        "step_index": step_index + 1,
                        "reason": "directory_read_failure_rewritten_step",
                    },
                )
                continue

        if (
            current_attempt >= max_attempts
            and not orchestration_state.relaxed_mode
            and ctx.policy_profile.allow_relaxed_mode
        ):
            orchestration_state.relaxed_mode = True
            orchestration_state.debug_attempts.append(
                {
                    "attempt": len(orchestration_state.debug_attempts) + 1,
                    "fix_type": "relaxed_mode",
                    "fix": "Enabled relaxed orchestration mode after repeated step failures",
                    "analysis": step_record.error_message[:500],
                    "confidence": "MEDIUM",
                    "error": step_record.error_message,
                    "step_index": step_index,
                }
            )
            save_orchestration_checkpoint(
                db, session_id, task_id, prompt, orchestration_state
            )
            db.commit()
            emit_live(
                "WARN",
                (
                    f"[ORCHESTRATION] Step {step_index + 1} hit the normal retry limit; "
                    "switching to relaxed mode for one more repair attempt"
                ),
                metadata={
                    "phase": "debugging",
                    "step_index": step_index + 1,
                    "relaxed_mode": True,
                },
            )
            max_attempts = MAX_STEP_ATTEMPTS + 1

        if current_attempt >= max_attempts:
            # Phase 13B-S2.5: bounded execution recovery — attempt before aborting.
            # Build callables that the recovery service uses for LLM, subprocess, and validation.
            _recovery_timeout = 90

            def _recovery_llm_callable(_prompt_text: str) -> str:
                _result = _run_coroutine(
                    runtime_service.execute_task(
                        _prompt_text,
                        timeout_seconds=_recovery_timeout,
                    )
                )
                return extract_structured_text(_result.get("output", ""))

            def _recovery_command_runner(_cmd: str) -> tuple:
                refuse_local_execution("recovery_command_runner")
                try:
                    _proc = subprocess.run(
                        _cmd,
                        shell=True,
                        capture_output=True,
                        text=True,
                        cwd=str(orchestration_state.project_dir),
                        timeout=120,
                    )
                    return _proc.returncode, _proc.stdout, _proc.stderr
                except subprocess.TimeoutExpired:
                    return -1, "", "Recovery rerun timed out"
                except Exception as _exc:
                    return -1, "", f"Recovery rerun error: {_exc}"

            def _recovery_validator_callable(_patch_path: str) -> tuple:
                from app.services.orchestration.recovery.recovery_patch import (
                    post_recovery_step_validation,
                )

                return post_recovery_step_validation(
                    _patch_path,
                    orchestration_state.project_dir,
                    pre_run_baseline(
                        orchestration_state.project_dir, task_id, ctx.task_execution_id
                    ),
                )

            _step_recovery_evidence = build_step_recovery_evidence(
                failure_envelope=failure_envelope,
                debug_feedback_envelope=debug_feedback_envelope,
                step_record=step_record,
                step_output=step_output,
                task_title=getattr(task, "title", "") or "",
                task_prompt=prompt,
            )
            _step_recovery_context = RecoveryContext(
                project_dir=orchestration_state.project_dir,
                session_id=session_id,
                task_id=task_id,
                evidence=_step_recovery_evidence,
                orchestration_state=orchestration_state,
                scope="step",
                step_index=step_index + 1,
                parent_event_id=(debugging_phase_event or {}).get("event_id"),
                llm_callable=_recovery_llm_callable,
                command_runner=_recovery_command_runner,
                validator_callable=_recovery_validator_callable,
            )
            _step_recovery_result = RecoveryStrategyRegistry.execute_recovery(
                context=_step_recovery_context,
            )
            if _step_recovery_result.get("status") == "success":
                # Recovery patched the file, rerun passed, and validator accepted.
                # Use the same success path as normal step completion.
                _recovery_changed = list(step_record.files_changed or [])
                _patch_path = _step_recovery_result.get("patch_path")
                if _patch_path and _patch_path not in _recovery_changed:
                    _recovery_changed.append(_patch_path)
                if plan_revision_count == 0 and _restore_authority_bound_step(
                    orchestration_state.plan,
                    accepted_plan_snapshot,
                    step_index=step_index,
                ):
                    task.steps = json.dumps(orchestration_state.plan)
                orchestration_state.record_success(
                    StepResult(
                        step_number=step_index + 1,
                        status="success",
                        output=_step_recovery_result.get("rerun_stdout", ""),
                        verification_output=_step_recovery_result.get(
                            "rerun_stdout", ""
                        ),
                        files_changed=_recovery_changed,
                        task_execution_id=ctx.task_execution_id,
                        workspace_identity=execution_workspace_identity,
                        accepted_plan_identity=execution_plan_identity,
                        error_message="",
                        attempt=current_attempt,
                    )
                )
                save_orchestration_checkpoint(
                    db, session_id, task_id, prompt, orchestration_state
                )
                db.commit()
                emit_live(
                    "INFO",
                    (
                        f"[ORCHESTRATION] Step {step_index + 1} recovered successfully"
                        f" via patch to {_patch_path or 'unknown'}"
                    ),
                    metadata={
                        "phase": "executing",
                        "step_index": step_index + 1,
                        "recovered": True,
                    },
                )
                continue
            # Existing ABORT path — unchanged:
            emit_live(
                "ERROR",
                f"[ORCHESTRATION] Step {step_index + 1} failed after {current_attempt} attempts, marking as failed",
                metadata={
                    "phase": "debugging",
                    "step_index": step_index + 1,
                    "max_attempts_reached": True,
                },
            )
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = (
                f"Step {step_index + 1} failed after {current_attempt} attempts"
            )
            error_message = (
                f"Step failed after {current_attempt} attempts: "
                f"{step_record.error_message[:500]}"
            )
            mark_task_attempt_failed(
                task=task,
                session_task_link=session_task_link,
                task_execution=_get_task_execution(db, ctx.task_execution_id),
                error_message=error_message,
                completed_at=datetime.now(timezone.utc),
            )
            mark_session_paused(
                session,
                alert_level="error",
                alert_message=error_message[:2000],
            )
            db.commit()
            try:
                phase_finished_event = append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.PHASE_FINISHED,
                    parent_event_id=(debugging_phase_event or {}).get("event_id"),
                    details={
                        "phase": "debugging",
                        "status": "max_attempts_reached",
                        "step_index": step_index + 1,
                    },
                )
                write_orchestration_state_snapshot(
                    project_dir=orchestration_state.project_dir,
                    session_id=session_id,
                    task_id=task_id,
                    orchestration_state=orchestration_state,
                    trigger="phase_finished",
                    related_event_id=phase_finished_event.get("event_id"),
                )
            except Exception:
                pass
            restore_workspace_snapshot_if_needed("max step attempts reached")
            write_project_state_snapshot_fn(db, project, task, session_id)
            return {"status": "failed", "reason": TerminalReason.MAX_ATTEMPTS_REACHED}

        debug_inputs = DebugPromptInputs(
            step_description=step_description + extra_context,
            error_message=step_record.error_message,
            command_output=step_output,
            verification_output=step_record.verification_output,
            attempt_number=current_attempt,
            max_attempts=max_attempts,
            failure_envelope=failure_envelope,
        )
        debug_knowledge_ctx = _retrieve_debug_repair_knowledge(
            ctx, debug_inputs, logger
        )
        task_execution_id = ctx.task_execution_id
        debug_repair_used_ids = set(
            int(item)
            for item in (
                getattr(orchestration_state, "debug_repair_task_execution_ids", [])
                or []
            )
            if str(item).isdigit()
        )
        bounded_debug_repair_allowed = (
            debug_feedback_envelope is not None
            and debug_feedback_envelope.eligible_for_debug_repair
            and task_execution_id is not None
            and int(task_execution_id) not in debug_repair_used_ids
        )
        test_repair_evidence = {
            "accepted_path_authority": accepted_path_authority,
            "accepted_plan": accepted_plan_snapshot,
            "orchestration_state": orchestration_state,
            "current_step_result": step_record,
            "task_execution_id": task_execution_id,
            "task_execution_status": getattr(current_task_execution, "status", None),
            "project_dir": Path(orchestration_state.project_dir),
            "task": task,
        }
        generated_test_paths = (
            derive_bounded_debug_repair_generated_test_paths(**test_repair_evidence)
            if bounded_debug_repair_allowed
            else ()
        )
        # P46C-01-C4: existing test files where only this attempt's own
        # appended text is repairable; every other byte stays protected.
        appended_tests = (
            derive_bounded_debug_repair_appended_tests(**test_repair_evidence)
            if bounded_debug_repair_allowed
            else {}
        )
        repairable_test_paths = (*generated_test_paths, *appended_tests)
        # P46C-05A: the check a source or test repair reruns belongs to the
        # accepted Plan of this attempt, not to the repair answer.
        accepted_step = (
            accepted_plan_snapshot[step_index]
            if plan_revision_count == 0 and step_index < len(accepted_plan_snapshot)
            else accepted_step_snapshot
        )
        accepted_verification = accepted_step_verification(
            accepted_step,
            debug_feedback_envelope,
            is_verification=lambda command: _is_simple_verification_command(
                command, project_dir=Path(orchestration_state.project_dir)
            ),
        )
        debug_source_api_contract_metadata: dict[str, Any] = {
            "source_api_contract_available": False,
            "source_api_contract_included": False,
            "source_api_contract_chars": 0,
            "source_api_contract_compacted": False,
            "source_api_contract_omitted_reason": "not_bounded_debug_repair_prompt",
        }
        if (
            debug_feedback_envelope is not None
            and debug_feedback_envelope.eligible_for_debug_repair
            and task_execution_id is not None
            and int(task_execution_id) in debug_repair_used_ids
        ):
            terminal_message = (
                "Phase 7F debug repair budget exhausted for this TaskExecution"
            )
            emit_live(
                "ERROR",
                f"[ORCHESTRATION] {terminal_message}",
                metadata={
                    "phase": "debugging",
                    "step_index": step_index + 1,
                    "debug_repair_scope": "bounded_execution_debug_repair",
                    "terminal_message_architecture": (
                        "Bounded execution debug repair budget exhausted for this TaskExecution"
                    ),
                    "debug_repair_terminal_reason": TerminalReason.DEBUG_REPAIR_BUDGET_EXHAUSTED,
                    "debug_failure_class": debug_feedback_envelope.failure_class,
                    "task_execution_id": task_execution_id,
                },
            )
            try:
                append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.REPAIR_REJECTED,
                    parent_event_id=(debugging_phase_event or {}).get("event_id"),
                    details={
                        "phase": "execution",
                        "reason": TerminalReason.DEBUG_REPAIR_BUDGET_EXHAUSTED,
                        "debug_repair_scope": "bounded_execution_debug_repair",
                        "terminal_message_architecture": (
                            "Bounded execution debug repair budget exhausted for this TaskExecution"
                        ),
                        "debug_repair_terminal_reason": (
                            TerminalReason.DEBUG_REPAIR_BUDGET_EXHAUSTED
                        ),
                        "debug_repair_attempted": False,
                        "debug_repair_used": True,
                        "debug_failure_class": debug_feedback_envelope.failure_class,
                        "task_execution_id": task_execution_id,
                        "step_index": step_index + 1,
                    },
                )
            except Exception:
                pass
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = terminal_message
            mark_task_attempt_failed(
                task=task,
                session_task_link=session_task_link,
                task_execution=_get_task_execution(db, task_execution_id),
                error_message=terminal_message + f": {step_record.error_message[:500]}",
                completed_at=datetime.now(timezone.utc),
            )
            db.commit()
            restore_workspace_snapshot_if_needed("debug repair budget exhausted")
            write_project_state_snapshot_fn(db, project, task, session_id)
            return {
                "status": "failed",
                "reason": TerminalReason.DEBUG_REPAIR_BUDGET_EXHAUSTED,
            }

        if bounded_debug_repair_allowed:
            _evidence_capsule = collect_workspace_evidence(
                debug_feedback_envelope.failure_class,
                orchestration_state.project_dir,
                failure_context=debug_feedback_envelope.stderr_excerpt,
            )
            persist_debug_feedback_envelope(
                db=db,
                session_id=session_id,
                task_id=task_id,
                session_instance_id=session.instance_id if session else None,
                project_dir=control_state_of(orchestration_state),
                envelope=debug_feedback_envelope,
                parent_event_id=(step_finished_event or step_started_event or {}).get(
                    "event_id"
                ),
                evidence_capsule=_evidence_capsule,
            )
            if _evidence_capsule and not _evidence_capsule.is_empty():
                append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.WORKSPACE_EVIDENCE_COLLECTED,
                    parent_event_id=(
                        step_finished_event or step_started_event or {}
                    ).get("event_id"),
                    details={
                        "phase": "execution",
                        "failure_class": debug_feedback_envelope.failure_class,
                        "evidence_chars_total": _evidence_capsule.total_chars,
                        "evidence_files_inspected": _evidence_capsule.files_inspected,
                        "evidence_matched_lines": _evidence_capsule.matched_line_count,
                        "commands_run": _evidence_capsule.commands_run,
                    },
                )
            diff_repair_fallback_reason = None
            diff_capsule = build_diff_capsule(
                pre_checksum=pre_step_file_snapshot,
                project_dir=orchestration_state.project_dir,
                changed_files=debug_feedback_envelope.changed_files,
                envelope=debug_feedback_envelope,
            )
            if diff_capsule is not None:
                project_dir = Path(orchestration_state.project_dir)
                prior_source_paths = _bounded_debug_repair_prior_source_paths(
                    orchestration_state,
                    step_index,
                )
                candidate_source_paths = list(prior_source_paths)
                current_expected_files = step.get("expected_files") or []
                if isinstance(current_expected_files, (list, tuple, set)):
                    candidate_source_paths.extend(current_expected_files)
                else:
                    candidate_source_paths.append(current_expected_files)
                candidate_source_paths.extend(
                    operation.get("path")
                    for operation in step.get("ops") or []
                    if isinstance(operation, dict)
                    and operation.get("op")
                    in {"write_file", "append_file", "replace_in_file"}
                )
                authorized_source_paths: list[str] = []
                for raw_path in candidate_source_paths:
                    source_path = debug_repair_source_path(raw_path, project_dir)
                    if not source_path or source_path in authorized_source_paths:
                        continue
                    try:
                        declaration = declare(source_path)
                    except PathAuthorityError:
                        continue
                    if (
                        accepted_path_authority is not None
                        and accepted_path_authority.grant_for(declaration) is not None
                    ):
                        authorized_source_paths.append(source_path)

                accepted_operations = _bounded_debug_repair_accepted_operations(
                    orchestration_state, step_index
                )
                source_context, source_context_metadata = (
                    build_bounded_debug_repair_changed_file_context(
                        debug_feedback_envelope,
                        prior_source_paths=authorized_source_paths,
                        allowed_source_paths=authorized_source_paths,
                        allowed_generated_test_paths=repairable_test_paths,
                        appended_test_paths=appended_tests,
                        accepted_operations=accepted_operations,
                    )
                )
                context_paths = list(
                    source_context_metadata.get(
                        "bounded_execution_debug_repair_changed_file_context_paths"
                    )
                    or []
                )
                repair_target_paths = [
                    path
                    for path in context_paths
                    if path in authorized_source_paths or path in repairable_test_paths
                ]
                complete_source_paths = [
                    path
                    for path in source_context_metadata.get(
                        "bounded_execution_debug_repair_changed_file_context_complete_paths"
                    )
                    or []
                    if path in repair_target_paths
                ]
                if repair_target_paths:
                    debug_prompt = build_bounded_diff_repair_prompt(
                        diff_capsule,
                        _evidence_capsule,
                        envelope=debug_feedback_envelope,
                        source_context=source_context,
                        repair_target_paths=repair_target_paths,
                        complete_source_paths=complete_source_paths,
                        authorized_generated_test_paths=repairable_test_paths,
                        appended_tests=appended_tests,
                        prior_source_paths=prior_source_paths,
                        accepted_operations=accepted_operations,
                        source_context_metadata=source_context_metadata,
                        step_owns_verification=accepted_verification is not None,
                    )
                    debug_source_api_contract_metadata.update(
                        {
                            **source_context_metadata,
                            "bounded_execution_debug_repair_changed_file_context_complete_paths": complete_source_paths,
                        }
                    )
                    debug_prompt_mode = DIFF_SCOPED_DEBUG_REPAIR_PROMPT_MODE
                    diff_repair_fallback_reason = None
                else:
                    diff_capsule = None
                    diff_repair_fallback_reason = (
                        "diff_repair_source_context_unavailable"
                    )
            if diff_capsule is None:
                source_edit_context_for_prompt = (
                    _bounded_debug_repair_source_edit_context(
                        step,
                        debug_feedback_envelope,
                    )
                )
                debug_prompt_result = build_bounded_debug_repair_prompt_with_metadata(
                    debug_feedback_envelope,
                    _evidence_capsule,
                    source_edit_context=source_edit_context_for_prompt,
                    prior_source_paths=_bounded_debug_repair_prior_source_paths(
                        orchestration_state,
                        step_index,
                    ),
                    authorized_generated_test_paths=repairable_test_paths,
                    appended_tests=appended_tests,
                    task_description=prompt,
                    accepted_operations=_bounded_debug_repair_accepted_operations(
                        orchestration_state, step_index
                    ),
                    step_owns_verification=accepted_verification is not None,
                )
                debug_prompt = debug_prompt_result.prompt
                debug_source_api_contract_metadata = dict(
                    debug_prompt_result.metadata or {}
                )
                debug_prompt_mode = BOUNDED_DEBUG_REPAIR_PROMPT_MODE
                if not debug_feedback_envelope.changed_files:
                    diff_repair_fallback_reason = (
                        diff_repair_fallback_reason or "no_changed_files"
                    )
                elif debug_feedback_envelope.failure_class not in {
                    "pytest_failure",
                    "runtime_assertion_failure",
                    "syntax_error",
                    "import_error",
                }:
                    diff_repair_fallback_reason = "ineligible_failure_class"
                elif diff_repair_fallback_reason is None:
                    diff_repair_fallback_reason = "diff_capsule_unavailable"
            debug_prompt = _prepend_debug_knowledge_block(
                debug_prompt, debug_knowledge_ctx
            )
            _log_debug_repair_knowledge_usage(ctx, debug_knowledge_ctx, logger)
            save_orchestration_checkpoint(
                db, session_id, task_id, prompt, orchestration_state
            )
            db.commit()
        else:
            diff_capsule = None
            diff_repair_fallback_reason = None
            debug_inputs.knowledge_context = debug_knowledge_ctx
            debug_prompt = assemble_debugging_prompt(ctx, debug_inputs)
            _log_debug_repair_knowledge_usage(ctx, debug_knowledge_ctx, logger)
            debug_prompt_mode = "legacy_debugging"
            if debug_feedback_envelope is not None:
                persist_debug_feedback_envelope(
                    db=db,
                    session_id=session_id,
                    task_id=task_id,
                    session_instance_id=session.instance_id if session else None,
                    project_dir=control_state_of(orchestration_state),
                    envelope=debug_feedback_envelope,
                    parent_event_id=(
                        step_finished_event or step_started_event or {}
                    ).get("event_id"),
                )
                db.commit()

        try:
            append_orchestration_event(
                project_dir=control_state_of(orchestration_state),
                session_id=session_id,
                task_id=task_id,
                event_type=EventType.DEBUG_REPAIR_ATTEMPTED,
                parent_event_id=(debugging_phase_event or {}).get("event_id"),
                details={
                    "phase": "execution",
                    "debug_repair_attempted": True,
                    "debug_repair_used": True,
                    "debug_failure_class": (
                        debug_feedback_envelope.failure_class
                        if debug_feedback_envelope
                        else failure_envelope.root_cause
                    ),
                    "debug_repair_step_count": 1,
                    "task_execution_id": ctx.task_execution_id,
                    "step_index": step_index + 1,
                    "attempt": current_attempt,
                    "allowed": bounded_debug_repair_allowed,
                    "allowed_reason": (
                        "eligible failure class and no prior debug repair for TaskExecution"
                        if bounded_debug_repair_allowed
                        else "Bounded debug repair not eligible or already used for TaskExecution"
                    ),
                    **debug_prompt_mode_alias_details(debug_prompt_mode),
                    "envelope_mode": (
                        "direct_capsule"
                        if (
                            is_diff_scoped_debug_repair_mode(debug_prompt_mode)
                            or is_bounded_debug_repair_mode(debug_prompt_mode)
                        )
                        else "legacy_envelope"
                    ),
                    "compliance_retry_attempted": False,
                    "compliance_retry_succeeded": False,
                    "diff_capsule_primary_file": (
                        diff_capsule.primary_file if diff_capsule else None
                    ),
                    "diff_capsule_line_count": (
                        diff_capsule.diff_line_count if diff_capsule else 0
                    ),
                    "diff_repair_fallback_reason": diff_repair_fallback_reason,
                    "prompt_manifest": _bounded_debug_repair_prompt_manifest(
                        debug_source_api_contract_metadata
                    ),
                    **debug_source_api_contract_metadata,
                },
            )
        except Exception:
            pass

        debug_runtime_kwargs: dict[str, Any] = {}
        debug_repair_runtime = None
        debug_repair_runtime_context = None
        debug_repair_request_ids: list[str] = []
        debug_repair_invocations: dict[str, dict[str, Any]] = {}

        def _ensure_role_owned_debug_repair_runtime():
            nonlocal debug_repair_runtime, debug_repair_runtime_context
            if debug_repair_runtime is not None:
                return debug_repair_runtime
            if getattr(runtime_service, "runtime_configuration", None) is None:
                return None
            from app.services.agents.agent_runtime import (
                BackendRole,
                create_agent_runtime,
            )
            from app.services.execution.workflow_lifecycle import (
                propagate_workflow_identity,
            )

            candidate = create_agent_runtime(
                ctx.db,
                ctx.session_id,
                ctx.task_id,
                role=BackendRole.DEBUG_REPAIR,
            )
            if candidate is runtime_service:
                return None
            for attribute in ("project_id", "task_execution_id"):
                if hasattr(runtime_service, attribute) and hasattr(
                    candidate, attribute
                ):
                    setattr(candidate, attribute, getattr(runtime_service, attribute))
            propagate_workflow_identity(
                runtime_service, candidate, BackendRole.DEBUG_REPAIR
            )
            runtime_context = getattr(runtime_service, "runtime_executor_context", None)
            if runtime_context is not None:
                debug_repair_runtime_context = runtime_context
                if hasattr(candidate, "execution_cwd_override"):
                    candidate.execution_cwd_override = str(
                        runtime_context.runtime_workspace
                    )
            debug_repair_runtime = candidate
            return debug_repair_runtime

        if is_bounded_debug_repair_mode(debug_prompt_mode):
            debug_runtime_kwargs = {
                "diagnostic_label": BOUNDED_DEBUG_REPAIR_DIAGNOSTIC_LABEL,
                "diagnostic_metadata": {
                    "phase": "debugging",
                    **diagnostic_label_alias_details(
                        BOUNDED_DEBUG_REPAIR_DIAGNOSTIC_LABEL
                    ),
                    **debug_prompt_mode_alias_details(debug_prompt_mode),
                    "debug_failure_class": (
                        debug_feedback_envelope.failure_class
                        if debug_feedback_envelope is not None
                        else None
                    ),
                    "step_index": step_index + 1,
                    "task_execution_id": ctx.task_execution_id,
                    "evidence_capsule_used": (
                        _evidence_capsule is not None
                        and not _evidence_capsule.is_empty()
                    ),
                    "evidence_chars_total": (
                        _evidence_capsule.total_chars if _evidence_capsule else 0
                    ),
                    "prompt_manifest": _bounded_debug_repair_prompt_manifest(
                        debug_source_api_contract_metadata
                    ),
                    **debug_source_api_contract_metadata,
                },
            }

            _ensure_role_owned_debug_repair_runtime()
        elif is_diff_scoped_debug_repair_mode(debug_prompt_mode):
            # P43-PRODUCT-07-T1: diff-scoped repair is parsed by the same strict
            # bounded parser, so it uses the same role-owned, tool-less lane and
            # bounded invocation options instead of the Execution agent first.
            _ensure_role_owned_debug_repair_runtime()

        def _invoke_debug_repair(prompt_text: str) -> dict[str, Any]:
            result = None
            try:
                result = _invoke_debug_repair_provider(prompt_text)
                return result
            finally:
                if settings.DEBUG_REPAIR_PROVIDER_RESPONSE_EVIDENCE_CAPTURE:
                    _record_debug_repair_provider_response(result)

        def _record_debug_repair_provider_response(result: Any) -> None:
            # Observability only: never alters the DEBUG result or its flow.
            try:
                request_id = debug_repair_request_ids[-1]
                invocation = debug_repair_invocations.get(request_id) or {}
                append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.DEBUG_REPAIR_PROVIDER_RESPONSE,
                    parent_event_id=(debugging_phase_event or {}).get("event_id"),
                    details=debug_repair_provider_response_details(
                        evidence_path=invocation.get("evidence_path"),
                        invocation_path=str(invocation.get("path") or "unknown"),
                        result=result,
                        identity={
                            "project_id": getattr(project, "id", None),
                            "task_id": task_id,
                            "session_id": session_id,
                            "task_execution_id": ctx.task_execution_id,
                            "debug_repair_request_id": request_id,
                            "debug_repair_invocation_index": len(
                                debug_repair_request_ids
                            ),
                            "step_index": step_index + 1,
                            "attempt": current_attempt,
                        },
                    ),
                )
            except Exception:
                pass

        def _invoke_debug_repair_provider(prompt_text: str) -> dict[str, Any]:
            request_id = str(uuid.uuid4())
            debug_repair_request_ids.append(request_id)
            if is_bounded_debug_repair_mode(debug_prompt_mode):
                diagnostic_metadata = debug_runtime_kwargs.setdefault(
                    "diagnostic_metadata", {}
                )
                diagnostic_metadata["debug_repair_request_id"] = request_id

            def _annotate(result: Any) -> dict[str, Any]:
                annotated = dict(result or {})
                annotated["_debug_repair_request_id"] = request_id
                return annotated

            if debug_repair_runtime is None:
                debug_repair_invocations[request_id] = {"path": "primary_runtime"}
                primary_error: Exception | None = None
                try:
                    result = _run_coroutine(
                        runtime_service.execute_task(
                            prompt_text,
                            timeout_seconds=DEBUG_TIMEOUT_SECONDS,
                            **debug_runtime_kwargs,
                        )
                    )
                except Exception as exc:
                    primary_error = exc
                    result = {}
                result = _annotate(result)
                primary_output = str(result.get("output") or "").strip()
                needs_role_fallback = bool(
                    primary_error
                    or not primary_output
                    or result.get("error")
                    or result.get("status") == "failed"
                )
                if needs_role_fallback:
                    try:
                        fallback_runtime = _ensure_role_owned_debug_repair_runtime()
                    except Exception:
                        fallback_runtime = None
                    if fallback_runtime is not None:
                        fallback_bound = False
                        if (
                            fallback_runtime is not runtime_service
                            and debug_repair_runtime_context is not None
                            and hasattr(fallback_runtime, "bind_runtime_workspace")
                        ):
                            fallback_runtime.bind_runtime_workspace(
                                debug_repair_runtime_context
                            )
                            fallback_bound = True
                        try:
                            fallback_result = _annotate(
                                _run_coroutine(
                                    fallback_runtime.execute_task(
                                        prompt_text,
                                        timeout_seconds=DEBUG_TIMEOUT_SECONDS,
                                        **debug_runtime_kwargs,
                                    )
                                )
                            )
                            diagnostics = dict(fallback_result.get("diagnostics") or {})
                            diagnostics["repair_runtime_fallback"] = True
                            fallback_result["diagnostics"] = diagnostics
                            return fallback_result
                        except Exception:
                            if primary_error is None:
                                raise
                        finally:
                            if fallback_bound and hasattr(
                                fallback_runtime,
                                "release_runtime_workspace_binding",
                            ):
                                fallback_runtime.release_runtime_workspace_binding()
                if primary_error is not None:
                    raise primary_error
                return result
            # P42-V18-B: replace_in_file.old must be copied exactly from the
            # source excerpts in this prompt, so newlines and indentation stay.
            optimized_prompt = optimize_prompt(
                prompt_text, max_tokens=25000, preserve_whitespace=True
            )
            evidence_options = debug_repair_evidence_options(
                debug_repair_runtime,
                task_execution_id=ctx.task_execution_id,
                request_id=request_id,
            )
            debug_repair_invocations[request_id] = {
                "path": "role_owned_runtime",
                "evidence_path": evidence_options.get(
                    "provider_response_evidence_path"
                ),
            }
            options = RuntimeInvocationOptions(
                timeout_seconds=float(DEBUG_TIMEOUT_SECONDS),
                max_output_tokens=2048,
                temperature=0.0,
                reasoning_enabled=(not settings.DEBUG_REPAIR_DISABLE_THINKING),
                stream=False,
                **evidence_options,
            )
            return _annotate(
                _run_coroutine(
                    _invoke_role_owned_debug_repair(
                        debug_repair_runtime,
                        optimized_prompt,
                        options,
                    )
                )
            )

        async def _invoke_role_owned_debug_repair(runtime, prompt_text, options):
            diagnostic_metadata = dict(
                debug_runtime_kwargs.get("diagnostic_metadata") or {}
            )
            diagnostic_metadata.update(
                {
                    "architecture_lane": "debug_repair",
                    "invocation_kind": "debug_repair",
                    "timeout_boundary": "debug_repair_runtime",
                }
            )
            runtime_bound = False
            if debug_repair_runtime_context is not None and hasattr(
                runtime, "bind_runtime_workspace"
            ):
                runtime.bind_runtime_workspace(debug_repair_runtime_context)
                runtime_bound = True
            try:
                result = await runtime.invoke_prompt(
                    prompt_text,
                    timeout_seconds=DEBUG_TIMEOUT_SECONDS,
                    source_brain="local",
                    session_prefix="debug-repair",
                    no_output_timeout_seconds=DEBUG_TIMEOUT_SECONDS,
                    invocation_options=options,
                )
            except Exception as exc:
                existing = getattr(exc, "runtime_diagnostics", None)
                diagnostics = dict(existing) if isinstance(existing, dict) else {}
                diagnostics.update(diagnostic_metadata)
                exc.runtime_diagnostics = diagnostics  # type: ignore[attr-defined]
                raise
            else:
                result = dict(result or {})
                diagnostics = result.get("diagnostics")
                if not isinstance(diagnostics, dict):
                    diagnostics = {}
                diagnostics.update(diagnostic_metadata)
                result["diagnostics"] = diagnostics
                return result
            finally:
                if runtime_bound and hasattr(
                    runtime, "release_runtime_workspace_binding"
                ):
                    runtime.release_runtime_workspace_binding()

        try:
            debug_result = _invoke_debug_repair(debug_prompt)
            debug_provider_response = debug_result
        except Exception as debug_error:
            _mark_bounded_debug_repair_timeout_if_applicable(
                debug_error,
                debug_prompt_mode=debug_prompt_mode,
                debug_failure_class=(
                    debug_feedback_envelope.failure_class
                    if debug_feedback_envelope is not None
                    else None
                ),
            )
            raise

        if debug_result.get("error") == "Context window exceeded":
            logger.warning(
                "[ORCHESTRATION] Debug prompt exceeded context window at step %s; "
                "retrying with compact prompt",
                step_index + 1,
            )
            emit_live(
                "WARN",
                f"[ORCHESTRATION] Debug prompt exceeded context window; retrying compact for step {step_index + 1}",
                metadata={
                    "phase": "debugging",
                    "step_index": step_index + 1,
                    "compact_retry": True,
                },
            )
            compact_debug_prompt = assemble_debugging_prompt(
                ctx,
                DebugPromptInputs(
                    step_description=step_description,
                    error_message=step_record.error_message,
                    command_output=step_output,
                    verification_output=step_record.verification_output,
                    attempt_number=current_attempt,
                    max_attempts=max_attempts,
                    compact=True,
                    failure_envelope=failure_envelope,
                    knowledge_context=debug_knowledge_ctx,
                ),
            )
            debug_result = _invoke_debug_repair(compact_debug_prompt)
            debug_provider_response = debug_result

        # Remove debug artifacts the agent may have written to disk.
        for _artifact in ("debug_report.json", "analysis.json", "debug_analysis.json"):
            _artifact_path = orchestration_state.project_dir / _artifact
            if _artifact_path.exists() and _artifact_path.is_file():
                _artifact_path.unlink(missing_ok=True)
                logger.info("[ORCHESTRATION] Removed debug artifact: %s", _artifact)

        try:
            if bounded_debug_repair_allowed:
                repair_output = extract_structured_text(
                    debug_result.get("output", "{}")
                )
                final_repair_output = repair_output
                compliance_retry_attempted = False
                compliance_retry_succeeded = False
                source_edit_context = is_bounded_debug_repair_mode(
                    debug_prompt_mode
                ) and _bounded_debug_repair_source_edit_context(
                    step, debug_feedback_envelope
                )
                normalization_result = parse_bounded_debug_repair_output_strict(
                    repair_output,
                    envelope=debug_feedback_envelope,
                    source_edit_context=source_edit_context,
                    authorized_generated_test_paths=repairable_test_paths,
                    accepted_verification=accepted_verification,
                )
                success = normalization_result.payload is not None
                debug_data = normalization_result.payload
                strategy_info = "strict_bounded_debug_repair_json"
                try:
                    parsed_repair = json.loads(repair_output)
                except (TypeError, json.JSONDecodeError):
                    parsed_repair = None
                if success and (debug_data or {}).get("fix_type") == "ops_fix":
                    # Phase 40C-2: a recognized source op still needs the
                    # accepted plan's grant and, for a whole-file rewrite, the
                    # file's complete current content in this repair prompt.
                    ops_authority_rejection = bounded_debug_repair_ops_authority_rejection(
                        debug_data.get("ops"),
                        authority=accepted_path_authority,
                        project_dir=Path(orchestration_state.project_dir),
                        complete_source_paths=debug_source_api_contract_metadata.get(
                            "bounded_execution_debug_repair_changed_file_context_complete_paths"
                        )
                        or (),
                        generated_test_paths=generated_test_paths,
                        appended_test_paths=appended_tests,
                    ) or bounded_debug_repair_effect_rejection(
                        debug_data.get("ops"),
                        project_dir=Path(orchestration_state.project_dir),
                        appended_tests=appended_tests,
                    )
                    if ops_authority_rejection:
                        normalization_result = _debug_repair_normalization_rejected(
                            parsed_repair, ops_authority_rejection
                        )
                        success = False
                        debug_data = None
                if success and debug_data is not None:
                    route_rejection = bounded_debug_repair_route_rejection(
                        debug_data, project_dir=Path(orchestration_state.project_dir)
                    )
                    if route_rejection:
                        normalization_result = _debug_repair_normalization_rejected(
                            parsed_repair, route_rejection
                        )
                        success = False
                        debug_data = None
                if debug_repair_request_ids:
                    record_debug_repair_evidence(
                        (
                            debug_repair_invocations.get(debug_repair_request_ids[-1])
                            or {}
                        ).get("evidence_path"),
                        "parse",
                        {
                            "status": "accepted" if success else "rejected",
                            "strategy": strategy_info,
                            "rejection_reason": normalization_result.rejection_reason,
                            "parsed_shape": normalization_result.parsed_shape,
                            "fix_type": (debug_data or {}).get("fix_type"),
                            "repair_output_sha256": hashlib.sha256(
                                str(final_repair_output or "").encode("utf-8")
                            ).hexdigest(),
                        },
                    )
                if not success or debug_data is None:
                    debug_repair_rejection_reason = (
                        normalization_result.rejection_reason
                    )
                    debug_repair_parsed_shape = normalization_result.parsed_shape
                    if (
                        bounded_debug_repair_allowed
                        and task_execution_id is not None
                        and not _is_weak_completion_verifier_failure(
                            debug_feedback_envelope
                        )
                    ):
                        orchestration_state.debug_repair_task_execution_ids = sorted(
                            {*debug_repair_used_ids, int(task_execution_id)}
                        )
                    debug_repair_raw_output_excerpt = _debug_repair_output_excerpt(
                        final_repair_output
                    )
                    debug_repair_observability = (
                        build_bounded_debug_repair_observability(
                            request_id=(
                                debug_repair_request_ids[-1]
                                if debug_repair_request_ids
                                else None
                            ),
                            provider_response=debug_provider_response,
                            normalized_response=final_repair_output,
                            parsed_data=parsed_repair,
                            parsed_shape=debug_repair_parsed_shape,
                            parser_branch=str(strategy_info or "unknown"),
                            rejection_reason=debug_repair_rejection_reason,
                            exception_type="ValueError",
                            workspace_mutated=False,
                        )
                    )
                    append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.REPAIR_REJECTED,
                        parent_event_id=(debugging_phase_event or {}).get("event_id"),
                        details={
                            "phase": "execution",
                            "reason": BOUNDED_DEBUG_REPAIR_OUTPUT_INVALID_REASON,
                            "reason_architecture": (
                                BOUNDED_DEBUG_REPAIR_OUTPUT_INVALID_REASON
                            ),
                            "debug_repair_terminal_reason": (
                                "invalid_debug_repair_output"
                            ),
                            "debug_repair_attempted": True,
                            "debug_repair_used": True,
                            "debug_failure_class": (
                                debug_feedback_envelope.failure_class
                                if debug_feedback_envelope
                                else None
                            ),
                            "task_execution_id": ctx.task_execution_id,
                            "strategy": strategy_info,
                            "compliance_retry_attempted": (compliance_retry_attempted),
                            "compliance_retry_succeeded": (compliance_retry_succeeded),
                            "debug_repair_rejection_reason": debug_repair_rejection_reason,
                            "debug_repair_parsed_shape": debug_repair_parsed_shape,
                            "debug_repair_raw_output_excerpt": debug_repair_raw_output_excerpt,
                            "debug_repair_request_ids": list(debug_repair_request_ids),
                            **debug_repair_observability,
                            "repair_output_sha256": hashlib.sha256(
                                str(final_repair_output or "").encode("utf-8")
                            ).hexdigest(),
                            **_bounded_debug_repair_rejection_alias_details(
                                rejection_reason=debug_repair_rejection_reason,
                                parsed_shape=debug_repair_parsed_shape,
                                raw_output_excerpt=debug_repair_raw_output_excerpt,
                            ),
                        },
                    )
                    raise ValueError(
                        "Invalid bounded debug repair output: "
                        + str(
                            debug_repair_rejection_reason
                            or strategy_info
                            or "bounded_repair_contract_rejected"
                        )
                    )
            else:
                success, debug_data, strategy_info = coerce_debug_step_result(
                    debug_result,
                    error_message=step_record.error_message,
                    step=step,
                    extract_structured_text=extract_structured_text,
                )
                if not success:
                    raise ValueError(f"Failed to parse debug result: {strategy_info}")
                if debug_data.get("fix_type") == "ops_fix" and accepted_verification:
                    debug_data["verification"] = accepted_verification

            fix_type = debug_data.get("fix_type", "code_fix")
            logger.info("[DEBUG-PARSE] Using strategy: %s", strategy_info)

            if fix_type in {"code_fix", "command_fix", "ops_fix"}:
                command_authority_rejection = bounded_debug_repair_command_authority_rejection(
                    debug_data,
                    accepted_step_snapshot,
                    command_is_admitted=lambda command: _debug_repair_command_is_admitted(
                        command, orchestration_state.project_dir
                    ),
                )
                if command_authority_rejection:
                    logger.warning(
                        "[ORCHESTRATION] Rejecting DEBUG repair command not admitted by the accepted step or local executor: %s",
                        command_authority_rejection,
                    )
                    try:
                        append_orchestration_event(
                            project_dir=control_state_of(orchestration_state),
                            session_id=session_id,
                            task_id=task_id,
                            event_type=EventType.REPAIR_REJECTED,
                            parent_event_id=(debugging_phase_event or {}).get(
                                "event_id"
                            ),
                            details={
                                "phase": "execution",
                                "reason": "debug_repair_command_not_authorized",
                                "reason_architecture": (
                                    "debug_repair_command_not_authorized"
                                ),
                                "debug_repair_terminal_reason": (
                                    "unapproved_execution_command"
                                ),
                                "debug_repair_rejection_reason": (
                                    command_authority_rejection
                                ),
                                "debug_repair_request_ids": list(
                                    debug_repair_request_ids
                                ),
                                "debug_repair_raw_output_excerpt": (
                                    _debug_repair_output_excerpt(
                                        debug_result.get("output", "")
                                    )
                                ),
                                "accepted_step_command_count": len(
                                    accepted_step_snapshot.get("commands", [])
                                    if isinstance(
                                        accepted_step_snapshot.get("commands"),
                                        list,
                                    )
                                    else []
                                ),
                            },
                        )
                    except Exception:
                        pass
                    raise ValueError(command_authority_rejection)

            if (
                bounded_debug_repair_allowed
                and _is_low_value_weak_verifier_command_fix(
                    debug_feedback_envelope, debug_data
                )
            ):
                reason = "weak_verifier_command_fix_rejected"
                logger.warning(
                    "[ORCHESTRATION] Rejecting low-value command_fix for weak verifier failure before preserving semantic debug budget"
                )
                emit_live(
                    "WARN",
                    "[ORCHESTRATION] Ignored low-value verifier-only debug repair and preserved semantic debug budget",
                    metadata={
                        "phase": "debugging",
                        "step_index": step_index + 1,
                        "reason": reason,
                        "fix_type": fix_type,
                    },
                )
                try:
                    append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.REPAIR_REJECTED,
                        parent_event_id=(debugging_phase_event or {}).get("event_id"),
                        details={
                            "phase": "execution",
                            "reason": reason,
                            "debug_repair_attempted": True,
                            "debug_repair_used": False,
                            "debug_failure_class": (
                                debug_feedback_envelope.failure_class
                                if debug_feedback_envelope
                                else None
                            ),
                            "task_execution_id": ctx.task_execution_id,
                            "step_index": step_index + 1,
                            "fix_type": fix_type,
                        },
                    )
                except Exception:
                    pass
                if plan_revision_count == 0 and _restore_authority_bound_step(
                    orchestration_state.plan,
                    accepted_plan_snapshot,
                    step_index=step_index,
                ):
                    task.steps = json.dumps(orchestration_state.plan)
                orchestration_state.record_success(
                    StepResult(
                        step_number=step_index + 1,
                        status="success",
                        output=step_record.output,
                        verification_output=step_record.verification_output,
                        files_changed=step_record.files_changed,
                        created_files=step_record.created_files,
                        task_execution_id=ctx.task_execution_id,
                        workspace_identity=execution_workspace_identity,
                        accepted_plan_identity=execution_plan_identity,
                        error_message="",
                        attempt=current_attempt,
                    )
                )
                save_orchestration_checkpoint(
                    db, session_id, task_id, prompt, orchestration_state
                )
                db.commit()
                try:
                    phase_finished_event = append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.PHASE_FINISHED,
                        parent_event_id=(debugging_phase_event or {}).get("event_id"),
                        details={
                            "phase": "debugging",
                            "status": "skipped_weak_verifier_repair",
                            "step_index": step_index + 1,
                            "fix_type": fix_type,
                        },
                    )
                    write_orchestration_state_snapshot(
                        project_dir=orchestration_state.project_dir,
                        session_id=session_id,
                        task_id=task_id,
                        orchestration_state=orchestration_state,
                        trigger="phase_finished",
                        related_event_id=phase_finished_event.get("event_id"),
                    )
                except Exception:
                    pass
                continue

            if bounded_debug_repair_allowed and fix_type == "ops_fix":
                stale_replace_issues = _bounded_debug_repair_stale_replace_issues(
                    debug_data.get("ops"), Path(orchestration_state.project_dir)
                )
                if stale_replace_issues:
                    correction_prompt = (
                        _build_bounded_debug_repair_stale_replace_correction_prompt(
                            debug_data=debug_data,
                            stale_issues=stale_replace_issues,
                            step_owns_verification=accepted_verification is not None,
                        )
                    )
                    emit_live(
                        "WARN",
                        "[ORCHESTRATION] Bounded debug repair ops_fix contained stale replace_in_file old text; requesting one bounded correction",
                        metadata={
                            "phase": "debugging",
                            "step_index": step_index + 1,
                            "reason": BOUNDED_DEBUG_REPAIR_OPS_FIX_STALE_REPLACE_REASON,
                            "reason_architecture": (
                                BOUNDED_DEBUG_REPAIR_OPS_FIX_STALE_REPLACE_REASON
                            ),
                            "stale_replace_targets": [
                                issue.get("path") for issue in stale_replace_issues[:10]
                            ],
                        },
                    )
                    # P42-V17-N: correction generation is observational. It runs
                    # only on the role-owned, tool-less DEBUG_REPAIR runtime (no
                    # Execution-runtime fallback), and the targets it describes
                    # must be unchanged when its answer returns.
                    correction_project_dir = Path(orchestration_state.project_dir)
                    correction_guard_before = bounded_debug_repair_target_identities(
                        correction_project_dir,
                        bounded_debug_repair_correction_guard_paths(
                            debug_data, stale_replace_issues
                        ),
                    )
                    try:
                        correction_runtime = _ensure_role_owned_debug_repair_runtime()
                    except Exception:
                        correction_runtime = None
                    correction_refusal = (
                        bounded_debug_repair_correction_runtime_refusal(
                            correction_runtime
                        )
                    )
                    if (
                        correction_refusal is None
                        and bounded_debug_repair_target_guard_failures(
                            correction_guard_before
                        )
                    ):
                        correction_refusal = "correction_target_unobservable"
                    correction_guard_failures: list[str] = []
                    correction_output = ""
                    correction_success, correction_parsed, correction_strategy = (
                        False,
                        None,
                        None,
                    )
                    if correction_refusal is None:
                        base_diagnostic_metadata = debug_runtime_kwargs.get(
                            "diagnostic_metadata"
                        )
                        if base_diagnostic_metadata:
                            debug_runtime_kwargs["diagnostic_metadata"] = {
                                **base_diagnostic_metadata,
                                "bounded_execution_debug_repair_ops_fix_correction": True,
                                "stale_replace_targets": [
                                    issue.get("path")
                                    for issue in stale_replace_issues[:10]
                                ],
                            }
                        try:
                            correction_result = _invoke_debug_repair(correction_prompt)
                        finally:
                            if base_diagnostic_metadata:
                                debug_runtime_kwargs["diagnostic_metadata"] = (
                                    base_diagnostic_metadata
                                )
                        correction_guard_failures = (
                            bounded_debug_repair_target_guard_failures(
                                correction_guard_before,
                                bounded_debug_repair_target_identities(
                                    correction_project_dir,
                                    list(correction_guard_before),
                                ),
                            )
                        )
                        correction_output = extract_structured_text(
                            correction_result.get("output", "{}")
                        )
                        if not correction_guard_failures:
                            (
                                correction_success,
                                correction_parsed,
                                correction_strategy,
                            ) = error_handler.attempt_json_parsing(
                                correction_output,
                                context=BOUNDED_DEBUG_REPAIR_STALE_REPLACE_CORRECTION_CONTEXT,
                            )
                    correction_normalized = (
                        normalize_bounded_debug_repair_payload_detailed(
                            correction_parsed,
                            envelope=debug_feedback_envelope,
                            source_edit_context=True,
                            authorized_generated_test_paths=repairable_test_paths,
                            accepted_verification=accepted_verification,
                        )
                        if correction_success
                        else None
                    )
                    corrected_debug_data = (
                        correction_normalized.payload
                        if correction_normalized is not None
                        else None
                    )
                    corrected_stale_issues = (
                        _bounded_debug_repair_stale_replace_issues(
                            corrected_debug_data.get("ops"),
                            Path(orchestration_state.project_dir),
                        )
                        if corrected_debug_data
                        and corrected_debug_data.get("fix_type") == "ops_fix"
                        else []
                    )
                    correction_rejection_reason = None
                    if correction_refusal:
                        correction_rejection_reason = correction_refusal
                    elif correction_guard_failures:
                        correction_rejection_reason = "correction_target_mutated"
                    elif not correction_success:
                        correction_rejection_reason = "json_parse_failed"
                    elif corrected_debug_data is None:
                        correction_rejection_reason = (
                            correction_normalized.rejection_reason
                            if correction_normalized is not None
                            else "unsupported_shape"
                        )
                    elif corrected_debug_data.get("fix_type") != "ops_fix":
                        correction_rejection_reason = "non_ops_fix_correction"
                    elif _debug_ops_have_placeholder_content(
                        corrected_debug_data.get("ops"),
                        project_dir=orchestration_state.project_dir,
                        change_set=pre_run_baseline(
                            orchestration_state.project_dir,
                            task_id,
                            ctx.task_execution_id,
                        ),
                    ):
                        correction_rejection_reason = "placeholder_debug_ops_rejected"
                    elif corrected_stale_issues:
                        correction_rejection_reason = "stale_replace_after_correction"
                    else:
                        correction_rejection_reason = (
                            bounded_debug_repair_effect_rejection(
                                corrected_debug_data.get("ops"),
                                project_dir=correction_project_dir,
                                appended_tests=appended_tests,
                            )
                        )

                    if correction_rejection_reason:
                        correction_raw_output_excerpt = _debug_repair_output_excerpt(
                            correction_output
                        )
                        correction_parsed_shape = (
                            correction_normalized.parsed_shape
                            if correction_normalized is not None
                            else None
                        )
                        if task_execution_id is not None:
                            orchestration_state.debug_repair_task_execution_ids = (
                                sorted({*debug_repair_used_ids, int(task_execution_id)})
                            )
                        try:
                            append_orchestration_event(
                                project_dir=control_state_of(orchestration_state),
                                session_id=session_id,
                                task_id=task_id,
                                event_type=EventType.REPAIR_REJECTED,
                                parent_event_id=(debugging_phase_event or {}).get(
                                    "event_id"
                                ),
                                details={
                                    "phase": "execution",
                                    "reason": (
                                        BOUNDED_DEBUG_REPAIR_OPS_FIX_STALE_REPLACE_REASON
                                    ),
                                    "reason_architecture": (
                                        BOUNDED_DEBUG_REPAIR_OPS_FIX_STALE_REPLACE_REASON
                                    ),
                                    "debug_repair_terminal_reason": (
                                        BOUNDED_DEBUG_REPAIR_OPS_FIX_STALE_REPLACE_REASON
                                    ),
                                    "debug_repair_terminal_reason_architecture": (
                                        BOUNDED_DEBUG_REPAIR_OPS_FIX_STALE_REPLACE_REASON
                                    ),
                                    "debug_repair_attempted": True,
                                    "debug_repair_used": True,
                                    "debug_failure_class": (
                                        debug_feedback_envelope.failure_class
                                        if debug_feedback_envelope
                                        else None
                                    ),
                                    "task_execution_id": ctx.task_execution_id,
                                    "step_index": step_index + 1,
                                    "debug_repair_rejection_reason": (
                                        correction_rejection_reason
                                    ),
                                    "debug_repair_parsed_shape": correction_parsed_shape,
                                    "debug_repair_raw_output_excerpt": (
                                        correction_raw_output_excerpt
                                    ),
                                    **_bounded_debug_repair_rejection_alias_details(
                                        rejection_reason=correction_rejection_reason,
                                        parsed_shape=correction_parsed_shape,
                                        raw_output_excerpt=correction_raw_output_excerpt,
                                    ),
                                    "stale_replace_targets": [
                                        issue.get("path")
                                        for issue in stale_replace_issues[:10]
                                    ],
                                    "correction_strategy": correction_strategy,
                                    "correction_target_guard_failures": (
                                        correction_guard_failures[:10]
                                    ),
                                },
                            )
                        except Exception:
                            pass
                        raise ValueError(
                            "Bounded debug repair ops_fix stale replace correction failed: "
                            f"{correction_rejection_reason}"
                        )

                    debug_data = corrected_debug_data
                    fix_type = "ops_fix"

            if (
                bounded_debug_repair_allowed
                and task_execution_id is not None
                and (
                    not _is_weak_completion_verifier_failure(debug_feedback_envelope)
                    or _debug_repair_materially_changes_source_or_tests(debug_data)
                )
            ):
                orchestration_state.debug_repair_task_execution_ids = sorted(
                    {*debug_repair_used_ids, int(task_execution_id)}
                )

            if bounded_debug_repair_allowed and debug_data is not None:
                try:
                    append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.REPAIR_GENERATED,
                        parent_event_id=(debugging_phase_event or {}).get("event_id"),
                        details={
                            "phase": "execution",
                            "task_execution_id": ctx.task_execution_id,
                            "step_index": step_index + 1,
                            **_bounded_debug_repair_output_observability(
                                final_repair_output,
                                debug_data,
                            ),
                        },
                    )
                except Exception:
                    pass

            max_plan_revisions = ctx.policy_profile.max_plan_revisions
            if fix_type == "revise_plan" and plan_revision_count >= max_plan_revisions:
                logger.warning(
                    "[ORCHESTRATION] Plan revision cap (%d) reached; aborting instead of re-planning",
                    max_plan_revisions,
                )
                emit_live(
                    "ERROR",
                    f"[ORCHESTRATION] Plan revision cap ({max_plan_revisions}) reached; aborting",
                    metadata={
                        "phase": OrchestrationPhase.PLAN_REVISION,
                        "step_index": step_index + 1,
                    },
                )
                orchestration_state.status = OrchestrationStatus.ABORTED
                orchestration_state.abort_reason = f"Plan revision cap ({max_plan_revisions}) reached after step {step_index + 1}"
                mark_task_attempt_failed(
                    task=task,
                    session_task_link=session_task_link,
                    task_execution=_get_task_execution(db, task_execution_id),
                    error_message=orchestration_state.abort_reason,
                    completed_at=datetime.now(timezone.utc),
                )
                db.commit()
                restore_workspace_snapshot_if_needed("max step attempts reached")
                write_project_state_snapshot_fn(db, project, task, session_id)
                return {
                    "status": "failed",
                    "reason": TerminalReason.PLAN_REVISION_CAP_REACHED,
                }

            if fix_type == "revise_plan":
                plan_revision_count += 1
                logger.info(
                    "[ORCHESTRATION] Plan revision needed, entering PLAN_REVISION phase"
                )
                emit_live(
                    "WARN",
                    "[ORCHESTRATION] Plan revision needed, entering PLAN_REVISION phase",
                    metadata={
                        "phase": OrchestrationPhase.PLAN_REVISION,
                        "step_index": step_index + 1,
                    },
                )
                try:
                    append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.PHASE_FINISHED,
                        parent_event_id=(debugging_phase_event or {}).get("event_id"),
                        details={
                            "phase": "debugging",
                            "status": "handed_off_to_plan_revision",
                            "step_index": step_index + 1,
                        },
                    )
                except Exception:
                    pass
                plan_revision_phase_event = None
                try:
                    plan_revision_phase_event = append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.PHASE_STARTED,
                        parent_event_id=(debugging_phase_event or {}).get("event_id"),
                        details={
                            "phase": OrchestrationPhase.PLAN_REVISION,
                            "step_index": step_index + 1,
                        },
                    )
                    write_orchestration_state_snapshot(
                        project_dir=orchestration_state.project_dir,
                        session_id=session_id,
                        task_id=task_id,
                        orchestration_state=orchestration_state,
                        trigger="phase_started",
                        related_event_id=plan_revision_phase_event.get("event_id"),
                    )
                except Exception:
                    pass
                revise_prompt = assemble_plan_revision_prompt(
                    ctx,
                    failed_steps=[step_record],
                    debug_analysis=debug_result.get("output", ""),
                )
                revise_result = _run_coroutine(
                    runtime_service.execute_task(
                        revise_prompt, timeout_seconds=DEBUG_TIMEOUT_SECONDS
                    )
                )
                revise_output = revise_result.get("output", "{}")
                success, revise_data, strategy_info = (
                    error_handler.attempt_json_parsing(
                        revise_output, context="revision"
                    )
                )
                if not success:
                    raise ValueError(f"Failed to parse revision: {strategy_info}")

                orchestration_state.plan = normalize_plan_with_live_logging(
                    db,
                    session_id,
                    task_id,
                    revise_data.get("revised_plan", orchestration_state.plan),
                    orchestration_state.project_dir,
                    logger,
                    session.instance_id,
                    "Plan revision",
                )
                revised_plan_verdict = ValidatorService.validate_plan(
                    orchestration_state.plan,
                    output_text=revise_output,
                    task_prompt=prompt,
                    execution_profile=execution_profile,
                    project_dir=orchestration_state.project_dir,
                    title=task.title if task else None,
                    description=task.description if task else None,
                    validation_severity=ctx.validation_severity,
                    workflow_profile=getattr(ctx, "workflow_profile", None),
                    workflow_stage=getattr(ctx, "workflow_stage", None),
                    is_first_ordered_task=getattr(task, "plan_position", None) == 1,
                    planner_contract=ctx.planner_contract,
                    execution_topology=_execution_topology_for_runtime(runtime_service),
                    intent_mode=getattr(ctx, "intent_mode", "default"),
                )
                record_validation_verdict(
                    db,
                    session_id,
                    task_id,
                    orchestration_state,
                    revised_plan_verdict.verdict,
                    parent_event_id=(plan_revision_phase_event or {}).get("event_id"),
                )
                db.commit()
                if not revised_plan_verdict.accepted:
                    revised_plan_error = "Revised plan failed validation: " + "; ".join(
                        revised_plan_verdict.reasons[:3]
                    )
                    orchestration_state.status = OrchestrationStatus.ABORTED
                    orchestration_state.abort_reason = revised_plan_error
                    mark_task_attempt_failed(
                        task=task,
                        session_task_link=session_task_link,
                        task_execution=_get_task_execution(db, task_execution_id),
                        error_message=revised_plan_error,
                        completed_at=datetime.now(timezone.utc),
                    )
                    emit_live(
                        "ERROR",
                        "[ORCHESTRATION] Revised plan failed validation",
                        metadata={
                            "phase": OrchestrationPhase.PLAN_REVISION,
                            "validation_status": revised_plan_verdict.status,
                            "reasons": revised_plan_verdict.reasons[:10],
                        },
                    )
                    db.commit()
                    try:
                        phase_finished_event = append_orchestration_event(
                            project_dir=control_state_of(orchestration_state),
                            session_id=session_id,
                            task_id=task_id,
                            event_type=EventType.PHASE_FINISHED,
                            parent_event_id=(plan_revision_phase_event or {}).get(
                                "event_id"
                            ),
                            details={
                                "phase": OrchestrationPhase.PLAN_REVISION,
                                "status": "revised_plan_validation_failed",
                                "step_index": step_index + 1,
                            },
                        )
                        write_orchestration_state_snapshot(
                            project_dir=orchestration_state.project_dir,
                            session_id=session_id,
                            task_id=task_id,
                            orchestration_state=orchestration_state,
                            trigger="phase_finished",
                            related_event_id=phase_finished_event.get("event_id"),
                        )
                    except Exception:
                        pass
                    restore_workspace_snapshot_if_needed(
                        "revised plan validation failure"
                    )
                    write_project_state_snapshot_fn(db, project, task, session_id)
                    return {
                        "status": "failed",
                        "reason": TerminalReason.REVISED_PLAN_VALIDATION_FAILED,
                    }

                logger.info(
                    "[ORCHESTRATION] Plan revised, %s steps",
                    len(orchestration_state.plan),
                )
                emit_live(
                    "INFO",
                    f"[ORCHESTRATION] Plan revised, {len(orchestration_state.plan)} steps",
                    metadata={
                        "phase": OrchestrationPhase.PLAN_REVISION,
                        "steps": len(orchestration_state.plan),
                        "strategy": strategy_info,
                    },
                )
                try:
                    append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.PLAN_REVISED,
                        parent_event_id=(plan_revision_phase_event or {}).get(
                            "event_id"
                        ),
                        details={
                            "step_index": step_index + 1,
                            "steps": len(orchestration_state.plan),
                            "strategy": strategy_info,
                        },
                    )
                except Exception:
                    pass
                try:
                    phase_finished_event = append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.PHASE_FINISHED,
                        parent_event_id=(plan_revision_phase_event or {}).get(
                            "event_id"
                        ),
                        details={
                            "phase": OrchestrationPhase.PLAN_REVISION,
                            "status": "completed",
                            "step_index": step_index + 1,
                        },
                    )
                    write_orchestration_state_snapshot(
                        project_dir=orchestration_state.project_dir,
                        session_id=session_id,
                        task_id=task_id,
                        orchestration_state=orchestration_state,
                        trigger="phase_finished",
                        related_event_id=phase_finished_event.get("event_id"),
                    )
                except Exception:
                    pass
                continue

            if fix_type in {"code_fix", "command_fix", "ops_fix"}:
                debug_files_changed = debug_result.get("files_changed")
                debug_changed_files = (
                    debug_files_changed if isinstance(debug_files_changed, list) else []
                )
                if fix_type == "ops_fix" and _debug_ops_have_placeholder_content(
                    debug_data.get("ops"),
                    project_dir=orchestration_state.project_dir,
                    change_set=pre_run_baseline(
                        orchestration_state.project_dir, task_id, ctx.task_execution_id
                    ),
                ):
                    reason = "placeholder_debug_ops_rejected"
                    logger.warning(
                        "[ORCHESTRATION] Rejecting placeholder-only ops_fix before retrying step %s",
                        step_index + 1,
                    )
                    emit_live(
                        "ERROR",
                        "[ORCHESTRATION] Debug repair returned placeholder-only file content; stopping instead of corrupting the workspace",
                        metadata={
                            "phase": "debugging",
                            "step_index": step_index + 1,
                            "reason": reason,
                            "fix_type": fix_type,
                        },
                    )
                    orchestration_state.status = OrchestrationStatus.ABORTED
                    orchestration_state.abort_reason = (
                        "Debug repair returned placeholder-only file content"
                    )
                    mark_task_attempt_failed(
                        task=task,
                        session_task_link=session_task_link,
                        task_execution=_get_task_execution(db, task_execution_id),
                        error_message=orchestration_state.abort_reason,
                        completed_at=datetime.now(timezone.utc),
                    )
                    db.commit()
                    restore_workspace_snapshot_if_needed(reason)
                    write_project_state_snapshot_fn(db, project, task, session_id)
                    return {"status": "failed", "reason": reason}
                if fix_type == "ops_fix":
                    public_api_removals = detect_debug_repair_public_api_removal(
                        project_dir=Path(orchestration_state.project_dir),
                        ops=debug_data.get("ops"),
                    )
                    if public_api_removals:
                        reason = DEBUG_REPAIR_PUBLIC_API_REMOVED_REASON
                        removal_details = public_api_removal_event_details(
                            public_api_removals
                        )
                        logger.warning(
                            "[ORCHESTRATION] Rejecting debug repair that removes public API symbols before retrying step %s",
                            step_index + 1,
                        )
                        emit_live(
                            "ERROR",
                            "[ORCHESTRATION] Debug repair removed public API symbols required by tests; stopping instead of corrupting the workspace",
                            metadata={
                                "phase": "debugging",
                                "step_index": step_index + 1,
                                "reason": reason,
                                "fix_type": fix_type,
                                **removal_details,
                            },
                        )
                        orchestration_state.status = OrchestrationStatus.ABORTED
                        orchestration_state.abort_reason = (
                            "Debug repair removed public API symbols required by tests"
                        )
                        mark_task_attempt_failed(
                            task=task,
                            session_task_link=session_task_link,
                            task_execution=_get_task_execution(db, task_execution_id),
                            error_message=orchestration_state.abort_reason,
                            completed_at=datetime.now(timezone.utc),
                        )
                        db.commit()
                        try:
                            phase_finished_event = append_orchestration_event(
                                project_dir=control_state_of(orchestration_state),
                                session_id=session_id,
                                task_id=task_id,
                                event_type=EventType.REPAIR_REJECTED,
                                parent_event_id=(debugging_phase_event or {}).get(
                                    "event_id"
                                ),
                                details={
                                    "phase": "execution",
                                    "status": "repair_rejected",
                                    "step_index": step_index + 1,
                                    "reason": reason,
                                    "debug_repair_terminal_reason": reason,
                                    "debug_repair_attempted": True,
                                    "debug_repair_used": True,
                                    "debug_failure_class": (
                                        debug_feedback_envelope.failure_class
                                        if debug_feedback_envelope
                                        else None
                                    ),
                                    "task_execution_id": task_execution_id,
                                    "fix_type": fix_type,
                                    **removal_details,
                                },
                            )
                            write_orchestration_state_snapshot(
                                project_dir=orchestration_state.project_dir,
                                session_id=session_id,
                                task_id=task_id,
                                orchestration_state=orchestration_state,
                                trigger="repair_rejected",
                                related_event_id=phase_finished_event.get("event_id"),
                            )
                        except Exception:
                            pass
                        restore_workspace_snapshot_if_needed(reason)
                        write_project_state_snapshot_fn(db, project, task, session_id)
                        return {"status": "failed", "reason": reason}
                if fix_type == "ops_fix":
                    sig_violations = check_bounded_debug_repair_signature_contract(
                        project_dir=Path(orchestration_state.project_dir),
                        ops=debug_data.get("ops"),
                    )
                    if sig_violations:
                        # E54: guard-triggered single retry for duplicate_definition violations
                        _e54_dup_violations = [
                            v
                            for v in sig_violations
                            if v.violation_type == "duplicate_definition"
                        ]
                        if _e54_dup_violations and all(
                            v.violation_type == "duplicate_definition"
                            for v in sig_violations
                        ):
                            _e54_qname = _e54_dup_violations[0].qualified_name
                            _e54_retry_telemetry: dict[str, Any] = {
                                "bounded_execution_debug_repair_signature_retry_invoked": True,
                                "bounded_execution_debug_repair_signature_retry_reason": "duplicate_definition",
                                "bounded_execution_debug_repair_signature_retry_violation_type": "duplicate_definition",
                                "bounded_execution_debug_repair_signature_retry_qualified_name": _e54_qname,
                            }
                            try:
                                append_orchestration_event(
                                    project_dir=control_state_of(orchestration_state),
                                    session_id=session_id,
                                    task_id=task_id,
                                    event_type=EventType.DEBUG_REPAIR_ATTEMPTED,
                                    parent_event_id=(debugging_phase_event or {}).get(
                                        "event_id"
                                    ),
                                    details={
                                        "phase": "execution",
                                        "step_index": step_index + 1,
                                        "task_execution_id": task_execution_id,
                                        "bounded_execution_debug_repair_signature_retry_success": False,
                                        **_e54_retry_telemetry,
                                    },
                                )
                            except Exception:
                                pass
                            _e54_retry_prompt = (
                                debug_prompt
                                + "\n\n"
                                + build_duplicate_definition_retry_instruction(
                                    _e54_dup_violations
                                )
                            )
                            _e54_retry_kwargs = dict(debug_runtime_kwargs)
                            if _e54_retry_kwargs.get("diagnostic_metadata"):
                                _e54_retry_kwargs["diagnostic_metadata"] = {
                                    **_e54_retry_kwargs["diagnostic_metadata"],
                                    "bounded_execution_debug_repair_signature_retry": True,
                                }
                            try:
                                _e54_retry_llm = _run_coroutine(
                                    runtime_service.execute_task(
                                        _e54_retry_prompt,
                                        timeout_seconds=DEBUG_TIMEOUT_SECONDS,
                                        **_e54_retry_kwargs,
                                    )
                                )
                                _e54_retry_raw = extract_structured_text(
                                    _e54_retry_llm.get("output", "{}")
                                )
                                _e54_retry_ok, _e54_retry_parsed, _ = (
                                    error_handler.attempt_json_parsing(
                                        _e54_retry_raw,
                                        context=BOUNDED_DEBUG_REPAIR_CONTEXT,
                                    )
                                )
                                _e54_retry_src_ctx = is_bounded_debug_repair_mode(
                                    debug_prompt_mode
                                ) and _bounded_debug_repair_source_edit_context(
                                    step, debug_feedback_envelope
                                )
                                _e54_retry_norm = (
                                    normalize_bounded_debug_repair_payload_detailed(
                                        _e54_retry_parsed,
                                        envelope=debug_feedback_envelope,
                                        source_edit_context=_e54_retry_src_ctx,
                                        authorized_generated_test_paths=repairable_test_paths,
                                        accepted_verification=accepted_verification,
                                    )
                                    if _e54_retry_ok
                                    else None
                                )
                                _e54_retry_data = (
                                    _e54_retry_norm.payload
                                    if _e54_retry_norm is not None
                                    else None
                                )
                                if (
                                    _e54_retry_data is not None
                                    and _e54_retry_data.get("fix_type") == "ops_fix"
                                    and not bounded_debug_repair_effect_rejection(
                                        _e54_retry_data.get("ops"),
                                        project_dir=Path(
                                            orchestration_state.project_dir
                                        ),
                                        appended_tests=appended_tests,
                                    )
                                ):
                                    _e54_retry_sig_violations = (
                                        check_bounded_debug_repair_signature_contract(
                                            project_dir=Path(
                                                orchestration_state.project_dir
                                            ),
                                            ops=_e54_retry_data.get("ops"),
                                        )
                                    )
                                    if not _e54_retry_sig_violations:
                                        debug_data = _e54_retry_data
                                        sig_violations = []
                                        try:
                                            append_orchestration_event(
                                                project_dir=control_state_of(
                                                    orchestration_state
                                                ),
                                                session_id=session_id,
                                                task_id=task_id,
                                                event_type=EventType.DEBUG_REPAIR_ATTEMPTED,
                                                parent_event_id=(
                                                    debugging_phase_event or {}
                                                ).get("event_id"),
                                                details={
                                                    "phase": "execution",
                                                    "step_index": step_index + 1,
                                                    "task_execution_id": task_execution_id,
                                                    "bounded_execution_debug_repair_signature_retry_success": True,
                                                    **_e54_retry_telemetry,
                                                },
                                            )
                                        except Exception:
                                            pass
                            except Exception:
                                pass
                    if sig_violations:
                        reason = BOUNDED_DEBUG_REPAIR_SIGNATURE_VIOLATION_REASON
                        violation_details = signature_violation_event_details(
                            sig_violations
                        )
                        logger.warning(
                            "[ORCHESTRATION] Rejecting debug repair that changes existing function signatures before retrying step %s",
                            step_index + 1,
                        )
                        emit_live(
                            "ERROR",
                            "[ORCHESTRATION] Debug repair changes existing function signatures; stopping instead of corrupting the workspace",
                            metadata={
                                "phase": "debugging",
                                "step_index": step_index + 1,
                                "reason": reason,
                                "fix_type": fix_type,
                                **violation_details,
                            },
                        )
                        orchestration_state.status = OrchestrationStatus.ABORTED
                        orchestration_state.abort_reason = (
                            "Debug repair changes existing function signatures"
                        )
                        mark_task_attempt_failed(
                            task=task,
                            session_task_link=session_task_link,
                            task_execution=_get_task_execution(db, task_execution_id),
                            error_message=orchestration_state.abort_reason,
                            completed_at=datetime.now(timezone.utc),
                        )
                        db.commit()
                        try:
                            phase_finished_event = append_orchestration_event(
                                project_dir=control_state_of(orchestration_state),
                                session_id=session_id,
                                task_id=task_id,
                                event_type=EventType.REPAIR_REJECTED,
                                parent_event_id=(debugging_phase_event or {}).get(
                                    "event_id"
                                ),
                                details={
                                    "phase": "execution",
                                    "status": "repair_rejected",
                                    "step_index": step_index + 1,
                                    "reason": reason,
                                    "debug_repair_terminal_reason": reason,
                                    "debug_repair_attempted": True,
                                    "debug_repair_used": True,
                                    "debug_failure_class": (
                                        debug_feedback_envelope.failure_class
                                        if debug_feedback_envelope
                                        else None
                                    ),
                                    "task_execution_id": task_execution_id,
                                    "fix_type": fix_type,
                                    **violation_details,
                                },
                            )
                            write_orchestration_state_snapshot(
                                project_dir=orchestration_state.project_dir,
                                session_id=session_id,
                                task_id=task_id,
                                orchestration_state=orchestration_state,
                                trigger="repair_rejected",
                                related_event_id=phase_finished_event.get("event_id"),
                            )
                        except Exception:
                            pass
                        restore_workspace_snapshot_if_needed(reason)
                        write_project_state_snapshot_fn(db, project, task, session_id)
                        return {"status": "failed", "reason": reason}
                structured_ops_present = isinstance(step.get("ops"), list) and bool(
                    step.get("ops")
                )
                actionable_step_fields = any(
                    key in debug_data for key in ("expected_files", "verification")
                )
                if (
                    fix_type == "code_fix"
                    and structured_ops_present
                    and not debug_changed_files
                    and not actionable_step_fields
                ):
                    reason = "non_actionable_code_fix_for_structured_ops"
                    logger.warning(
                        "[ORCHESTRATION] Rejecting non-actionable code_fix before retrying structured ops for step %s",
                        step_index + 1,
                    )
                    emit_live(
                        "ERROR",
                        "[ORCHESTRATION] Debug repair was not actionable for structured file operations; stopping instead of retrying the same failed ops",
                        metadata={
                            "phase": "debugging",
                            "step_index": step_index + 1,
                            "reason": reason,
                            "fix_type": fix_type,
                            "structured_ops_present": True,
                        },
                    )
                    orchestration_state.status = OrchestrationStatus.ABORTED
                    orchestration_state.abort_reason = (
                        "Debug repair was not actionable for structured file operations"
                    )
                    mark_task_attempt_failed(
                        task=task,
                        session_task_link=session_task_link,
                        task_execution=_get_task_execution(db, task_execution_id),
                        error_message=orchestration_state.abort_reason,
                        completed_at=datetime.now(timezone.utc),
                    )
                    db.commit()
                    try:
                        phase_finished_event = append_orchestration_event(
                            project_dir=control_state_of(orchestration_state),
                            session_id=session_id,
                            task_id=task_id,
                            event_type=EventType.REPAIR_REJECTED,
                            parent_event_id=(debugging_phase_event or {}).get(
                                "event_id"
                            ),
                            details={
                                "phase": "debugging",
                                "status": "repair_rejected",
                                "step_index": step_index + 1,
                                "reason": reason,
                                "fix_type": fix_type,
                                "structured_ops_present": True,
                            },
                        )
                        write_orchestration_state_snapshot(
                            project_dir=orchestration_state.project_dir,
                            session_id=session_id,
                            task_id=task_id,
                            orchestration_state=orchestration_state,
                            trigger="repair_rejected",
                            related_event_id=phase_finished_event.get("event_id"),
                        )
                    except Exception:
                        pass
                    restore_workspace_snapshot_if_needed(reason)
                    write_project_state_snapshot_fn(db, project, task, session_id)
                    return {"status": "failed", "reason": reason}

                logger.info(
                    "[ORCHESTRATION] Applying %s before retrying step %s",
                    fix_type,
                    step_index + 1,
                )
                orchestration_state.debug_attempts.append(
                    {
                        "attempt": len(orchestration_state.debug_attempts) + 1,
                        "fix_type": fix_type,
                        "fix": debug_data.get("fix", ""),
                        "analysis": debug_data.get("analysis", ""),
                        "confidence": debug_data.get("confidence", "MEDIUM"),
                        "error": step_record.error_message,
                        "step_index": step_index,
                    }
                )
                step_updated = False
                if fix_type == "ops_fix" and isinstance(debug_data.get("ops"), list):
                    step["ops"] = debug_data.get("ops", [])
                    step["commands"] = []
                    step_updated = True
                if fix_type == "command_fix" and debug_data.get("fix"):
                    if not is_runnable_shell_command_fix(str(debug_data.get("fix"))):
                        logger.warning(
                            "[ORCHESTRATION] Ignoring non-runnable command_fix payload before retrying step %s",
                            step_index + 1,
                        )
                        fix_type = "code_fix"
                    else:
                        step["commands"] = [
                            debug_data.get(
                                "fix", step_commands[0] if step_commands else ""
                            )
                        ]
                        if structured_ops_present:
                            step["ops"] = []
                        step_updated = True
                if isinstance(debug_data.get("expected_files"), list):
                    step["expected_files"] = debug_data.get("expected_files", [])
                    step_updated = True
                if (
                    bounded_debug_repair_allowed
                    and fix_type == "ops_fix"
                    and accepted_verification == ""
                ):
                    # The expected files are this step's only check: keep them,
                    # next to the files the repair writes.
                    step["expected_files"] = list(
                        dict.fromkeys(
                            [
                                *(accepted_step.get("expected_files") or []),
                                *(op.get("path") for op in debug_data.get("ops") or []),
                            ]
                        )
                    )
                    step_updated = True
                if isinstance(debug_data.get("verification"), str):
                    verification_fix = debug_data.get("verification", "")
                    step["verification"] = verification_fix
                    if (
                        fix_type == "code_fix"
                        and verification_fix.strip()
                        and _verification_can_replace_stale_commands(step)
                    ):
                        step["commands"] = [verification_fix]
                    step_updated = True
                debug_repair_appended_tests_by_step[step_index] = (
                    appended_tests if fix_type == "ops_fix" else {}
                )
                if fix_type == "ops_fix" and generated_test_paths:
                    generated_paths_used = {
                        _safe_relative_op_path(operation.get("path"))
                        for operation in debug_data.get("ops") or []
                        if isinstance(operation, dict)
                    }
                    if generated_paths_used.intersection(generated_test_paths):
                        debug_repair_generated_test_paths_by_step[step_index] = (
                            generated_test_paths
                        )
                    else:
                        debug_repair_generated_test_paths_by_step.pop(step_index, None)
                else:
                    debug_repair_generated_test_paths_by_step.pop(step_index, None)
                if step_updated:
                    orchestration_state.plan[step_index] = step
                    task.steps = json.dumps(orchestration_state.plan)
                emit_live(
                    "INFO",
                    f"[ORCHESTRATION] Fix applied ({fix_type}), retrying step {step_index + 1}",
                    metadata={
                        "phase": "debugging",
                        "step_index": step_index + 1,
                        "fix_type": fix_type,
                    },
                )
                save_orchestration_checkpoint(
                    db, session_id, task_id, prompt, orchestration_state
                )
                db.commit()
                try:
                    phase_finished_event = append_orchestration_event(
                        project_dir=control_state_of(orchestration_state),
                        session_id=session_id,
                        task_id=task_id,
                        event_type=EventType.PHASE_FINISHED,
                        parent_event_id=(debugging_phase_event or {}).get("event_id"),
                        details={
                            "phase": "debugging",
                            "status": "retrying_step",
                            "step_index": step_index + 1,
                            "fix_type": fix_type,
                        },
                    )
                    write_orchestration_state_snapshot(
                        project_dir=orchestration_state.project_dir,
                        session_id=session_id,
                        task_id=task_id,
                        orchestration_state=orchestration_state,
                        trigger="phase_finished",
                        related_event_id=phase_finished_event.get("event_id"),
                    )
                except Exception:
                    pass
                continue

        except TaskOperationContractViolation as exc:
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = f"Operation contract violation: {exc}"
            mark_task_attempt_failed(
                task=task,
                session_task_link=session_task_link,
                task_execution=_get_task_execution(db, task_execution_id),
                error_message=str(exc),
                completed_at=datetime.now(timezone.utc),
            )
            db.commit()
            try:
                phase_finished_event = append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.PHASE_FINISHED,
                    parent_event_id=(debugging_phase_event or {}).get("event_id"),
                    details={
                        "phase": "debugging",
                        "status": "op_contract_violation",
                        "step_index": step_index + 1,
                    },
                )
                write_orchestration_state_snapshot(
                    project_dir=orchestration_state.project_dir,
                    session_id=session_id,
                    task_id=task_id,
                    orchestration_state=orchestration_state,
                    trigger="phase_finished",
                    related_event_id=phase_finished_event.get("event_id"),
                )
            except Exception:
                pass
            restore_workspace_snapshot_if_needed("operation contract violation")
            return {"status": "failed", "reason": TerminalReason.OP_CONTRACT_VIOLATION}
        except workspace_violation_error_cls as exc:
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = f"Workspace isolation violation: {exc}"
            mark_task_attempt_failed(
                task=task,
                session_task_link=session_task_link,
                task_execution=_get_task_execution(db, task_execution_id),
                error_message=str(exc),
                completed_at=datetime.now(timezone.utc),
            )
            db.commit()
            try:
                phase_finished_event = append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.PHASE_FINISHED,
                    parent_event_id=(debugging_phase_event or {}).get("event_id"),
                    details={
                        "phase": "debugging",
                        "status": "workspace_isolation_violation",
                        "step_index": step_index + 1,
                    },
                )
                write_orchestration_state_snapshot(
                    project_dir=orchestration_state.project_dir,
                    session_id=session_id,
                    task_id=task_id,
                    orchestration_state=orchestration_state,
                    trigger="phase_finished",
                    related_event_id=phase_finished_event.get("event_id"),
                )
            except Exception:
                pass
            restore_workspace_snapshot_if_needed("debug workspace isolation violation")
            return {
                "status": "failed",
                "reason": TerminalReason.WORKSPACE_ISOLATION_VIOLATION,
            }
        except Exception as exc:
            logger.error("[ORCHESTRATION] Debug parsing failed: %s", exc)
            orchestration_state.status = OrchestrationStatus.ABORTED
            orchestration_state.abort_reason = f"Debug parse failed: {exc}"
            mark_task_attempt_failed(
                task=task,
                session_task_link=session_task_link,
                task_execution=_get_task_execution(db, task_execution_id),
                error_message=str(exc),
                completed_at=datetime.now(timezone.utc),
            )
            db.commit()
            try:
                phase_finished_event = append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=session_id,
                    task_id=task_id,
                    event_type=EventType.PHASE_FINISHED,
                    parent_event_id=(debugging_phase_event or {}).get("event_id"),
                    details={
                        "phase": "debugging",
                        "status": "debug_parse_error",
                        "failure_taxonomy": "PLAN_DEBUG_REPAIR_FAILED",
                        "step_index": step_index + 1,
                    },
                )
                write_orchestration_state_snapshot(
                    project_dir=orchestration_state.project_dir,
                    session_id=session_id,
                    task_id=task_id,
                    orchestration_state=orchestration_state,
                    trigger="phase_finished",
                    related_event_id=phase_finished_event.get("event_id"),
                )
            except Exception:
                pass
            restore_workspace_snapshot_if_needed("debug parse error")
            return {"status": "failed", "reason": TerminalReason.DEBUG_PARSE_ERROR}

    try:
        phase_finished_event = append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.PHASE_FINISHED,
            parent_event_id=(executing_phase_event or {}).get("event_id"),
            details={"phase": "executing", "status": "completed"},
        )
        write_orchestration_state_snapshot(
            project_dir=orchestration_state.project_dir,
            session_id=session_id,
            task_id=task_id,
            orchestration_state=orchestration_state,
            trigger="phase_finished",
            related_event_id=phase_finished_event.get("event_id"),
        )
    except Exception:
        pass

    return {"status": "completed"}
