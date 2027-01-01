"""Tasks API endpoints"""

import logging
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError, OperationalError
from app.schemas.pagination import paginate

from app.database import get_db
from app.models import Task, TaskStatus, Project, LogEntry, SessionTask, TaskExecution
from app.schemas import (
    DeletionConfirmation,
    TaskCreate,
    TaskPromotionRequest,
    TaskResponse,
    TaskUpdate,
    TaskWithdrawRequest,
)
from app.dependencies import get_current_active_user
from app.services.observability.log_utils import deduplicate_logs
from app.services.project.name_formatter import humanize_display_name
from app.services.planning.task_position_integrity import (
    RetryableTaskPositionLockError,
    TaskPositionConflictError,
    TaskPositionIntegrityError,
    acquire_sqlite_write_reservation,
    check_no_new_position_conflicts,
    snapshot_task_positions,
)
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.execution.runtime import (
    workspace_snapshot_key,
)
from app.services.orchestration.review_policy import build_operator_override_metadata
from app.services.orchestration.review_policy.change_sets import (
    acceptance_refusal,
    evaluator_refusal,
)
from app.services.orchestration.state.persistence import append_orchestration_event
from app.services.session.session_execution_service import (
    mark_execution_failed,
    mark_execution_pending,
)
from app.services.orchestration.state.session_state import (
    mark_session_running,
    mark_session_stopped,
)
from app.services.auth.authorization import (
    destructive_publication_authority_basis,
    project_access_filter,
)
from app.services.project.lifecycle import assert_project_launch_eligible
from app.services.session.session_runtime_service import ensure_task_workspace
from app.services.tasks.execution import (
    ProjectExecutionSerializationConflict,
    create_task_execution,
    project_execution_serialization_admission,
)
from app.services.execution.coding_workflow import (
    task_workflow,
    unsupported_reason,
)
from app.services.execution.workflow_lifecycle import (
    WorkflowLifecycleError,
    bind_new_root,
    configure_task_execution_dispatch,
    enforcement_enabled,
    publish_task_execution_dispatch,
    publisher_from_task,
    require_binding_outcome,
)
from app.services.tasks.service import ChangeSetRejectRefused, TaskService
from app.task_intent import normalize_task_intent
from app.services.tasks.task_deletion import (
    delete_task_owned_graph,
)
from app.services.execution.workflow_lifecycle import (
    RETAINED_EXECUTION_EVIDENCE_CONFLICT,
    RetainedExecutionEvidenceConflict,
    retained_execution_evidence_exists,
)
from app.services.workspace.system_settings import (
    get_effective_agent_backend,
    get_effective_agent_model_family,
    get_effective_workspace_review_policy,
    record_model_lane,
)
from app.services.workspace.project_mutation_lock import (
    ProjectMutationLockError,
    ProjectPublicationUnresolvedError,
    _pid_is_alive as _lock_owner_pid_is_alive,
    read_publication_attempt,
)
from app.services.orchestration.validation.path_authority import PathAuthorityError
from app.services.workspace.control_state_paths import (
    ControlStateLocation,
    project_control_state_location,
)
from app.services.workspace.project_isolation_service import (
    resolve_project_workspace_path,
)
from app.config import settings
from app.services.orchestration.controlled_worker_identity import (
    CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY,
    ControlledWorkerIdentityError,
    current_controlled_worker_identity_binding,
)
from app.services.orchestration.worker_boundary import (
    PROVIDER_FREE_STORED_PLAN_CONTEXT_KEY,
    provider_free_stored_plan_admission,
    provider_free_stored_plan_context,
)

logger = logging.getLogger(__name__)


def _require_root_binding_before_publish(
    db: Session,
    *,
    session,
    task,
    session_task,
    task_execution,
) -> None:
    # A managed dispatch owns T2. Binding here used to sit between the durable
    # T1 intent commit and its publisher, making an uncertain bind look like a
    # terminal API failure. The reconciler retries the exact root identity.
    if task_execution.dispatch_state is not None:
        return
    outcome = bind_new_root(
        db,
        task_execution.id,
        expected_session_instance_id=(
            session.instance_id if task_execution.dispatch_state is not None else None
        ),
    )
    try:
        require_binding_outcome(outcome, binding_kind="ROOT")
    except WorkflowLifecycleError as exc:
        completed_at = datetime.now(timezone.utc)
        message = f"Workflow identity binding failed: {exc.reason}"
        task_execution.failure_category = "workflow_binding_failed"
        mark_execution_failed(
            task=task,
            session_task_link=session_task,
            task_execution=task_execution,
            error_message=message,
            completed_at=completed_at,
        )
        mark_session_stopped(session, stopped_at=completed_at)
        db.add(
            LogEntry(
                session_id=session.id,
                session_instance_id=session.instance_id,
                task_id=task.id,
                task_execution_id=task_execution.id,
                level="ERROR",
                message="Task not published because workflow identity binding failed",
                log_metadata=json.dumps(
                    {
                        "event_type": "workflow_binding_failed",
                        "failure_category": "workflow_binding_failed",
                        "binding_outcome": getattr(outcome, "value", None),
                        "task_execution_id": task_execution.id,
                    }
                ),
            )
        )
        db.commit()
        status_code = (
            409
            if any(
                outcome in exc.reason
                for outcome in (
                    "OPEN_WORKFLOW_EXISTS",
                    "WORKFLOW_INFERENCE_DEADLINE_EXCEEDED",
                )
            )
            else 503
        )
        raise HTTPException(
            status_code=status_code,
            detail={
                "code": "WORKFLOW_BINDING_FAILED",
                "reason": exc.reason,
                "task_execution_id": task_execution.id,
            },
        ) from exc


# Pydantic models for overwrite protection
class OverwriteCheckRequest(BaseModel):
    """Request model for overwrite check"""

    project_id: int
    task_subfolder: str
    planned_files: List[str] = Field(default_factory=list)


class BackupResponse(BaseModel):
    """Response model for backup creation"""

    success: bool
    backup_path: Optional[str] = None
    files_backed_up: Optional[int] = None
    error: Optional[str] = None


# Outcome fields the retired certification runner put into a planning contract.
_REVIEW_AUTHORITY_FIELDS = {
    "review_expectation",
    "review_contract",
    "publication_expectation",
    "publication_contract",
}


def _names_review_authority(value: Any) -> bool:
    if isinstance(value, dict):
        return bool(_REVIEW_AUTHORITY_FIELDS & value.keys()) or any(
            map(_names_review_authority, value.values())
        )
    return isinstance(value, list) and any(map(_names_review_authority, value))


class TaskRetryRequest(BaseModel):
    model_config = {"extra": "forbid"}

    session_id: Optional[int] = None
    execution_scope: Optional[str] = None
    create_new_session: bool = False
    planner_contract: Optional[Dict[str, Any]] = None
    retry_intent: Optional[Literal["ordinary", "request_changes"]] = None
    # Which attempt's changes to continue; without it, those of the latest one.
    source_task_execution_id: Optional[int] = None

    @field_validator("planner_contract")
    @classmethod
    def refuse_review_authority(
        cls, value: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        if _names_review_authority(value):
            raise ValueError(
                "A planning contract cannot decide about review or publication. "
                f"Remove {', '.join(sorted(_REVIEW_AUTHORITY_FIELDS))}."
            )
        return value


class DirectExecuteRequest(BaseModel):
    """Compatibility input for the asynchronous canonical adapter."""

    model_config = {"extra": "forbid"}

    prompt: Optional[str] = None
    session_id: Optional[int] = None


class TaskChangeSetRejectRequest(BaseModel):
    task_execution_id: Optional[int] = None
    note: Optional[str] = None


class TaskChangeSetAcceptRequest(BaseModel):
    task_execution_id: Optional[int] = None
    note: Optional[str] = None
    deletion_confirmation: Optional[DeletionConfirmation] = None


router = APIRouter()

# Constants
MAX_PROMPT_LENGTH = 50000  # Max prompt length to avoid context window overflow
DEFAULT_TASK_RETRY_TIMEOUT_SECONDS = 1800


def _resolve_task_subfolder_name(task: Task) -> str:
    if getattr(task, "task_subfolder", None):
        return str(task.task_subfolder)

    title = (task.title or "").strip().lower()
    slug = "".join(char if char.isalnum() else "-" for char in title)
    slug = "-".join(part for part in slug.split("-") if part)
    return f"task-{slug}" if slug else f"task-{task.id}"


def _prepare_task_for_fresh_execution(
    task: Task, clear_saved_plan: bool = False
) -> None:
    """Reset task execution state before a fresh run."""
    mark_execution_pending(
        task=task,
        reset_started_at=True,
        reset_steps=clear_saved_plan,
        error_message=None,
    )


def _resolve_retry_event_project_dir(
    *,
    project: Project | None,
    task: Task,
    task_workspace: Dict,
    db: Session,
) -> Path | str | ControlStateLocation:
    workspace_path = task_workspace.get("workspace_path")
    if not project:
        return workspace_path or "."

    project_root = resolve_project_workspace_path(
        project.workspace_path,
        project.name,
        db=db,
    )
    try:
        candidate = Path(str(workspace_path or "")).resolve()
        candidate.relative_to(project_root)
        return candidate
    except (OSError, ValueError):
        pass

    subfolder = (
        task_workspace.get("task_subfolder")
        or task_workspace.get("stored_task_subfolder")
        or getattr(task, "task_subfolder", None)
    )
    if subfolder:
        return project_root / str(subfolder)
    return project_root


def _get_active_task_session(db: Session, task_id: int) -> Optional[int]:
    from app.models import Session as SessionModel

    active_session = (
        db.query(SessionTask)
        .join(SessionTask.session)
        .filter(
            SessionTask.task_id == task_id,
            SessionTask.status == TaskStatus.RUNNING,
            SessionModel.deleted_at.is_(None),
            SessionModel.status.in_(["pending", "running", "active"]),
        )
        .order_by(SessionTask.started_at.desc().nullslast(), SessionTask.id.desc())
        .first()
    )
    return active_session.session_id if active_session else None


def _resume_automatic_chain_after_promotion(
    db: Session, task: Task, *, session_id: Optional[int]
) -> None:
    """Dispatch the next task only after physical promotion has succeeded."""
    if not session_id:
        return
    from app.models import Session as SessionModel
    from app.tasks.worker import execute_orchestration_task
    from app.tasks.worker_support.context import _get_next_pending_project_task

    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    if not session or session.execution_mode != "automatic":
        return
    # A review pauses the session. One that was stopped, or had finished its work,
    # is started again only by the operator.
    if session.status not in {"paused", "running"} or session.deleted_at:
        return
    next_task = _get_next_pending_project_task(db, task.project_id)
    if not next_task:
        return
    session_task = (
        db.query(SessionTask)
        .filter(
            SessionTask.session_id == session.id,
            SessionTask.task_id == next_task.id,
        )
        .order_by(SessionTask.id.desc())
        .first()
    )
    if not session_task:
        session_task = SessionTask(
            session_id=session.id,
            task_id=next_task.id,
            status=TaskStatus.PENDING,
        )
        db.add(session_task)
    next_execution = create_task_execution(
        db,
        session_id=session.id,
        task_id=next_task.id,
        status=TaskStatus.PENDING,
    )
    auto_advance_prompt = next_task.description or next_task.title
    auto_advance_context = provider_free_stored_plan_context(
        _attach_controlled_worker_identity(None), next_task.steps
    )
    dispatch_managed = configure_task_execution_dispatch(
        db,
        task_execution=next_execution,
        session=session,
        task=next_task,
        dispatch_kind="ROOT",
        prompt=auto_advance_prompt,
        timeout_seconds=DEFAULT_TASK_RETRY_TIMEOUT_SECONDS,
        context=auto_advance_context,
        acceptance_authority=TaskService.build_request_changes_acceptance_authority(
            task=next_task,
            acceptance_mode="ordinary",
            change_set=None,
        ),
    )
    if not dispatch_managed and (
        enforcement_enabled() or settings.CONTROLLED_WORKER_IDENTITY_REQUIRED
    ):
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Task invocation cannot be persisted for safe dispatch replay",
        )
    mark_session_running(session)
    db.add(
        LogEntry(
            session_id=session.id,
            session_instance_id=session.instance_id,
            task_id=next_task.id,
            task_execution_id=next_execution.id,
            level="INFO",
            message=f"[ORCHESTRATION] Auto-advancing after promotion to task {next_task.id}: {next_task.title}",
            log_metadata=json.dumps(
                {
                    "auto_advance": True,
                    "after_review_promotion": True,
                    "task_execution_id": next_execution.id,
                }
            ),
        )
    )
    db.commit()
    # Promotion starts the next Task's own logical run.
    _require_root_binding_before_publish(
        db,
        session=session,
        task=next_task,
        session_task=session_task,
        task_execution=next_execution,
    )
    if dispatch_managed:
        publish_task_execution_dispatch(
            db,
            next_execution.id,
            publisher=publisher_from_task(execute_orchestration_task),
        )
    else:
        execute_orchestration_task.delay(
            session_id=session.id,
            task_id=next_task.id,
            prompt=auto_advance_prompt,
            timeout_seconds=DEFAULT_TASK_RETRY_TIMEOUT_SECONDS,
            expected_session_instance_id=session.instance_id,
            task_execution_id=next_execution.id,
        )


