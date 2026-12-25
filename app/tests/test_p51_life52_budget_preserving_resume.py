"""Resume continues the paused attempt inside its original workflow budget."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

pytest_plugins = ("app.tests.test_phase40e4r3b1r3_durable_dispatch",)

from app.config import settings
from app.models import (
    InterventionRequest,
    LogEntry,
    SessionTask,
    TaskExecution,
    TaskStatus,
    WorkflowBudget,
)
from app.services.execution import workflow_budget as budget
from app.services.execution import workflow_lifecycle as workflow
from app.services.orchestration.lifecycle.authority import derive_lifecycle_authority
from app.services.orchestration.prompt_templates import OrchestrationStatus
from app.services.orchestration.validation.validator import ValidatorService
from app.services.session.intervention_service import submit_intervention_reply
from app.services.session.session_lifecycle_service import (
    pause_session_lifecycle,
    resume_session_lifecycle,
)
from app.services.session.session_inspection_service import get_session_logs_payload
from app.services.session.session_runtime_service import (
    queue_checkpoint_resume,
    session_run_generations,
    settle_refused_dispatches,
)
from app.services.workspace.checkpoint_service import CheckpointService
from app.tasks.worker_support.checkpoint import _restart_plan_in_fresh_workspace
from app.tasks.worker_support.dispatch import _claim_queued_task_for_worker
from app.tasks.worker_support.execution_state import (
    _sync_task_execution_from_task_state,
)
from app.tests.test_phase40e4r3b1r3_durable_dispatch import _configure, _graph


class _Broker:
    def __init__(self):
        self.calls: list[dict] = []
        self.down = False

    def apply_async(self, *, kwargs, task_id, retries=0):
        if self.down:
            raise ConnectionError("broker unavailable")
        self.calls.append({**kwargs, "celery_id": task_id})


@pytest.fixture
def broker(monkeypatch):
    broker = _Broker()
    monkeypatch.setattr("app.tasks.worker.execute_orchestration_task", broker)
    return broker


@pytest.fixture
def paused(dispatch_db, broker, monkeypatch, tmp_path):
    """A Session paused after its attempt spent one of three requests."""
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_ID", "life52")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_VERSION", "1")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_REQUESTS", 3)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_DURATION_SECONDS", 600)
    monkeypatch.setattr(settings, "CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    monkeypatch.setattr(
        "app.services.session.session_lifecycle_service.revoke_session_celery_tasks",
        lambda *_a, **_k: [],
    )
    _, _, factory, db = dispatch_db
    project, session, task, link, attempt = _graph(db)
    project.workspace_path = str(tmp_path / "workspace")
    db.commit()
    assert _configure(db, session, task, attempt)
    db.commit()
    published = workflow.publish_task_execution_dispatch(
        db, attempt.id, publisher=broker.apply_async
    )
    assert published["state"] == "published_unclaimed"
    broker.calls.clear()
    assert _claim(db, session, task, attempt) == (True, "claimed")
    _save_plan(db, session, task)
    assert _spend(db, attempt) is budget.BudgetOutcome.RESERVED
    asyncio.run(pause_session_lifecycle(db, session.id))
    db.expire_all()
    assert (session.status, attempt.status) == ("paused", TaskStatus.CANCELLED)
    return SimpleNamespace(
        db=db, factory=factory, session=session, task=task, attempt=attempt
    )


def _claim(db, session, task, attempt):
    link = db.query(SessionTask).filter_by(session_id=session.id).one()
    ok, reason, *_ = _claim_queued_task_for_worker(
        db=db,
        session=session,
        task=task,
        session_task_link=link,
        expected_session_instance_id=session.instance_id,
        task_execution_id=attempt.id,
        celery_task_id=attempt.dispatch_celery_task_id,
    )
    return ok, reason


def _save_plan(db, session, task):
    CheckpointService(db).save_checkpoint(
        session_id=session.id,
        checkpoint_name="autosave_latest",
        context_data={"task_id": task.id, "task_description": task.description},
        orchestration_state={"plan": [{"step_number": 1, "description": "Write"}]},
        current_step_index=0,
        step_results=[],
    )


def _spend(db, attempt):
    owner = budget.resolve_task_execution_workflow(db, attempt.id)
    return budget.reserve_provider_request(
        db,
        workflow_uuid=owner.workflow_uuid,
        idempotency_key=budget.new_idempotency_key(),
        stage="planning",
        runtime_role="planning",
        task_execution_id=attempt.id,
    ).outcome


def _latest(db):
    db.expire_all()
    return db.query(TaskExecution).order_by(TaskExecution.id.desc()).first()


def _resume(state):
    return asyncio.run(resume_session_lifecycle(state.db, state.session.id))


def _actions(state):
    return derive_lifecycle_authority(state.db, state.session).allowed_actions


def _spend_all(state):
    """Spend the rest while the attempt still runs, as before its pause."""
    state.attempt.status = TaskStatus.RUNNING
    state.db.commit()
    while _spend(state.db, state.attempt) is budget.BudgetOutcome.RESERVED:
        pass
    state.attempt.status = TaskStatus.CANCELLED
    state.db.commit()


def test_resume_spends_what_is_left_of_the_original_budget(paused, broker):
    db, session, first = paused.db, paused.session, paused.attempt
    original = budget.resolve_task_execution_workflow(db, first.id)
    paused_generation = session.instance_id
    assert "resume_session" in _actions(paused)

    assert _resume(paused)["status"] == "resumed"

    second = _latest(db)
    assert second.id != first.id
    assert second.dispatch_parent_task_execution_id == first.id
    assert budget.resolve_task_execution_workflow(db, second.id) == original
    assert original.reserved_requests == 1
    assert db.query(WorkflowBudget).count() == 1
    assert session.instance_id != paused_generation
    [delivery] = broker.calls
    assert delivery["resume_checkpoint_name"].startswith(("autosave", "paused"))
    assert delivery["expected_session_instance_id"] == session.instance_id

    assert _claim(db, session, paused.task, second) == (True, "claimed")
    # The revoked Worker cannot spend from the budget the resumed one uses.
    assert _spend(db, first) is budget.BudgetOutcome.IDENTITY_CONFLICT
    assert _spend(db, second) is budget.BudgetOutcome.RESERVED
    assert _spend(db, second) is budget.BudgetOutcome.RESERVED
    assert _spend(db, second) is budget.BudgetOutcome.PROVIDER_REQUEST_BUDGET_EXHAUSTED


def test_second_pause_and_resume_stays_in_the_same_workflow(paused, broker):
    _resume(paused)
    asyncio.run(pause_session_lifecycle(paused.db, paused.session.id))
    _resume(paused)

    third = _latest(paused.db)
    assert third.attempt_number == 3
    owner = budget.resolve_task_execution_workflow(paused.db, third.id)
    assert owner.root_task_execution_id == paused.attempt.id
    assert paused.db.query(WorkflowBudget).count() == 1


@pytest.mark.parametrize(
    "change, reason",
    [
        ("closed", "workflow_closed"),
        ("policy", "workflow_policy_changed"),
        ("spent", "provider_request_budget_exhausted"),
        ("deadline", "workflow_deadline_expired"),
        ("description", "task_prompt_reference_changed"),
    ],
)
def test_inadmissible_resume_changes_nothing(
    paused, broker, monkeypatch, change, reason
):
    if change == "deadline":
        later = datetime.now(timezone.utc) + timedelta(seconds=601)
        monkeypatch.setattr(workflow, "trusted_utc_now", lambda: later)
    elif change == "description":
        paused.task.description = "Do something else."
        paused.db.commit()
    elif change == "policy":
        monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_REQUESTS", 9)
    elif change == "spent":
        _spend_all(paused)
    else:
        workflow.close_session_workflows(
            paused.db, paused.session.id, reason="session_stopped"
        )
    before = (paused.session.status, paused.session.instance_id)

    with pytest.raises(HTTPException) as refused:
        _resume(paused)

    assert (refused.value.status_code, refused.value.detail) == (409, reason)
    paused.db.expire_all()
    assert (paused.session.status, paused.session.instance_id) == before
    assert paused.db.query(TaskExecution).count() == 1
    assert broker.calls == []
    actions = _actions(paused)
    assert "resume_session" not in actions
    assert "stop_session" in actions


def test_accepted_plan_can_resume_without_any_request_left(paused, broker):
    paused.task.steps = '[{"step_number": 1}]'
    paused.db.commit()
    _spend_all(paused)
    _resume(paused)
    assert _spend(paused.db, _latest(paused.db)) is (
        budget.BudgetOutcome.PROVIDER_REQUEST_BUDGET_EXHAUSTED
    )


def test_concurrent_resume_admits_one_attempt(paused, broker):
    with paused.factory() as other:
        stale = other.get(type(paused.session), paused.session.id)
        stale_task = other.get(type(paused.task), paused.task.id)
        assert stale.status == "paused"
        _resume(paused)
        with pytest.raises(HTTPException) as refused:
            queue_checkpoint_resume(
                other, session=stale, task=stale_task, checkpoint_name=None
            )
    assert refused.value.status_code == 409
    assert paused.db.query(TaskExecution).count() == 2
    assert _latest(paused.db).status == TaskStatus.PENDING
    assert len(broker.calls) == 1


def test_broker_outage_leaves_a_recoverable_delivery(paused, broker):
    broker.down = True
    _resume(paused)
    attempt = _latest(paused.db)
    assert (attempt.status, attempt.dispatch_state) == (TaskStatus.PENDING, "READY")

    broker.down = False
    attempt.dispatch_next_attempt_at = None
    paused.db.commit()
    workflow.reconcile_task_execution_dispatches(
        paused.db, publisher=broker.apply_async
    )
    assert [call["task_execution_id"] for call in broker.calls] == [attempt.id]


def test_reply_continues_in_the_same_workflow_and_reaches_the_model(paused, broker):
    db, session = paused.db, paused.session
    session.status = "awaiting_input"
    request = InterventionRequest(
        session_id=session.id,
        task_id=None,
        project_id=session.project_id,
        intervention_type="guidance",
        prompt="Which format?",
        status="pending",
    )
    db.add(request)
    db.commit()
    assert "submit_guidance" in _actions(paused)

    submit_intervention_reply(db, intervention_id=request.id, operator_reply="Use CSV")

    owner = budget.resolve_task_execution_workflow(db, _latest(db).id)
    assert owner.root_task_execution_id == paused.attempt.id
    assert len(broker.calls) == 1
    guidance = db.query(LogEntry).filter(LogEntry.message.like("[OPERATOR_GUIDANCE]%"))
    assert "Use CSV" in guidance.one().message


def test_unbudgeted_attempt_cannot_resume_under_enforcement(paused, monkeypatch):
    monkeypatch.setattr(
        workflow, "resolve_task_execution_workflow", lambda *_a, **_k: None
    )
    with pytest.raises(HTTPException) as refused:
        _resume(paused)
    assert refused.value.detail == "resume_attempt_unbudgeted"


def test_finished_worker_leaves_no_undeliverable_pending_attempt(dispatch_db):
    """The TE 367 shape: a paused Session whose attempt went back to PENDING."""
    _, _, _, db = dispatch_db
    _, session, task, link, attempt = _graph(db, session_status="paused")
    attempt.status = TaskStatus.RUNNING
    db.commit()

    _sync_task_execution_from_task_state(
        db, attempt.id, task=task, session_task_link=link
    )
    assert attempt.status == TaskStatus.CANCELLED

    attempt.status = TaskStatus.RUNNING
    session.continuation_task_id = task.id
    session.continuation_task_execution_id = attempt.id
    db.commit()
    _sync_task_execution_from_task_state(
        db, attempt.id, task=task, session_task_link=link
    )
    assert attempt.status == TaskStatus.PENDING


def test_resume_replaces_an_undeliverable_pending_attempt(dispatch_db, broker):
    _, _, _, db = dispatch_db
    _, session, _, _, orphan = _graph(db, session_status="paused")

    asyncio.run(resume_session_lifecycle(db, session.id))

    replacement = _latest(db)
    assert db.get(TaskExecution, orphan.id).status == TaskStatus.CANCELLED
    assert replacement.status == TaskStatus.PENDING
    assert [call["task_execution_id"] for call in broker.calls] == [replacement.id]


def test_lost_steps_are_repeated_without_new_repair_allowance():
    state = SimpleNamespace(
        plan=[{"step_number": 1}, {"step_number": 2}],
        execution_results=["done"],
        current_step_index=1,
        changed_files=["app.py"],
        completion_repair_attempts=1,
        status=OrchestrationStatus.PLANNING,
    )
    _restart_plan_in_fresh_workspace(state, lambda *_a, **_k: None)
    assert (state.current_step_index, state.execution_results) == (0, [])
    assert state.changed_files == []
    assert state.status == OrchestrationStatus.EXECUTING
    assert len(state.plan) == 2 and state.completion_repair_attempts == 1


@pytest.mark.parametrize("old, accepted", [("def f850():", True), ("absent", False)])
def test_an_accepted_plan_is_still_valid_on_resume(tmp_path, old, accepted):
    """A stored Plan has no Planning evidence; its targets are read again.

    Together these files exceed the source that Planning can show at once.
    """

    source = "".join(f"def f{n}():\n    return {n}\n\n\n" for n in range(900))
    tests = ["tests/test_app.py", "tests/test_cli.py", "tests/test_io.py"]
    files = ["app.py", "cli.py", "io_tools.py", *tests]
    (tmp_path / "tests").mkdir()
    for name in files:
        (tmp_path / name).write_text(source, encoding="utf-8")
    ops = [
        {"op": "append_file", "path": name, "content": "\n\nX = 1\n"} for name in files
    ]
    ops[0] = {
        "op": "replace_in_file",
        "path": "app.py",
        "old": old,
        "new": "def g850():",
    }
    plan = [
        {
            "step_number": 1,
            "description": "Rename the function",
            "commands": [],
            "rollback": None,
            "expected_files": files,
            "ops": ops,
            "verification": "python -m pytest -q tests/test_app.py",
        }
    ]
    text = f"Rename f850 in app.py, cli.py and io_tools.py. Add tests to {', '.join(tests)}."
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=text,
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
        title="Rename f850",
        description=text,
    )
    assert verdict.accepted is accepted, verdict.reasons


def test_session_logs_keep_the_part_before_the_pause(paused, broker):
    db, session = paused.db, paused.session
    before = paused.attempt.dispatch_session_instance_id
    assert session_run_generations(db, session) == [session.instance_id, before]
    _resume(paused)
    db.expire_all()
    for generation in (before, session.instance_id, "another-run"):
        db.add(
            LogEntry(
                session_id=session.id,
                session_instance_id=generation,
                level="INFO",
                message=f"from {generation}",
            )
        )
    db.commit()
    assert session_run_generations(db, session) == [session.instance_id, before]

    logs = get_session_logs_payload(db, session.id)["logs"]
    messages = {log.message for log in logs}
    assert {f"from {before}", f"from {session.instance_id}"} <= messages
    assert "from another-run" not in messages


def _due(db, attempt):
    db.expire_all()
    attempt.dispatch_next_attempt_at = None
    db.commit()


def test_undelivered_work_is_shown_until_a_worker_claims_it(paused, broker):
    db, session = paused.db, paused.session
    broker.down = True
    _resume(paused)
    attempt = _latest(db)
    assert session.last_alert_level == "warning"
    assert "could not be handed to a Worker" in session.last_alert_message

    broker.down = False
    _due(db, attempt)
    workflow.reconcile_task_execution_dispatches(db, publisher=broker.apply_async)
    db.expire_all()
    assert "no Worker has started it yet" in session.last_alert_message
    assert settle_refused_dispatches(db) == []

    assert _claim(db, session, paused.task, attempt) == (True, "claimed")
    db.expire_all()
    assert session.last_alert_message is None


def test_work_refused_for_good_ends_instead_of_blocking_the_project(
    paused, broker, monkeypatch
):
    db, session = paused.db, paused.session
    broker.down = True
    _resume(paused)
    attempt = _latest(db)
    _due(db, attempt)
    late = datetime.now(timezone.utc) + timedelta(hours=1)
    monkeypatch.setattr(workflow, "trusted_utc_now", lambda: late)
    workflow.reconcile_task_execution_dispatches(db, publisher=broker.apply_async)
    db.expire_all()
    assert (attempt.status, attempt.dispatch_state) == (TaskStatus.PENDING, "REFUSED")

    assert settle_refused_dispatches(db) == [attempt.id]
    db.expire_all()
    assert attempt.status == TaskStatus.CANCELLED
    assert (session.status, session.is_active) == ("paused", False)
    assert "workflow_deadline_expired" in session.last_alert_message
    assert settle_refused_dispatches(db) == []
