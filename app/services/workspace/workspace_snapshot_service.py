"""Workspace snapshot capture and restore ownership service."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.models import Project, Task, TaskExecutionChangeSet
from app.services.workspace.canonical_mutation_service import CanonicalMutationService
from app.services.workspace.permissions import (
    ensure_shared_path_to_root,
    ensure_shared_permissions,
)
from app.services.workspace.workspace_paths import (
    AUTO_SNAPSHOT_DIR_NAME,
    AUTO_SNAPSHOT_ROOT,
    HYDRATION_EXCLUDED_NAMES,
    LEGACY_BASELINE_DIR_NAME,
    TASK_REPORT_RE,
    WorkspaceCopyRefused,
    copy_regular_file,
    resolve_project_root,
)


ROLLBACK_ROOT_EXCLUDED_NAMES = frozenset(HYDRATION_EXCLUDED_NAMES)


def is_rollback_excluded_path(relative_path: Path) -> bool:
    """Keep protected Git internals and root runtime state out of rollback.

    Hydration intentionally treats runtime-like names as excluded wherever
    they occur. Rollback has a narrower ownership boundary: root runtime
    names remain protected, while the same names nested under a Product
    directory are preserved as Product content. Git internals stay protected
    at every depth.
    """

    parts = Path(relative_path).parts
    return ".git" in parts or (bool(parts) and parts[0] in ROLLBACK_ROOT_EXCLUDED_NAMES)


class WorkspaceSnapshotService:
    """Own snapshot key paths, capture, and restore operations."""

    def __init__(
        self,
        db: Session,
        *,
        canonical_mutations: CanonicalMutationService | None = None,
    ):
        self.db = db
        self.canonical_mutations = canonical_mutations or CanonicalMutationService()

    def get_project_root(self, project: Project) -> Path:
        return resolve_project_root(project, self.db)

    def reserved_project_names(self, project: Project) -> set[str]:
        task_subfolders = {
            task.task_subfolder
            for task in self.db.query(Task).filter(Task.project_id == project.id).all()
            if getattr(task, "task_subfolder", None)
        }
        reserved = set(ROLLBACK_ROOT_EXCLUDED_NAMES)
        reserved.add(LEGACY_BASELINE_DIR_NAME)
        reserved.update(task_subfolders)
        return reserved

    def create_workspace_snapshot(
        self,
        project: Project,
        source_dir: Path,
        *,
        snapshot_key: str,
        preserve_project_root_rules: bool = False,
        snapshot_root: Path | None = None,
    ) -> dict[str, Any]:
        source_dir = source_dir.resolve()
        project_root = self.get_project_root(project).resolve()
        snapshot_anchor = (snapshot_root or project_root).resolve()
        snapshot_dir = (snapshot_anchor / AUTO_SNAPSHOT_ROOT / snapshot_key).resolve()

        if snapshot_dir.exists():
            shutil.rmtree(snapshot_dir)
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        ensure_shared_path_to_root(snapshot_dir, snapshot_anchor)

        if not source_dir.exists():
            return {
                "snapshot_path": str(snapshot_dir),
                "snapshot_root": str(snapshot_anchor),
                "source_path": str(source_dir),
                "files_copied": 0,
                "source_exists": False,
                "preserve_project_root_rules": preserve_project_root_rules,
            }

        files_copied = 0
        reserved_names = (
            self.reserved_project_names(project)
            if preserve_project_root_rules
            else set()
        )
        for source_path in source_dir.rglob("*"):
            if source_path.is_dir():
                continue
            relative = source_path.relative_to(source_dir)
            if preserve_project_root_rules and relative.parts:
                first_part = relative.parts[0]
                if first_part in reserved_names:
                    continue
            if is_rollback_excluded_path(relative):
                continue
            # The workspace may hold its project's own symlinks (a Git worktree
            # does). One that leaves the workspace must not become ordinary
            # content here: a later restore would write it into the workspace.
            source_relative = relative
            if source_path.is_symlink():
                target = Path(os.path.realpath(source_path))
                if not target.is_relative_to(source_dir):
                    raise WorkspaceCopyRefused("workspace_copy_symlink", relative)
                source_relative = target.relative_to(source_dir)
            destination = snapshot_dir / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            ensure_shared_path_to_root(destination.parent, snapshot_anchor)
            copy_regular_file(source_dir, source_relative, destination)
            ensure_shared_permissions(destination)
            files_copied += 1

        return {
            "snapshot_path": str(snapshot_dir),
            "snapshot_root": str(snapshot_anchor),
            "source_path": str(source_dir),
            "files_copied": files_copied,
            "source_exists": True,
            "preserve_project_root_rules": preserve_project_root_rules,
        }

    def restore_workspace_snapshot(
        self,
        project: Project,
        target_dir: Path,
        *,
        snapshot_key: str,
        preserve_project_root_rules: bool = False,
        snapshot_root: Path | None = None,
    ) -> dict[str, Any]:
        project_root = self.get_project_root(project).resolve()
        return self.canonical_mutations.run_locked(
            project,
            project_root=project_root,
            operation="restore_workspace_snapshot",
            owner=f"snapshot:{snapshot_key}",
            fn=lambda: self.restore_workspace_snapshot_unlocked(
                project,
                target_dir,
                snapshot_key=snapshot_key,
                preserve_project_root_rules=preserve_project_root_rules,
                project_root=project_root,
                snapshot_root=snapshot_root,
            ),
        )

    def restore_workspace_snapshot_unlocked(
        self,
        project: Project,
        target_dir: Path,
        *,
        snapshot_key: str,
        preserve_project_root_rules: bool = False,
        project_root: Path | None = None,
        snapshot_root: Path | None = None,
    ) -> dict[str, Any]:
        target_dir = target_dir.resolve()
        project_root = project_root or self.get_project_root(project).resolve()
        snapshot_anchor = (snapshot_root or project_root).resolve()
        snapshot_dir = (snapshot_anchor / AUTO_SNAPSHOT_ROOT / snapshot_key).resolve()

        if not snapshot_dir.exists():
            return {
                "restored": False,
                "reason": "snapshot_missing",
                "snapshot_path": str(snapshot_dir),
                "snapshot_root": str(snapshot_anchor),
                "target_path": str(target_dir),
                "files_restored": 0,
            }

        target_dir.mkdir(parents=True, exist_ok=True)
        ensure_shared_path_to_root(target_dir, snapshot_anchor)
        snapshot_files = [
            path
            for path in snapshot_dir.rglob("*")
            if path.is_file()
            and not is_rollback_excluded_path(path.relative_to(snapshot_dir))
        ]
        current_workspace_files = [
            path
            for path in target_dir.rglob("*")
            if path.is_file()
            and not is_rollback_excluded_path(path.relative_to(target_dir))
        ]
        if not snapshot_files and current_workspace_files:
            return {
                "restored": False,
                "reason": "empty_snapshot_preserved_existing_workspace",
                "snapshot_path": str(snapshot_dir),
                "target_path": str(target_dir),
                "files_restored": 0,
                "current_workspace_files": len(current_workspace_files),
            }
        reserved_names = (
            self.reserved_project_names(project)
            if preserve_project_root_rules
            else set()
        )

        for child in list(target_dir.iterdir()):
            if preserve_project_root_rules and child.name in reserved_names:
                continue
            if is_rollback_excluded_path(Path(child.name)):
                continue
            if preserve_project_root_rules and child.name == AUTO_SNAPSHOT_DIR_NAME:
                continue
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink(missing_ok=True)

        files_restored = 0
        for snapshot_path in snapshot_files:
            relative = snapshot_path.relative_to(snapshot_dir)
            destination = target_dir / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            ensure_shared_path_to_root(destination.parent, snapshot_anchor)
            shutil.copy2(snapshot_path, destination)
            ensure_shared_permissions(destination)
            files_restored += 1

        return {
            "restored": True,
            "snapshot_path": str(snapshot_dir),
            "snapshot_root": str(snapshot_anchor),
            "target_path": str(target_dir),
            "files_restored": files_restored,
        }

    def discard_empty_snapshot_change_set_additions_unlocked(
        self,
        project: Project,
        target_dir: Path,
        change_set: dict[str, Any],
    ) -> dict[str, Any]:
        """Remove only added candidate files when an empty snapshot is safe.

        A project containing only protected runtime scaffolding has an empty
        review snapshot. In that case a full restore intentionally preserves
        the workspace. The canonical mutation owner may still roll back a
        captured candidate, but only when the Change Set is additions-only;
        modifications and deletions have no pre-run bytes to restore and fail
        closed.
        """

        if change_set.get("modified_files") or change_set.get("deleted_files"):
            raise ValueError(
                "empty snapshot cannot safely restore modified or deleted files"
            )

        target_dir = target_dir.resolve()
        project_root = self.get_project_root(project).resolve()
        try:
            target_dir.relative_to(project_root)
        except ValueError as exc:
            raise ValueError(
                "empty snapshot rollback target escapes project root"
            ) from exc

        removed_files: list[str] = []
        for raw_relative in sorted(set(change_set.get("added_files") or [])):
            if not isinstance(raw_relative, str) or not raw_relative:
                raise ValueError("empty snapshot rollback path is malformed")
            relative = Path(raw_relative)
            if (
                relative.is_absolute()
                or "\\" in raw_relative
                or ".." in relative.parts
                or is_rollback_excluded_path(relative)
                or TASK_REPORT_RE.match(relative.name)
            ):
                raise ValueError(
                    f"empty snapshot rollback path is outside the candidate boundary: {raw_relative}"
                )

            candidate = target_dir
            for part in relative.parts:
                candidate = candidate / part
                if candidate.is_symlink():
                    raise ValueError(
                        f"empty snapshot rollback path traverses a symlink: {raw_relative}"
                    )
            if candidate.exists():
                if not candidate.is_file():
                    raise ValueError(
                        f"empty snapshot rollback target is not a file: {raw_relative}"
                    )
                candidate.unlink()
                removed_files.append(raw_relative)

        return {
            "restored": True,
            "reason": "empty_snapshot_candidate_files_removed",
            "target_path": str(target_dir),
            "removed_files": removed_files,
            "files_restored": 0,
        }

    def retain_workspace_snapshot(
        self,
        project: Project,
        *,
        source_root: Path,
        snapshot_key: str,
    ) -> dict[str, Any]:
        """Persist only a review snapshot outside a disposable runtime workspace."""
        project_root = self.get_project_root(project).resolve()
        source_dir = (
            Path(source_root).resolve() / AUTO_SNAPSHOT_ROOT / snapshot_key
        ).resolve()
        target_dir = (project_root / AUTO_SNAPSHOT_ROOT / snapshot_key).resolve()
        if source_dir == target_dir:
            return {"retained": target_dir.exists(), "snapshot_path": str(target_dir)}
        if target_dir.exists():
            shutil.rmtree(target_dir)
        if not source_dir.exists():
            return {
                "retained": False,
                "reason": "snapshot_missing",
                "snapshot_path": str(target_dir),
            }
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source_dir, target_dir)
        ensure_shared_path_to_root(target_dir, project_root)
        for path in target_dir.rglob("*"):
            if path.is_file():
                ensure_shared_permissions(path)
        return {"retained": True, "snapshot_path": str(target_dir)}

    def delete_workspace_snapshot(
        self, project: Project, *, snapshot_key: str
    ) -> dict[str, Any]:
        snapshot_dir = (
            self.get_project_root(project) / AUTO_SNAPSHOT_ROOT / snapshot_key
        ).resolve()
        existed = snapshot_dir.exists()
        if existed:
            shutil.rmtree(snapshot_dir)
        return {"deleted": True, "existed": existed, "snapshot_path": str(snapshot_dir)}

    def cleanup_orphaned_workspace_snapshots(self, project: Project) -> dict[str, Any]:
        """Remove retained task snapshots with no unresolved captured change-set."""
        root = (self.get_project_root(project) / AUTO_SNAPSHOT_ROOT).resolve()
        if not root.exists():
            return {"removed": [], "count": 0}
        retained_keys = {
            record.base_snapshot_key
            for record in self.db.query(TaskExecutionChangeSet)
            .filter(
                TaskExecutionChangeSet.project_id == project.id,
                TaskExecutionChangeSet.disposition == "captured",
            )
            .all()
        }
        removed = []
        for snapshot_dir in root.iterdir():
            if not snapshot_dir.is_dir() or not snapshot_dir.name.startswith("task-"):
                continue
            if snapshot_dir.name in retained_keys:
                continue
            shutil.rmtree(snapshot_dir)
            removed.append(snapshot_dir.name)
        return {"removed": removed, "count": len(removed)}
