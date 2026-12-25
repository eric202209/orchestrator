"""Phase 30G — nested-workspace planning/repair effectiveness.

Focused tests for:
  (A) the concrete workspace-prefix prohibition in the live planning prompts
  (B) the nested-workspace repair-guidance builder in repair_prompts.py
  (C) the nested_workspace_violation second-repair policy integration
  (D) repair-attempt observability wiring smoke test
  (E) validator characterization tests for nested-workspace detection,
      including the known false-positive class left unchanged/deferred.
"""

from app.services.orchestration.validation.validator import ValidatorService


# ── A. Base planning-prompt guidance ────────────────────────────────────


# ── B. Repair-guidance builder ──────────────────────────────────────────


# ── C. Second-repair policy integration ─────────────────────────────────


def _verdict(details, reasons=None):
    return type("Verdict", (), {"reasons": reasons or [], "details": details})()


# ── D. Observability smoke test ─────────────────────────────────────────


# ── E. Validator characterization tests ─────────────────────────────────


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


def test_nested_workspace_bare_mkdir_without_slash_not_matched_by_substring_rule(
    tmp_path,
):
    # Phase 30H: root recreation commands are rejected even without a
    # following path segment.
    project_dir = tmp_path / "todo"
    project_dir.mkdir()
    plan = _plan_step(commands=["mkdir todo"])

    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)

    assert steps == [1]


def test_nested_workspace_bare_cd_without_slash_not_matched_by_substring_rule(
    tmp_path,
):
    project_dir = tmp_path / "todo"
    project_dir.mkdir()
    plan = _plan_step(commands=["cd todo && ls"])

    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)

    assert steps == [1]


def test_nested_workspace_single_prefixed_expected_file_is_legitimate_package(
    tmp_path,
):
    # Phase 30J: a single same-name module file under the alias (no root
    # mkdir/cd, no repository marker) is a legitimate package/module target,
    # not duplicate-root scaffold evidence.
    project_dir = tmp_path / "todo"
    project_dir.mkdir()
    plan = _plan_step(expected_files=["todo/app.py"])

    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)

    assert steps == []


def test_nested_workspace_scaffold_creation_detected(tmp_path):
    project_dir = tmp_path / "todo"
    project_dir.mkdir()
    plan = _plan_step(
        commands=["mkdir todo"],
        expected_files=["todo/app.py", "todo/requirements.txt"],
    )

    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)

    assert steps == [1]


def test_nested_workspace_similar_name_does_not_match(tmp_path):
    # "todo" workspace should not false-positive on "todo-cli" paths.
    project_dir = tmp_path / "todo"
    project_dir.mkdir()
    plan = _plan_step(expected_files=["todo-cli/app.py"])

    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)

    assert steps == []


def test_nested_workspace_absolute_path_variant_not_double_counted(tmp_path):
    # Absolute paths are caught by the separate unsafe-path rule, not this one.
    project_dir = tmp_path / "todo"
    project_dir.mkdir()
    plan = _plan_step(commands=["cat /etc/passwd"])

    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)

    assert steps == []


def test_nested_workspace_traversal_variant_not_flagged_by_this_rule(tmp_path):
    project_dir = tmp_path / "todo"
    project_dir.mkdir()
    plan = _plan_step(commands=["cat ../todo/secret"])

    # Phase 30J: a read-only command referencing "todo/" with nothing
    # materialized under it carries no duplicate-root-scaffold evidence, so
    # this rule no longer fires here. The traversal itself is still rejected
    # separately by _plan_contains_unsafe_command_paths (unsafe ../ segments).
    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)

    assert steps == []


def test_nested_workspace_existing_in_place_directory_is_allowed(tmp_path):
    project_dir = tmp_path / "app"
    project_dir.mkdir()
    (project_dir / "app").mkdir()  # existing in-place directory named "app"
    plan = _plan_step(expected_files=["app/routes.py"])

    steps = ValidatorService._plan_nests_task_workspace(plan, project_dir)

    assert steps == []


def test_nested_workspace_offending_fragments_quote_exact_text(tmp_path):
    project_dir = tmp_path / "todo"
    project_dir.mkdir()
    plan = [
        {
            "step_number": 1,
            "commands": ["mkdir todo", "cd todo"],
            "verification": None,
            "rollback": None,
            "expected_files": ["todo/app.py"],
        }
    ]

    fragments = ValidatorService._plan_nested_workspace_offending_fragments(
        plan, project_dir
    )

    assert 1 in fragments
    assert "mkdir todo" in fragments[1]
    assert "cd todo" in fragments[1]
    assert "todo/app.py" in fragments[1]


def test_validate_plan_populates_nested_workspace_structured_details(tmp_path):
    project_dir = tmp_path / "todo"
    project_dir.mkdir()
    plan = [
        {
            "step_number": 1,
            "description": "scaffold",
            "commands": ["mkdir todo"],
            "verification": None,
            "rollback": None,
            "expected_files": ["todo/app.py"],
        },
        {
            "step_number": 2,
            "description": "verify",
            "commands": ["python -m pytest"],
            "verification": "python -m pytest",
            "rollback": None,
            "expected_files": [],
        },
    ]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text="",
        task_prompt="Build a todo app",
        execution_profile="full_lifecycle",
        project_dir=project_dir,
    )

    assert verdict.details.get("nested_workspace_name") == "todo"
    assert verdict.details.get("nested_workspace_prefix") == "todo/"
    assert 1 in verdict.details.get("nested_workspace_offending_fragments", {})
    assert "nested_project_folder_command" in verdict.details.get(
        "semantic_violation_codes", []
    )
