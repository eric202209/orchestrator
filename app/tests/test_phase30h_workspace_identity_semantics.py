"""Phase 30H planner-facing workspace identity and path semantics."""

from pathlib import Path

from app.services.orchestration.execution.runtime import build_runtime_executor_context
from app.services.workspace.task_sandbox_allocator import TaskSandbox
from app.services.workspace.workspace_paths import RUNTIME_METADATA_FILENAME
from app.services.orchestration.planning.workspace_identity import (
    PlannerWorkspaceIdentity,
)
from app.services.orchestration.validation.rules.core_paths import (
    _plan_nests_task_workspace,
)
from app.services.orchestration.validation.validator import ValidatorService


def _identity(tmp_path: Path, *, logical_name: str = "inventory-api"):
    project_workspace = tmp_path / "inventory-api"
    runtime_workspace = tmp_path / "runtime" / "tasks" / "17" / "42"
    project_workspace.mkdir(parents=True)
    runtime_workspace.mkdir(parents=True)
    return PlannerWorkspaceIdentity.from_paths(
        project_workspace=project_workspace,
        physical_runtime_root=runtime_workspace,
        logical_project_name=logical_name,
    )


def _plan(*, commands=None, expected_files=None):
    return [
        {
            "step_number": 1,
            "description": "Implement the requested change",
            "commands": commands or [],
            "verification": "python -m pytest",
            "rollback": None,
            "expected_files": expected_files or [],
        }
    ]


def test_identity_separates_project_workspace_from_numeric_runtime_root(tmp_path):
    identity = _identity(tmp_path)

    assert identity.project_workspace_root.name == "inventory-api"
    assert identity.physical_runtime_root.name == "42"
    assert identity.physical_runtime_basename == "42"
    assert identity.logical_project_name == "inventory-api"
    assert "42" in identity.forbidden_root_aliases
    assert "inventory-api" in identity.forbidden_root_aliases


def test_numeric_runtime_alias_is_rejected_when_it_recreates_the_root(tmp_path):
    identity = _identity(tmp_path)
    plan = _plan(commands=["mkdir -p 42", "cd 42"], expected_files=["42/app.py"])

    assert _plan_nests_task_workspace(
        plan, identity.physical_runtime_root, workspace_identity=identity
    ) == [1]
    verdict = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Build the inventory API",
        execution_profile="full_lifecycle",
        project_dir=identity.physical_runtime_root,
        workspace_identity=identity,
    )

    assert (
        "nested_project_folder_command" in verdict.details["semantic_violation_codes"]
    )
    assert verdict.details["physical_runtime_basename"] == "42"
    assert verdict.details["logical_project_name"] == "inventory-api"
    assert verdict.details["offending_root_alias"] == "42"
    assert "42/app.py" in verdict.details["offending_fragments"][1]
    assert "app.py" in verdict.details["corrected_fragments"][1]


def test_redundant_new_alias_mkdir_and_cd_are_rejected(tmp_path):
    identity = _identity(tmp_path)
    plan = _plan(commands=["mkdir inventory-api", "cd inventory-api"])

    assert _plan_nests_task_workspace(
        plan, identity.physical_runtime_root, workspace_identity=identity
    ) == [1]


def test_existing_semantic_package_directory_is_allowed(tmp_path):
    identity = _identity(tmp_path)
    (identity.physical_runtime_root / "inventory-api").mkdir()
    plan = _plan(
        commands=["python -m pytest inventory-api/tests"],
        expected_files=["inventory-api/routes.py"],
    )

    assert (
        _plan_nests_task_workspace(
            plan, identity.physical_runtime_root, workspace_identity=identity
        )
        == []
    )


def test_existing_numeric_child_directory_is_allowed(tmp_path):
    identity = _identity(tmp_path)
    (identity.physical_runtime_root / "42").mkdir()
    plan = _plan(expected_files=["42/fixtures.py"])

    assert (
        _plan_nests_task_workspace(
            plan, identity.physical_runtime_root, workspace_identity=identity
        )
        == []
    )


def test_numeric_child_path_without_root_recreation_intent_is_allowed(tmp_path):
    identity = _identity(tmp_path)
    plan = _plan(expected_files=["42/fixture.py"])

    assert (
        _plan_nests_task_workspace(
            plan, identity.physical_runtime_root, workspace_identity=identity
        )
        == []
    )


def test_similar_alias_is_allowed(tmp_path):
    identity = _identity(tmp_path)
    plan = _plan(expected_files=["inventory-api-cli/routes.py"])

    assert (
        _plan_nests_task_workspace(
            plan, identity.physical_runtime_root, workspace_identity=identity
        )
        == []
    )


def test_absolute_and_traversal_guards_remain_rejected(tmp_path):
    identity = _identity(tmp_path)
    absolute_plan = _plan(expected_files=["/etc/passwd"])
    traversal_plan = _plan(commands=["cat ../secrets.txt"])

    assert ValidatorService._plan_contains_unsafe_paths(absolute_plan)
    assert ValidatorService._plan_contains_unsafe_command_paths(traversal_plan)


def test_execution_context_still_uses_physical_runtime_root(tmp_path):
    project_workspace = tmp_path / "inventory-api"
    runtime_workspace = tmp_path / "runtime" / "tasks" / "17" / "42"
    project_workspace.mkdir(parents=True)
    runtime_workspace.mkdir(parents=True)
    (runtime_workspace / RUNTIME_METADATA_FILENAME).write_text(
        '{"base_commit": null}\n', encoding="utf-8"
    )
    sandbox = TaskSandbox(
        path=runtime_workspace,
        project_id=9,
        task_execution_id=42,
        executor="local_openclaw",
        is_git=False,
    )
    context = build_runtime_executor_context(
        sandbox=sandbox,
        project_workspace=project_workspace,
        executor="local_openclaw",
        project_id=9,
        task_execution_id=42,
    )

    assert context.project_workspace == project_workspace
    assert context.runtime_workspace == runtime_workspace
