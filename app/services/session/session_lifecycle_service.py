"""Session lifecycle control helpers."""

from __future__ import annotations

import json
import asyncio
import logging
import re
import uuid
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any, Dict

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    LogEntry,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.agents.agent_runtime import (
    BackendRole,
    UnsupportedCapabilityError,
    create_agent_runtime,
    resolve_backend_name_for_role,
)
from app.services.agents.agent_backends import get_backend_descriptor
from app.services.agents.backend_concurrency import (
    backend_slot_owned_by,
    make_redis_client,
    release_backend_slot,
)
from app.services.workspace.checkpoint_service import CheckpointError, CheckpointService
from app.services.workspace.project_isolation_service import (
    resolve_project_workspace_path,
)
from app.services.session.session_runtime_service import (
    DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
    queue_task_for_session,
    reopen_failed_ordered_task_if_needed,
    revoke_session_celery_tasks,
)
from app.services.orchestration.task_rules import (
    should_execute_in_canonical_project_root,
)
from app.services.orchestration.run_state import (
    mark_task_attempt_cancelled,
    mark_task_attempt_pending,
    reset_active_attempts_for_session_stop,
)
from app.services.orchestration.lifecycle.transitions import (
    revoke_autonomous_continuation,
)
from app.services.orchestration.lifecycle.authority import derive_lifecycle_authority
from app.services.orchestration.state.session_state import (
    clear_session_alert,
    mark_session_failed,
    mark_session_paused,
    mark_session_running,
    mark_session_stopped,
    normalize_session_status,
    resolve_session_transition,
    SessionStatus,
)
from app.services.execution.workflow_lifecycle import (
    WorkflowLifecycleError,
    close_session_workflows,
    enforcement_enabled,
    require_resume_provenance,
)
from app.services.tasks.service import TaskService
from app.services.tasks.execution import (
    ProjectExecutionSerializationConflict,
    create_task_execution,
    project_execution_serialization_admission,
)
from app.services.session.orphan_ownership import evaluate_execution_ownership
from app.services.session.recovery_coordinator import (
    RECOVERY_SOURCE_PERIODIC,
    recover_running_residue,
    recover_stale_execution,
)

logger = logging.getLogger(__name__)

_ORPHANED_PLANNING_RECOVERY_SECONDS = 120
_STALE_RUNNING_SESSION_SWEEP_SECONDS = DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS + 300
_EXPLICIT_TASK_ID_RE = re.compile(r"\btask\s*#?(\d+)\b", re.IGNORECASE)
_BACKEND_LEASE_POLL_INTERVAL_SECONDS = 0.1
# Per wait; stop waits twice, so the worst case stays inside the frontend's
# 120 s stop-request timeout.
_BACKEND_LEASE_RELEASE_TIMEOUT_SECONDS = 30.0


