"""Phase 32Q-5 regression tests for Candidate Repair truthfulness."""

from __future__ import annotations

import sys
from pathlib import Path

from app.services.orchestration.execution.python_resolution import (
    resolve_project_python,
)
from app.services.orchestration.types import CandidateFinding, CandidateValidationResult
from app.services.orchestration.validation.candidate_checks import _candidate_python


class _State:
    def __init__(self, project_dir: Path) -> None:
        self.project_dir = project_dir
        self.plan = []
        self.execution_results = []


def _finding(
    rule_id: str,
    *,
    paths: list[str],
    repairable: bool = True,
) -> CandidateFinding:
    return CandidateFinding(
        rule_id=rule_id,
        source="pytest" if rule_id == "focused_pytest_failed" else "black",
        category="test" if rule_id == "focused_pytest_failed" else "static",
        severity="error",
        attribution="candidate_introduced",
        repairable=repairable,
        message=f"{rule_id} for {' and '.join(paths)}",
        evidence={
            "command": f"python -m pytest {' '.join(paths)}",
            "returncode": 1,
            "output": f"failure in {' '.join(paths)}",
            "paths": paths,
            "internal_only": "must not reach the provider",
        },
    )


def _verdict(
    findings: list[CandidateFinding], identity: str, *, status: str = "repair_required"
) -> CandidateValidationResult:
    return CandidateValidationResult(
        stage="task_completion",
        status=status,
        profile="implementation",
        findings=findings,
        candidate_identity=identity,
    )


def test_no_local_venv_uses_the_worker_interpreter_for_both_authorities(
    tmp_path: Path,
) -> None:
    assert _candidate_python(tmp_path) == resolve_project_python(tmp_path)
    assert resolve_project_python(tmp_path) == sys.executable
