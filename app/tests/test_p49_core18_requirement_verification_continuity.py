"""P49-CORE-18 provider-free requirement/verification continuity controls."""

from pathlib import Path

from app.services.orchestration.phases.planning_repair_arbitration_control import (
    preserve_repair_verification_obligations,
)
from app.services.orchestration.types import ValidationVerdict
from app.services.orchestration.validation.validator import ValidatorService
from app.tests.test_phase36_maint_gr7_candidate_semantic_verification_authority import (
    SUBSTANTIVE_PASS,
    _Runtime,
    _hold_payload,
    _seed_auto_publish,
)


def test_planning_repair_preserves_dropped_step_verification_obligation():
    previous_plan = [
        {
            "step_number": 1,
            "description": "Implement the requested behavior",
            "commands": [],
            "verification": "python -m pytest -q tests/test_behavior.py",
            "expected_files": ["app.py"],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "app.py",
                    "old": "before",
                    "new": "after",
                }
            ],
        }
    ]
    repaired_plan = [
        {
            **previous_plan[0],
            "verification": None,
        }
    ]

    preserved = preserve_repair_verification_obligations(
        previous_plan,
        repaired_plan,
    )

    assert preserved["restored_steps"] == [1]
    assert preserved["unresolved_steps"] == []
    assert preserved["plan"][0]["verification"] == previous_plan[0]["verification"]


def test_planning_repair_reports_removed_verification_step_as_unresolved():
    previous_plan = [
        {
            "step_number": 2,
            "verification": "python -m pytest -q tests/test_behavior.py",
        }
    ]

    preserved = preserve_repair_verification_obligations(previous_plan, [])

    assert preserved["restored_steps"] == []
    assert preserved["unresolved_steps"] == [2]


def test_existing_tests_passing_is_not_task_specific_behavioral_acceptance(
    tmp_path: Path,
):
    project_dir = tmp_path / "existing-tests-only"
    (project_dir / "tests").mkdir(parents=True)
    (project_dir / "app.py").write_text(
        "def status():\n    return 'brokn'\n",
        encoding="utf-8",
    )
    (project_dir / "tests/test_app.py").write_text(
        "from app import status\n\n\ndef test_status_exists():\n    assert callable(status)\n",
        encoding="utf-8",
    )

    verdict = ValidatorService.validate_task_completion(
        project_dir=project_dir,
        plan=[
            {
                "step_number": 1,
                "description": "Implement the requested status behavior",
                "commands": [],
                "verification": "python -m pytest -q tests/test_app.py",
                "expected_files": ["app.py"],
                "ops": [],
            }
        ],
        task_prompt="Fix status() so it returns the requested value.",
        execution_profile="full_lifecycle",
        title="Fix status behavior",
        acceptance_task_prompt="Fix status() so it returns the requested value.",
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["app.py"],
            "change_set": {
                "added_files": [],
                "modified_files": ["app.py"],
                "deleted_files": [],
            },
            "run_candidate_checks": True,
            "include_static_checks": False,
        },
    )

    evidence = verdict.details["validation_evidence"]
    assert verdict.accepted
    assert evidence["task_behavior_verification"]["status"] == "existing_tests_only"
    assert evidence["task_behavior_verification"]["task_specific"] is False
    assert evidence["verification_insufficient"] is True


