"""Recovery delegation boundaries after candidate-repair consolidation."""

from app.services.orchestration.coordinators import completion_coordinator
from app.services.orchestration.phases import execution_loop
from app.services.orchestration.recovery.execution_recovery_evidence import (
    ExecutionRecoveryEvidence,
)
from app.services.orchestration.recovery.execution_recovery_service import (
    ExecutionRecoveryService,
)
from app.services.orchestration.recovery.recovery_strategy_registry import (
    RecoveryStrategyRegistry,
)
from types import SimpleNamespace
from unittest.mock import Mock


def test_completion_coordinator_has_no_execution_recovery_authority() -> None:
    """Candidate findings may route only through Candidate Repair."""

    assert not hasattr(completion_coordinator, "ExecutionRecoveryService")
    assert not hasattr(completion_coordinator, "RecoveryStrategyRegistry")


def test_execution_loop_does_not_dispatch_legacy_execution_recovery() -> None:
    """Failed execution terminates through the existing bounded repair path."""

    assert not hasattr(execution_loop, "ExecutionRecoveryService")
    assert not hasattr(execution_loop, "RecoveryStrategyRegistry")
    assert not hasattr(RecoveryStrategyRegistry, "execute_recovery")


def test_legacy_recovery_entry_point_skips_without_provider_or_mutation() -> None:
    evidence = ExecutionRecoveryEvidence(
        task_title="task",
        task_description="",
        failed_command="pytest",
        exit_code=1,
        stdout_excerpt="failed",
        stderr_excerpt="",
        traceback_excerpt="",
        failure_class="pytest_failure",
    )
    state = SimpleNamespace(execution_recovery_attempts=0)
    provider = Mock(side_effect=AssertionError("provider must not be called"))
    result = ExecutionRecoveryService.attempt_recovery(
        project_dir="/tmp/project",
        session_id=1,
        task_id=2,
        evidence=evidence,
        orchestration_state=state,
        scope="step",
        llm_callable=provider,
        command_runner=Mock(side_effect=AssertionError("rerun must not happen")),
    )
    assert result == {
        "status": "skipped",
        "reason": "legacy_execution_recovery_retired",
    }
    provider.assert_not_called()
    assert state.execution_recovery_attempts == 0
