"""Phase 30J — package-vs-root intent semantics and repair-outcome integrity.

Focused regression coverage for the two Phase 30I defects:

  (A) legitimate same-name packages/directories were falsely rejected as
      duplicate project roots.
  (B) structured repair-outcome metadata could report a target violation as
      resolved while the final authoritative diagnostics still contained it.
"""

from __future__ import annotations

from app.services.orchestration.validation.validator import ValidatorService


def _plan_step(**kwargs):
    step = {
        "step_number": 1,
        "description": "step",
        "commands": [],
        "verification": None,
        "rollback": None,
        "expected_files": [],
    }
    step.update(kwargs)
    return [step]


def _verdict(details, reasons=None):
    return type("Verdict", (), {"reasons": reasons or [], "details": details})()


def _events_ctx():
    events: list[tuple[str, str, dict]] = []
    ctx = type(
        "Ctx",
        (),
        {
            "session_id": 1,
            "task_id": 2,
            "emit_live": staticmethod(
                lambda level, message, metadata=None: events.append(
                    (level, message, metadata)
                )
            ),
        },
    )()
    return ctx, events


# ── Package-versus-root intent ──────────────────────────────────────────


def test_new_same_name_python_package_allowed(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(
        expected_files=[
            "inventory_api/__init__.py",
            "inventory_api/routes.py",
            "inventory_api/service.py",
        ]
    )
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == []


def test_existing_same_name_python_package_allowed(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    (project_dir / "inventory_api").mkdir()
    plan = _plan_step(expected_files=["inventory_api/routes.py"])
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == []


def test_same_name_package_with_root_level_pyproject_allowed(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(
        expected_files=[
            "pyproject.toml",
            "inventory_api/__init__.py",
            "inventory_api/service.py",
        ]
    )
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == []


def test_same_name_package_plus_root_level_tests_allowed(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(
        expected_files=[
            "tests/test_service.py",
            "inventory_api/__init__.py",
            "inventory_api/service.py",
        ]
    )
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == []


def test_duplicate_root_mkdir_rejected(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(commands=["mkdir inventory_api"])
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == [1]


def test_duplicate_root_cd_rejected(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(commands=["cd inventory_api"])
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == [1]


def test_alias_prefixed_independent_pyproject_rejected(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(
        expected_files=[
            "inventory_api/pyproject.toml",
            "inventory_api/__init__.py",
        ]
    )
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == [1]


def test_alias_prefixed_full_scaffold_rejected(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(
        expected_files=[
            "inventory_api/src/main.py",
            "inventory_api/tests/test_main.py",
            "inventory_api/README.md",
        ]
    )
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == [1]


def test_similar_but_non_identical_alias_allowed(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(expected_files=["inventory_api_v2/__init__.py"])
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == []


def test_existing_legitimate_package_not_rejected_via_full_validate(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    (project_dir / "inventory_api").mkdir()
    (project_dir / "inventory_api" / "__init__.py").write_text("")
    plan = [
        {
            "step_number": 1,
            "description": "Add a route",
            "commands": [],
            "ops": [
                {
                    "op": "write_file",
                    "path": "inventory_api/routes.py",
                    "content": "def list_items():\n    return []\n",
                }
            ],
            "verification": 'python -c "import inventory_api.routes"',
            "rollback": None,
            "expected_files": ["inventory_api/routes.py"],
        }
    ]
    verdict = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Add a route",
        execution_profile="full_lifecycle",
        project_dir=project_dir,
    )
    assert "nested_project_folder_command" not in (
        verdict.details.get("semantic_violation_codes") or []
    )


def test_new_legitimate_semantic_package_not_rejected_via_full_validate(tmp_path):
    project_dir = tmp_path / "inventory_api_i1"
    project_dir.mkdir()
    plan = [
        {
            "step_number": 1,
            "description": "Create the package",
            "commands": [],
            "ops": [
                {
                    "op": "write_file",
                    "path": "inventory_api_i1/__init__.py",
                    "content": "",
                },
                {
                    "op": "write_file",
                    "path": "inventory_api_i1/routes.py",
                    "content": "def list_items():\n    return []\n",
                },
                {
                    "op": "write_file",
                    "path": "inventory_api_i1/service.py",
                    "content": "def get_items():\n    return []\n",
                },
            ],
            "verification": 'python -c "import inventory_api_i1"',
            "rollback": None,
            "expected_files": [
                "inventory_api_i1/__init__.py",
                "inventory_api_i1/routes.py",
                "inventory_api_i1/service.py",
            ],
        }
    ]
    verdict = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Create a small Python API package",
        execution_profile="full_lifecycle",
        project_dir=project_dir,
    )
    assert "nested_project_folder_command" not in (
        verdict.details.get("semantic_violation_codes") or []
    )
    assert not verdict.details.get("nested_project_root_steps")


def test_numeric_child_directory_allowed(tmp_path):
    project_dir = tmp_path / "1"
    project_dir.mkdir()
    plan = _plan_step(expected_files=["fixtures/1/sample.json"])
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == []


def test_numeric_duplicate_root_scaffold_rejected(tmp_path):
    project_dir = tmp_path / "1"
    project_dir.mkdir()
    plan = _plan_step(commands=["mkdir 1", "cd 1"])
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)
    assert steps == [1]


def test_absolute_path_still_rejected(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(expected_files=["/etc/passwd"])
    invalid = ValidatorService._plan_contains_unsafe_paths(plan)
    assert invalid == ["/etc/passwd"]


def test_traversal_path_still_rejected(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(expected_files=["../outside/secret.py"])
    invalid = ValidatorService._plan_contains_unsafe_paths(plan)
    assert invalid == ["../outside/secret.py"]


def test_genuine_root_recreation_still_produces_actionable_fragments(tmp_path):
    project_dir = tmp_path / "inventory_api"
    project_dir.mkdir()
    plan = _plan_step(
        commands=["mkdir inventory_api"],
        expected_files=["inventory_api/pyproject.toml"],
    )
    verdict = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="task",
        execution_profile="full_lifecycle",
        project_dir=project_dir,
    )
    fragments = verdict.details.get("nested_workspace_offending_fragments") or {}
    assert fragments.get(1)


def test_corrected_fragments_strip_prefix_not_legitimate_package_paths(tmp_path):
    from app.services.orchestration.validation.rules.core_paths import (
        _plan_nested_workspace_corrected_fragments,
    )

    fragments = {1: ["mkdir inventory_api", "inventory_api/pyproject.toml"]}
    aliases = {1: "inventory_api"}
    corrected = _plan_nested_workspace_corrected_fragments(fragments, aliases)
    assert corrected[1] == ["remove `mkdir inventory_api`", "pyproject.toml"]


# ── Repair outcome integrity ────────────────────────────────────────────