def _with_lifecycle_projection(
    db: Session,
    session: SessionModel,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Add the canonical operator projection to lifecycle action results."""

    result = dict(payload)
    result["orchestration_state"] = derive_lifecycle_authority(
        db, session
    ).as_projection()
    return result


def _with_stopped_session_projection(
    db: Session,
    session: SessionModel,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Enrich a committed Stop acknowledgement without making it fail."""
    try:
        return _with_lifecycle_projection(db, session, payload)
    except Exception:
        db.rollback()
        logger.exception(
            "Stopped session projection failed: session_id=%s", payload["session_id"]
        )
        # Do not manufacture authority or quiescence when projection is unavailable.
        return payload


def _coerce_naive_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _execution_owner_is_alive(execution: TaskExecution) -> bool:
    """Compatibility projection: unknown ownership is treated as still held."""

    evaluation = evaluate_execution_ownership(execution)
    return not evaluation.recovery_eligible


def _latest_task_execution(db: Session, session_id: int) -> TaskExecution | None:
    """Return the persisted execution identity for runtime control."""

    return (
        db.query(TaskExecution)
        .filter(TaskExecution.session_id == session_id)
        .order_by(TaskExecution.id.desc())
        .first()
    )


async def _await_backend_lease_release(
    db: Session,
    *,
    session_id: int,
) -> dict[str, Any]:
    """Wait for the revoked worker to release its backend slot before stopping.

    The worker remains the normal lease owner. The only direct release here is
    stale-owner reclamation after the recorded worker has already exited.
    """
    execution = (
        db.query(TaskExecution)
        .filter(
            TaskExecution.session_id == session_id,
        )
        .order_by(TaskExecution.id.desc())
        .first()
    )
    backend_id = (
        getattr(execution, "backend_id", None) if execution else None
    ) or resolve_backend_name_for_role(db, BackendRole.EXECUTION)
    if not backend_id:
        return {"status": "not_owned", "backend_id": None}

    descriptor = get_backend_descriptor(backend_id)
    if descriptor.capabilities.max_parallel_sessions is None:
        return {"status": "unlimited", "backend_id": backend_id}

    try:
        redis_client = make_redis_client()
    except Exception:
        if execution is None:
            return {"status": "unverified_no_execution", "backend_id": backend_id}
        raise
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _BACKEND_LEASE_RELEASE_TIMEOUT_SECONDS
    while True:
        try:
            owned = backend_slot_owned_by(redis_client, backend_id, session_id)
        except Exception as exc:
            logger.warning(
                "[STOP] Could not verify backend lease release for session=%s "
                "backend=%s: %s",
                session_id,
                backend_id,
                exc,
            )
            if execution is None:
                return {
                    "status": "unverified_no_execution",
                    "backend_id": backend_id,
                }
            raise

        if not owned:
            logger.info(
                "[STOP] Backend lease released before terminal state session=%s "
                "backend=%s task_execution_id=%s",
                session_id,
                backend_id,
                execution.id if execution else None,
            )
            return {
                "status": "released",
                "backend_id": backend_id,
                "task_execution_id": execution.id if execution else None,
            }

        if (
            execution
            and execution.worker_pid
            and not _execution_owner_is_alive(execution)
        ):
            if not release_backend_slot(redis_client, backend_id, session_id):
                raise RuntimeError(
                    f"Failed to reclaim stale backend lease for session {session_id}"
                )
            logger.warning(
                "[STOP] Reclaimed stale backend lease after worker exit session=%s "
                "backend=%s task_execution_id=%s",
                session_id,
                backend_id,
                execution.id,
            )
            return {
                "status": "reclaimed_stale",
                "backend_id": backend_id,
                "task_execution_id": execution.id,
            }

        if loop.time() >= deadline:
            # The lease stays with its owner: an unverified live worker is
            # never reclaimed, and the stop is not completed or claimed.
            logger.warning(
                "[STOP] Backend lease release not confirmed within %ss session=%s "
                "backend=%s task_execution_id=%s",
                _BACKEND_LEASE_RELEASE_TIMEOUT_SECONDS,
                session_id,
                backend_id,
                execution.id if execution else None,
            )
            raise RuntimeError(
                f"Backend lease release not confirmed within "
                f"{_BACKEND_LEASE_RELEASE_TIMEOUT_SECONDS}s for session {session_id}; "
                f"backend {backend_id} is still held and the session was not stopped"
            )

        await asyncio.sleep(_BACKEND_LEASE_POLL_INTERVAL_SECONDS)


def _reset_running_session_tasks(
    db: Session,
    *,
    session_id: int,
    next_status: TaskStatus = TaskStatus.PENDING,
    terminalize: bool = False,
    stop_reason: str | None = None,
) -> int:
    """Compatibility wrapper for the run-state transition module."""

    return reset_active_attempts_for_session_stop(
        db,
        session_id=session_id,
        next_status=next_status,
        terminalize=terminalize,
        stop_reason=stop_reason,
    )


def _reset_orphan_running_project_tasks_for_session_stop(
    db: Session,
    *,
    session: SessionModel,
    next_status: TaskStatus = TaskStatus.PENDING,
) -> int:
    """Clear project tasks stuck running without a live session/execution owner."""

    if not session.project_id:
        return 0

    running_tasks = (
        db.query(Task)
        .filter(
            Task.project_id == session.project_id,
            Task.status == TaskStatus.RUNNING,
        )
        .all()
    )
    updated = 0
    for task in running_tasks:
        active_link = (
            db.query(SessionTask)
            .filter(
                SessionTask.task_id == task.id,
                SessionTask.status == TaskStatus.RUNNING,
            )
            .first()
        )
        if active_link:
            continue
        active_execution = (
            db.query(TaskExecution)
            .filter(
                TaskExecution.task_id == task.id,
                TaskExecution.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
            )
            .first()
        )
        if active_execution:
            continue
        mark_task_attempt_pending(
            task=task,
            reset_started_at=True,
            error_message=None,
        )
        updated += 1
    return updated


def _explicit_task_id_from_session(session: SessionModel) -> int | None:
    text = " ".join(
        part for part in [session.name or "", session.description or ""] if part
    )
    match = _EXPLICIT_TASK_ID_RE.search(text)
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _durable_session_task_target(db: Session, session: SessionModel) -> Task | None:
    """Resolve the latest durable SessionTask target, failing closed if stale."""

    link = (
        db.query(SessionTask)
        .filter(SessionTask.session_id == session.id)
        .order_by(SessionTask.id.desc())
        .first()
    )
    if link is None or link.status == TaskStatus.DONE:
        return None

    task = (
        db.query(Task)
        .filter(Task.id == link.task_id, Task.project_id == session.project_id)
        .first()
    )
    if task is None:
        raise HTTPException(status_code=409, detail="session_task_target_invalid")
    return task


def _recover_orphaned_running_session_if_needed(
    db: Session,
    *,
    session: SessionModel,
) -> bool:
    """Recover a session stranded in RUNNING after planning/repair crashed.

    We keep this heuristic narrow on purpose: only recover when the latest task
    is still at step 0, the latest log shows the run reached planning-response
    handling, and then no additional logs arrived for a short grace period.
    """

    if session.status != "running" or not session.is_active:
        return False

    latest_link = (
        db.query(SessionTask)
        .filter(
            SessionTask.session_id == session.id,
            SessionTask.status == TaskStatus.RUNNING,
        )
        .order_by(SessionTask.id.desc())
        .first()
    )
    if not latest_link:
        return False

    task = db.query(Task).filter(Task.id == latest_link.task_id).first()
    if not task or task.status != TaskStatus.RUNNING:
        return False
    if int(task.current_step or 0) != 0:
        return False

    latest_log = (
        db.query(LogEntry)
        .filter(
            LogEntry.session_id == session.id,
            LogEntry.task_id == task.id,
        )
        .order_by(LogEntry.id.desc())
        .first()
    )
    if not latest_log or not latest_log.created_at:
        return False

    terminal_planning_messages = {
        "[ORCHESTRATION] Planning response received; parsing and validating plan",
        "[OPENCLAW] Request returned output; awaiting orchestration validation",
        "[OPENCLAW] stdout was empty; recovered structured response from stderr",
    }
    if str(latest_log.message or "") not in terminal_planning_messages:
        return False

    age_seconds = (
        datetime.now(UTC).replace(tzinfo=None)
        - _coerce_naive_utc_datetime(latest_log.created_at)
    ).total_seconds()
    if age_seconds < _ORPHANED_PLANNING_RECOVERY_SECONDS:
        return False

    _stop_running_session_for_recovery(
        db,
        session=session,
        task=task,
        session_task=latest_link,
        stop_reason="orphaned_running_session",
        task_error_message=(
            "Recovered an orphaned planning run after no progress logs arrived "
            "following planning-response validation."
        ),
        alert_message=(
            "Recovered an orphaned planning run so the session can be started again."
        ),
        recovery_log_message=(
            "Recovered orphaned running task after planning-response handling "
            "stalled without further progress"
        ),
    )
    return True


def _record_failure_knowledge_for_recovery(
    db: Session,
    *,
    session_id: int,
    task_id: int,
    stop_reason: str,
) -> bool:
    try:
        from app.services.orchestration.phases.failure_flow import (
            record_failure_knowledge_for_stopped_session,
        )

        return bool(
            record_failure_knowledge_for_stopped_session(
                db=db,
                session_id=session_id,
                task_id=task_id,
                failure_reason=stop_reason,
                logger=logger,
            )
        )
    except Exception as knowledge_exc:
        logger.warning(
            "[STOP] session=%s task_id=%s stop_reason=%s knowledge_recorded=False error=%s",
            session_id,
            task_id,
            stop_reason,
            knowledge_exc,
        )
        return False


def _stop_running_session_for_recovery(
    db: Session,
    *,
    session: SessionModel,
    task: Task,
    session_task: SessionTask,
    stop_reason: str,
    task_error_message: str,
    alert_message: str,
    recovery_log_message: str,
) -> bool:
    running_execution = (
        db.query(TaskExecution)
        .filter(
            TaskExecution.session_id == session.id,
            TaskExecution.task_id == task.id,
            TaskExecution.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
        )
        .order_by(
            TaskExecution.started_at.desc().nullslast(),
            TaskExecution.created_at.desc().nullslast(),
            TaskExecution.id.desc(),
        )
        .first()
    )
    if running_execution is not None:
        if running_execution.status == TaskStatus.RUNNING:
            from app.services.session.execution_policy import (
                resolve_ambiguous_execution,
            )

            resolve_ambiguous_execution(db, running_execution.id, runtime=None)
        mark_task_attempt_cancelled(
            task=None,
            session_task_link=None,
            task_execution=running_execution,
        )
    mark_task_attempt_pending(
        task=task,
        session_task_link=session_task,
        reset_started_at=True,
        error_message=task_error_message,
    )
    mark_session_stopped(session, stopped_at=datetime.now(timezone.utc))
    session.last_alert_level = "warn"
    session.last_alert_message = alert_message
    session.last_alert_at = datetime.now(timezone.utc)
    db.add(
        LogEntry(
            session_id=session.id,
            task_id=task.id,
            session_instance_id=session.instance_id,
            level="WARN",
            message=recovery_log_message,
        )
    )
    db.commit()
    knowledge_recorded = _record_failure_knowledge_for_recovery(
        db,
        session_id=session.id,
        task_id=task.id,
        stop_reason=stop_reason,
    )
    logger.warning(
        "[STOP] session=%s task_id=%s stop_reason=%s knowledge_recorded=%s",
        session.id,
        task.id,
        stop_reason,
        knowledge_recorded,
    )
    return knowledge_recorded


def recover_stale_running_sessions(
    db: Session,
    *,
    stale_after_seconds: int = _STALE_RUNNING_SESSION_SWEEP_SECONDS,
    session_ids: list[int] | None = None,
    decision_records: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    now = datetime.now(UTC).replace(tzinfo=None)
    running_sessions = db.query(SessionModel).filter(
        SessionModel.status.in_([SessionStatus.RUNNING.value, "active"]),
        SessionModel.is_active.is_(True),
        SessionModel.deleted_at.is_(None),
    )
    if session_ids is not None:
        if not session_ids:
            return []
        running_sessions = running_sessions.filter(SessionModel.id.in_(session_ids))
    running_sessions = running_sessions.all()
    recovered_sessions: list[dict[str, Any]] = []

    for session in running_sessions:
        pending_execution = (
            db.query(TaskExecution)
            .filter(
                TaskExecution.session_id == session.id,
                TaskExecution.status == TaskStatus.PENDING,
            )
            .order_by(TaskExecution.id.desc())
            .first()
        )
        if pending_execution is not None:
            # A pending row is a durable delivery/continuation reservation. It
            # has no worker ownership evidence yet, so session age cannot
            # prove abandonment. Preserve it for the worker or continuation
            # delivery/recovery path rather than stopping the session and
            # leaving a queued execution behind.
            if decision_records is not None:
                decision_records.append(
                    {
                        "execution_id": pending_execution.id,
                        "outcome": "pending_execution_protected",
                        "ownership_classification": "AMBIGUOUS_FAIL_SAFE",
                        "recovery_eligible": False,
                        "signals": ["PENDING_EXECUTION", "OWNER_IDENTITY_INCOMPLETE"],
                        "decision_reason": (
                            "pending execution has no ownership evidence; "
                            "session age is insufficient proof of abandonment"
                        ),
                        "selected_action": "preserve_pending_execution",
                        "session_id": session.id,
                    }
                )
            continue

        latest_link = (
            db.query(SessionTask)
            .filter(
                SessionTask.session_id == session.id,
                SessionTask.status == TaskStatus.RUNNING,
            )
            .order_by(SessionTask.id.desc())
            .first()
        )
        if not latest_link:
            last_progress_at = next(
                (
                    candidate
                    for candidate in (
                        session.updated_at,
                        session.started_at,
                        session.created_at,
                    )
                    if candidate is not None
                ),
                None,
            )
            if last_progress_at is None:
                continue
            age_seconds = (
                now - _coerce_naive_utc_datetime(last_progress_at)
            ).total_seconds()
            if age_seconds < stale_after_seconds:
                continue
            mark_session_stopped(session, stopped_at=datetime.now(timezone.utc))
            session.last_alert_level = "warn"
            session.last_alert_message = (
                "Recovered stale running session that had no active task."
            )
            session.last_alert_at = datetime.now(timezone.utc)
            db.add(
                LogEntry(
                    session_id=session.id,
                    session_instance_id=session.instance_id,
                    level="WARN",
                    message="Recovered stale running session with no active task.",
                )
            )
            recovered_sessions.append(
                {
                    "session_id": session.id,
                    "task_id": None,
                    "stop_reason": "running_session_without_active_task",
                    "knowledge_recorded": False,
                }
            )
            db.commit()
            continue

        task = db.query(Task).filter(Task.id == latest_link.task_id).first()
        if not task or task.status != TaskStatus.RUNNING:
            continue

        active_execution = (
            db.query(TaskExecution)
            .filter(
                TaskExecution.session_id == session.id,
                TaskExecution.task_id == task.id,
                TaskExecution.status == TaskStatus.RUNNING,
            )
            .order_by(TaskExecution.id.desc())
            .first()
        )
        if active_execution:
            recovery_result = recover_stale_execution(
                db,
                active_execution.id,
                stale_after_seconds=stale_after_seconds,
                source=RECOVERY_SOURCE_PERIODIC,
                now=now.replace(tzinfo=UTC),
                knowledge_recorder=_record_failure_knowledge_for_recovery,
            )
            if decision_records is not None:
                decision_records.append(recovery_result)
            if recovery_result.get("outcome") == "recovered":
                recovered_sessions.append(
                    {
                        "session_id": session.id,
                        "task_id": task.id,
                        "stop_reason": recovery_result["stop_reason"],
                        "knowledge_recorded": recovery_result.get(
                            "knowledge_recorded", False
                        ),
                    }
                )
            continue

        residue_result = recover_running_residue(
            db,
            session_id=session.id,
            task_id=task.id,
            session_task_id=latest_link.id,
            stale_after_seconds=stale_after_seconds,
            now=now.replace(tzinfo=UTC),
            knowledge_recorder=_record_failure_knowledge_for_recovery,
        )
        if decision_records is not None:
            decision_records.append(residue_result)
        if residue_result.get("outcome") == "recovered":
            recovered_sessions.append(
                {
                    "session_id": session.id,
                    "task_id": task.id,
                    "stop_reason": residue_result["stop_reason"],
                    "knowledge_recorded": residue_result.get(
                        "knowledge_recorded", False
                    ),
                }
            )

    return recovered_sessions


def reconcile_terminal_running_sessions(
    db: Session,
    sessions: list[SessionModel] | None = None,
) -> list[dict[str, Any]]:
    """Pause/stop sessions that still say running after terminal task execution.

    This catches persisted state drift where the task execution and session-task
    link reached a terminal state, but the session row was not updated. The UI
    should not show such sessions as actively running.
    """

    query = db.query(SessionModel).filter(
        SessionModel.status.in_(["running", "paused", "stopped"]),
        SessionModel.deleted_at.is_(None),
    )
    if sessions is not None:
        session_ids = [
            session.id
            for session in sessions
            if normalize_session_status(session.status)
            in {
                SessionStatus.RUNNING.value,
                SessionStatus.PAUSED.value,
                SessionStatus.STOPPED.value,
            }
        ]
        if not session_ids:
            return []
        query = query.filter(SessionModel.id.in_(session_ids))

    reconciled: list[dict[str, Any]] = []
    for session in query.all():
        active_running_exists = (
            db.query(TaskExecution.id)
            .filter(
                TaskExecution.session_id == session.id,
                TaskExecution.status == TaskStatus.RUNNING,
            )
            .first()
            is not None
        )
        active_pending_exists = (
            db.query(TaskExecution.id)
            .filter(
                TaskExecution.session_id == session.id,
                TaskExecution.status == TaskStatus.PENDING,
            )
            .first()
            is not None
        )
        if active_running_exists:
            if normalize_session_status(session.status) == SessionStatus.PAUSED.value:
                previous_status = session.status
                mark_session_running(session, started_at=session.started_at)
                db.add(
                    LogEntry(
                        session_id=session.id,
                        session_instance_id=session.instance_id,
                        level="WARN",
                        message=(
                            "Reconciled session status after active task execution "
                            "was still running"
                        ),
                    )
                )
                reconciled.append(
                    {
                        "session_id": session.id,
                        "task_execution_id": None,
                        "previous_status": previous_status,
                        "next_status": "running",
                        "terminal_task_status": None,
                    }
                )
            continue
        if active_pending_exists:
            continue

        latest_execution = (
            db.query(TaskExecution)
            .filter(TaskExecution.session_id == session.id)
            .order_by(
                TaskExecution.completed_at.desc().nullslast(),
                TaskExecution.started_at.desc().nullslast(),
                TaskExecution.created_at.desc().nullslast(),
                TaskExecution.id.desc(),
            )
            .first()
        )
        if latest_execution is None:
            continue

        if session.status != "running":
            continue

        if latest_execution.status == TaskStatus.FAILED:
            alert_level = "error"
            alert_message = (
                "Recovered session status after its latest task execution failed."
            )
            next_status = (
                "failed"
                if latest_execution.failure_category == "execution_failure"
                else "paused"
            )
        elif latest_execution.status in (TaskStatus.CANCELLED, TaskStatus.DONE):
            next_status = "stopped"
            alert_level = None
            alert_message = None
        else:
            continue

        if session.status == next_status and session.is_active is False:
            continue

        previous_status = session.status
        if next_status == "failed":
            mark_session_failed(
                session,
                failed_at=session.stopped_at or datetime.now(timezone.utc),
                alert_level=alert_level,
                alert_message=alert_message,
            )
        elif next_status == "paused":
            mark_session_paused(
                session,
                alert_level=alert_level,
                alert_message=alert_message,
                paused_at=session.paused_at or datetime.now(timezone.utc),
            )
        else:
            mark_session_stopped(
                session,
                stopped_at=session.stopped_at or datetime.now(timezone.utc),
            )
            session.last_alert_level = alert_level
            session.last_alert_message = alert_message
            session.last_alert_at = (
                datetime.now(timezone.utc) if alert_message else None
            )
        db.add(
            LogEntry(
                session_id=session.id,
                task_id=latest_execution.task_id,
                task_execution_id=latest_execution.id,
                session_instance_id=session.instance_id,
                level="WARN",
                message=(
                    "Reconciled stale running session after terminal task execution"
                ),
            )
        )
        reconciled.append(
            {
                "session_id": session.id,
                "task_execution_id": latest_execution.id,
                "previous_status": previous_status,
                "next_status": next_status,
                "terminal_task_status": latest_execution.status.value,
            }
        )

    if reconciled:
        db.commit()
    return reconciled


def _ensure_session_task_ready_for_resume(
    db: Session,
    *,
    session: SessionModel,
    task: Task,
    resumed_at: datetime,
) -> SessionTask:
    """Restore the task/session link so resumed runs look active to the UI."""

    session_task_link = (
        db.query(SessionTask)
        .filter(SessionTask.session_id == session.id, SessionTask.task_id == task.id)
        .order_by(SessionTask.id.desc())
        .first()
    )
    if not session_task_link:
        session_task_link = SessionTask(
            session_id=session.id,
            task_id=task.id,
            status=TaskStatus.PENDING,
            started_at=None,
        )
        db.add(session_task_link)
    else:
        mark_task_attempt_pending(
            task=None,
            session_task_link=session_task_link,
            reset_started_at=True,
        )

    mark_task_attempt_pending(
        task=task,
        reset_started_at=True,
        error_message=None,
    )
    return session_task_link


def _checkpoint_has_resume_state(payload: Dict[str, Any] | None) -> bool:
    if not payload:
        return False
    context = payload.get("context", {}) or {}
    orchestration_state = payload.get("orchestration_state", {}) or {}
    step_results = payload.get("step_results", []) or []
    return bool(
        context.get("task_id")
        or context.get("task_subfolder")
        or context.get("project_dir_override")
        or context.get("task_description")
        or orchestration_state.get("plan")
        or orchestration_state.get("status")
        or step_results
    )


def _checkpoint_has_execution_progress(payload: Dict[str, Any] | None) -> bool:
    """Return True only when the checkpoint can replay meaningful execution state."""

    if not payload:
        return False

    orchestration_state = payload.get("orchestration_state", {}) or {}
    step_results = payload.get("step_results", []) or []
    execution_results = orchestration_state.get("execution_results", []) or []
    current_step_index = (
        orchestration_state.get("current_step_index")
        or payload.get("current_step_index")
        or 0
    )

    return bool(
        orchestration_state.get("plan")
        or step_results
        or execution_results
        or int(current_step_index or 0) > 0
    )


def _select_checkpoint_payload_for_pause(
    checkpoint_service: CheckpointService, session_id: int
) -> Dict[str, Any] | None:
    for candidate_name in ("autosave_latest", "autosave_error", None):
        try:
            payload = checkpoint_service.load_checkpoint(
                session_id, checkpoint_name=candidate_name
            )
        except Exception:
            continue
        if _checkpoint_has_execution_progress(payload):
            return payload
    return None


def _decode_task_steps(task: Task) -> list[dict[str, Any]]:
    raw_steps = task.steps
    if not raw_steps:
        return []
    if isinstance(raw_steps, list):
        return raw_steps
    if not isinstance(raw_steps, str):
        return []
    try:
        decoded = json.loads(raw_steps)
    except Exception:
        return []
    return decoded if isinstance(decoded, list) else []


def _build_checkpoint_payload_from_session_state(
    db: Session,
    *,
    session: SessionModel,
) -> Dict[str, Any] | None:
    latest_session_task = (
        db.query(SessionTask)
        .filter(SessionTask.session_id == session.id)
        .order_by(SessionTask.started_at.desc().nullslast(), SessionTask.id.desc())
        .first()
    )
    if not latest_session_task:
        return None

    task = db.query(Task).filter(Task.id == latest_session_task.task_id).first()
    if not task:
        return None

    project = session.project or task.project
    workspace_path_override: str | None = None
    project_dir_override: str | None = None
    if project and project.workspace_path:
        try:
            workspace_root = resolve_project_workspace_path(
                project.workspace_path, project.name, db=db
            )
            workspace_path_override = str(workspace_root)
            if should_execute_in_canonical_project_root(
                task,
                getattr(task, "execution_profile", None),
                task.title,
                task.description,
            ):
                project_dir_override = str(workspace_root)
            else:
                project_dir_override = str(
                    workspace_root / task.task_subfolder
                    if task.task_subfolder
                    else workspace_root
                )
        except Exception:
            workspace_path_override = project.workspace_path
            if should_execute_in_canonical_project_root(
                task,
                getattr(task, "execution_profile", None),
                task.title,
                task.description,
            ):
                project_dir_override = str(project.workspace_path)
            elif task.task_subfolder and project.workspace_path:
                project_dir_override = str(
                    Path(project.workspace_path) / task.task_subfolder
                )

    plan = _decode_task_steps(task)
    current_step_index = int(task.current_step or 0)
    orchestration_status = (
        task.status.value if hasattr(task.status, "value") else str(task.status)
    )
    payload = {
        "context": {
            "task_id": task.id,
            "task_description": task.description or task.title,
            "project_name": project.name if project else None,
            "project_context": project.description if project else None,
            "project_rules": project.project_rules if project else None,
            "task_subfolder": task.task_subfolder,
            "workspace_path_override": workspace_path_override,
            "project_dir_override": project_dir_override,
        },
        "orchestration_state": {
            "status": orchestration_status,
            "plan": plan,
            "current_step_index": current_step_index,
            "execution_results": [],
            "debug_attempts": [],
            "changed_files": [],
            "validation_history": [],
            "phase_history": [],
            "last_plan_validation": None,
            "last_completion_validation": None,
            "relaxed_mode": False,
            "completion_repair_attempts": 0,
            "debug_repair_task_execution_ids": [],
        },
        "current_step_index": current_step_index,
        "step_results": [],
    }
    if not _checkpoint_has_resume_state(payload):
        return None
    return payload


def _latest_session_task_link(db: Session, session_id: int) -> SessionTask | None:
    return (
        db.query(SessionTask)
        .filter(SessionTask.session_id == session_id)
        .order_by(SessionTask.started_at.desc().nullslast(), SessionTask.id.desc())
        .first()
    )


def _resolve_resume_task(
    db: Session,
    *,
    session: SessionModel,
    task_id: int | None,
) -> Task | None:
    if task_id is None:
        return None
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        return None
    if task.status == TaskStatus.DONE:
        next_pending = TaskService(db).get_next_pending_task(session.project_id)
        if next_pending and next_pending.id != task.id:
            return next_pending
    if task.status in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
        next_pending = (
            db.query(Task)
            .filter(
                Task.project_id == session.project_id,
                Task.status == TaskStatus.PENDING,
            )
            .order_by(
                Task.plan_position.asc().nullslast(),
                Task.priority.desc(),
                Task.created_at.asc().nullslast(),
                Task.id.asc(),
            )
            .first()
        )
        if next_pending and next_pending.id != task.id:
            return next_pending
    return task


def _resume_checkpoint_identity_value(value: Any) -> int | None:
    """Return a durable checkpoint identity value only when it is an integer."""

    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _assert_resume_checkpoint_compatible(
    db: Session,
    *,
    session: SessionModel,
    checkpoint_data: Dict[str, Any],
    current_task_id: int | None,
) -> int:
    """Fail closed before dispatch when a checkpoint is not this resume context."""

    context = checkpoint_data.get("context", {}) or {}
    checkpoint_session_id = _resume_checkpoint_identity_value(
        checkpoint_data.get("session_id")
    )
    checkpoint_task_id = _resume_checkpoint_identity_value(context.get("task_id"))
    checkpoint_project_id = _resume_checkpoint_identity_value(
        context.get("project_id", checkpoint_data.get("project_id"))
    )

    if checkpoint_session_id != session.id or checkpoint_task_id is None:
        raise HTTPException(
            status_code=409, detail="resume_checkpoint_identity_mismatch"
        )
    if (
        checkpoint_project_id is not None
        and checkpoint_project_id != session.project_id
    ):
        raise HTTPException(
            status_code=409, detail="resume_checkpoint_identity_mismatch"
        )
    if current_task_id is not None and checkpoint_task_id != current_task_id:
        raise HTTPException(
            status_code=409, detail="resume_checkpoint_identity_mismatch"
        )

    checkpoint_task = db.query(Task).filter(Task.id == checkpoint_task_id).first()
    if checkpoint_task is None or checkpoint_task.project_id != session.project_id:
        raise HTTPException(
            status_code=409, detail="resume_checkpoint_identity_mismatch"
        )
    if checkpoint_task.status in {
        TaskStatus.DONE,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }:
        raise HTTPException(
            status_code=409, detail="resume_checkpoint_task_not_resumable"
        )
    return checkpoint_task_id


def _maybe_resume_manual_session_work(
    db: Session,
    *,
    session: SessionModel,
    session_instance_id: str,
    allow_checkpoint_resume: bool = True,
) -> list[dict[str, Any]]:
    """For manual-mode restart, continue the last selected task when possible."""

    from app.tasks.worker import execute_orchestration_task

    latest_link = _latest_session_task_link(db, session.id)
    if not latest_link:
        return []

    task = db.query(Task).filter(Task.id == latest_link.task_id).first()
    if not task:
        return []

    checkpoint_service = CheckpointService(db)
    try:
        checkpoint_data = _load_replayable_resume_checkpoint(
            checkpoint_service, session.id
        )
    except CheckpointError:
        checkpoint_data = None
    resolved_checkpoint_name = None
    resume_has_progress = _checkpoint_has_execution_progress(checkpoint_data)
    if resume_has_progress:
        try:
            require_resume_provenance()
        except WorkflowLifecycleError as exc:
            raise HTTPException(status_code=409, detail=exc.reason) from exc
    if checkpoint_data is not None:
        resolved_checkpoint_name = checkpoint_data.get(
            "_resolved_checkpoint_name"
        ) or checkpoint_data.get("checkpoint_name")
        checkpoint_task_id = (checkpoint_data.get("context", {}) or {}).get("task_id")
        if checkpoint_task_id:
            checkpoint_task = (
                db.query(Task).filter(Task.id == checkpoint_task_id).first()
            )
            if checkpoint_task:
                task = checkpoint_task

    _ensure_session_task_ready_for_resume(
        db,
        session=session,
        task=task,
        resumed_at=datetime.now(timezone.utc),
    )

    if allow_checkpoint_resume and resume_has_progress and resolved_checkpoint_name:
        prompt = task.description or task.title
        try:
            with project_execution_serialization_admission(
                db,
                session_id=session.id,
                task_id=task.id,
            ):
                task_execution = create_task_execution(
                    db,
                    session_id=session.id,
                    task_id=task.id,
                )
                db.commit()
        except ProjectExecutionSerializationConflict as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        result = execute_orchestration_task.delay(
            session_id=session.id,
            task_id=task.id,
            prompt=prompt,
            timeout_seconds=DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
            resume_checkpoint_name=resolved_checkpoint_name,
            expected_session_instance_id=session_instance_id,
            task_execution_id=task_execution.id,
        )
        db.add(
            LogEntry(
                session_id=session.id,
                session_instance_id=session_instance_id,
                task_id=task.id,
                task_execution_id=task_execution.id,
                level="INFO",
                message=(
                    f"Manual session restart resumed task {task.id} from checkpoint "
                    f"{resolved_checkpoint_name}"
                ),
                log_metadata=json.dumps(
                    {
                        "celery_task_id": result.id,
                        "task_execution_id": task_execution.id,
                        "dispatch_mode": "checkpoint_resume",
                        "checkpoint_name": resolved_checkpoint_name,
                    }
                ),
            )
        )
        db.commit()
        return [
            {
                "task_id": task.id,
                "task_name": task.title,
                "task_execution_id": task_execution.id,
                "celery_id": result.id,
                "dispatch_mode": "checkpoint_resume",
                "checkpoint_name": resolved_checkpoint_name,
            }
        ]

    queued = queue_task_for_session(
        db=db,
        session=session,
        task_id=task.id,
        timeout_seconds=DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
    )
    queued["dispatch_mode"] = "fresh_requeue"
    return [queued]


def _load_replayable_resume_checkpoint(
    checkpoint_service: CheckpointService,
    session_id: int,
    *,
    checkpoint_name: str | None = None,
) -> Dict[str, Any] | None:
    """Return a checkpoint only when it has real execution progress to replay.

    Explicit caller choices are still honored and may return a low-fidelity
    checkpoint so the worker can decide how to recover. Automatic resumes are
    stricter: they only reuse checkpoints that contain a saved plan, step
    results, or a non-zero execution cursor.
    """

    if checkpoint_name:
        return checkpoint_service.load_resume_checkpoint(
            session_id, checkpoint_name=checkpoint_name
        )

    for candidate_name in ("autosave_latest", "autosave_error", None):
        try:
            payload = checkpoint_service.load_resume_checkpoint(
                session_id, checkpoint_name=candidate_name
            )
        except CheckpointError:
            continue
        if _checkpoint_has_execution_progress(payload):
            return payload
    return None


def _session_has_checkpoint_artifacts(checkpoint_root: Path, session_id: int) -> bool:
    """Check both checkpoint formats without treating permission errors as absence."""

    try:
        if not checkpoint_root.exists():
            return False
        if any(checkpoint_root.glob(f"session_{session_id}_*.json")):
            return True
        session_root = checkpoint_root / f"session_{session_id}"
        if not session_root.exists():
            return False
        return any(path.is_file() for path in session_root.rglob("*"))
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail="workflow_budget_checkpoint_state_unavailable",
        ) from exc


async def start_session_lifecycle(db: Session, session_id: int) -> Dict[str, Any]:
    """Start a session and queue work if needed."""
    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if enforcement_enabled():
        if normalize_session_status(session.status) == SessionStatus.RUNNING.value:
            raise HTTPException(
                status_code=409,
                detail="workflow_budget_resume_unsupported",
            )
        if session.execution_mode == "manual":
            configured_checkpoint_dir = Path(settings.CHECKPOINT_DIR).expanduser()
            if not configured_checkpoint_dir.is_absolute():
                configured_checkpoint_dir = Path.cwd() / configured_checkpoint_dir
            configured_checkpoint_dir = configured_checkpoint_dir.resolve()
            has_checkpoint = _session_has_checkpoint_artifacts(
                configured_checkpoint_dir, session.id
            )
            if not has_checkpoint:
                legacy_checkpoint_dir = Path(
                    CheckpointService.LEGACY_CHECKPOINT_DIR
                ).resolve()
                if legacy_checkpoint_dir != configured_checkpoint_dir:
                    has_checkpoint = _session_has_checkpoint_artifacts(
                        legacy_checkpoint_dir, session.id
                    )
            if has_checkpoint:
                try:
                    require_resume_provenance()
                except WorkflowLifecycleError as exc:
                    raise HTTPException(status_code=409, detail=exc.reason) from exc

    recovered_orphaned_run = _recover_orphaned_running_session_if_needed(
        db, session=session
    )
    if recovered_orphaned_run:
        db.refresh(session)

    if normalize_session_status(session.status) in {
        SessionStatus.RUNNING.value,
        SessionStatus.PAUSED.value,
    }:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Session is already {session.status}; active execution is in progress. "
                "Use stop or resume instead."
            ),
        )

    if (
        normalize_session_status(session.status) == SessionStatus.PENDING.value
        and session.is_active
    ):
        logger.warning(
            "Session %s is stuck in pending state with is_active=True. Resetting...",
            session_id,
        )
        mark_session_stopped(session)
        db.commit()

    start_transition = resolve_session_transition(session.status, "start")
    if not start_transition.allowed:
        raise HTTPException(status_code=400, detail="Session is not startable")

    durable_target = _durable_session_task_target(db, session)
    if durable_target is not None and durable_target.status == TaskStatus.RUNNING:
        raise HTTPException(
            status_code=409,
            detail=(
                "Task is already running; active execution is in progress. "
                "Open the linked session to monitor it."
            ),
        )

    try:
        session_instance_id = str(uuid.uuid4())
        session.instance_id = session_instance_id

        runtime = create_agent_runtime(
            db,
            session_id,
            use_demo_mode=False,
            role=BackendRole.EXECUTION,
        )
        task_description = session.description or session.name
        logger.info(
            "Starting session %s with description: %s, instance: %s",
            session_id,
            task_description[:50],
            session_instance_id,
        )
        session_key = await runtime.create_session(task_description)

        clear_session_alert(session)

        if session.project_id:
            task_service = TaskService(db)
            project_tasks = task_service.get_project_tasks(session.project_id)

            stale_running_links = (
                db.query(SessionTask)
                .filter(
                    SessionTask.session_id == session_id,
                    SessionTask.status == TaskStatus.RUNNING,
                )
                .all()
            )
            stale_running_tasks = []
            for link in stale_running_links:
                task = next(
                    (
                        candidate
                        for candidate in project_tasks
                        if candidate.id == link.task_id
                    ),
                    None,
                )
                if not task:
                    continue

                other_active_link = (
                    db.query(SessionTask)
                    .join(SessionModel, SessionTask.session_id == SessionModel.id)
                    .filter(
                        SessionTask.task_id == task.id,
                        SessionTask.session_id != session_id,
                        SessionTask.status == TaskStatus.RUNNING,
                        SessionModel.deleted_at.is_(None),
                        SessionModel.status.in_(["pending", "running", "active"]),
                    )
                    .first()
                )
                if other_active_link:
                    continue

                mark_task_attempt_pending(
                    task=task,
                    session_task_link=link,
                    reset_started_at=True,
                    error_message=None,
                )
                stale_running_tasks.append(task)

            if stale_running_tasks:
                db.add(
                    LogEntry(
                        session_id=session_id,
                        session_instance_id=session_instance_id,
                        level="INFO",
                        message=f"Recovered {len(stale_running_tasks)} stale running task(s) for restart",
                    )
                )
                db.commit()

            pending_tasks = task_service.get_project_tasks(session.project_id)
            queued_tasks = []
            if session.execution_mode == "automatic":
                explicit_task_id = (
                    None
                    if durable_target is not None
                    else _explicit_task_id_from_session(session)
                )
                next_task = durable_target
                if explicit_task_id is not None:
                    next_task = next(
                        (
                            task
                            for task in task_service.get_project_tasks(
                                session.project_id
                            )
                            if task.id == explicit_task_id
                        ),
                        None,
                    )
                    if next_task and next_task.status != TaskStatus.RUNNING:
                        mark_task_attempt_pending(
                            task=next_task,
                            reset_started_at=True,
                            error_message=None,
                        )
                        db.add(
                            LogEntry(
                                session_id=session_id,
                                session_instance_id=session_instance_id,
                                level="INFO",
                                message=(
                                    f"Session explicitly scoped to task "
                                    f"{explicit_task_id}"
                                ),
                            )
                        )
                        db.commit()

                if next_task is None:
                    pending_tasks = task_service.get_project_tasks(session.project_id)
                    reopen_failed_ordered_task_if_needed(
                        db,
                        session,
                        ignore_recovery_budget=(session.execution_mode == "automatic"),
                    )
                    pending_tasks = task_service.get_project_tasks(session.project_id)
                    next_task = task_service.get_next_pending_task(session.project_id)

                if next_task:
                    queue_kwargs = {
                        "db": db,
                        "session": session,
                        "task_id": next_task.id,
                        "timeout_seconds": DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
                    }
                    if durable_target is not None:
                        queue_kwargs["isolated_retry"] = True
                    queued_tasks.append(queue_task_for_session(**queue_kwargs))
                else:
                    mark_session_stopped(session)
                    db.add(
                        LogEntry(
                            session_id=session_id,
                            session_instance_id=session_instance_id,
                            level="WARN",
                            message="No pending tasks were available for automatic execution",
                        )
                    )
                    db.commit()
            else:
                queued_tasks = _maybe_resume_manual_session_work(
                    db,
                    session=session,
                    session_instance_id=session_instance_id,
                    allow_checkpoint_resume=not recovered_orphaned_run,
                )
                mark_session_running(session)
                db.add(
                    LogEntry(
                        session_id=session_id,
                        session_instance_id=session_instance_id,
                        level="INFO",
                        message=(
                            "Session started in manual mode."
                            + (
                                " Reused the last selected task automatically."
                                if queued_tasks
                                else " Use the session task list to choose the next task to run."
                            )
                        ),
                    )
                )
                db.commit()

            if not queued_tasks:
                task_status_summary = {
                    str(
                        task.status.value
                        if hasattr(task.status, "value")
                        else task.status
                    ): 0
                    for task in pending_tasks
                }
                for task in pending_tasks:
                    key = str(
                        task.status.value
                        if hasattr(task.status, "value")
                        else task.status
                    )
                    task_status_summary[key] = task_status_summary.get(key, 0) + 1

                db.add(
                    LogEntry(
                        session_id=session_id,
                        session_instance_id=session_instance_id,
                        level="WARN",
                        message="No tasks were queued for this session start",
                        log_metadata=json.dumps(
                            {"task_status_summary": task_status_summary}
                        ),
                    )
                )
                db.commit()

            session_key = (
                f"{session_key}:tasks={','.join([str(t['task_id']) for t in queued_tasks])}"
                if queued_tasks
                else session_key
            )

        session.started_at = datetime.now(timezone.utc)
        if session.execution_mode == "manual":
            mark_session_running(session)
        elif session.status != "stopped":
            mark_session_running(session)
        session.instance_id = session_instance_id
        db.commit()

        db.add(
            LogEntry(
                session_id=session_id,
                session_instance_id=session_instance_id,
                level="INFO",
                message=f"Session started: {session.name}",
                log_metadata=json.dumps(
                    {
                        "event_type": "session_started",
                        "session_id": session_id,
                        "instance_id": session_instance_id,
                        "session_key": session_key,
                        "task_description": task_description,
                        "execution_mode": session.execution_mode,
                    }
                ),
            )
        )
        db.commit()

        return _with_lifecycle_projection(
            db,
            session,
            {
                "status": "started",
                "session_key": session_key,
                "session_id": session_id,
                "message": f"Session '{session.name}' started successfully",
            },
        )
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        db.add(
            LogEntry(
                session_id=session_id,
                level="ERROR",
                message=f"Failed to start session: {str(exc)}",
                log_metadata=json.dumps(
                    {
                        "event_type": "session_start_failed",
                        "session_id": session_id,
                        "error": str(exc),
                    }
                ),
            )
        )
        db.commit()
        raise HTTPException(status_code=500, detail=str(exc))


