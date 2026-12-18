"""Project-scoped mutation locks for canonical-root write operations."""

from __future__ import annotations

import json
import hashlib
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional


class ProjectMutationLockError(RuntimeError):
    def __init__(self, *, project_id: int, operation: str, lock_path: Path):
        self.project_id = project_id
        self.operation = operation
        self.lock_path = lock_path
        super().__init__(
            "Project already has active canonical-root writer/execution in progress. "
            f"Wait for the current writer to finish, then retry. "
            f"project_id={project_id} operation={operation} lock_path={lock_path}"
        )


class ProjectPublicationUnresolvedError(ProjectMutationLockError):
    """A publication attempt in this project root has no recorded outcome.

    P50-CORE-20: the published files may be partially or wholly changed while
    the Change Set is not recorded as promoted. No canonical-root writer,
    execution, publication or Reject may use or restore this tree until an
    operator reconciles it and removes the witness. It subclasses the lock
    conflict so existing callers refuse without retry or recovery reruns.
    """

    def __init__(self, *, project_id: int, operation: str, lock_path: Path):
        witness_path = publication_attempt_path(lock_path.parent.parent.parent)
        self.witness_path = witness_path
        self.witness = read_publication_attempt(lock_path.parent.parent.parent)
        RuntimeError.__init__(
            self,
            f"{PUBLICATION_UNRESOLVED}: a publication into this project has no "
            "recorded outcome; the project files may be partially published. "
            "Reconcile them manually, then remove the witness. "
            f"project_id={project_id} operation={operation} witness={witness_path}",
        )
        self.project_id = project_id
        self.operation = operation
        self.lock_path = lock_path


PUBLICATION_UNRESOLVED = "publication_unresolved"
PUBLICATION_ATTEMPT_RELATIVE_PATH = Path(".agent") / "publication-attempt.json"


def publication_attempt_path(project_root: Path) -> Path:
    return Path(project_root).resolve() / PUBLICATION_ATTEMPT_RELATIVE_PATH


def read_publication_attempt(project_root: Path) -> Optional[dict]:
    """The durable publication-attempt witness of a project root, if any."""

    path = publication_attempt_path(project_root)
    if path.parent.is_symlink():
        # P50-CORE-20-R1: a redirected control directory cannot prove that no
        # attempt is unresolved; fail closed instead of reading through it.
        return {"unreadable": True, "reason": "control_directory_symlink"}
    if not os.path.lexists(path):
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        value = {}
    # An unreadable witness is still a witness: fail closed.
    return value if isinstance(value, dict) and value else {"unreadable": True}


