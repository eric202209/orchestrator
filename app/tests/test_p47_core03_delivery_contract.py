"""P47-CORE-03 provider-free delivery-contract regressions."""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.services.orchestration.context.assembly import assemble_planning_prompt
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.validation.validator import ValidatorService


ARTIFACT_TASK = (
    "Create a status report artifact. This is an artifact-only deliverable; "
    "do not create source code."
)


def _planning_context(tmp_path, task: str):
    state = SimpleNamespace(
        project_dir=str(tmp_path),
        project_workspace_path=str(tmp_path),
        project_context="",
        phase_history=[],
        validation_history=[],
        session_id=None,
        task_id=None,
        project_name="disposable-artifact-project",
        task_description=task,
    )
    return SimpleNamespace(
        orchestration_state=state,
        db=None,
        execution_profile="full_lifecycle",
        prompt=task,
        workflow_profile="default",
        planning_adaptation_profile="openai_responses_default",
        planner_source_materialization=None,
        read_only_observation=None,
        planner_contract=None,
        intent_mode="default",
    )


def _planning_prompts(tmp_path, task: str) -> dict[str, str]:
    full = assemble_planning_prompt(
        _planning_context(tmp_path, task),
        {"has_existing_files": False, "file_count": 0, "source_file_count": 0},
    )
    return {
        "full": full,
        "minimal": PlannerService.build_minimal_planning_prompt(task, tmp_path),
        "ultra": PlannerService.build_ultra_minimal_planning_prompt(task, tmp_path),
        "repair": PlannerService.build_planning_repair_prompt(
            task,
            "[]",
            tmp_path,
            rejection_reasons=["Task 1 bootstrap must include required verification"],
        ),
    }


def test_artifact_only_contract_reaches_actual_planning_and_repair_routes(tmp_path):
    prompts = _planning_prompts(tmp_path, ARTIFACT_TASK)

    for route, prompt in prompts.items():
        assert "ARTIFACT-ONLY VERIFICATION CONTRACT" in prompt, route
        assert "project test, build, or compile is not required" in prompt, route
        assert (
            "Include exactly one final meaningful verification/build step" not in prompt
        )

    artifact_plan = [
        {
            "step_number": 1,
            "description": "Create the status report artifact",
            "commands": [],
            "verification": (
                'python -c "from pathlib import Path; '
                "text=Path('reports/status.md').read_text(); "
                "assert 'Substantive report evidence' in text\""
            ),
            "rollback": None,
            "expected_files": ["reports/status.md"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "reports/status.md",
                    "content": "# Status\n\nSubstantive report evidence.\n",
                }
            ],
        }
    ]
    verdict = ValidatorService.validate_plan(
        artifact_plan,
        output_text="[]",
        task_prompt=ARTIFACT_TASK,
        execution_profile="implementation",
        project_dir=tmp_path,
        is_first_ordered_task=True,
    )
    assert verdict.accepted, verdict.reasons
    assert (
        verdict.details["task1_bootstrap_contract"]["bootstrap_task_type"]
        == "ARTIFACT_ONLY"
    )


def test_coding_and_explicit_test_tasks_keep_executable_contracts(tmp_path):
    coding_task = (
        "Implement the parser behavior in src/parser.py and create a new test "
        "file tests/test_parser.py."
    )
    prompts = _planning_prompts(tmp_path, coding_task)
    for route, prompt in prompts.items():
        assert "ARTIFACT-ONLY VERIFICATION CONTRACT" not in prompt, route
        assert "project test, build, compile" in prompt, route
    assert "Required test work" in prompts["full"]
    assert "Required test work" in prompts["minimal"]
    assert "Required test work" in prompts["ultra"]
    assert "Required test work" in prompts["repair"]


def test_repository_analysis_report_keeps_source_grounding_guidance(tmp_path):
    task = (
        "Analyze the repository source code and write the findings to "
        "docs/review.md; do not modify implementation files."
    )
    prompts = _planning_prompts(tmp_path, task)
    for route, prompt in prompts.items():
        assert "ARTIFACT-ONLY VERIFICATION CONTRACT" not in prompt, route
        assert "workspace-content assertion" in prompt, route


def test_artifact_task_can_preserve_explicit_executable_verification_request(tmp_path):
    task = (
        "Create the status report artifact reports/status.md and explicitly "
        "verify it with python -m pytest -q."
    )
    prompts = _planning_prompts(tmp_path, task)
    for route, prompt in prompts.items():
        assert "ARTIFACT-ONLY VERIFICATION CONTRACT" in prompt, route
        assert (
            "python -m pytest -q" in prompt or "Task explicitly requests" in prompt
        ), route
    assert "reports/status.md" in prompts["repair"]


def test_artifact_only_stale_replace_repair_keeps_workspace_verification_contract(
    tmp_path,
):
    malformed = json.dumps(
        [
            {
                "step_number": 1,
                "description": "Update the report",
                "commands": [],
                "verification": "test -s reports/status.md",
                "expected_files": ["reports/status.md"],
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": "reports/status.md",
                        "old": "stale text",
                        "new": "current text",
                    }
                ],
            }
        ]
    )
    prompt = PlannerService.build_planning_repair_prompt(
        "Create a status report artifact in reports/status.md. This is an "
        "artifact-only deliverable; do not create source code.",
        malformed,
        tmp_path,
        rejection_reasons=["replace_in_file old text not found in current workspace"],
    )
    assert "ARTIFACT-ONLY VERIFICATION CONTRACT" in prompt
    assert "real project test command" not in prompt