def test_model_declared_regression_test_identity_and_outcome_are_retained(
    tmp_path: Path,
):
    project_dir = tmp_path / "declared-regression"
    (project_dir / "tests").mkdir(parents=True)
    (project_dir / "app.py").write_text(
        "def status():\n    return 'ready'\n",
        encoding="utf-8",
    )
    test_path = project_dir / "tests/test_app.py"
    test_path.write_text(
        "from app import status\n\n\ndef test_status_behavior():\n    assert callable(status)\n",
        encoding="utf-8",
    )

    verdict = ValidatorService.validate_task_completion(
        project_dir=project_dir,
        plan=[
            {
                "step_number": 1,
                "description": "Implement the requested status behavior",
                "commands": [],
                "verification": "python -m pytest -q tests/test_app.py",
                "expected_files": ["app.py", "tests/test_app.py"],
                "ops": [],
            }
        ],
        task_prompt="Fix status() so it returns the requested value.",
        execution_profile="full_lifecycle",
        title="Fix status behavior",
        acceptance_task_prompt="Fix status() so it returns the requested value.",
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["app.py", "tests/test_app.py"],
            "change_set": {
                "added_files": [],
                "modified_files": ["app.py", "tests/test_app.py"],
                "deleted_files": [],
            },
            "run_candidate_checks": True,
            "include_static_checks": False,
        },
    )

    evidence = verdict.details["validation_evidence"]
    behavioral = evidence["task_behavior_verification"]
    assert verdict.accepted
    assert behavioral["status"] == "model_declared_regression_test_passed"
    assert behavioral["model_declared"] is True
    assert behavioral["task_specific"] is False
    assert evidence["verification_insufficient"] is False


def test_non_python_behavioral_check_keeps_actual_step_outcome(
    tmp_path: Path,
):
    project_dir = tmp_path / "non-python-behavior"
    project_dir.mkdir()
    (project_dir / "app.js").write_text(
        "export function status() { return 'ready'; }\n",
        encoding="utf-8",
    )

    verdict = ValidatorService.validate_task_completion(
        project_dir=project_dir,
        plan=[
            {
                "step_number": 1,
                "description": "Implement the requested JavaScript behavior",
                "commands": [],
                "verification": "node app.js",
                "expected_files": ["app.js"],
                "ops": [],
            }
        ],
        task_prompt="Fix the JavaScript status behavior.",
        execution_profile="full_lifecycle",
        title="Fix JavaScript status behavior",
        acceptance_task_prompt="Fix the JavaScript status behavior.",
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["app.js"],
            "step_verification_results": [
                {
                    "step_number": 1,
                    "status": "success",
                    "verification_output": "status behavior passed",
                }
            ],
            "change_set": {
                "added_files": [],
                "modified_files": ["app.js"],
                "deleted_files": [],
            },
            "run_candidate_checks": True,
            "include_static_checks": False,
        },
    )

    behavioral = verdict.details["validation_evidence"]["task_behavior_verification"]
    assert behavioral["status"] == "model_declared_behavioral_check_passed"
    assert behavioral["step_verification_results"][0]["status"] == "success"
    assert behavioral["step_verification_results"][0]["verification_output"] == (
        "status behavior passed"
    )


def test_explicit_task_acceptance_is_task_specific_when_it_passes(
    tmp_path: Path,
):
    project_dir = tmp_path / "explicit-acceptance"
    (project_dir / "tests").mkdir(parents=True)
    (project_dir / "app.py").write_text(
        "def status():\n    return 'ready'\n",
        encoding="utf-8",
    )
    (project_dir / "tests/test_app.py").write_text(
        "from app import status\n\n\ndef test_status():\n    assert status() == 'ready'\n",
        encoding="utf-8",
    )
    requirement = (
        "Fix status() behavior.\n\n"
        "Acceptance criteria:\n"
        "- `pytest -q tests/test_app.py` passes."
    )

    verdict = ValidatorService.validate_task_completion(
        project_dir=project_dir,
        plan=[
            {
                "step_number": 1,
                "description": "Implement the requested status behavior",
                "commands": [],
                "verification": "python -m pytest -q tests/test_app.py",
                "expected_files": ["app.py"],
                "ops": [],
            }
        ],
        task_prompt=requirement,
        execution_profile="full_lifecycle",
        title="Fix status behavior",
        acceptance_task_prompt=requirement,
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["app.py"],
            "change_set": {
                "added_files": [],
                "modified_files": ["app.py"],
                "deleted_files": [],
            },
            "run_candidate_checks": True,
            "run_task_acceptance_checks": True,
            "include_static_checks": False,
        },
    )

    behavioral = verdict.details["validation_evidence"]["task_behavior_verification"]
    assert behavioral["status"] == "explicit_acceptance_passed"
    assert behavioral["task_specific"] is True
    assert verdict.details["validation_evidence"]["verification_insufficient"] is False


