"""Session runtime and task queue helpers."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.models import (
    LogEntry,
    Project,
    Session as SessionModel,
    SessionTask,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.state.persistence import append_orchestration_event
from app.services.orchestration.task_rules import (
    should_execute_in_canonical_project_root,
)
from app.services.orchestration.run_state import (
    mark_task_attempt_cancelled,
    mark_task_attempt_failed,
    mark_task_attempt_pending,
    reset_active_attempts_for_session_stop,
)
from app.services.orchestration.state.session_state import (
    clear_session_alert,
    mark_session_completed,
    mark_session_paused,
    mark_session_running,
    mark_session_stopped,
    resolve_session_transition,
)
from app.services.orchestration.lifecycle.transitions import (
    LifecycleTransitionError,
    admit_fresh_logical_execution,
    autonomous_continuation_owns_generation,
    begin_atomic_claim_transaction,
    schedule_continuation,
)
from app.config import settings
from app.services.agents.agent_backends import (
    UnsupportedAgentBackendError,
    get_backend_descriptor,
)
from app.services.workspace.control_state_paths import (
    ControlStateLocation,
    project_control_state_location,
)
from app.services.workspace.project_isolation_service import (
    resolve_project_workspace_path,
)
from app.services.orchestration.prompt_templates import OrchestrationState
from app.services.orchestration.worker_boundary import (
    provider_free_stored_plan_context,
)
from app.task_intent import normalize_task_intent
from app.services.tasks.service import TaskService
from app.services.execution.coding_workflow import (
    new_attempt_workflow,
    unsupported_reason,
)
from app.services.execution.workflow_lifecycle import (
    BindingKind,
    WorkflowLifecycleError,
    bind_continuation,
    bind_new_root,
    close_task_workflow,
    configure_task_execution_dispatch,
    enforcement_enabled,
    has_active_operator_request_changes_review,
    publish_task_execution_dispatch,
    publisher_from_task,
    require_binding_outcome,
    resolve_resume_parent,
)
from app.services.tasks.execution import (
    ProjectExecutionSerializationConflict,
    create_task_execution,
    project_execution_serialization_admission,
)
from app.services.observability.runtime_identity import (
    build_runtime_identity_projection,
)
from app.services.session.context_compaction import (
    compact_checkpoint_payload,
    estimate_tokens,
    needs_compaction,
)

DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS = 1800
MAX_AUTOMATIC_TASK_RECOVERY_ATTEMPTS = 1
MAX_SESSION_NAME_SUFFIX = 100
MAX_SUBFOLDER_COLLISION_ATTEMPTS = 999


def slugify_task_name(name: str) -> str:
    """Convert task titles into stable folder names."""
    if not name:
        return "task"

    slug = name.lower()
    slug = re.sub(r"[\s_]+", "-", slug)
    slug = re.sub(r"[^a-z0-9-]", "", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug or "task"


def ensure_unique_session_name(
    db: Session, project_id: int, desired_name: str, session_id: Optional[int] = None
) -> str:
    """Generate a session name that stays unique even with soft-deleted rows."""
    base_name = (desired_name or "session").strip() or "session"
    candidate = base_name
    suffix = 2
    while suffix <= MAX_SESSION_NAME_SUFFIX:
        query = db.query(SessionModel).filter(
            SessionModel.project_id == project_id,
            SessionModel.name == candidate,
        )
        if session_id is not None:
            query = query.filter(SessionModel.id != session_id)
        existing = query.first()
        if not existing:
            return candidate
        candidate = f"{base_name}-{suffix}"
        suffix += 1
    return f"{base_name}-{uuid.uuid4().hex[:8]}"


def build_task_subfolder_name(title: str, task_id: int) -> str:
    slug = slugify_task_name(title)
    return f"task-{slug}" if slug else f"task-{task_id}"


def _resolve_task_workspace_path(project_workspace: Path, task_subfolder: str) -> Path:
    """Resolve a task workspace and reject subfolders outside the project."""
    project_root = project_workspace.resolve()
    task_workspace = (project_root / task_subfolder).resolve()
    try:
        task_workspace.relative_to(project_root)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Task subfolder '{task_subfolder}' escapes the project workspace",
        ) from exc
    if task_workspace == project_root:
        raise HTTPException(
            status_code=400,
            detail="Task subfolder cannot reference the project root directly",
        )
    return task_workspace


def prepare_task_for_fresh_execution(
    task: Task, clear_saved_plan: bool = False
) -> None:
    """Reset task execution state before a fresh manual/automatic rerun."""
    mark_task_attempt_pending(
        task=task,
        reset_started_at=True,
        reset_steps=clear_saved_plan,
        error_message=None,
    )


def _task_failure_requires_operator_review(task: Task) -> bool:
    if has_active_operator_request_changes_review(task):
        # The reviewer's correction starts with an explicit retry only.
        return True
    failure_text = str(getattr(task, "error_message", "") or "").strip().lower()
    if not failure_text:
        return False

    hard_stop_markers = (
        "completion validation failed",
        "completion repair failed",
        "planning failed",
        "planning circuit breaker opened",
        "workspace contract failed",
        "max step attempts reached",
        "step failed after",
        "repeat_completion_failure_signature",
        "root cause",
    )
    return any(marker in failure_text for marker in hard_stop_markers)


def _count_automatic_recovery_attempts(
    db: Session, session_id: int, task_id: int
) -> int:
    return (
        db.query(LogEntry)
        .filter(
            LogEntry.session_id == session_id,
            LogEntry.task_id == task_id,
            LogEntry.log_metadata.like('%"event_type": "automatic_recovery_attempt"%'),
        )
        .count()
    )


def ensure_task_workspace(
    db: Session, session: SessionModel, task_id: int
) -> Dict[str, Optional[str]]:
    """Ensure a selected task has a subfolder and workspace on disk."""
    from app.models import Project

    task = (
        db.query(Task)
        .filter(Task.id == task_id, Task.project_id == session.project_id)
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="Task not found for this session")

    project = (
        db.query(Project)
        .filter(Project.id == session.project_id, Project.deleted_at.is_(None))
        .first()
    )
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    orchestration_state = OrchestrationState(
        session_id=str(session.id),
        task_description=task.description or task.title,
        project_name=project.name or "",
        task_id=task.id,
        project_id=project.id,
        intent_mode=normalize_task_intent(getattr(task, "intent_mode", None)),
    )

    project_workspace_path = Path(
        resolve_project_workspace_path(project.workspace_path, project.name)
    )
    TaskService(db).ensure_project_gitignore_guard(project)
    orchestration_state._workspace_path_override = str(project_workspace_path)

    runs_in_canonical_workspace = should_execute_in_canonical_project_root(
        task,
        getattr(task, "execution_profile", None),
        task.title,
        task.description,
    )
    # Security gate: reject traversal subfolders before any execution path branches.
    # Must run even for canonical-workspace tasks where the subfolder is ignored.
    if task.task_subfolder:
        _resolve_task_workspace_path(project_workspace_path, task.task_subfolder)

    if runs_in_canonical_workspace:
        workspace_path = project_workspace_path
        orchestration_state._project_dir_override = str(workspace_path)
    elif task.task_subfolder:
        orchestration_state._task_subfolder_override = task.task_subfolder
        workspace_path = _resolve_task_workspace_path(
            project_workspace_path, task.task_subfolder
        )
    else:
        base_subfolder = build_task_subfolder_name(task.title, task.id)
        candidate = base_subfolder

        for suffix in range(2, MAX_SUBFOLDER_COLLISION_ATTEMPTS + 2):
            existing = (
                db.query(Task)
                .filter(
                    Task.project_id == session.project_id,
                    Task.task_subfolder == candidate,
                    Task.id != task.id,
                )
                .first()
            )
            if not existing:
                break
            candidate = f"{base_subfolder}-{suffix}"
        else:
            candidate = f"{base_subfolder}-{task.id}"

        task.task_subfolder = candidate
        workspace_path = _resolve_task_workspace_path(project_workspace_path, candidate)
        orchestration_state._task_subfolder_override = candidate
        db.flush()

    workspace_path.mkdir(parents=True, exist_ok=True)

    return {
        "task_subfolder": None if runs_in_canonical_workspace else task.task_subfolder,
        "stored_task_subfolder": task.task_subfolder,
        "workspace_path": str(workspace_path),
        "workspace_scope": (
            "canonical_project_root"
            if runs_in_canonical_workspace
            else "isolated_task_workspace"
        ),
    }


def resolve_event_log_project_dir(
    db: Session,
    session: SessionModel,
    task_id: Optional[int] = None,
) -> Optional[ControlStateLocation]:
    """Resolve the control-state location read_orchestration_events() needs.

    Returns the legacy on-disk root together with the owning ``Project.id``, so
    consumers never have to re-derive identity from the path.
    """
    project = (
        db.query(Project)
        .filter(Project.id == session.project_id, Project.deleted_at.is_(None))
        .first()
    )
    if not project:
        return None

    project_workspace = Path(
        resolve_project_workspace_path(project.workspace_path, project.name)
    )
    if task_id:
        task = (
            db.query(Task)
            .filter(Task.id == task_id, Task.project_id == session.project_id)
            .first()
        )
        runs_in_canonical_workspace = task and should_execute_in_canonical_project_root(
            task,
            getattr(task, "execution_profile", None),
            task.title,
            task.description,
        )
        if task and task.task_subfolder and not runs_in_canonical_workspace:
            return project_control_state_location(
                _resolve_task_workspace_path(project_workspace, task.task_subfolder),
                project.id,
                db=db,
            )

    return project_control_state_location(project_workspace, project.id, db=db)


def _maybe_compact_checkpoint_before_dispatch(
    db: Session,
    session: SessionModel,
    task: Task,
    event_project_dir: Path,
) -> None:
    """Best-effort low-resource checkpoint compaction; never blocks dispatch."""
    if settings.RUNTIME_PROFILE != "low_resource":
        return

    try:
        from app.services.workspace.checkpoint_service import CheckpointService

        checkpoint_service = CheckpointService(db)
        latest_checkpoint = checkpoint_service.get_latest_checkpoint(
            session.id, task.id
        )
        if not latest_checkpoint:
            return

        orchestration_state = latest_checkpoint.get("orchestration_state") or {}
        if needs_compaction(latest_checkpoint, settings.OLLAMA_NUM_CTX):
            tokens_before = estimate_tokens(latest_checkpoint)
            compacted = compact_checkpoint_payload(
                latest_checkpoint,
                max_plan_steps=settings.MAX_PLAN_STEPS,
            )
            checkpoint_service.save_compact_checkpoint(session.id, task.id, compacted)
            append_orchestration_event(
                project_dir=event_project_dir,
                project_id=session.project_id,
                session_id=session.id,
                task_id=task.id,
                event_type=EventType.CONTEXT_COMPACTED,
                details={
                    "tokens_before": tokens_before,
                    "tokens_after": estimate_tokens(compacted),
                    "plan_truncated": (compacted.get("orchestration_state") or {}).get(
                        "plan_truncated", False
                    ),
                },
            )
            return

        plan = orchestration_state.get("plan") or []
        if len(plan) > settings.MAX_PLAN_STEPS:
            append_orchestration_event(
                project_dir=event_project_dir,
                project_id=session.project_id,
                session_id=session.id,
                task_id=task.id,
                event_type=EventType.PLAN_TRUNCATED,
                details={
                    "original_step_count": len(plan),
                    "truncated_to": settings.MAX_PLAN_STEPS,
                },
            )
    except Exception:
        return


def session_run_generations(db: Session, session: SessionModel) -> list[str]:
    """Generations of the Session's current run, newest first.

    Resume, Replay and replies continue a run under a new generation; Start
    begins another run. Only the current run's logs belong to the Session view.
    """

    generations = [session.instance_id]
    attempts = db.query(TaskExecution).filter(TaskExecution.session_id == session.id)
    attempt = (
        attempts.filter(
            TaskExecution.dispatch_session_instance_id == session.instance_id
        )
        .order_by(TaskExecution.id.asc())
        .first()
    )
    if attempt is None and session.status != "running":
        # Pause and Stop end the generation, not the run it belongs to.
        attempt = attempts.order_by(TaskExecution.id.desc()).first()
        if attempt is not None and attempt.dispatch_session_instance_id:
            generations.append(attempt.dispatch_session_instance_id)
    while attempt is not None and attempt.dispatch_parent_task_execution_id:
        attempt = db.get(TaskExecution, attempt.dispatch_parent_task_execution_id)
        generation = attempt.dispatch_session_instance_id if attempt else None
        if generation and generation not in generations:
            generations.append(generation)
    return generations


def get_session_celery_task_ids(db: Session, session_id: int) -> List[str]:
    """Collect queued/running Celery task ids recorded for a session."""
    task_ids: List[str] = [
        row[0]
        for row in db.query(TaskExecution.dispatch_celery_task_id).filter(
            TaskExecution.session_id == session_id,
            TaskExecution.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
            TaskExecution.dispatch_celery_task_id.isnot(None),
        )
    ]
    log_entries = (
        db.query(LogEntry)
        .filter(
            LogEntry.session_id == session_id,
            LogEntry.log_metadata.like('%"celery_task_id"%'),
        )
        .order_by(LogEntry.created_at.desc())
        .limit(100)
        .all()
    )
    for log in log_entries:
        if not log.log_metadata:
            continue
        try:
            metadata = json.loads(log.log_metadata)
        except Exception:
            continue
        celery_task_id = metadata.get("celery_task_id")
        if celery_task_id and celery_task_id not in task_ids:
            task_ids.append(celery_task_id)
    return task_ids


def get_session_task_subfolder(db: Session, session: SessionModel) -> str:
    """Resolve the active task subfolder for a session without creating it."""
    session_task = (
        db.query(SessionTask)
        .filter(SessionTask.session_id == session.id)
        .order_by(SessionTask.started_at.desc().nullslast(), SessionTask.id.desc())
        .first()
    )

    if session_task:
        task = db.query(Task).filter(Task.id == session_task.task_id).first()
        if task and task.task_subfolder:
            return str(task.task_subfolder)

    return f"task_{session.id}"


def build_task_execution_prompt(task: Task) -> str:
    """Build the runtime prompt for a task, preserving recovery context when needed."""
    base_prompt = (task.description or task.title or "").strip()
    if not base_prompt:
        return ""

    workspace_status = getattr(task, "workspace_status", None)
    prior_error = (getattr(task, "error_message", None) or "").strip()
    if workspace_status != "changes_requested" or not prior_error:
        return base_prompt

    return (
        f"{base_prompt}\n\n"
        "Recovery instructions:\n"
        "- The previous execution did not complete successfully.\n"
        "- First inspect the real current workspace, tests, fixtures, and configs before proposing new structure.\n"
        "- Diagnose and fix the underlying mistake or bug instead of repeating the same plan.\n"
        "- Reuse existing files when present and treat them as the source of truth.\n"
        f"- Previous failure details: {prior_error[:1800]}"
    )


class FreshAdmissionRejected(Exception):
    """Fresh admission was refused by the canonical lifecycle authority."""

    DETAILS = {
        "autonomous_continuation_owns_generation": (
            "Session is completing an autonomous continuation; fresh work "
            "cannot start until that continuation ends."
        ),
        "fresh_admission_race_lost": (
            "Another execution was admitted for this session generation first."
        ),
        "session_instance_changed": (
            "Session generation changed while admitting fresh work."
        ),
    }

    def __init__(self, reason: str):
        self.reason = reason
        self.detail = self.DETAILS.get(reason, reason)
        super().__init__(self.detail)


def queue_task_for_session(
    db: Session,
    session: SessionModel,
    task_id: int,
    timeout_seconds: int = DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
    planning_backend_override: Optional[str] = None,
    planning_escalation_metadata: Optional[Dict[str, Any]] = None,
    planner_contract: Optional[Dict[str, Any]] = None,
    isolated_retry: bool = False,
    continuation_kind: Optional[str] = None,
    continuation_retry_count: Optional[int] = None,
    continuation_retry_eta: Optional[datetime] = None,
    recovery_error_message: Optional[str] = None,
    recovery_parent_task_execution_id: Optional[int] = None,
) -> Dict[str, Any]:
    from app.tasks.worker import execute_orchestration_task

    e3_continuation_dispatch = (
        continuation_kind is not None or continuation_retry_count is not None
    )
    if e3_continuation_dispatch and (
        continuation_kind is None or continuation_retry_count is None
    ):
        raise HTTPException(
            status_code=409,
            detail="E3 continuation dispatch requires kind and retry count",
        )
    if e3_continuation_dispatch and session.status not in {
        "recovering",
        "retry_pending",
    }:
        raise HTTPException(
            status_code=409,
            detail="E3 continuation dispatch requires a recovering session",
        )

    if not e3_continuation_dispatch and autonomous_continuation_owns_generation(
        session
    ):
        # Fail fast on the canonical lifecycle reason before any workspace or
        # attempt side effect. The atomic reservation below re-checks the same
        # predicate inside the admission lock.
        raise HTTPException(
            status_code=409,
            detail=FreshAdmissionRejected.DETAILS[
                "autonomous_continuation_owns_generation"
            ],
        )

    task = (
        db.query(Task)
        .filter(Task.id == task_id, Task.project_id == session.project_id)
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="Task not found for this session")

    if task.status == TaskStatus.RUNNING:
        raise HTTPException(
            status_code=409,
            detail=(
                "Task is already running; active execution is in progress. "
                "Open the linked session to monitor it."
            ),
        )

    active_link = (
        db.query(SessionTask)
        .join(SessionModel, SessionTask.session_id == SessionModel.id)
        .filter(
            SessionTask.task_id == task.id,
            SessionTask.status == TaskStatus.RUNNING,
            SessionModel.deleted_at.is_(None),
            SessionModel.status.in_(
                ["pending", "running", "active", "recovering", "retry_pending"]
            ),
        )
        .first()
    )
    if active_link:
        raise HTTPException(
            status_code=409,
            detail=(
                "Task already has active execution in progress. "
                f"Open session {active_link.session_id} to monitor it."
            ),
        )

    unsupported = unsupported_reason(
        db,
        new_attempt_workflow(db, task, recovery_parent_task_execution_id),
        execution_profile=task.execution_profile,
    )
    if unsupported:
        raise HTTPException(status_code=409, detail=unsupported)

    blocking_tasks = TaskService(db).get_queue_blocking_tasks(
        task,
        session=session,
        isolated_retry=isolated_retry,
    )
    if blocking_tasks:
        blocking_summary = ", ".join(
            f"#{item.plan_position} {item.title} ({item.status.value})"
            for item in blocking_tasks[:3]
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "This task is blocked by earlier ordered work. "
                f"Finish these first: {blocking_summary}"
            ),
        )

    project = db.query(Project).filter(Project.id == task.project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    try:
        # Acquire the existing canonical mutation lock before workspace
        # hydration and keep it through the active-execution check plus the
        # durable TaskExecution commit. The worker acquires the same lock
        # again later, so this is admission serialization, not ownership.
        with project_execution_serialization_admission(
            db,
            session_id=session.id,
            task_id=task.id,
        ):
            if not e3_continuation_dispatch:
                # Fresh work may not compete with an autonomous continuation
                # that already owns this generation. The reservation runs
                # inside the admission lock and is committed before the lock
                # is released, so a concurrent caller cannot also win.
                admission = admit_fresh_logical_execution(db, session)
                if not admission.accepted:
                    raise FreshAdmissionRejected(admission.reason)
            task_workspace = ensure_task_workspace(db, session, task.id)
            session_task_link = (
                db.query(SessionTask)
                .filter(
                    SessionTask.session_id == session.id,
                    SessionTask.task_id == task.id,
                )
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
            prior_status = task.status
            should_clear_saved_plan = prior_status in (
                TaskStatus.DONE,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            )
            task_prompt = build_task_execution_prompt(task)
            planner_context = (
                {"planner_contract": planner_contract}
                if planner_contract is not None
                else None
            )
            planner_context = provider_free_stored_plan_context(
                planner_context, task.steps
            )
            task_execution = create_task_execution(
                db,
                session_id=session.id,
                task_id=task.id,
            )
            # The new attempt is flushed, so no withdrawal can follow it; one
            # that came before it wins.
            if (
                prior_status != TaskStatus.CANCELLED
                and db.query(Task.status).filter(Task.id == task.id).scalar()
                == TaskStatus.CANCELLED
            ):
                raise HTTPException(
                    status_code=409, detail="The Task was withdrawn meanwhile"
                )
            dispatch_kind = (
                "RECOVERY" if continuation_kind == "automatic_recovery" else "ROOT"
            )
            if (
                dispatch_kind != "RECOVERY"
                and getattr(task, "workspace_status", None) == "changes_requested"
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "An active request-changes review requires an explicit "
                        "request-changes retry intent"
                    ),
                )
            dispatch_managed = configure_task_execution_dispatch(
                db,
                task_execution=task_execution,
                session=session,
                task=task,
                dispatch_kind=dispatch_kind,
                parent_task_execution_id=(
                    recovery_parent_task_execution_id
                    if dispatch_kind == "RECOVERY"
                    else None
                ),
                prompt=task_prompt,
                timeout_seconds=timeout_seconds,
                context=planner_context,
                planning_backend_override=planning_backend_override,
                planning_escalation_metadata=planning_escalation_metadata,
                continuation_task_id=(task.id if e3_continuation_dispatch else None),
                continuation_kind=continuation_kind,
                continuation_retry_count=continuation_retry_count,
                acceptance_authority=(
                    TaskService.build_request_changes_acceptance_authority(
                        task=task,
                        acceptance_mode="ordinary",
                        change_set=None,
                    )
                    if dispatch_kind != "RECOVERY"
                    else None
                ),
            )
            if not dispatch_managed and enforcement_enabled():
                raise HTTPException(
                    status_code=409,
                    detail="Task invocation cannot be persisted for safe dispatch replay",
                )
            prepare_task_for_fresh_execution(
                task, clear_saved_plan=should_clear_saved_plan
            )
            if e3_continuation_dispatch:
                if recovery_error_message:
                    task.workspace_status = "changes_requested"
                    task.error_message = recovery_error_message
                continuation_identity = schedule_continuation(
                    db,
                    session,
                    task_execution=task_execution,
                    continuation_task_id=task.id,
                    continuation_kind=continuation_kind,
                    retry_count=continuation_retry_count,
                    retry_eta=continuation_retry_eta,
                )
            else:
                continuation_identity = None
                mark_session_running(
                    session, started_at=session.started_at or datetime.now(timezone.utc)
                )
                clear_session_alert(session)
            # The admission lock must not be released while this row is still
            # uncommitted; otherwise a concurrent caller can pass the same
            # active-execution query.
            db.commit()
    except FreshAdmissionRejected as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    except ProjectExecutionSerializationConflict as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except LifecycleTransitionError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=exc.reason) from exc
    except HTTPException:
        db.rollback()
        raise

    # Managed dispatch keeps T2 in the durable publisher/reconciler path. The
    # separate R3A transaction is retried against this exact intent after an
    # uncertain result. Disabled-mode legacy paths retain their no-op binding
    # calls for historical compatibility.
    if dispatch_managed:
        binding_outcome = None
        binding_kind = (
            BindingKind.RECOVERY
            if continuation_kind == "automatic_recovery"
            else BindingKind.ROOT
        )
    else:
        binding_outcome = (
            bind_continuation(
                db,
                task_execution.id,
                parent_task_execution_id=recovery_parent_task_execution_id,
                binding_kind=BindingKind.RECOVERY,
            )
            if continuation_kind == "automatic_recovery"
            else (
                bind_new_root(db, task_execution.id)
                if not e3_continuation_dispatch
                else None
            )
        )
        binding_kind = (
            BindingKind.RECOVERY if e3_continuation_dispatch else BindingKind.ROOT
        )

    if not dispatch_managed:
        try:
            require_binding_outcome(binding_outcome, binding_kind=binding_kind)
        except WorkflowLifecycleError as exc:
            completed_at = datetime.now(timezone.utc)
            failure = f"Workflow identity binding failed: {exc.reason}"
            task_execution.failure_category = "workflow_binding_failed"
            mark_task_attempt_failed(
                task=task,
                session_task_link=session_task_link,
                task_execution=task_execution,
                error_message=failure,
                completed_at=completed_at,
            )
            mark_session_paused(
                session,
                alert_level="error",
                alert_message=failure,
                paused_at=completed_at,
            )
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
                            "binding_outcome": getattr(binding_outcome, "value", None),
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

    event_project_dir = project_control_state_location(
        Path(task_workspace["workspace_path"]),
        session.project_id,
        db=db,
    )

    _maybe_compact_checkpoint_before_dispatch(db, session, task, event_project_dir)

    # Write TASK_QUEUED to disk before dispatching so the worker's stale-dispatch
    # check always finds this fresh event instead of a stale one from a prior run.
    queued_event = append_orchestration_event(
        project_dir=event_project_dir,
        project_id=session.project_id,
        session_id=session.id,
        task_id=task.id,
        event_type=EventType.TASK_QUEUED,
        event_id=(
            task_execution.dispatch_invocation.get("queued_event_id")
            if dispatch_managed
            else None
        ),
        details={
            "session_instance_id": session.instance_id,
            "project_dir": task_workspace["workspace_path"],
            "task_title": task.title,
            "execution_profile": task.execution_profile,
            "workflow_stage": getattr(task, "workflow_stage", None),
            "planning_backend_override": planning_backend_override,
            "planning_escalation": planning_escalation_metadata,
            "planner_contract": planner_contract,
            **(
                {
                    "dispatch_kind": "e3_continuation",
                    "continuation_task_id": continuation_identity.continuation_task_id,
                    "continuation_kind": continuation_identity.continuation_kind,
                    "continuation_retry_count": continuation_identity.retry_count,
                    "task_execution_id": continuation_identity.task_execution_id,
                }
                if continuation_identity is not None
                else {}
            ),
            **build_runtime_identity_projection(
                db,
                task_execution=task_execution,
            ).to_metadata(),
        },
    )
    db.commit()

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
                session_id=session.id,
                task_id=task.id,
                prompt=task_prompt,
                timeout_seconds=timeout_seconds,
                expected_session_instance_id=session.instance_id,
                task_execution_id=task_execution.id,
                queued_event_id=(queued_event or {}).get("event_id"),
                planning_backend_override=planning_backend_override,
                planning_escalation_metadata=planning_escalation_metadata,
                context=planner_context,
                **(
                    {
                        "continuation_task_id": continuation_identity.continuation_task_id,
                        "continuation_kind": continuation_identity.continuation_kind,
                        "continuation_retry_count": continuation_identity.retry_count,
                    }
                    if continuation_identity is not None
                    else {}
                ),
            )
            celery_task_id = result.id
    except Exception as exc:
        if continuation_identity is not None:
            # TASK_QUEUED and retry_pending were committed before the broker
            # call. Keep the marker for reconciliation instead of converting
            # a lost delivery into a false logical failure.
            db.rollback()
            session = (
                db.query(SessionModel).filter(SessionModel.id == session.id).first()
            )
            task = db.query(Task).filter(Task.id == task.id).first()
            task_execution = (
                db.query(TaskExecution)
                .filter(TaskExecution.id == task_execution.id)
                .first()
            )
            db.add(
                LogEntry(
                    session_id=session.id,
                    session_instance_id=session.instance_id,
                    task_id=task.id,
                    task_execution_id=task_execution.id,
                    level="ERROR",
                    message="E3 continuation publication failed after retry_pending commit",
                    log_metadata=json.dumps(
                        {
                            "dispatch_kind": "e3_continuation",
                            "continuation_kind": continuation_identity.continuation_kind,
                            "continuation_retry_count": continuation_identity.retry_count,
                            "task_execution_id": continuation_identity.task_execution_id,
                            "error": str(exc),
                        }
                    ),
                )
            )
            db.commit()
            raise
        completed_at = datetime.now(timezone.utc)
        mark_task_attempt_failed(
            task=task,
            session_task_link=session_task_link,
            task_execution=task_execution,
            error_message=f"Task dispatch failed: {str(exc)}",
            completed_at=completed_at,
        )
        mark_session_paused(
            session,
            alert_level="error",
            alert_message=(
                "Task dispatch failed before the worker accepted it: "
                f"{str(exc)[:1000]}"
            ),
        )
        db.add(
            LogEntry(
                session_id=session.id,
                session_instance_id=session.instance_id,
                task_id=task.id,
                task_execution_id=task_execution.id,
                level="ERROR",
                message="Task dispatch failed before worker acceptance",
                log_metadata=json.dumps(
                    {
                        "event_type": "task_dispatch_failed",
                        "task_execution_id": task_execution.id,
                        "queued_event_id": (queued_event or {}).get("event_id"),
                        "error": str(exc),
                    }
                ),
            )
        )
        db.commit()
        raise HTTPException(status_code=503, detail="Task dispatch failed") from exc

    db.add(
        LogEntry(
            session_id=session.id,
            session_instance_id=session.instance_id,
            task_id=task.id,
            task_execution_id=task_execution.id,
            level="INFO",
            message="Queued task %s: %s" % (task.id, task.title),
            log_metadata=json.dumps(
                {
                    "celery_task_id": celery_task_id,
                    "task_execution_id": task_execution.id,
                    "task_workspace": task_workspace["workspace_path"],
                    "plan_position": getattr(task, "plan_position", None),
                    "execution_mode": session.execution_mode,
                    "cleared_saved_plan": should_clear_saved_plan,
                    **(
                        {
                            "dispatch_kind": "e3_continuation",
                            "continuation_kind": continuation_identity.continuation_kind,
                            "continuation_retry_count": continuation_identity.retry_count,
                        }
                        if continuation_identity is not None
                        else {}
                    ),
                }
            ),
        )
    )
    db.commit()

    return {
        "task_id": task.id,
        "task_name": task.title,
        "task_execution_id": task_execution.id,
        "celery_id": celery_task_id,
        "plan_position": getattr(task, "plan_position", None),
        **(
            {
                "dispatch_kind": "e3_continuation",
                "continuation_kind": continuation_identity.continuation_kind,
                "continuation_retry_count": continuation_identity.retry_count,
                "continuation_task_id": continuation_identity.continuation_task_id,
            }
            if continuation_identity is not None
            else {}
        ),
    }


def queue_checkpoint_resume(
    db: Session,
    *,
    session: SessionModel,
    task: Task,
    checkpoint_name: Optional[str],
    timeout_seconds: int = DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Admit and publish the one attempt that continues ``task``.

    The only dispatcher for Resume, Replay and intervention replies. The new
    attempt inherits the paused attempt's workflow, so its budget, deadline and
    acceptance authority are unchanged. The Session generation is rotated to
    fence the revoked Worker. Checks and writes share one write transaction:
    a concurrent request loses cleanly and a refusal changes nothing. Without
    ``checkpoint_name`` the attempt starts again from the saved Plan, if any.
    """
    from app.tasks.worker import execute_orchestration_task

    session_id, task_id = session.id, task.id
    expected = (session.instance_id, session.status)
    # Discards uncommitted caller state and re-reads under the writer lock.
    begin_atomic_claim_transaction(db)
    try:
        if (
            session.instance_id,
            session.status,
        ) != expected or not resolve_session_transition(
            session.status, "resume"
        ).allowed:
            raise HTTPException(
                status_code=409, detail="Session changed while it was being resumed"
            )
        # A paused Session has no live work; an attempt left active is residue.
        reset_active_attempts_for_session_stop(db, session_id=session_id)
        db.flush()
        parent_id = resolve_resume_parent(db, session_id=session_id, task=task)
        with project_execution_serialization_admission(
            db, session_id=session_id, task_id=task_id
        ):
            session_task_link = (
                db.query(SessionTask)
                .filter(
                    SessionTask.session_id == session_id,
                    SessionTask.task_id == task_id,
                )
                .order_by(SessionTask.id.desc())
                .first()
            )
            if session_task_link is None:
                session_task_link = SessionTask(session_id=session_id, task_id=task_id)
                db.add(session_task_link)
            parent = db.get(TaskExecution, parent_id) if parent_id else None
            invocation = (parent.dispatch_invocation if parent else None) or {}
            authority = invocation.get("acceptance_authority") or {}
            # A correction starts from the state its review left. The paused
            # attempt's claim replaced it, except in a Task with a subfolder.
            corrects_review = (
                authority.get("acceptance_mode") == "request_changes"
                and task.workspace_status == "not_created"
            )
            mark_task_attempt_pending(
                task=task,
                session_task_link=session_task_link,
                reset_started_at=True,
                workspace_status="changes_requested" if corrects_review else None,
            )
            task_execution = create_task_execution(
                db, session_id=session_id, task_id=task_id
            )
            session.instance_id = str(uuid.uuid4())
            session.resumed_at = datetime.now(timezone.utc)
            mark_session_running(session)
            if not configure_task_execution_dispatch(
                db,
                task_execution=task_execution,
                session=session,
                task=task,
                dispatch_kind="RETRY" if parent_id else "ROOT",
                parent_task_execution_id=parent_id,
                prompt=(task.description or task.title or "").strip(),
                timeout_seconds=timeout_seconds,
                context=invocation.get("context"),
                planning_backend_override=invocation.get("planning_backend_override"),
                planning_escalation_metadata=invocation.get(
                    "planning_escalation_metadata"
                ),
                resume={"checkpoint_name": checkpoint_name},
                acceptance_authority=invocation.get("acceptance_authority"),
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Task invocation cannot be persisted for safe dispatch replay",
                )
            db.commit()
    except (ProjectExecutionSerializationConflict, WorkflowLifecycleError) as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail=getattr(exc, "reason", None) or str(exc)
        ) from exc
    except Exception:
        db.rollback()
        raise

    celery_task_id = task_execution.dispatch_celery_task_id
    # A broker outage leaves the attempt READY; the reconciler publishes it.
    result = publish_task_execution_dispatch(
        db,
        task_execution.id,
        publisher=publisher_from_task(execute_orchestration_task),
    )
    if result.get("state") == "refused":
        _end_refused_dispatch(
            db,
            session,
            task_execution,
            f"Resume was refused before dispatch: {result.get('reason')}",
            checkpoint_name=checkpoint_name,
        )
        raise HTTPException(status_code=409, detail=result.get("reason"))

    return {
        "task_id": task_id,
        "task_name": task.title,
        "task_execution_id": task_execution.id,
        "celery_id": celery_task_id,
        "resumed_task_execution_id": parent_id,
    }


