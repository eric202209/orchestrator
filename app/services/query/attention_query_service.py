"""Reusable queries for operator attention state.

Single owner for all "what needs operator action" business rules.
Dashboard, Session pages, and future surfaces all call this service.
"""

from __future__ import annotations

from typing import Any, Dict, List

from sqlalchemy import and_, exists, func, or_
from sqlalchemy.orm import Session as DbSession, aliased

from app.models import (
    InterventionRequest,
    Project,
    Session as SessionModel,
    Task,
    TaskExecution,
    TaskStatus,
)
from app.services.auth.authorization import project_access_filter
from app.services.tasks.attempt_facts import MANUAL_STOP


def session_needs_attention():
    """SQL condition: only the user can move this Session forward.

    It waits for an answer, or work in it failed or was interrupted and is
    still unresolved. That is resolved once its Task was tried again, finished
    or cancelled. The Session's own status cannot tell: a failure can leave it
    failed, paused or stopped, and a user's Stop leaves it stopped as well.
    """

    newer = aliased(TaskExecution)
    later_here = aliased(TaskExecution)
    # A crash or restart ends the attempt and leaves its Task waiting. A user's
    # Stop is recorded as such. A user's Pause ended the last attempt of the
    # paused Session only; earlier interrupted work in it still counts.
    interrupted = and_(
        TaskExecution.status == TaskStatus.CANCELLED,
        TaskExecution.failure_category.is_distinct_from(MANUAL_STOP),
        or_(
            SessionModel.status != "paused",
            exists()
            .where(
                later_here.session_id == TaskExecution.session_id,
                later_here.id > TaskExecution.id,
            )
            .correlate(TaskExecution),
        ),
    )
    unresolved_work = (
        exists()
        .where(
            TaskExecution.session_id == SessionModel.id,
            or_(TaskExecution.status == TaskStatus.FAILED, interrupted),
            Task.id == TaskExecution.task_id,
            Task.status.notin_([TaskStatus.DONE, TaskStatus.CANCELLED]),
            ~exists()
            .where(
                newer.task_id == TaskExecution.task_id,
                newer.id > TaskExecution.id,
            )
            .correlate(TaskExecution),
        )
        .correlate(SessionModel)
    )
    failed_before_any_attempt = and_(
        SessionModel.status == "failed",
        ~exists()
        .where(TaskExecution.session_id == SessionModel.id)
        .correlate(SessionModel),
    )
    return or_(
        SessionModel.status == "awaiting_input",
        and_(SessionModel.status != "running", unresolved_work),
        failed_before_any_attempt,
    )


