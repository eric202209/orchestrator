"""P47-ARCH-23: in-Execution Plan revision and terminal Reflection retirement.

Provider-free. The loop cases drive production ``execute_step_loop`` in C2 mode
with the CORE-01 offline harness (fake Sandbox Gateway, recording fake
runtimes); the failure cases drive production ``handle_task_failure``.

Before ARCH-23 a ``revise_plan`` Debug answer replaced the accepted Plan and
``record_validation_verdict`` persisted a second accepted ``validation_plan``
checkpoint whose APA was minted during Execution, outside Planning admission
(no source materialization, no CORE-22 preflight). After ARCH-23 the answer
ends the attempt through the existing terminal path.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models import TaskCheckpoint, TaskExecution, TaskStatus
from app.services.orchestration.events.event_types import (
    EventType,
    is_known_event_type,
)
from app.tests.phase33c4_test_helpers import (
    execute_step_loop_with_observed_baselines,
    reseal_executor_test_authority,
)
from app.services.orchestration.phases.failure_flow import handle_task_failure
from app.services.orchestration.prompt_templates import (
    OrchestrationState,
    PromptTemplates,
)
from app.services.orchestration.recovery.failure_classifier import FailureClassifier
from app.services.orchestration.recovery.recovery_policy import PolicyTable
from app.services.orchestration.recovery.recovery_strategy_registry import (
    RecoveryStrategyRegistry,
)
from app.services.orchestration.state.execution_states import TerminalReason
from app.services.orchestration.state.persistence import (
    append_orchestration_event,
    load_accepted_path_authority,
    read_orchestration_events,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)
from app.services.orchestration.validation.workspace_guard import (
    normalize_plan_with_live_logging,
)
from app.services.workspace.control_state_paths import control_state_of
from app.tests.test_p44_core01_r1_legacy_debug_repair_route import (
    MISSING_FILE_STEP,
    _legacy_responses,
)
from app.tests.test_p44_core01_typed_refusal_routing import (
    FAILED_PYTEST,
    PYTEST,
    _extract_structured_text,
    _gateway,
    _loop,
    _normalize_step,
    _ops_fix,
    _result,
    c2_env,  # noqa: F401  (fixture)
)
from app.tests.test_phase36_maint_la1_e3_recovery_retry import (
    _RetryTask,
    _ctx,
    _noop,
    _seed,
)

REVISED_STEP = {
    "step_number": 1,
    "description": "Fix the demo value (revised, smaller step)",
    "commands": [],
    "verification": PYTEST,
    "expected_files": ["src/demo.py"],
    "ops": [
        {
            "op": "replace_in_file",
            "path": "src/demo.py",
            "old": "VALUE = 3\n",
            "new": "VALUE = 1  # revised\n",
        }
    ],
}


def _run_with_real_normalization(ctx):
    # Production normalization, so a revised Plan would survive into the loop.
    return execute_step_loop_with_observed_baselines(
        ctx=ctx,
        extract_structured_text=_extract_structured_text,
        normalize_step=_normalize_step,
        normalize_plan_with_live_logging=normalize_plan_with_live_logging,
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *a, **k: None,
        record_live_log_fn=lambda *a, **k: None,
    )


def _validation_checkpoints(db_session, task_id):
    return [
        json.loads(row.state_snapshot or "{}")
        for row in db_session.query(TaskCheckpoint)
        .filter(
            TaskCheckpoint.task_id == task_id,
            TaskCheckpoint.checkpoint_type == "validation_plan",
        )
        .order_by(TaskCheckpoint.id.asc())
        .all()
    ]


def _accepted_authority(db_session, ctx, plan, project_dir):
    return load_accepted_path_authority(
        db_session,
        task_id=ctx.task_id,
        session_id=ctx.session_id,
        task_execution_id=ctx.task_execution_id,
        plan=plan,
        workspace_identity=str(Path(project_dir).resolve()),
    )


# --- B: an unsupported revision after retirement ---------------------------------


@pytest.mark.parametrize("profile", ["test_only", "full_lifecycle"])
@pytest.mark.parametrize(
    "answer",
    [
        json.dumps({"fix_type": "revise_plan", "analysis": "step too large"}),
        "Analysis: the step is too large.\nFix: split the step into two.",
    ],
    ids=["structured_revise_plan", "prose_revision_request"],
)
def test_legacy_revise_plan_answer_is_refused_without_new_authority(
    db_session, tmp_path, monkeypatch, c2_env, profile, answer  # noqa: F811
):
    gateway = _gateway(monkeypatch, [_result("SUCCESS", 0, "1 passed")] * 2)
    # The second queued answer is what the retired revision request used to
    # receive; it must never be requested.
    _legacy_responses(
        monkeypatch,
        [{"output": answer}, {"output": json.dumps({"revised_plan": [REVISED_STEP]})}],
    )
    ctx, _, runtime, debug_runtime, restores, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        step_changes=MISSING_FILE_STEP,
    )
    ctx.execution_profile = profile
    accepted_plan = json.loads(json.dumps(ctx.orchestration_state.plan))
    authority = _accepted_authority(db_session, ctx, accepted_plan, project_dir)

    result = _run_with_real_normalization(ctx)

    assert result == {
        "status": "failed",
        "reason": TerminalReason.PLAN_REVISION_CAP_REACHED,
    }
    assert "revise_plan refused" in ctx.orchestration_state.abort_reason
    # One legacy Debug request; no revision request, no bounded request.
    assert len(runtime.prompts) == 1
    assert "Execution Mode:\ndebugging" in runtime.prompts[0]
    # The legacy contract no longer offers revision (the tmp path may contain
    # the test name, so match the contract strings).
    assert '"revise_plan"' not in runtime.prompts[0]
    assert "return `revise_plan`" not in runtime.prompts[0]
    assert debug_runtime.prompts == []
    # The accepted Plan and its single APA are unchanged; nothing executed.
    assert ctx.orchestration_state.plan == accepted_plan
    checkpoints = _validation_checkpoints(db_session, ctx.task_id)
    assert [row["status"] for row in checkpoints] == ["accepted"]
    assert (
        _accepted_authority(
            db_session, ctx, ctx.orchestration_state.plan, project_dir
        ).accepted_plan_identity
        == authority.accepted_plan_identity
        == accepted_plan_identity(accepted_plan)
    )
    assert "# revised" not in (project_dir / "src" / "demo.py").read_text()
    assert gateway.calls == []
    assert restores == ["plan revision refused"]
    # The attempt is failed, not reset for retry.
    execution = db_session.get(TaskExecution, ctx.task_execution_id)
    assert execution.status == TaskStatus.FAILED
    assert "revise_plan refused" in (ctx.task.error_message or "")


def test_bounded_revise_plan_answer_cannot_change_the_plan(
    db_session, tmp_path, monkeypatch, c2_env  # noqa: F811
):
    gateway = _gateway(
        monkeypatch,
        [_result("EXECUTION_FAILED", 1, FAILED_PYTEST)]
        + [_result("SUCCESS", 0, "1 passed")] * 2,
    )
    ctx, _, runtime, debug_runtime, _, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        debug_responses=[
            {
                "output": json.dumps(
                    {
                        "diagnosis": "Scripted.",
                        "fix_type": "revise_plan",
                        "revised_plan": [REVISED_STEP],
                    }
                )
            },
        ],
    )
    ctx.execution_profile = "full_lifecycle"
    accepted_plan = json.loads(json.dumps(ctx.orchestration_state.plan))

    result = _run_with_real_normalization(ctx)

    assert result["status"] == "failed"
    assert len(debug_runtime.prompts) == 1
    assert runtime.prompts == []
    assert ctx.orchestration_state.plan == accepted_plan
    assert [
        row["status"] for row in _validation_checkpoints(db_session, ctx.task_id)
    ] == ["accepted"]
    assert "# revised" not in (project_dir / "src" / "demo.py").read_text()
    assert [kind for kind, _ in gateway.calls] == ["pytest"]
    # The one bounded opportunity stays consumed.
    assert ctx.orchestration_state.debug_repair_task_execution_ids == [
        ctx.task_execution_id
    ]


def test_debug_contract_no_longer_offers_plan_revision():
    assert PromptTemplates.get_template("plan_revision") is None
    assert not hasattr(PromptTemplates, "build_plan_revision_prompt")
    assert "revise_plan" not in PromptTemplates.DEBUGGING_TASK
    from app.services.orchestration.diagnostics.debug_feedback import (
        BOUNDED_DEBUG_REPAIR_SUPPORTED_SHAPES,
    )
    from app.services.orchestration.policy import list_policy_profiles

    assert "revise_plan" not in " ".join(BOUNDED_DEBUG_REPAIR_SUPPORTED_SHAPES)
    for profile in list_policy_profiles():
        assert "max_plan_revisions" not in profile.to_dict()
        assert "max_plan_revisions" not in profile.to_dict()["effects"]


# --- C: authority-bound Debug Repair keeps the accepted Plan and its APA ---------


def test_bounded_debug_repair_still_delivers_under_the_accepted_authority(
    db_session, tmp_path, monkeypatch, c2_env  # noqa: F811
):
    _gateway(
        monkeypatch,
        [
            _result("EXECUTION_FAILED", 1, FAILED_PYTEST),
            _result("SUCCESS", 0, "1 passed"),
        ],
    )
    ctx, _, runtime, debug_runtime, _, project_dir = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        debug_responses=[_ops_fix(PYTEST)],
    )
    accepted_plan = json.loads(json.dumps(ctx.orchestration_state.plan))
    reseal_executor_test_authority(ctx)
    authority = _accepted_authority(db_session, ctx, accepted_plan, project_dir)

    result = _run_with_real_normalization(ctx)

    assert result["status"] == "completed", result
    assert len(debug_runtime.prompts) == 1 and runtime.prompts == []
    assert (project_dir / "src" / "demo.py").read_text() == "VALUE = 1\n"
    # The retried step is restored to the accepted projection, so Candidate
    # reloads the same single authority.
    assert ctx.orchestration_state.plan == accepted_plan
    assert (
        _accepted_authority(
            db_session, ctx, ctx.orchestration_state.plan, project_dir
        ).authority_identity
        == authority.authority_identity
    )
    assert len(_validation_checkpoints(db_session, ctx.task_id)) == 1


# --- E: resume of a historical revised Plan fails closed -------------------------


def test_resume_of_a_revised_plan_without_its_authority_fails_closed(
    db_session, tmp_path, monkeypatch, c2_env  # noqa: F811
):
    gateway = _gateway(monkeypatch, [])
    ctx, _, runtime, debug_runtime, _, project_dir = _loop(
        db_session, tmp_path, monkeypatch, verification=PYTEST
    )
    # A checkpoint restored from a pre-ARCH-23 revision: the Plan changed but
    # no accepted authority exists for it.
    ctx.orchestration_state.plan = [dict(REVISED_STEP)]

    result = _run_with_real_normalization(ctx)

    assert result["status"] == "failed"
    assert result["reason"] == "execution_authority_admission_failed"
    assert result["authority_error"]["code"] == "authority_plan_identity_mismatch"
    assert gateway.calls == []
    assert runtime.prompts == [] and debug_runtime.prompts == []
    assert (project_dir / "src" / "demo.py").read_text() == "VALUE = 2\n"
    assert len(_validation_checkpoints(db_session, ctx.task_id)) == 1


# --- F: retained EVAL-15 Reflection triggers, now without a provider request -----

# The exact exceptions behind the four EVAL-15 Reflection requests (cases B, D
# and E in docs/roadmap/reports/evidence/p47-eval15/*/control/events).
EVAL15_REFLECTION_TRIGGERS = [
    ("planning_validation_failed_after_repair", "unknown_failure"),
    ("planning_parse_error", "debug_parse_error"),
    ("post_plan_grounding_rejected_after_repair", "unknown_failure"),
]


class _RecordingRuntime:
    def __init__(self):
        self.calls = []

    async def invoke_prompt(self, prompt, **kwargs):
        self.calls.append(kwargs.get("session_prefix"))
        return {"status": "completed", "output": "advice"}

    async def execute_task(self, prompt, **kwargs):
        self.calls.append("execute_task")
        return {"status": "completed", "output": "advice"}


@pytest.mark.parametrize(("message", "failure_class"), EVAL15_REFLECTION_TRIGGERS)
def test_former_reflection_failures_stay_terminal_without_inference(
    db_session, tmp_path, monkeypatch, message, failure_class
):
    project, session, task, link, execution = _seed(db_session, tmp_path)
    ctx = _ctx(db_session, project, session, task, link, execution, should_retry=False)
    runtime = _RecordingRuntime()
    state = OrchestrationState(
        session_id=str(session.id),
        task_description=task.description or "",
        project_name=project.name,
        task_id=task.id,
        _project_dir_override=str(tmp_path / "runtime"),
    )
    ctx.runtime_service = runtime
    ctx.orchestration_state = state
    monkeypatch.setattr(
        "app.services.orchestration.phases.failure_flow._apply_knowledge_halt",
        lambda **_kwargs: False,
    )
    retry_task = _RetryTask()

    assert FailureClassifier.classify(RuntimeError(message)).failure_class == (
        failure_class
    )
    with pytest.raises(RuntimeError) as raised:
        handle_task_failure(
            self_task=retry_task,
            ctx=ctx,
            exc=RuntimeError(message),
            get_latest_session_task_link_fn=lambda *_a, **_k: link,
            write_project_state_snapshot_fn=_noop,
            save_orchestration_checkpoint_fn=_noop,
            record_live_log_fn=_noop,
        )

    # Same terminal disposition and original attribution; no provider request.
    assert str(raised.value) == message
    assert runtime.calls == []
    assert retry_task.retry_kwargs is None
    db_session.refresh(session)
    db_session.refresh(execution)
    db_session.refresh(task)
    assert session.status == "failed"
    assert execution.status == TaskStatus.FAILED
    assert (task.error_message or "").startswith(message)
    events = read_orchestration_events(control_state_of(state), session.id, task.id)
    types = [event["event_type"] for event in events]
    assert not [kind for kind in types if kind.startswith("recovery_reflection_")]
    routed = [
        e for e in events if e["event_type"] == EventType.RECOVERY_DECISION_ROUTED
    ]
    assert len(routed) == 1
    assert routed[0]["details"]["failure_class"] == failure_class
    assert routed[0]["details"]["strategy"] == "terminal"
    assert routed[0]["details"]["policy_version"] == PolicyTable.VERSION == "v3"
    failed = [e for e in events if e["event_type"] == EventType.TASK_FAILED]
    assert failed and failed[-1]["details"]["error"] == message


def test_route_takes_no_provider_callable():
    import inspect

    assert (
        "llm_callable"
        not in inspect.signature(RecoveryStrategyRegistry.route).parameters
    )


# --- G: historical Reflection and revision records remain readable ---------------


def test_historical_reflection_and_revision_events_remain_readable(tmp_path):
    for event_type in (
        EventType.RECOVERY_REFLECTION_STARTED,
        EventType.RECOVERY_REFLECTION_COMPLETED,
        EventType.RECOVERY_REFLECTION_SKIPPED,
        EventType.RECOVERY_REFLECTION_FAILED,
        EventType.PLAN_REVISED,
    ):
        assert is_known_event_type(event_type)
        append_orchestration_event(
            project_dir=tmp_path,
            session_id=7,
            task_id=8,
            event_type=event_type,
            details={"failure_class": "unknown_failure", "policy_version": "v2"},
        )

    events = read_orchestration_events(tmp_path, 7, 8)
    # The writer may add derived events (e.g. health score); the historical
    # records themselves must read back in order.
    assert [
        event["event_type"]
        for event in events
        if event["event_type"].startswith(("recovery_reflection_", "plan_revised"))
    ] == [
        "recovery_reflection_started",
        "recovery_reflection_completed",
        "recovery_reflection_skipped",
        "recovery_reflection_failed",
        "plan_revised",
    ]
