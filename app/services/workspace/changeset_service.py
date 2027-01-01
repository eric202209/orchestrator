"""Task execution change-set ownership service."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models import LogEntry, Project, Task, TaskExecutionChangeSet, TaskStatus
from app.services.orchestration.review_policy import decide_change_set_review
from app.services.workspace.permissions import ensure_shared_tree
from app.services.workspace.control_state_paths import (
    FAMILY_CHANGE_SETS,
    ControlStateLocation,
    control_state_family_dir,
    control_state_read_path,
    project_control_state_location,
)
from app.services.workspace.workspace_paths import (
    AUTO_SNAPSHOT_ROOT,
    HYDRATION_EXCLUDED_NAMES,
    LEGACY_BASELINE_DIR_NAME,
    ORIGINALS_DIR_NAME,
    TASK_REPORT_RE,
    is_executor_runtime_scaffold,
    is_hydration_excluded_path,
    resolve_project_root,
)

TASK_CHANGE_SET_LOG_MESSAGE = (
    "[WORKSPACE_CHANGE_SET] Task execution change set captured"
)
EXECUTION_NOT_COMPLETED_OUTCOME = "execution_not_completed"
VERIFICATION_ENVIRONMENT_REVIEW_OUTCOME = "verification_environment_review_required"
DEPENDENCY_FILE_NAMES = {
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "requirements.txt",
    "pyproject.toml",
    "poetry.lock",
    "Pipfile",
    "Pipfile.lock",
}
CONFIG_FILE_NAMES = {
    ".env",
    ".env.example",
    "alembic.ini",
    "tsconfig.json",
    "vite.config.js",
    "vite.config.ts",
    "pytest.ini",
    "ruff.toml",
    "mypy.ini",
}


def project_execution_review_decision(
    review_decision: Optional[dict[str, Any]], status: Optional[str]
) -> Optional[dict[str, Any]]:
    """Keep a not-completed execution's Review projection non-publishable.

    The policy decision is computed from captured content and configured
    review policy only.  When the execution did not complete, that configured
    outcome is kept as ``configured_*`` and never projected as current
    publication eligibility (FPS).  Publication authority itself is unchanged:
    it is the accepted Plan authority plus validated candidate identity.
    """

    if (
        not isinstance(review_decision, dict)
        or status is None
        or str(status).strip().lower() == "done"
        or review_decision.get("outcome") == EXECUTION_NOT_COMPLETED_OUTCOME
    ):
        return review_decision
    if (
        review_decision.get("outcome") == VERIFICATION_ENVIRONMENT_REVIEW_OUTCOME
        and review_decision.get("operator_action_required") is True
        and isinstance(review_decision.get("verification_environment_recovery"), dict)
    ):
        # A trustworthy contained environment failure may retain a candidate
        # for operator action even though the TaskExecution itself failed.
        # Keep publication blocked and preserve the original obligation.
        return {
            **review_decision,
            "held_for_review": True,
            "review_required": True,
            "publication_eligible": False,
            "execution_status": str(status),
        }
    return {
        **review_decision,
        "configured_outcome": review_decision.get("outcome"),
        "configured_publication_eligible": review_decision.get("publication_eligible"),
        "outcome": EXECUTION_NOT_COMPLETED_OUTCOME,
        "held_for_review": False,
        "publication_eligible": False,
        "reason": "task_execution_not_completed",
        "execution_status": str(status),
    }


def project_verification_environment_review_decision(
    review_decision: Optional[dict[str, Any]],
    change_set: Optional[dict[str, Any]],
    recovery: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    """Project an evidence-bound environment failure into Review Hold.

    This is a governance projection only. It never changes the Plan, APA or
    candidate files, and it refuses to create a review state without a
    non-empty candidate and the recovery record produced from actual
    contained verification evidence.
    """

    if not isinstance(change_set, dict) or not isinstance(recovery, dict):
        return None
    if int(change_set.get("changed_count") or 0) <= 0:
        return None
    original_verification = recovery.get("original_verification")
    refusal = recovery.get("refusal")
    if (
        recovery.get("schema") != "openclaw.verification_environment_recovery.v1"
        or recovery.get("status") != "review_required"
        or recovery.get("operator_action_required") is not True
        or recovery.get("source_mutation_authorized") is not False
        or recovery.get("promotion_authorized") is not False
        or not isinstance(original_verification, dict)
        or not original_verification.get("command")
        or original_verification.get("status") != "failed"
        or original_verification.get("execution_kind") != "host_sandbox"
        or original_verification.get("process_exit_code") not in {2, 4}
        or not original_verification.get("command_sha256")
        or not original_verification.get("declared_command_sha256")
        or not original_verification.get("output_sha256")
        or not isinstance(refusal, dict)
        or refusal.get("execution_kind") != "unsupported_environment"
        or refusal.get("refusal_class") != "unsupported_operation"
    ):
        return None
    from app.services.orchestration.validation.candidate_checks import (
        candidate_delta_identity,
    )

    base = dict(review_decision or {})
    alternative = recovery.get("alternative_verification")
    return {
        **base,
        "configured_outcome": base.get("outcome"),
        "configured_publication_eligible": base.get("publication_eligible"),
        "outcome": VERIFICATION_ENVIRONMENT_REVIEW_OUTCOME,
        "held_for_review": True,
        "review_required": True,
        "publication_eligible": False,
        "automatic_promotion_blocked": True,
        "operator_action_required": True,
        "reason": "verification_environment_review_required",
        "candidate_delta_identity": candidate_delta_identity(change_set),
        "accepted_plan_identity": recovery.get("accepted_plan_identity"),
        "accepted_path_authority_identity": recovery.get(
            "accepted_path_authority_identity"
        ),
        "verification_environment_recovery": {
            **recovery,
            "alternative_verification": alternative,
        },
    }


def change_set_dir_for_read(
    project_root: Path,
    project_id: Optional[int],
    task_execution_id: int,
    *,
    db: Optional[Session] = None,
) -> Path:
    """Relocated change-set directory if present, else the historical one.

    Change-set identity, contents, and manifest semantics are untouched; only
    where the directory is looked up changed.  Kept module-level so Publication
    resolves it against *its own* project root without constructing a service.
    """
    return control_state_read_path(
        project_control_state_location(project_root, project_id, db=db),
        FAMILY_CHANGE_SETS,
        str(task_execution_id),
    )


class ChangesetService:
    """Own build, persistence, lookup, and disposition for task change sets."""

    def __init__(self, db: Session):
        self.db = db
        self._control_state_locations: dict[int, ControlStateLocation] = {}

    def get_project_root(self, project: Project) -> Path:
        return resolve_project_root(project, self.db)

    def _reserved_project_names(self, project: Project) -> set[str]:
        reserved = {
            task.task_subfolder
            for task in project.tasks or []
            if getattr(task, "task_subfolder", None)
        }
        reserved.add(LEGACY_BASELINE_DIR_NAME)
        return reserved | HYDRATION_EXCLUDED_NAMES

    def _tracked_workspace_file_map(
        self,
        root: Path,
        *,
        project: Optional[Project] = None,
        preserve_project_root_rules: bool = False,
    ) -> dict[str, Path]:
        if not root.exists():
            return {}

        reserved_names = (
            self._reserved_project_names(project)
            if project is not None and preserve_project_root_rules
            else set()
        )
        tracked: dict[str, Path] = {}
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(root)
            if preserve_project_root_rules and relative.parts:
                if relative.parts[0] in reserved_names:
                    continue
            if is_hydration_excluded_path(relative):
                continue
            if TASK_REPORT_RE.match(path.name):
                continue
            tracked[relative.as_posix()] = path
        return tracked

    def _file_digest(self, path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _is_unchanged_link(
        self,
        relative: str,
        project_root: Path,
        target_root: Path,
        before: dict[str, Path],
        after: dict[str, Path],
    ) -> bool:
        """Whether only the project file behind an existing symlink changed.

        That file is in the change set under its own path. The project must
        still have the same link, and the snapshot the same content for both.
        """

        from app.services.orchestration.validation.workspace_guard import (
            link_to_project_file,
        )

        target = link_to_project_file(after[relative], target_root)
        original = project_root / relative
        return (
            target in before
            and target in after
            and original.is_symlink()
            and os.readlink(original) == os.readlink(after[relative])
            and self._file_digest(before[relative]) == self._file_digest(before[target])
        )

    def _artifact_files_root(self, project: Project, task_execution_id: int) -> Path:
        return self._change_set_dir(project, task_execution_id) / "files"

    def _artifact_manifest_path(self, project: Project, task_execution_id: int) -> Path:
        return self._change_set_dir(project, task_execution_id) / "manifest.json"

    def _control_state_location(self, project: Project) -> ControlStateLocation:
        """Identity-resolved control-state location, memoized per service."""
        cached = self._control_state_locations.get(project.id)
        if cached is None:
            cached = project_control_state_location(
                self.get_project_root(project), project.id, db=self.db
            )
            self._control_state_locations[project.id] = cached
        return cached

    def _change_set_dir(self, project: Project, task_execution_id: int) -> Path:
        """Authoritative (write) change-set directory for one task execution.

        Directory name, manifest, and file layout are unchanged; only the root
        resolution is routed through the control-state contract.
        """
        return control_state_family_dir(
            self._control_state_location(project), FAMILY_CHANGE_SETS
        ) / str(task_execution_id)

    def change_set_dir_for_read(self, project: Project, task_execution_id: int) -> Path:
        """Relocated change-set directory if present, else the historical one."""
        return control_state_read_path(
            self._control_state_location(project),
            FAMILY_CHANGE_SETS,
            str(task_execution_id),
        )

    def _path_is_safe_relative(self, relative_path: str) -> bool:
        path = Path(relative_path)
        return (
            relative_path
            and not path.is_absolute()
            and ".." not in path.parts
            and not is_hydration_excluded_path(path)
            and not TASK_REPORT_RE.match(path.name)
        )

    def _resolve_snapshot_dir(
        self,
        *,
        project_root: Path,
        target_root: Path,
        snapshot_key: str,
    ) -> Path:
        target_snapshot_dir = (
            target_root / AUTO_SNAPSHOT_ROOT / snapshot_key
        ).resolve()
        if target_snapshot_dir.exists():
            return target_snapshot_dir

        project_snapshot_dir = (
            project_root / AUTO_SNAPSHOT_ROOT / snapshot_key
        ).resolve()
        if target_root != project_root and project_snapshot_dir.exists():
            return project_snapshot_dir

        return target_snapshot_dir

    def persist_change_set_artifact(
        self,
        project: Project,
        change_set: dict[str, Any],
        *,
        target_root: Path,
    ) -> dict[str, Any]:
        """Persist approved-file candidates outside the disposable runtime tree."""

        task_execution_id = int(change_set["task_execution_id"])
        files_root = self._artifact_files_root(project, task_execution_id)
        manifest_path = self._artifact_manifest_path(project, task_execution_id)
        if files_root.exists():
            shutil.rmtree(files_root)
        files_root.mkdir(parents=True, exist_ok=True)

        copied_files: list[str] = []
        for relative_path in sorted(
            set(change_set.get("added_files") or [])
            | set(change_set.get("modified_files") or [])
        ):
            if not self._path_is_safe_relative(relative_path):
                continue
            source_path = (target_root / relative_path).resolve()
            try:
                source_path.relative_to(target_root)
            except ValueError:
                continue
            if not source_path.is_file():
                continue
            if is_executor_runtime_scaffold(source_path):
                continue
            destination = files_root / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, destination)
            copied_files.append(relative_path)

        self._keep_originals(change_set, files_root.parent / ORIGINALS_DIR_NAME)

        manifest = {
            "schema": "openclaw.task_execution_change_set_artifact.v1",
            "task_execution_id": task_execution_id,
            "project_id": change_set.get("project_id"),
            "task_id": change_set.get("task_id"),
            "source_target_path": str(target_root),
            "artifact_path": str(files_root),
            "copied_files": copied_files,
            "deleted_files": list(change_set.get("deleted_files") or []),
            "created_at": datetime.now(UTC).isoformat(),
        }
        from app.services.orchestration.invocation_provenance import (
            attach_invocation_provenance,
        )

        manifest = attach_invocation_provenance(manifest)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        ensure_shared_tree(manifest_path.parent)
        change_set["artifact_path"] = str(files_root)
        change_set["artifact_manifest_path"] = str(manifest_path)
        change_set["artifact_file_count"] = len(copied_files)
        return change_set

    def _keep_originals(self, change_set: dict[str, Any], target: Path) -> None:
        """Keep what the changed files held before this attempt.

        Accept deletes the pre-run snapshot and makes no Git commit. Without
        these files nobody could see afterwards what the Task had changed, or
        get the previous content back.
        """

        snapshot = Path(str(change_set.get("snapshot_path") or ""))
        if not change_set.get("snapshot_path") or not snapshot.is_dir():
            return
        if target.exists():
            shutil.rmtree(target)
        for relative in sorted(
            set(change_set.get("modified_files") or [])
            | set(change_set.get("deleted_files") or [])
        ):
            if self._path_is_safe_relative(relative) and (
                (snapshot / relative).is_file()
                and not (snapshot / relative).is_symlink()
            ):
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(snapshot / relative, destination)

    def change_set_warning_flags(
        self,
        *,
        added_files: list[str],
        modified_files: list[str],
        deleted_files: list[str],
    ) -> list[str]:
        changed_files = added_files + modified_files + deleted_files
        flags: list[str] = []
        if deleted_files:
            flags.append("deleted_files")
        if len(changed_files) > 10:
            flags.append("more_than_10_changed_files")
        if any(Path(path).name in DEPENDENCY_FILE_NAMES for path in changed_files):
            flags.append("dependency_files_changed")
        if any(
            Path(path).name in CONFIG_FILE_NAMES or Path(path).name.startswith(".env.")
            for path in changed_files
        ):
            flags.append("config_files_changed")
        scaffold_names = {"README.md", "readme.md", "package.json", "tests"}
        if any(
            Path(path).parts and Path(path).parts[0] in scaffold_names
            for path in changed_files
        ):
            flags.append("scaffold_or_test_surface_changed")
        return sorted(set(flags))

    def change_set_review_decision(
        self,
        change_set: Optional[dict[str, Any]],
        *,
        workspace_review_policy: str,
        workflow_profile: Optional[str] = None,
        evaluator_evidence: Optional[dict[str, Any]] = None,
        template_review_policy: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        return decide_change_set_review(
            change_set,
            workspace_review_policy=workspace_review_policy,
            workflow_profile=workflow_profile,
            evaluator_evidence=evaluator_evidence,
            template_review_policy=template_review_policy,
        )

    def verification_environment_review_decision(
        self,
        review_decision: Optional[dict[str, Any]],
        change_set: Optional[dict[str, Any]],
        recovery: Optional[dict[str, Any]],
    ) -> Optional[dict[str, Any]]:
        return project_verification_environment_review_decision(
            review_decision, change_set, recovery
        )

    def build_task_execution_change_set(
        self,
        project: Project,
        task: Task,
        *,
        task_execution_id: int,
        snapshot_key: str,
        target_dir: Optional[Path] = None,
        preserve_project_root_rules: bool = True,
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        project_root = self.get_project_root(project).resolve()
        target_root = (target_dir or project_root).resolve()
        snapshot_dir = self._resolve_snapshot_dir(
            project_root=project_root,
            target_root=target_root,
            snapshot_key=snapshot_key,
        )

        before = self._tracked_workspace_file_map(
            snapshot_dir,
            project=project,
            preserve_project_root_rules=False,
        )
        after = self._tracked_workspace_file_map(
            target_root,
            project=project,
            preserve_project_root_rules=preserve_project_root_rules,
        )

        before_paths = set(before)
        after_paths = set(after)
        # OpenClaw may overwrite a project-owned AGENTS.md with its generated
        # onboarding copy. Treat that executor-owned copy as absent on both
        # sides, preventing a false deletion from reaching promotion while
        # retaining legitimate project edits with different content.
        runtime_scaffold_paths = {
            relative
            for relative, path in after.items()
            if is_executor_runtime_scaffold(path)
        }
        before_paths -= runtime_scaffold_paths
        after_paths -= runtime_scaffold_paths
        added_files = sorted(after_paths - before_paths)
        deleted_files = sorted(before_paths - after_paths)
        modified_files = sorted(
            relative
            for relative in before_paths & after_paths
            if self._file_digest(before[relative]) != self._file_digest(after[relative])
            and not self._is_unchanged_link(
                relative, project_root, target_root, before, after
            )
        )

        return {
            "schema": "openclaw.task_execution_change_set.v1",
            "project_id": project.id,
            "task_id": task.id,
            "task_execution_id": task_execution_id,
            "snapshot_key": snapshot_key,
            "snapshot_path": str(snapshot_dir),
            "snapshot_exists": snapshot_dir.exists(),
            "target_path": str(target_root),
            "status": status,
            "captured_at": datetime.now(UTC).isoformat(),
            "added_files": added_files,
            "modified_files": modified_files,
            "deleted_files": deleted_files,
            "added_count": len(added_files),
            "modified_count": len(modified_files),
            "deleted_count": len(deleted_files),
            "changed_count": len(added_files)
            + len(modified_files)
            + len(deleted_files),
            "warning_flags": self.change_set_warning_flags(
                added_files=added_files,
                modified_files=modified_files,
                deleted_files=deleted_files,
            ),
        }

    def record_payload(self, record: TaskExecutionChangeSet) -> dict[str, Any]:
        added_files = list(record.added_files or [])
        modified_files = list(record.modified_files or [])
        deleted_files = list(record.deleted_files or [])
        warning_flags = list(record.warning_flags or [])
        payload = {
            "schema": "openclaw.task_execution_change_set.v1",
            "change_set_id": record.id,
            "project_id": record.project_id,
            "task_id": record.task_id,
            "task_execution_id": record.task_execution_id,
            "session_id": record.session_id,
            "snapshot_key": record.base_snapshot_key,
            "snapshot_path": record.snapshot_path,
            "snapshot_exists": bool(record.snapshot_exists),
            "target_path": record.target_path,
            "status": record.status,
            "captured_at": (
                record.captured_at.isoformat() if record.captured_at else None
            ),
            "added_files": added_files,
            "modified_files": modified_files,
            "deleted_files": deleted_files,
            "added_count": len(added_files),
            "modified_count": len(modified_files),
            "deleted_count": len(deleted_files),
            "changed_count": len(added_files)
            + len(modified_files)
            + len(deleted_files),
            "warning_flags": warning_flags,
            "review_decision": record.review_decision,
            "review_reason": record.review_reason,
            "disposition": record.disposition,
            "disposition_reason": record.disposition_reason,
            "disposition_at": (
                record.disposition_at.isoformat() if record.disposition_at else None
            ),
            "disposition_metadata": record.disposition_metadata,
        }
        from app.services.orchestration.invocation_provenance import (
            attach_invocation_provenance,
        )

        payload = attach_invocation_provenance(payload)
        project = self.db.query(Project).filter(Project.id == record.project_id).first()
        if project is not None:
            change_set_dir = self.change_set_dir_for_read(
                project, record.task_execution_id
            )
            files_root = change_set_dir / "files"
            manifest_path = change_set_dir / "manifest.json"
            payload["artifact_path"] = str(files_root)
            payload["artifact_exists"] = files_root.exists()
            payload["artifact_manifest_path"] = str(manifest_path)
        return payload

    def parse_change_set_captured_at(
        self, change_set: dict[str, Any]
    ) -> Optional[datetime]:
        captured_at = change_set.get("captured_at")
        if not captured_at:
            return None
        try:
            return datetime.fromisoformat(str(captured_at))
        except ValueError:
            return None

    def upsert_record(
        self,
        *,
        change_set: dict[str, Any],
        session_id: Optional[int],
        workspace_review_policy: Optional[str] = None,
        review_decision: Optional[dict[str, Any]] = None,
        workflow_profile: Optional[str] = None,
        evaluator_evidence: Optional[dict[str, Any]] = None,
        preserve_review_decision: bool = False,
    ) -> TaskExecutionChangeSet:
        task_execution_id = int(change_set["task_execution_id"])
        record = (
            self.db.query(TaskExecutionChangeSet)
            .filter(TaskExecutionChangeSet.task_execution_id == task_execution_id)
            .first()
        )
        if record is None:
            record = TaskExecutionChangeSet(task_execution_id=task_execution_id)
            self.db.add(record)
        # A re-capture of the same candidate must not replace the authoritative
        # post-evaluator Review projection with a content-only recompute (FPS).
        same_candidate = isinstance(record.review_decision, dict) and all(
            list(getattr(record, key) or []) == list(change_set.get(key) or [])
            for key in ("added_files", "modified_files", "deleted_files")
        )
        if review_decision is None and preserve_review_decision and same_candidate:
            review_decision = dict(record.review_decision)

        record.project_id = int(change_set["project_id"])
        record.task_id = int(change_set["task_id"])
        record.session_id = session_id
        record.base_snapshot_key = str(change_set["snapshot_key"])
        record.snapshot_path = change_set.get("snapshot_path")
        record.target_path = change_set.get("target_path")
        record.snapshot_exists = bool(change_set.get("snapshot_exists"))
        record.added_files = list(change_set.get("added_files") or [])
        record.modified_files = list(change_set.get("modified_files") or [])
        record.deleted_files = list(change_set.get("deleted_files") or [])
        record.warning_flags = list(change_set.get("warning_flags") or [])
        record.status = change_set.get("status")
        record.captured_at = self.parse_change_set_captured_at(change_set)
        if review_decision is None:
            if workspace_review_policy is None:
                try:
                    from app.config import settings
                    from app.services.workspace.system_settings import (
                        get_effective_workspace_review_policy,
                    )

                    workspace_review_policy = get_effective_workspace_review_policy(
                        settings.WORKSPACE_REVIEW_POLICY,
                        db=self.db,
                    )
                except Exception:
                    workspace_review_policy = "hold_nontrivial"
            review_decision = self.change_set_review_decision(
                change_set,
                workspace_review_policy=workspace_review_policy,
                workflow_profile=workflow_profile,
                evaluator_evidence=evaluator_evidence,
            )
        review_decision = project_execution_review_decision(
            review_decision, change_set.get("status")
        )
        from app.services.orchestration.invocation_provenance import (
            attach_invocation_provenance,
        )

        review_decision = attach_invocation_provenance(review_decision)
        record.review_decision = review_decision
        record.review_reason = (
            review_decision.get("reason") if review_decision else None
        )
        if not record.disposition:
            record.disposition = "captured"
        return record

    def cancel_task_execution_change_sets(self, execution_ids: list[int]) -> None:
        """Align captured Change Sets with attempts an operator Stop cancels.

        P46D-04: the Worker records the Task status it saw while terminating or
        handing off a retry, i.e. before Stop commits. Content, artifact and
        disposition are kept. The caller commits.
        """

        status = TaskStatus.CANCELLED.value
        for record in self.db.query(TaskExecutionChangeSet).filter(
            TaskExecutionChangeSet.task_execution_id.in_(execution_ids),
            TaskExecutionChangeSet.disposition == "captured",
        ):
            decision = project_execution_review_decision(record.review_decision, status)
            if isinstance(decision, dict):
                decision = {**decision, "execution_status": status}
                record.review_decision = decision
                record.review_reason = decision.get("reason")
            record.status = status

    def mark_task_execution_change_set_disposition(
        self,
        *,
        task_execution_id: int,
        disposition: str,
        reason: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        commit: bool = True,
    ) -> Optional[TaskExecutionChangeSet]:
        record = (
            self.db.query(TaskExecutionChangeSet)
            .filter(TaskExecutionChangeSet.task_execution_id == task_execution_id)
            .first()
        )
        if not record:
            return None
        record.disposition = disposition
        record.disposition_reason = reason
        record.disposition_at = datetime.now(UTC)
        from app.services.orchestration.invocation_provenance import (
            attach_invocation_provenance,
        )

        record.disposition_metadata = attach_invocation_provenance(metadata or {})
        if commit:
            self.db.commit()
        return record

    def update_task_execution_change_set_review_decision(
        self,
        *,
        task_execution_id: int,
        review_decision: dict[str, Any],
        commit: bool = True,
    ) -> Optional[TaskExecutionChangeSet]:
        """Persist the authoritative post-evaluator Review projection."""

        record = (
            self.db.query(TaskExecutionChangeSet)
            .filter(TaskExecutionChangeSet.task_execution_id == task_execution_id)
            .first()
        )
        if not record:
            return None
        from app.services.orchestration.invocation_provenance import (
            attach_invocation_provenance,
        )

        record.review_decision = attach_invocation_provenance(review_decision)
        record.review_reason = review_decision.get("reason")
        if commit:
            self.db.commit()
        return record

    def persist_task_execution_change_set(
        self,
        project: Project,
        task: Task,
        *,
        session_id: Optional[int],
        task_execution_id: int,
        snapshot_key: str,
        target_dir: Optional[Path] = None,
        preserve_project_root_rules: bool = True,
        status: Optional[str] = None,
        workspace_review_policy: Optional[str] = None,
        review_decision: Optional[dict[str, Any]] = None,
        workflow_profile: Optional[str] = None,
        evaluator_evidence: Optional[dict[str, Any]] = None,
        commit: bool = True,
        preserve_review_decision: bool = False,
    ) -> dict[str, Any]:
        change_set = self.build_task_execution_change_set(
            project,
            task,
            task_execution_id=task_execution_id,
            snapshot_key=snapshot_key,
            target_dir=target_dir,
            preserve_project_root_rules=preserve_project_root_rules,
            status=status,
        )
        target_root = Path(change_set["target_path"]).resolve()
        if target_root.exists():
            self.persist_change_set_artifact(
                project,
                change_set,
                target_root=target_root,
            )
        from app.services.orchestration.invocation_provenance import (
            attach_invocation_provenance,
        )

        change_set = attach_invocation_provenance(change_set)
        self.upsert_record(
            change_set=change_set,
            session_id=session_id,
            workspace_review_policy=workspace_review_policy,
            review_decision=review_decision,
            workflow_profile=workflow_profile,
            evaluator_evidence=evaluator_evidence,
            preserve_review_decision=preserve_review_decision,
        )
        existing = (
            self.db.query(LogEntry)
            .filter(
                LogEntry.task_execution_id == task_execution_id,
                LogEntry.message == TASK_CHANGE_SET_LOG_MESSAGE,
            )
            .order_by(LogEntry.id.desc())
            .first()
        )
        if existing:
            existing.level = "INFO"
            existing.session_id = session_id
            existing.task_id = task.id
            existing.log_metadata = json.dumps(change_set)
        else:
            self.db.add(
                LogEntry(
                    session_id=session_id,
                    task_id=task.id,
                    task_execution_id=task_execution_id,
                    level="INFO",
                    message=TASK_CHANGE_SET_LOG_MESSAGE,
                    log_metadata=json.dumps(change_set),
                )
            )
        if commit:
            self.db.commit()
        return change_set

    def record_task_execution_change_set_unavailable(
        self,
        project: Project,
        task: Task,
        *,
        session_id: Optional[int],
        task_execution_id: int,
        snapshot_key: str,
        reason: str,
        commit: bool = True,
    ) -> TaskExecutionChangeSet:
        """Record that change-set capture was skipped rather than fall back
        to diffing the live Project Workspace with no isolated Runtime
        Workspace sandbox and no pre-run snapshot to compare against.

        Never reads or copies anything from ``target_dir`` / the Project
        Workspace -- this is the fail-closed counterpart to
        ``persist_task_execution_change_set``.
        """

        record = (
            self.db.query(TaskExecutionChangeSet)
            .filter(TaskExecutionChangeSet.task_execution_id == task_execution_id)
            .first()
        )
        if record is None:
            record = TaskExecutionChangeSet(task_execution_id=task_execution_id)
            self.db.add(record)

        record.project_id = project.id
        record.task_id = task.id
        record.session_id = session_id
        record.base_snapshot_key = snapshot_key
        record.snapshot_path = None
        record.target_path = None
        record.snapshot_exists = False
        record.added_files = []
        record.modified_files = []
        record.deleted_files = []
        record.warning_flags = []
        record.status = reason
        record.captured_at = datetime.now(UTC)
        record.disposition = "unavailable"
        record.disposition_reason = reason
        record.disposition_at = datetime.now(UTC)

        from app.services.orchestration.invocation_provenance import (
            attach_invocation_provenance,
        )

        unavailable_metadata = attach_invocation_provenance(
            {
                "schema": "openclaw.task_execution_change_set.v1",
                "project_id": project.id,
                "task_id": task.id,
                "task_execution_id": task_execution_id,
                "snapshot_key": snapshot_key,
                "status": reason,
                "disposition": "unavailable",
                "added_files": [],
                "modified_files": [],
                "deleted_files": [],
            }
        )
        record.disposition_metadata = attach_invocation_provenance(
            record.disposition_metadata or {}
        )

        self.db.add(
            LogEntry(
                session_id=session_id,
                task_id=task.id,
                task_execution_id=task_execution_id,
                level="WARNING",
                message=TASK_CHANGE_SET_LOG_MESSAGE,
                log_metadata=json.dumps(unavailable_metadata),
            )
        )
        if commit:
            self.db.commit()
        return record

    def get_task_execution_change_set(
        self,
        *,
        task_execution_id: int,
    ) -> Optional[dict[str, Any]]:
        record = (
            self.db.query(TaskExecutionChangeSet)
            .filter(TaskExecutionChangeSet.task_execution_id == task_execution_id)
            .first()
        )
        if record:
            return self.record_payload(record)
        return None

    def get_latest_task_change_set_for_task(
        self,
        task_id: int,
        *,
        with_changes: bool = False,
    ) -> Optional[dict[str, Any]]:
        """The newest Change Set, or the newest one that changed something."""

        # Phase 23D-12: a hard `DELETE /tasks/{id}` can leave orphaned
        # TaskExecution/TaskExecutionChangeSet rows referencing a task_id
        # that SQLite later reuses for an unrelated new Task row (observed
        # live in Phase 23D-11: a stale "promoted" change-set from a
        # different, already-cleaned-up task/project surfaced for a brand
        # new task that had never even allocated a sandbox). Every genuine
        # change-set for a task must belong to an execution that started at
        # or after that task's own creation -- join through Task and filter
        # on that invariant instead of trusting task_id alone, which an
        # orphaned row can share by coincidence of id reuse.
        records = (
            self.db.query(TaskExecutionChangeSet)
            .join(Task, Task.id == TaskExecutionChangeSet.task_id)
            .filter(
                TaskExecutionChangeSet.task_id == task_id,
                TaskExecutionChangeSet.created_at >= Task.created_at,
            )
            .order_by(
                TaskExecutionChangeSet.created_at.desc(),
                TaskExecutionChangeSet.id.desc(),
            )
        )
        record = next(
            (
                item
                for item in (records if with_changes else records.limit(1))
                if not with_changes
                or item.added_files
                or item.modified_files
                or item.deleted_files
            ),
            None,
        )
        if record:
            return {
                "change_set_id": record.id,
                "task_execution_id": record.task_execution_id,
                "recorded_at": (
                    record.created_at.isoformat() if record.created_at else None
                ),
                "change_set": self.record_payload(record),
                "review_decision": record.review_decision,
            }
        return None
