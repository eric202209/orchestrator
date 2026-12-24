"""Project Log API Endpoints

Log streaming with project-level filtering.
Supports showing logs from all sessions within a project.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from typing import Optional, AsyncGenerator
import json
from app.database import get_db
from app.dependencies import accessible_project
from app.models import Project
from app.services.observability.log_stream import LogStreamService

router = APIRouter()


@router.get("/logs")
def get_project_logs(
    project: Project = Depends(accessible_project),
    db: Session = Depends(get_db),
    limit: int = Query(100, ge=1, le=1000),
    level: Optional[str] = None,
    search: Optional[str] = None,
):
    """
    Get logs for all sessions in a project

    Args:
        project: Project the user may access
        limit: Maximum logs to return
        level: Optional log level filter
        search: Optional text search in log messages

    Returns:
        List of log entries from all sessions in the project
    """
    # Create log service instance
    log_service = LogStreamService(db)

    # Get summary
    summary = log_service.get_project_logs_summary(project.id)

    # Get logs using service
    logs = list(
        log_service.stream_logs(
            project_id=project.id,
            limit=limit,
            level=level,
            search=search,
        )
    )

    return {
        "project_id": project.id,
        "project_name": project.name,
        "total_logs": summary["total_logs"],
        "returned_logs": len(logs),
        "by_level": summary["by_level"],
        "logs": logs,
    }


@router.get("/logs/stream")
async def stream_project_logs(
    project: Project = Depends(accessible_project),
    db: Session = Depends(get_db),
    limit: int = Query(100, ge=1, le=1000),
    follow: bool = Query(False, description="Continue streaming logs"),
    since: Optional[str] = None,
):
    """
    Stream logs for a project (for SSE)

    Args:
        project: Project the user may access
        limit: Maximum logs to return
        follow: Continue streaming new logs
        since: Only return logs after this timestamp (ISO format)

    Returns:
        Streaming response of log entries
    """
    # Parse since timestamp
    from datetime import datetime

    since_dt = None
    if since:
        try:
            since_dt = datetime.fromisoformat(since)
        except ValueError:
            raise HTTPException(
                status_code=400, detail="Invalid since timestamp format"
            )

    async def log_generator() -> AsyncGenerator[str, None]:
        """Generate log entries as JSON lines"""
        log_service = LogStreamService(db)

        try:
            for log in log_service.stream_logs(
                project_id=project.id,
                limit=limit,
                follow=follow,
                since=since_dt,
            ):
                yield json.dumps(log) + "\n"
        finally:
            db.close()

    return StreamingResponse(
        log_generator(),
        media_type="application/x-ndjson",
    )


@router.get("/logs/summary")
def get_project_logs_summary(
    project: Project = Depends(accessible_project), db: Session = Depends(get_db)
):
    """
    Get summary statistics for a project's logs

    Args:
        project: Project the user may access

    Returns:
        Summary statistics
    """
    log_service = LogStreamService(db)
    summary = log_service.get_project_logs_summary(project.id)
    summary["project_id"] = project.id
    summary["project_name"] = project.name

    return summary
