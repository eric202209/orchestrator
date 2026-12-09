"""P47-CORE-13-R1: preserve the original baseline across reused workspaces."""

from pathlib import Path
from types import SimpleNamespace

from app.services.orchestration.execution.runtime import (
    pre_run_baseline,
    reused_workspace_baseline_source,
    snapshot_workspace_before_run,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.workspace.changeset_service import ChangesetService
from app.services.workspace.workspace_snapshot_service import WorkspaceSnapshotService


def test_reused_workspace_snapshot_copies_the_original_baseline(tmp_path: Path):
    root = tmp_path / "project"
    module = root / "pkg" / "mod.py"
    module.parent.mkdir(parents=True)
    module.write_text("def existing():\n    return 1\n", encoding="utf-8")

    service = object.__new__(WorkspaceSnapshotService)
    service.get_project_root = lambda _project: root
    project = SimpleNamespace(id=1)

    first = snapshot_workspace_before_run(
        service,
        project,
        7,
        root,
        task_execution_id=101,
        preserve_project_root_rules=False,
    )
    module.write_text(
        "def existing():\n    return 1\n\ndef incomplete():\n    pass\n",
        encoding="utf-8",
    )
    new_module = root / "pkg" / "new.py"
    new_module.write_text("def new_incomplete():\n    pass\n", encoding="utf-8")

    resumed = snapshot_workspace_before_run(
        service,
        project,
        7,
        root,
        task_execution_id=202,
        preserve_project_root_rules=False,
        source_dir=Path(first["snapshot_path"]),
    )

    resumed_module = Path(resumed["snapshot_path"]) / "pkg" / "mod.py"
    assert "incomplete" not in resumed_module.read_text(encoding="utf-8")

    changesets = object.__new__(ChangesetService)
    changesets.get_project_root = lambda _project: root
    change_set = changesets.build_task_execution_change_set(
        SimpleNamespace(id=1, tasks=[]),
        SimpleNamespace(id=7, task_subfolder=None),
        task_execution_id=202,
        snapshot_key="task-7-execution-202-pre-run",
        target_dir=root,
        preserve_project_root_rules=False,
    )
    assert change_set["snapshot_exists"] is True
    assert change_set["modified_files"] == ["pkg/mod.py"]
    assert change_set["added_files"] == ["pkg/new.py"]

    plan = [
        {
            "step_number": 1,
            "description": "Fix pkg/mod.py",
            "commands": [],
            "verification": "true",
            "expected_files": ["pkg/mod.py"],
            "ops": [],
        }
    ]
    completion_evidence = {
        "summary_generated": True,
        "execution_results_count": 1,
        "reported_changed_files": ["pkg/mod.py", "pkg/new.py"],
        "change_set": {
            "target_path": str(root),
            "added_files": ["pkg/new.py"],
            "modified_files": ["pkg/mod.py"],
            "deleted_files": [],
            **pre_run_baseline(root, 7, 202),
        },
    }
    completion = ValidatorService.validate_task_completion(
        project_dir=root,
        plan=plan,
        task_prompt="Update the helper",
        execution_profile="full_lifecycle",
        workspace_consistency={},
        completion_evidence=completion_evidence,
    )
    assert completion.status == "rejected"
    assert any("introduced by this Task" in reason for reason in completion.reasons)

    module.write_text("def existing():\n    return 2\n", encoding="utf-8")
    new_module.write_text("def new_complete():\n    return 1\n", encoding="utf-8")
    corrected = ValidatorService.validate_task_completion(
        project_dir=root,
        plan=plan,
        task_prompt="Update the helper",
        execution_profile="full_lifecycle",
        workspace_consistency={},
        completion_evidence=completion_evidence,
    )
    assert not corrected.details.get("placeholder_reasons", [])


class _Query:
    def __init__(self, value):
        self.value = value

    def filter(self, *_args):
        return self

    def order_by(self, *_args):
        return self

    def first(self):
        return self.value


class _DB:
    def __init__(self, value):
        self.value = value

    def query(self, _model):
        return _Query(self.value)


def test_reused_baseline_source_is_the_first_attempt_snapshot(tmp_path: Path):
    root = tmp_path / "project"
    original = root / ".agent" / "auto-snapshots" / "task-7-execution-101-pre-run"
    original.mkdir(parents=True)
    prior = SimpleNamespace(id=101)

    source = reused_workspace_baseline_source(
        _DB(prior),
        session_id=1,
        task_id=7,
        task_execution_id=202,
        target_dir=root,
    )

    assert source == original


def test_reused_baseline_source_is_unavailable_when_original_snapshot_is_missing(
    tmp_path: Path,
):
    source = reused_workspace_baseline_source(
        _DB(SimpleNamespace(id=101)),
        session_id=1,
        task_id=7,
        task_execution_id=202,
        target_dir=tmp_path / "project",
    )

    assert source is None
