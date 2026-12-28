"""Dispatch claiming and rejection helpers for orchestration workers."""

from datetime import datetime, timezone
import os
from pathlib import Path
import socket
from typing import Any, Dict, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.state.persistence import (
    append_orchestration_event as _append_orchestration_event,
    find_latest_orchestration_event as _find_latest_orchestration_event,
    read_orchestration_events as _read_orchestration_events,
)
from app.services.observability.runtime_identity import (
    RuntimeIdentityProjection,
    build_runtime_identity_projection,
)
from app.services.orchestration.run_state import finalize_attempt_planning_failure
from app.services.orchestration.state.session_state import mark_session_paused
from app.services.orchestration.lifecycle.transitions import (
    ContinuationIdentity,
    TransitionResult,
    begin_atomic_claim_transaction,
    claim_continuation,
)
from app.services.execution.process_identity import current_process_start_identity

from .common import _parse_event_timestamp
from .execution_state import _clear_orphaned_running_state_without_active_execution

_STALE_QUEUE_CLAIM_SLA_SECONDS = 900


def _get_latest_session_task_link(
    db: Session, session_id: int, task_id: int
) -> Optional[SessionTask]:
    return (
        db.query(SessionTask)
        .filter(
            SessionTask.session_id == session_id,
            SessionTask.task_id == task_id,
        )
        .order_by(SessionTask.id.desc())
        .first()
    )


def _runtime_selection_details(
    db: Session,
    *,
    task_execution: Optional[TaskExecution] = None,
    task_execution_id: Optional[int] = None,
    planning_configuration: Any = None,
    execution_configuration: Any = None,
    identity_projection: Optional[RuntimeIdentityProjection] = None,
) -> Dict[str, Any]:
    """Build dispatch metadata from the shared historical identity projection."""

    if task_execution is None and task_execution_id:
        task_execution = (
            db.query(TaskExecution)
            .filter(TaskExecution.id == task_execution_id)
            .first()
        )
    identity_projection = identity_projection or build_runtime_identity_projection(
        db,
        task_execution=task_execution,
        task_execution_id=task_execution_id,
        planning_configuration=planning_configuration,
        execution_configuration=execution_configuration,
    )
    return {
        **identity_projection.to_metadata(),
        "planning_repair_model": settings.PLANNING_REPAIR_MODEL,
        "planning_repair_backend": settings.PLANNING_BACKEND or settings.AGENT_BACKEND,
        "debug_repair_model": (
            settings.DEBUG_REPAIR_MODEL or settings.PLANNING_REPAIR_MODEL
        ),
        "debug_repair_backend": (
            settings.DEBUG_REPAIR_BACKEND
            or settings.REPAIR_BACKEND
            or settings.AGENT_BACKEND
        ),
    }


def _should_reject_stale_dispatch_claim(
    *,
    dispatch_project_dir: Optional[Path],
    session_id: int,
    task_id: int,
    queued_event: Optional[Dict[str, Any]],
    queue_latency_seconds: Optional[float],
    resume_checkpoint_name: Optional[str] = None,
) -> Optional[str]:
    if resume_checkpoint_name:
        return None
    if not dispatch_project_dir or not queued_event:
        return None
    if (
        queue_latency_seconds is None
        or queue_latency_seconds <= _STALE_QUEUE_CLAIM_SLA_SECONDS
    ):
        return None

    queued_at = _parse_event_timestamp((queued_event or {}).get("timestamp"))
    if queued_at is None:
        return "stale_queue_dispatch"

    latest_post_queue_event = _find_latest_orchestration_event(
        dispatch_project_dir,
        session_id,
        task_id,
        event_types={
            EventType.TASK_CLAIMED,
            EventType.TASK_STARTED,
            EventType.PHASE_STARTED,
            EventType.PHASE_FINISHED,
        },
    )
    latest_post_queue_at = _parse_event_timestamp(
        (latest_post_queue_event or {}).get("timestamp")
    )
    if latest_post_queue_at is not None and latest_post_queue_at >= queued_at:
        return "stale_queue_dispatch_already_progressed"
    return "stale_queue_dispatch"