def _end_refused_dispatch(
    db: Session,
    session: SessionModel,
    task_execution: TaskExecution,
    failure: str,
    **details: Any,
) -> None:
    """Cancel an attempt that never started and tell the user why."""

    now = datetime.now(timezone.utc)
    task_execution.failure_category = "dispatch_failed"
    mark_task_attempt_cancelled(
        task=None,
        session_task_link=None,
        task_execution=task_execution,
        completed_at=now,
    )
    mark_session_paused(
        session, alert_level="error", alert_message=failure[:1000], paused_at=now
    )
    db.add(
        LogEntry(
            session_id=session.id,
            session_instance_id=session.instance_id,
            task_id=task_execution.task_id,
            task_execution_id=task_execution.id,
            level="ERROR",
            message=failure[:1000],
            log_metadata=json.dumps(
                {
                    "event_type": "task_dispatch_failed",
                    "task_execution_id": task_execution.id,
                    **details,
                }
            ),
        )
    )
    db.commit()


def settle_refused_dispatches(db: Session, *, limit: int = 50) -> list[int]:
    """End attempts whose delivery was refused for good.

    A refused dispatch is never published again. Left ``PENDING`` it keeps its
    Session ``running`` and its Project blocked with no work behind it.
    Continuations keep their own recovery owner.
    """

    rows = (
        db.query(TaskExecution, SessionModel)
        .join(SessionModel, SessionModel.id == TaskExecution.session_id)
        .filter(
            TaskExecution.status == TaskStatus.PENDING,
            TaskExecution.dispatch_state == "REFUSED",
            SessionModel.status == "running",
            SessionModel.instance_id == TaskExecution.dispatch_session_instance_id,
        )
        .order_by(TaskExecution.id)
        .limit(limit)
        .all()
    )
    settled: list[int] = []
    for task_execution, session in rows:
        _end_refused_dispatch(
            db,
            session,
            task_execution,
            "Queued work was never started and can no longer be delivered: "
            f"{task_execution.dispatch_refusal_reason or 'dispatch_refused'}",
        )
        close_task_workflow(db, task_execution.id, reason="dispatch_refused")
        settled.append(task_execution.id)
    return settled


