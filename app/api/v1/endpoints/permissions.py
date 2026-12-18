"""Permission API endpoints: authorized inspection only.

P50-CORE-20 retired the HTTP routes that created, approved, denied and
expired PermissionRequest records. No execution admission or publication
consumes an approval, and those routes let any authenticated user mutate or
read another project's records. Requests are still created and resolved by
their only production owner, the intervention bridge, under that workflow's
own authority. The remaining routes read records of projects the caller can
access.
"""

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import get_current_user
from app.models import Project
from app.services.auth.authorization import (
    get_project_for_user,
    project_access_filter,
)
from app.services.permissions.approval import PermissionApprovalService

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/permissions/pending")
async def get_pending_permissions(
    project_id: Optional[int] = None,
    session_id: Optional[int] = None,
    limit: int = 50,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
) -> Dict[str, Any]:
    """Pending permission requests of projects the caller can access."""

    project_ids = None
    if project_id is not None:
        get_project_for_user(db, project_id, current_user)
    else:
        project_ids = [
            row[0]
            for row in db.query(Project.id)
            .filter(
                Project.deleted_at.is_(None),
                project_access_filter(db, current_user),
            )
            .all()
        ]
    permissions = PermissionApprovalService(db).get_pending_permissions(
        project_id=project_id,
        session_id=session_id,
        limit=limit,
        project_ids=project_ids,
    )
    return {
        "count": len(permissions),
        "permissions": [
            {
                "id": p.id,
                "project_id": p.project_id,
                "session_id": p.session_id,
                "task_id": p.task_id,
                "operation_type": p.operation_type,
                "target_path": p.target_path,
                "command": p.command,
                "description": p.description,
                "status": p.status,
                "created_at": p.created_at.isoformat(),
                "expires_at": p.expires_at.isoformat() if p.expires_at else None,
            }
            for p in permissions
        ],
    }


@router.get("/permissions/history/{project_id}")
async def get_permission_history(
    project_id: int,
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
) -> Dict[str, Any]:
    """Permission history of one project the caller can access."""

    get_project_for_user(db, project_id, current_user)
    permissions = PermissionApprovalService(db).get_permission_history(
        project_id=project_id,
        limit=limit,
    )
    return {
        "count": len(permissions),
        "permissions": [
            {
                "id": p.id,
                "operation_type": p.operation_type,
                "target_path": p.target_path,
                "command": p.command,
                "description": p.description,
                "status": p.status,
                "approved_by": p.approved_by,
                "denied_reason": p.denied_reason,
                "created_at": p.created_at.isoformat(),
                "approved_at": p.approved_at.isoformat() if p.approved_at else None,
            }
            for p in permissions
        ],
    }


@router.post("/permissions/check")
async def check_permission_required(
    request: Dict[str, Any],
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
) -> Dict[str, Any]:
    """Whether an operation class needs approval, and any recorded grant.

    Informational only: no execution admission consumes the answer.
    """

    operation_type = request.get("operation_type")
    target_path = request.get("target_path")
    project_id = request.get("project_id")
    session_id = request.get("session_id")
    if not operation_type:
        raise HTTPException(status_code=422, detail="operation_type is required")
    if project_id is not None:
        get_project_for_user(db, int(project_id), current_user)

    permission_service = PermissionApprovalService(db)
    requires_permission = permission_service.check_permission_required(
        operation_type, target_path
    )
    is_granted = False
    if requires_permission and project_id and session_id:
        is_granted = permission_service.is_permission_granted(
            project_id, operation_type, target_path or "", session_id
        )
    return {
        "requires_permission": requires_permission,
        "is_granted": is_granted,
        "operation_type": operation_type,
        "target_path": target_path,
    }
