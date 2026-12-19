"""Task completion and finalization flow."""

import asyncio
import difflib
import hashlib
import inspect
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from datetime import UTC, datetime
from typing import Any, Callable, Dict, Optional

from app.models import TaskExecution, TaskStatus
from app.config import settings
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.events.telemetry import emit_phase_event
from app.services.orchestration.diagnostics.debug_feedback import (
    build_debug_feedback_envelope,
    persist_debug_feedback_envelope,
)
from app.services.orchestration.diagnostics.signature_guard import (
    COMPLETION_REPAIR_POST_DIFF_VIOLATION_REASON,
    COMPLETION_REPAIR_SIGNATURE_VIOLATION_REASON,
    check_completion_repair_signature_contract,
    check_post_execution_signature_drift,
    completion_repair_signature_violation_event_details,
    snapshot_public_python_signatures,
)
from app.services.orchestration.diagnostics.evidence_capsule import (
    collect_workspace_evidence,
)
from app.services.orchestration.phases.completion_repair_capsule import (
    build_bounded_completion_repair_prompt,
    build_completion_repair_capsule,
)
from app.services.orchestration.context.assembly import (
    assemble_execution_prompt,
    assemble_task_summary_prompt,
    render_adapted_runtime_prompt,
)
from app.services.workspace.workspace_paths import TASK_REPORT_ROOT
from app.services.orchestration.execution.execution_flow import (
    StepExecutionAssessment,
    assess_step_execution,
    determine_step_timeout,
    execute_verification_command,
)
from app.services.orchestration.execution.runtime import (
    workspace_snapshot_key,
    write_project_state_snapshot,
)
from app.services.orchestration.execution.step_support import (
    coerce_execution_step_result,
)
from app.services.orchestration.lifecycle.completion import TaskCompletionFinalizer
from app.services.orchestration.state.persistence import (
    append_orchestration_event,
    attach_failure_envelope,
    record_validation_verdict,
    save_orchestration_checkpoint,
)
from app.services.orchestration.policy import (
    COMPLETION_REPAIR_TIMEOUT_SECONDS,
)
from app.runtime_naming import (
    completion_repair_prompt_mode_alias_details,
)
from app.services.orchestration.review_policy import decide_change_set_review
from app.services.orchestration.run_state import (
    mark_task_attempt_failed,
)
from app.services.orchestration.state.execution_states import (
    OrchestrationPhase,
    TerminalReason,
)
from app.services.orchestration.state.session_state import (
    mark_session_paused,
)
from app.services.orchestration.types import (
    FailureEnvelope,
    OrchestrationRunContext,
    ValidationVerdict,
)
from app.services.orchestration.validation.parsing import (
    extract_structured_text,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.validation.candidate_checks import _run_command
from app.services.orchestration.validation.path_authority import (
    PathAuthorityError,
    declare,
)
from app.services.orchestration.validation.integrity import (
    capture_baseline_result,
    compare_baseline,
)
from app.services.workspace.permissions import ensure_shared_permissions
from app.services.workspace.system_settings import get_effective_workspace_review_policy
from app.services.orchestration.prompt_templates import OrchestrationStatus, StepResult
from app.services.orchestration.phases.completion_repair import (
    _apply_completion_repair_ops_direct,
    _completion_failure_signature,
    _completion_repair_invalid_paths,
    _canonicalize_completion_repair_envelope,
    _extract_completion_repair_step,
    _extract_reported_changed_files,
    repair_authorized_scope,
    _repeats_prior_completion_failure,
)
from app.services.orchestration.phases.completion_summary import (
    _deterministic_task_summary,
    _generate_task_summary_with_fallback,
)
from app.services.orchestration.phases.completion_workspace import (
    _completion_expected_paths,
    _scope_workspace_consistency_to_task_changes,
    _stack_set_for_paths,
)
from app.services.orchestration.phases.execution_local_steps import (
    _is_simple_verification_command,
)
from app.services.workspace.control_state_paths import control_state_of

COMPLETION_REPAIR_MAX_OUTPUT_TOKENS = 2048

__all__ = [
    "_attempt_completion_repair",
    "_run_evaluator",
]


def _detect_completion_verification_command(_project_dir):
    """Removed authority retained only as a non-deciding patch seam."""

    return None, None


def _classify_completion_verification_failure(**_kwargs):
    """Completion verification no longer creates acceptance/repair verdicts."""

    return None


def _execute_completion_verification(*, project_dir, command, timeout_seconds=180):
    """Compatibility command runner; Candidate Validator owns the result truth."""

    if any(token in command for token in (";", "&&", "||", "|", "$(", "`")):
        return {
            "success": False,
            "returncode": None,
            "output": "unsafe shell metacharacters are not allowed",
        }
    returncode, output = _run_command(
        project_dir=project_dir,
        command=command,
        timeout_seconds=timeout_seconds,
    )
    return {"success": returncode == 0, "returncode": returncode, "output": output}


def _augment_completion_verification_command(command, _test_script):
    """Removed test-script policy seam; returns the caller command unchanged."""

    return str(command or "").strip()


def _create_completion_repair_runtime(db, session_id, task_id):
    """Create a fast runtime for completion-repair generation. Deferred import avoids circular dependency."""
    from app.services.agents.agent_runtime import BackendRole, create_agent_runtime

    return create_agent_runtime(
        db, session_id, task_id, role=BackendRole.COMPLETION_REPAIR
    )


_OPENCLAW_DIAGNOSTIC_KEYS = {
    "aborted",
    "source",
    "generatedAt",
    "workspaceDir",
    "systemPrompt",
    "sandbox",
    "bootstrapMaxChars",
}
_VISIBLE_TEXT_KEYS = {
    "finalAssistantVisibleText",
    "final_assistant_visible_text",
    "text",
    "output_text",
    "content_text",
}


def _resolve_template_review_policy(task: Any) -> Optional[dict]:
    template_id = getattr(task, "template_id", None)
    if not template_id:
        return None

    def _unresolved_template_policy() -> dict:
        """Keep a persisted review requirement from falling back to auto-publish."""

        return {
            "auto_promote_if": [],
            "hold_if": ["always"],
            "allowed_ops": [],
            "auto_promote_eligible": False,
        }

    try:
        from app.services.orchestration.workflow_templates import get_template

        tmpl = get_template(template_id)
        if not tmpl:
            return _unresolved_template_policy()
        policy = dict(tmpl.review_policy)
        policy["auto_promote_eligible"] = tmpl.auto_promote_eligible
        policy["allowed_ops"] = tmpl.allowed_ops
        return policy
    except Exception:
        return _unresolved_template_policy()


def _extract_completion_repair_json_text(value: Any) -> str:
    """Extract exactly one complete JSON value from a repair response.

    Completion Repair is an executable, APA-scoped contract.  The shared
    error handler intentionally performs broad recovery for planning and
    other model responses, but that recovery can select the first object from
    conflicting output or reinterpret a nested object from a truncated outer
    envelope.  Here we only accept one complete, balanced JSON value and keep
    prose/fence handling deterministic.
    """

    source = value if isinstance(value, str) else extract_structured_text(value)
    stripped = str(source or "").strip()
    if not stripped:
        return ""

    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and (
        _VISIBLE_TEXT_KEYS.intersection(parsed.keys())
        or _OPENCLAW_DIAGNOSTIC_KEYS.intersection(parsed.keys())
    ):
        visible = extract_structured_text(value)
        if visible and visible != stripped:
            stripped = visible.strip()

    fenced = re.findall(
        r"```(?:json)?\s*(.*?)```", stripped, flags=re.DOTALL | re.IGNORECASE
    )
    if "```" in stripped:
        if len(fenced) != 1:
            return ""
        stripped = fenced[0].strip()
    if not stripped:
        return ""

    decoder = json.JSONDecoder()
    candidates: list[tuple[int, int]] = []
    for index, char in enumerate(stripped):
        if char not in "[{":
            continue
        try:
            _parsed, end = decoder.raw_decode(stripped[index:])
        except json.JSONDecodeError:
            continue
        candidates.append((index, index + end))

    if not candidates:
        return ""

    outermost = [
        candidate
        for candidate in candidates
        if not any(
            other != candidate and other[0] <= candidate[0] and other[1] >= candidate[1]
            for other in candidates
        )
    ]
    if len(outermost) != 1:
        return ""

    start, end = outermost[0]
    # A complete nested value inside an incomplete outer object is not a
    # repair envelope.  Reject any JSON delimiter outside the selected value
    # so malformed/truncated wrappers cannot be reinterpreted as a step.
    if any(char in "[{" for char in stripped[:start] + stripped[end:]):
        return ""
    return stripped[start:end]


def _parse_completion_repair_json(text: str) -> tuple[bool, Any, str]:
    """Parse the extractor's one-value result without fuzzy JSON repair."""

    if not text:
        return False, None, "repair_output_parse_failure"
    try:
        return True, json.loads(text), "repair_output_json"
    except json.JSONDecodeError:
        return False, None, "repair_output_parse_failure"


def _completion_repair_verification_family(command: Any) -> str:
    normalized = " ".join(str(command or "").strip().split())
    if not normalized:
        return "empty"
    if re.search(r";|\||>|<|&|`|\$\(", normalized):
        return "shell_composition"
    if re.match(r"^(?:python|python3) -m compileall(?:\s|$)", normalized):
        return "python_compileall"
    if re.match(r"^(?:python|python3) -m pytest(?:\s|$)", normalized):
        return "python_pytest"
    if re.match(r"^pytest(?:\s|$)", normalized):
        return "pytest"
    if re.match(r"^(?:python|python3) -m py_compile(?:\s|$)", normalized):
        return "python_py_compile"
    if re.match(r"^(?:python|python3) -m unittest(?:\s|$)", normalized):
        return "python_unittest"
    if normalized.startswith(("python -c ", "python3 -c ")):
        return "python_read_only_inline"
    if normalized.startswith("node -e "):
        return "node_inline"
    if normalized.startswith(("black ", "python -m black", "python3 -m black")):
        return "black"
    if normalized.startswith(("flake8 ", "python -m flake8", "python3 -m flake8")):
        return "flake8"
    if normalized == "npm run build":
        return "npm_build"
    return "other"


def _completion_repair_contract_summary(
    *,
    extraction_status: str,
    parse_status: str,
    canonical_contract_status: str,
    verification_command: Any = "",
    verification_safety_status: str = "not_reached",
    verification_safety_reason: str | None = None,
    repair_step: Any = None,
) -> dict[str, Any]:
    command = str(verification_command or "").strip()
    op_paths = []
    if isinstance(repair_step, dict):
        for operation in repair_step.get("ops") or []:
            if not isinstance(operation, dict):
                continue
            path = str(operation.get("path") or "").strip()
            if path:
                op_paths.append(path[:240])
    summary = {
        "extraction_status": extraction_status,
        "parse_status": parse_status,
        "canonical_contract_status": canonical_contract_status,
        "verification_safety_status": verification_safety_status,
        "verification_command_hash": (
            hashlib.sha256(command.encode("utf-8")).hexdigest() if command else None
        ),
        "verification_command_family": _completion_repair_verification_family(command),
        "verification_safety_reason": verification_safety_reason,
        "repair_op_paths": op_paths[:20],
    }
    return summary


def _attempt_completion_repair(
    *,
    ctx: OrchestrationRunContext,
    completion_validation: Any,
    save_orchestration_checkpoint_fn: Callable[..., None],
    accepted_path_authority: Any = None,
    require_active_attempt: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    from app.services.agents.agent_runtime import execution_topology_for_runtime

    repairable_findings = list(
        getattr(completion_validation, "repairable_findings", []) or []
    )
    if not repairable_findings:
        return {"status": "skipped", "reason": "no_typed_repairable_findings"}
    orchestration_state = ctx.orchestration_state
    execution_topology = execution_topology_for_runtime(
        getattr(ctx, "runtime_service", None)
    )
    emit_live = ctx.emit_live
    logger = ctx.logger
    task = ctx.task
    db = ctx.db
    session = ctx.session
    runtime_metadata = (
        ctx.runtime_service.get_backend_metadata()
        if ctx.runtime_service and hasattr(ctx.runtime_service, "get_backend_metadata")
        else {}
    )
    failure_envelope = FailureEnvelope(
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        phase=OrchestrationPhase.COMPLETION_REPAIR,
        step_index=len(orchestration_state.plan) + 1,
        model_id=":".join(
            part
            for part in [
                str(runtime_metadata.get("backend") or "").strip(),
                str(runtime_metadata.get("model_family") or "").strip(),
            ]
            if part
        ),
        input={
            "expected_core_files": list(
                (getattr(completion_validation, "details", {}) or {}).get(
                    "expected_core_files", []
                )[:20]
            ),
            "reasons": list(getattr(completion_validation, "reasons", []) or [])[:10],
        },
        output={
            "validation_status": str(getattr(completion_validation, "status", "")),
            "details": dict(getattr(completion_validation, "details", {}) or {}),
        },
        stderr=str(
            (getattr(completion_validation, "details", {}) or {}).get(
                "verification_output_preview"
            )
            or ""
        )[:1200],
        root_cause="validation_failure",
    )
    debug_feedback_envelope = build_debug_feedback_envelope(
        task_execution_id=ctx.task_execution_id,
        task_id=ctx.task_id,
        step_index=len(orchestration_state.plan) + 1,
        failure_phase=str(getattr(completion_validation, "stage", "completion")),
        failed_command=str(
            (getattr(completion_validation, "details", {}) or {}).get(
                "verification_command"
            )
            or ""
        ),
        stdout="",
        stderr=str(
            (getattr(completion_validation, "details", {}) or {}).get(
                "verification_output_preview"
            )
            or ""
        ),
        validator_reasons=list(getattr(completion_validation, "reasons", []) or [])[
            :10
        ],
        changed_files=list(getattr(orchestration_state, "changed_files", []) or [])[
            :20
        ],
        workspace_path=orchestration_state.project_dir,
    )
    next_attempt = orchestration_state.completion_repair_attempts + 1
    if next_attempt > ctx.completion_repair_budget:
        return {"status": "skipped", "reason": "repair_attempt_limit_reached"}

    if (
        orchestration_state.completion_repair_attempts > 0
        and _repeats_prior_completion_failure(
            orchestration_state, completion_validation
        )
    ):
        repeated_signature = _completion_failure_signature(completion_validation)
        emit_live(
            "ERROR",
            "[ORCHESTRATION] Completion validation failed with the same root-cause signature after a prior repair; stopping instead of looping",
            metadata={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "failure_signature": repeated_signature,
                "attempt": orchestration_state.completion_repair_attempts,
            },
        )
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.REPAIR_REJECTED,
            details=attach_failure_envelope(
                {
                    "phase": OrchestrationPhase.COMPLETION_REPAIR,
                    "reason": "repeat_completion_failure_signature",
                    "failure_signature": repeated_signature,
                },
                failure_envelope,
            ),
        )
        return {
            "status": "failed",
            "reason": "repeat_completion_failure_signature",
        }

    orchestration_state.completion_repair_attempts = next_attempt
    next_step_number = len(orchestration_state.plan) + 1
    repair_capsule = build_completion_repair_capsule(
        task_prompt=ctx.prompt,
        completion_validation=completion_validation,
        orchestration_state=orchestration_state,
    )
    _evidence_capsule = collect_workspace_evidence(
        debug_feedback_envelope.failure_class,
        orchestration_state.project_dir,
        failure_context=debug_feedback_envelope.stderr_excerpt,
    )
    persist_debug_feedback_envelope(
        db=db,
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        session_instance_id=ctx.session_instance_id,
        project_dir=control_state_of(orchestration_state),
        envelope=debug_feedback_envelope,
        evidence_capsule=_evidence_capsule,
    )
    if _evidence_capsule and not _evidence_capsule.is_empty():
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.WORKSPACE_EVIDENCE_COLLECTED,
            details={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "failure_class": debug_feedback_envelope.failure_class,
                "evidence_chars_total": _evidence_capsule.total_chars,
                "evidence_files_inspected": _evidence_capsule.files_inspected,
                "evidence_matched_lines": _evidence_capsule.matched_line_count,
                "commands_run": _evidence_capsule.commands_run,
            },
        )
    db.commit()

    emit_live(
        "WARN",
        "[ORCHESTRATION] Completion validation is repairable; generating a minimal repair step",
        metadata={
            "phase": OrchestrationPhase.COMPLETION_REPAIR,
            "attempt": orchestration_state.completion_repair_attempts,
            "reasons": completion_validation.reasons[:10],
        },
    )
    repair_generated_details = attach_failure_envelope(
        {
            "phase": OrchestrationPhase.COMPLETION_REPAIR,
            "attempt": orchestration_state.completion_repair_attempts,
            "reasons": completion_validation.reasons[:10],
            **completion_repair_prompt_mode_alias_details(),
            "capsule_relevant_file_count": len(repair_capsule.relevant_files),
            "capsule_last_step_present": bool(repair_capsule.last_step_summary),
            "envelope_mode": "direct_capsule",
            "compliance_retry_attempted": False,
            "compliance_retry_succeeded": False,
            "completion_repair_source": (
                (getattr(completion_validation, "details", {}) or {}).get(
                    "completion_repair_source"
                )
            ),
            "verification_command": (
                (getattr(completion_validation, "details", {}) or {}).get(
                    "verification_command"
                )
            ),
            "failure_class": (
                (getattr(completion_validation, "details", {}) or {}).get(
                    "failure_class"
                )
            ),
        },
        failure_envelope,
    )
    append_orchestration_event(
        project_dir=control_state_of(orchestration_state),
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        event_type=EventType.DEBUG_REPAIR_ATTEMPTED,
        details={
            "phase": "completion",
            "debug_repair_attempted": True,
            "debug_repair_used": True,
            "debug_failure_class": debug_feedback_envelope.failure_class,
            "debug_repair_step_count": 1,
            "debug_repair_validator_reasons": list(
                getattr(completion_validation, "reasons", []) or []
            )[:10],
            "task_execution_id": ctx.task_execution_id,
            "allowed": (
                debug_feedback_envelope.eligible_for_debug_repair
                and next_attempt <= ctx.completion_repair_budget
            ),
            "allowed_reason": "eligible completion failure class within budget",
            "envelope_mode": "direct_capsule",
            "compliance_retry_attempted": False,
            "compliance_retry_succeeded": False,
        },
    )

    raw_repair_prompt = build_bounded_completion_repair_prompt(
        repair_capsule,
        next_step_number,
        _evidence_capsule,
    )
    repair_prompt = render_adapted_runtime_prompt(
        ctx.db,
        objective="Generate a minimal repair step that resolves task-completion validation failures.",
        execution_mode="completion_repair",
        prompt_body=raw_repair_prompt,
        instructions=[
            "Return one machine-runnable repair step only.",
            "Use only inventory-confirmed paths or create new files explicitly.",
        ],
        context={
            "Project Directory": str(orchestration_state.project_dir),
            "Repair Attempt": orchestration_state.completion_repair_attempts,
            "Next Step Number": next_step_number,
        },
        expected_output="JSON object describing one repair step.",
        direct=True,
    )
    _cr_prompt_chars = len(repair_prompt)
    _cr_started_at = datetime.now(UTC).isoformat()
    _cr_start_mono = time.monotonic()
    _cr_fast_runtime = None
    _cr_fast_profile = None
    _cr_fast_fallback = False
    _cr_single_model = bool(getattr(settings, "LOW_RESOURCE_SINGLE_MODEL", False))

    _cr_configured_backend = (
        str(getattr(settings, "COMPLETION_REPAIR_BACKEND", "") or "").strip() or None
    )
    if str(runtime_metadata.get("backend") or "").strip().lower() == "fake":
        _cr_configured_backend = None
    _parent_descriptor = getattr(ctx.runtime_service, "backend_descriptor", None)
    _parent_capabilities = getattr(_parent_descriptor, "capabilities", None)
    _parent_owns_native_tools = bool(
        getattr(_parent_capabilities, "supports_tool_execution", False)
    )
    _use_structured_default = (
        not _cr_configured_backend
        and not _cr_single_model
        and _parent_owns_native_tools
    )
    if _cr_configured_backend or _cr_single_model or _use_structured_default:
        try:
            _cr_fast_runtime = _create_completion_repair_runtime(
                ctx.db, ctx.session_id, ctx.task_id
            )
            # Phase 23D-2: this fast runtime is a fresh object, separate from
            # ctx.runtime_service (the one already bound to the Runtime
            # Workspace for this dispatch, if any). Propagate the same
            # override rather than letting it independently re-resolve the
            # Project Workspace -- no new allocation, just reusing the one
            # authority this dispatch already established.
            _parent_cwd_override = getattr(
                getattr(ctx, "runtime_service", None), "execution_cwd_override", None
            )
            if _parent_cwd_override and hasattr(
                _cr_fast_runtime, "execution_cwd_override"
            ):
                _cr_fast_runtime.execution_cwd_override = _parent_cwd_override
            _parent_context = getattr(
                getattr(ctx, "runtime_service", None),
                "runtime_executor_context",
                None,
            )
            if _parent_context is not None and hasattr(
                _cr_fast_runtime, "bind_runtime_workspace"
            ):
                _cr_fast_runtime.bind_runtime_workspace(_parent_context)
            # Completion Repair runs inside the parent attempt and keeps its
            # TaskExecution and workflow identity.
            from app.services.agents.agent_runtime import BackendRole
            from app.services.execution.workflow_lifecycle import (
                propagate_workflow_identity,
            )

            propagate_workflow_identity(
                getattr(ctx, "runtime_service", None),
                _cr_fast_runtime,
                BackendRole.COMPLETION_REPAIR,
            )
            _cr_fast_profile = _cr_configured_backend or (
                "single_model" if _cr_single_model else "structured_repair_default"
            )
        except Exception as _cr_fast_err:
            from app.services.execution.workflow_lifecycle import (
                is_workflow_dispatch_refusal,
            )

            if is_workflow_dispatch_refusal(_cr_fast_err):
                raise
            if _cr_single_model:
                raise
            logger.warning(
                "[COMPLETION_REPAIR] Fast runtime unavailable, falling back to default: %s",
                _cr_fast_err,
            )
            _cr_fast_fallback = True

    _cr_active_runtime = _cr_fast_runtime if _cr_fast_runtime else ctx.runtime_service
    _cr_active_profile = _cr_fast_profile if _cr_fast_profile else "default"
    completion_evidence_status = "disabled"
    from app.services.agents.runtime_invocation import (
        RuntimeInvocationOptions,
        completion_repair_invocation_options,
    )

    try:
        invocation_kwargs: dict[str, Any] = {}
        if settings.PLANNING_PROVIDER_RESPONSE_EVIDENCE_CAPTURE:
            from app.services.observability.planning_provider_evidence import (
                planning_response_evidence_target_from_runtime,
            )

            try:
                target = planning_response_evidence_target_from_runtime(
                    _cr_active_runtime
                )
            except Exception:
                target = None
            try:
                execute_parameters = inspect.signature(
                    _cr_active_runtime.execute_task
                ).parameters
            except (TypeError, ValueError, AttributeError):
                execute_parameters = {}
            try:
                active_metadata = _cr_active_runtime.get_backend_metadata() or {}
            except Exception:
                active_metadata = runtime_metadata or {}
            backend_name = str((active_metadata or {}).get("backend") or "")
            supports_adapter_capture = (
                "invocation_options" in execute_parameters
                and backend_name == "openai_chat_completions"
            )
            if target is not None and supports_adapter_capture:
                invocation_kwargs = {
                    "diagnostic_label": "COMPLETION_REPAIR",
                    "diagnostic_metadata": {
                        "session_id": ctx.session_id,
                        "task_id": ctx.task_id,
                        "task_execution_id": ctx.task_execution_id,
                        "stage": "completion_repair",
                    },
                    "invocation_options": completion_repair_invocation_options(
                        max_output_tokens=COMPLETION_REPAIR_MAX_OUTPUT_TOKENS,
                        provider_response_evidence_path=target[0],
                        provider_response_evidence_correlation_id=target[1],
                    ),
                }
                completion_evidence_status = "enabled"
            else:
                completion_evidence_status = (
                    "unavailable" if target is None else "unsupported_runtime_boundary"
                )
        if not invocation_kwargs:
            try:
                active_metadata = _cr_active_runtime.get_backend_metadata() or {}
            except Exception:
                active_metadata = runtime_metadata or {}
            backend_name = str((active_metadata or {}).get("backend") or "")
            if backend_name in {
                "openai_chat_completions",
                "openai_responses_api",
                "direct_ollama",
            }:
                # The Responses adapter rejects non-null chat reasoning
                # controls. Preserve its prior max-token-only contract while
                # resolving the omitted intent for adapters that support it.
                options = (
                    RuntimeInvocationOptions(
                        max_output_tokens=COMPLETION_REPAIR_MAX_OUTPUT_TOKENS
                    )
                    if backend_name == "openai_responses_api"
                    else completion_repair_invocation_options(
                        max_output_tokens=COMPLETION_REPAIR_MAX_OUTPUT_TOKENS
                    )
                )
                invocation_kwargs = {"invocation_options": options}
        repair_plan_result = asyncio.run(
            _cr_active_runtime.execute_task(
                repair_prompt,
                timeout_seconds=COMPLETION_REPAIR_TIMEOUT_SECONDS,
                **invocation_kwargs,
            )
        )
        _cr_duration = round(time.monotonic() - _cr_start_mono, 2)
        _cr_output_chars = len(str(repair_plan_result.get("output", "") or ""))
        emit_live(
            "INFO",
            "[COMPLETION_REPAIR] LLM generation completed",
            metadata={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "completion_repair_prompt_chars": _cr_prompt_chars,
                "completion_repair_timeout_seconds": COMPLETION_REPAIR_TIMEOUT_SECONDS,
                "completion_repair_runtime_profile": _cr_active_profile,
                "completion_repair_started_at": _cr_started_at,
                "completion_repair_provider_evidence": completion_evidence_status,
                "completion_repair_duration_seconds": _cr_duration,
                "completion_repair_timed_out": False,
                "completion_repair_output_chars": _cr_output_chars,
                "completion_repair_fast_profile_selected": bool(_cr_fast_runtime),
                "completion_repair_fast_profile_fallback": _cr_fast_fallback,
            },
        )
    except Exception as _cr_exc:
        _cr_duration = round(time.monotonic() - _cr_start_mono, 2)
        _cr_exc_type = type(_cr_exc).__name__
        _cr_timed_out = (
            isinstance(_cr_exc, asyncio.TimeoutError)
            or "timeout" in _cr_exc_type.lower()
        )
        emit_live(
            "ERROR",
            "[COMPLETION_REPAIR] LLM generation failed",
            metadata={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "completion_repair_prompt_chars": _cr_prompt_chars,
                "completion_repair_timeout_seconds": COMPLETION_REPAIR_TIMEOUT_SECONDS,
                "completion_repair_runtime_profile": _cr_active_profile,
                "completion_repair_started_at": _cr_started_at,
                "completion_repair_provider_evidence": completion_evidence_status,
                "completion_repair_duration_seconds": _cr_duration,
                "completion_repair_timed_out": _cr_timed_out,
                "completion_repair_exception_type": _cr_exc_type,
                "completion_repair_fast_profile_selected": bool(_cr_fast_runtime),
                "completion_repair_fast_profile_fallback": _cr_fast_fallback,
            },
        )
        raise
    finally:
        if _cr_fast_runtime is not None and hasattr(
            _cr_fast_runtime, "release_runtime_workspace_binding"
        ):
            _cr_fast_runtime.release_runtime_workspace_binding()

    # Generation can outlive Stop or a Session-generation handoff.
    if require_active_attempt is not None:
        require_active_attempt()

    repair_output = _extract_completion_repair_json_text(
        repair_plan_result.get("output", "{}")
    )
    success, repair_data, strategy_info = _parse_completion_repair_json(repair_output)
    completion_evidence_path = None
    response_evidence = (repair_plan_result.get("diagnostics") or {}).get(
        "provider_response_evidence"
    )
    if isinstance(response_evidence, dict):
        completion_evidence_path = response_evidence.get("path")

    def _record_completion_parse_outcome(**values: Any) -> None:
        if not completion_evidence_path:
            return
        try:
            from app.services.observability.planning_provider_evidence import (
                PlanningRepairResponseEvidence,
            )

            evidence = PlanningRepairResponseEvidence.load(completion_evidence_path)
            evidence.record_stage_outcome("completion_repair_parse", values)
        except Exception:
            # Evidence persistence is best effort and does not change the
            # Completion Repair result.
            return

    if not success:
        fallback_output = _extract_completion_repair_json_text(repair_plan_result)
        if fallback_output and fallback_output != repair_output:
            repair_output = fallback_output
            success, repair_data, strategy_info = _parse_completion_repair_json(
                fallback_output
            )

    _record_completion_parse_outcome(
        extraction_status="present" if repair_output else "empty",
        parse_status="accepted" if success else "failed",
        strategy=strategy_info,
        output_chars=len(repair_output),
        output_sha256=hashlib.sha256(repair_output.encode("utf-8")).hexdigest(),
    )

    if not success:
        repair_generated_details["repair_contract_summary"] = (
            _completion_repair_contract_summary(
                extraction_status="present" if repair_output else "empty",
                parse_status="failed",
                canonical_contract_status="not_reached",
                verification_safety_reason=strategy_info,
            )
        )
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.REPAIR_GENERATED,
            details=repair_generated_details,
        )
        logger.warning(
            "[ORCHESTRATION] Completion repair step generation failed to parse: %s",
            strategy_info,
        )
        return {
            "status": "failed",
            "reason": f"repair_step_parse_failed:{strategy_info}",
        }

    canonical_repair_data = _canonicalize_completion_repair_envelope(
        repair_data, next_step_number
    )
    repair_step = (
        _extract_completion_repair_step(canonical_repair_data, next_step_number)
        if canonical_repair_data is not None
        else None
    )
    _record_completion_parse_outcome(
        extraction_status="present" if repair_output else "empty",
        parse_status="accepted",
        canonical_contract_status="accepted" if repair_step is not None else "rejected",
        canonical_contract_reason=(
            None if repair_step is not None else "repair_step_invalid_contract"
        ),
        repair_step_index=next_step_number if repair_step is not None else None,
    )
    if repair_step is None:
        repair_generated_details["repair_contract_summary"] = (
            _completion_repair_contract_summary(
                extraction_status="present" if repair_output else "empty",
                parse_status="accepted",
                canonical_contract_status="rejected",
                verification_safety_reason="repair_step_invalid_contract",
            )
        )
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.REPAIR_GENERATED,
            details=repair_generated_details,
        )
        logger.warning(
            "[ORCHESTRATION] Completion repair JSON failed canonical envelope validation"
        )
        return {
            "status": "failed",
            "reason": "repair_step_invalid_contract",
        }

    if not repair_step.get("commands") and not repair_step.get("ops"):
        repair_generated_details["repair_contract_summary"] = (
            _completion_repair_contract_summary(
                extraction_status="present" if repair_output else "empty",
                parse_status="accepted",
                canonical_contract_status="accepted",
                verification_safety_reason="repair_step_missing_commands_or_ops",
                repair_step=repair_step,
            )
        )
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.REPAIR_GENERATED,
            details=repair_generated_details,
        )
        return {"status": "failed", "reason": "repair_step_missing_commands_or_ops"}

    verification_command = str(repair_step.get("verification") or "").strip()
    verification_is_safe = _is_simple_verification_command(
        verification_command,
        project_dir=Path(orchestration_state.project_dir),
    )
    repair_generated_details["repair_contract_summary"] = (
        _completion_repair_contract_summary(
            extraction_status="present" if repair_output else "empty",
            parse_status="accepted",
            canonical_contract_status="accepted",
            verification_command=verification_command,
            verification_safety_status=(
                "accepted" if verification_is_safe else "rejected"
            ),
            verification_safety_reason=(
                None
                if verification_is_safe
                else "completion_repair_verification_command_unsafe"
            ),
            repair_step=repair_step,
        )
    )
    append_orchestration_event(
        project_dir=control_state_of(orchestration_state),
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        event_type=EventType.REPAIR_GENERATED,
        details=repair_generated_details,
    )
    if not verification_is_safe:
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.REPAIR_REJECTED,
            details={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "reason": "completion_repair_verification_command_unsafe",
                "verification_command_valid": False,
                "verification_command": verification_command[:1000],
                "repair_contract_summary": repair_generated_details[
                    "repair_contract_summary"
                ],
            },
        )
        return {
            "status": "failed",
            "reason": "completion_repair_verification_command_unsafe",
        }

    invalid_paths = _completion_repair_invalid_paths(
        repair_step=repair_step,
        project_dir=Path(orchestration_state.project_dir),
        repair_authorized_scope=(
            repair_authorized_scope(accepted_path_authority)
            if accepted_path_authority is not None
            else None
        ),
    )
    if invalid_paths:
        logger.warning(
            "[ORCHESTRATION] Completion repair step referenced inventory-missing paths: %s",
            invalid_paths[:10],
        )
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.REPAIR_REJECTED,
            details={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "reason": "inventory_guard",
                "invalid_paths": invalid_paths[:10],
            },
        )
        return {
            "status": "failed",
            "reason": "repair_step_inventory_guard_rejected:"
            + ", ".join(invalid_paths[:10]),
        }

    signature_guard_result = check_completion_repair_signature_contract(
        project_dir=Path(orchestration_state.project_dir),
        ops=repair_step.get("ops"),
    )
    signature_guard_details = completion_repair_signature_violation_event_details(
        signature_guard_result
    )
    if signature_guard_result.violations:
        logger.warning(
            "[ORCHESTRATION] Completion repair rejected by signature guard: %s",
            signature_guard_details["completion_repair_signature_violation_types"],
        )
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.REPAIR_REJECTED,
            details={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "reason": COMPLETION_REPAIR_SIGNATURE_VIOLATION_REASON,
                **signature_guard_details,
            },
        )
        orchestration_state.status = OrchestrationStatus.ABORTED
        orchestration_state.abort_reason = COMPLETION_REPAIR_SIGNATURE_VIOLATION_REASON
        task.error_message = COMPLETION_REPAIR_SIGNATURE_VIOLATION_REASON
        task_execution = (
            db.query(TaskExecution)
            .filter(TaskExecution.id == ctx.task_execution_id)
            .first()
            if ctx.task_execution_id
            else None
        )
        mark_task_attempt_failed(
            task=task,
            session_task_link=ctx.session_task_link,
            task_execution=task_execution,
            error_message=COMPLETION_REPAIR_SIGNATURE_VIOLATION_REASON,
            completed_at=datetime.now(UTC),
            workspace_status="blocked",
        )
        if session:
            mark_session_paused(
                session,
                alert_level="error",
                alert_message=COMPLETION_REPAIR_SIGNATURE_VIOLATION_REASON,
            )
        save_orchestration_checkpoint_fn(
            db, ctx.session_id, ctx.task_id, ctx.prompt, orchestration_state
        )
        db.commit()
        emit_live(
            "ERROR",
            "[ORCHESTRATION] Completion repair rejected before execution by signature contract guard",
            metadata={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "reason": COMPLETION_REPAIR_SIGNATURE_VIOLATION_REASON,
                **signature_guard_details,
            },
        )
        return {
            "status": "failed",
            "reason": COMPLETION_REPAIR_SIGNATURE_VIOLATION_REASON,
        }

    emit_live(
        "INFO",
        "[ORCHESTRATION] Completion repair signature guard completed before execution",
        metadata={
            "phase": OrchestrationPhase.COMPLETION_REPAIR,
            **signature_guard_details,
        },
    )

    save_orchestration_checkpoint_fn(
        db, ctx.session_id, ctx.task_id, ctx.prompt, orchestration_state
    )
    db.commit()

    emit_live(
        "INFO",
        f"[ORCHESTRATION] Executing completion repair step {next_step_number}: {repair_step['description']}",
        metadata={
            "phase": OrchestrationPhase.COMPLETION_REPAIR,
            "step_index": next_step_number,
            "strategy": strategy_info,
        },
    )

    step_started_at = datetime.now(UTC)
    _pre_sig_snapshot: dict = {}
    if repair_step.get("ops"):
        # Direct ops application: apply structured file ops in-process, bypass OpenClaw.
        # Hold the existing completion reservation only during this bounded
        # atomic batch, preventing Stop or a new generation from racing mutation.
        if require_active_attempt is not None:
            require_active_attempt()
        _ops_result = _apply_completion_repair_ops_direct(
            repair_step["ops"],
            Path(orchestration_state.project_dir),
            repair_authorized_scope=(
                repair_authorized_scope(accepted_path_authority)
                if accepted_path_authority is not None
                else None
            ),
        )
        if not repair_step.get("expected_files"):
            repair_step["expected_files"] = _ops_result["applied"]
        repair_exec_result: dict = {
            "status": "completed" if _ops_result["success"] else "failed",
            "output": (
                "Direct ops applied: " + ", ".join(_ops_result["applied"])
                if _ops_result["success"]
                else "Ops application errors: " + "; ".join(_ops_result["errors"][:5])
            ),
            "files_changed": _ops_result["applied"],
        }
        if not _ops_result["success"]:
            repair_exec_result["error"] = "; ".join(_ops_result["errors"][:5])
        if require_active_attempt is not None:
            db.commit()
    else:
        # Command-only path: pre-snapshot Python signatures for post-diff guard.
        _post_diff_py_paths = []
        for expected_file in repair_step.get("expected_files") or []:
            raw_path = str(expected_file or "").strip()
            if not raw_path.endswith(".py"):
                continue
            try:
                _post_diff_py_paths.append(declare(raw_path).value)
            except PathAuthorityError:
                # Preserve an invalid declaration; the snapshot guard will not
                # retarget it into a different, apparently valid source path.
                _post_diff_py_paths.append(raw_path)
        if signature_guard_result.candidate_unavailable and _post_diff_py_paths:
            _pre_sig_snapshot = snapshot_public_python_signatures(
                Path(orchestration_state.project_dir), _post_diff_py_paths
            )

        execution_prompt = assemble_execution_prompt(ctx, repair_step)
        step_timeout_seconds = determine_step_timeout(
            timeout_seconds=ctx.timeout_seconds,
            total_steps=len(orchestration_state.plan),
            execution_profile=ctx.execution_profile,
            step_description=repair_step["description"],
            task_prompt=ctx.prompt,
        )
        repair_exec_result = asyncio.run(
            ctx.runtime_service.execute_task(
                execution_prompt,
                timeout_seconds=step_timeout_seconds,
            )
        )
        repair_exec_result = coerce_execution_step_result(
            repair_exec_result,
            expected_files=repair_step.get("expected_files", []),
            extract_structured_text=extract_structured_text,
        )
        reported_changed_files = _extract_reported_changed_files(
            str(repair_exec_result.get("output", "")),
            Path(orchestration_state.project_dir),
        )
        if reported_changed_files:
            repair_exec_result["files_changed"] = reported_changed_files
            repair_step["expected_files"] = reported_changed_files

        if _pre_sig_snapshot:
            _post_diff_result = check_post_execution_signature_drift(
                _pre_sig_snapshot, Path(orchestration_state.project_dir)
            )
            _post_diff_event_details = (
                completion_repair_signature_violation_event_details(_post_diff_result)
            )
            emit_live(
                "ERROR" if _post_diff_result.violations else "INFO",
                "[COMPLETION_REPAIR] Post-execution signature diff guard completed",
                metadata={
                    "phase": OrchestrationPhase.COMPLETION_REPAIR,
                    **_post_diff_event_details,
                },
            )
            if _post_diff_result.violations:
                logger.warning(
                    "[ORCHESTRATION] Command-only completion repair rejected by post-execution signature diff guard: %s",
                    _post_diff_event_details[
                        "completion_repair_signature_violation_types"
                    ],
                )
                append_orchestration_event(
                    project_dir=control_state_of(orchestration_state),
                    session_id=ctx.session_id,
                    task_id=ctx.task_id,
                    event_type=EventType.REPAIR_REJECTED,
                    details={
                        "phase": OrchestrationPhase.COMPLETION_REPAIR,
                        "reason": COMPLETION_REPAIR_POST_DIFF_VIOLATION_REASON,
                        **_post_diff_event_details,
                    },
                )
                orchestration_state.status = OrchestrationStatus.ABORTED
                orchestration_state.abort_reason = (
                    COMPLETION_REPAIR_POST_DIFF_VIOLATION_REASON
                )
                task.error_message = COMPLETION_REPAIR_POST_DIFF_VIOLATION_REASON
                _post_diff_task_execution = (
                    db.query(TaskExecution)
                    .filter(TaskExecution.id == ctx.task_execution_id)
                    .first()
                    if ctx.task_execution_id
                    else None
                )
                mark_task_attempt_failed(
                    task=task,
                    session_task_link=ctx.session_task_link,
                    task_execution=_post_diff_task_execution,
                    error_message=COMPLETION_REPAIR_POST_DIFF_VIOLATION_REASON,
                    completed_at=datetime.now(UTC),
                    workspace_status="blocked",
                )
                if session:
                    mark_session_paused(
                        session,
                        alert_level="error",
                        alert_message=COMPLETION_REPAIR_POST_DIFF_VIOLATION_REASON,
                    )
                save_orchestration_checkpoint_fn(
                    db, ctx.session_id, ctx.task_id, ctx.prompt, orchestration_state
                )
                db.commit()
                emit_live(
                    "ERROR",
                    "[ORCHESTRATION] Command-only completion repair rejected after execution by post-diff signature drift guard",
                    metadata={
                        "phase": OrchestrationPhase.COMPLETION_REPAIR,
                        "reason": COMPLETION_REPAIR_POST_DIFF_VIOLATION_REASON,
                        **_post_diff_event_details,
                    },
                )
                return {
                    "status": "failed",
                    "reason": COMPLETION_REPAIR_POST_DIFF_VIOLATION_REASON,
                }

    provider_verification = None
    if repair_exec_result.get("status") == "completed":
        verification_result = execute_verification_command(
            project_dir=Path(orchestration_state.project_dir),
            command=verification_command,
            execution_topology=execution_topology,
        )
        verification_output = str(verification_result.get("output") or "")
        provider_verification = {
            "verification_command_valid": True,
            "verification_command": verification_command,
            "verification_exit_code": verification_result.get("returncode"),
            "verification_passed": bool(verification_result.get("success")),
            "verification_output_preview": verification_output[:1000],
        }
        repair_exec_result["skip_declared_verification"] = True
        repair_exec_result["verification_output"] = verification_output

    if repair_step.get("ops"):
        application_succeeded = repair_exec_result.get("status") == "completed"
        assessment = StepExecutionAssessment(
            step_status="success" if application_succeeded else "failed",
            step_output=str(repair_exec_result.get("output") or ""),
            error_message=(
                ""
                if application_succeeded
                else str(repair_exec_result.get("error") or "")
            ),
            missing_files=[],
            stub_files=[],
            tool_failures=[],
            correction_hints=[],
            verification_output=str(
                repair_exec_result.get("verification_output") or ""
            ),
        )
    else:
        assessment = assess_step_execution(
            db=db,
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            project_dir=orchestration_state.project_dir,
            step=repair_step,
            step_result=repair_exec_result,
            step_started_at=step_started_at,
            validation_profile=ctx.validation_profile,
            validation_severity=ctx.validation_severity,
            relaxed_mode=orchestration_state.relaxed_mode,
            execution_topology=execution_topology,
            task_execution_id=ctx.task_execution_id,
        )
    if assessment.validation_verdict:
        record_validation_verdict(
            db,
            ctx.session_id,
            ctx.task_id,
            orchestration_state,
            assessment.validation_verdict,
            step_number=next_step_number,
        )
        db.commit()

    step_record = StepResult(
        step_number=next_step_number,
        status=assessment.step_status,
        output=assessment.step_output[:1000],
        verification_output=repair_exec_result.get("verification_output", ""),
        files_changed=repair_exec_result.get(
            "files_changed", repair_step.get("expected_files", [])
        ),
        error_message=assessment.error_message,
        attempt=1,
    )

    if assessment.step_status == "success":
        orchestration_state.record_success(step_record)
        task.current_step = len(orchestration_state.plan)
        save_orchestration_checkpoint_fn(
            db, ctx.session_id, ctx.task_id, ctx.prompt, orchestration_state
        )
        db.commit()
        emit_live(
            "INFO",
            f"[ORCHESTRATION] Completion repair step {next_step_number} completed successfully",
            metadata={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "step_index": next_step_number,
            },
        )
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=ctx.session_id,
            task_id=ctx.task_id,
            event_type=EventType.REPAIR_APPLIED,
            details={
                "phase": OrchestrationPhase.COMPLETION_REPAIR,
                "step_index": next_step_number,
                "expected_files": repair_step.get("expected_files", [])[:20],
                **(provider_verification or {}),
            },
        )
        return {
            "status": "success",
            "step": repair_step,
            "provider_verification": provider_verification,
        }

    orchestration_state.record_failure(step_record)
    task.error_message = assessment.error_message[:2000]
    if session:
        mark_session_paused(
            session,
            alert_level="error",
            alert_message=f"Completion repair failed: {assessment.error_message[:1800]}",
        )
    save_orchestration_checkpoint_fn(
        db, ctx.session_id, ctx.task_id, ctx.prompt, orchestration_state
    )
    db.commit()
    emit_live(
        "ERROR",
        f"[ORCHESTRATION] Completion repair step {next_step_number} failed",
        metadata={
            "phase": OrchestrationPhase.COMPLETION_REPAIR,
            "step_index": next_step_number,
            "error": assessment.error_message[:1000],
        },
    )
    append_orchestration_event(
        project_dir=control_state_of(orchestration_state),
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        event_type=EventType.REPAIR_REJECTED,
        details={
            "phase": OrchestrationPhase.COMPLETION_REPAIR,
            "reason": assessment.error_message[:400],
            "step_index": next_step_number,
        },
    )
    return {"status": "failed", "reason": assessment.error_message}


