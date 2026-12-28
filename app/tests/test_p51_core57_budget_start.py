"""A workflow's time starts once, when a Worker first claims its work."""

from datetime import datetime, timedelta, timezone

import pytest

pytest_plugins = ("app.tests.test_phase40e4r3b1r3_durable_dispatch",)

from app.config import settings
from app.models import SessionTask, TaskExecution, TaskStatus, WorkflowBudget
from app.services.execution import workflow_budget as budget
from app.services.execution import workflow_lifecycle as workflow
from app.services.orchestration.lifecycle.transitions import (
    ContinuationIdentity,
    claim_continuation,
    enter_recovering,
    schedule_continuation,
)
from app.services.orchestration.run_state.transitions import mark_task_attempt_cancelled
from app.tests.test_p51_life52_budget_preserving_resume import _claim, _spend
from app.tests.test_phase40e4r3b1r3_durable_dispatch import _configure, _graph

LIMIT = timedelta(seconds=600)


def _now():
    return datetime.now(timezone.utc)


def _publish(db, attempt):
    return workflow.publish_task_execution_dispatch(
        db, attempt.id, publisher=lambda **_delivery: None
    )["state"]


def _deadline(db, attempt):
    return budget.resolve_task_execution_workflow(db, attempt.id).deadline_at


@pytest.fixture
def queued(dispatch_db, monkeypatch):
    """Work that has been waiting for a Worker for two hours."""
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_ID", "core57")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_VERSION", "1")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_REQUESTS", 6)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_DURATION_SECONDS", 600)
    db = dispatch_db[3]
    _, session, task, _, attempt = _graph(db)
    assert _configure(db, session, task, attempt)
    db.commit()
    with monkeypatch.context() as earlier:
        earlier.setattr(budget, "_trusted_utc_now", lambda: _now() - timedelta(hours=2))
        assert _publish(db, attempt) == "published_unclaimed"
    return db, session, task, attempt


def _started_seconds_ago(db, attempt, seconds):
    db.query(TaskExecution).filter_by(id=attempt.id).update(
        {TaskExecution.dispatch_claimed_at: _now() - timedelta(seconds=seconds)}
    )
    db.commit()
    db.expire_all()


def _retry_same_attempt(db, session, attempt):
    options = dict(
        task_execution=attempt, continuation_kind="celery_retry", retry_count=1
    )
    enter_recovering(db, session, **options)
    identity = schedule_continuation(db, session, **options)
    db.commit()
    claimed = claim_continuation(
        db,
        ContinuationIdentity(
            session_id=session.id,
            instance_id=identity.instance_id,
            continuation_task_id=identity.continuation_task_id,
            continuation_kind="celery_retry",
            task_execution_id=attempt.id,
            retry_count=1,
            celery_task_id=attempt.dispatch_celery_task_id,
            delivery_retry_count=1,
        ),
        commit=True,
    )
    db.expire_all()
    return claimed


def test_waiting_for_a_worker_does_not_use_the_execution_time(queued):
    db, session, task, attempt = queued
    before = _now()
    assert _claim(db, session, task, attempt) == (True, "claimed")
    assert before + LIMIT <= _deadline(db, attempt) <= _now() + LIMIT

    owner = budget.resolve_task_execution_workflow(db, attempt.id)
    identity = workflow.require_dispatch_identity(
        db, task_execution=attempt, session_instance_id=session.instance_id
    )
    lease = workflow.admit_provider_request(
        db,
        identity=identity,
        stage="planning",
        runtime_role="planning",
        timeout_seconds=3600,
    )
    assert 590 < lease.timeout_seconds <= 600
    # How long it waited can still be seen.
    assert before - owner.created_at > timedelta(hours=1, minutes=59)


