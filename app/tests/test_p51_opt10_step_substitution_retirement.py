"""P51-OPT-10 provider-free retirement controls for step substitution."""

from __future__ import annotations

import json

import pytest

pytest_plugins = ("app.tests.test_phase40e4r3b1r3_durable_dispatch",)

from app.tasks import worker
from app.tests.test_phase40e4r3b1r3_durable_dispatch import _configure, _graph
from app.tests.test_p51_verify03_r2_worker_integration import (
    _patch_worker_boundaries,
)
from app.tests.test_post33_exec2_structured_orchestrator_consumption import (
    DirectRuntimeStub,
    _make_loop_context,
    _run_loop,
)


def _invalid_step(*, commands, ops=None, verification=None):
    return {
        "step_number": 1,
        "description": "Invalid accepted execution step",
        "commands": commands,
        "verification": verification,
        "rollback": None,
        "expected_files": ["retired.txt"] if ops else [],
        "ops": list(ops or []),
    }


def test_empty_step_refuses_without_post_acceptance_model_substitution(
    db_session, tmp_path
):
    runtime = DirectRuntimeStub(
        {"status": "completed", "output": '{"commands": ["touch retired.txt"]}'},
    )
    ctx, _, _ = _make_loop_context(
        db_session,
        tmp_path,
        step=_invalid_step(commands=[]),
        runtime=runtime,
    )

    result = _run_loop(ctx)

    assert result["status"] == "failed", result
    assert runtime.calls == []
    assert "manual review" in ctx.orchestration_state.abort_reason.lower()


def test_verification_only_step_refuses_without_running_verification_or_model(
    db_session, tmp_path
):
    runtime = DirectRuntimeStub(
        {"status": "completed", "output": '{"commands": ["touch retired.txt"]}'},
    )
    ctx, _, _ = _make_loop_context(
        db_session,
        tmp_path,
        step=_invalid_step(commands=[], verification="true"),
        runtime=runtime,
    )

    result = _run_loop(ctx)

    assert result["status"] == "failed"
    assert runtime.calls == []
    assert "manual review" in ctx.orchestration_state.abort_reason.lower()


def test_malformed_commands_with_file_operation_refuse_before_mutation(
    db_session, tmp_path
):
    runtime = DirectRuntimeStub(
        {"status": "completed", "output": '{"commands": ["touch retired.txt"]}'},
    )
    ctx, _, workspace = _make_loop_context(
        db_session,
        tmp_path,
        step=_invalid_step(
            commands={"command": "touch retired.txt"},
            ops=[
                {
                    "op": "write_file",
                    "path": "retired.txt",
                    "content": "must not be written\n",
                }
            ],
        ),
        runtime=runtime,
    )

    result = _run_loop(ctx)

    assert result["status"] == "failed"
    assert runtime.calls == []
    assert not (workspace / "retired.txt").exists()
    assert "manual review" in ctx.orchestration_state.abort_reason.lower()


@pytest.mark.parametrize("failure_owner", ["validation", "verdict_record"])
def test_stored_plan_exception_cannot_reach_execution_with_retained_plan(
    dispatch_db, monkeypatch, failure_owner
):
    _, _, _, db = dispatch_db
    project, session, task, _link, execution = _graph(db)
    task.steps = json.dumps(
        [
            {
                "step_number": 1,
                "description": "Reuse the stored command step",
                "commands": ["true"],
                "verification": None,
                "rollback": None,
                "expected_files": [],
                "ops": [],
            }
        ]
    )
    db.commit()
    assert _configure(db, session, task, execution)
    execution.dispatch_state = "READY"
    db.commit()
    _patch_worker_boundaries(monkeypatch, db, "unexpected execution")

    if failure_owner == "validation":

        def fail_validation(*_args, **_kwargs):
            raise RuntimeError("injected stored-plan validation failure")

        monkeypatch.setattr(worker.ValidatorService, "validate_plan", fail_validation)
    else:

        def fail_verdict_record(*_args, **_kwargs):
            raise RuntimeError("injected stored-plan verdict-record failure")

        monkeypatch.setattr(worker, "_record_validation_verdict", fail_verdict_record)

    planning_calls = []
    execution_plans = []

    def replan(*, ctx, **_kwargs):
        planning_calls.append(list(ctx.orchestration_state.plan))
        return {
            "status": "failed",
            "reason": "stored_plan_validation_exception_requires_replan",
        }

    def execute_step_loop(**kwargs):
        execution_plans.append(list(kwargs["ctx"].orchestration_state.plan))
        return {"status": "failed", "reason": "unexpected execution"}

    monkeypatch.setattr(worker, "_execute_planning_phase", replan)
    monkeypatch.setattr(worker, "_execute_step_loop", execute_step_loop)

    try:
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
    except RuntimeError as exc:
        result = {"status": "failed", "reason": str(exc)}

    assert result["status"] == "failed", result
    assert planning_calls and all(call == [] for call in planning_calls), (
        planning_calls,
        execution_plans,
        result,
    )
    assert execution_plans == [], (planning_calls, execution_plans, result)


