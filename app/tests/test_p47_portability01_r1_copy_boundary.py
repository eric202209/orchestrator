"""P47-PORTABILITY-01-R1: project copies never read through a symlink.

Production copy owners on temporary directories with harmless sentinel files.
"""

from __future__ import annotations

from pathlib import Path
import os
import subprocess

import pytest

from app.models import Project, Task, TaskStatus
from app.services.orchestration.validation.path_authority import PathAuthorityError
from app.services.orchestration.execution.sandbox_gateway import (
    build_workspace_snapshot,
)
from app.services.tasks.service import TaskService
from app.services.workspace import workspace_paths
from app.services.workspace.task_sandbox_allocator import (
    TaskSandboxError,
    allocate_task_sandbox,
)

SENTINEL = "OUTSIDE-PROJECT-SENTINEL"


@pytest.fixture
def outside(tmp_path):
    directory = tmp_path / "outside"
    directory.mkdir()
    (directory / "secret.txt").write_text(SENTINEL)
    return directory


@pytest.fixture
def project_root(tmp_path):
    root = tmp_path / "copy-project"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_bytes(b"x = 1\n\x00\xff")
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "run.sh").chmod(0o755)
    (root / "empty").mkdir()
    return root


def _allocate(project_root, tmp_path, execution=7):
    return allocate_task_sandbox(
        project_root,
        project_id=1,
        task_execution_id=execution,
        runtime_root=tmp_path / "runtime",
    )


def _leaked(*roots: Path) -> list[str]:
    """Regular files holding the sentinel, without following any link."""

    return [
        str(Path(base) / name)
        for root in roots
        for base, _dirs, names in os.walk(root)
        for name in names
        if not (Path(base) / name).is_symlink()
        and SENTINEL.encode() in (Path(base) / name).read_bytes()
    ]


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _commit(root: Path) -> None:
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")


def _records(db, root: Path, **task_fields):
    project = Project(name=root.name, workspace_path=str(root))
    db.add(project)
    db.flush()
    task = Task(
        project_id=project.id,
        title="Task",
        status=TaskStatus.PENDING,
        plan_position=1,
        **task_fields,
    )
    db.add(task)
    db.commit()
    return project, task


# A to F, J: non-Git Runtime Workspace allocation --------------------------


@pytest.mark.parametrize(
    "link, target",
    [
        ("notes.txt", "{outside}/secret.txt"),
        ("escape.txt", "../outside/secret.txt"),
        ("pkg/deep.txt", "../../outside/secret.txt"),
        ("data", "{outside}"),
        ("pkg/data", "../../outside"),
        ("alias.py", "pkg/mod.py"),
        ("alias_dir", "pkg"),
        ("broken.txt", "missing.txt"),
        ("cycle", "cycle"),
        ("pkg/up", ".."),
    ],
)
def test_allocation_refuses_every_symlink_and_leaves_nothing(
    tmp_path, project_root, outside, link, target
):
    (project_root / link).symlink_to(target.format(outside=outside))

    with pytest.raises(TaskSandboxError, match="workspace_copy_symlink") as refused:
        _allocate(project_root, tmp_path)

    assert refused.value.failure_category == "execution_route_refused"
    assert _leaked(tmp_path / "runtime") == []
    assert not (tmp_path / "runtime" / "tasks" / "1" / "7").exists()
    # The same TaskExecution can be allocated once the project is corrected.
    (project_root / link).unlink()
    assert _allocate(project_root, tmp_path).path.is_dir()


def test_allocation_refuses_a_fifo_without_hanging(tmp_path, project_root):
    os.mkfifo(project_root / "pipe")
    with pytest.raises(TaskSandboxError, match="workspace_copy_special_file"):
        _allocate(project_root, tmp_path)
    assert not (tmp_path / "runtime" / "tasks" / "1" / "7").exists()


def test_excluded_toolchain_symlink_is_not_copied_or_refused(
    tmp_path, project_root, outside
):
    (project_root / "venv" / "bin").mkdir(parents=True)
    (project_root / "venv" / "bin" / "python3").symlink_to(outside / "secret.txt")
    (project_root / "node_modules").symlink_to(outside)
    sandbox = _allocate(project_root, tmp_path)
    assert not (sandbox.path / "venv").exists()
    assert not os.path.lexists(sandbox.path / "node_modules")


# G: replacement between inspection and opening -----------------------------