def _require_supported_workflow(
    db: Session, workflow: Optional[str], execution_profile: Optional[str]
) -> None:
    reason = workflow and unsupported_reason(
        db, workflow, execution_profile=execution_profile
    )
    if reason:
        raise HTTPException(status_code=409, detail=reason)


def _operator_identifier(current_user) -> Optional[str]:
    if not current_user:
        return None
    email = (getattr(current_user, "email", None) or "").strip()
    if email:
        return email
    user_id = getattr(current_user, "id", None)
    return f"user:{user_id}" if user_id is not None else None


def require_task_read_access(db: Session, task_id: int, current_user) -> Task:
    """Return an authorized non-deleted Task, including retired Project history."""

    task = (
        db.query(Task)
        .join(Project, Project.id == Task.project_id)
        .filter(
            Task.id == task_id,
            Project.deleted_at.is_(None),
            project_access_filter(db, current_user),
        )
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


def require_task_runtime_eligibility(db: Session, task_id: int, current_user) -> Task:
    """Return an authorized Task whose Project can receive new runtime work."""

    task = require_task_read_access(db, task_id, current_user)
    assert_project_launch_eligible(task.project)
    return task


def _change_set_has_changes(change_set: Optional[dict]) -> bool:
    payload = (change_set or {}).get("change_set") or change_set or {}
    return int(payload.get("changed_count") or 0) > 0


def _is_open_candidate(change_set: Optional[dict]) -> bool:
    payload = (change_set or {}).get("change_set") or {}
    return (
        _change_set_has_changes(change_set)
        and payload.get("snapshot_exists") is True
        and payload.get("disposition") in (None, "", "captured")
    )


def earlier_candidate(db: Session, task: Task) -> Optional[dict]:
    """The kept changes of an earlier attempt, when no later attempt changed anything.

    P51-CORE-55: a later attempt that ended without a change does not make them
    worthless. They can be continued when the user names that attempt. Accepting
    them stays refused: a later attempt superseded them.
    """

    last = (
        db.query(TaskExecution)
        .filter(TaskExecution.task_id == task.id)
        .order_by(TaskExecution.id.desc())
        .first()
    )
    if (
        last is None
        or last.status not in {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED}
        or task.status == TaskStatus.RUNNING
        or task.workspace_status == "promoted"
    ):
        return None
    kept = TaskService(db).get_latest_task_change_set_for_task(
        task.id, with_changes=True
    )
    if not _is_open_candidate(kept) or kept.get("task_execution_id") == last.id:
        return None
    return kept


def _change_set_to_continue(
    db: Session, task: Task, task_execution_id: Optional[int]
) -> Optional[dict]:
    """The Change Set a reviewer means: the named attempt's, or the latest one."""

    latest = TaskService(db).get_latest_task_change_set_for_task(task.id)
    if task_execution_id is None:
        return latest
    for change_set in (earlier_candidate(db, task), latest):
        if (change_set or {}).get("task_execution_id") == task_execution_id:
            return change_set
    return None


def _earlier_candidate_summary(db: Session, task: Task) -> Optional[dict]:
    kept = earlier_candidate(db, task)
    return kept and {
        "task_execution_id": kept["task_execution_id"],
        "changed_count": kept["change_set"]["changed_count"],
    }


def _can_be_sent_back(
    db: Session, task: Task, task_execution_id: Optional[int] = None
) -> bool:
    """Whether Request Changes has a Candidate to work on.

    P51-CORE-55: an attempt that failed or was stopped after it changed files
    kept them. They can be corrected like a completed Candidate; accepting them
    still needs a completed attempt.
    """

    if task_execution_id is not None:
        kept = earlier_candidate(db, task)
        if (kept or {}).get("task_execution_id") == task_execution_id:
            return True
        if _change_set_to_continue(db, task, task_execution_id) is None:
            return False
    if task.status == TaskStatus.DONE:
        return True
    if task.status not in {
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        # Recovery of a killed attempt leaves the Task here.
        TaskStatus.PENDING,
    }:
        return False
    # The changes must be those of the last attempt, and it must have ended:
    # earlier ones are not what the reviewer was shown as its result.
    last = (
        db.query(TaskExecution)
        .filter(TaskExecution.task_id == task.id)
        .order_by(TaskExecution.id.desc())
        .first()
    )
    latest = TaskService(db).get_latest_task_change_set_for_task(task.id)
    if (
        last is None
        or last.status not in {TaskStatus.FAILED, TaskStatus.CANCELLED}
        or (latest or {}).get("task_execution_id") != last.id
    ):
        return False
    return _is_open_candidate(latest)


def _validate_task_execution_for_change_set(
    db: Session,
    *,
    task: Task,
    task_execution_id: int,
) -> TaskExecution:
    task_execution = (
        db.query(TaskExecution).filter(TaskExecution.id == task_execution_id).first()
    )
    if not task_execution:
        raise HTTPException(status_code=404, detail="Task execution not found")
    if task_execution.task_id != task.id:
        raise HTTPException(
            status_code=409,
            detail="Task execution belongs to a different task",
        )
    return task_execution


CHANGE_SET_EXECUTION_NOT_COMPLETED = "change_set_execution_not_completed"
CANDIDATE_SUPERSEDED = "CANDIDATE_SUPERSEDED"
CANDIDATE_WITHDRAWN = "CANDIDATE_WITHDRAWN"
DELETION_AUTHORITY_REQUIRED = "DELETION_AUTHORITY_REQUIRED"
DELETION_CONFIRMATION_REQUIRED = "DELETION_CONFIRMATION_REQUIRED"
DELETION_SCOPE_MISMATCH = "DELETION_SCOPE_MISMATCH"


def _current_controlled_worker_identity_binding() -> dict[str, object]:
    """Return fresh pinned Worker evidence and require its exact node to pong."""

    return current_controlled_worker_identity_binding(
        source_root=settings.WORKER_SOURCE_ROOT,
        runtime_root=settings.RUNTIME_ROOT,
        pin_path=settings.WORKER_CANDIDATE_PIN_PATH,
        pin_protected_root=(
            settings.WORKER_CANDIDATE_PIN_PROTECTED_ROOT or settings.RUNTIME_ROOT
        ),
        expected_node_identity=settings.CONTROLLED_WORKER_NODE_IDENTITY,
    )


def _attach_controlled_worker_identity(
    context: dict[str, object] | None,
) -> dict[str, object] | None:
    """Bind only the isolated runtime's dispatch to its verified Worker boot."""

    if not settings.CONTROLLED_WORKER_IDENTITY_REQUIRED:
        return context
    try:
        binding = _current_controlled_worker_identity_binding()
    except ControlledWorkerIdentityError as exc:
        raise HTTPException(
            status_code=503,
            detail="controlled Worker identity verification failed",
        ) from exc
    result = dict(context or {})
    result[CONTROLLED_WORKER_IDENTITY_CONTEXT_KEY] = binding
    return result


def _require_completed_change_set_execution(task_execution: TaskExecution) -> None:
    """Release a Change Set only from the TaskExecution that completed it.

    Review acceptance releases a completed run's held Candidate.  A failed,
    pending or cancelled execution owns no releasable Candidate: its recovery
    is restore and retry, and a later publication gate may have rejected it
    (PSC).  Shared by both accept routes; reject is unaffected.
    """

    status = getattr(task_execution.status, "value", task_execution.status)
    if status != TaskStatus.DONE.value:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{CHANGE_SET_EXECUTION_NOT_COMPLETED}: TaskExecution "
                f"{task_execution.id} is {status}; only a completed execution's "
                "change set can be accepted"
            ),
        )


def _require_pending_change_set_review(change_set: dict) -> None:
    """Release only a captured Candidate whose review is complete.

    Shared by both accept routes, like the completed-execution check above.
    A rejected, promoted or otherwise disposed Change Set has no publication
    authority on either route, and an evaluator assessment still in flight
    must finish before acceptance.
    """

    disposition = change_set.get("disposition")
    if disposition and disposition != "captured":
        raise HTTPException(
            status_code=409,
            detail=f"Change set has already been {disposition}",
        )
    pending = evaluator_refusal(change_set.get("review_decision"))
    if pending:
        raise HTTPException(status_code=409, detail=pending)


def _change_set_already_promoted(change_set: dict) -> bool:
    """A completed publication; repeating it on /accept is an idempotent no-op."""

    return (
        change_set.get("disposition") == "promoted"
        and (change_set.get("disposition_metadata") or {}).get("files_copied")
        is not None
    )


def _deletion_consent(
    *,
    project: Project,
    task: Task,
    change_set: dict,
    current_user,
    confirmation: Optional[DeletionConfirmation],
) -> Optional[dict]:
    """The operator's consent to this Candidate's exact deletions, or a refusal.

    The scope comes from the persisted Candidate, not the request. Authority
    is the existing administrator-or-project-owner rule; the confirmation only
    states what the operator inspected. The publication owner recomputes the
    candidate identity under the lock and refuses any mismatch.
    """

    scope = sorted({str(path) for path in (change_set.get("deleted_files") or [])})
    if not scope:
        return None
    basis = destructive_publication_authority_basis(current_user, project)
    if basis is None:
        raise HTTPException(
            status_code=403,
            detail=(
                f"{DELETION_AUTHORITY_REQUIRED}: accepting this candidate deletes "
                f"{len(scope)} published file(s); only the project owner or an "
                "administrator may authorize that"
            ),
        )
    if confirmation is None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{DELETION_CONFIRMATION_REQUIRED}: this candidate deletes "
                f"{len(scope)} published file(s); inspect the complete deletion "
                "list and confirm it to accept"
            ),
        )
    if sorted(confirmation.deleted_files) != scope:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{DELETION_SCOPE_MISMATCH}: the confirmed deletions are not this "
                "candidate's deletions; inspect it again"
            ),
        )
    return {
        "schema": "openclaw.publication.deletion_consent.v1",
        "actor_user_id": getattr(current_user, "id", None),
        "actor": _operator_identifier(current_user),
        "authority_basis": basis,
        "project_id": project.id,
        "task_id": task.id,
        "task_execution_id": int(change_set["task_execution_id"]),
        "change_set_id": change_set.get("change_set_id"),
        "candidate_delta_identity": confirmation.candidate_delta_identity,
        "deleted_files": scope,
        "review_reason": (change_set.get("review_decision") or {}).get("reason"),
        "confirmed_at": datetime.now(timezone.utc).isoformat(),
    }


