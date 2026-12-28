"""Task Workspace restore helpers for orchestration workers."""

import logging
from typing import Any, Callable, Dict, Optional

from app.services.orchestration import should_restore_workspace_on_failure
from app.services.orchestration.events.event_types import EventType
from app.services.orchestration.execution.runtime import (
    restore_workspace_after_abort as _restore_workspace_after_abort,
)
from app.services.orchestration.lifecycle.transitions import (
    LifecycleTransitionError,
    assert_expected_lifecycle_identity,
)
from app.services.orchestration.state.persistence import (
    append_orchestration_event as _append_orchestration_event,
)
from app.services.workspace.control_state_paths import control_state_of

logger = logging.getLogger(__name__)


def _restore_workspace_snapshot_if_needed(
    reason: str,
    *,
    project: Any,
    session_id: int,
    task_id: int,
    task_execution_id: Optional[int],
    orchestration_state: Any,
    policy_profile_name: str,
    runs_in_canonical_baseline: bool,
    task_service: Any,
    emit_live: Any,
    force_restore: bool = False,
    lock_already_held: bool = False,
    ownership_fence: Optional[Callable[[], bool]] = None,
    disposable_workspace: bool = False,
) -> Optional[Dict[str, Any]]:
    if not project:
        return None
    should_restore = should_restore_workspace_on_failure(
        reason,
        policy_profile=policy_profile_name,
        disposable_workspace=disposable_workspace,
    )
    if not should_restore and not force_restore:
        logger.warning(
            "[ORCHESTRATION] Preserved workspace for task %s after %s",
            task_id,
            reason,
        )
        emit_live(
            "WARN",
            (
                f"[ORCHESTRATION] Kept the attempt's workspace after {reason}. "
                "Changes in it, if any, can be inspected and corrected with "
                "Request Changes, but not accepted"
                if disposable_workspace
                else f"[ORCHESTRATION] Preserved the current workspace after {reason}"
            ),
            metadata={
                "phase": "workspace_restore",
                "reason": reason,
                "restore_skipped": True,
                "policy": policy_profile_name,
            },
        )
        _append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.WORKSPACE_RESTORE_SKIPPED,
            details={
                "reason": reason,
                "policy": "preserve_on_non_isolation_failures",
            },
        )
        return {
            "restored": False,
            "reason": "preserved_non_isolation_failure",
            "target_path": str(orchestration_state.project_dir),
        }
    if ownership_fence is not None and not ownership_fence():
        # ER7: a dispatch whose Session generation was rotated (operator pause
        # / resume) may still be running; its pre-run snapshot must not be
        # written over a workspace a successor generation may be changing.
        logger.warning(
            "[ORCHESTRATION] Refused workspace restore for task %s after %s: "
            "this dispatch no longer owns the Session generation",
            task_id,
            reason,
        )
        return {
            "restored": False,
            "reason": "stale_generation_restore_refused",
            "target_path": str(orchestration_state.project_dir),
        }
    restore_result = _restore_workspace_after_abort(
        task_service,
        project,
        task_id,
        orchestration_state.project_dir,
        task_execution_id=task_execution_id,
        preserve_project_root_rules=runs_in_canonical_baseline,
        lock_already_held=lock_already_held,
    )
    if restore_result and restore_result.get("restored"):
        logger.warning(
            "[ORCHESTRATION] Restored workspace snapshot for task %s after %s (%s files)",
            task_id,
            reason,
            restore_result.get("files_restored", 0),
        )
        emit_live(
            "WARN",
            (
                "[ORCHESTRATION] Restored workspace to the pre-run snapshot "
                f"after {reason} ({restore_result.get('files_restored', 0)} files)"
            ),
            metadata={
                "phase": "workspace_restore",
                "reason": reason,
                "snapshot_path": restore_result.get("snapshot_path"),
                "target_path": restore_result.get("target_path"),
            },
        )
        _append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.WORKSPACE_PRESERVED,
            details={
                "reason": reason,
                "restored_files": restore_result.get("files_restored", 0),
                "force_restore": force_restore,
            },
        )
    elif (
        restore_result
        and restore_result.get("reason")
        == "empty_snapshot_preserved_existing_workspace"
    ):
        logger.warning(
            "[ORCHESTRATION] Skipped destructive restore for task %s after %s because snapshot was empty and workspace already had files",
            task_id,
            reason,
        )
        emit_live(
            "WARN",
            (
                "[ORCHESTRATION] Skipped restoring an empty pre-run snapshot "
                f"after {reason} to preserve the current workspace "
                f"({restore_result.get('current_workspace_files', 0)} files)"
            ),
            metadata={
                "phase": "workspace_restore",
                "reason": reason,
                "snapshot_path": restore_result.get("snapshot_path"),
                "target_path": restore_result.get("target_path"),
                "current_workspace_files": restore_result.get(
                    "current_workspace_files", 0
                ),
                "restore_skipped": True,
            },
        )
        _append_orchestration_event(
            project_dir=control_state_of(orchestration_state),
            session_id=session_id,
            task_id=task_id,
            event_type=EventType.WORKSPACE_RESTORE_SKIPPED,
            details={
                "reason": reason,
                "policy": "empty_snapshot_preserved_existing_workspace",
            },
        )
    return restore_result


def build_dispatch_workspace_restore(
    *,
    db: Any,
    session: Any,
    expected_session_instance_id: Optional[str],
    **restore_kwargs: Any,
) -> Callable[..., Optional[Dict[str, Any]]]:
    """Build a dispatch's restore closure, fenced on its claimed generation.

    ER7: operator pause cancels the attempt and rotates the Session generation
    in the database while the worker may still be running (the SIGTERM revoke
    is asynchronous).  Before a destructive restore the ER4 conditional
    ``UPDATE`` is issued and left uncommitted through the restore, so a
    successor rotation cannot commit meanwhile; a stale dispatch is refused.
    ``without_generation_fence`` is the unfenced variant for
    FailureCoordinator, which applies its own ER6 fence.
    """

    def _owns_generation() -> bool:
        try:
            assert_expected_lifecycle_identity(
                db, session, expected_instance_id=expected_session_instance_id
            )
            return True
        except LifecycleTransitionError as fence_error:
            db.rollback()
            logger.warning(
                "[ER7] Stale dispatch refused workspace restore: %s",
                fence_error.reason,
            )
            return False

    def _restore(reason, force_restore=False, ownership_fence=None):
        return _restore_workspace_snapshot_if_needed(
            reason,
            force_restore=force_restore,
            ownership_fence=ownership_fence,
            **restore_kwargs,
        )

    def restore_workspace_snapshot_if_needed(reason, force_restore=False):
        return _restore(reason, force_restore, _owns_generation)

    restore_workspace_snapshot_if_needed.without_generation_fence = _restore
    return restore_workspace_snapshot_if_needed
