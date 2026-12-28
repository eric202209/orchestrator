"""Focused P51-VERIFY-03-R2 Worker and budget integration controls."""

from __future__ import annotations

import json
import pytest

pytest_plugins = ("app.tests.test_phase40e4r3b1r3_durable_dispatch",)

from app.config import settings
from app.models import (
    ProviderRequestReservation,
    TaskExecution,
    TaskStatus,
)
from app.services.execution import workflow_budget
from app.services.execution import workflow_lifecycle
from app.services.execution.workflow_budget import ReservationStatus
from app.services.agents.runtime_configuration import (
    BackendRole,
    RoleRuntimeConfiguration,
)
from app.services.orchestration.run_state import mark_task_attempt_failed
from app.tasks import worker
from app.tests.test_phase40e4r3b1r3_durable_dispatch import (
    _configure,
    _graph,
)


class _ProviderFreeRuntime:
    task_execution_id = None

    async def get_session_context(self):
        return {"backend": "fixture", "model": "fixture"}

    def get_backend_metadata(self):
        return {
            "backend": "fixture",
            "model_family": "fixture",
            "role": "execution",
            "capabilities": {"supports_step_reasoning": True},
        }

    def bind_runtime_workspace(self, _context):
        return None

    def release_runtime_workspace_binding(self):
        return None


def _enable_budget(monkeypatch):
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_ID", "p51-r2")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_POLICY_VERSION", "1")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_REQUESTS", 3)
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_DURATION_SECONDS", 600)


def _patch_worker_boundaries(monkeypatch, db, reason):
    config = RoleRuntimeConfiguration(
        role=BackendRole.EXECUTION,
        backend_name="fixture",
        model_family="fixture",
        adaptation_profile="stub",
    )
    monkeypatch.setattr(worker, "get_db_session", lambda: db)
    monkeypatch.setattr(worker, "_route_one_shot_if_requested", lambda *a, **k: None)
    monkeypatch.setattr(worker, "resolve_runtime_configuration", lambda *a, **k: config)
    monkeypatch.setattr(
        worker, "validate_runtime_provider_contract", lambda *a, **k: None
    )
    monkeypatch.setattr(
        worker, "build_runtime_identity_projection", lambda *a, **k: None
    )
    monkeypatch.setattr(worker, "_runtime_selection_details", lambda *a, **k: {})
    monkeypatch.setattr(
        worker, "_start_task_invocation_provenance", lambda *a, **k: (None, None)
    )
    monkeypatch.setattr(
        worker, "register_forced_termination_cleanup", lambda *_: lambda: None
    )
    monkeypatch.setattr(worker, "_capacity_admission_backend", lambda *_: None)
    monkeypatch.setattr(
        worker, "_should_force_review_execution_profile", lambda *a: False
    )
    monkeypatch.setattr(
        worker, "_should_execute_in_canonical_project_root", lambda *a: False
    )
    monkeypatch.setattr(worker, "_should_reject_stale_dispatch_claim", lambda **_: None)
    monkeypatch.setattr(worker, "_record_live_log", lambda *a, **k: None)
    monkeypatch.setattr(
        worker, "create_agent_runtime", lambda *a, **k: _ProviderFreeRuntime()
    )

    def _returned_failure(**kwargs):
        ctx = kwargs["ctx"]
        task_execution = (
            db.query(TaskExecution).filter_by(id=ctx.task_execution_id).one()
        )
        mark_task_attempt_failed(
            task=ctx.task,
            session_task_link=ctx.session_task_link,
            task_execution=task_execution,
            error_message=reason,
        )
        db.commit()
        return {"status": "failed", "reason": reason}

    monkeypatch.setattr(worker, "_execute_step_loop", _returned_failure)


@pytest.mark.parametrize(
    ("reason", "expected_session_status"),
    [
        ("debug_repair_authority_refused", "paused"),
        ("debug_parse_error", "paused"),
        ("verification_failed", "failed"),
    ],
)
def test_worker_returned_terminal_failure_closes_bound_workflow(
    dispatch_db, monkeypatch, reason, expected_session_status
):
    _enable_budget(monkeypatch)
    _, _, _, db = dispatch_db
    project, session, task, link, execution = _graph(db)
    task.execution_profile = "review_only"
    task.workflow_stage = "review"
    task.steps = json.dumps(
        [
            {
                "step_number": 1,
                "description": "Run the bounded fixture step",
                "commands": ["true"],
                "verification": "true",
                "rollback": None,
                "expected_files": [],
                "ops": [],
            }
        ]
    )
    db.commit()
    assert _configure(db, session, task, execution)
    db.commit()
    assert (
        workflow_lifecycle.bind_new_root(
            db, execution.id, expected_session_instance_id=session.instance_id
        )
        is workflow_budget.BudgetOutcome.CREATED
    )
    execution.dispatch_state = "READY"
    db.commit()
    bound_workflow = workflow_budget.resolve_task_execution_workflow(db, execution.id)
    binding = workflow_budget.resolve_task_execution_binding(db, execution.id)
    assert binding.binding_kind == "ROOT"
    reservation = workflow_budget.reserve_provider_request(
        db,
        workflow_uuid=bound_workflow.workflow_uuid,
        idempotency_key=workflow_budget.new_idempotency_key(),
        stage="planning",
        runtime_role="planning",
        task_execution_id=execution.id,
    )
    assert reservation.reserved is True
    reservation_uuid = reservation.reservation.reservation_uuid
    deadline_before = workflow_budget.resolve_task_execution_workflow(
        db, execution.id
    ).deadline_at
    db.commit()
    _patch_worker_boundaries(monkeypatch, db, reason)

    result = worker.execute_orchestration_task.apply(
        kwargs={
            "session_id": session.id,
            "task_id": task.id,
            "prompt": task.description,
            "expected_session_instance_id": session.instance_id,
            "task_execution_id": execution.id,
        },
        task_id=execution.dispatch_celery_task_id,
    ).get()

    assert result["status"] == "failed", result
    db.expire_all()
    current_execution = db.query(TaskExecution).filter_by(id=execution.id).one()
    current_session = db.query(type(session)).filter_by(id=session.id).one()
    assert current_execution.status is TaskStatus.FAILED
    assert current_execution.dispatch_state == "TERMINAL"
    assert current_session.status == expected_session_status
    assert db.query(TaskExecution).filter_by(session_id=session.id).count() == 1
    workflow = workflow_budget.resolve_task_execution_workflow(db, execution.id)
    assert workflow.status == "CLOSED"
    assert workflow.reserved_requests == 1
    assert workflow.deadline_at == deadline_before
    persisted_reservation = (
        db.query(ProviderRequestReservation)
        .filter_by(reservation_uuid=reservation_uuid)
        .one()
    )
    assert persisted_reservation.workflow_uuid == workflow.workflow_uuid
    assert persisted_reservation.task_execution_id == execution.id
    assert persisted_reservation.status == ReservationStatus.RESERVED.value