class AttentionQueryService:
    def __init__(self, db: DbSession, *, project_scope=None) -> None:
        """``project_scope`` replaces the user's visibility rule for a caller
        that has no user, such as the shared mobile key."""
        self.db = db
        self._project_scope = project_scope

    def _visible_projects(self, current_user):
        if self._project_scope is not None:
            return self._project_scope
        return project_access_filter(self.db, current_user)

    # ------------------------------------------------------------------
    # Pending interventions
    # ------------------------------------------------------------------

    def get_pending_interventions(self, current_user) -> List[Dict[str, Any]]:
        """All pending intervention requests for sessions accessible to user.

        Includes project_name so callers don't need a separate projectMap fetch.
        """
        rows = (
            self.db.query(InterventionRequest, Project)
            .join(SessionModel, SessionModel.id == InterventionRequest.session_id)
            .join(Project, Project.id == SessionModel.project_id)
            .filter(
                InterventionRequest.status == "pending",
                SessionModel.deleted_at.is_(None),
                Project.deleted_at.is_(None),
                Project.retired_at.is_(None),
                self._visible_projects(current_user),
            )
            .order_by(InterventionRequest.created_at.asc())
            .all()
        )
        return [
            {
                "id": req.id,
                "session_id": req.session_id,
                "task_id": req.task_id,
                "project_id": req.project_id,
                "project_name": project.name,
                "intervention_type": req.intervention_type,
                "initiated_by": req.initiated_by,
                "prompt": req.prompt,
                "status": req.status,
                "created_at": req.created_at.isoformat() if req.created_at else None,
                "expires_at": req.expires_at.isoformat() if req.expires_at else None,
            }
            for req, project in rows
        ]

    # ------------------------------------------------------------------
    # Sessions needing attention
    # ------------------------------------------------------------------

    def get_sessions_needing_attention_count(self, current_user) -> int:
        """Count of non-deleted sessions that need the user."""
        return (
            self.db.query(SessionModel)
            .join(Project, Project.id == SessionModel.project_id)
            .filter(
                SessionModel.deleted_at.is_(None),
                Project.deleted_at.is_(None),
                Project.retired_at.is_(None),
                session_needs_attention(),
                self._visible_projects(current_user),
            )
            .count()
        )

    # ------------------------------------------------------------------
    # Review queue
    # ------------------------------------------------------------------

    def get_review_queue_count(self, current_user) -> int:
        """Count of tasks with workspace_status == 'ready'."""
        return (
            self.db.query(Task)
            .join(Project, Project.id == Task.project_id)
            .filter(
                Project.deleted_at.is_(None),
                Project.retired_at.is_(None),
                Task.workspace_status == "ready",
                self._visible_projects(current_user),
            )
            .count()
        )

    # ------------------------------------------------------------------
    # System overview counts
    # ------------------------------------------------------------------

    def get_running_sessions_count(self, current_user) -> int:
        """Count of non-deleted sessions currently in running or awaiting_input status.

        Deliberately excludes "paused": a paused session is not running (it is
        either genuinely suspended or, for a planning-repair-exhaustion
        failure, a terminal failure mislabeled "paused" -- see
        docs/roadmap/done/phase18/phase18l-r-runtime-verification-report.md,
        "Planning-Failure Lifecycle Asymmetry"). Counting it here previously
        made the dashboard's running-session count disagree with the Sessions
        page, which does not treat "paused" as running.
        """
        return (
            self.db.query(SessionModel)
            .join(Project, Project.id == SessionModel.project_id)
            .filter(
                SessionModel.deleted_at.is_(None),
                Project.deleted_at.is_(None),
                Project.retired_at.is_(None),
                SessionModel.status.in_(("running", "awaiting_input")),
                self._visible_projects(current_user),
            )
            .count()
        )

    def get_total_active_sessions_count(self, current_user) -> int:
        """Count of non-deleted sessions that are active (is_active=True)."""
        return (
            self.db.query(SessionModel)
            .join(Project, Project.id == SessionModel.project_id)
            .filter(
                SessionModel.deleted_at.is_(None),
                Project.deleted_at.is_(None),
                Project.retired_at.is_(None),
                SessionModel.is_active.is_(True),
                self._visible_projects(current_user),
            )
            .count()
        )

    def get_total_projects_count(self, current_user) -> int:
        """Count of non-deleted projects accessible to user."""
        return (
            self.db.query(Project)
            .filter(
                Project.deleted_at.is_(None),
                Project.retired_at.is_(None),
                self._visible_projects(current_user),
            )
            .count()
        )

    def get_task_status_counts(self, current_user) -> Dict[str, int]:
        """Count of tasks in accessible projects by status value."""
        rows = (
            self.db.query(Task.status, func.count(Task.id))
            .join(Project, Project.id == Task.project_id)
            .filter(
                Project.deleted_at.is_(None),
                Project.retired_at.is_(None),
                self._visible_projects(current_user),
            )
            .group_by(Task.status)
            .all()
        )
        return {status.value: count for status, count in rows}

    def get_task_status_counts_by_project(
        self, current_user
    ) -> Dict[int, Dict[str, int]]:
        """Like ``get_task_status_counts``, for each project that has tasks."""
        rows = (
            self.db.query(Task.project_id, Task.status, func.count(Task.id))
            .join(Project, Project.id == Task.project_id)
            .filter(
                Project.deleted_at.is_(None),
                Project.retired_at.is_(None),
                self._visible_projects(current_user),
            )
            .group_by(Task.project_id, Task.status)
            .all()
        )
        counts: Dict[int, Dict[str, int]] = {}
        for project_id, status, count in rows:
            counts.setdefault(project_id, {})[status.value] = count
        return counts

    def get_task_status_counts_of_project(self, project_id: int) -> Dict[str, int]:
        """The same counts for one project the caller was authorized for."""
        rows = (
            self.db.query(Task.status, func.count(Task.id))
            .filter(Task.project_id == project_id)
            .group_by(Task.status)
            .all()
        )
        return {status.value: count for status, count in rows}

    def get_active_sessions_by_project(self, current_user) -> Dict[int, int]:
        """Count of active sessions for each project that has one."""
        rows = (
            self.db.query(SessionModel.project_id, func.count(SessionModel.id))
            .join(Project, Project.id == SessionModel.project_id)
            .filter(
                SessionModel.deleted_at.is_(None),
                Project.deleted_at.is_(None),
                Project.retired_at.is_(None),
                SessionModel.is_active.is_(True),
                self._visible_projects(current_user),
            )
            .group_by(SessionModel.project_id)
            .all()
        )
        return {project_id: count for project_id, count in rows}

    def get_total_tasks_count(self, current_user) -> int:
        """Count of all tasks in accessible projects."""
        return sum(self.get_task_status_counts(current_user).values())

    def get_completed_tasks_count(self, current_user) -> int:
        """Count of tasks with status='done'."""
        return self.get_task_status_counts(current_user).get("done", 0)
