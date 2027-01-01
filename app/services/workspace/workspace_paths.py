"""Shared workspace path contracts for task workspace services."""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import Session

from app.models import Project
from app.services.workspace.project_isolation_service import (
    _slugify_workspace_name,
    resolve_project_workspace_path,
)

RUNTIME_METADATA_FILENAME = "runtime.json"

HYDRATION_EXCLUDED_NAMES = {
    ".agent",
    ".openclaw",  # legacy dir name; kept as migration guard for existing projects
    # Phase 23D-1: a Runtime Workspace (git worktree) has its own `.git`
    # gitlink *file* at its root; hydration previously walked the source
    # project's `.git` directory tree and tried to mkdir over that file,
    # raising a raw FileExistsError before any step executed. `.git` is
    # never task content, so it is excluded the same way `.agent` already is.
    ".git",
    ".venv",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    "site-packages",
    "venv",
    # .gitignore is orchestrator scaffolding (written by ensure_project_gitignore_guard)
    # and must not count as user content for the has_existing_files workspace review.
    ".gitignore",
    # Task Execution Sandbox recovery metadata must never enter durable workspace content.
    RUNTIME_METADATA_FILENAME,
    # OpenClaw's own per-workspace agent-identity/onboarding scaffold,
    # written whenever an agent's configured workspace matches the
    # project root (Phase 22B dogfood finding) — not user/task content.
    "BOOTSTRAP.md",
    "HEARTBEAT.md",
    "IDENTITY.md",
    "SOUL.md",
    "TOOLS.md",
    "USER.md",
}
# Kept separate from hydration exclusions so legitimate project-owned
# AGENTS.md files remain visible; the content predicate below identifies only
# the executor-generated OpenClaw onboarding copy.
RUNTIME_SCAFFOLD_FILENAME = "AGENTS.md"
OPENCLAW_RUNTIME_SCAFFOLD_HEADER = "# AGENTS.md - Your Workspace"
LEGACY_BASELINE_DIR_NAME = ".project-baseline"
AUTO_SNAPSHOT_ROOT = ".agent/auto-snapshots"
AUTO_SNAPSHOT_DIR_NAME = "auto-snapshots"
PROMOTED_WORKSPACE_ARCHIVE_ROOT = ".agent/promoted-workspace-archive"
# Beside the candidate files of a Change Set: what they held before.
ORIGINALS_DIR_NAME = "originals"
REJECTED_CHANGE_ARCHIVE_ROOT = ".agent/rejected-change-archive"
RETAINED_WORKSPACE_ARCHIVE_ROOT = ".agent/retained-workspace-archive"
REQUESTED_CHANGES_ARCHIVE_ROOT = ".agent/requested-changes-archive"
TASK_REPORT_ROOT = ".agent/task-reports"
TASK_REPORT_RE = re.compile(r"^task_report_\d+\.md$", re.IGNORECASE)

PROJECT_GITIGNORE_GUARD_START = "# BEGIN OpenClaw workspace guard"
PROJECT_GITIGNORE_GUARD_END = "# END OpenClaw workspace guard"
PROJECT_GITIGNORE_GUARD_LINES = [
    ".agent/",
    "__pycache__/",
    "node_modules/",
    ".venv/",
    "venv/",
    ".pytest_cache/",
    # OpenClaw writes its own per-workspace agent-identity/onboarding
    # scaffold into whatever directory an agent's configured workspace
    # points at (see openclaw_service.py agent-workspace-matching). When
    # that directory is a real project's git root, these files must not
    # count as tracked project content (Phase 22B dogfood finding).
    ".openclaw/",
    "BOOTSTRAP.md",
    "HEARTBEAT.md",
    "IDENTITY.md",
    "SOUL.md",
    "TOOLS.md",
    "USER.md",
]


def resolve_project_root(project: Project, db: Session) -> Path:
    """Resolve the canonical workspace root for a project."""
    raw_workspace_path = str(project.workspace_path or "").strip()
    explicit_candidate = Path(raw_workspace_path).expanduser()
    if explicit_candidate.is_absolute():
        explicit_path = explicit_candidate.resolve()
        project_slug = _slugify_workspace_name(project.name or "")
        if explicit_path.name == project_slug:
            return explicit_path
        nested_candidate = explicit_path / project_slug
        if nested_candidate.exists():
            return nested_candidate.resolve()
        return explicit_path
    return resolve_project_workspace_path(
        project.workspace_path,
        project.name,
        db=db,
    )


