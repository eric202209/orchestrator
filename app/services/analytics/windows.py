"""The time windows that all analytics services report."""

from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional

from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session as DbSession

from app.models import TaskExecution

WINDOW_DAYS: Dict[str, Optional[int]] = {"7d": 7, "30d": 30, "all_time": None}


def window_starts(now: datetime) -> Dict[str, Optional[datetime]]:
    return {
        label: now - timedelta(days=days) if days is not None else None
        for label, days in WINDOW_DAYS.items()
    }


def windowed_response(
    now: datetime, compute: Callable[[str, Optional[datetime]], Dict[str, Any]]
) -> Dict[str, Any]:
    """Call compute(label, since) for each window and add the common fields."""
    return {
        "windows": {
            label: compute(label, since) for label, since in window_starts(now).items()
        },
        "generated_at": now.isoformat(),
        "metrics_version": 1,
    }


def failure_category_distribution(
    db: DbSession, since: Optional[datetime]
) -> Dict[str, int]:
    q = (
        db.query(
            TaskExecution.failure_category,
            sa_func.count(TaskExecution.id).label("cnt"),
        )
        .filter(TaskExecution.failure_category.isnot(None))
        .group_by(TaskExecution.failure_category)
        .order_by(sa_func.count(TaskExecution.id).desc())
    )
    if since is not None:
        q = q.filter(TaskExecution.created_at >= since)
    return {row.failure_category: row.cnt for row in q.all()}