def _find_queued_event_for_dispatch(
    *,
    dispatch_project_dir: Optional[Path],
    session_id: int,
    task_id: int,
    queued_event_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not dispatch_project_dir:
        return None
    if queued_event_id:
        for event in _read_orchestration_events(
            dispatch_project_dir,
            session_id,
            task_id,
            event_type_filter=EventType.TASK_QUEUED,
        ):
            if event.get("event_id") == queued_event_id:
                return event
        return None
    return _find_latest_orchestration_event(
        dispatch_project_dir,
        session_id,
        task_id,
        event_types={EventType.TASK_QUEUED},
    )


def _claim_continuation_for_worker(
    *,
    db: Session,
    session_id: int,
    instance_id: Optional[str],
    continuation_task_id: Optional[int],
    continuation_kind: Optional[str],
    task_execution_id: Optional[int],
    retry_count: Optional[int],
    celery_task_id: Optional[str] = None,
    delivery_retry_count: Optional[int] = None,
    commit: bool = True,
    task_id: Optional[int] = None,
) -> TransitionResult:
    """Route an E3 delivery through the strict E2 continuation fence."""

    if any(
        value is None
        for value in (
            instance_id,
            continuation_task_id,
            continuation_kind,
            task_execution_id,
            retry_count,
        )
    ):
        return TransitionResult(
            accepted=False,
            reason="continuation_identity_incomplete",
            session_id=session_id,
            task_id=continuation_task_id,
            task_execution_id=task_execution_id,
        )
    if task_id is not None and task_id != continuation_task_id:
        return TransitionResult(
            accepted=False,
            reason="continuation_task_id_mismatch",
            session_id=session_id,
            task_id=task_id,
            task_execution_id=task_execution_id,
        )
    if (
        not isinstance(instance_id, str)
        or not instance_id.strip()
        or isinstance(continuation_task_id, bool)
        or not isinstance(continuation_task_id, int)
        or continuation_task_id <= 0
        or isinstance(task_execution_id, bool)
        or not isinstance(task_execution_id, int)
        or task_execution_id <= 0
        or isinstance(retry_count, bool)
        or not isinstance(retry_count, int)
        or retry_count < 0
    ):
        return TransitionResult(
            accepted=False,
            reason="continuation_identity_invalid",
            session_id=session_id,
            task_id=continuation_task_id,
            task_execution_id=task_execution_id,
        )
    identity = ContinuationIdentity(
        session_id=session_id,
        instance_id=instance_id,
        continuation_task_id=continuation_task_id,
        continuation_kind=str(continuation_kind),
        task_execution_id=task_execution_id,
        retry_count=retry_count,
        celery_task_id=celery_task_id,
        delivery_retry_count=delivery_retry_count,
    )
    return claim_continuation(db, identity, commit=commit)


def _claim_queued_task_for_worker(
    *,
    db: Session,
    session: SessionModel,
    task: Task,
    session_task_link: Optional[SessionTask],
    expected_session_instance_id: Optional[str],
    task_execution_id: Optional[int] = None,
    celery_task_id: Optional[str] = None,
) -> tuple[bool, str, Optional[datetime], Optional[SessionTask]]:
    """Atomically claim the exact TE and its Task/Session lifecycle rows."""

    session_id = session.id
    task_id = task.id
    session_task_link_id = getattr(session_task_link, "id", None)
    begin_atomic_claim_transaction(db)
    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    task = db.query(Task).filter(Task.id == task_id).first()
    if session is None or task is None:
        db.rollback()
        return False, "session_or_task_not_found", None, session_task_link
    session_task_link = (
        db.query(SessionTask).filter(SessionTask.id == session_task_link_id).first()
        if session_task_link_id is not None
        else _get_latest_session_task_link(db, session_id, task_id)
    )

    if (
        expected_session_instance_id
        and session.instance_id != expected_session_instance_id
    ):
        db.rollback()
        return False, "session_instance_changed", None, session_task_link

    if session.deleted_at is not None:
        db.rollback()
        return False, "session_deleted", None, session_task_link
    if session.status not in {"pending", "running"}:
        db.rollback()
        return False, f"session_not_runnable:{session.status}", None, session_task_link

    execution = None
    if task_execution_id is not None:
        execution = (
            db.query(TaskExecution)
            .filter(
                TaskExecution.id == task_execution_id,
                TaskExecution.session_id == session.id,
                TaskExecution.task_id == task.id,
            )
            .first()
        )
        if execution is None:
            db.rollback()
            return False, "task_execution_identity_mismatch", None, session_task_link
        if execution.status != TaskStatus.PENDING:
            reason = (
                "task_not_claimable:running"
                if execution.status == TaskStatus.RUNNING
                else f"task_execution_not_claimable:{execution.status.value}"
            )
            db.rollback()
            return False, reason, None, session_task_link
        if execution.dispatch_state is not None:
            if (
                execution.dispatch_state != "READY"
                or not celery_task_id
                or execution.dispatch_celery_task_id != celery_task_id
                or execution.dispatch_session_instance_id
                != expected_session_instance_id
            ):
                db.rollback()
                return False, "dispatch_identity_mismatch", None, session_task_link
        try:
            from app.services.execution.workflow_lifecycle import (
                require_managed_dispatch_contract,
                validate_existing_dispatch_binding,
            )

            require_managed_dispatch_contract(execution)
            validate_existing_dispatch_binding(
                db,
                task_execution=execution,
                session_instance_id=session.instance_id,
            )
        except Exception as exc:
            db.rollback()
            return (
                False,
                f"workflow_identity_refused:{getattr(exc, 'reason', 'invalid')}",
                None,
                session_task_link,
            )

    if task.status != TaskStatus.PENDING:
        db.rollback()
        return False, f"task_not_claimable:{task.status.value}", None, session_task_link

    claim_started_at = datetime.now(timezone.utc)
    latest_link = session_task_link or _get_latest_session_task_link(
        db, session.id, task.id
    )
    if latest_link is None:
        db.rollback()
        return False, "missing_session_task_link", None, None
    if latest_link.status != TaskStatus.PENDING:
        db.rollback()
        return (
            False,
            f"session_task_not_claimable:{latest_link.status.value}",
            None,
            latest_link,
        )

    updated_task_rows = (
        db.query(Task)
        .filter(Task.id == task.id, Task.status == TaskStatus.PENDING)
        .update(
            {
                Task.status: TaskStatus.RUNNING,
                Task.started_at: claim_started_at,
                Task.completed_at: None,
                Task.error_message: None,
            },
            synchronize_session=False,
        )
    )
    if updated_task_rows != 1:
        db.rollback()
        return False, f"task_not_claimable:{task.status.value}", None, session_task_link

    updated_link_rows = (
        db.query(SessionTask)
        .filter(
            SessionTask.id == latest_link.id, SessionTask.status == TaskStatus.PENDING
        )
        .update(
            {
                SessionTask.status: TaskStatus.RUNNING,
                SessionTask.started_at: claim_started_at,
                SessionTask.completed_at: None,
            },
            synchronize_session=False,
        )
    )
    if updated_link_rows != 1:
        db.rollback()
        return (
            False,
            f"session_task_not_claimable:{latest_link.status.value}",
            None,
            latest_link,
        )

    session_claim = db.query(SessionModel).filter(
        SessionModel.id == session.id,
        SessionModel.status.in_(["pending", "running"]),
        SessionModel.deleted_at.is_(None),
    )
    if expected_session_instance_id is not None:
        session_claim = session_claim.filter(
            SessionModel.instance_id == expected_session_instance_id
        )
    updated_session_rows = session_claim.update(
        {
            SessionModel.status: "running",
            SessionModel.is_active: True,
            SessionModel.lifecycle_updated_at: claim_started_at,
            # A delivery warning ends when the work starts.
            SessionModel.last_alert_level: None,
            SessionModel.last_alert_message: None,
            SessionModel.last_alert_at: None,
        },
        synchronize_session=False,
    )
    if updated_session_rows != 1:
        db.rollback()
        return False, "session_generation_or_state_changed", None, latest_link

    if execution is not None:
        values = {
            TaskExecution.status: TaskStatus.RUNNING,
            TaskExecution.started_at: claim_started_at,
            TaskExecution.completed_at: None,
            TaskExecution.worker_pid: os.getpid(),
            TaskExecution.worker_hostname: socket.gethostname(),
            TaskExecution.worker_process_start_identity: current_process_start_identity(
                os.getpid()
            ),
            TaskExecution.heartbeat_at: claim_started_at,
        }
        claim_query = db.query(TaskExecution).filter(
            TaskExecution.id == execution.id,
            TaskExecution.status == TaskStatus.PENDING,
        )
        if execution.dispatch_state is not None:
            claim_query = claim_query.filter(
                TaskExecution.dispatch_state == "READY",
                TaskExecution.dispatch_celery_task_id == celery_task_id,
                TaskExecution.dispatch_session_instance_id
                == expected_session_instance_id,
            )
            values.update(
                {
                    TaskExecution.dispatch_state: "CLAIMED",
                    # The first claim stays: it starts the workflow's time.
                    TaskExecution.dispatch_claimed_at: func.coalesce(
                        TaskExecution.dispatch_claimed_at, claim_started_at
                    ),
                    TaskExecution.dispatch_lease_owner: None,
                    TaskExecution.dispatch_lease_expires_at: None,
                }
            )
        updated_execution_rows = claim_query.update(values, synchronize_session=False)
        if updated_execution_rows != 1:
            db.rollback()
            return False, "task_execution_claim_race_lost", None, latest_link

    db.commit()
    db.refresh(session)
    db.refresh(task)
    latest_link = _get_latest_session_task_link(db, session.id, task.id)
    return True, "claimed", claim_started_at, latest_link


def _emit_dispatch_rejected(
    *,
    reason: str,
    log_message: str,
    db: Session,
    session: SessionModel,
    session_id: int,
    task_id: int,
    task_execution_id: Optional[int],
    dispatch_project_dir: Optional[Path],
    expected_session_instance_id: Optional[str],
    celery_task_id: Optional[str],
    queue_latency_seconds: Optional[float],
    queued_event: Optional[Dict[str, Any]],
    emit_live: Any,
    runtime_selection: Optional[Dict[str, Any]] = None,
    continuation_identity: Optional[ContinuationIdentity] = None,
    continuation_dispatch: bool = False,
    continuation_task_id: Optional[int] = None,
    continuation_kind: Optional[str] = None,
    continuation_retry_count: Optional[int] = None,
    continuation_transport_retry_count: Optional[int] = None,
) -> Dict[str, Any]:
    runtime_identity = runtime_selection or _runtime_selection_details(
        db,
        task_execution_id=task_execution_id,
    )
    reject_details = {
        "reason": reason,
        "session_instance_id": session.instance_id,
        "expected_session_instance_id": expected_session_instance_id,
        "project_dir": str(dispatch_project_dir) if dispatch_project_dir else None,
        "celery_task_id": celery_task_id,
        "queue_latency_seconds": queue_latency_seconds,
        "queued_event_id": (queued_event or {}).get("event_id"),
        **(
            {
                "dispatch_kind": "e3_continuation",
                "continuation_task_id": (
                    continuation_identity.continuation_task_id
                    if continuation_identity is not None
                    else continuation_task_id
                ),
                "continuation_kind": (
                    continuation_identity.continuation_kind
                    if continuation_identity is not None
                    else continuation_kind
                ),
                "continuation_retry_count": (
                    continuation_identity.retry_count
                    if continuation_identity is not None
                    else continuation_retry_count
                ),
                "continuation_transport_retry_count": continuation_transport_retry_count,
                "task_execution_id": (
                    continuation_identity.task_execution_id
                    if continuation_identity is not None
                    else task_execution_id
                ),
            }
            if continuation_identity is not None or continuation_dispatch
            else {}
        ),
        **runtime_identity,
    }
    if dispatch_project_dir:
        _append_orchestration_event(
            project_dir=dispatch_project_dir,
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.TASK_DISPATCH_REJECTED,
            details=reject_details,
        )
    if continuation_dispatch:
        # An E3 delivery has already been fenced by its durable continuation
        # identity. Rejection must not invoke the legacy orphan/terminal
        # cleanup, which would turn a stale delivery into a new lifecycle
        # write.
        emit_live("WARN", log_message, metadata=reject_details)
        return {"status": "ignored", "reason": reason}
    terminalized = False
    latest_queued_event = _find_queued_event_for_dispatch(
        dispatch_project_dir=dispatch_project_dir,
        session_id=session_id,
        task_id=task_id,
    )
    if (
        task_execution_id
        and queued_event
        and latest_queued_event
        and queued_event.get("event_id") == latest_queued_event.get("event_id")
    ):
        current_task = db.query(Task).filter(Task.id == task_id).first()
        current_execution = (
            db.query(TaskExecution)
            .filter(TaskExecution.id == task_execution_id)
            .first()
        )
        current_link = _get_latest_session_task_link(db, session_id, task_id)
        has_progressed_owner = any(
            status in {TaskStatus.RUNNING, TaskStatus.DONE}
            for status in (
                getattr(current_task, "status", None),
                getattr(current_link, "status", None),
                getattr(current_execution, "status", None),
            )
        )
        # P46D-04: Stop already settled this attempt. Failing its Task and link
        # here would be copied back onto the cancelled execution.
        stopped = getattr(current_execution, "status", None) == TaskStatus.CANCELLED
        if not has_progressed_owner and not stopped and current_task and current_link:
            finalize_attempt_planning_failure(
                task=current_task,
                session_task_link=current_link,
                task_execution=(
                    current_execution
                    if getattr(current_execution, "status", None)
                    not in {TaskStatus.CANCELLED, TaskStatus.DONE}
                    else None
                ),
                error_message=f"Dispatch rejected before claim: {reason}",
                workspace_status=(
                    "blocked"
                    if getattr(current_task, "task_subfolder", None)
                    else "not_created"
                ),
            )
            if getattr(session, "status", None) in {
                "pending",
                "running",
                "paused",
                "awaiting_input",
            } and getattr(session, "is_active", False):
                mark_session_paused(
                    session,
                    alert_level="error",
                    alert_message=f"Task {task_id} dispatch rejected: {reason}",
                )
            terminalized = True
            db.commit()
    if task_execution_id and not terminalized:
        _clear_orphaned_running_state_without_active_execution(
            db,
            session_id=session_id,
            task_id=task_id,
        )
    emit_live("WARN", log_message, metadata=reject_details)
    return {"status": "ignored", "reason": reason}
