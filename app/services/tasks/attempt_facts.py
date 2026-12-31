"""What one attempt used and why it ended, for every operator interface.

Dashboard, API and Mobile show these facts as returned; none derives its own.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import ProviderRequestReservation, TaskExecution, TaskStatus
from app.services.execution.coding_workflow import attempt_workflow

# By the recorded failure category. The recorded message stays the detail.
_FAILURE_EXPLANATIONS = {
    "planning_failure": "The model did not produce a usable plan.",
    "planning_contract_violation": "The model did not produce a usable plan.",
    "discovery_terminal_failure": (
        "The project files this Task needs could not be identified."
    ),
    "execution_failure": (
        "A step or its check failed and could not be corrected automatically."
    ),
    "validation_failure": "The work ran, but the result did not pass its checks.",
    "provider_timeout": "The model did not answer in time.",
    "resource_exhaustion": (
        "The Task reached its limit of model requests or running time."
    ),
    "backend_capacity_limit": "The model server had no free capacity.",
    "backend_transport_error": (
        "The model server could not be reached, or its settings are wrong."
    ),
    "backend_timeout": "The model did not answer in time.",
    "backend_configuration_invalid": (
        "The configuration of the model server is wrong or not complete."
    ),
}
MANUAL_STOP = "manual_stop"
_INTERRUPTED = (
    "The run was interrupted before it finished, for example by a restart. "
    "It does not continue by itself."
)
_ENVIRONMENT_UNSUPPORTED = "Verification environment unsupported"
_CODE_EXECUTION_UNAVAILABLE = "generated_code_execution_unavailable:"


def explain_failure(
    failure_category: Optional[str], error_message: Optional[str]
) -> Optional[str]:
    """One plain sentence, or None when the recorded message must speak."""

    if str(error_message or "").startswith(_ENVIRONMENT_UNSUPPORTED):
        return "The checks of this project cannot run in the present environment."
    if str(error_message or "").startswith(_CODE_EXECUTION_UNAVAILABLE):
        return (
            "This installation is not set up to run code, so the Task was refused "
            "before it started. Settings says what is missing."
        )
    return _FAILURE_EXPLANATIONS.get(str(failure_category or ""))


def was_interrupted(execution: TaskExecution) -> bool:
    """The attempt ended early although the user did not stop or pause it.

    A user's Stop also cancels the Task; an interruption leaves it open.
    """

    return (
        execution.status == TaskStatus.CANCELLED
        # A refused dispatch never ran; its recorded message says why.
        and execution.failure_category not in {MANUAL_STOP, "dispatch_failed"}
        and execution.task is not None
        and execution.task.status != TaskStatus.CANCELLED
    )


def explain_end(
    execution: TaskExecution, error_message: Optional[str]
) -> Optional[str]:
    """Why an attempt ended without a result, in one plain sentence."""

    if execution.status == TaskStatus.FAILED:
        return explain_failure(execution.failure_category, error_message)
    return _INTERRUPTED if was_interrupted(execution) else None


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _duration_seconds(execution: TaskExecution) -> Optional[float]:
    if execution.started_at is None:
        return None
    ended = execution.completed_at
    if ended is None:
        if execution.status != TaskStatus.RUNNING:
            return None
        ended = datetime.now(UTC)
    elapsed = _naive_utc(ended) - _naive_utc(execution.started_at)
    return round(max(0.0, elapsed.total_seconds()), 1)


def _model_requests(db: Session, execution: TaskExecution) -> Optional[int]:
    """Requests sent to the model, or None when they were not accounted."""

    try:
        recorded, sent = (
            db.query(
                func.count(ProviderRequestReservation.reservation_uuid),
                func.count(ProviderRequestReservation.dispatch_started_at),
            )
            .filter(ProviderRequestReservation.task_execution_id == execution.id)
            .one()
        )
    except SQLAlchemyError:
        return None
    return sent if recorded else None


def _failing_tests(db: Session, execution: TaskExecution) -> Optional[dict[str, Any]]:
    from app.services.orchestration.state.persistence import last_failing_tests

    try:
        return last_failing_tests(db, execution)
    except (OSError, SQLAlchemyError, ValueError):
        # Missing evidence must not hide the attempt itself.
        return None


def attempt_facts(
    db: Session, execution: Optional[TaskExecution], error_message: Optional[str]
) -> Optional[dict[str, Any]]:
    if execution is None:
        return None
    failed = execution.status == TaskStatus.FAILED
    stopped_by_user = (
        execution.status == TaskStatus.CANCELLED
        and execution.failure_category == MANUAL_STOP
    )
    return {
        "task_execution_id": execution.id,
        "status": execution.status.value,
        "backend": execution.execution_backend,
        "model": execution.executor_model,
        # Its own, whatever the Task is set to now; an unmanaged one has no record.
        "coding_workflow": (
            attempt_workflow(db, execution) if execution.dispatch_invocation else None
        ),
        "duration_seconds": _duration_seconds(execution),
        "model_requests": _model_requests(db, execution),
        "tokens_in": execution.tokens_in,
        "tokens_out": execution.tokens_out,
        "failure_explanation": explain_end(execution, error_message),
        "failing_tests": _failing_tests(db, execution) if failed else None,
        "stopped_by_user": stopped_by_user,
    }