def test_file_replaced_by_symlink_before_open_is_refused(
    tmp_path, project_root, outside, monkeypatch
):
    real = workspace_paths._copy_entry

    def swap(name, dir_fd, destination, label):
        if name == "mod.py":
            (project_root / "pkg" / "mod.py").unlink()
            (project_root / "pkg" / "mod.py").symlink_to(outside / "secret.txt")
        real(name, dir_fd, destination, label)

    monkeypatch.setattr(workspace_paths, "_copy_entry", swap)
    with pytest.raises(TaskSandboxError, match="workspace_copy_symlink"):
        _allocate(project_root, tmp_path)
    assert _leaked(tmp_path / "runtime") == []


@pytest.mark.parametrize("when", ["before_open", "after_open"])
def test_directory_replaced_by_symlink_never_yields_outside_content(
    tmp_path, project_root, outside, monkeypatch, when
):
    (outside / "mod.py").write_text(SENTINEL)
    real = workspace_paths._open_directory

    def swap(name, *, dir_fd, label):
        def replace():
            (project_root / "pkg").rename(tmp_path / "moved")
            (project_root / "pkg").symlink_to(outside)

        if name == "pkg" and when == "before_open":
            replace()
        descriptor = real(name, dir_fd=dir_fd, label=label)
        if name == "pkg" and when == "after_open":
            replace()
        return descriptor

    monkeypatch.setattr(workspace_paths, "_open_directory", swap)
    if when == "before_open":
        with pytest.raises(TaskSandboxError, match="workspace_copy_symlink"):
            _allocate(project_root, tmp_path)
    else:
        # The open descriptor still names the original directory.
        sandbox = _allocate(project_root, tmp_path)
        assert (sandbox.path / "pkg" / "mod.py").read_bytes() == b"x = 1\n\x00\xff"
    assert _leaked(tmp_path / "runtime") == []


# H, L: ordinary project ----------------------------------------------------


def test_ordinary_project_copies_exactly(tmp_path, project_root):
    (project_root / ".agent").mkdir()
    (project_root / ".agent" / "state").write_text("x")
    before = build_workspace_snapshot(project_root.resolve())

    sandbox = _allocate(project_root, tmp_path)

    assert (sandbox.path / "pkg" / "mod.py").read_bytes() == b"x = 1\n\x00\xff"
    assert os.access(sandbox.path / "run.sh", os.X_OK)
    assert (sandbox.path / "empty").is_dir()
    assert not (sandbox.path / ".agent").exists()
    assert (
        build_workspace_snapshot(sandbox.path.resolve(), task_sandbox_root=True)
        == before
    )


# I: Git projects, hydration and the pre-run snapshot -----------------------


def test_git_allocation_keeps_tracked_symlink_as_symlink(tmp_path, project_root):
    (project_root / "alias.py").symlink_to("pkg/mod.py")
    _commit(project_root)
    sandbox = _allocate(project_root, tmp_path)
    assert sandbox.is_git and (sandbox.path / "alias.py").is_symlink()


def test_hydration_never_dereferences_an_untracked_symlink(
    db_session, tmp_path, project_root, outside
):
    _commit(project_root)
    (project_root / "untracked.txt").symlink_to(outside / "secret.txt")
    project, task = _records(db_session, project_root)
    sandbox = _allocate(project_root, tmp_path)

    with pytest.raises(Exception, match="workspace_copy_symlink"):
        TaskService(db_session).hydrate_task_workspace(project, task, sandbox.path)
    assert _leaked(tmp_path / "runtime") == []


def test_hydration_never_writes_through_a_tracked_escaping_symlink(
    db_session, tmp_path, project_root, outside
):
    # Resolves from the project, dangles from the Runtime Workspace.
    (project_root / "link.txt").symlink_to("../outside/secret.txt")
    _commit(project_root)
    project, task = _records(db_session, project_root)
    sandbox = _allocate(project_root, tmp_path)
    (sandbox.path.parent / "outside").mkdir()

    TaskService(db_session).hydrate_task_workspace(project, task, sandbox.path)

    assert _leaked(tmp_path / "runtime") == []
    assert (sandbox.path / "link.txt").is_symlink()
    assert list((sandbox.path.parent / "outside").iterdir()) == []