def _authorize_change_set_acceptance(
    db: Session,
    *,
    task: Task,
    project: Project,
    task_execution_id: int,
    current_user,
    confirmation: Optional[DeletionConfirmation],
) -> tuple[dict, Optional[dict]]:
    """One operator acceptance decision, shared by both accept routes.

    Returns the Change Set and, when it deletes files, the operator's
    candidate-bound deletion consent. An already promoted Change Set is
    returned without consent; each route keeps its own repeat behavior.
    """

    if task.status != TaskStatus.DONE:
        raise HTTPException(
            status_code=409, detail="Only completed tasks can be accepted"
        )
    active_task = _active_project_task_conflict(db, task)
    if active_task:
        raise HTTPException(
            status_code=409,
            detail=(
                "Cannot accept this workspace while another task in the same project "
                f"is running: #{active_task.plan_position or active_task.id} "
                f"{active_task.title}. Wait for the active task to finish, then accept."
            ),
        )
    _require_completed_change_set_execution(
        _validate_task_execution_for_change_set(
            db, task=task, task_execution_id=task_execution_id
        )
    )
    task_service = TaskService(db)
    change_set = task_service.get_task_execution_change_set(
        task_execution_id=task_execution_id
    )
    if not change_set:
        raise HTTPException(
            status_code=404,
            detail="No change set recorded for task_execution_id",
        )
    if change_set.get("task_id") not in {None, task.id}:
        raise HTTPException(
            status_code=409,
            detail="Change set belongs to a different task",
        )
    if change_set.get("task_execution_id") not in {None, task_execution_id}:
        raise HTTPException(
            status_code=409,
            detail="Change set task_execution_id does not match request",
        )
    latest_change_set = task_service.get_latest_task_change_set_for_task(task.id)
    if (
        _change_set_has_changes(latest_change_set)
        and latest_change_set.get("task_execution_id") != task_execution_id
    ):
        raise HTTPException(
            status_code=409,
            detail="task_execution_id does not match the latest pending change set",
        )
    if _change_set_already_promoted(change_set):
        return change_set, None
    # Any later execution of this Task, even an empty or failed one,
    # supersedes the Candidate; it does not restore an older one.
    newer_execution = (
        db.query(TaskExecution.id)
        .filter(
            TaskExecution.task_id == task.id,
            TaskExecution.id > task_execution_id,
        )
        .order_by(TaskExecution.id.desc())
        .first()
    )
    if newer_execution is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{CANDIDATE_SUPERSEDED}: TaskExecution {newer_execution[0]} "
                f"supersedes TaskExecution {task_execution_id}"
            ),
        )
    _require_pending_change_set_review(change_set)
    if task.workspace_status == "changes_requested":
        raise HTTPException(
            status_code=409,
            detail=(
                f"{CANDIDATE_WITHDRAWN}: changes were requested for this candidate; "
                "it can no longer be accepted"
            ),
        )
    return change_set, _deletion_consent(
        project=project,
        task=task,
        change_set=change_set,
        current_user=current_user,
        confirmation=confirmation,
    )


def _acceptance_audit(baseline_result: dict, deletion_consent: Optional[dict]) -> dict:
    """Outcome facts recorded with the operator's accept disposition."""

    audit = {
        "files_copied": baseline_result.get("files_copied"),
        "files_deleted": baseline_result.get("files_deleted"),
        "baseline_path": baseline_result.get("baseline_path"),
    }
    if deletion_consent is not None:
        audit["deletion_consent"] = deletion_consent
    return audit


def _publish_accepted_change_set(
    db: Session,
    task_service: TaskService,
    *,
    project: Project,
    task: Task,
    change_set: dict,
    task_execution_id: int,
    deletion_consent: Optional[dict],
    operator: Optional[str],
) -> dict:
    """Publish an accepted Change Set through the shared mutation owner.

    Called only inside ``_run_locked_review_decision``: the decision and the
    publication share one hold of the project mutation lock.
    """

    # What the operator decided on: the content the held review names.
    reviewed = (change_set.get("review_decision") or {}).get("candidate_validation")
    try:
        return task_service.promote_change_set_into_baseline(
            project,
            task,
            change_set,
            lock_already_held=True,
            deletion_consent=deletion_consent,
            approval={
                "approved_by": operator,
                "task_execution_id": task_execution_id,
                "candidate_delta_identity": (reviewed or {}).get("candidate_identity"),
            },
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PathAuthorityError as exc:
        if exc.code == "publication_partially_applied":
            # The published project changed but the Candidate is not marked
            # promoted. Record the unresolved outcome durably for the operator.
            db.add(
                LogEntry(
                    task_id=task.id,
                    level="ERROR",
                    message=(
                        f"[PUBLICATION_UNRESOLVED] task={task.id} "
                        f"task_execution_id={task_execution_id}"
                    ),
                    log_metadata=json.dumps(
                        {
                            "outcome": exc.message,
                            "deletion_consent": deletion_consent,
                        }
                    ),
                )
            )
            db.commit()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _run_locked_review_decision(
    db: Session,
    *,
    task: Task,
    project: Project,
    operation: str,
    task_execution_id: Optional[int],
    fn,
):
    """Decide and act on a Candidate inside one project mutation lock hold.

    P50-CORE-20: Accept, Reject and Request Changes change publication
    eligibility, and canonical-root execution and publication already hold
    this lock. Every decision therefore reads fresh state after acquiring it,
    so a decision made before another one landed is never acted on. A project
    with an unresolved publication attempt refuses every decision.
    """

    task_service = TaskService(db)
    project_root = task_service.get_project_root(project).resolve()

    def _locked():
        db.expire_all()
        return fn()

    def _attempt():
        return task_service.canonical_mutations.run_locked(
            project,
            project_root=project_root,
            operation=operation,
            owner=f"task:{task.id}:execution:{task_execution_id}",
            fn=_locked,
        )

    try:
        try:
            return _attempt()
        except ProjectPublicationUnresolvedError:
            raise
        except ProjectMutationLockError as exc:
            if not _clear_terminal_task_mutation_lock(
                db,
                task=task,
                lock_path=exc.lock_path,
                task_execution_id=task_execution_id,
            ):
                raise
            return _attempt()
    except ProjectMutationLockError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _active_project_task_conflict(db: Session, task: Task) -> Task | None:
    """Return a different running task in the same project, if one exists."""
    return (
        db.query(Task)
        .filter(
            Task.project_id == task.project_id,
            Task.id != task.id,
            Task.status == TaskStatus.RUNNING,
        )
        .order_by(
            Task.plan_position.asc().nullslast(),
            Task.started_at.desc().nullslast(),
            Task.id.desc(),
        )
        .first()
    )


def _clear_terminal_task_mutation_lock(
    db: Session,
    *,
    task: Task,
    lock_path: Path,
    task_execution_id: int | None,
) -> bool:
    """Clear a stale mutation lock left by this task's terminal execution."""

    try:
        metadata = json.loads(lock_path.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError):
        return False

    # P50-CORE-20-R1: a Worker commits its TaskExecution terminal and still
    # holds the lock for its remaining finalization (witness, archive,
    # checkpoint). A live recorded owner is never displaced, whatever the
    # TaskExecution status says; a dead one is already reclaimed by the lock.
    if "pid" in metadata and _lock_owner_pid_is_alive(metadata.get("pid")):
        return False
    owner = str(metadata.get("owner") or "")
    owner_parts = owner.split(":")
    if (
        len(owner_parts) != 6
        or owner_parts[0] != "session"
        or owner_parts[2] != "task"
        or owner_parts[4] != "execution"
    ):
        return False
    try:
        owner_task_id = int(owner_parts[3])
        owner_execution_id = int(owner_parts[5])
    except (TypeError, ValueError):
        return False
    if owner_task_id != task.id:
        return False
    if task_execution_id is not None and owner_execution_id != task_execution_id:
        return False

    task_execution = (
        db.query(TaskExecution).filter(TaskExecution.id == owner_execution_id).first()
    )
    if not task_execution or task_execution.task_id != task.id:
        return False
    if task_execution.status not in {
        TaskStatus.DONE,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }:
        return False

    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        return False
    logger.warning(
        "Cleared stale project mutation lock for task %s execution %s at %s",
        task.id,
        owner_execution_id,
        lock_path,
    )
    return True


def _archive_repair_workspace_before_issuance(db: Session, task: Task) -> dict | None:
    """Archive the reviewed workspace for a new-Session request-changes retry.

    Runs before any retry row exists, in its own short transaction, so the
    filesystem move never happens while a SQLite write transaction is open and
    a failure leaves no publishable TaskExecution. Only workspace bookkeeping
    (``task_subfolder``) changes; review state and the Operator note remain the
    authority inputs captured later by the invocation.
    """

    from app.services.tasks.service import TaskService
    from app.services.workspace.project_mutation_lock import ProjectMutationLockError

    project = db.query(Project).filter(Project.id == task.project_id).first()
    if project is None:
        return None
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("repair workspace archive requires a clean Session")
    try:
        result = TaskService(db).archive_task_workspace_for_repair_rerun(project, task)
    except (ProjectMutationLockError, OSError) as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=(
                "Request-changes workspace archive did not complete; "
                "no retry execution was created"
            ),
        ) from exc
    if result.get("archived") or result.get("reason") == "workspace_missing":
        db.add(
            LogEntry(
                task_id=task.id,
                level="INFO",
                message=f"Repair workspace archived before retry: {task.title}",
                log_metadata=json.dumps({"repair_archive_result": result}),
            )
        )
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return result


def _begin_request_changes_issuance(
    db: Session, task: Task, task_execution_id: Optional[int] = None
) -> None:
    """Open the SQLite write transaction that linearizes request-changes issuance.

    ``BEGIN IMMEDIATE`` is taken before the authoritative review-state read, so
    the Task reload, ChangeSet selection, invocation and witness all happen
    under one writer lock and commit together. It runs after any pre-issuance
    archive has committed; no filesystem work happens while the lock is held.
    """

    if db.new or db.dirty or db.deleted:
        raise RuntimeError("request-changes issuance requires a clean Session")
    if db.in_transaction():
        db.rollback()
    try:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    except OperationalError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=(
                "Request-changes issuance could not acquire the database write "
                "lock; no retry execution was created"
            ),
        ) from exc
    db.refresh(task)
    if (
        not _can_be_sent_back(db, task, task_execution_id)
        or getattr(task, "workspace_status", None) != "changes_requested"
        or not isinstance(task.promotion_note, str)
        or not task.promotion_note.strip()
        or not isinstance(task.description, str)
        or not task.description.strip()
    ):
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Request-changes review state is incomplete or stale",
        )


