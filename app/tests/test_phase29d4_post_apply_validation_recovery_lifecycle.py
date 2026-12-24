"""Focused Phase 29D-4 post-apply validation, recovery, and lifecycle tests."""

from __future__ import annotations


from app.services.execution.execution_eligibility_service import (
    ExecutionEligibilityService,
)
from app.services.execution.execution_task_transition_service import (
    ALLOWED_EXECUTION_TASK_TRANSITIONS,
    ExecutionTaskTransitionCommand,
    ExecutionTaskTransitionService,
)

from test_phase29c2_execution_eligibility import (
    _build_context,
    _dependent,
    _predecessor,
)


# ---------------------------------------------------------------------------
# Lifecycle closure: success path
# ---------------------------------------------------------------------------


def test_no_transition_out_of_succeeded_exists():
    assert ALLOWED_EXECUTION_TASK_TRANSITIONS["succeeded"] == frozenset()


# ---------------------------------------------------------------------------
# Dependency eligibility around the awaiting_apply -> succeeded boundary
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
            actor_id="d4-eligibility-test",
            idempotency_key=key or f"{task.id}-{to_state}-{task.state_version}",
        )
    )


def test_dependency_blocked_before_and_released_after_verified_success(db_session):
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

    before = ExecutionEligibilityService(db).evaluate_task(dependent.id)
    assert before.eligible is False
    assert before.dependency_results[0].reason_code == "predecessor_awaiting_apply"

    _advance(db, predecessor, "succeeded", reason_code="controlled_apply_verified")
    db.flush()

    after = ExecutionEligibilityService(db).evaluate_task(dependent.id)
    assert after.eligible is True
    assert after.recommended_state == "ready"


# ---------------------------------------------------------------------------
# Rollback mechanics (create/replace/delete, drift, IO failure)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Replay and tamper-detection
# ---------------------------------------------------------------------------