def test_non_behavioral_documentation_task_does_not_require_regression_test(
    tmp_path: Path,
):
    project_dir = tmp_path / "documentation-task"
    project_dir.mkdir()
    (project_dir / "README.md").write_text(
        "# Updated documentation\n", encoding="utf-8"
    )

    verdict = ValidatorService.validate_task_completion(
        project_dir=project_dir,
        plan=[
            {
                "step_number": 1,
                "description": "Update the documentation",
                "commands": [],
                "verification": "test -f README.md",
                "expected_files": ["README.md"],
                "ops": [],
            }
        ],
        task_prompt="Update the README documentation.",
        execution_profile="full_lifecycle",
        title="Update documentation",
        acceptance_task_prompt="Update the README documentation.",
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["README.md"],
            "step_verification_results": [{"step_number": 1, "status": "success"}],
            "change_set": {
                "added_files": [],
                "modified_files": ["README.md"],
                "deleted_files": [],
            },
            "run_candidate_checks": True,
            "include_static_checks": False,
        },
    )

    behavioral = verdict.details["validation_evidence"]["task_behavior_verification"]
    assert behavioral["status"] == "not_applicable"
    assert behavioral["task_specific"] is False
    assert verdict.details["validation_evidence"]["verification_insufficient"] is False


def test_environment_blocked_behavioral_verification_is_not_success(
    tmp_path: Path,
):
    project_dir = tmp_path / "environment-blocked"
    project_dir.mkdir()
    (project_dir / "app.py").write_text(
        "def status():\n    return 'ready'\n",
        encoding="utf-8",
    )

    verdict = ValidatorService.validate_task_completion(
        project_dir=project_dir,
        plan=[
            {
                "step_number": 1,
                "description": "Implement the requested behavior",
                "commands": [],
                "verification": "python -m pytest -q tests/test_app.py",
                "expected_files": ["app.py"],
                "ops": [],
            }
        ],
        task_prompt="Fix the requested behavior.",
        execution_profile="full_lifecycle",
        title="Fix behavior",
        acceptance_task_prompt="Fix the requested behavior.",
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["app.py"],
            "change_set": {
                "added_files": [],
                "modified_files": ["app.py"],
                "deleted_files": [],
            },
            "verification_environment_blocked": {
                "command": "python -m pytest -q tests/test_app.py",
                "reason": "sandbox_module_unavailable:whatever",
            },
        },
    )

    behavioral = verdict.details["validation_evidence"]["task_behavior_verification"]
    assert behavioral["status"] == "environment_blocked"
    assert not verdict.accepted
    assert verdict.details["validation_evidence"]["verification_insufficient"] is True


def test_review_projection_retains_behavioral_verification_limitation(
    db_session,
    tmp_path: Path,
    monkeypatch,
):
    verdict = ValidationVerdict(
        stage="task_completion",
        status="warning",
        profile="implementation",
        reasons=["Task-specific behavioral verification remains unresolved"],
        details={
            "expected_core_files": ["README.md"],
            "validation_evidence": {
                "verification_insufficient": True,
                "task_behavior_verification": {
                    "status": "existing_tests_only",
                    "task_specific": False,
                    "model_declared": False,
                    "limitation": "passing existing tests does not establish task-specific behavior",
                },
            },
        },
    )

    result, ctx, project_root = _seed_auto_publish(
        db_session,
        tmp_path,
        monkeypatch,
        _Runtime({"output": SUBSTANTIVE_PASS}),
        verdict,
    )

    assert result["status"] == "completed"
    assert not (project_root / "README.md").exists()
    payload = _hold_payload(db_session, ctx)
    projected = payload["review_decision"]["task_behavior_verification"]
    assert projected["status"] == "existing_tests_only"
    assert projected["task_specific"] is False