async def stop_session_lifecycle(
    db: Session,
    session_id: int,
    *,
    force: bool = False,
    initiated_by: str | None = None,
    source: str | None = None,
) -> Dict[str, Any]:
    """Stop a running or paused session."""
    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if session.status == "stopped":
        return _with_stopped_session_projection(
            db,
            session,
            {
                "status": "stopped",
                "session_id": session_id,
                "initiated_by": initiated_by or "unknown",
                "source": source or "unspecified",
                "message": f"Session '{session.name}' is already stopped",
            },
        )
    normalized_status = normalize_session_status(session.status)
    if normalized_status not in [
        "running",
        "paused",
        "active",
        "awaiting_input",
        "recovering",
        "retry_pending",
    ]:
        raise HTTPException(status_code=400, detail="Session is not running")
    stop_transition = resolve_session_transition(
        normalize_session_status(session.status),
        "stop",
    )
    if not stop_transition.allowed:
        raise HTTPException(status_code=400, detail="Session is not stoppable")

    # Capture response scalars before commit/rollback expires ORM attributes.
    response = {
        "status": "stopped",
        "session_id": session_id,
        "initiated_by": initiated_by or "unknown",
        "source": source or "unspecified",
        "message": f"Session '{session.name}' stopped successfully",
    }

    try:
        checkpoint_name = None
        try:
            checkpoint_service = CheckpointService(db)
            try:
                latest_checkpoint = checkpoint_service.load_checkpoint(session_id)
            except Exception:
                latest_checkpoint = None
            if not _checkpoint_has_execution_progress(latest_checkpoint):
                latest_checkpoint = (
                    _build_checkpoint_payload_from_session_state(db, session=session)
                    or latest_checkpoint
                )
            if not latest_checkpoint:
                raise CheckpointError(
                    f"No replayable checkpoint state found for session {session_id}"
                )
            checkpoint_name = f"stopped_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
            checkpoint_service.save_checkpoint(
                session_id=session_id,
                checkpoint_name=checkpoint_name,
                context_data=latest_checkpoint.get("context", {}),
                orchestration_state=latest_checkpoint.get("orchestration_state", {}),
                current_step_index=latest_checkpoint.get("current_step_index"),
                step_results=latest_checkpoint.get("step_results", []),
            )
        except Exception:
            checkpoint_name = None

        revoked_ids = revoke_session_celery_tasks(db, session_id, terminate=True)
        backend_lease = (
            {"status": "not_owned", "backend_id": None}
            if normalized_status == "retry_pending"
            else await _await_backend_lease_release(
                db,
                session_id=session_id,
            )
        )
        # A queued autonomous continuation has no live provider session to
        # stop.  Revocation below is the authoritative action and fences the
        # delayed delivery.  Keep the runtime stop for active generations.
        runtime_stop = "skipped"
        if not force and normalized_status != "retry_pending":
            runtime = create_agent_runtime(
                db,
                session_id,
                use_demo_mode=False,
                role=BackendRole.EXECUTION,
                backend_override=backend_lease.get("backend_id"),
            )
            try:
                await runtime.stop_session()
                runtime_stop = "stopped"
            except UnsupportedCapabilityError:
                # P46D-04: a stateless chat backend owns no runtime session, so
                # there is nothing to stop beyond the delivery revoked above.
                # Every other runtime stop failure still fails the Stop.
                runtime_stop = "unsupported"

        _running_link = (
            db.query(SessionTask)
            .filter(
                SessionTask.session_id == session_id,
                SessionTask.status == TaskStatus.RUNNING,
            )
            .first()
        )
        logger.info(
            "[STOP] session=%s task_id=%s initiated_by=%s source=%s "
            "handle_task_failure=False knowledge_failure_recording=skipped_manual_stop",
            session_id,
            _running_link.task_id if _running_link else None,
            initiated_by,
            source,
        )
        stopped_execution_ids = [
            row.id
            for row in db.query(TaskExecution.id).filter(
                TaskExecution.session_id == session_id,
                TaskExecution.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
            )
        ]
        TaskService(db).cancel_task_execution_change_sets(stopped_execution_ids)
        reset_count = _reset_running_session_tasks(
            db,
            session_id=session_id,
            next_status=TaskStatus.PENDING,
            terminalize=True,
            stop_reason="Operator requested stop",
        )
        orphan_reset_count = _reset_orphan_running_project_tasks_for_session_stop(
            db,
            session=session,
            next_status=TaskStatus.PENDING,
        )
        db.flush()
        revoke_autonomous_continuation(
            db,
            session,
            resulting_status="stopped",
            reason="Operator requested stop",
            changed_at=datetime.now(timezone.utc),
        )
        # Preserve the characterized legacy mutation call site while the
        # canonical revocation primitive owns the fence and attempt cleanup.
        mark_session_stopped(session, stopped_at=session.stopped_at)
        backend_lease = (
            {"status": "not_owned", "backend_id": None}
            if normalized_status == "retry_pending"
            else await _await_backend_lease_release(
                db,
                session_id=session_id,
            )
        )
        db.commit()
    except HTTPException:
        raise
    except Exception as exc:
        # Discard flushed stop mutations so a failed stop never commits them.
        db.rollback()
        # Failure reporting must not reacquire the database writer lock that
        # may have caused cancellation to fail.  Use only scalar request data;
        # ORM attributes expire on rollback and could trigger another DB access.
        logger.exception("Failed to stop session: session_id=%s", session_id)
        raise HTTPException(status_code=500, detail=str(exc))

    # Only the transaction above decides whether cancellation succeeded. Workflow
    # closure and the success log are ancillary and cannot undo that commit.
    try:
        # Stop terminalized every attempt; the Session's logical runs end.
        close_session_workflows(db, session_id, reason="session_stopped")

        db.add(
            LogEntry(
                session_id=session_id,
                level="INFO",
                message=f"Session stopped: {session.name}",
                log_metadata=json.dumps(
                    {
                        "event_type": "session_stopped",
                        "session_id": session_id,
                        "force": force,
                        "initiated_by": initiated_by or "unknown",
                        "source": source or "unspecified",
                        "revoked_task_ids": revoked_ids,
                        "backend_lease": backend_lease,
                        "runtime_stop": runtime_stop,
                        "checkpoint_name": checkpoint_name,
                        "reset_running_tasks": reset_count,
                        "reset_orphan_running_tasks": orphan_reset_count,
                    }
                ),
            )
        )
        db.commit()

    except Exception:
        db.rollback()
        logger.exception(
            "Stop committed; post-commit cleanup failed: session_id=%s", session_id
        )

    return _with_stopped_session_projection(db, session, response)