_EVALUATOR_PASS_LINE = re.compile(
    r"^[\s*_#>-]*VERDICT[\s*_]*:[\s*_]*PASS[\s*_.]*$", re.IGNORECASE | re.MULTILINE
)
_EVALUATOR_VERDICT_LINE = re.compile(
    r"^[\s*_#>-]*VERDICT[\s*_]*:", re.IGNORECASE | re.MULTILINE
)


def _evaluator_pass_stated(output: str) -> bool:
    """P50-CORE-15: PASS only from the final answer, never from reasoning.

    Text up to the last ``</think>`` and from an unclosed ``<think>`` on is
    reasoning, whether or not the provider honored thinking-off.  The answer
    must hold exactly one standalone verdict line, and it must be PASS.
    """

    answer = output or ""
    close = answer.lower().rfind("</think>")
    if close >= 0:
        answer = answer[close + len("</think>") :]
    opened = answer.lower().find("<think>")
    if opened >= 0:
        answer = answer[:opened]
    return len(_EVALUATOR_VERDICT_LINE.findall(answer)) == 1 and bool(
        _EVALUATOR_PASS_LINE.search(answer)
    )


_EVALUATOR_DIFF_MAX_FILES = 12
_EVALUATOR_DIFF_MAX_FILE_BYTES = 16_000
_EVALUATOR_DIFF_MAX_CHARS = 12_000
_EVALUATOR_VERIFICATION_MAX_CHARS = 1_200