@pytest.mark.parametrize(
    "failure_owner", ["normalization", "validation", "verdict_record"]
)
def test_resume_plan_exception_cannot_reach_execution_with_retained_plan(
    dispatch_db, monkeypatch, failure_owner
):
    _, _, _, db = dispatch_db
    project, session, task, _link, execution = _graph(db)
    db.commit()
    assert _configure(db, session, task, execution)
    execution.dispatch_state = "READY"
    db.commit()
    _patch_worker_boundaries(monkeypatch, db, "unexpected resume execution")

    class _FakeCheckpointService:
        def __init__(self, _db):
            pass

        def load_resume_checkpoint(self, *, session_id, checkpoint_name):
            assert session_id == session.id
            assert checkpoint_name == "autosave_latest"
            return {
                "_requested_checkpoint_name": checkpoint_name,
                "_resolved_checkpoint_name": checkpoint_name,
                "checkpoint_name": checkpoint_name,
                "context": {
                    "task_id": task.id,
                    "task_description": task.description,
                },
                "orchestration_state": {
                    "plan": [
                        {
                            "step_number": 1,
                            "description": "Resume the stored command step",
                            "commands": ["true"],
                            "verification": None,
                            "rollback": None,
                            "expected_files": [],
                            "ops": [],
                        }
                    ],
                    "current_step_index": 0,
                    "execution_results": [],
                },
                "step_results": [],
            }

    monkeypatch.setattr(worker, "CheckpointService", _FakeCheckpointService)
    if failure_owner == "normalization":

        def fail_normalization(*_args, **_kwargs):
            raise RuntimeError("injected resume-plan normalization failure")

        monkeypatch.setattr(
            worker, "_normalize_plan_with_live_logging", fail_normalization
        )
    elif failure_owner == "validation":

        def fail_validation(*_args, **_kwargs):
            raise RuntimeError("injected resume-plan validation failure")

        monkeypatch.setattr(worker.ValidatorService, "validate_plan", fail_validation)
    else:

        def fail_verdict_record(*_args, **_kwargs):
            raise RuntimeError("injected resume-plan verdict-record failure")

        monkeypatch.setattr(worker, "_record_validation_verdict", fail_verdict_record)

    planning_calls = []
    execution_plans = []

    def replan(*, ctx, **_kwargs):
        planning_calls.append(list(ctx.orchestration_state.plan))
        return {
            "status": "failed",
            "reason": "resume_plan_validation_exception_requires_replan",
        }

    def execute_step_loop(**kwargs):
        execution_plans.append(list(kwargs["ctx"].orchestration_state.plan))
        return {"status": "failed", "reason": "unexpected execution"}

    monkeypatch.setattr(worker, "_execute_planning_phase", replan)
    monkeypatch.setattr(worker, "_execute_step_loop", execute_step_loop)

    try:
        result = worker.execute_orchestration_task.apply(
            kwargs={
                "session_id": session.id,
                "task_id": task.id,
                "prompt": task.description,
                "resume_checkpoint_name": "autosave_latest",
                "expected_session_instance_id": session.instance_id,
                "task_execution_id": execution.id,
            },
            task_id=execution.dispatch_celery_task_id,
        ).get()
    except RuntimeError as exc:
        result = {"status": "failed", "reason": str(exc)}

    assert result["status"] == "failed", result
    assert planning_calls and all(call == [] for call in planning_calls), (
        planning_calls,
        execution_plans,
        result,
    )
    assert execution_plans == [], (planning_calls, execution_plans, result)