def _queue_task_retry(
    db: Session,
    task: Task,
    retry_request: Optional[TaskRetryRequest] = None,
    timeout_seconds: int = DEFAULT_TASK_RETRY_TIMEOUT_SECONDS,
    prompt_override: Optional[str] = None,
) -> dict:
    from app.models import Session as SessionModel
    from app.api.v1.endpoints.sessions import _ensure_unique_session_name
    from app.tasks.worker import execute_orchestration_task
    from app.services.tasks.service import TaskService

    retry_request = retry_request or TaskRetryRequest()
    active_request_changes = (
        getattr(task, "workspace_status", None) == "changes_requested"
    )
    if active_request_changes:
        if db.get_bind().dialect.name != "sqlite":
            raise HTTPException(
                status_code=409,
                detail=(
                    "UNSUPPORTED_DATABASE: managed request-changes issuance "
                    "requires SQLite"
                ),
            )
        if retry_request.retry_intent != "request_changes":
            raise HTTPException(
                status_code=409,
                detail=(
                    "An active request-changes review requires explicit "
                    "retry_intent=request_changes"
                ),
            )
        if (
            not _can_be_sent_back(db, task, retry_request.source_task_execution_id)
            or not isinstance(task.promotion_note, str)
            or not task.promotion_note.strip()
            or not isinstance(task.description, str)
            or not task.description.strip()
        ):
            raise HTTPException(
                status_code=409,
                detail="Request-changes review state is incomplete or stale",
            )
        # Early refusal so a certain no-source refusal never archives the
        # repair workspace; the authoritative check repeats under the lock.
        if (
            _change_set_to_continue(db, task, retry_request.source_task_execution_id)
            is None
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Request-changes issuance requires a prior ChangeSet; "
                    "no retry execution was created"
                ),
            )
    elif retry_request.retry_intent == "request_changes":
        raise HTTPException(
            status_code=409,
            detail="No active request-changes review exists for this Task",
        )

    retry_intent = retry_request.retry_intent or "ordinary"
    explicit_new_session = (
        retry_request.create_new_session
        or str(retry_request.execution_scope or "").lower() == "new_session"
    )
    prompt = (
        (task.description or "").strip()
        if retry_intent == "request_changes"
        else (prompt_override or task.description or task.title or "").strip()
    )
    if not prompt:
        raise HTTPException(
            status_code=400, detail="Task is missing a description or title to execute"
        )

    provider_free_plan_marker = None
    if os.environ.get("ORCHESTRATOR_PROVIDER_FREE_MODE", "").strip() == "1":
        provider_free_plan_marker = provider_free_stored_plan_admission(task.steps)
        if provider_free_plan_marker is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "provider-free canonical execution requires a server-bound "
                    "stored Plan containing only relative write_file operations"
                ),
            )

    repair_archive_result = None
    if explicit_new_session and active_request_changes:
        # Prepare before issuance: no TaskExecution exists until the archive is
        # durable, so neither this request nor the Beat reconciler can publish
        # an attempt whose repair workspace is still being archived.
        repair_archive_result = _archive_repair_workspace_before_issuance(db, task)
    if active_request_changes:
        # Every read from here to the commit below is under the write lock.
        _begin_request_changes_issuance(
            db, task, retry_request.source_task_execution_id
        )
        prompt = task.description.strip()

    planner_context = (
        {"planner_contract": retry_request.planner_contract}
        if retry_request.planner_contract is not None
        else None
    )
    planner_context = _attach_controlled_worker_identity(planner_context)
    if provider_free_plan_marker is not None:
        planner_context = dict(planner_context or {})
        planner_context[PROVIDER_FREE_STORED_PLAN_CONTEXT_KEY] = (
            provider_free_plan_marker
        )

    if explicit_new_session:
        selected_session = SessionModel(
            name=_ensure_unique_session_name(
                db,
                task.project_id,
                humanize_display_name(f"{task.title} session"),
            ),
            description=prompt[:500],
            project_id=task.project_id,
            status="pending",
            default_execution_profile=getattr(
                task, "execution_profile", "full_lifecycle"
            ),
            is_active=False,
            instance_id=f"orchestrator-task-{task.id}-{int(time.time())}",
        )
        record_model_lane(db, selected_session)
        db.add(selected_session)
    elif retry_request.session_id is not None:
        selected_session = (
            db.query(SessionModel)
            .filter(
                SessionModel.id == retry_request.session_id,
                SessionModel.project_id == task.project_id,
                SessionModel.deleted_at.is_(None),
            )
            .first()
        )
        if not selected_session:
            raise HTTPException(
                status_code=404,
                detail="Requested retry session was not found for this task project",
            )
    else:
        selected_session = (
            db.query(SessionModel)
            .join(SessionTask, SessionTask.session_id == SessionModel.id)
            .filter(
                SessionTask.task_id == task.id,
                SessionModel.project_id == task.project_id,
                SessionModel.deleted_at.is_(None),
                SessionModel.is_active.is_(True),
            )
            .order_by(
                SessionTask.started_at.desc().nullslast(),
                SessionTask.completed_at.desc().nullslast(),
                SessionTask.id.desc(),
            )
            .first()
        )

        if not selected_session:
            selected_session = (
                db.query(SessionModel)
                .filter(
                    SessionModel.project_id == task.project_id,
                    SessionModel.deleted_at.is_(None),
                    or_(
                        SessionModel.instance_id.is_(None),
                        ~SessionModel.instance_id.like("orchestrator-task-%"),
                    ),
                )
                .order_by(
                    SessionModel.started_at.desc().nullslast(),
                    SessionModel.created_at.desc().nullslast(),
                    SessionModel.id.desc(),
                )
                .first()
            )

        if not selected_session:
            selected_session = SessionModel(
                name=_ensure_unique_session_name(
                    db,
                    task.project_id,
                    "Project workflow",
                ),
                description="Default project workflow session",
                project_id=task.project_id,
                status="pending",
                default_execution_profile=getattr(
                    task, "execution_profile", "full_lifecycle"
                ),
                is_active=False,
                instance_id=str(uuid.uuid4()),
            )
            record_model_lane(db, selected_session)
            db.add(selected_session)

    if not selected_session.instance_id:
        selected_session.instance_id = str(uuid.uuid4())

    db.flush()
    _require_supported_workflow(db, task_workflow(db, task), task.execution_profile)

    blocking_tasks = TaskService(db).get_queue_blocking_tasks(
        task,
        session=selected_session,
        # A public retry is already an explicit target. Reuse the existing
        # isolated admission semantics for unplanned legacy queue history;
        # plan-scoped predecessors remain blocking in the service predicate.
        isolated_retry=True,
    )
    if blocking_tasks:
        blocking_summary = ", ".join(
            f"#{item.plan_position} {item.title} ({item.status.value})"
            for item in blocking_tasks[:3]
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "Earlier ordered tasks must finish before retrying this one. "
                f"Blocked by: {blocking_summary}"
            ),
        )

    project = db.query(Project).filter(Project.id == task.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    session_task = (
        db.query(SessionTask)
        .filter(
            SessionTask.session_id == selected_session.id,
            SessionTask.task_id == task.id,
        )
        .order_by(SessionTask.id.desc())
        .first()
    )
    if not session_task:
        session_task = SessionTask(
            session_id=selected_session.id,
            task_id=task.id,
            status=TaskStatus.PENDING,
            started_at=None,
        )
        db.add(session_task)
    else:
        mark_execution_pending(
            task=None,
            session_task_link=session_task,
            reset_started_at=True,
        )

    should_clear_saved_plan = task.status in (
        TaskStatus.DONE,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    )
    latest_change_set = None
    if retry_intent == "request_changes":
        latest_change_set = _change_set_to_continue(
            db, task, retry_request.source_task_execution_id
        )
        if latest_change_set is None:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail=(
                    "Request-changes issuance requires a prior ChangeSet; "
                    "no retry execution was created"
                ),
            )
    try:
        acceptance_authority = TaskService.build_request_changes_acceptance_authority(
            task=task,
            acceptance_mode=retry_intent,
            change_set=latest_change_set,
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Task acceptance authority cannot be persisted: {exc}",
        ) from exc
    # A request-changes retry is still bound to the server-created stored Plan.
    # Clearing it here leaves the dispatch marker bound to bytes that no longer
    # exist by the time the Worker validates the retry. Ordinary terminal
    # retries keep the historical reset behavior.
    clear_saved_plan = should_clear_saved_plan and not (
        retry_intent == "request_changes" and provider_free_plan_marker is not None
    )
    _prepare_task_for_fresh_execution(task, clear_saved_plan=clear_saved_plan)
    mark_session_running(
        selected_session,
        started_at=selected_session.started_at or datetime.now(timezone.utc),
    )

    try:
        with project_execution_serialization_admission(
            db,
            session_id=selected_session.id,
            task_id=task.id,
        ):
            task_execution = create_task_execution(
                db,
                session_id=selected_session.id,
                task_id=task.id,
            )
            dispatch_managed = configure_task_execution_dispatch(
                db,
                task_execution=task_execution,
                session=selected_session,
                task=task,
                dispatch_kind="ROOT",
                prompt=prompt,
                timeout_seconds=timeout_seconds,
                context=planner_context,
                acceptance_authority=acceptance_authority,
            )
            if not dispatch_managed:
                raise HTTPException(
                    status_code=409,
                    detail="Task invocation and acceptance authority cannot be persisted for safe dispatch",
                )
            if retry_intent == "request_changes":
                # Policy P1: pin the issuance-selected ChangeSet in the same
                # transaction as the invocation; nothing publishes before commit.
                try:
                    TaskService(db).record_request_changes_issuance_witness(
                        task=task,
                        task_execution=task_execution,
                        change_set=latest_change_set,
                        acceptance_authority=acceptance_authority,
                    )
                except (ValueError, IntegrityError) as exc:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Request-changes issuance witness cannot be persisted; "
                            "no retry execution was created"
                        ),
                    ) from exc
            db.commit()
    except ProjectExecutionSerializationConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HTTPException:
        db.rollback()
        raise
    task_workspace = ensure_task_workspace(db, selected_session, task.id)
    event_project_dir = _resolve_retry_event_project_dir(
        project=project,
        task=task,
        task_workspace=task_workspace,
        db=db,
    )
    if project is not None:
        event_project_dir = project_control_state_location(
            event_project_dir, project.id, db=db
        )

    queued_event = append_orchestration_event(
        project_dir=event_project_dir,
        project_id=project.id if project else None,
        session_id=selected_session.id,
        task_id=task.id,
        event_type=EventType.TASK_QUEUED,
        event_id=(
            task_execution.dispatch_invocation.get("queued_event_id")
            if dispatch_managed
            else None
        ),
        details={
            "session_instance_id": selected_session.instance_id,
            "celery_task_id": task_execution.dispatch_celery_task_id,
            "task_execution_id": task_execution.id,
            "project_dir": task_workspace["workspace_path"],
            "backend": get_effective_agent_backend(settings.AGENT_BACKEND, db=db),
            "model_family": get_effective_agent_model_family(
                settings.AGENT_MODEL, db=db
            ),
            "planner_contract": retry_request.planner_contract,
        },
    )

    db.add(
        LogEntry(
            session_id=selected_session.id,
            session_instance_id=selected_session.instance_id,
            task_id=task.id,
            task_execution_id=task_execution.id,
            level="INFO",
            message=f"Task queued: {task.title}",
            log_metadata=json.dumps(
                {
                    "celery_task_id": task_execution.dispatch_celery_task_id,
                    "task_execution_id": task_execution.id,
                    "retry": True,
                    "execution_scope": (
                        "isolated_session"
                        if explicit_new_session
                        else "workflow_session"
                    ),
                    "isolated_session": explicit_new_session,
                    "legacy_isolated_session": explicit_new_session,
                    "cleared_saved_plan": clear_saved_plan,
                    "repair_archive_result": repair_archive_result,
                    "request_changes_repair_context": bool(latest_change_set)
                    or bool(getattr(task, "promotion_note", None)),
                    "planner_contract": retry_request.planner_contract,
                }
            ),
        )
    )
    db.add(
        LogEntry(
            session_id=selected_session.id,
            session_instance_id=selected_session.instance_id,
            task_id=task.id,
            task_execution_id=task_execution.id,
            level="INFO",
            message=f"Session started: {selected_session.name}",
        )
    )
    db.commit()
    # An operator rerun is a new logical run, never an inherited retry.
    _require_root_binding_before_publish(
        db,
        session=selected_session,
        task=task,
        session_task=session_task,
        task_execution=task_execution,
    )

    try:
        if dispatch_managed:
            dispatch_result = publish_task_execution_dispatch(
                db,
                task_execution.id,
                publisher=publisher_from_task(execute_orchestration_task),
            )
            if dispatch_result.get("state") == "refused":
                raise WorkflowLifecycleError(
                    dispatch_result.get("reason") or "dispatch_refused"
                )
            celery_task_id = task_execution.dispatch_celery_task_id
        else:
            result = execute_orchestration_task.delay(
                session_id=selected_session.id,
                task_id=task.id,
                prompt=prompt,
                timeout_seconds=timeout_seconds,
                expected_session_instance_id=selected_session.instance_id,
                task_execution_id=task_execution.id,
                queued_event_id=(queued_event or {}).get("event_id"),
                context=planner_context,
            )
            celery_task_id = result.id
    except Exception as exc:
        mark_session_stopped(selected_session, stopped_at=datetime.now(timezone.utc))
        mark_execution_failed(
            task=task,
            session_task_link=session_task,
            task_execution=task_execution,
            error_message="Failed to dispatch task to worker",
            completed_at=datetime.now(timezone.utc),
        )
        db.add(
            LogEntry(
                session_id=selected_session.id,
                session_instance_id=selected_session.instance_id,
                task_id=task.id,
                task_execution_id=task_execution.id,
                level="ERROR",
                message=f"Failed to dispatch task to worker: {task.title}",
                log_metadata=json.dumps(
                    {
                        "task_execution_id": task_execution.id,
                        "dispatch_failed": True,
                    }
                ),
            )
        )
        db.commit()
        if isinstance(exc, WorkflowLifecycleError):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"The run was refused: {exc.reason}. If an earlier run of this "
                    "Task was interrupted, stop its Session and try again."
                ),
            ) from exc
        raise

    db.add(
        LogEntry(
            session_id=selected_session.id,
            session_instance_id=selected_session.instance_id,
            task_id=task.id,
            task_execution_id=task_execution.id,
            level="INFO",
            message=f"Celery task dispatched: {task.title}",
            log_metadata=json.dumps(
                {
                    "celery_task_id": celery_task_id,
                    "task_execution_id": task_execution.id,
                    "dispatch_after_commit": True,
                }
            ),
        )
    )
    db.commit()
    return {
        "status": "started",
        "task_id": task.id,
        "session_id": selected_session.id,
        "task_execution_id": task_execution.id,
        "celery_task_id": celery_task_id,
        "execution_scope": (
            "isolated_session" if explicit_new_session else "workflow_session"
        ),
        "isolated_session": explicit_new_session,
        "repair_archive_result": repair_archive_result,
        "message": f"Task '{task.title}' restarted successfully",
    }