def write_publication_attempt(project_root: Path, attempt: dict) -> Path:
    """Durably record a publication attempt before its first project write."""

    path = publication_attempt_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or not path.parent.is_dir():
        raise OSError(
            f"publication witness directory is not a real directory: {path.parent}"
        )
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(attempt, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    try:
        path.chmod(0o666)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    return path


def clear_publication_attempt(project_root: Path, *, task_execution_id: int) -> bool:
    """Remove the witness once the attempt's outcome is durably recorded."""

    current = read_publication_attempt(project_root)
    if not current or current.get("task_execution_id") != task_execution_id:
        return False
    publication_attempt_path(project_root).unlink(missing_ok=True)
    return True


def _lock_path_for_project_root(project_root: Path) -> Path:
    resolved_root = project_root.resolve()
    workspace_key = hashlib.sha256(str(resolved_root).encode("utf-8")).hexdigest()[:16]
    return (
        resolved_root / ".agent" / "locks" / f"workspace-{workspace_key}.mutation.lock"
    )


def _ensure_lock_dir(lock_dir: Path) -> None:
    """Create the lock directory while tolerating concurrent empty-dir cleanup.

    A releasing writer removes empty ``.agent/locks`` directories.  Another
    writer can therefore observe ``FileExistsError`` from ``Path.mkdir`` and
    then lose the directory before ``pathlib`` checks ``exist_ok``.  Retry
    only when the path disappeared; a real non-directory collision remains an
    error.
    """
    for attempt in range(8):
        try:
            lock_dir.mkdir(parents=True, exist_ok=True)
            return
        except FileExistsError:
            if lock_dir.is_dir():
                return
            if lock_dir.exists() or attempt == 7:
                raise
            time.sleep(0)


def _pid_is_alive(pid: object) -> bool:
    try:
        value = int(pid)
        if value <= 0:
            return False
        os.kill(value, 0)
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    return True


def _read_lock_metadata(lock_path: Path) -> dict:
    try:
        value = json.loads(lock_path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _lock_can_be_reclaimed(
    lock_path: Path, *, now: float, stale_after_seconds: int
) -> bool:
    metadata = _read_lock_metadata(lock_path)
    if "pid" in metadata:
        # Age never overrides a live owner; long-running executions remain
        # protected until their token-owning context exits.
        return not _pid_is_alive(metadata.get("pid"))
    try:
        created_at = float(
            metadata.get("created_at_epoch") or lock_path.stat().st_mtime
        )
    except (OSError, TypeError, ValueError):
        return False
    return bool(created_at and now - created_at > stale_after_seconds)


@contextmanager
def project_mutation_lock(
    *,
    project_id: int,
    project_root: Path,
    operation: str,
    owner: Optional[str] = None,
    stale_after_seconds: int = 60 * 60 * 6,
    wait_timeout_seconds: float = 2.0,
    poll_interval_seconds: float = 0.1,
) -> Iterator[Path]:
    project_root = project_root.resolve()
    lock_path = _lock_path_for_project_root(project_root)
    lock_dir = lock_path.parent
    _ensure_lock_dir(lock_dir)
    try:
        lock_dir.chmod(0o777)
    except (PermissionError, FileNotFoundError):
        # Windows-mounted project folders can reject chmod even when the
        # directory is writable. A releasing concurrent writer can also remove
        # the empty lock directory after mkdir and before chmod. The atomic
        # lock file creation below recreates it when needed and is the
        # authority; chmod is only a permissive-mode best effort.
        pass
    token = str(uuid.uuid4())
    now = time.time()

    metadata = {
        "project_id": project_id,
        "operation": operation,
        "owner": owner,
        "token": token,
        "pid": os.getpid(),
        "resolved_project_root": str(project_root),
        "created_at_epoch": now,
    }
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    deadline = time.monotonic() + max(0.0, wait_timeout_seconds)
    while True:
        if lock_path.exists() and _lock_can_be_reclaimed(
            lock_path, now=time.time(), stale_after_seconds=stale_after_seconds
        ):
            lock_path.unlink(missing_ok=True)
            continue
        try:
            fd = os.open(lock_path, flags, 0o666)
            break
        except FileNotFoundError:
            _ensure_lock_dir(lock_dir)
        except FileExistsError as exc:
            if time.monotonic() >= deadline:
                raise ProjectMutationLockError(
                    project_id=project_id,
                    operation=operation,
                    lock_path=lock_path,
                ) from exc
            time.sleep(max(0.01, poll_interval_seconds))

    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(metadata, handle)
    try:
        lock_path.chmod(0o666)
    except OSError:
        pass

    try:
        if read_publication_attempt(project_root) is not None:
            raise ProjectPublicationUnresolvedError(
                project_id=project_id, operation=operation, lock_path=lock_path
            )
        yield lock_path
    finally:
        try:
            current = json.loads(lock_path.read_text(encoding="utf-8") or "{}")
        except (OSError, json.JSONDecodeError):
            current = {}
        if current.get("token") == token:
            lock_path.unlink(missing_ok=True)
        for path in (lock_dir, lock_dir.parent):
            try:
                path.rmdir()
            except OSError:
                pass