def is_hydration_excluded_path(relative_path: Path) -> bool:
    return any(part in HYDRATION_EXCLUDED_NAMES for part in relative_path.parts)


def is_executor_runtime_scaffold(path: Path) -> bool:
    """Identify OpenClaw's generated onboarding AGENTS.md by provenance."""

    path = Path(path)
    if path.name != RUNTIME_SCAFFOLD_FILENAME or not path.is_file():
        return False
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return content.startswith(OPENCLAW_RUNTIME_SCAFFOLD_HEADER) and (
        "This folder is home. Treat it that way." in content
    )


class WorkspaceCopyRefused(Exception):
    """A project copy met an entry it must not read or write through.

    The refusal is decided by the files on disk, so the same attempt is refused
    again: ``failure_category`` is the existing no-retry containment category.
    """

    failure_category = "execution_route_refused"

    def __init__(self, reason: str, path: Path | str):
        super().__init__(f"{reason}: {path}")
        self.reason = reason


def _open_nofollow(
    name: Path | str, flags: int, *, dir_fd: int | None, label: Path, mode: int = 0o600
) -> int:
    try:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=dir_fd)
    except OSError as exc:
        # A symlink, or a directory that stopped being one.
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise WorkspaceCopyRefused("workspace_copy_symlink", label) from None
        raise


def _open_directory(name: Path | str, *, dir_fd: int | None, label: Path) -> int:
    return _open_nofollow(
        name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=dir_fd, label=label
    )


def _copy_entry(name: str, dir_fd: int, destination: Path, label: Path) -> None:
    source_fd = _open_nofollow(
        name, os.O_RDONLY | os.O_NONBLOCK, dir_fd=dir_fd, label=label
    )
    with os.fdopen(source_fd, "rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise WorkspaceCopyRefused("workspace_copy_special_file", label)
        target_fd = _open_nofollow(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            dir_fd=None,
            label=label,
        )
        with os.fdopen(target_fd, "wb") as target:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fchmod(target.fileno(), stat.S_IMODE(metadata.st_mode))
            os.utime(target.fileno(), ns=(metadata.st_atime_ns, metadata.st_mtime_ns))


def copy_regular_file(root: Path, relative: Path, destination: Path) -> None:
    """Copy ``root/relative`` without reading through any symlink below ``root``.

    Every segment is opened relative to its parent's descriptor with
    ``O_NOFOLLOW``, so replacing one during the copy is refused, not followed.
    Directories above the resolved ``root`` are trusted.
    """

    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or ".." in parts:
        raise WorkspaceCopyRefused("workspace_copy_path_invalid", relative)
    directory = _open_directory(
        os.path.realpath(root), dir_fd=None, label=Path(relative)
    )
    try:
        for part in parts[:-1]:
            child = _open_directory(part, dir_fd=directory, label=Path(relative))
            os.close(directory)
            directory = child
        _copy_entry(parts[-1], directory, destination, Path(relative))
    finally:
        os.close(directory)


def copy_project_tree(
    source: Path,
    destination: Path,
    *,
    ignore: Callable[[Path], bool],
    skip_symlinks: bool = False,
) -> None:
    """Copy regular files and directories; refuse (or skip) every symlink.

    Same descriptor discipline as :func:`copy_regular_file`. A refusal can leave
    a partial ``destination``, which the caller must discard.
    """

    def walk(directory: int, target: Path, relative: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        for name in sorted(os.listdir(directory)):
            entry = relative / name
            if ignore(entry):
                continue
            mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
            if stat.S_ISLNK(mode):
                if skip_symlinks:
                    continue
                raise WorkspaceCopyRefused("workspace_copy_symlink", entry)
            if stat.S_ISDIR(mode):
                child = _open_directory(name, dir_fd=directory, label=entry)
                try:
                    walk(child, target / name, entry)
                finally:
                    os.close(child)
            else:
                _copy_entry(name, directory, target / name, entry)
        os.chmod(target, stat.S_IMODE(os.fstat(directory).st_mode))

    root = _open_directory(os.path.realpath(source), dir_fd=None, label=Path(source))
    try:
        walk(root, Path(destination), Path())
    finally:
        os.close(root)