_TASK_ORDER_COLUMNS = {
    "created_at": Task.created_at,
    "updated_at": Task.updated_at,
    "status": Task.status,
    "title": Task.title,
    "plan_position": Task.plan_position,
}


def _apply_task_filters(
    query,
    *,
    status: Optional[str],
    workspace_status: Optional[str],
    needs_review: Optional[bool],
    project_id: Optional[int],
    search: Optional[str],
    db: Session,
    current_user,
):
    if project_id is not None:
        query = query.filter(Task.project_id == project_id)
    if status:
        try:
            task_status = TaskStatus[status.upper()]
            query = query.filter(Task.status == task_status)
        except KeyError:
            raise HTTPException(status_code=400, detail=f"Invalid status: {status}")
    if workspace_status:
        query = query.filter(Task.workspace_status == workspace_status)
    if needs_review is True:
        query = query.filter(Task.workspace_status == "ready")
    if search:
        query = query.filter(Task.title.ilike(f"%{search}%"))
    return query


def _apply_task_ordering(query, *, order_by: str, order_dir: str):
    col = _TASK_ORDER_COLUMNS.get(order_by, Task.created_at)
    if order_dir.lower() == "asc":
        return query.order_by(col.asc().nullslast())
    return query.order_by(col.desc().nullslast())


@router.get("/tasks")
def get_all_tasks(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
    # Legacy — TODO(Phase15E-4): remove legacy skip/limit mode
    skip: int = 0,
    limit: int = 100,
    # Paginated mode
    page: Optional[int] = None,
    per_page: int = 25,
    # Filters
    status: Optional[str] = None,
    workspace_status: Optional[str] = None,
    needs_review: Optional[bool] = None,
    project_id: Optional[int] = None,
    search: Optional[str] = None,
    # Ordering
    order_by: str = "created_at",
    order_dir: str = "desc",
):
    """Get all tasks across all projects.

    GET is now read-only — workspace status sync has been moved out of this path.

    Legacy mode (no page): returns List[TaskResponse] with skip/limit.
    Paginated mode (page param): returns Page[TaskResponse].
    """
    if page is not None and page < 1:
        raise HTTPException(status_code=422, detail="page must be >= 1")
    if per_page < 1 or per_page > 200:
        raise HTTPException(
            status_code=422, detail="per_page must be between 1 and 200"
        )

    query = (
        db.query(Task)
        .join(Project, Project.id == Task.project_id)
        .filter(
            Project.deleted_at.is_(None),
            Project.retired_at.is_(None),
            project_access_filter(db, current_user),
        )
    )
    query = _apply_task_filters(
        query,
        status=status,
        workspace_status=workspace_status,
        needs_review=needs_review,
        project_id=project_id,
        search=search,
        db=db,
        current_user=current_user,
    )

    if page is None:
        # Legacy mode — preserve exact prior behaviour (skip/limit, no sync side-effect)
        tasks = query.order_by(Task.created_at.desc()).offset(skip).limit(limit).all()
        return tasks

    # Paginated mode
    query = _apply_task_ordering(query, order_by=order_by, order_dir=order_dir)
    page_data = paginate(query, page, per_page)
    from app.schemas import TaskResponse as _TaskResponse

    page_data["items"] = [_TaskResponse.model_validate(t) for t in page_data["items"]]
    return page_data


@router.post("/tasks", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
def create_task(
    task: TaskCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Create a new task"""
    # Verify project exists and belongs to the current user.
    project = (
        db.query(Project)
        .filter(
            Project.id == task.project_id,
            Project.deleted_at.is_(None),
            project_access_filter(db, current_user),
        )
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    assert_project_launch_eligible(project)

    if task.template_id is not None:
        from app.services.orchestration.workflow_templates import known_template_ids

        if task.template_id not in known_template_ids():
            raise HTTPException(
                status_code=422,
                detail=f"Unknown workflow template: {task.template_id!r}",
            )

    _require_supported_workflow(db, task.coding_workflow, task.execution_profile)
    task_data = task.model_dump()
    task_data["intent_mode"] = normalize_task_intent(task_data.get("intent_mode"))
    task_data["title"] = humanize_display_name(task_data.get("title", ""))
    task_service = TaskService(db)
    try:
        acquire_sqlite_write_reservation(db)
        before = snapshot_task_positions(
            db.query(Task).filter(Task.project_id == project.id).all()
        )
        if task_data.get("plan_position") is None:
            task_data["plan_position"] = task_service.next_plan_position(project.id)
        db_task = Task(**task_data, status=TaskStatus.PENDING)
        db.add(db_task)
        db.flush()
        after = snapshot_task_positions(
            db.query(Task).filter(Task.project_id == project.id).all()
        )
        check_no_new_position_conflicts(before, after)
        db.commit()
        db.refresh(db_task)
        return db_task
    except RetryableTaskPositionLockError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail={"code": "TASK_POSITION_WRITE_BUSY", "retryable": True},
        ) from exc
    except TaskPositionConflictError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={"code": "TASK_POSITION_CONFLICT"},
        ) from exc
    except TaskPositionIntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail={"code": "TASK_POSITION_WRITE_UNAVAILABLE"},
        ) from exc
    except Exception:
        db.rollback()
        raise


def _enrich_tasks_with_session_ids(db: Session, tasks: list) -> list:
    """Attach the latest session_id to each task (used in project task list views)."""
    task_ids = [task.id for task in tasks]
    latest_session_links: dict[int, int] = {}
    if task_ids:
        session_links = (
            db.query(SessionTask)
            .filter(SessionTask.task_id.in_(task_ids))
            .order_by(
                SessionTask.task_id.asc(),
                SessionTask.started_at.desc().nullslast(),
                SessionTask.completed_at.desc().nullslast(),
                SessionTask.id.desc(),
            )
            .all()
        )
        for link in session_links:
            latest_session_links.setdefault(link.task_id, link.session_id)
    return [
        {**task.__dict__, "session_id": latest_session_links.get(task.id)}
        for task in tasks
    ]


@router.get("/projects/{project_id}/tasks")
def get_project_tasks(
    project_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
    # Legacy — TODO(Phase15E-4): remove legacy skip/limit mode
    skip: int = 0,
    limit: int = 100,
    # Paginated mode
    page: Optional[int] = None,
    per_page: int = 25,
    # Filters
    status: Optional[str] = None,
    workspace_status: Optional[str] = None,
    needs_review: Optional[bool] = None,
    search: Optional[str] = None,
    # Ordering
    order_by: str = "plan_position",
    order_dir: str = "asc",
):
    """Get tasks for a project.

    Legacy mode (no page): returns List[TaskResponse] ordered by plan_position,
    with SQL-level skip/limit (previously was Python-level slicing).
    Paginated mode (page param): returns Page[TaskResponse].
    """
    if page is not None and page < 1:
        raise HTTPException(status_code=422, detail="page must be >= 1")
    if per_page < 1 or per_page > 200:
        raise HTTPException(
            status_code=422, detail="per_page must be between 1 and 200"
        )

    project = (
        db.query(Project)
        .filter(
            Project.id == project_id,
            Project.deleted_at.is_(None),
            project_access_filter(db, current_user),
        )
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    query = db.query(Task).filter(Task.project_id == project_id)
    query = _apply_task_filters(
        query,
        status=status,
        workspace_status=workspace_status,
        needs_review=needs_review,
        project_id=None,  # already scoped via URL param
        search=search,
        db=db,
        current_user=current_user,
    )

    if page is None:
        # Legacy mode — SQL-level pagination (was Python-level slicing before)
        tasks = (
            query.order_by(
                Task.plan_position.asc().nullslast(),
                Task.created_at.asc().nullslast(),
            )
            .offset(skip)
            .limit(limit)
            .all()
        )
        return _enrich_tasks_with_session_ids(db, tasks)

    # Paginated mode
    query = _apply_task_ordering(query, order_by=order_by, order_dir=order_dir)
    page_data = paginate(query, page, per_page)
    enriched = _enrich_tasks_with_session_ids(db, page_data["items"])
    from app.schemas import TaskResponse as _TaskResponse

    page_data["items"] = [_TaskResponse.model_validate(t) for t in enriched]
    return page_data


@router.post("/tasks/{task_id}/execute", status_code=status.HTTP_202_ACCEPTED)
def queue_task_with_canonical_execution(
    task_id: int,
    payload: DirectExecuteRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Queue the compatibility route through the Canonical Execution Loop."""
    task = require_task_runtime_eligibility(db, task_id, current_user)
    if task.status == TaskStatus.RUNNING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task already has an active canonical execution",
        )

    prompt = (payload.prompt or task.description or task.title or "").strip()
    if not prompt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A prompt or task description/title is required for canonical execution",
        )

    queued = _queue_task_retry(
        db,
        task,
        retry_request=TaskRetryRequest(session_id=payload.session_id),
        prompt_override=prompt,
    )
    return {
        "status": "queued",
        "task_id": queued["task_id"],
        "session_id": queued["session_id"],
        "task_execution_id": queued["task_execution_id"],
        "celery_task_id": queued["celery_task_id"],
        "status_url": f"/api/v1/tasks/{task_id}",
        "message": "Task queued for Canonical Execution Loop processing",
    }


