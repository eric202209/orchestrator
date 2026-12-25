"""P51-CORE-05 deterministic repair and verification truthfulness controls."""

from __future__ import annotations

import json
from pathlib import Path

from app.services.agents.agent_backends import ExecutionTopology
from app.services.orchestration.phases.execution_local_steps import (
    _execute_read_only_inspection_step,
)
from app.services.orchestration.planning.plan_sanitizer import (
    sanitize_common_plan_issues,
)
from app.services.orchestration.validation.validator import ValidatorService


def _stale_plan(*paths: str) -> str:
    return json.dumps(
        [
            {
                "step_number": 91,
                "description": f"Update {path}",
                "commands": [],
                "verification": 'python -c "pass"',
                "expected_files": [path],
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": path,
                        "old": f"old-{index}",
                        "new": f"new-{index}",
                    }
                ],
            }
            for index, path in enumerate(paths, start=1)
        ]
    )


def test_inspection_normalization_preserves_meaningful_future_verification(
    monkeypatch, tmp_path: Path
):
    monkeypatch.delenv("WORKER_ISOLATION_MODE", raising=False)
    monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)
    strong_verification = "python -m pytest tests/test_later.py -q"
    raw_plan = [
        {
            "step_number": 1,
            "description": "Inspect the current workspace",
            "commands": ["rg --files ."],
            "verification": strong_verification,
            "expected_files": ["later.py"],
        },
        {
            "step_number": 2,
            "description": "Create later.py",
            "commands": [],
            "verification": "python -m py_compile later.py",
            "expected_files": ["later.py"],
            "ops": [{"op": "write_file", "path": "later.py", "content": "x = 1\n"}],
        },
    ]

    sanitized = sanitize_common_plan_issues(raw_plan)

    assert sanitized[0]["verification"] == strong_verification
    assert sanitized[0]["expected_files"] == []

    outcome = ValidatorService.validate_plan(
        sanitized,
        output_text="raw model proposal",
        task_prompt="Implement later.py and run its behavioral tests.",
        execution_profile="implementation",
        project_dir=tmp_path,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )
    assert outcome.status == "accepted"

    execution_result = _execute_read_only_inspection_step(
        project_dir=tmp_path,
        commands=sanitized[0]["commands"],
        verification_command=sanitized[0]["verification"],
    )
    assert execution_result is not None
    assert execution_result["skip_declared_verification"] is False


def test_weak_inspection_verification_remains_on_existing_skip_route(tmp_path: Path):
    result = _execute_read_only_inspection_step(
        project_dir=tmp_path,
        commands=["rg --files ."],
        verification_command="test -f later.py",
    )

    assert result is not None
    assert result["skip_declared_verification"] is True