def retry_session_with_stronger_planning_lane(
    db: Session,
    session: SessionModel,
    *,
    timeout_seconds: int = DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    from app.services.session.session_inspection_service import (
        get_session_recovery_context_payload,
    )

    secondary = str(settings.AGENT_SECONDARY_BACKEND or "").strip()
    if not secondary:
        raise HTTPException(
            status_code=409,
            detail="AGENT_SECONDARY_BACKEND is not configured.",
        )
    try:
        descriptor = get_backend_descriptor(secondary)
    except UnsupportedAgentBackendError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not descriptor.implemented:
        raise HTTPException(
            status_code=409,
            detail=f"Backend '{descriptor.name}' is registered but not implemented.",
        )
    if not descriptor.capabilities.supports_planning:
        raise HTTPException(
            status_code=409,
            detail=f"Backend '{descriptor.name}' does not support planning.",
        )
    if not descriptor.available:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Backend '{descriptor.name}' is unavailable: "
                + "; ".join(descriptor.health.errors or [descriptor.health.status])
            ),
        )

    recovery = get_session_recovery_context_payload(db, session.id)
    if recovery.get("stop_category") != "model_lane_limitation":
        raise HTTPException(
            status_code=409,
            detail="Session is not stopped on a model-lane limitation.",
        )
    evidence_payload = recovery.get("model_lane_rerun_payload")
    if not isinstance(evidence_payload, dict):
        raise HTTPException(
            status_code=409,
            detail="No bounded model-lane rerun evidence is available.",
        )
    task_id = evidence_payload.get("task_id")
    if not isinstance(task_id, int):
        raise HTTPException(
            status_code=409,
            detail="No failed task id is available for stronger-lane retry.",
        )

    original_lane = {
        "label": recovery.get("model_lane_label"),
        "capability_tier": recovery.get("model_lane_capability_tier"),
        "capability_traits": (
            (getattr(session, "model_lane_metadata", {}) or {}).get("capability_traits")
            if isinstance(getattr(session, "model_lane_metadata", None), dict)
            else {}
        ),
    }
    escalation_lane = {
        "backend": descriptor.name,
        "label": descriptor.display_name,
        "capability_traits": descriptor.to_dict().get("lane_traits", {}),
    }
    evidence_summary = {
        "task_id": task_id,
        "task_title": evidence_payload.get("task_title"),
        "model_lane_limitation": evidence_payload.get("model_lane_limitation"),
        "failure_reason_preview": str(evidence_payload.get("failure_reason") or "")[
            :240
        ],
        "bad_old_text_count": len(evidence_payload.get("bad_old_text") or []),
        "capsule_available": bool(evidence_payload.get("capsule_available")),
        "current_file_evidence_available": bool(
            evidence_payload.get("current_file_evidence_available")
        ),
        "source_mutation_confirmed_absent": bool(
            evidence_payload.get("source_mutation_confirmed_absent")
        ),
    }
    escalation_metadata = {
        "original_lane": original_lane,
        "escalation_lane": escalation_lane,
        "operator_action": "retry_stronger_lane",
        "evidence_payload_summary": evidence_summary,
    }

    session.escalation_backend_id = descriptor.name
    db.add(
        LogEntry(
            session_id=session.id,
            session_instance_id=session.instance_id,
            task_id=task_id,
            level="INFO",
            message="Operator triggered stronger planning lane retry",
            log_metadata=json.dumps(
                {
                    "event_type": EventType.LANE_ESCALATION_TRIGGERED,
                    **escalation_metadata,
                }
            ),
        )
    )

    project = db.query(Project).filter(Project.id == session.project_id).first()
    if project:
        event_project_dir = project_control_state_location(
            resolve_project_workspace_path(project.workspace_path, project.name, db=db),
            project.id,
            db=db,
        )
        try:
            append_orchestration_event(
                project_dir=event_project_dir,
                project_id=project.id,
                session_id=session.id,
                task_id=task_id,
                event_type=EventType.LANE_ESCALATION_TRIGGERED,
                details=escalation_metadata,
            )
        except Exception:
            pass

    db.commit()
    result = queue_task_for_session(
        db,
        session,
        task_id,
        timeout_seconds=timeout_seconds,
        planning_backend_override=descriptor.name,
        planning_escalation_metadata=escalation_metadata,
    )
    result["escalation_backend_id"] = descriptor.name
    result["evidence_payload_summary"] = evidence_summary
    return result