@router.get("/tasks/{task_id}", response_model=TaskResponse)
def get_task(
    task_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Get a task by ID"""
    task_service = TaskService(db)
    task = require_task_read_access(db, task_id, current_user)

    # Prefer the most recent task/session relationship so Task Detail reflects
    # the latest execution context instead of an arbitrary historical row.
    session_task = (
        db.query(SessionTask)
        .filter(SessionTask.task_id == task_id)
        .order_by(
            SessionTask.started_at.desc().nullslast(),
            SessionTask.completed_at.desc().nullslast(),
            SessionTask.id.desc(),
        )
        .first()
    )
    session_id = session_task.session_id if session_task else None

    # Add session_id to task response
    task_dict = task.__dict__.copy()
    task_dict["session_id"] = session_id
    task_dict["coding_workflow"] = task_workflow(db, task)
    latest_execution = (
        db.query(TaskExecution)
        .filter(TaskExecution.task_id == task_id)
        .order_by(TaskExecution.id.desc())
        .first()
    )
    if latest_execution:
        from app.services.tasks.attempt_facts import attempt_facts
        from app.services.tasks.execution import task_execution_identity_payload

        task_dict["latest_execution_identity"] = task_execution_identity_payload(
            latest_execution
        )
        task_dict["latest_attempt"] = attempt_facts(
            db, latest_execution, task.error_message
        )

    # If no session found but task is running/done, try to get from recent logs
    if not session_id and task.status in [TaskStatus.RUNNING, TaskStatus.DONE]:
        from app.models import LogEntry

        recent_log = (
            db.query(LogEntry)
            .filter(LogEntry.task_id == task_id)
            .order_by(LogEntry.created_at.desc())
            .first()
        )
        if recent_log and recent_log.session_id:
            session_id = recent_log.session_id
            task_dict["session_id"] = session_id

    return task_dict


@router.get("/tasks/{task_id}/change-set")
def get_latest_task_change_set(
    task_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Return the latest deterministic workspace change set for a task."""
    task = require_task_read_access(db, task_id, current_user)

    task_service = TaskService(db)
    latest_change_set = task_service.get_latest_task_change_set_for_task(task_id)
    if not latest_change_set:
        change_set = {
            "schema": "openclaw.task_execution_change_set.v1",
            "project_id": task.project_id,
            "task_id": task_id,
            "task_execution_id": None,
            "snapshot_key": None,
            "snapshot_path": None,
            "snapshot_exists": False,
            "target_path": None,
            "status": "not_recorded",
            "captured_at": None,
            "added_files": [],
            "modified_files": [],
            "deleted_files": [],
            "added_count": 0,
            "modified_count": 0,
            "deleted_count": 0,
            "changed_count": 0,
            "warning_flags": [],
        }
        return {
            "task_id": task_id,
            "task_execution_id": None,
            "change_set": change_set,
            "review_decision": task_service.change_set_review_decision(
                change_set,
                workspace_review_policy=get_effective_workspace_review_policy(
                    settings.WORKSPACE_REVIEW_POLICY,
                    db=db,
                ),
            ),
            "recorded_at": None,
        }
    change_set = latest_change_set.get("change_set") or {}
    review_decision = latest_change_set.get("review_decision")
    if not review_decision:
        review_decision = task_service.change_set_review_decision(
            change_set,
            workspace_review_policy=get_effective_workspace_review_policy(
                settings.WORKSPACE_REVIEW_POLICY,
                db=db,
            ),
        )
    return {
        "task_id": task_id,
        "task_execution_id": latest_change_set.get("task_execution_id"),
        "change_set": change_set,
        "review_decision": review_decision,
        "acceptance_refusal": acceptance_refusal(review_decision),
        "recorded_at": latest_change_set.get("recorded_at"),
        "publication_unresolved": _project_publication_unresolved(
            db, task_service, task.project_id
        ),
        "earlier_candidate": _earlier_candidate_summary(db, task),
    }


def _project_publication_unresolved(
    db: Session, task_service: TaskService, project_id: int
) -> Optional[dict]:
    """The project's unresolved publication witness, for review diagnostics."""

    project = db.query(Project).filter(Project.id == project_id).first()
    if project is None:
        return None
    try:
        root = task_service.get_project_root(project)
    except Exception:
        return None
    return read_publication_attempt(root)


@router.get("/tasks/{task_id}/change-set/diff")
def get_task_change_set_diff(
    task_id: int,
    task_execution_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Read-only content diff of one recorded Candidate against its baseline.

    The diff is bound to the exact execution named, so what is reviewed is
    what the accept and reject routes act on. It reads files and writes
    nothing, and confers no review or publication authority.
    """
    task = require_task_read_access(db, task_id, current_user)
    project = (
        db.query(Project)
        .filter(
            Project.id == task.project_id,
            Project.deleted_at.is_(None),
            project_access_filter(db, current_user),
        )
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    _validate_task_execution_for_change_set(
        db, task=task, task_execution_id=task_execution_id
    )
    task_service = TaskService(db)
    change_set = task_service.get_task_execution_change_set(
        task_execution_id=task_execution_id
    )
    if not change_set:
        raise HTTPException(
            status_code=404,
            detail="No change set recorded for task_execution_id",
        )
    if change_set.get("task_id") not in {None, task_id}:
        raise HTTPException(
            status_code=409,
            detail="Change set belongs to a different task",
        )
    return task_service.change_set_review_diff(project, task, change_set)


@router.post("/tasks/{task_id}/change-set/reject")
def reject_latest_task_change_set(
    task_id: int,
    payload: Optional[TaskChangeSetRejectRequest] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Archive candidate files and restore the pre-run snapshot for a task execution."""
    task = require_task_runtime_eligibility(db, task_id, current_user)
    payload = payload or TaskChangeSetRejectRequest()
    return reject_task_candidate(
        db,
        task,
        task_execution_id=payload.task_execution_id,
        note=payload.note,
        operator=_operator_identifier(current_user),
    )


def reject_task_candidate(
    db: Session,
    task: Task,
    *,
    task_execution_id: Optional[int],
    note: Optional[str],
    operator: Optional[str],
) -> dict:
    """Reject the Candidate of a Task the caller was authorized for."""

    task_id = task.id
    project = task.project
    if task_execution_id is None:
        raise HTTPException(
            status_code=400,
            detail="task_execution_id is required to reject and restore a change set",
        )

    reason = (note or "operator_rejected_change_set").strip()

    def _decide_and_reject():
        _validate_task_execution_for_change_set(
            db,
            task=task,
            task_execution_id=task_execution_id,
        )
        task_service = TaskService(db)
        change_set = task_service.get_task_execution_change_set(
            task_execution_id=task_execution_id
        )
        if not change_set:
            raise HTTPException(
                status_code=404,
                detail="No change set recorded for task_execution_id",
            )
        if change_set.get("task_id") not in {None, task_id}:
            raise HTTPException(
                status_code=409,
                detail="Change set belongs to a different task",
            )
        latest_change_set = task_service.get_latest_task_change_set_for_task(task_id)
        if (
            _change_set_has_changes(latest_change_set)
            and latest_change_set.get("task_execution_id") != task_execution_id
        ):
            raise HTTPException(
                status_code=409,
                detail="task_execution_id does not match the latest pending change set",
            )
        snapshot_key = (
            str(change_set.get("snapshot_key"))
            if change_set.get("snapshot_key")
            else workspace_snapshot_key(task_id, task_execution_id)
        )
        try:
            return task_service.reject_task_execution_change_set(
                project,
                task,
                task_execution_id=task_execution_id,
                snapshot_key=snapshot_key,
                reason=reason or "operator_rejected_change_set",
                operator=operator,
                lock_already_held=True,
            )
        except ChangeSetRejectRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return _run_locked_review_decision(
        db,
        task=task,
        project=project,
        operation="reject_change_set",
        task_execution_id=task_execution_id,
        fn=_decide_and_reject,
    )


@router.post("/tasks/{task_id}/change-set/accept")
def accept_latest_task_change_set(
    task_id: int,
    payload: Optional[TaskChangeSetAcceptRequest] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Record operator acceptance for a captured task execution change set."""
    task = require_task_runtime_eligibility(db, task_id, current_user)
    project = db.query(Project).filter(Project.id == task.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    payload = payload or TaskChangeSetAcceptRequest()
    task_execution_id = payload.task_execution_id
    if task_execution_id is None:
        raise HTTPException(
            status_code=400,
            detail="task_execution_id is required to accept a change set",
        )

    reason = (payload.note or "operator_accepted_change_set").strip()

    def _decide_and_publish():
        change_set, deletion_consent = _authorize_change_set_acceptance(
            db,
            task=task,
            project=project,
            task_execution_id=task_execution_id,
            current_user=current_user,
            confirmation=payload.deletion_confirmation,
        )
        # A repeat on this route stays refused, as before.
        _require_pending_change_set_review(change_set)
        task_service = TaskService(db)
        # Physical promotion is the success boundary. Do not persist review or
        # task promotion state until the existing canonical copy has returned.
        baseline_result = _publish_accepted_change_set(
            db,
            task_service,
            project=project,
            task=task,
            change_set=change_set,
            task_execution_id=task_execution_id,
            deletion_consent=deletion_consent,
            operator=_operator_identifier(current_user),
        )
        disposition_record = task_service.mark_task_execution_change_set_disposition(
            task_execution_id=task_execution_id,
            disposition="promoted",
            reason=reason,
            metadata=build_operator_override_metadata(
                action="accept",
                reason=reason,
                task_execution_id=task_execution_id,
                change_set=change_set,
                operator=_operator_identifier(current_user),
                extra=_acceptance_audit(baseline_result, deletion_consent),
            ),
            commit=False,
        )
        if not disposition_record:
            raise HTTPException(
                status_code=404,
                detail="No change set recorded for task_execution_id",
            )
        existing_note = (getattr(task, "promotion_note", None) or "").strip()
        accept_note = f"Accepted task execution {task_execution_id}: {reason}"
        task_service.apply_reviewed_task_state(
            task,
            task_execution_id=task_execution_id,
            values={
                "workspace_status": "promoted",
                "promoted_at": task.promoted_at or datetime.now(timezone.utc),
                "promotion_note": (
                    f"{existing_note}\n{accept_note}" if existing_note else accept_note
                ),
                "updated_at": datetime.now(timezone.utc),
            },
        )
        db.commit()
        # The outcome is durably recorded; only now is the attempt resolved.
        task_service.complete_publication_attempt(
            project, task_execution_id=task_execution_id
        )
        snapshot_cleanup = task_service.delete_workspace_snapshot(
            project,
            snapshot_key=str(
                change_set.get("snapshot_key")
                or workspace_snapshot_key(task_id, task_execution_id)
            ),
        )
        db.commit()
        return change_set, snapshot_cleanup

    change_set, snapshot_cleanup = _run_locked_review_decision(
        db,
        task=task,
        project=project,
        operation="accept_change_set",
        task_execution_id=task_execution_id,
        fn=_decide_and_publish,
    )
    db.refresh(task)
    return {
        "accepted": True,
        "reason": reason,
        "workspace_status": task.workspace_status,
        "change_set": change_set,
        "change_set_disposition": (
            TaskService(db).get_task_execution_change_set(
                task_execution_id=task_execution_id
            )
        ),
        "snapshot_cleanup": snapshot_cleanup,
    }


@router.get("/projects/{project_id}/workspace-overview")
def get_project_workspace_overview(
    project_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Summarize task workspace promotion state for a project."""
    project = (
        db.query(Project)
        .filter(
            Project.id == project_id,
            Project.deleted_at.is_(None),
            project_access_filter(db, current_user),
        )
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    task_service = TaskService(db)
    tasks = task_service.get_project_tasks_readonly(project_id)
    workspace_statuses = {
        task.id: task_service.infer_workspace_status(task) for task in tasks
    }
    baseline = task_service.get_project_baseline_overview(project)
    audit = task_service.audit_project_workspace_shape(project)
    counts: Dict[str, int] = {}
    for task in tasks:
        key = workspace_statuses[task.id]
        counts[key] = counts.get(key, 0) + 1

    promoted_tasks = [
        {
            "id": task.id,
            "title": task.title,
            "plan_position": task.plan_position,
            "workspace_status": workspace_statuses[task.id],
            "task_subfolder": task.task_subfolder,
            "promoted_at": (
                task.promoted_at.isoformat()
                if getattr(task, "promoted_at", None)
                else None
            ),
        }
        for task in tasks
        if workspace_statuses[task.id] == "promoted"
    ]
    pending_change_sets = []
    workspace_review_policy = get_effective_workspace_review_policy(
        settings.WORKSPACE_REVIEW_POLICY,
        db=db,
    )
    for task in tasks:
        latest_change_set = task_service.get_latest_task_change_set_for_task(task.id)
        if not latest_change_set:
            continue
        change_set_payload = latest_change_set.get("change_set") or {}
        if int(change_set_payload.get("changed_count") or 0) <= 0:
            continue
        if change_set_payload.get("disposition") != "captured":
            continue
        review_decision = latest_change_set.get(
            "review_decision"
        ) or task_service.change_set_review_decision(
            change_set_payload, workspace_review_policy=workspace_review_policy
        )
        pending_change_sets.append(
            {
                "task_id": task.id,
                "title": task.title,
                "workspace_status": workspace_statuses[task.id],
                "task_execution_id": latest_change_set.get("task_execution_id"),
                "recorded_at": latest_change_set.get("recorded_at"),
                "change_set": change_set_payload,
                "review_decision": review_decision,
                "acceptance_refusal": acceptance_refusal(review_decision),
            }
        )

    return {
        "project_id": project_id,
        "project_name": project.name,
        "counts": counts,
        "baseline": baseline,
        "audit": audit,
        "promoted_tasks": promoted_tasks,
        "pending_change_sets": pending_change_sets,
        "ready_task_ids": [
            task.id for task in tasks if workspace_statuses[task.id] == "ready"
        ],
    }


@router.post("/tasks/{task_id}/retry")
def retry_task(
    task_id: int,
    retry_request: Optional[TaskRetryRequest] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Queue a fresh execution for a failed or timed-out task."""
    task = require_task_runtime_eligibility(db, task_id, current_user)
    return retry_authorized_task(db, task, retry_request=retry_request)


def retry_authorized_task(
    db: Session, task: Task, *, retry_request: Optional[TaskRetryRequest] = None
):
    """Queue a fresh execution of a Task the caller was authorized for."""

    if task.status == TaskStatus.RUNNING:
        raise HTTPException(
            status_code=409,
            detail=(
                "Task is already running; active execution is in progress. "
                "Open the linked session to monitor it."
            ),
        )
    # P50-CORE-20-R1: a run in a project with an unresolved publication is
    # refused by the Worker's lock; refuse before queueing it. The Worker
    # stays the final safeguard.
    if _project_publication_unresolved(db, TaskService(db), task.project_id):
        raise HTTPException(
            status_code=409,
            detail=(
                "publication_unresolved: a publication into this project did not "
                "record an outcome. Reconcile the project before running tasks "
                "(OPERATIONS.md, Unresolved publication)."
            ),
        )

    return _queue_task_retry(db, task, retry_request=retry_request)


@router.post("/tasks/{task_id}/accept", response_model=TaskResponse)
@router.post("/tasks/{task_id}/promote", response_model=TaskResponse)
def accept_task_workspace(
    task_id: int,
    payload: TaskPromotionRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Accept a reviewed task workspace into the project baseline."""
    task = require_task_runtime_eligibility(db, task_id, current_user)
    return accept_task_candidate(
        db,
        task,
        payload,
        current_user=current_user,
        operator=_operator_identifier(current_user),
    )


def accept_task_candidate(
    db: Session,
    task: Task,
    payload: TaskPromotionRequest,
    *,
    current_user,
    operator: Optional[str],
) -> Task:
    """Accept the Candidate of a Task the caller was authorized for.

    Without a user there is nobody who could authorize a deletion, so a
    Candidate that deletes files is refused.
    """

    task_id = task.id
    project = db.query(Project).filter(Project.id == task.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    task_service = TaskService(db)
    latest_change_set = task_service.get_latest_task_change_set_for_task(task.id)
    if payload.task_execution_id is None and _change_set_has_changes(latest_change_set):
        raise HTTPException(
            status_code=400,
            detail="task_execution_id is required to accept a recorded change set",
        )

    accepted_change_set = None
    if payload.task_execution_id is not None:
        task_execution_id = payload.task_execution_id
        accept_reason = (
            payload.note or "operator_accepted_change_set"
        ).strip() or "operator_accepted_change_set"

        def _decide_and_publish():
            change_set, deletion_consent = _authorize_change_set_acceptance(
                db,
                task=task,
                project=project,
                task_execution_id=task_execution_id,
                current_user=current_user,
                confirmation=payload.deletion_confirmation,
            )
            if _change_set_already_promoted(change_set):
                return None
            locked_service = TaskService(db)
            result = _publish_accepted_change_set(
                db,
                locked_service,
                project=project,
                task=task,
                change_set=change_set,
                task_execution_id=task_execution_id,
                deletion_consent=deletion_consent,
                operator=operator,
            )
            locked_service.apply_reviewed_task_state(
                task,
                task_execution_id=task_execution_id,
                values={
                    "workspace_status": "promoted",
                    "promoted_at": datetime.now(timezone.utc),
                    "promotion_note": (payload.note or "").strip() or None,
                    "updated_at": datetime.now(timezone.utc),
                },
            )
            result["accepted_change_set"] = change_set
            disposition_record = (
                locked_service.mark_task_execution_change_set_disposition(
                    task_execution_id=task_execution_id,
                    disposition="promoted",
                    reason=accept_reason,
                    metadata=build_operator_override_metadata(
                        action="accept",
                        reason=accept_reason,
                        task_execution_id=task_execution_id,
                        change_set=change_set,
                        operator=operator,
                        extra=_acceptance_audit(result, deletion_consent),
                    ),
                    commit=False,
                )
            )
            if disposition_record:
                result["accepted_change_set"] = (
                    locked_service.get_task_execution_change_set(
                        task_execution_id=disposition_record.task_execution_id
                    )
                )
            locked_service.delete_workspace_snapshot(
                project,
                snapshot_key=str(
                    change_set.get("snapshot_key")
                    or workspace_snapshot_key(task_id, task_execution_id)
                ),
            )
            db.commit()
            # The outcome is durably recorded; only now is the attempt resolved.
            locked_service.complete_publication_attempt(
                project, task_execution_id=task_execution_id
            )
            return change_set, result

        decided = _run_locked_review_decision(
            db,
            task=task,
            project=project,
            operation="accept_task_workspace",
            task_execution_id=task_execution_id,
            fn=_decide_and_publish,
        )
        if decided is None:
            db.refresh(task)
            return task
        accepted_change_set, baseline_result = decided
    else:
        # Legacy task_subfolder workspace: a tree copy with no deletions.
        if task.status != TaskStatus.DONE:
            raise HTTPException(
                status_code=409, detail="Only completed tasks can be accepted"
            )
        active_task = _active_project_task_conflict(db, task)
        if active_task:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot accept this workspace while another task in the same "
                    f"project is running: #{active_task.plan_position or active_task.id} "
                    f"{active_task.title}. Wait for the active task to finish, then accept."
                ),
            )
        if not task.task_subfolder:
            raise HTTPException(
                status_code=409, detail="Task has no workspace folder to accept"
            )
        try:
            baseline_result = task_service.promote_task_into_baseline(project, task)
        except ProjectPublicationUnresolvedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ProjectMutationLockError as exc:
            if not _clear_terminal_task_mutation_lock(
                db, task=task, lock_path=exc.lock_path, task_execution_id=None
            ):
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            try:
                baseline_result = task_service.promote_task_into_baseline(project, task)
            except (PathAuthorityError, ProjectMutationLockError) as authority_exc:
                raise HTTPException(
                    status_code=409, detail=str(authority_exc)
                ) from authority_exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PathAuthorityError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        task.workspace_status = "promoted"
        task.promoted_at = datetime.now(timezone.utc)
        task.promotion_note = (payload.note or "").strip() or None
        task.updated_at = datetime.now(timezone.utc)
    promoted_workspace_archive_result = task_service.archive_promoted_task_workspace(
        project, task, reason="manual_promotion"
    )
    db.commit()
    db.refresh(task)
    if accepted_change_set:
        _resume_automatic_chain_after_promotion(
            db, task, session_id=accepted_change_set.get("session_id")
        )
    db.add(
        LogEntry(
            task_id=task.id,
            level="INFO",
            message=(
                "Workspace accepted into project baseline "
                f"({baseline_result['files_copied']} files copied)"
            ),
            log_metadata=json.dumps(
                {
                    "baseline_result": baseline_result,
                    "promoted_workspace_archive_result": (
                        promoted_workspace_archive_result
                    ),
                }
            ),
        )
    )
    db.commit()
    return task


_WITHDRAWAL_MESSAGES = {
    "no_longer_needed": "Withdrawn: no longer needed.",
    "completed_elsewhere": (
        "Withdrawn: done outside Orchestrator. Orchestrator did not run or check it."
    ),
}


@router.post("/tasks/{task_id}/withdraw", response_model=TaskResponse)
def withdraw_task(
    task_id: int,
    payload: TaskWithdrawRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Close a Task that was never attempted. Its record stays."""
    task = require_task_runtime_eligibility(db, task_id, current_user)
    if (
        task.plan_id is not None
        and task.plan_position is not None
        and db.query(Task.id)
        .filter(
            Task.plan_id == task.plan_id,
            Task.plan_position > task.plan_position,
            Task.status.notin_([TaskStatus.DONE, TaskStatus.CANCELLED]),
        )
        .first()
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "Later Tasks of its plan need this Task. Withdraw those first, "
                "starting with the last one."
            ),
        )
    note = (payload.note or "").strip()
    message = f"{_WITHDRAWAL_MESSAGES[payload.reason]} {note}".strip()
    if not TaskService(db).withdraw_unstarted_task(task, message=message):
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Only a waiting Task that was never run can be withdrawn.",
        )
    db.add(
        LogEntry(
            task_id=task_id,
            level="INFO",
            message=f"Task withdrawn: {message}",
            log_metadata=json.dumps(
                {
                    "event_type": "task_withdrawn",
                    "reason": payload.reason,
                    "note": note or None,
                    "user_id": current_user.id,
                }
            ),
        )
    )
    db.commit()
    db.refresh(task)
    return task


@router.post("/tasks/{task_id}/request-changes", response_model=TaskResponse)
def request_task_workspace_changes(
    task_id: int,
    payload: TaskPromotionRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Mark a completed task workspace as needing follow-up before promotion."""
    task = require_task_runtime_eligibility(db, task_id, current_user)
    return request_candidate_changes(
        db, task, note=payload.note, task_execution_id=payload.task_execution_id
    )


def request_candidate_changes(
    db: Session,
    task: Task,
    *,
    note: Optional[str],
    task_execution_id: Optional[int] = None,
) -> Task:
    """Send back the Candidate of a Task the caller was authorized for."""

    note = (note or "").strip()
    if not note:
        raise HTTPException(
            status_code=400, detail="A review note is required when requesting changes"
        )
    project = db.query(Project).filter(Project.id == task.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    def _decide():
        kept = earlier_candidate(db, task)
        hint = (
            f". Attempt {kept['task_execution_id']} kept changes; name it as "
            "task_execution_id to continue from them"
            if kept and task_execution_id is None
            else ""
        )
        if not _can_be_sent_back(db, task, task_execution_id):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Only a completed Task, or one whose last attempt kept its "
                    "changes, can enter request-changes review" + hint
                ),
            )
        if task.workspace_status == "promoted":
            raise HTTPException(
                status_code=409,
                detail="A promoted Task workspace cannot enter request-changes review",
            )
        if not task.task_subfolder:
            # Canonical-root independent-acceptance runs intentionally have no
            # disposable task subfolder. Their persisted Change Set and pre-run
            # snapshot are the review workspace boundary instead.
            latest_change_set = _change_set_to_continue(db, task, task_execution_id)
            latest_payload = (latest_change_set or {}).get("change_set") or {}
            if not (
                _change_set_has_changes(latest_change_set)
                and latest_payload.get("snapshot_exists") is True
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Task has no workspace folder to review" + hint,
                )
        if task.status == TaskStatus.PENDING:
            # An automatic Session would start a pending Task by itself, without
            # the note. The attempt was cancelled; only an explicit retry goes on.
            task.status = TaskStatus.CANCELLED
        task.workspace_status = "changes_requested"
        task.promoted_at = None
        task.promotion_note = note
        task.updated_at = datetime.now(timezone.utc)
        db.commit()

    _run_locked_review_decision(
        db,
        task=task,
        project=project,
        operation="request_changes",
        task_execution_id=None,
        fn=_decide,
    )
    db.refresh(task)
    return task


@router.put("/tasks/{task_id}", response_model=TaskResponse)
def update_task(
    task_id: int,
    task_update: TaskUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Update a task"""
    task = require_task_runtime_eligibility(db, task_id, current_user)

    update_data = task_update.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(status_code=400, detail="No task fields provided")
    if "title" in update_data and update_data["title"] is not None:
        update_data["title"] = humanize_display_name(update_data["title"])

    editable_fields = {
        "title",
        "description",
        "intent_mode",
        "coding_workflow",
        "priority",
        "steps",
        "current_step",
    }

    unsupported_fields = sorted(set(update_data) - editable_fields)
    if unsupported_fields:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported fields: {unsupported_fields}",
        )

    if "intent_mode" in update_data:
        requested_intent = normalize_task_intent(update_data["intent_mode"])
        current_intent = normalize_task_intent(getattr(task, "intent_mode", None))
        if requested_intent != current_intent and (
            getattr(task, "plan_id", None) is not None
            or getattr(task, "started_at", None) is not None
            or task.status == TaskStatus.RUNNING
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Task intent cannot change after an accepted Plan or execution "
                    "has started"
                ),
            )
        update_data["intent_mode"] = requested_intent

    if "coding_workflow" in update_data and (
        update_data["coding_workflow"] != task.coding_workflow
    ):
        active = (
            db.query(TaskExecution.id)
            .filter(
                TaskExecution.task_id == task.id,
                TaskExecution.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
            )
            .first()
        )
        if active or task.status == TaskStatus.RUNNING:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The workflow cannot change while an attempt is active",
            )
        _require_supported_workflow(
            db, update_data["coding_workflow"], task.execution_profile
        )

    if "current_step" in update_data and update_data["current_step"] is not None:
        requested_step = int(update_data["current_step"])
        if requested_step < 0:
            raise HTTPException(
                status_code=400,
                detail="current_step must be zero or greater",
            )
        existing_step = int(task.current_step or 0)
        if (
            requested_step < existing_step
            and getattr(task, "workspace_status", None) == "promoted"
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot lower current_step on an accepted task workspace. "
                    "Request changes or rerun in a new isolated session instead."
                ),
            )

    for field, value in update_data.items():
        if field in {"description", "steps"} and value == "":
            value = None
        setattr(task, field, value)

    task.updated_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(task)
    return task


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_task(
    task_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Delete a task"""
    task = require_task_read_access(db, task_id, current_user)
    try:
        delete_task_owned_graph(db, [task.id])
        db.commit()
    except RetainedExecutionEvidenceConflict as exc:
        db.rollback()
        if retained_execution_evidence_exists(db, task_ids=[task.id]):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": RETAINED_EXECUTION_EVIDENCE_CONFLICT,
                    "message": "Task is retained by execution evidence and cannot be deleted.",
                },
            ) from exc
        raise
    except IntegrityError as exc:
        db.rollback()
        if retained_execution_evidence_exists(db, task_ids=[task.id]):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": RETAINED_EXECUTION_EVIDENCE_CONFLICT,
                    "message": "Task is retained by execution evidence and cannot be deleted.",
                },
            ) from exc
        raise
    return None


@router.get("/tasks/{task_id}/logs/sorted")
def get_sorted_task_logs(
    task_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
    order: str = "asc",
    deduplicate: bool = True,
    level: Optional[str] = None,
    limit: Optional[int] = None,
):
    """
    Get sorted and optionally deduplicated logs for a task

    Args:
        task_id: Task ID
        order: "asc" for oldest first, "desc" for newest first
        deduplicate: Remove duplicate log entries
        level: Optional log level filter
        limit: Optional limit on number of logs

    Returns:
        Sorted list of log entries
    """
    task = require_task_read_access(db, task_id, current_user)

    effective_limit = min(limit if limit else 100, 1000)

    logs_query = db.query(LogEntry).filter(LogEntry.task_id == task_id)
    if level:
        logs_query = logs_query.filter(LogEntry.level == level)

    total_logs = logs_query.count()
    if order == "desc":
        logs_query = logs_query.order_by(LogEntry.created_at.desc())
    else:
        logs_query = logs_query.order_by(LogEntry.created_at.asc())

    logs_entries = logs_query.limit(effective_limit).all()

    logs = [
        {
            "id": log.id,
            "task_id": log.task_id,
            "session_id": log.session_id,
            "level": log.level,
            "message": log.message,
            "timestamp": log.created_at.isoformat(),
            "metadata": json.loads(log.log_metadata) if log.log_metadata else {},
        }
        for log in logs_entries
    ]

    if deduplicate:
        logs = deduplicate_logs(logs)

    return {
        "task_id": task_id,
        "total_logs": total_logs,
        "returned_logs": len(logs),
        "limit": effective_limit,
        "sort_order": order,
        "deduplicated": deduplicate,
        "logs": logs,
        "has_more": len(logs_entries) < total_logs,
    }


# ============================================================================
# OVERWRITE PROTECTION ENDPOINTS
# ============================================================================


@router.post("/tasks/{task_id}/check-overwrites")
async def check_task_overwrites(
    task_id: int,
    request: OverwriteCheckRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """
    Check for potential overwrites before executing a task

    Args:
        task_id: Task ID to check
        request: Overwrite check request with project info and planned files
        db: Database session

    Returns:
        Overwrite protection result with safety status and warnings
    """
    # Verify task exists and belongs to the current user.
    task = require_task_read_access(db, task_id, current_user)
    if task.project_id != request.project_id:
        raise HTTPException(
            status_code=400,
            detail="Overwrite check project_id must match the task project",
        )

    try:
        from app.services.workspace.overwrite_protection_service import (
            OverwriteProtectionService,
            OverwriteProtectionError,
        )

        protection = OverwriteProtectionService(db)

        result = protection.check_and_warn(
            project_id=request.project_id,
            task_subfolder=request.task_subfolder,
            planned_files=request.planned_files,
            action="warn",  # Show warning but allow proceed
        )

        return {
            "safe_to_proceed": result["safe_to_proceed"],
            "workspace_exists": result.get("workspace_exists", False),
            "file_count": result.get("file_count", 0),
            "would_overwrite": result.get("has_conflicts", False),
            "warning_message": result.get("warning_message"),
            "conflicting_files": result.get("conflict_info", {}).get(
                "conflicting_files", []
            ),
        }

    except OverwriteProtectionError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.post("/tasks/{task_id}/create-backup")
async def create_task_backup(
    task_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """
    Create a backup of existing workspace before proceeding

    Args:
        task_id: Task ID to backup
        db: Database session

    Returns:
        Backup result with path and file count
    """
    # Verify task exists and belongs to the current user.
    task = require_task_runtime_eligibility(db, task_id, current_user)

    try:
        from app.services.workspace.overwrite_protection_service import (
            OverwriteProtectionService,
        )

        protection = OverwriteProtectionService(db)

        if not task.project:
            raise HTTPException(status_code=404, detail="Project not found")

        backup_result = protection.create_backup_of_existing(
            project_id=task.project.id,
            task_subfolder=_resolve_task_subfolder_name(task),
        )

        return BackupResponse(**backup_result).model_dump()

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Backup failed: {str(e)}")


@router.get("/tasks/{task_id}/workspace-info")
async def get_workspace_info(
    task_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """
    Get workspace information for a task

    Args:
        task_id: Task ID to check
        db: Database session

    Returns:
        Workspace details including file count and last modified date
    """
    # Verify task exists and belongs to the current user.
    task = require_task_read_access(db, task_id, current_user)

    try:
        from app.services.workspace.overwrite_protection_service import (
            OverwriteProtectionService,
        )

        protection = OverwriteProtectionService(db)

        if not task.project:
            raise HTTPException(status_code=404, detail="Project not found")

        workspace_info = protection.check_workspace_exists(
            project_id=task.project.id,
            task_subfolder=_resolve_task_subfolder_name(task),
        )

        return {
            "exists": workspace_info.get("exists", False),
            "path": workspace_info.get("path"),
            "file_count": workspace_info.get("file_count", 0),
            "last_modified": workspace_info.get("last_modified"),
            "would_overwrite": workspace_info.get("would_overwrite", False),
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Workspace info failed: {str(e)}")