def test_hydration_refuses_a_prior_task_folder_outside_the_project(
    db_session, tmp_path, project_root, outside
):
    (project_root / "prior").symlink_to(outside)
    project, task = _records(db_session, project_root)
    target = tmp_path / "target"
    service = TaskService(db_session)
    with pytest.raises(Exception, match="workspace_copy_outside_project"):
        service._copy_tree_into_target(
            project, (project_root / "prior").resolve(), target, True
        )
    assert _leaked(tmp_path / "target") == []
    assert task.id


@pytest.mark.parametrize("target", ["{outside}/secret.txt", "../outside/secret.txt"])
def test_pre_run_snapshot_refuses_a_symlink_leaving_the_workspace(
    db_session, tmp_path, project_root, outside, target
):
    (project_root / "link.txt").symlink_to(target.format(outside=outside))
    project, _task = _records(db_session, project_root)
    with pytest.raises(Exception, match="workspace_copy_symlink"):
        TaskService(db_session).create_workspace_snapshot(
            project, project_root, snapshot_key="k", snapshot_root=project_root
        )
    assert _leaked(project_root) == []


def test_pre_run_snapshot_keeps_existing_contained_symlink_behavior(
    db_session, project_root
):
    (project_root / "alias.py").symlink_to("pkg/mod.py")
    project, _task = _records(db_session, project_root)
    result = TaskService(db_session).create_workspace_snapshot(
        project, project_root, snapshot_key="k", snapshot_root=project_root
    )
    copied = Path(result["snapshot_path"]) / "alias.py"
    assert copied.read_bytes() == b"x = 1\n\x00\xff"


# K: promotion and rebuild --------------------------------------------------


def _promotable(db, project_root):
    project, task = _records(
        db, project_root, task_subfolder="task-1", workspace_status="promoted"
    )
    source = project_root / "task-1"
    source.mkdir()
    (source / "a_new.py").write_text("new\n")
    return project, task, source


@pytest.mark.parametrize("link", ["z_notes.txt", "z_dir"])
def test_whole_task_promotion_refuses_before_publishing_anything(
    db_session, project_root, outside, link
):
    project, task, source = _promotable(db_session, project_root)
    (source / link).symlink_to(outside if link == "z_dir" else outside / "secret.txt")
    with pytest.raises(PathAuthorityError, match="publication_source_unsafe"):
        TaskService(db_session).baselines.promote_task_into_baseline_unlocked(
            project, task, enforce_publication_authority=False
        )
    assert not (project_root / "a_new.py").exists()
    assert _leaked(project_root) == []


def test_rebuild_refuses_before_clearing_the_baseline(
    db_session, project_root, outside
):
    project, _task, source = _promotable(db_session, project_root)
    (source / "notes.txt").symlink_to(outside / "secret.txt")
    with pytest.raises(PathAuthorityError, match="publication_source_unsafe"):
        TaskService(db_session).rebuild_project_baseline(project)
    assert (project_root / "pkg" / "mod.py").exists()
    assert _leaked(project_root) == []


def test_promotion_refuses_a_task_folder_outside_the_project(
    db_session, project_root, outside
):
    project, task = _records(db_session, project_root, task_subfolder="task-1")
    (project_root / "task-1").symlink_to(outside)
    with pytest.raises(PathAuthorityError, match="publication_source_unsafe"):
        TaskService(db_session).baselines.promote_task_into_baseline_unlocked(
            project, task, enforce_publication_authority=False
        )
    assert _leaked(project_root) == []


def test_ordinary_promotion_is_unchanged(db_session, project_root):
    project, task, source = _promotable(db_session, project_root)
    (source / "a_new.py").chmod(0o755)
    result = TaskService(db_session).baselines.promote_task_into_baseline_unlocked(
        project, task, enforce_publication_authority=False
    )
    assert result["files_copied"] == 1
    assert (project_root / "a_new.py").read_text() == "new\n"
    assert os.access(project_root / "a_new.py", os.X_OK)


# Provider-bound planning view ----------------------------------------------


def test_planning_view_leaves_symlinks_out(tmp_path, project_root, outside):
    (project_root / "notes.txt").symlink_to(outside / "secret.txt")
    (project_root / "data").symlink_to(outside)
    view = tmp_path / "view"
    workspace_paths.copy_project_tree(
        project_root, view, ignore=lambda _relative: False, skip_symlinks=True
    )
    assert (view / "pkg" / "mod.py").is_file()
    assert not os.path.lexists(view / "notes.txt")
    assert not os.path.lexists(view / "data")
