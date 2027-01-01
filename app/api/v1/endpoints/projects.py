"""Projects API endpoints"""

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import false, or_, update
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from typing import List, Optional
from datetime import datetime, timedelta, timezone
from app.schemas.pagination import paginate
from app.database import get_db
from app.models import (
    Project,
    Session as SessionModel,
    LogEntry,
    Task,
    SessionTask,
    Plan,
    PlanningArtifact,
    PlanningMessage,
    PlanningSession,
    PermissionRequest,
    SessionState,
    ConversationHistory,
    TaskCheckpoint,
)
from app.schemas import ProjectCreate, ProjectUpdate, ProjectResponse
from app.services.workspace.project_isolation_service import (
    validate_project_workspace_path,
    resolve_project_workspace_path,
)
from app.services.workspace.checkpoint_service import CheckpointService
from app.services.project.name_formatter import humanize_display_name
from app.services.tasks.service import TaskService
from app.services.tasks.task_deletion import (
    delete_task_owned_graph,
    require_safe_task_deletion,
)
from app.services.execution.workflow_lifecycle import (
    RETAINED_EXECUTION_EVIDENCE_CONFLICT,
    RetainedExecutionEvidenceConflict,
    retained_execution_evidence_exists,
)
from app.services.orchestration.validation.path_authority import PathAuthorityError
from app.services.workspace.project_mutation_lock import ProjectMutationLockError
from app.config import settings
from app.dev_api_only import validate_api_only_project_path
from app.dependencies import get_current_active_user
from app.services.auth.authorization import get_project_for_user, project_access_filter
from app.services.workspace.workspace_admission import (
    WorkspaceAdmissionError,
    admit_dogfood_workspace,
)
from app.services.project.lifecycle import is_project_retired

router = APIRouter()


def _cleanup_checkpoint_artifacts(checkpoint_service, session_ids: list[int]):
    """Clean checkpoint files after commit and return any retryable failures."""

    pending: dict[int, list[str]] = {}
    for session_id in session_ids:
        try:
            checkpoint_service.delete_all_checkpoints(session_id)
            verify_cleanup = getattr(
                checkpoint_service, "checkpoint_artifacts_remaining", None
            )
            remaining = verify_cleanup(session_id) if callable(verify_cleanup) else []
            if remaining:
                pending[session_id] = remaining
        except Exception as exc:
            failures = [f"checkpoint cleanup failed: {exc}"]
            verify_cleanup = getattr(
                checkpoint_service, "checkpoint_artifacts_remaining", None
            )
            if callable(verify_cleanup):
                try:
                    failures.extend(verify_cleanup(session_id))
                except Exception as verify_exc:
                    failures.append(f"checkpoint verification failed: {verify_exc}")
            pending[session_id] = failures
    try:
        cleanup_result = checkpoint_service.cleanup_orphaned_checkpoints()
        if cleanup_result.get("error"):
            pending[-1] = [cleanup_result["error"]]
    except Exception as exc:
        pending[-1] = [f"orphan checkpoint cleanup failed: {exc}"]

    return pending


class WorkspaceCleanupRequest(BaseModel):
    dry_run: bool = True
    include_ready: bool = False
    include_changes_requested: bool = False
    include_blocked: bool = True


class WorkspaceArchiveRestoreRequest(BaseModel):
    task_id: int
    archive_path: str


def _assert_unique_resolved_workspace(
    db: Session,
    *,
    workspace_path: str,
    project_name: str,
    exclude_project_id: Optional[int] = None,
) -> None:
    """Refuse a workspace that is, contains or lies inside another project's.

    A project that keeps its current folder is not in conflict. The refusal does
    not say which project or folder is affected: it may not be the caller's.
    """

    target_root = resolve_project_workspace_path(workspace_path, project_name, db=db)
    active_projects = (
        db.query(Project)
        .filter(Project.deleted_at.is_(None), Project.retired_at.is_(None))
        .all()
    )
    roots = {
        existing.id: resolve_project_workspace_path(
            existing.workspace_path, existing.name, db=db
        )
        for existing in active_projects
    }
    if roots.pop(exclude_project_id, None) == target_root:
        return
    if any(
        root.is_relative_to(target_root) or target_root.is_relative_to(root)
        for root in roots.values()
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Another active project already uses workspace files in, above or "
                "below this folder; choose a distinct project workspace."
            ),
        )