def reopen_failed_ordered_task_if_needed(
    db: Session, session: SessionModel, *, ignore_recovery_budget: bool = False
) -> Optional[Dict[str, Any]]:
    """Reopen the earliest failed/cancelled ordered task when automatic flow is blocked."""
    if session.execution_mode != "automatic" or not session.project_id:
        return None

    task_service = TaskService(db)
    if task_service.get_next_pending_task(session.project_id):
        return None

    retryable_task = (
        db.query(Task)
        .filter(
            Task.project_id == session.project_id,
            # Cancelled without an attempt: the operator withdrew it.
            or_(
                Task.status == TaskStatus.FAILED,
                and_(Task.status == TaskStatus.CANCELLED, Task.executions.any()),
            ),
        )
        .order_by(
            Task.plan_position.asc().nullslast(),
            Task.priority.desc(),
            Task.created_at.asc().nullslast(),
            Task.id.asc(),
        )
        .first()
    )
    if not retryable_task:
        return None

    if _task_failure_requires_operator_review(retryable_task):
        mark_session_paused(
            session,
            alert_level="warning",
            alert_message=(
                "Automatic execution paused because the next failed task needs "
                f"operator review before retry: #{getattr(retryable_task, 'plan_position', None)} "
                f"{retryable_task.title}"
            )[:2000],
        )
        db.commit()
        return None

    prior_recovery_attempts = _count_automatic_recovery_attempts(
        db, session.id, retryable_task.id
    )
    if (
        prior_recovery_attempts >= MAX_AUTOMATIC_TASK_RECOVERY_ATTEMPTS
        and not ignore_recovery_budget
    ):
        mark_session_paused(
            session,
            alert_level="warning",
            alert_message=(
                "Automatic execution paused because the next failed task has "
                "already been retried automatically once and still needs a real fix: "
                f"#{getattr(retryable_task, 'plan_position', None)} {retryable_task.title}"
            )[:2000],
        )
        db.add(
            LogEntry(
                session_id=session.id,
                session_instance_id=session.instance_id,
                task_id=retryable_task.id,
                level="WARN",
                message=(
                    "Skipped automatic retry for failed ordered task because the "
                    "automatic recovery budget was exhausted"
                ),
            )
        )
        db.commit()
        return None

    session_link = (
        db.query(SessionTask)
        .filter(
            SessionTask.session_id == session.id,
            SessionTask.task_id == retryable_task.id,
        )
        .order_by(SessionTask.id.desc())
        .first()
    )
    mark_task_attempt_pending(
        task=retryable_task,
        session_task_link=session_link,
        reset_started_at=True,
        reset_steps=True,
        error_message=None,
    )

    db.add(
        LogEntry(
            session_id=session.id,
            session_instance_id=session.instance_id,
            task_id=retryable_task.id,
            level="INFO",
            message=(
                "Recovered earliest failed/cancelled ordered task for "
                + (
                    "explicit session start retry: "
                    if ignore_recovery_budget
                    else "automatic retry: "
                )
                + f"#{getattr(retryable_task, 'plan_position', None)} {retryable_task.title}"
            ),
            log_metadata=json.dumps(
                {
                    "event_type": "automatic_recovery_attempt",
                    "task_id": retryable_task.id,
                    "ignore_recovery_budget": ignore_recovery_budget,
                }
            ),
        )
    )
    db.commit()

    return {
        "task_id": retryable_task.id,
        "task_name": retryable_task.title,
        "plan_position": getattr(retryable_task, "plan_position", None),
    }


