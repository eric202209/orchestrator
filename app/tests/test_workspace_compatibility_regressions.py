from __future__ import annotations

from app.services.orchestration.validation.workspace_checks import (
    assess_plan_workspace_compatibility,
)


def test_resume_compatibility_ignores_future_expected_files_before_first_step(
    tmp_path,
):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "index.html").write_text("<html></html>", encoding="utf-8")

    plan = [
        {
            "step_number": 1,
            "description": "Inspect workspace",
            "commands": ["ls -la"],
            "verification": "test -f index.html",
            "expected_files": [],
        },
        {
            "step_number": 2,
            "description": "Create final validation script",
            "ops": [
                {
                    "op": "write_file",
                    "path": "validate_project.py",
                    "content": "print('ok')\n",
                }
            ],
            "verification": "python validate_project.py",
            "expected_files": ["validate_project.py"],
        },
    ]

    compatibility = assess_plan_workspace_compatibility(
        project_dir=project_dir,
        plan=plan,
        completed_step_count=0,
    )

    assert compatibility["compatible"] is True
    assert compatibility["expected_core_files"] == []


def test_resume_compatibility_checks_expected_files_after_completed_steps(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "index.html").write_text("<html></html>", encoding="utf-8")

    plan = [
        {
            "step_number": 1,
            "description": "Create validation script",
            "ops": [
                {
                    "op": "write_file",
                    "path": "validate_project.py",
                    "content": "print('ok')\n",
                }
            ],
            "verification": "python validate_project.py",
            "expected_files": ["validate_project.py"],
        },
    ]

    compatibility = assess_plan_workspace_compatibility(
        project_dir=project_dir,
        plan=plan,
        completed_step_count=1,
    )

    assert compatibility["compatible"] is False
    assert compatibility["expected_core_files"] == ["validate_project.py"]


def test_checkpoint_refuses_lost_existing_file_append_before_continuation(tmp_path):
    project_dir = tmp_path / "fresh-runtime-workspace"
    project_dir.mkdir()
    (project_dir / "app.py").write_text("baseline = True\n", encoding="utf-8")
    plan = [
        {
            "step_number": 1,
            "ops": [
                {"op": "append_file", "path": "app.py", "content": "done = True\n"}
            ],
            "expected_files": ["app.py"],
        },
        {"step_number": 2, "ops": [], "expected_files": []},
    ]
    restored_results = [{"status": "success", "files_changed": ["app.py"]}]

    # The CORE-25 entering verdict omitted execution-result continuity and
    # accepted the fresh baseline. Passing the persisted checkpoint evidence
    # now produces an explicit refusal before the restored cursor can advance.
    entering = assess_plan_workspace_compatibility(
        project_dir=project_dir, plan=plan, completed_step_count=1
    )
    corrected = assess_plan_workspace_compatibility(
        project_dir=project_dir,
        plan=plan,
        completed_step_count=1,
        completed_step_results=restored_results,
    )

    assert entering["compatible"] is True
    assert corrected["compatible"] is False
    assert (
        corrected["disposition"] == "checkpoint_incompatible_source_continuity_unproven"
    )
    assert corrected["source_continuity_proven"] is False
    assert (
        not (project_dir / "app.py")
        .read_text(encoding="utf-8")
        .endswith("done = True\n")
    )


def test_checkpoint_refuses_created_file_lost_and_preserves_existing_guard(tmp_path):
    project_dir = tmp_path / "fresh-runtime-workspace"
    project_dir.mkdir()
    plan = [
        {
            "step_number": 1,
            "ops": [{"op": "write_file", "path": "created.py", "content": "x = 1\n"}],
            "expected_files": ["created.py"],
        }
    ]

    compatibility = assess_plan_workspace_compatibility(
        project_dir=project_dir,
        plan=plan,
        completed_step_count=1,
        completed_step_results=[{"status": "success", "files_changed": ["created.py"]}],
    )

    assert compatibility["compatible"] is False
    assert (
        compatibility["disposition"]
        == "checkpoint_incompatible_source_continuity_unproven"
    )


def test_checkpoint_allows_read_only_completed_step_without_mutation_evidence(tmp_path):
    project_dir = tmp_path / "workspace"
    project_dir.mkdir()
    (project_dir / "app.py").write_text("value = 1\n", encoding="utf-8")
    plan = [{"step_number": 1, "expected_files": ["app.py"]}]

    compatibility = assess_plan_workspace_compatibility(
        project_dir=project_dir,
        plan=plan,
        completed_step_count=1,
        completed_step_results=[{"status": "success", "files_changed": []}],
    )

    assert compatibility["compatible"] is True


def test_checkpoint_refuses_mutation_even_when_workspace_identity_looks_retained(
    tmp_path,
):
    project_dir = tmp_path / "retained-workspace"
    project_dir.mkdir()
    (project_dir / "app.py").write_text(
        "baseline = True\ndone = True\n", encoding="utf-8"
    )
    plan = [
        {
            "step_number": 1,
            "ops": [
                {"op": "append_file", "path": "app.py", "content": "done = True\n"}
            ],
            "expected_files": ["app.py"],
        }
    ]

    compatibility = assess_plan_workspace_compatibility(
        project_dir=project_dir,
        plan=plan,
        completed_step_count=1,
        completed_step_results=[
            {
                "status": "success",
                "files_changed": ["app.py"],
                "workspace_identity": str(project_dir.resolve()),
            }
        ],
    )

    assert compatibility["compatible"] is False
    assert compatibility["source_continuity_proven"] is False


def test_checkpoint_refuses_ambiguous_or_multiple_completed_operations(tmp_path):
    project_dir = tmp_path / "workspace"
    project_dir.mkdir()
    plan = [
        {
            "step_number": 1,
            "ops": [{"op": "append_file", "path": "app.py", "content": "one\n"}],
        },
        {
            "step_number": 2,
            "ops": [
                {"op": "replace_in_file", "path": "app.py", "old": "one", "new": "two"}
            ],
        },
        {"step_number": 3, "commands": ["python -m pytest"]},
    ]

    multiple = assess_plan_workspace_compatibility(
        project_dir=project_dir,
        plan=plan,
        completed_step_count=2,
        completed_step_results=[
            {"status": "success", "files_changed": ["app.py"]},
            {"status": "success", "files_changed": ["app.py"]},
        ],
    )
    ambiguous = assess_plan_workspace_compatibility(
        project_dir=project_dir,
        plan=plan,
        completed_step_count=1,
        completed_step_results=[],
    )
    missing_mutation_evidence = assess_plan_workspace_compatibility(
        project_dir=project_dir,
        plan=plan,
        completed_step_count=1,
        completed_step_results=[{"status": "success"}],
    )

    assert multiple["compatible"] is False
    assert multiple["unproven_steps"] == [
        "step_1_source_continuity_unproven",
        "step_2_source_continuity_unproven",
    ]
    assert ambiguous["compatible"] is False
    assert "completed_step_results_missing" in ambiguous["unproven_steps"]
    assert missing_mutation_evidence["compatible"] is False
    assert (
        "step_1_mutation_evidence_missing"
        in missing_mutation_evidence["unproven_steps"]
    )
