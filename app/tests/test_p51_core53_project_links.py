"""A symlink to a project file is not a second file that changed."""

from __future__ import annotations

import os
import shutil
from types import SimpleNamespace

import pytest

from app.services.orchestration.validation.workspace_guard import (
    compute_workspace_checksum,
    detect_scope_violations,
)
from app.services.workspace.changeset_service import ChangesetService

DOC = "docs/index.rst"


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    (root / "docs").mkdir(parents=True)
    (root / DOC).write_text("Guide\n")
    (root / "docs/other.rst").write_text("Guide\n")
    (root / "README.rst").symlink_to(DOC)
    return root


def _violations(root, change, allowed=(DOC,)):
    before = compute_workspace_checksum(root)
    change()
    return detect_scope_violations(root, list(allowed), before)


def test_an_authorized_change_behind_a_link_is_one_change(workspace):
    change = lambda: (workspace / DOC).write_text("New\n")  # noqa: E731
    assert _violations(workspace, change) == []


def test_an_unauthorized_change_through_a_link_is_seen_at_the_file(workspace):
    change = lambda: (workspace / "README.rst").write_text("New\n")  # noqa: E731
    assert _violations(workspace, change, allowed=["README.rst"]) == [DOC]


@pytest.mark.parametrize("replacement", ["file", "docs/other.rst"])
def test_a_replaced_link_is_a_change_even_with_the_same_content(workspace, replacement):
    link = workspace / "README.rst"

    def change():
        link.unlink()
        if replacement == "file":
            link.write_text("Guide\n")
        else:
            link.symlink_to(replacement)

    assert _violations(workspace, change) == ["README.rst"]


@pytest.mark.parametrize("target", ["../outside.txt", ".git/config"])
def test_a_link_to_an_unobserved_file_keeps_its_content_check(workspace, target):
    file = workspace / target
    file.parent.mkdir(exist_ok=True)
    file.write_text("a\n")
    (workspace / "link").symlink_to(target)
    change = lambda: file.write_text("b\n")  # noqa: E731
    assert _violations(workspace, change) == ["link"]


@pytest.mark.parametrize("project_link", ["same", "none", "other"])
def test_the_change_set_holds_the_file_and_not_its_link(
    tmp_path, workspace, project_link
):
    project = tmp_path / "project"
    shutil.copytree(workspace, project, symlinks=True)
    if project_link != "same":
        (project / "README.rst").unlink()
    if project_link == "other":
        (project / "README.rst").symlink_to("docs/other.rst")
    # The snapshot holds the content of a link, not the link.
    snapshot = workspace / ".agent/auto-snapshots/run"
    shutil.copytree(project, snapshot)
    if project_link == "none":
        shutil.copy(project / DOC, snapshot / "README.rst")
    (workspace / DOC).write_text("New\n")
    service = ChangesetService(None)
    service.get_project_root = lambda _project: project

    change_set = service.build_task_execution_change_set(
        SimpleNamespace(id=1),
        SimpleNamespace(id=2),
        task_execution_id=3,
        snapshot_key="run",
        target_dir=workspace,
        preserve_project_root_rules=False,
    )

    link = [] if project_link == "same" else ["README.rst"]
    assert change_set["modified_files"] == [*link, DOC]
    assert os.path.islink(workspace / "README.rst")


@pytest.mark.parametrize("target", ["other", "missing", "../outside"])
def test_a_redirected_directory_link_is_a_change(workspace, target):
    (workspace / "other").mkdir()
    (workspace.parent / "outside").mkdir()
    link = workspace / "manual"
    link.symlink_to("docs")

    def change():
        link.unlink()
        link.symlink_to(target)

    assert _violations(workspace, change) == ["manual"]
    assert _violations(workspace, lambda: None) == []