def maybe_queue_next_automatic_task(
    db: Session,
    session: SessionModel,
    timeout_seconds: int = DEFAULT_ORCHESTRATION_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    if session.execution_mode != "automatic" or not session.project_id:
        return None

    running_task = (
        db.query(Task)
        .join(SessionTask, SessionTask.task_id == Task.id)
        .filter(
            SessionTask.session_id == session.id,
            SessionTask.status == TaskStatus.RUNNING,
            Task.status == TaskStatus.RUNNING,
        )
        .first()
    )
    if running_task:
        return None

    task_service = TaskService(db)
    next_task = task_service.get_next_pending_task(
        session.project_id, allow_failed_prior_tasks=True
    )
    if not next_task:
        recovered_task = reopen_failed_ordered_task_if_needed(db, session)
        # The recovery helper deliberately pauses the session when the failed
        # task needs operator review or its automatic retry budget is spent.
        # Do not fall through to the no-work completion branch in either case:
        # a failed task is not proof that the project completed successfully.
        if session.status != "running" or not session.is_active:
            return None
        if recovered_task:
            next_task = task_service.get_next_pending_task(
                session.project_id, allow_failed_prior_tasks=True
            )

    if not next_task:
        pending_blocked_task = (
            db.query(Task)
            .filter(
                Task.project_id == session.project_id, Task.status == TaskStatus.PENDING
            )
            .order_by(
                Task.plan_position.asc().nullslast(),
                Task.priority.desc(),
                Task.created_at.asc().nullslast(),
                Task.id.asc(),
            )
            .first()
        )
        if pending_blocked_task:
            waiting = task_service.waiting_reason(pending_blocked_task)
            if waiting:
                mark_session_paused(
                    session, alert_level="warning", alert_message=waiting
                )
        else:
            mark_session_completed(session, completed_at=datetime.now(timezone.utc))
        db.commit()
        return None

    return queue_task_for_session(
        db=db,
        session=session,
        task_id=next_task.id,
        timeout_seconds=timeout_seconds,
    )


def revoke_session_celery_tasks(
    db: Session, session_id: int, terminate: bool = True
) -> List[str]:
    """Revoke all known Celery tasks for a session."""
    from app.celery_app import celery_app

    revoked_ids: List[str] = []
    for celery_task_id in get_session_celery_task_ids(db, session_id):
        celery_app.control.revoke(
            celery_task_id,
            terminate=terminate,
            signal="SIGTERM",
        )
        revoked_ids.append(celery_task_id)
    return revoked_ids
