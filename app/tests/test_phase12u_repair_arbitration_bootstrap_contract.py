"""Phase 12U: Repair Arbitration Bootstrap Contract Alignment.

Focused tests verifying that planning repair arbitration requires Bootstrap
Contract validity as part of the acceptance definition.

Acceptance = repair improved the plan AND repair produced a Bootstrap
Contract-valid plan.

A repaired candidate that fails the Bootstrap Contract must not be classified
as accepted progress. The repair_candidate_rejected_by_bootstrap_contract
diagnostic must be emitted on rejection.

Python source-code Bootstrap Task protections must remain intact.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from app.services.orchestration.phases.planning_support import _PlanningRetryState
from app.services.orchestration.validation.validator import ValidatorService


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _step(
    *,
    ops=None,
    commands=None,
    verification="python -m pytest -q",
    expected_files=None,
):
    step: dict[str, Any] = {
        "step_number": 1,
        "description": "Bootstrap step",
        "commands": commands if commands is not None else [],
        "verification": verification,
        "rollback": None,
        "ops": ops if ops is not None else [],
        "expected_files": expected_files if expected_files is not None else [],
    }
    return step


def _source_code_plan() -> list[dict]:
    return [
        _step(
            ops=[
                {
                    "op": "write_file",
                    "path": "src/app.py",
                    "content": "def answer():\n    return 42\n",
                },
                {
                    "op": "write_file",
                    "path": "tests/test_app.py",
                    "content": (
                        "from src.app import answer\n\n"
                        "def test_answer():\n"
                        "    assert answer() == 42\n"
                    ),
                },
            ],
            expected_files=["src/app.py", "tests/test_app.py"],
            verification="python -m pytest -q",
        )
    ]


def _artifact_only_plan(path: str = "reports/status.md") -> list[dict]:
    return [
        _step(
            ops=[{"op": "write_file", "path": path, "content": "# Status\n\nDone.\n"}],
            expected_files=[path],
            verification=f'grep -q "Status" {path}',
        )
    ]


def _plan_without_verification() -> list[dict]:
    """Plan with ops but no verification — fails Bootstrap Contract."""
    return [
        _step(
            ops=[{"op": "write_file", "path": "cli.py", "content": "print('hello')\n"}],
            expected_files=["cli.py"],
            verification="",  # empty — Bootstrap Contract violation
        )
    ]


def _emitted_events(ctx: Any) -> list[tuple]:
    """Return calls made to ctx.emit_live."""
    return ctx.emit_live.call_args_list


def _make_ctx(
    *,
    plan: list,
    project_dir: Path,
    plan_position: int = 1,
    prompt: str = "Bootstrap the first task",
) -> Any:
    task = SimpleNamespace(
        title="Bootstrap task",
        description=prompt,
        plan_position=plan_position,
        status=None,
        error_message=None,
    )
    orchestration_state = SimpleNamespace(
        plan=plan,
        project_dir=project_dir,
        project_context="",
        status=None,
        abort_reason=None,
        reasoning_artifact=None,
    )
    ctx = SimpleNamespace(
        task=task,
        orchestration_state=orchestration_state,
        prompt=prompt,
        execution_profile="full_lifecycle",
        validation_severity="standard",
        workflow_profile=None,
        workflow_stage=None,
        session_id=1,
        task_id=1,
        task_execution_id=None,
        session_instance_id=None,
        logger=logging.getLogger("test.phase12u"),
        emit_live=MagicMock(),
        db=MagicMock(),
        restore_workspace_snapshot_if_needed=None,
        control_state_location=project_dir,
    )
    return ctx


def _make_retry_state(*, repair_used: bool = True) -> _PlanningRetryState:
    state = _PlanningRetryState()
    state.repair_prompt_used = repair_used
    return state


def _null_repair(*args, **kwargs) -> dict:
    """Stand-in repair callable that returns empty output (no-op)."""
    return {"output": "[]", "error": None}


# ---------------------------------------------------------------------------
# Bootstrap Contract verdict helpers
# ---------------------------------------------------------------------------


def _bootstrap_failing_verdict(project_dir: Path) -> Any:
    """Return a plan_verdict where Bootstrap Contract explicitly fails."""
    return ValidatorService.validate_plan(
        _plan_without_verification(),
        output_text="[]",
        task_prompt="Bootstrap CLI",
        execution_profile="full_lifecycle",
        project_dir=project_dir,
        is_first_ordered_task=True,
    )


def _bootstrap_passing_verdict(project_dir: Path) -> Any:
    """Return a plan_verdict where Bootstrap Contract passes."""
    return ValidatorService.validate_plan(
        _source_code_plan(),
        output_text="[]",
        task_prompt="Bootstrap CLI",
        execution_profile="full_lifecycle",
        project_dir=project_dir,
        is_first_ordered_task=True,
    )


# ---------------------------------------------------------------------------
# Tests: Bootstrap Contract appears in ValidatorService verdict
# ---------------------------------------------------------------------------


def test_bootstrap_contract_failing_verdict_has_passed_false(tmp_path):
    """Confirm the test helper produces a verdict with passed=False."""
    verdict = _bootstrap_failing_verdict(tmp_path)
    contract = (verdict.details or {}).get("task1_bootstrap_contract")
    assert isinstance(contract, dict), "task1_bootstrap_contract missing from details"
    assert contract.get("passed") is False


def test_bootstrap_contract_passing_verdict_has_passed_true(tmp_path):
    """Confirm a valid source-code plan passes Bootstrap Contract."""
    verdict = _bootstrap_passing_verdict(tmp_path)
    contract = (verdict.details or {}).get("task1_bootstrap_contract")
    assert isinstance(contract, dict), "task1_bootstrap_contract missing from details"
    assert contract.get("passed") is True


# ---------------------------------------------------------------------------
# Tests: _reject_repair_candidate_by_bootstrap_contract emits diagnostic
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Tests: arbitrate_planning_repair_candidate Bootstrap Contract pre-check
# ---------------------------------------------------------------------------
