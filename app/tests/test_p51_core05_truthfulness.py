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
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.repair_prompts import (
    build_compact_stale_replace_repair_prompt,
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


def test_stale_repair_uses_authoritative_rejection_path_not_first_operation(
    tmp_path: Path,
):
    for name in ("first.py", "second.py"):
        (tmp_path / name).write_text("value = 1\n", encoding="utf-8")

    prompt = build_compact_stale_replace_repair_prompt(
        task_description="Update the second module only.",
        malformed_output=_stale_plan("first.py", "second.py"),
        project_dir=tmp_path,
        rejection_reasons=[
            "replace_in_file old text not found in workspace in steps [2]",
            "step 2 op 1 replace_in_file old text not found in second.py",
        ],
    )

    assert "Rejected operation: step 2 op 1, replace_in_file, second.py" in prompt
    assert "Current target path: second.py" in prompt


def test_stale_repair_preserves_dot_directory_identity(tmp_path: Path):
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "a.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "a.py").write_text("value = 1\n", encoding="utf-8")

    prompt = build_compact_stale_replace_repair_prompt(
        task_description="Update the dot-config module only.",
        malformed_output=_stale_plan(".config/a.py", "config/a.py"),
        project_dir=tmp_path,
        rejection_reasons=[
            "step 1 op 1 replace_in_file old text not found in .config/a.py"
        ],
    )

    assert "Rejected operation: step 1 op 1, replace_in_file, .config/a.py" in prompt
    assert "Current target path: .config/a.py" in prompt
    assert "value = 1" in prompt

    hints = PlannerService.stale_replace_repair_hints(
        json.loads(_stale_plan(".config/a.py")), tmp_path
    )
    assert ".config/a.py" in hints[0]
    fallback_hints = PlannerService.stale_replace_fallback_hints(
        json.loads(_stale_plan(".config/a.py")), tmp_path
    )
    assert "step 1 op 1" in fallback_hints[0]
    assert ".config/a.py" in fallback_hints[0]


def test_stale_repair_uses_array_position_when_step_number_is_omitted(tmp_path: Path):
    (tmp_path / "first.py").write_text("first = 1\n", encoding="utf-8")
    (tmp_path / "second.py").write_text("second = 2\n", encoding="utf-8")
    plan = json.loads(_stale_plan("first.py", "second.py"))
    for step in plan:
        step.pop("step_number")

    prompt = build_compact_stale_replace_repair_prompt(
        task_description="Update the second module only.",
        malformed_output=json.dumps(plan),
        project_dir=tmp_path,
        rejection_reasons=[
            "step 2 op 1 replace_in_file old text not found in second.py"
        ],
    )

    assert "Rejected operation: step 2 op 1, replace_in_file, second.py" in prompt


def test_stale_repair_single_target_path_only_is_unambiguous(tmp_path: Path):
    (tmp_path / "single.py").write_text("single = 1\n", encoding="utf-8")

    prompt = build_compact_stale_replace_repair_prompt(
        task_description="Update the single module.",
        malformed_output=_stale_plan("single.py"),
        project_dir=tmp_path,
        rejection_reasons=["replace_in_file old text not found in single.py"],
    )

    assert "Rejected operation: step 1 op 1, replace_in_file, single.py" in prompt


def test_stale_repair_does_not_invent_same_path_operation_identity(tmp_path: Path):
    (tmp_path / "module.py").write_text("value = 1\n", encoding="utf-8")
    malformed = json.dumps(
        [
            {
                "step_number": 7,
                "description": "Update module twice",
                "commands": [],
                "verification": 'python -c "pass"',
                "expected_files": ["module.py"],
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": "module.py",
                        "old": "old-a",
                        "new": "new-a",
                    },
                    {
                        "op": "replace_in_file",
                        "path": "module.py",
                        "old": "old-b",
                        "new": "new-b",
                    },
                ],
            }
        ]
    )

    stale_hints = PlannerService.stale_replace_repair_hints(
        json.loads(malformed), tmp_path
    )
    assert len(stale_hints) == 1

    prompt = build_compact_stale_replace_repair_prompt(
        task_description="Update module.",
        malformed_output=malformed,
        project_dir=tmp_path,
        rejection_reasons=stale_hints,
    )

    assert "Rejected operation: positional operation identity unavailable" in prompt
    assert "Current target path: module.py" in prompt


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
