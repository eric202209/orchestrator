"""Project Isolation API endpoints

Provides endpoints for path validation and safety checks.
"""

import json
import logging
from fastapi import APIRouter, HTTPException, Depends
from sqlalchemy.orm import Session
from typing import Dict, Any, Optional

from app.database import get_db
from app.api.v1.endpoints.projects import _assert_unique_resolved_workspace
from app.dependencies import accessible_project
from app.models import Project
from app.services.workspace.project_isolation_service import (
    ProjectIsolationService,
    ProjectIsolationError,
    normalize_project_workspace_path,
    resolve_project_workspace_path,
    validate_project_workspace_path,
)

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(accessible_project)])


@router.get("/projects/{project_id}/isolation/status")
async def get_project_isolation_status(
    project_id: int,
    project: Project = Depends(accessible_project),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Get project isolation status and workspace information

    Args:
        project_id: Project ID
        db: Database session

    Returns:
        Project isolation status
    """
    try:
        isolation_service = ProjectIsolationService(db)

        try:
            project_root = isolation_service.get_project_root(project_id)
            status = "active"
            message = f"Isolation boundary: {project_root}"
        except ProjectIsolationError as e:
            status = "warning"
            message = str(e)

        return {
            "project_id": project_id,
            "project_name": project.name,
            "workspace_path": project.workspace_path or "not set",
            "project_root": str(project_root) if "project_root" in locals() else None,
            "status": status,
            "message": message,
            "isolation_enabled": True,
        }

    except Exception as e:
        logger.error(f"Failed to get isolation status: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/projects/{project_id}/isolation/validate")
async def validate_project_path(
    project_id: int,
    request: Dict[str, Any],
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Validate a path is within project boundaries

    Args:
        project_id: Project ID
        request: Path to validate
        db: Database session

    Returns:
        Validation result
    """
    try:
        path = request.get("path", "")

        if not path:
            raise HTTPException(status_code=422, detail="Path is required")

        isolation_service = ProjectIsolationService(db)

        result = isolation_service.validate_path(project_id, path)

        return {
            "valid": result["valid"],
            "requested_path": result["requested_path"],
            "resolved_path": result["resolved_path"],
            "project_root": result["project_root"],
            "is_within_bounds": result["is_within_bounds"],
            "message": result["message"],
        }

    except ProjectIsolationError as e:
        # Return 400 for validation errors (not 500)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Path validation failed: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/projects/{project_id}/isolation/safety-prompt")
async def get_safety_prompt(
    project_id: int,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Get the safety prompt for a project

    Args:
        project_id: Project ID
        db: Database session

    Returns:
        Safety prompt string
    """
    try:
        isolation_service = ProjectIsolationService(db)
        prompt = isolation_service.get_safety_prompt(project_id)

        return {
            "project_id": project_id,
            "safety_prompt": prompt,
            "prompt_length": len(prompt),
        }

    except Exception as e:
        logger.error(f"Failed to get safety prompt: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/projects/{project_id}/isolation/update-workspace")
async def update_project_workspace(
    project_id: int,
    request: Dict[str, Any],
    project: Project = Depends(accessible_project),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Update the workspace path for a project

    Args:
        project_id: Project ID
        request: New workspace path
        db: Database session

    Returns:
        Updated project info
    """
    try:
        workspace_path = request.get("workspace_path")

        if not workspace_path:
            raise HTTPException(status_code=422, detail="Workspace path is required")

        # Resolve through the configured workspace root rather than a
        # machine-specific base, so the endpoint works on any installation.
        normalized = normalize_project_workspace_path(
            workspace_path, project.name, db=db
        )
        full_path = resolve_project_workspace_path(normalized, project.name, db=db)

        if not full_path.exists():
            raise HTTPException(
                status_code=400, detail=f"Workspace path does not exist: {full_path}"
            )

        if not full_path.is_dir():
            raise HTTPException(
                status_code=400,
                detail=f"Workspace path is not a directory: {full_path}",
            )

        # The rules the project update route applies.
        normalized = validate_project_workspace_path(
            workspace_path, project.name, db=db
        )
        _assert_unique_resolved_workspace(
            db,
            workspace_path=normalized,
            project_name=project.name,
            exclude_project_id=project.id,
        )

        project.workspace_path = normalized
        db.commit()
        db.refresh(project)

        return {
            "success": True,
            "project_id": project_id,
            "workspace_path": project.workspace_path,
            "full_path": str(full_path),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update workspace path: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/projects/{project_id}/isolation/test-path")
async def test_path_safely(
    project_id: int,
    request: Dict[str, Any],
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Safely test path validation without executing code

    This endpoint allows AI agents to verify isolation is working
    by testing paths without generating potentially dangerous code.

    Args:
        project_id: Project ID
        request: Path to test
        db: Database session

    Returns:
        Test result showing if path would be blocked
    """
    try:
        path = request.get("path", "")

        if not path:
            raise HTTPException(status_code=422, detail="Path is required")

        isolation_service = ProjectIsolationService(db)
        result = isolation_service.safe_test_path(project_id, path)

        return result

    except Exception as e:
        logger.error(f"Path test failed: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))
