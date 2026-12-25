"""PR04 contract regressions for actual rendered Planning prompts.

These tests inspect prompt output and Plan admission only. They never invoke a
provider or execute commands from a Plan.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import json

from app.services.agents.agent_backends import (
    BackendCapabilities,
    ExecutionTopology,
)
from app.services.orchestration.phases.execution_local_steps import (
    _is_simple_verification_command,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.validation.validator import ValidatorService


TASK = "Make a localized behavior fix in src/sample.py and preserve existing tests."
SOURCE = "def run(value):\n    return value + 1\n\n\ndef keep_api():\n    return True\n"


def test_structured_prompt_keeps_a_single_pytest_invocation_with_multiple_targets(
    tmp_path: Path,
):
    command = (
        "python -m pytest -q tests/test_aggregate.py::test_case_a "
        "tests/test_aggregate.py::test_case_b"
    )

    assert _is_simple_verification_command(command, project_dir=tmp_path)


def test_agent_runtime_capability_contract_does_not_inherit_structured_limits(
    tmp_path: Path,
):
    capabilities = BackendCapabilities(
        supports_planning=True,
        supports_step_execution=True,
        supports_debug_repair=True,
        supports_streaming=True,
        supports_checkpoint_resume=True,
        supports_tool_execution=True,
        supports_json_mode=True,
        supports_step_reasoning=True,
        supports_agent_workspace_binding=True,
    )
    runtime = SimpleNamespace(
        backend_descriptor=SimpleNamespace(capabilities=capabilities)
    )
    prompt = PlannerService.include_execution_capability_contract(
        "BODY",
        runtime_service=runtime,
        project_dir=tmp_path,
    )
    contract = prompt.split("\n\nBODY", maxsplit=1)[0]

    assert "Resolved topology: agent runtime" in contract
    assert "configured runtime's declared capabilities" in contract
    assert "one admitted verification command in that step" not in contract
    assert "project-importing inline Python are not available" not in contract


def test_verification_only_step_remains_rejected_by_production_validator(
    tmp_path: Path,
):
    plan = [
        {
            "step_number": 1,
            "description": "Verify the requested behavior",
            "commands": [],
            "verification": "python -m pytest -q tests",
            "rollback": None,
            "expected_files": [],
            "ops": [],
        }
    ]

    schema = ValidatorService.validate_plan_schema(plan)
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )

    assert schema["valid"]
    assert not verdict.accepted
    assert any(
        "steps without runnable commands" in reason for reason in verdict.reasons
    )
