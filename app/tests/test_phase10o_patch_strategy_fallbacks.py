from pathlib import Path

from app.services.orchestration.planning.planner import PlannerService
from app.services.session.session_inspection_service import (
    _classify_test_scaffold_failure,
)


def test_phase10o_flags_write_file_fallback_that_drops_test_assertions(
    tmp_path: Path,
):
    test_file = tmp_path / "tests" / "test_report_service.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text(
        "def test_report_summary():\n"
        "    assert service.summary()['total'] == 3\n"
        "    assert service.summary()['done'] == 1\n",
        encoding="utf-8",
    )

    issues = PlannerService.find_immediate_repair_step_issues(
        [
            {
                "step_number": 3,
                "description": "Fallback rewrite report tests",
                "commands": [],
                "verification": "python -m pytest tests/ -q",
                "rollback": None,
                "expected_files": ["tests/test_report_service.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "tests/test_report_service.py",
                        "content": (
                            "def test_report_summary():\n"
                            "    assert service.summary()['total'] == 3\n"
                        ),
                    }
                ],
            }
        ],
        project_dir=tmp_path,
    )

    assert issues["test_assertion_loss_ops_steps"] == [3]


def test_phase10o_recovery_bucket_classifies_patch_strategy_failures():
    assert (
        _classify_test_scaffold_failure(
            "Planning repair still produced invalid commands: "
            "stale_replace_ops_steps=[2]; "
            "model_lane_limitation=repeated_stale_exact_patch_after_capsule"
        )
        == "model_lane_repeated_stale_exact_patch"
    )
    assert (
        _classify_test_scaffold_failure(
            "planning failed: post_repair_stale_replace_fallback; "
            "patch_strategy_fallback_required"
        )
        == "patch_strategy_fallback_required"
    )
    assert (
        _classify_test_scaffold_failure(
            "Planning repair still produced invalid commands: "
            "stale_replace_ops_steps=[2]"
        )
        == "stale_replace_in_file_old_text"
    )
    assert (
        _classify_test_scaffold_failure(
            "test_assertion_loss_ops_steps: rewrite has fewer assertions"
        )
        == "test_assertion_preservation_failed"
    )
    assert (
        _classify_test_scaffold_failure("test_deletion_ops_steps=[4]")
        == "test_preservation_violation"
    )


def test_phase10o_flags_delete_file_fallback_for_existing_python_tests(
    tmp_path: Path,
):
    test_file = tmp_path / "tests" / "test_report_service.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text(
        "def test_report_summary():\n" "    assert service.summary()['total'] == 3\n",
        encoding="utf-8",
    )

    issues = PlannerService.find_immediate_repair_step_issues(
        [
            {
                "step_number": 4,
                "description": "Remove stale report tests",
                "commands": [],
                "verification": "python -m pytest tests/ -q",
                "rollback": None,
                "expected_files": ["tests/test_report_service.py"],
                "ops": [
                    {
                        "op": "delete_file",
                        "path": "tests/test_report_service.py",
                    }
                ],
            }
        ],
        project_dir=tmp_path,
    )

    assert issues["test_deletion_ops_steps"] == [4]