@router.post(
    "/projects", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED
)
def create_project(
    project: ProjectCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Create a new project"""
    project_data = project.model_dump()
    project_data["name"] = humanize_display_name(project_data.get("name", ""))
    project_data["workspace_path"] = validate_project_workspace_path(
        project.workspace_path, project_data["name"], db=db
    )
    validate_api_only_project_path(
        project_data["workspace_path"], project_data["name"], db
    )
    _assert_unique_resolved_workspace(
        db,
        workspace_path=project_data["workspace_path"],
        project_name=project_data["name"],
    )
    project_data["user_id"] = current_user.id
    db_project = Project(**project_data)
    db.add(db_project)
    db.commit()
    db.refresh(db_project)
    TaskService(db).ensure_project_gitignore_guard(db_project)
    return db_project


_PROJECT_ORDER_COLUMNS = {
    "created_at": Project.created_at,
    "updated_at": Project.updated_at,
    "name": Project.name,
}


@router.get("/projects")
def get_projects(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
    # Legacy
    skip: int = 0,
    limit: int = 100,
    # Paginated mode
    page: Optional[int] = None,
    per_page: int = 25,
    # Filters
    search: Optional[str] = None,
    # Ordering
    order_by: str = "created_at",
    order_dir: str = "desc",
):
    """Get all active (non-deleted) projects.

    Legacy mode (no page): returns List[ProjectResponse] with skip/limit.
    Paginated mode (page param): returns Page[ProjectResponse].
    """
    if page is not None and page < 1:
        raise HTTPException(status_code=422, detail="page must be >= 1")
    if per_page < 1 or per_page > 200:
        raise HTTPException(
            status_code=422, detail="per_page must be between 1 and 200"
        )

    query = db.query(Project).filter(
        Project.deleted_at.is_(None),
        Project.retired_at.is_(None),
        project_access_filter(db, current_user),
    )
    if search:
        query = query.filter(
            or_(
                *(
                    column.icontains(search, autoescape=True)
                    for column in (
                        Project.name,
                        Project.description,
                        Project.branch,
                        Project.github_url,
                    )
                )
            )
        )

    col = _PROJECT_ORDER_COLUMNS.get(order_by, Project.created_at)
    if order_dir.lower() == "asc":
        query = query.order_by(col.asc().nullslast())
    else:
        query = query.order_by(col.desc().nullslast())

    from app.schemas import ProjectResponse as _ProjectResponse

    if page is None:
        projects = query.offset(skip).limit(limit).all()
        return [_ProjectResponse.model_validate(p) for p in projects]

    page_data = paginate(query, page, per_page)

    page_data["items"] = [
        _ProjectResponse.model_validate(p) for p in page_data["items"]
    ]
    return page_data


@router.delete("/projects/purge-soft-deleted")
def purge_soft_deleted_projects(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """
    Permanently delete all soft-deleted projects older than retention period.

    This endpoint is typically called by a scheduled task (Celery beat)
    to clean up old soft-deleted data and prevent database bloat.
    """
    from app.models import (
        ExecutionFailureSummary,
        HumanGuidance,
        HumanGuidanceRevision,
        HumanGuidanceUsage,
        InterventionRequest,
        KnowledgeUsageLog,
    )

    cutoff_date = datetime.now(timezone.utc) - timedelta(
        days=settings.SOFT_DELETE_RETENTION_DAYS
    )

    # Find soft-deleted projects older than retention period
    old_deleted_projects = (
        db.query(Project)
        .filter(Project.deleted_at.isnot(None))
        .filter(Project.deleted_at < cutoff_date)
        .filter(project_access_filter(db, current_user))
        .all()
    )

    if not old_deleted_projects:
        return {"message": "No projects to purge", "purged_count": 0}

    project_ids = [project.id for project in old_deleted_projects]
    db.execute(
        update(Project)
        .where(Project.id.in_(project_ids))
        .values(id=Project.id, updated_at=Project.updated_at)
        .execution_options(synchronize_session=False)
    )
    session_ids_by_project: dict[int, list[int]] = {
        project_id: [] for project_id in project_ids
    }
    task_ids_by_project: dict[int, list[int]] = {
        project_id: [] for project_id in project_ids
    }
    planning_session_ids_by_project: dict[int, list[int]] = {
        project_id: [] for project_id in project_ids
    }

    for project_id, session_id in (
        db.query(SessionModel.project_id, SessionModel.id)
        .filter(SessionModel.project_id.in_(project_ids))
        .all()
    ):
        session_ids_by_project.setdefault(project_id, []).append(session_id)

    for project_id, task_id in (
        db.query(Task.project_id, Task.id)
        .filter(Task.project_id.in_(project_ids))
        .all()
    ):
        task_ids_by_project.setdefault(project_id, []).append(task_id)

    for project_id, planning_session_id in (
        db.query(PlanningSession.project_id, PlanningSession.id)
        .filter(PlanningSession.project_id.in_(project_ids))
        .all()
    ):
        planning_session_ids_by_project.setdefault(project_id, []).append(
            planning_session_id
        )

    purged_count = 0
    if retained_execution_evidence_exists(db, project_ids=project_ids):
        raise HTTPException(
            status_code=409,
            detail={
                "code": RETAINED_EXECUTION_EVIDENCE_CONFLICT,
                "message": "One or more projects are retained by execution evidence.",
            },
        )

    try:
        require_safe_task_deletion(
            db, [tid for ids in task_ids_by_project.values() for tid in ids]
        )
        checkpoint_service = CheckpointService(db)
        for project_id in project_ids:
            session_ids = session_ids_by_project.get(project_id, [])
            task_ids = task_ids_by_project.get(project_id, [])
            planning_session_ids = planning_session_ids_by_project.get(project_id, [])

            if session_ids:
                db.query(LogEntry).filter(LogEntry.session_id.in_(session_ids)).delete(
                    synchronize_session=False
                )
                db.query(SessionState).filter(
                    SessionState.session_id.in_(session_ids)
                ).delete(synchronize_session=False)
                db.query(ConversationHistory).filter(
                    ConversationHistory.session_id.in_(session_ids)
                ).delete(synchronize_session=False)

            if task_ids:
                db.query(LogEntry).filter(LogEntry.task_id.in_(task_ids)).delete(
                    synchronize_session=False
                )

            if session_ids or task_ids:
                db.query(TaskCheckpoint).filter(
                    or_(
                        (
                            TaskCheckpoint.session_id.in_(session_ids)
                            if session_ids
                            else false()
                        ),
                        TaskCheckpoint.task_id.in_(task_ids) if task_ids else false(),
                    )
                ).delete(synchronize_session=False)

            if planning_session_ids:
                # Invalidate every async planning owner before deleting rows.
                # Generation + owner-token checks make any late worker write a
                # stale_owner no-op even when a SQLite ID is reused later.
                db.query(PlanningSession).filter(
                    PlanningSession.id.in_(planning_session_ids)
                ).update(
                    {
                        "processing_token": None,
                        "processing_started_at": None,
                        "processing_task_id": None,
                    },
                    synchronize_session=False,
                )
                db.query(PlanningMessage).filter(
                    PlanningMessage.planning_session_id.in_(planning_session_ids)
                ).delete(synchronize_session=False)
                db.query(PlanningArtifact).filter(
                    PlanningArtifact.planning_session_id.in_(planning_session_ids)
                ).delete(synchronize_session=False)
                db.query(PlanningSession).filter(
                    PlanningSession.id.in_(planning_session_ids)
                ).delete(synchronize_session=False)

            if task_ids:
                delete_task_owned_graph(db, task_ids)

            if session_ids:
                db.query(InterventionRequest).filter(
                    InterventionRequest.session_id.in_(session_ids)
                ).delete(synchronize_session=False)
                db.query(ExecutionFailureSummary).filter(
                    ExecutionFailureSummary.session_id.in_(session_ids)
                ).delete(synchronize_session=False)
                db.query(HumanGuidanceUsage).filter(
                    HumanGuidanceUsage.session_id.in_(session_ids)
                ).delete(synchronize_session=False)
                db.query(KnowledgeUsageLog).filter(
                    KnowledgeUsageLog.session_id.in_(session_ids)
                ).delete(synchronize_session=False)
                db.query(SessionTask).filter(
                    SessionTask.session_id.in_(session_ids)
                ).delete(synchronize_session=False)
                db.query(SessionModel).filter(SessionModel.id.in_(session_ids)).delete(
                    synchronize_session=False
                )

            guidance_ids = [
                guidance_id
                for (guidance_id,) in db.query(HumanGuidance.id)
                .filter(HumanGuidance.project_id == project_id)
                .all()
            ]
            if guidance_ids:
                db.query(HumanGuidanceRevision).filter(
                    HumanGuidanceRevision.guidance_id.in_(guidance_ids)
                ).delete(synchronize_session=False)
            db.query(HumanGuidanceUsage).filter(
                HumanGuidanceUsage.task_id.in_(task_ids or [-1])
            ).delete(synchronize_session=False)
            db.query(KnowledgeUsageLog).filter(
                KnowledgeUsageLog.task_id.in_(task_ids or [-1])
            ).delete(synchronize_session=False)
            db.query(HumanGuidance).filter(
                HumanGuidance.project_id == project_id
            ).delete(synchronize_session=False)

            db.query(Plan).filter(Plan.project_id == project_id).delete(
                synchronize_session=False
            )

            db.query(PermissionRequest).filter(
                PermissionRequest.project_id == project_id
            ).delete(synchronize_session=False)

            db.query(Project).filter(Project.id == project_id).delete(
                synchronize_session=False
            )
            purged_count += 1

        db.commit()
    except RetainedExecutionEvidenceConflict as exc:
        db.rollback()
        if retained_execution_evidence_exists(db, project_ids=project_ids):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": RETAINED_EXECUTION_EVIDENCE_CONFLICT,
                    "message": "One or more projects are retained by execution evidence.",
                },
            ) from exc
        raise
    except IntegrityError as exc:
        db.rollback()
        if retained_execution_evidence_exists(db, project_ids=project_ids):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": RETAINED_EXECUTION_EVIDENCE_CONFLICT,
                    "message": "One or more projects are retained by execution evidence.",
                },
            ) from exc
        raise
    except Exception:
        db.rollback()
        raise

    cleanup_pending = _cleanup_checkpoint_artifacts(
        checkpoint_service,
        sorted(
            session_id
            for session_ids in session_ids_by_project.values()
            for session_id in session_ids
        ),
    )
    db.commit()
    if cleanup_pending:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "CHECKPOINT_CLEANUP_PENDING",
                "sessions": cleanup_pending,
            },
        )

    return {
        "message": f"Purged {purged_count} soft-deleted projects permanently",
        "purged_count": purged_count,
        "retention_days": settings.SOFT_DELETE_RETENTION_DAYS,
    }


@router.get("/projects/{project_id}", response_model=ProjectResponse)
def get_project(
    project_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Get a specific project"""
    return get_project_for_user(db, project_id, current_user)


@router.get("/projects/{project_id}/dogfood-admission")
def check_dogfood_workspace_admission(
    project_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Read-only dogfood workspace admission check; never repairs or mutates."""

    project = get_project_for_user(db, project_id, current_user)
    try:
        admitted = admit_dogfood_workspace(db, project)
    except WorkspaceAdmissionError as exc:
        raise HTTPException(status_code=409, detail=exc.payload()) from exc
    return {"status": "admitted", **admitted.__dict__}


class ProjectRetirementRequest(BaseModel):
    reason: str = "legacy_duplicate_workspace_owner"


@router.post("/projects/{project_id}/retire", response_model=ProjectResponse)
def retire_project(
    project_id: int,
    payload: Optional[ProjectRetirementRequest] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Retire a Project from runtime ownership without deleting its history."""

    project = get_project_for_user(db, project_id, current_user)
    if is_project_retired(project):
        return project
    project.retired_at = datetime.now(timezone.utc)
    project.retirement_reason = (
        payload.reason.strip() if payload else ""
    ) or "operator_retired"
    project.retired_by_user_id = current_user.id
    db.commit()
    db.refresh(project)
    return project


@router.post("/projects/{project_id}/baseline/rebuild")
def rebuild_project_baseline(
    project_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Rebuild the canonical project baseline from promoted task workspaces."""
    project = get_project_for_user(db, project_id, current_user)

    try:
        result = TaskService(db).rebuild_project_baseline(project)
    except (ProjectMutationLockError, PathAuthorityError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "project_id": project.id,
        "project_name": project.name,
        **result,
    }


@router.post("/projects/{project_id}/workspace-cleanup")
def cleanup_project_task_workspaces(
    project_id: int,
    payload: WorkspaceCleanupRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Preview or delete retained disposable task workspace folders."""
    project = get_project_for_user(db, project_id, current_user)

    result = TaskService(db).cleanup_retained_task_workspaces(
        project,
        dry_run=payload.dry_run,
        include_ready=payload.include_ready,
        include_changes_requested=payload.include_changes_requested,
        include_blocked=payload.include_blocked,
    )
    return {
        "project_id": project.id,
        "project_name": project.name,
        **result,
    }


@router.post("/projects/{project_id}/workspace-archive/restore")
def restore_project_task_workspace_archive(
    project_id: int,
    payload: WorkspaceArchiveRestoreRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Restore an archived task workspace after operator review."""
    project = get_project_for_user(db, project_id, current_user)
    task = (
        db.query(Task)
        .filter(Task.id == payload.task_id, Task.project_id == project.id)
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    try:
        result = TaskService(db).restore_archived_task_workspace(
            project,
            task,
            archive_path=payload.archive_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "project_id": project.id,
        "project_name": project.name,
        **result,
    }


@router.put("/projects/{project_id}", response_model=ProjectResponse)
def update_project(
    project_id: int,
    project_update: ProjectUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Update a project"""
    db_project = get_project_for_user(db, project_id, current_user)

    update_data = project_update.model_dump(exclude_unset=True)
    if "name" in update_data and update_data["name"] is not None:
        update_data["name"] = humanize_display_name(update_data["name"])
    if "workspace_path" in update_data or "name" in update_data:
        update_data["workspace_path"] = validate_project_workspace_path(
            update_data.get("workspace_path", db_project.workspace_path),
            update_data.get("name", db_project.name),
            db=db,
        )
        validate_api_only_project_path(
            update_data["workspace_path"], update_data.get("name", db_project.name), db
        )
        _assert_unique_resolved_workspace(
            db,
            workspace_path=update_data["workspace_path"],
            project_name=update_data.get("name", db_project.name),
            exclude_project_id=db_project.id,
        )
    for field, value in update_data.items():
        setattr(db_project, field, value)

    db.commit()
    db.refresh(db_project)
    TaskService(db).ensure_project_gitignore_guard(db_project)
    return db_project


@router.delete("/projects/{project_id}")
def delete_project(
    project_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_active_user),
):
    """Delete a project (soft delete to prevent ID reuse issues)"""
    from app.models import TaskCheckpoint

    db_project = get_project_for_user(db, project_id, current_user)
    db.execute(
        update(Project)
        .where(Project.id == project_id)
        .values(id=Project.id, updated_at=Project.updated_at)
        .execution_options(synchronize_session=False)
    )

    session_ids = [
        session_id
        for (session_id,) in db.query(SessionModel.id)
        .filter(SessionModel.project_id == project_id)
        .all()
    ]
    task_ids = [
        task_id
        for (task_id,) in db.query(Task.id).filter(Task.project_id == project_id).all()
    ]

    if retained_execution_evidence_exists(db, project_ids=[project_id]):
        raise HTTPException(
            status_code=409,
            detail={
                "code": RETAINED_EXECUTION_EVIDENCE_CONFLICT,
                "message": "Project is retained by execution evidence and cannot be deleted.",
            },
        )

    checkpoint_service = CheckpointService(db)
    try:
        require_safe_task_deletion(db, task_ids)
        # Soft delete: mark as deleted instead of hard delete. This preserves
        # the Session rows and their generation history.
        deleted_at = datetime.now(timezone.utc)
        db_project.deleted_at = deleted_at
        db.query(SessionModel).filter(SessionModel.project_id == project_id).update(
            {
                "deleted_at": deleted_at,
                "is_active": False,
                "status": "deleted",
            }
        )

        db.query(PlanningSession).filter(
            PlanningSession.project_id == project_id
        ).update(
            {
                "status": "cancelled",
                "current_prompt_id": None,
                "processing_token": None,
                "processing_started_at": None,
                "updated_at": deleted_at,
            },
            synchronize_session=False,
        )

        if session_ids:
            db.query(LogEntry).filter(LogEntry.session_id.in_(session_ids)).delete(
                synchronize_session=False
            )
            db.query(SessionTask).filter(
                SessionTask.session_id.in_(session_ids)
            ).delete(synchronize_session=False)
            db.query(TaskCheckpoint).filter(
                TaskCheckpoint.session_id.in_(session_ids)
            ).delete(synchronize_session=False)

        if task_ids:
            delete_task_owned_graph(db, task_ids)

        db.commit()
    except RetainedExecutionEvidenceConflict as exc:
        db.rollback()
        if retained_execution_evidence_exists(db, project_ids=[project_id]):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": RETAINED_EXECUTION_EVIDENCE_CONFLICT,
                    "message": "Project is retained by execution evidence and cannot be deleted.",
                },
            ) from exc
        raise
    except IntegrityError as exc:
        db.rollback()
        if retained_execution_evidence_exists(db, project_ids=[project_id]):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": RETAINED_EXECUTION_EVIDENCE_CONFLICT,
                    "message": "Project is retained by execution evidence and cannot be deleted.",
                },
            ) from exc
        raise
    except Exception:
        db.rollback()
        raise

    cleanup_pending = _cleanup_checkpoint_artifacts(checkpoint_service, session_ids)
    db.commit()
    if cleanup_pending:
        raise HTTPException(
            status_code=503,
            detail={"code": "CHECKPOINT_CLEANUP_PENDING", "sessions": cleanup_pending},
        )
    return {"message": "Project and associated artifacts deleted successfully"}