def test_the_time_ends_after_the_limit_and_no_claim_starts_it_again(
    queued, monkeypatch
):
    db, session, task, attempt = queued
    assert _claim(db, session, task, attempt) == (True, "claimed")
    assert _spend(db, attempt) is budget.BudgetOutcome.RESERVED
    _started_seconds_ago(db, attempt, 500)
    deadline = _deadline(db, attempt)
    assert deadline - _now() < timedelta(seconds=101)

    # The same delivery twice, then a retry of the same attempt.
    assert _claim(db, session, task, attempt)[0] is False
    assert _deadline(db, attempt) == deadline
    assert _retry_same_attempt(db, session, attempt).accepted
    assert attempt.started_at.replace(tzinfo=timezone.utc) > deadline - LIMIT
    assert _deadline(db, attempt) == deadline
    owner = budget.resolve_task_execution_workflow(db, attempt.id)
    assert owner.reserved_requests == 1

    monkeypatch.setattr(budget, "_trusted_utc_now", lambda: deadline)
    assert (
        _spend(db, attempt) is budget.BudgetOutcome.WORKFLOW_INFERENCE_DEADLINE_EXCEEDED
    )
    with pytest.raises(workflow.WorkflowLifecycleError, match="deadline_expired"):
        workflow.require_dispatch_identity(
            db, task_execution=attempt, session_instance_id=session.instance_id
        )


def test_a_retry_after_the_limit_is_not_claimed(queued):
    db, session, task, attempt = queued
    assert _claim(db, session, task, attempt) == (True, "claimed")
    _started_seconds_ago(db, attempt, 601)
    refused = _retry_same_attempt(db, session, attempt)
    assert not refused.accepted
    assert refused.reason == "workflow_identity_refused:workflow_deadline_expired"


def test_a_later_attempt_of_the_workflow_keeps_the_first_start(queued):
    db, session, task, first = queued
    assert _claim(db, session, task, first) == (True, "claimed")
    _started_seconds_ago(db, first, 500)
    deadline = _deadline(db, first)
    second = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=2,
        status=TaskStatus.PENDING,
    )
    first.status = task.status = TaskStatus.FAILED
    db.add(second)
    db.flush()
    assert _configure(db, session, task, second, kind="RETRY", parent_id=first.id)
    task.status = TaskStatus.PENDING
    db.query(SessionTask).update({SessionTask.status: TaskStatus.PENDING})
    db.commit()
    assert _publish(db, second) == "published_unclaimed"
    assert _deadline(db, second) == deadline
    assert _claim(db, session, task, second) == (True, "claimed")
    assert _deadline(db, second) == deadline


def test_a_request_starts_the_time_when_no_claim_is_recorded(queued, monkeypatch):
    db, _, _, attempt = queued
    assert _deadline(db, attempt) == budget.DEADLINE_FROM_FIRST_CLAIM
    before = _now()
    assert _spend(db, attempt) is budget.BudgetOutcome.RESERVED
    deadline = _deadline(db, attempt)
    assert before + LIMIT <= deadline <= _now() + LIMIT
    monkeypatch.setattr(budget, "_trusted_utc_now", lambda: deadline)
    assert (
        _spend(db, attempt) is budget.BudgetOutcome.WORKFLOW_INFERENCE_DEADLINE_EXCEEDED
    )


def test_waiting_work_can_be_ended_and_then_starts_nothing(queued):
    db, session, task, attempt = queued
    # While it waits, no second run of the Task gets a budget of its own.
    second = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=2,
        status=TaskStatus.PENDING,
    )
    db.add(second)
    db.commit()
    assert workflow.bind_new_root(db, second.id) is (
        budget.BudgetOutcome.OPEN_WORKFLOW_EXISTS
    )
    mark_task_attempt_cancelled(task=None, task_execution=attempt)
    db.commit()
    assert workflow.close_task_workflow(db, attempt.id, reason="stopped") is (
        budget.BudgetOutcome.CLOSED
    )
    assert _claim(db, session, task, attempt)[0] is False
    # An authorized new run has its own requests and its own time.
    assert workflow.bind_new_root(db, second.id) is budget.BudgetOutcome.CREATED
    assert db.query(WorkflowBudget).count() == 2


def test_a_workflow_from_before_this_rule_keeps_its_deadline(queued, monkeypatch):
    db, session, task, attempt = queued
    monkeypatch.setattr(
        budget, "DEADLINE_FROM_FIRST_CLAIM", datetime(2000, 1, 1, tzinfo=timezone.utc)
    )
    stored = db.query(WorkflowBudget).one().deadline_at.replace(tzinfo=timezone.utc)
    assert _claim(db, session, task, attempt) == (True, "claimed")
    assert _deadline(db, attempt) == stored
