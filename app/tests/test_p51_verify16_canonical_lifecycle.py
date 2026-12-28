"""Canonical CORE15 preflight, using the established durable Worker fixture."""

import asyncio
from datetime import timedelta, timezone
import json
import socket

import pytest

pytest_plugins = ("app.tests.test_phase40e4r3b1r3_durable_dispatch",)

from fastapi import HTTPException

from app.models import (
    ProviderRequestReservation,
    SessionState,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
    WorkflowBudget,
)
from app.services.execution import workflow_budget, workflow_lifecycle
from app.services.orchestration.phases import planning_flow
from app.services.session.session_lifecycle_service import resume_session_lifecycle
from app.tasks import worker
from app.tests.test_phase40e4r3b1r3_durable_dispatch import _configure, _graph
from app.tests.test_p51_verify03_r2_worker_integration import (
    _ProviderFreeRuntime,
    _enable_budget,
    _patch_worker_boundaries,
)


def test_immutable_preflight_canonical_worker_and_resources(
    dispatch_db, monkeypatch, tmp_path
):
    path, _, factory, db = dispatch_db
    _enable_budget(monkeypatch)
    project, session, task, link, execution = _graph(db)
    project.workspace_path = str(tmp_path / "workspace")
    task.plan_position = 1
    task.execution_profile = "full_lifecycle"
    task.workflow_stage = "implementation"
    db.commit()
    assert _configure(db, session, task, execution)
    db.commit()  # Independent budget transactions require committed dispatch.
    context = {"planner_contract": {"schema": "bounded-v1"}}
    with factory() as independent:
        supplied = independent.get(TaskExecution, execution.id)
        assert supplied.dispatch_invocation["context"] == context
        assert supplied.task_id == task.id and supplied.session_id == session.id
    assert path.is_relative_to(tmp_path)
    assert (
        workflow_lifecycle.bind_new_root(
            db, execution.id, expected_session_instance_id=session.instance_id
        )
        is workflow_budget.BudgetOutcome.CREATED
    )
    execution.dispatch_state = "READY"
    db.commit()
    root = workflow_budget.resolve_task_execution_workflow(db, execution.id)
    identity = (root.workflow_uuid, root.max_duration_seconds, session.instance_id)
    binding = workflow_budget.resolve_task_execution_binding(db, execution.id)
    assert binding.binding_kind == "ROOT"
    assert db.query(ProviderRequestReservation).count() == 0

    _patch_worker_boundaries(monkeypatch, db, "unused")
    calls = []

    def forbidden(*args, **kwargs):
        calls.append("forbidden")
        raise AssertionError("provider, Discovery, or execution reached")

    def refuse_socket(*args, **kwargs):
        raise AssertionError("network disabled")

    monkeypatch.setattr(socket.socket, "connect", refuse_socket)
    monkeypatch.setattr(planning_flow, "_prepare_planning_source_context", forbidden)
    monkeypatch.setattr(worker, "_execute_step_loop", forbidden)
    monkeypatch.setattr(_ProviderFreeRuntime, "execute_task", forbidden, raising=False)
    monkeypatch.setattr(worker.execute_orchestration_task, "retry", forbidden)
    # The real Worker and Planning entry receive the exact durable context.
    result = worker.execute_orchestration_task.apply(
        kwargs={
            "session_id": session.id,
            "task_id": task.id,
            "prompt": task.description,
            "context": context,
            "expected_session_instance_id": session.instance_id,
            "task_execution_id": execution.id,
        },
        task_id=execution.dispatch_celery_task_id,
    ).get(propagate=False)
    assert isinstance(result, RuntimeError), result
    assert str(result) == "repair_candidate_rejected_by_bootstrap_contract"
    assert calls == []
    with factory() as independent:
        current = independent.get(TaskExecution, execution.id)
        current_task = independent.get(type(task), task.id)
        current_session = independent.get(type(session), session.id)
        assert current.status is TaskStatus.FAILED
        assert current.dispatch_state == "TERMINAL"
        assert current_task.status is TaskStatus.FAILED
        assert not current_task.steps
        assert "registered planner contract" in current_task.error_message
        # Failure reporting captures an empty delta; that is not a candidate.
        failed_delta = independent.query(TaskExecutionChangeSet).one()
        assert failed_delta.status == "failed"
        assert failed_delta.added_files == []
        assert failed_delta.modified_files == []
        assert failed_delta.deleted_files == []
        assert current_task.promoted_at is None
        for stored in independent.query(SessionState).all():
            assert not json.loads(stored.plan or "null")
        assert current.dispatch_session_instance_id == identity[2]
        assert current_session.instance_id != identity[2]  # terminal authority revoked
        assert current.failure_category == "planning_contract_violation"
        assert current_session.status == "failed"
        assert independent.query(TaskExecution).count() == 1
        assert independent.query(ProviderRequestReservation).count() == 0
        settled = workflow_budget.resolve_task_execution_workflow(
            independent, execution.id
        )
        assert settled.workflow_uuid == identity[0]
        started = current.dispatch_claimed_at.replace(tzinfo=timezone.utc)
        assert settled.deadline_at == started + timedelta(seconds=identity[1])
        assert settled.status == "CLOSED"
        assert settled.reserved_requests == 0
        assert independent.query(WorkflowBudget).count() == 1
        with pytest.raises(HTTPException) as refused:
            asyncio.run(resume_session_lifecycle(independent, session.id))
        assert refused.value.status_code == 400
        assert refused.value.detail == "Session is not resumable"
        assert independent.query(TaskExecution).count() == 1
        assert independent.query(WorkflowBudget).count() == 1
        assert calls == []
