"""Recovery delegation boundaries after candidate-repair consolidation."""

from app.services.orchestration.coordinators import completion_coordinator
from app.services.orchestration.phases import execution_loop
from app.services.orchestration.recovery.recovery_strategy_registry import (
    RecoveryStrategyRegistry,
)


def test_completion_coordinator_has_no_execution_recovery_authority() -> None:
    """Candidate findings may route only through Candidate Repair."""

    assert not hasattr(completion_coordinator, "ExecutionRecoveryService")
    assert not hasattr(completion_coordinator, "RecoveryStrategyRegistry")


def test_execution_loop_does_not_dispatch_legacy_execution_recovery() -> None:
    """Failed execution terminates through the existing bounded repair path."""

    assert not hasattr(execution_loop, "ExecutionRecoveryService")
    assert not hasattr(execution_loop, "RecoveryStrategyRegistry")
    assert not hasattr(RecoveryStrategyRegistry, "execute_recovery")
