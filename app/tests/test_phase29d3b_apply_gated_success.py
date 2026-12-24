"""Focused Phase 29D-3B apply-gated success and dependency eligibility tests."""

from __future__ import annotations


import pytest

from app.services.execution.execution_eligibility_service import (
    ExecutionEligibilityService,
)
from app.services.execution.execution_task_transition_service import (
    ALLOWED_EXECUTION_TASK_TRANSITIONS,
    EXECUTION_TASK_REASON_CODES,
    ExecutionTaskTransitionCommand,
    ExecutionTaskTransitionError,
    ExecutionTaskTransitionService,
    _validate_transition_reason_contract,
)

from test_phase29c2_execution_eligibility import (
    _build_context,
    _dependent,
    _predecessor,
)


# ---------------------------------------------------------------------------
# Apply requirement policy
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Acceptance finalization routing
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Dependency eligibility
#
# Reuses the Phase 29C-2 accepted two-task dependent plan fixture (a real
# committed graph, not a fabricated task/edge) and drives the predecessor
# directly through the lifecycle to `awaiting_apply` with the exact reason
# codes the transition boundary requires, to prove dependents stay blocked.
# ---------------------------------------------------------------------------


def _advance(db, task, to_state, *, reason_code, key=None):
    return ExecutionTaskTransitionService(db).transition(
        ExecutionTaskTransitionCommand(
            execution_task_id=task.id,
            execution_plan_id=task.execution_plan_id,
            expected_from_state=task.status,
            expected_state_version=task.state_version,
            to_state=to_state,
            reason_code=reason_code,
            actor_type="test",
            actor_id="d3b-eligibility-test",
            idempotency_key=key or f"{task.id}-{to_state}-{task.state_version}",
        )
    )


def test_apply_pending_predecessor_does_not_release_dependent(db_session):
    context = _build_context(db_session)
    db = context["db"]
    predecessor = _predecessor(context)
    dependent = _dependent(context)

    _advance(db, predecessor, "ready", reason_code="dependencies_satisfied")
    _advance(db, predecessor, "running", reason_code="execution_started")
    _advance(
        db,
        predecessor,
        "awaiting_validation",
        reason_code="runtime_candidate_completed",
    )
    _advance(db, predecessor, "awaiting_apply", reason_code="validation_accepted")
    db.flush()
    assert predecessor.status == "awaiting_apply"

    decision = ExecutionEligibilityService(db).evaluate_task(dependent.id)
    assert decision.eligible is False
    assert decision.dependency_results[0].result == "waiting"
    assert decision.dependency_results[0].reason_code == "predecessor_awaiting_apply"
    assert decision.recommended_state != "ready"

    reconciliation = ExecutionEligibilityService(db).reconcile_task(
        dependent.id, "pending", 0, "d3b-eligibility-test", "d3b-reconcile-1"
    )
    assert reconciliation.no_op is True
    assert dependent.status == "pending"


# ---------------------------------------------------------------------------
# D-1 ChangeSet compatibility from a non-terminal owning task
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Lifecycle invariants
# ---------------------------------------------------------------------------


def test_no_transition_out_of_succeeded_exists():
    assert ALLOWED_EXECUTION_TASK_TRANSITIONS["succeeded"] == frozenset()


def test_awaiting_apply_transitions_are_bounded():
    assert ALLOWED_EXECUTION_TASK_TRANSITIONS["awaiting_apply"] == frozenset(
        {"succeeded", "awaiting_recovery", "paused", "cancelled"}
    )


def test_reserved_future_transitions_exist_and_are_not_invoked_by_d3b():
    assert "controlled_apply_verified" in EXECUTION_TASK_REASON_CODES
    assert "controlled_apply_failed" in EXECUTION_TASK_REASON_CODES


def test_reserved_apply_verified_transition_requires_dedicated_reason():
    # Structural-only check: the reason contract must reject a generic actor
    # attempting to fabricate `awaiting_apply -> succeeded` without the
    # dedicated reason reserved for verified post-apply success.
    with pytest.raises(ExecutionTaskTransitionError) as excinfo:
        _validate_transition_reason_contract(
            from_state="awaiting_apply",
            to_state="succeeded",
            reason_code="system_reconciliation",
            actor_type="system",
        )
    assert excinfo.value.code == "transition_reason_not_authorized"
    # Structurally valid with the reserved reason; D-3B never calls this path.
    _validate_transition_reason_contract(
        from_state="awaiting_apply",
        to_state="succeeded",
        reason_code="controlled_apply_verified",
        actor_type="system",
    )
