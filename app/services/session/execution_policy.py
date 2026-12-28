"""DB-backed execution retry, failure classification, and stale attempt resolution."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import TaskExecution, TaskStatus

_RETRY_EXEMPT_CATEGORIES = {
    "discovery_terminal_failure",
    "planning_failure",
    "planning_source_missing",
    "governance_hold",
    "backend_transport_error",
    "planning_contract_violation",
    "backend_configuration_invalid",
    "provider_request_contract_rejected",
    "workflow_identity_invalid",
    "resource_exhaustion",
    "unsupported_enforcement",
}

_CELERY_RETRY_EXEMPT_CATEGORIES = {
    "planning_source_missing",
    "backend_configuration_invalid",
    "provider_request_contract_rejected",
    "workflow_identity_invalid",
    "resource_exhaustion",
    "unsupported_enforcement",
}

_MAX_RETRIES = 2

# One automatic recovery rerun per failure episode. Every rerun dispatches a
# fresh TaskExecution, so the persisted attempt rows are the durable episode
# generation counter.
_MAX_AUTOMATIC_RECOVERY_RERUNS = 1

# Deterministic planning/plan contract rejections. The provider response is
# refused before normalization, Plan Repair, APA, or Execution, so an identical
# request is refused identically — a retry only re-spends provider time.
_DETERMINISTIC_PLANNING_CONTRACT_MARKERS = (
    "planning_semantic_target_contract_violation",
    "planning_semantic_target_inventory_invalid",
    "planning_repair_missing_source_materialization",
    "planning_repair_materialization_regression",
    "planning_validation_failed_after_repair",
    "repair_candidate_rejected_by_bootstrap_contract",
    "post_plan_grounding_rejected_after_repair",
    "planning_operation_repair_failed",
    "repair_output_contract_violation",
    "op_contract_violation",
    "unknown_target_id",
    "target_id_path_mismatch",
    "target_id_operation_forbidden",
    "target_path_invalid",
    "provider_plan_shape_invalid",
    "provider_semantic_shape_invalid",
    "provider_semantic_new_invalid",
    "provider_mixed_old_target_id",
    "provider_selector_internals_forbidden",
    "semantic_target_construction_",
    # P46C-01-C3/C6: an open breaker is final, whether persisted or in-run
    # failures opened it; this marker matches both terminal reasons.
    "planning_circuit_breaker_opened",
)


def is_deterministic_planning_contract_failure(reason: str) -> bool:
    """True when the failure is a deterministic planning/plan contract rejection."""

    text = (reason or "").lower()
    return any(marker in text for marker in _DETERMINISTIC_PLANNING_CONTRACT_MARKERS)


def is_retry_exempt_category(failure_category: str) -> bool:
    """True when persisted policy forbids creating a new attempt for this category."""

    return failure_category in _RETRY_EXEMPT_CATEGORIES


def is_celery_retry_exempt_category(failure_category: str) -> bool:
    """True when a failure must not consume a Celery retry delivery."""

    return failure_category in _CELERY_RETRY_EXEMPT_CATEGORIES


def resolve_failure_phase(exit_reason: str, active_phase: str | None) -> str:
    """Prefer the phase observed by the worker over words in an error message."""
    if active_phase in {"planning", "execution"}:
        return active_phase
    return "planning" if "planning" in (exit_reason or "").lower() else "execution"


def automatic_recovery_rerun_allowed(
    db: Session, *, session_id: int | None, task_id: int | None
) -> bool:
    """True while this failure episode still has its one automatic recovery rerun.

    The rerun dispatches a fresh TaskExecution, so the persisted attempt rows are
    the durable episode ceiling. Celery retries reuse the same TaskExecution and
    reset the mutable ``task.workspace_status``, so neither can re-arm this guard.
    """

    if db is None or session_id is None or task_id is None:
        return True
    attempts = (
        db.query(TaskExecution)
        .filter(
            TaskExecution.session_id == session_id,
            TaskExecution.task_id == task_id,
        )
        .count()
    )
    return attempts <= _MAX_AUTOMATIC_RECOVERY_RERUNS


def classify_failure(exit_reason: str, backend_id: str, context: dict) -> str:
    """Map backend/provider outcome strings to a stable failure_category value."""
    reason = (exit_reason or "").lower()
    context = context or {}
    provider_classification = str(
        context.get("provider_failure_classification") or ""
    ).lower()
    failure_category = str(context.get("failure_category") or "").lower()
    runtime_error_code = str(
        context.get("runtime_error_code") or context.get("exception_code") or ""
    ).lower()
    if failure_category == "discovery_terminal_failure":
        return "discovery_terminal_failure"
    # An enforced attempt without a valid workflow binding is refused before
    # any provider request; a new attempt cannot repair a missing lineage.
    if failure_category == "workflow_identity_invalid":
        return "workflow_identity_invalid"
    if failure_category == "resource_exhaustion" or provider_classification in {
        "workflow_resource_exhausted",
        "workflow_input_limit_exceeded",
    }:
        return "resource_exhaustion"
    if provider_classification == "provider_request_contract_rejected":
        return "provider_request_contract_rejected"
    if provider_classification in {
        "provider_authentication_failed",
        "provider_context_insufficient",
    }:
        return "backend_configuration_invalid"
    if provider_classification == "provider_rate_limited":
        return "backend_capacity_limit"
    if (
        failure_category == "unsupported_enforcement"
        or provider_classification == "workflow_enforcement_unsupported"
    ):
        return "unsupported_enforcement"
    # Structured runtime capability codes take precedence over ambiguous
    # message words such as "capacity", which also describe model context.
    if runtime_error_code in {
        "provider_configuration_invalid",
        "provider_context_insufficient",
        "provider_endpoint_incompatible",
        "provider_model_unavailable",
    }:
        return "backend_configuration_invalid"
    if failure_category == "runtime_safety_stop" or any(
        marker in reason
        for marker in (
            "discovery_terminal_failure",
            "read_only_discovery_failed_closed",
            "runtime pollution",
            "canonical workspace pollution",
            "provider initialization escaped",
            "workspace binding mismatch",
        )
    ):
        return "runtime_safety_stop"
    if is_deterministic_planning_contract_failure(reason):
        return "planning_contract_violation"
    # A backend name missing from (or unimplemented in) the static registry
    # fails identically on every delivery until the deployment changes.
    # The same holds for an installation that has no sandbox to run code in.
    if (
        context.get("exception_type") == "UnsupportedAgentBackendError"
        or "generated_code_execution_unavailable:" in reason
    ):
        return "backend_configuration_invalid"
    if provider_classification == "provider_timeout":
        return "provider_timeout"
    if (
        context.get("failure_phase") == "planning"
        and context.get("exception_type") == "FileNotFoundError"
    ):
        return "planning_source_missing"
    if context.get("failure_phase") == "planning" and (
        "repair" in reason and "timeout" in reason
    ):
        return "planning_repair_timeout"
    if "planning repair" in reason and any(
        marker in reason for marker in ("timeout", "timed out")
    ):
        return "planning_repair_timeout"
    if context.get("failure_phase") == "planning" and any(
        marker in reason
        for marker in (
            "planning validation",
            "plan validation",
            "planning json",
            "malformed planning",
        )
    ):
        return "planning_validation_failed"
    if "infrastructure" in reason or "worker lost" in reason:
        return "infrastructure_failure"
    if any(k in reason for k in ("context window too small", "blocked model")):
        # Deterministic backend capability rejection: the same request fails
        # identically until the deployment configuration changes, so a new
        # attempt is never warranted (backend_transport_error is retry-exempt).
        return "backend_transport_error"
    if any(k in reason for k in ("capacity", "lock", "slot", "busy")):
        return "backend_capacity_limit"
    if any(k in reason for k in ("time limit", "timeout", "timed out")):
        return "backend_timeout"
    if any(
        k in reason
        for k in ("transport", "connect", "unavailable", "config", "cli_not_found")
    ):
        return "backend_transport_error"
    if "planning" in reason and any(k in reason for k in ("fail", "invalid", "error")):
        return "planning_failure"
    if any(k in reason for k in ("validation", "validator", "contract")):
        return "validation_failure"
    if any(k in reason for k in ("governance", "review", "hold", "permission")):
        return "governance_hold"
    if context.get("failure_phase") == "planning":
        return "planning_failure"
    return "execution_failure"


def timeout_terminal_state_blocks_late_success(execution: TaskExecution | None) -> bool:
    """Return True when timeout already owns the terminal state for this execution."""

    if execution is None:
        return False
    return execution.failure_category == "backend_timeout" and execution.status in {
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }


def should_retry(db: Session, task_execution_id: int, failure_category: str) -> bool:
    """Return True if a new attempt is warranted, based on persisted attempt history.

    Does not write state. Caller decides whether to create a new TaskExecution.
    """
    if failure_category in _RETRY_EXEMPT_CATEGORIES:
        return False
    execution = (
        db.query(TaskExecution).filter(TaskExecution.id == task_execution_id).first()
    )
    if not execution:
        return False
    existing_count = (
        db.query(TaskExecution)
        .filter(
            TaskExecution.session_id == execution.session_id,
            TaskExecution.task_id == execution.task_id,
        )
        .count()
    )
    return existing_count <= _MAX_RETRIES


def resolve_ambiguous_execution(
    db: Session, task_execution_id: int, runtime: object
) -> str:
    """Return the resolved TaskStatus string for a stale RUNNING execution row.

    Called on worker boot recovery to resolve orphaned active attempts.
    Does not write state — caller is responsible for committing the resolved status.
    """
    execution = (
        db.query(TaskExecution).filter(TaskExecution.id == task_execution_id).first()
    )
    if not execution:
        return TaskStatus.FAILED.value
    if execution.status != TaskStatus.RUNNING:
        return execution.status.value
    if hasattr(execution, "failure_category") and execution.failure_category is None:
        execution.failure_category = "lifecycle_inconsistency"
    return TaskStatus.CANCELLED.value
