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
}
_ENVIRONMENT_UNSUPPORTED = "Verification environment unsupported"


def explain_failure(
    failure_category: Optional[str], error_message: Optional[str]
) -> Optional[str]:
    """One plain sentence, or None when the recorded message must speak."""

    if str(error_message or "").startswith(_ENVIRONMENT_UNSUPPORTED):
        return "The checks of this project cannot run in the present environment."
    return _FAILURE_EXPLANATIONS.get(str(failure_category or ""))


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
        and execution.failure_category == "manual_stop"
    )
    return {
        "task_execution_id": execution.id,
        "status": execution.status.value,
        "backend": execution.execution_backend,
        "model": execution.executor_model,
        "duration_seconds": _duration_seconds(execution),
        "model_requests": _model_requests(db, execution),
        "tokens_in": execution.tokens_in,
        "tokens_out": execution.tokens_out,
        "failure_explanation": (
            explain_failure(execution.failure_category, error_message)
            if failed
            else None
        ),
        "failing_tests": _failing_tests(db, execution) if failed else None,
        "stopped_by_user": stopped_by_user,
    }