async def pause_session_lifecycle(db: Session, session_id: int) -> Dict[str, Any]:
    """Pause a running session and save checkpoint state."""
    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    normalized_status = normalize_session_status(session.status)
    if normalized_status not in [
        "running",
        "paused",
        "active",
        "recovering",
        "retry_pending",
    ]:
        raise HTTPException(status_code=400, detail="Session is not running")

    try:
        revoked_ids = revoke_session_celery_tasks(db, session_id, terminate=True)
        checkpoint_name = None
        checkpoint_service = CheckpointService(db)
        try:
            latest_checkpoint = _select_checkpoint_payload_for_pause(
                checkpoint_service, session_id
            )
            if not latest_checkpoint:
                latest_checkpoint = _build_checkpoint_payload_from_session_state(
                    db, session=session
                )
            if not latest_checkpoint:
                raise CheckpointError(
                    f"No replayable checkpoint state found for session {session_id}"
                )
            checkpoint_name = f"paused_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
            checkpoint_service.save_checkpoint(
                session_id=session_id,
                checkpoint_name=checkpoint_name,
                context_data=latest_checkpoint.get("context", {}),
                orchestration_state=latest_checkpoint.get("orchestration_state", {}),
                current_step_index=latest_checkpoint.get("current_step_index"),
                step_results=latest_checkpoint.get("step_results", []),
            )
        except Exception:
            # retry_pending has no live runtime to pause.  Its durable marker
            # is revoked below, which is also what fences its stale delivery.
            if normalized_status == "retry_pending":
                latest_execution = None
            else:
                latest_execution = _latest_task_execution(db, session_id)
                latest_session_task = (
                    db.query(SessionTask)
                    .filter(SessionTask.session_id == session_id)
                    .order_by(
                        SessionTask.started_at.desc().nullslast(), SessionTask.id.desc()
                    )
                    .first()
                )
                runtime = create_agent_runtime(
                    db,
                    session_id,
                    latest_session_task.task_id if latest_session_task else None,
                    use_demo_mode=False,
                    role=BackendRole.EXECUTION,
                    backend_override=(
                        latest_execution.backend_id if latest_execution else None
                    ),
                )
                await runtime.pause_session()

        reset_count = _reset_running_session_tasks(
            db,
            session_id=session_id,
            next_status=TaskStatus.PENDING,
        )
        db.flush()
        revoke_autonomous_continuation(
            db,
            session,
            resulting_status="paused",
            reason="Operator requested pause",
            changed_at=datetime.now(timezone.utc),
        )
        # Preserve the characterized legacy mutation call site; revocation
        # above has already rotated the generation and cleared continuation.
        mark_session_paused(
            session,
            paused_at=session.paused_at,
            is_active=False,
        )
        db.commit()

        db.add(
            LogEntry(
                session_id=session_id,
                level="INFO",
                message=f"Session paused: {session.name}",
                log_metadata=json.dumps(
                    {
                        "event_type": "session_paused",
                        "failure_cause": "operator_requested_pause",
                        "session_id": session_id,
                        "revoked_task_ids": revoked_ids,
                        "checkpoint_name": checkpoint_name,
                        "reset_running_tasks": reset_count,
                    }
                ),
            )
        )
        db.commit()

        return _with_lifecycle_projection(
            db,
            session,
            {
                "status": "paused",
                "session_id": session_id,
                "message": f"Session '{session.name}' paused successfully",
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        db.add(
            LogEntry(
                session_id=session_id,
                level="ERROR",
                message=f"Failed to pause session: {str(exc)}",
                log_metadata=json.dumps(
                    {
                        "event_type": "session_pause_failed",
                        "session_id": session_id,
                        "error": str(exc),
                    }
                ),
            )
        )
        db.commit()
        raise HTTPException(status_code=500, detail=str(exc))


async def request_human_intervention_lifecycle(
    db: Session,
    session_id: int,
    *,
    intervention_type: str,
    prompt: str,
    task_id: int | None = None,
    context_snapshot: Dict[str, Any] | None = None,
    expires_in_minutes: int = 120,
    initiated_by: str = "human",
) -> Dict[str, Any]:
    """Pause execution and create a HITL intervention request."""
    from app.services.session.intervention_service import create_intervention_request

    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    req = create_intervention_request(
        db,
        session_id=session_id,
        project_id=session.project_id,
        intervention_type=intervention_type,
        prompt=prompt,
        task_id=task_id,
        context_snapshot=context_snapshot,
        expires_in_minutes=expires_in_minutes,
        initiated_by=initiated_by,
    )

    return _with_lifecycle_projection(
        db,
        session,
        {
            "status": "awaiting_input",
            "session_id": session_id,
            "intervention_id": req.id,
            "intervention_type": req.intervention_type,
            "message": f"Session '{session.name}' is now waiting for human input",
        },
    )


def latest_execution_refuses_resume(db: Session, session_id: int) -> bool:
    """Whether Resume refuses this Session: its latest Task Execution FAILED.

    Resume is continuation, never authorization for a new root after a
    terminal Task Execution failure. Keep this product boundary with
    enforcement off as well: the budget subsystem is optional, terminality is
    not. CANCELLED is not refused: operator Pause normalizes a live attempt
    to CANCELLED, and Pause/Resume must continue it.
    """

    latest_execution = (
        db.query(TaskExecution)
        .filter(TaskExecution.session_id == session_id)
        .order_by(TaskExecution.id.desc())
        .first()
    )
    return latest_execution is not None and latest_execution.status == TaskStatus.FAILED


async def resume_session_lifecycle(
    db: Session,
    session_id: int,
    *,
    checkpoint_name: str | None = None,
) -> Dict[str, Any]:
    """Resume a paused, stopped, or awaiting_input session from checkpoint."""
    from app.tasks.worker import execute_orchestration_task

    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    try:
        require_resume_provenance()
    except WorkflowLifecycleError as exc:
        raise HTTPException(status_code=409, detail=exc.reason) from exc
    previous_status = session.status
    previous_is_active = session.is_active
    previous_resumed_at = session.resumed_at
    dispatch_submitted = False
    if normalize_session_status(session.status) == SessionStatus.RUNNING.value:
        _recover_orphaned_running_session_if_needed(db, session=session)
        db.refresh(session)
    resume_transition = resolve_session_transition(session.status, "resume")
    if not resume_transition.allowed:
        raise HTTPException(status_code=400, detail="Session is not resumable")

    if latest_execution_refuses_resume(db, session_id):
        raise HTTPException(
            status_code=409,
            detail="Previous workflow terminated; this Session cannot resume it",
        )

    try:
        checkpoint_service = CheckpointService(db)
        latest_session_task = (
            db.query(SessionTask)
            .filter(SessionTask.session_id == session_id)
            .order_by(SessionTask.started_at.desc().nullslast(), SessionTask.id.desc())
            .first()
        )
        probed_checkpoints: list[Dict[str, Any]] = []
        if checkpoint_name:
            checkpoint_data = _load_replayable_resume_checkpoint(
                checkpoint_service,
                session_id,
                checkpoint_name=checkpoint_name,
            )
        else:
            checkpoint_data = None
            for candidate_name in ("autosave_latest", "autosave_error", None):
                try:
                    payload = checkpoint_service.load_resume_checkpoint(
                        session_id, checkpoint_name=candidate_name
                    )
                except CheckpointError:
                    continue
                probed_checkpoints.append(payload)
                if _checkpoint_has_execution_progress(payload):
                    checkpoint_data = payload
                    break
        requested_checkpoint_name = None
        resolved_checkpoint_name = None
        restore_fidelity: Dict[str, Any] = {
            "score": 0,
            "status": "none",
            "summary": "No replayable checkpoint was selected; session will restart from the current workspace",
            "present_signals": [],
            "warnings": ["missing execution progress"],
        }
        context_data: Dict[str, Any] = {}
        task_id = latest_session_task.task_id if latest_session_task else None

        if checkpoint_data is not None:
            checkpoint_task_id = _assert_resume_checkpoint_compatible(
                db,
                session=session,
                checkpoint_data=checkpoint_data,
                current_task_id=task_id,
            )
            requested_checkpoint_name = checkpoint_data.get(
                "_requested_checkpoint_name"
            )
            resolved_checkpoint_name = checkpoint_data.get(
                "_resolved_checkpoint_name"
            ) or checkpoint_data.get("checkpoint_name")
            restore_fidelity = checkpoint_service._checkpoint_restore_fidelity(
                checkpoint_data
            )
            context_data = checkpoint_data.get("context", {})
            task_id = task_id or checkpoint_task_id
        elif checkpoint_name:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"No replayable checkpoint found for session {session_id}: "
                    f"'{checkpoint_name}'"
                ),
            )

        if not task_id:
            if checkpoint_name:
                try:
                    fallback_checkpoint = checkpoint_service.load_resume_checkpoint(
                        session_id, checkpoint_name=checkpoint_name
                    )
                except CheckpointError as checkpoint_error:
                    raise HTTPException(
                        status_code=404,
                        detail=(
                            f"No usable checkpoint found for session {session_id}: "
                            f"{checkpoint_error}"
                        ),
                    ) from checkpoint_error
                requested_checkpoint_name = fallback_checkpoint.get(
                    "_requested_checkpoint_name"
                )
                resolved_checkpoint_name = fallback_checkpoint.get(
                    "_resolved_checkpoint_name"
                ) or fallback_checkpoint.get("checkpoint_name")
                restore_fidelity = checkpoint_service._checkpoint_restore_fidelity(
                    fallback_checkpoint
                )
                context_data = fallback_checkpoint.get("context", {})
                task_id = context_data.get("task_id")
            else:
                for fallback_checkpoint in probed_checkpoints:
                    context_data = fallback_checkpoint.get("context", {}) or {}
                    task_id = context_data.get("task_id")
                    if task_id:
                        restore_fidelity = (
                            checkpoint_service._checkpoint_restore_fidelity(
                                fallback_checkpoint
                            )
                        )
                        break

        task = _resolve_resume_task(db, session=session, task_id=task_id)
        if not task:
            raise HTTPException(
                status_code=404, detail="No task found to resume from checkpoint"
            )

        resumed_at = datetime.now(timezone.utc)
        session.instance_id = str(uuid.uuid4())
        mark_session_running(session)
        session.resumed_at = resumed_at
        db.commit()
        db.flush()
        _ensure_session_task_ready_for_resume(
            db,
            session=session,
            task=task,
            resumed_at=resumed_at,
        )
        prompt = context_data.get("task_description") or task.description or task.title
        resume_has_progress = _checkpoint_has_execution_progress(checkpoint_data)

        if resume_has_progress:
            try:
                with project_execution_serialization_admission(
                    db,
                    session_id=session_id,
                    task_id=task.id,
                ):
                    task_execution = create_task_execution(
                        db,
                        session_id=session_id,
                        task_id=task.id,
                    )
                    db.commit()
            except ProjectExecutionSerializationConflict as exc:
                db.rollback()
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            result = execute_orchestration_task.delay(
                session_id=session_id,
                task_id=task.id,
                prompt=prompt,
                timeout_seconds=DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
                resume_checkpoint_name=resolved_checkpoint_name,
                expected_session_instance_id=session.instance_id,
                task_execution_id=task_execution.id,
            )
            dispatch_mode = "checkpoint_resume"
            task_execution_id = task_execution.id
            dispatch_submitted = True
        else:
            queued = queue_task_for_session(
                db=db,
                session=session,
                task_id=task.id,
                timeout_seconds=DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
            )

            celery_id_for_log = queued["celery_id"]
            dispatch_mode = "fresh_requeue"
            task_execution_id = queued.get("task_execution_id")
            dispatch_submitted = True
        if resume_has_progress:
            celery_id_for_log = result.id

        db.add(
            LogEntry(
                session_id=session_id,
                task_execution_id=task_execution_id,
                level="INFO",
                message=(
                    f"Session resumed: {session.name}"
                    + (
                        f" (requested checkpoint: {requested_checkpoint_name}, resolved checkpoint: {resolved_checkpoint_name})"
                        if requested_checkpoint_name
                        and requested_checkpoint_name != resolved_checkpoint_name
                        else (
                            f" (checkpoint: {resolved_checkpoint_name})"
                            if resume_has_progress and resolved_checkpoint_name
                            else " (fresh run from current workspace)"
                        )
                    )
                ),
                log_metadata=json.dumps(
                    {
                        "event_type": "session_resumed",
                        "session_id": session_id,
                        "requested_checkpoint_name": requested_checkpoint_name,
                        "checkpoint_name": resolved_checkpoint_name,
                        "resolved_checkpoint_name": resolved_checkpoint_name,
                        "celery_task_id": celery_id_for_log,
                        "task_execution_id": task_execution_id,
                        "task_id": task.id,
                        "restore_fidelity": restore_fidelity,
                        "dispatch_mode": dispatch_mode,
                    }
                ),
            )
        )
        db.commit()

        return _with_lifecycle_projection(
            db,
            session,
            {
                "status": "resumed",
                "session_id": session_id,
                "requested_checkpoint_name": requested_checkpoint_name,
                "resolved_checkpoint_name": resolved_checkpoint_name,
                "restore_fidelity": restore_fidelity,
                "message": (
                    (
                        f"Session '{session.name}' resumed successfully"
                        + (
                            f" using resolved checkpoint '{resolved_checkpoint_name}' instead of '{requested_checkpoint_name}'"
                            if requested_checkpoint_name
                            and requested_checkpoint_name != resolved_checkpoint_name
                            else (
                                f" using checkpoint '{resolved_checkpoint_name}'"
                                if resolved_checkpoint_name
                                else " from the current workspace"
                            )
                        )
                    )
                    if resume_has_progress
                    else (
                        f"Session '{session.name}' resumed by queueing a fresh run from the current workspace because "
                        f"no execution progress to replay was available"
                    )
                ),
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        if not dispatch_submitted:
            session = (
                db.query(SessionModel).filter(SessionModel.id == session_id).first()
            )
            if (
                session
                and normalize_session_status(session.status)
                == SessionStatus.RUNNING.value
            ):
                session.status = previous_status
                session.is_active = previous_is_active
                session.resumed_at = previous_resumed_at
        db.add(
            LogEntry(
                session_id=session_id,
                level="ERROR",
                message=f"Failed to resume session: {str(exc)}",
                log_metadata=json.dumps(
                    {
                        "event_type": "session_resume_failed",
                        "session_id": session_id,
                        "error": str(exc),
                    }
                ),
            )
        )
        db.commit()
        raise HTTPException(status_code=500, detail=str(exc))