def _evaluator_file_path(root: Any, relative_path: str) -> Optional[Path]:
    """Resolve one Candidate evidence path without granting filesystem authority."""

    if not root or not relative_path:
        return None
    root_path = Path(str(root)).resolve()
    candidate = (root_path / str(relative_path)).resolve()
    try:
        candidate.relative_to(root_path)
    except ValueError:
        return None
    return candidate


def _read_evaluator_file(
    root: Any, relative_path: str
) -> tuple[bool, Optional[str], Optional[str], bool]:
    """Read bounded text and the full hash of one canonical evidence file."""

    path = _evaluator_file_path(root, relative_path)
    if path is None or not path.is_file():
        return False, None, None, False
    try:
        raw = path.read_bytes()
    except OSError:
        return False, None, None, False
    digest = hashlib.sha256(raw).hexdigest()
    truncated = len(raw) > _EVALUATOR_DIFF_MAX_FILE_BYTES
    bounded = raw[:_EVALUATOR_DIFF_MAX_FILE_BYTES]
    return True, bounded.decode("utf-8", errors="replace"), digest, truncated


def _build_evaluator_candidate_evidence(
    candidate_evidence: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Project the persisted ChangeSet artifact into bounded factual evidence."""

    payload = candidate_evidence or {}
    change_set = payload.get("change_set") if isinstance(payload, dict) else None
    if not isinstance(change_set, dict):
        return {
            "authority": "persisted_task_execution_change_set_artifact",
            "status": "unavailable",
            "reason": "candidate_change_set_not_supplied",
        }

    artifact_path = change_set.get("artifact_path")
    snapshot_path = change_set.get("snapshot_path")
    paths = list(
        dict.fromkeys(
            str(path)
            for key in ("added_files", "modified_files", "deleted_files")
            for path in (change_set.get(key) or [])
            if str(path).strip()
        )
    )
    files: list[Dict[str, Any]] = []
    diff_parts: list[str] = []
    diff_chars = 0
    truncated = False
    incomplete = False
    for relative_path in paths[:_EVALUATOR_DIFF_MAX_FILES]:
        before_present, before_text, before_hash, before_truncated = (
            _read_evaluator_file(snapshot_path, relative_path)
        )
        candidate_present, candidate_text, candidate_hash, candidate_truncated = (
            _read_evaluator_file(artifact_path, relative_path)
        )
        before_lines = (
            before_text.splitlines(keepends=True) if before_present else ["<missing>\n"]
        )
        candidate_lines = (
            candidate_text.splitlines(keepends=True)
            if candidate_present
            else ["<missing>\n"]
        )
        diff = "".join(
            difflib.unified_diff(
                before_lines,
                candidate_lines,
                fromfile=f"BASELINE/{relative_path}",
                tofile=f"CANDIDATE/{relative_path}",
                lineterm="\n",
            )
        )
        remaining = _EVALUATOR_DIFF_MAX_CHARS - diff_chars
        if len(diff) > remaining:
            truncated = True
        if remaining > 0:
            diff_parts.append(diff[:remaining])
            diff_chars += min(len(diff), remaining)
        truncated = truncated or before_truncated or candidate_truncated
        expected_before = relative_path not in (change_set.get("added_files") or [])
        expected_candidate = relative_path not in (
            change_set.get("deleted_files") or []
        )
        incomplete = incomplete or (expected_before and not before_present)
        incomplete = incomplete or (expected_candidate and not candidate_present)
        files.append(
            {
                "path": relative_path,
                "before_present": before_present,
                "candidate_present": candidate_present,
                "before_sha256": before_hash,
                "candidate_sha256": candidate_hash,
                "content_truncated": before_truncated or candidate_truncated,
            }
        )

    omitted_files = max(0, len(paths) - _EVALUATOR_DIFF_MAX_FILES)
    if omitted_files:
        truncated = True
    if diff_chars >= _EVALUATOR_DIFF_MAX_CHARS:
        truncated = True
    status = (
        "complete"
        if artifact_path and not truncated and not incomplete
        else "bounded_or_incomplete"
    )
    return {
        "authority": "persisted_task_execution_change_set_artifact",
        "status": status,
        "change_set_id": change_set.get("change_set_id"),
        "task_execution_id": change_set.get("task_execution_id"),
        "artifact_manifest_path": change_set.get("artifact_manifest_path"),
        "artifact_path": artifact_path,
        "modified_files": list(change_set.get("modified_files") or []),
        "added_files": list(change_set.get("added_files") or []),
        "deleted_files": list(change_set.get("deleted_files") or []),
        "files": files,
        "unified_diff": "".join(diff_parts),
        "files_omitted": omitted_files,
        "truncated": truncated,
        "incomplete": incomplete,
    }


def _build_evaluator_verification_evidence(
    orchestration_state: Any, validation: Any
) -> Dict[str, Any]:
    """Project deterministic validation and post-step results for the evaluator."""

    if isinstance(validation, dict):
        details = validation.get("details") or {}
        validation_status = validation.get("status")
        candidate_identity = validation.get("candidate_identity")
    else:
        details = getattr(validation, "details", None) or {}
        validation_status = getattr(validation, "status", None)
        candidate_identity = getattr(validation, "candidate_identity", None)
    raw_quality = details.get("validation_evidence") or {}
    quality_keys = (
        "command_quality",
        "applicable_command_quality",
        "verification_insufficient",
        "requires_independent_evidence",
        "has_independent_regression_test",
        "verification_invalidated_by_later_mutation",
        "command_quality_by_step",
        "semantic_violation_codes",
    )
    quality = {key: raw_quality[key] for key in quality_keys if key in raw_quality}
    plan_by_step = {
        item.get("step_number"): item
        for item in (getattr(orchestration_state, "plan", None) or [])
        if isinstance(item, dict)
    }
    steps: list[Dict[str, Any]] = []
    for result in (getattr(orchestration_state, "execution_results", None) or [])[:20]:
        if isinstance(result, dict):
            step_number = result.get("step_number")
            status = result.get("status")
            files_changed = result.get("files_changed") or []
            verification_output = result.get("verification_output")
            error_message = result.get("error_message") or result.get("error")
        else:
            step_number = getattr(result, "step_number", None)
            status = getattr(result, "status", None)
            files_changed = getattr(result, "files_changed", []) or []
            verification_output = getattr(result, "verification_output", "")
            error_message = getattr(result, "error_message", "")
        plan_step = plan_by_step.get(step_number) or {}
        steps.append(
            {
                "step_number": step_number,
                "status": str(status or ""),
                "verification_command": str(plan_step.get("verification") or ""),
                "files_changed": [str(path) for path in files_changed[:20]],
                "verification_output": str(verification_output or "")[
                    :_EVALUATOR_VERIFICATION_MAX_CHARS
                ],
                "error": str(error_message or "")[:500],
            }
        )
    return {
        "authority": "deterministic_candidate_validator_and_execution_records",
        "validation_status": validation_status,
        "candidate_identity": candidate_identity,
        "quality": quality,
        "steps": steps,
        "independent_evidence": {
            key: quality[key]
            for key in (
                "requires_independent_evidence",
                "has_independent_regression_test",
            )
            if key in quality
        },
    }


def _run_evaluator(
    *,
    runtime_service: Any,
    orchestration_state: Any,
    prompt: str,
    summary: str,
    task_execution_id: Optional[int] = None,
    candidate_evidence: Optional[Dict[str, Any]] = None,
    verification_evidence: Any = None,
    emit_live: Any,
    logger: Any,
) -> Dict[str, Any]:
    """Run an independent QA evaluation pass after structural validation passes.

    The evaluator is intentionally separate from the generator: it receives the
    task goal, the execution record, and the summary, then grades the result
    against concrete criteria. Any non-PASS verdict (NEEDS_REVIEW, UNKNOWN,
    ERROR) is surfaced to callers so auto-publish paths can hold the workspace
    for review before promotion.
    """
    evaluator_invocation_id = uuid.uuid4().hex
    evaluator_diagnostics: Optional[Dict[str, Any]] = None
    runtime_result: Any = None
    runtime_exception: Optional[BaseException] = None
    durable_diagnostics_written = False

    def persist_diagnostics(verdict: str, diagnostics: Dict[str, Any]) -> None:
        nonlocal durable_diagnostics_written
        append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=getattr(orchestration_state, "session_id", None),
            task_id=getattr(orchestration_state, "task_id", None),
            event_type=EventType.EVALUATOR_RESULT,
            details={
                "verdict": verdict,
                "reasoning_artifact_used": bool(
                    getattr(orchestration_state, "reasoning_artifact", None)
                ),
                "evaluator_diagnostics": diagnostics,
            },
            phase="evaluation",
            coordinator="CompletionCoordinator",
        )
        durable_diagnostics_written = True

    try:
        reasoning_artifact = (
            getattr(orchestration_state, "reasoning_artifact", None) or {}
        )
        reasoning_summary = json.dumps(
            {
                "intent": reasoning_artifact.get("intent"),
                "planned_actions": list(
                    reasoning_artifact.get("planned_actions") or []
                )[:6],
                "verification_plan": list(
                    reasoning_artifact.get("verification_plan") or []
                )[:6],
            },
            ensure_ascii=True,
            indent=2,
        )
        plan_intent = json.dumps(
            list(getattr(orchestration_state, "plan", None) or [])[:10],
            ensure_ascii=True,
            indent=2,
            default=str,
        )
        steps_text = "\n".join(
            (
                f"- {r.get('step_title', r.get('step', ''))}: {r.get('status', '')}"
                if isinstance(r, dict)
                else f"- {r}"
            )
            for r in (orchestration_state.execution_results or [])
        )
        changed_files_text = "\n".join(
            f"- {f}"
            for f in (getattr(orchestration_state, "changed_files", []) or [])[:30]
        )
        actual_candidate = _build_evaluator_candidate_evidence(candidate_evidence)
        verification = _build_evaluator_verification_evidence(
            orchestration_state, verification_evidence
        )
        evaluator_prompt = (
            "You are an independent QA evaluator. Grade the following completed task.\n\n"
            f"## TASK_OBJECTIVE\n{prompt}\n\n"
            "## PLAN_INTENT (advisory; not proof of implementation)\n"
            f"{plan_intent}\n\n"
            "## MODEL_GENERATED_SUMMARY (advisory only)\n"
            f"Control-plane reasoning artifact:\n{reasoning_summary}\n\n"
            f"## Steps executed\n{steps_text or '(none recorded)'}\n\n"
            f"## Files changed\n{changed_files_text or '(none recorded)'}\n\n"
            f"Agent summary:\n{summary[:600] or '(no summary)'}\n\n"
            "## ACTUAL_CANDIDATE_CHANGE (AUTHORITATIVE_CANDIDATE_EVIDENCE)\n"
            f"{json.dumps(actual_candidate, ensure_ascii=True, indent=2)}\n\n"
            "## VERIFICATION_EVIDENCE (AUTHORITATIVE_VERIFICATION_EVIDENCE)\n"
            f"{json.dumps(verification, ensure_ascii=True, indent=2)}\n\n"
            "## VERIFICATION_QUALITY\n"
            f"{json.dumps(verification.get('quality') or {}, ensure_ascii=True, indent=2)}\n\n"
            "## INDEPENDENT_EVIDENCE\n"
            f"{json.dumps(verification.get('independent_evidence') or {}, ensure_ascii=True, indent=2)}\n\n"
            "Plan intent is not proof of implementation. Smoke or structural verification is not proof of Product behavior. "
            "If authoritative Candidate evidence is unavailable, bounded, truncated, or conflicts with a claim, return NEEDS_REVIEW and do not award unsupported correctness credit.\n\n"
            "## Evaluation criteria\n"
            "1. **Goal coverage** – Does the work address the full task goal? (0–3)\n"
            "   Check alignment with the reasoning artifact intent and planned actions.\n"
            "2. **No regressions** – Are there signs of broken functionality? (0–2)\n"
            "3. **Code quality** – Is the implementation complete, not stubbed? (0–2)\n"
            "4. **File correctness** – Do the changed files match what the task requires? (0–3)\n\n"
            "Return only the following format. Do not include a preamble, heading, explanation, or Markdown code fence.\n"
            "Use exactly one score field per line, exactly one total score line, exactly one standalone verdict line, and a separate notes line.\n"
            "SCORES:\n"
            "goal=X/3\n"
            "regressions=X/2\n"
            "quality=X/2\n"
            "files=X/3\n"
            "TOTAL: X/10\n"
            "VERDICT: PASS or NEEDS_REVIEW\n"
            "NOTES: <brief explanation>\n"
            "The verdict line must begin at the start of its own line and contain only VERDICT: PASS or VERDICT: NEEDS_REVIEW. Do not put a verdict inline with another field.\n"
            "NOTES must be the final content line. After the notes line, output only permitted trailing whitespace.\n"
        )
        execute_task = runtime_service.execute_task
        runtime_kwargs: Dict[str, Any] = {
            "timeout_seconds": COMPLETION_REPAIR_TIMEOUT_SECONDS
        }
        try:
            execute_parameters = inspect.signature(execute_task).parameters
        except (TypeError, ValueError):
            execute_parameters = {}
        accepts_extra_keywords = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in execute_parameters.values()
        )
        # Diagnostic capture is an optional runtime capability. Keep older or
        # test runtimes callable while passing the metadata to OpenClaw, whose
        # execute_task signature explicitly supports these keywords.
        diagnostic_kwargs: Dict[str, Any] = {
            "diagnostic_label": "EVALUATOR_RESPONSE_EVIDENCE",
            "diagnostic_metadata": {
                "task_execution_id": task_execution_id,
                "evaluator_invocation_id": evaluator_invocation_id,
            },
        }
        # P50-CORE-13: like Discovery on this runtime, the evaluator takes the
        # reasoning control of Planning's generation contract where the backend
        # declares one, so reasoning cannot consume the verdict. Backends
        # without the contract keep their exact call.
        from app.services.agents.runtime_invocation import RuntimeInvocationOptions
        from app.services.orchestration.planning.planner import PlannerService

        generation_contract = PlannerService.planning_generation_invocation_options(
            runtime_service
        )
        if generation_contract is not None:
            diagnostic_kwargs["invocation_options"] = RuntimeInvocationOptions(
                reasoning_enabled=generation_contract.reasoning_enabled
            )
        for name, value in diagnostic_kwargs.items():
            parameter = execute_parameters.get(name)
            if accepts_extra_keywords or (
                parameter is not None
                and parameter.kind
                in {
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                }
            ):
                runtime_kwargs[name] = value
        runtime_result = asyncio.run(execute_task(evaluator_prompt, **runtime_kwargs))
        runtime_status = (
            runtime_result.get("status") if isinstance(runtime_result, dict) else None
        )
        evaluator_diagnostics = _build_evaluator_response_diagnostics(
            runtime_result=runtime_result,
            runtime_exception=None,
            task_execution_id=task_execution_id,
            evaluator_invocation_id=evaluator_invocation_id,
            runtime_status=runtime_status,
        )
        if runtime_status != "completed":
            error = (
                "Evaluator runtime did not report successful completion "
                f"(status={runtime_status!r})"
            )
            persist_diagnostics("ERROR", evaluator_diagnostics)
            logger.warning(
                "[EVALUATOR] QA runtime returned non-success status: %r",
                runtime_status,
            )
            return {
                "verdict": "ERROR",
                "error": error,
                "diagnostics": evaluator_diagnostics,
            }
        eval_output = (
            runtime_result.get("output", "")
            if isinstance(runtime_result, dict)
            else str(runtime_result)
        )
        # PASS must be stated explicitly by the evaluator.  Empty or
        # non-assessment output is UNKNOWN, never a Product-defaulted PASS.
        verdict = "UNKNOWN"
        if "VERDICT: NEEDS_REVIEW" in eval_output.upper():
            verdict = "NEEDS_REVIEW"
        elif _evaluator_pass_stated(eval_output):
            verdict = "PASS"
        log_level = "INFO" if verdict == "PASS" else "WARN"
        persist_diagnostics(verdict, evaluator_diagnostics)
        try:
            emit_live(
                log_level,
                f"[EVALUATOR] QA verdict: {verdict}",
                metadata={
                    "phase": "evaluation",
                    "verdict": verdict,
                    "evaluator_diagnostics": evaluator_diagnostics,
                },
            )
        except Exception as emit_error:
            logger.warning(
                "[EVALUATOR] live diagnostic notification failed: %s",
                type(emit_error).__name__,
            )
        return {
            "verdict": verdict,
            "output": eval_output[:800],
            "diagnostics": evaluator_diagnostics,
            "candidate_evidence_status": actual_candidate["status"],
        }
    except asyncio.CancelledError as e:
        runtime_exception = e
        evaluator_diagnostics = _build_evaluator_response_diagnostics(
            runtime_result=runtime_result,
            runtime_exception=e,
            task_execution_id=task_execution_id,
            evaluator_invocation_id=evaluator_invocation_id,
            runtime_status=None,
        )
        if not durable_diagnostics_written:
            try:
                persist_diagnostics("ERROR", evaluator_diagnostics)
            except Exception as persistence_error:
                logger.warning(
                    "[EVALUATOR] diagnostic evidence persistence failed: %s",
                    type(persistence_error).__name__,
                )
        logger.warning("[EVALUATOR] QA execution interrupted")
        return {
            "verdict": "ERROR",
            "error": "Evaluator execution interrupted",
            "diagnostics": evaluator_diagnostics,
        }
    except Exception as e:
        runtime_exception = e
        evaluator_diagnostics = evaluator_diagnostics or (
            _build_evaluator_response_diagnostics(
                runtime_result=runtime_result,
                runtime_exception=e,
                task_execution_id=task_execution_id,
                evaluator_invocation_id=evaluator_invocation_id,
                runtime_status=(
                    runtime_result.get("status")
                    if isinstance(runtime_result, dict)
                    else None
                ),
            )
        )
        if not durable_diagnostics_written:
            try:
                persist_diagnostics("ERROR", evaluator_diagnostics)
            except Exception as persistence_error:
                logger.warning(
                    "[EVALUATOR] diagnostic evidence persistence failed: %s",
                    type(persistence_error).__name__,
                )
        logger.warning("[EVALUATOR] QA evaluation failed: %s", type(e).__name__)
        return {
            "verdict": "ERROR",
            "error": f"Evaluator execution failed ({type(e).__name__})",
            "diagnostics": evaluator_diagnostics,
        }


def _build_evaluator_response_diagnostics(
    *,
    runtime_result: Any,
    runtime_exception: Optional[BaseException],
    task_execution_id: Optional[int],
    evaluator_invocation_id: str,
    runtime_status: Optional[str],
) -> Dict[str, Any]:
    runtime_details: Dict[str, Any] = {}
    if isinstance(runtime_result, dict):
        candidate = runtime_result.get("runtime_diagnostics")
        if isinstance(candidate, dict):
            runtime_details = candidate
    if not runtime_details and runtime_exception is not None:
        candidate = getattr(runtime_exception, "runtime_diagnostics", None)
        if isinstance(candidate, dict):
            runtime_details = candidate
    response_details = runtime_details.get("response_diagnostics")
    if not isinstance(response_details, dict):
        response_details = {}

    timed_out = bool(
        runtime_details.get("timed_out") or runtime_details.get("no_output_timeout")
    ) or isinstance(runtime_exception, TimeoutError)
    interrupted = (
        bool(runtime_details.get("cancelled"))
        or (runtime_details.get("activity_classification") == "caller_cancelled")
        or isinstance(runtime_exception, asyncio.CancelledError)
    )
    diagnostic_category = response_details.get("diagnostic_category")
    if timed_out:
        diagnostic_category = "TIMEOUT"
    elif interrupted:
        diagnostic_category = "INTERRUPTED"

    allowed_categories = {
        "EMPTY_STDOUT",
        "STDERR_DIAGNOSTIC_ONLY",
        "JSON_PARSE_FAILED",
        "UNSUPPORTED_RESPONSE_ENVELOPE",
        "EMPTY_ASSISTANT_CONTENT",
        "TIMEOUT",
        "INTERRUPTED",
        "VALID_ASSISTANT_CONTENT_EXTRACTED",
    }
    if diagnostic_category not in allowed_categories:
        diagnostic_category = None

    allowed_fields = {
        "finalAssistantVisibleText",
        "final_assistant_visible_text",
        "text",
        "output_text",
        "content_text",
        "content",
        "message",
        "payloads",
    }
    recognized_fields_value = response_details.get(
        "recognized_assistant_content_fields"
    )
    recognized_fields = (
        [field for field in recognized_fields_value if field in allowed_fields]
        if isinstance(recognized_fields_value, list)
        else None
    )
    selected_field = response_details.get("selected_assistant_content_field")
    if selected_field not in allowed_fields | {
        "GENERIC_TEXT_FALLBACK",
        "PLAIN_TEXT_FALLBACK",
        "JSON_STRING",
    }:
        selected_field = None
    selected_source = response_details.get("selected_assistant_content_source")
    if selected_source not in {"stdout", "stderr"}:
        selected_source = None

    return {
        "task_execution_id": task_execution_id,
        "evaluator_invocation_id": evaluator_invocation_id,
        "cli_return_code": (
            runtime_details.get("return_code")
            if type(runtime_details.get("return_code")) is int
            else None
        ),
        "runtime_duration_seconds": runtime_details.get("duration_seconds"),
        "timeout_category": ("TIMEOUT" if timed_out else None),
        "interruption_category": ("CALLER_CANCELLED" if interrupted else None),
        "stdout_byte_length": runtime_details.get("stdout_byte_length"),
        "stderr_byte_length": runtime_details.get("stderr_byte_length"),
        "stdout_sha256": runtime_details.get("stdout_sha256"),
        "stderr_sha256": runtime_details.get("stderr_sha256"),
        "json_parsing_outcome": response_details.get("json_parsing_outcome"),
        "parsed_envelope_type": response_details.get("parsed_envelope_type"),
        "recognized_assistant_content_fields": recognized_fields,
        "selected_assistant_content_source": selected_source,
        "selected_assistant_content_field": selected_field,
        "assistant_content_nonempty": (
            response_details.get("assistant_content_nonempty")
            if type(response_details.get("assistant_content_nonempty")) is bool
            else None
        ),
        "diagnostic_category": diagnostic_category,
        "extraction_failure_category": (
            None
            if diagnostic_category == "VALID_ASSISTANT_CONTENT_EXTRACTED"
            else diagnostic_category
        ),
        "final_runtime_status": runtime_status,
        "capture_policy": "metadata_only",
    }


_PROGRESS_NOTES_COMMANDS_CAP = 10
_PROGRESS_NOTES_COMMAND_MAX_CHARS = 120


def _extract_progress_notes_commands(orchestration_state: Any) -> list:
    """Return deduplicated command strings from successfully completed plan steps.

    Correlates plan step commands with execution_results (success-only) by
    step_number. Caps at _PROGRESS_NOTES_COMMANDS_CAP entries.
    """
    successful_step_numbers: set = set()
    for r in getattr(orchestration_state, "execution_results", None) or []:
        n = (
            r.step_number
            if hasattr(r, "step_number")
            else (r.get("step_number") if isinstance(r, dict) else None)
        )
        if n is not None:
            successful_step_numbers.add(n)

    seen: set = set()
    commands: list = []
    for step in getattr(orchestration_state, "plan", None) or []:
        if not isinstance(step, dict):
            continue
        if step.get("step_number") not in successful_step_numbers:
            continue
        for cmd in step.get("commands") or []:
            cmd = str(cmd or "").strip()
            if cmd and cmd not in seen:
                seen.add(cmd)
                commands.append(cmd)
                if len(commands) >= _PROGRESS_NOTES_COMMANDS_CAP:
                    return commands
    return commands


def _write_progress_notes(
    *,
    orchestration_state: Any,
    task: Any,
    prompt: str,
    summary: str,
    logger: Any,
) -> None:
    """Append a structured completion entry to .agent/progress_notes.md.

    This replaces git commits as the session artifact bridge when the project is
    not version-controlled.  The orient phase in worker.py reads this file before
    planning to give the next run full context on what was already done.
    """
    try:
        project_dir = getattr(orchestration_state, "project_dir", None)
        if not project_dir:
            return
        notes_dir = Path(project_dir) / ".agent"
        notes_dir.mkdir(parents=True, exist_ok=True)
        ensure_shared_permissions(notes_dir)
        notes_path = notes_dir / "progress_notes.md"

        completed_steps = [
            r.get("step_title", r.get("step", "")) if isinstance(r, dict) else str(r)
            for r in (orchestration_state.execution_results or [])
        ]
        changed_files = getattr(orchestration_state, "changed_files", []) or []
        task_title = getattr(task, "title", "") or prompt[:80]

        entry_lines = [
            f"\n## {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')} — {task_title}",
            "",
            f"**Steps completed ({len(completed_steps)}):**",
        ]
        for step in completed_steps[:20]:
            entry_lines.append(f"- {step}")
        if changed_files:
            entry_lines.append("")
            entry_lines.append(f"**Files changed ({len(changed_files)}):**")
            for f in changed_files[:30]:
                entry_lines.append(f"- {f}")
        if summary:
            entry_lines.append("")
            entry_lines.append("**Summary:**")
            entry_lines.append(summary[:800])
        known_good_cmds = _extract_progress_notes_commands(orchestration_state)
        if known_good_cmds:
            entry_lines.append("")
            entry_lines.append("**Known good commands:**")
            for cmd in known_good_cmds:
                entry_lines.append(f"- {cmd[:_PROGRESS_NOTES_COMMAND_MAX_CHARS]}")
        entry_lines.append("")

        with open(notes_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(entry_lines))
        ensure_shared_permissions(notes_path)
        logger.info("[PROGRESS] Progress notes written to %s", notes_path)
    except Exception as e:
        logger.warning("[PROGRESS] Failed to write progress notes: %s", e)

    try:
        from app.services.orchestration.repo_memory import write_repo_memory

        write_repo_memory(
            project_dir=getattr(orchestration_state, "project_dir", None),
            _logger=logger,
        )
    except Exception as exc:
        logger.warning("[REPO_MEMORY] Unexpected error during write: %s", exc)
