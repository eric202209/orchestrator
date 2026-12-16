"""P50-CORE-04 ordinary-Task verification sufficiency integration regression."""

from __future__ import annotations

import json
from pathlib import Path

from app.models import TaskCheckpoint, TaskExecutionChangeSet
from app.services.orchestration.validation.validator import ValidatorService
from app.tests.test_phase36_maint_psc_publication_safety_certification import (
    EVALUATOR_PASS,
    _run_worker,
)


def test_real_worker_ordinary_task_holds_existing_tests_only_candidate(
    db_session, tmp_path, monkeypatch
):
    """Task description, not acceptance authority, must reach CORE-18."""

    calls = []
    original_validate = ValidatorService.validate_task_completion

    def capture_validate(**kwargs):
        calls.append(kwargs)
        return original_validate(**kwargs)

    monkeypatch.setattr(
        ValidatorService,
        "validate_task_completion",
        staticmethod(capture_validate),
    )
    result, ids = _run_worker(
        db_session,
        tmp_path,
        monkeypatch,
        evaluator=EVALUATOR_PASS,
        real_completion_validation=True,
    )

    checkpoint = (
        db_session.query(TaskCheckpoint)
        .filter(
            TaskCheckpoint.task_id == ids.task,
            TaskCheckpoint.checkpoint_type == "validation_task_completion",
        )
        .order_by(TaskCheckpoint.id.desc())
        .first()
    )
    record = (
        db_session.query(TaskExecutionChangeSet)
        .filter(TaskExecutionChangeSet.task_execution_id == ids.te)
        .one()
    )
    evidence = json.loads(checkpoint.state_snapshot)["details"]["validation_evidence"]

    assert result["status"] == "completed"
    assert calls
    assert all(call["acceptance_task_prompt"] is None for call in calls)
    assert all(call["description"] == "Set VALUE to 2 in app.py" for call in calls)
    assert evidence["task_behavior_verification"]["requirement_present"] is True
    assert evidence["task_behavior_verification"]["status"] == "existing_tests_only"
    assert evidence["verification_insufficient"] is True
    assert record.review_decision["reason"] == (
        "verification_insufficient_for_auto_promotion"
    )
    assert record.review_decision["publication_eligible"] is False
    assert record.disposition == "captured"


def test_real_worker_template_hold_retains_underlying_verification_limitation(
    db_session, tmp_path, monkeypatch
):
    result, ids = _run_worker(
        db_session,
        tmp_path,
        monkeypatch,
        evaluator=EVALUATOR_PASS,
        real_completion_validation=True,
        template_id="dependency-config-change",
    )

    checkpoint = (
        db_session.query(TaskCheckpoint)
        .filter(
            TaskCheckpoint.task_id == ids.task,
            TaskCheckpoint.checkpoint_type == "validation_task_completion",
        )
        .order_by(TaskCheckpoint.id.desc())
        .first()
    )
    record = (
        db_session.query(TaskExecutionChangeSet)
        .filter(TaskExecutionChangeSet.task_execution_id == ids.te)
        .one()
    )
    evidence = json.loads(checkpoint.state_snapshot)["details"]["validation_evidence"]

    assert result["status"] == "completed"
    assert record.review_decision["reason"] == "template_auto_promote_not_eligible"
    assert record.review_decision["verification_insufficient"] is True
    assert record.review_decision["task_behavior_verification"]["status"] == (
        "existing_tests_only"
    )
    assert evidence["verification_insufficient"] is True
    assert record.review_decision["publication_eligible"] is False


def _direct_completion_verdict(
    tmp_path: Path,
    *,
    requirement: str,
    description: str,
    changed_files: list[str],
    acceptance_task_prompt: str | None = None,
    validation_severity: str = "standard",
):
    project_dir = tmp_path / "direct"
    (project_dir / "tests").mkdir(parents=True)
    (project_dir / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (project_dir / "tests/test_app.py").write_text(
        "from app import VALUE\n\n\n"
        "def test_value_is_available():\n    assert isinstance(VALUE, int)\n",
        encoding="utf-8",
    )
    return ValidatorService.validate_task_completion(
        project_dir=project_dir,
        plan=[
            {
                "step_number": 1,
                "description": "Set the value",
                "commands": [],
                "verification": "python -m pytest -q tests/test_app.py",
                "expected_files": changed_files,
                "ops": [],
            }
        ],
        task_prompt=requirement,
        execution_profile="full_lifecycle",
        title=requirement,
        description=description,
        acceptance_task_prompt=acceptance_task_prompt,
        validation_severity=validation_severity,
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": changed_files,
            "step_verification_results": [{"step_number": 1, "status": "success"}],
            "change_set": {
                "added_files": [],
                "modified_files": changed_files,
                "deleted_files": [],
            },
            "run_candidate_checks": True,
            "include_static_checks": False,
        },
    )


def test_model_declared_verification_remains_non_authoritative(tmp_path):
    verdict = _direct_completion_verdict(
        tmp_path,
        requirement="Set VALUE to 2.",
        description="Set VALUE to 2.",
        changed_files=["app.py", "tests/test_app.py"],
    )

    behavioral = verdict.details["validation_evidence"]["task_behavior_verification"]
    assert behavioral["status"] == "model_declared_regression_test_passed"
    assert behavioral["model_declared"] is True
    assert behavioral["task_specific"] is False
    assert verdict.details["validation_evidence"]["verification_insufficient"] is False


def test_documentation_only_change_remains_not_applicable(tmp_path):
    project_dir = tmp_path / "docs-only"
    project_dir.mkdir()
    (project_dir / "README.md").write_text("# Updated\n", encoding="utf-8")
    verdict = ValidatorService.validate_task_completion(
        project_dir=project_dir,
        plan=[
            {
                "step_number": 1,
                "description": "Update the documentation",
                "verification": "test -f README.md",
                "expected_files": ["README.md"],
                "ops": [],
            }
        ],
        task_prompt="Update the README.",
        execution_profile="full_lifecycle",
        title="Update the README",
        description="Update the README.",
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
    assert verdict.details["validation_evidence"]["verification_insufficient"] is False


def test_strict_profile_escalates_existing_tests_only_warning_as_existing_policy(
    tmp_path,
):
    verdict = _direct_completion_verdict(
        tmp_path,
        requirement="Set VALUE to 2.",
        description="Set VALUE to 2.",
        changed_files=["app.py"],
        validation_severity="high",
    )

    behavioral = verdict.details["validation_evidence"]["task_behavior_verification"]
    assert behavioral["status"] == "existing_tests_only"
    assert verdict.details["validation_evidence"]["verification_insufficient"] is True
    assert verdict.status == "rejected"
    assert not verdict.accepted


def test_real_worker_insufficient_candidate_remains_manual_operator_releasable(
    authenticated_client, db_session, tmp_path, monkeypatch
):
    result, ids = _run_worker(
        db_session,
        tmp_path,
        monkeypatch,
        evaluator=EVALUATOR_PASS,
        real_completion_validation=True,
    )
    assert result["status"] == "completed"

    response = authenticated_client.post(
        f"/api/v1/tasks/{ids.task}/change-set/accept",
        json={"task_execution_id": ids.te},
    )
    assert response.status_code == 200, response.json()
    record = (
        db_session.query(TaskExecutionChangeSet)
        .filter(TaskExecutionChangeSet.task_execution_id == ids.te)
        .one()
    )
    assert record.disposition == "promoted"
    assert (ids.root / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