def test_invalid_stored_plan_is_discarded_before_execution(dispatch_db, monkeypatch):
    _, _, _, db = dispatch_db
    project, session, task, _link, execution = _graph(db)
    task.steps = json.dumps(
        [
            {
                "step_number": 1,
                "description": "Invalid historical step",
                "commands": [],
                "verification": None,
                "rollback": None,
                "expected_files": [],
                "ops": [],
            }
        ]
    )
    db.commit()
    assert _configure(db, session, task, execution)
    execution.dispatch_state = "READY"
    db.commit()
    _patch_worker_boundaries(monkeypatch, db, "unexpected invalid stored execution")

    planning_calls = []
    execution_plans = []

    def replan(*, ctx, **_kwargs):
        planning_calls.append(list(ctx.orchestration_state.plan))
        return {"status": "failed", "reason": "invalid_stored_plan_requires_replan"}

    def execute_step_loop(**kwargs):
        execution_plans.append(list(kwargs["ctx"].orchestration_state.plan))
        return {"status": "failed", "reason": "unexpected execution"}

    monkeypatch.setattr(worker, "_execute_planning_phase", replan)
    monkeypatch.setattr(worker, "_execute_step_loop", execute_step_loop)

    try:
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
    except RuntimeError as exc:
        result = {"status": "failed", "reason": str(exc)}

    assert result["status"] == "failed", result
    assert planning_calls and all(call == [] for call in planning_calls)
    assert execution_plans == []


def test_invalid_restored_checkpoint_is_discarded_before_execution(
    dispatch_db, monkeypatch
):
    _, _, _, db = dispatch_db
    project, session, task, _link, execution = _graph(db)
    db.commit()
    assert _configure(db, session, task, execution)
    execution.dispatch_state = "READY"
    db.commit()
    _patch_worker_boundaries(monkeypatch, db, "unexpected invalid resume execution")

    class _FakeCheckpointService:
        def __init__(self, _db):
            pass

        def load_resume_checkpoint(self, *, session_id, checkpoint_name):
            assert session_id == session.id
            assert checkpoint_name == "autosave_latest"
            return {
                "_requested_checkpoint_name": checkpoint_name,
                "_resolved_checkpoint_name": checkpoint_name,
                "checkpoint_name": checkpoint_name,
                "context": {"task_id": task.id, "task_description": task.description},
                "orchestration_state": {
                    "plan": [
                        {
                            "step_number": 1,
                            "description": "Invalid restored step",
                            "commands": [],
                            "verification": None,
                            "rollback": None,
                            "expected_files": [],
                            "ops": [],
                        }
                    ],
                    "current_step_index": 0,
                    "execution_results": [],
                },
                "step_results": [],
            }

    monkeypatch.setattr(worker, "CheckpointService", _FakeCheckpointService)
    planning_calls = []
    execution_plans = []

    def replan(*, ctx, **_kwargs):
        planning_calls.append(list(ctx.orchestration_state.plan))
        return {"status": "failed", "reason": "invalid_checkpoint_requires_replan"}

    def execute_step_loop(**kwargs):
        execution_plans.append(list(kwargs["ctx"].orchestration_state.plan))
        return {"status": "failed", "reason": "unexpected execution"}

    monkeypatch.setattr(worker, "_execute_planning_phase", replan)
    monkeypatch.setattr(worker, "_execute_step_loop", execute_step_loop)

    try:
        result = worker.execute_orchestration_task.apply(
            kwargs={
                "session_id": session.id,
                "task_id": task.id,
                "prompt": task.description,
                "resume_checkpoint_name": "autosave_latest",
                "expected_session_instance_id": session.instance_id,
                "task_execution_id": execution.id,
            },
            task_id=execution.dispatch_celery_task_id,
        ).get()
    except RuntimeError as exc:
        result = {"status": "failed", "reason": str(exc)}

    assert result["status"] == "failed", result
    assert planning_calls and all(call == [] for call in planning_calls)
    assert execution_plans == []
