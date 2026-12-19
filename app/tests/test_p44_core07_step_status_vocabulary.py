"""P44-CORE-07: step-status vocabulary of the deterministic completion summary.

``StepResult.status`` is the normalized step status ``"success" | "failed"``.
``assess_step_execution`` maps the raw channel or runtime status (for example
the local channels' ``"completed"``) into it before a ``StepResult`` exists.
The deterministic summary counted ``status == "completed"``, which is raw
channel vocabulary. P44-EVAL-08-R1 therefore reported "Completed steps: 0/3"
for a TaskExecution whose three steps had all succeeded.

All tests are provider-free and use the production ``StepResult``,
``OrchestrationState``, ``restore_step_result``, ``execute_step_loop`` and
summary functions.
"""

from __future__ import annotations

import pytest

from app.services.orchestration.phases.completion_summary import (
    _deterministic_task_summary,
    _generate_task_summary_with_fallback,
)
from app.services.orchestration.prompt_templates import (
    OrchestrationState,
    StepResult,
)
from app.services.orchestration.state.persistence import (
    restore_step_result,
    serialize_step_result,
)
from app.tests.test_p44_core06_execution_result_authority import (
    EVAL08_TEST_FORMAT,
    _context,
    _run_loop,
    _write,
)

_R1_PLAN_IDENTITY = "2f2340833fb566614ce99ee4633531ecdab6b3a26ccf505ab2f1c3776101b7f6"


def _r1_step(step_number, output, files_changed=(), verification_output=""):
    # The persisted P44-EVAL-08-R1 step-result shape (checkpoint
    # ``step_results``). Outputs are shortened and paths are neutral.
    return {
        "step_number": step_number,
        "status": "success",
        "output": output,
        "verification_output": verification_output,
        "files_changed": list(files_changed),
        "created_files": [],
        "task_execution_id": 1,
        "workspace_identity": "/runtime/tasks/1/1",
        "accepted_plan_identity": _R1_PLAN_IDENTITY,
        "error_message": "",
        "attempt": 1,
    }


R1_STEP_RESULTS = [
    _r1_step(1, "$ cat tests/test_format.py\n    except ValueError:\n"),
    _r1_step(
        2,
        "replace_in_file clockfmt/format.py (1 replacement)\n"
        "append_file tests/test_format.py (160 chars)",
        files_changed=("clockfmt/format.py", "tests/test_format.py"),
    ),
    _r1_step(3, "4 passed in 0.00s", verification_output="4 passed in 0.00s"),
]
R1_PLAN = [{"step_number": n} for n in (1, 2, 3)]


def _state(results, plan):
    state = OrchestrationState(session_id="1", task_description="p44-core07")
    state.plan = list(plan)
    state.execution_results = list(results)
    return state


def _restored(statuses):
    return [
        restore_step_result({"step_number": n, "status": s})
        for n, s in enumerate(statuses, start=1)
    ]


# --- 1. The original P44-EVAL-08-R1 defect ----------------------------------------------


def test_r1_persisted_step_results_summarize_as_three_of_three():
    restored = [restore_step_result(item) for item in R1_STEP_RESULTS]
    assert [r.status for r in restored] == ["success"] * 3

    # P51-VERIFY-03-R2: changed files come from the effective Change Set.
    summary = _deterministic_task_summary(
        _state(restored, R1_PLAN), ["clockfmt/format.py", "tests/test_format.py"]
    )

    assert "Completed steps: 3/3." in summary, summary
    assert "Changed files: clockfmt/format.py, tests/test_format.py." in summary


def test_record_success_steps_summarize_through_fallback_entrypoint(monkeypatch):
    monkeypatch.delenv("ORCHESTRATOR_GENERATE_LLM_TASK_SUMMARY", raising=False)
    state = _state([], R1_PLAN)
    for item in R1_STEP_RESULTS:
        state.record_success(restore_step_result(item))

    class _Ctx:
        orchestration_state = state

    result = _generate_task_summary_with_fallback(ctx=_Ctx(), summary_prompt="p")

    assert result["source"] == "deterministic"
    assert "Completed steps: 3/3." in result["output"]
    assert result["pn_summary"] == result["output"]


def test_step_loop_success_is_counted_by_summary(db_session, tmp_path, monkeypatch):
    # Producer -> consumer: the canonical loop records the EVAL-08 inspection
    # (raw channel status "completed") as StepResult "success".
    ctx, _, runtime, debug_runtime, project_dir = _context(
        db_session,
        tmp_path,
        monkeypatch,
        step={
            "commands": ["cat tests/test_format.py"],
            "verification": "test -f tests/test_format.py",
        },
    )
    _write(project_dir, "tests/test_format.py", EVAL08_TEST_FORMAT)

    result = _run_loop(ctx)

    assert result["status"] == "completed", result
    assert runtime.prompts == [] and debug_runtime.prompts == []
    state = ctx.orchestration_state
    assert [r.status for r in state.execution_results] == ["success"]
    summary = _deterministic_task_summary(state)
    assert f"Completed steps: 1/{len(state.plan)}." in summary, summary
    assert len(state.plan) == 1


# --- 2-4. Only the normalized success status counts --------------------------------------


def test_mixed_success_and_failed_steps_count_only_successes():
    results = _restored(["success", "failed", "success"])
    summary = _deterministic_task_summary(_state(results, R1_PLAN))
    assert "Completed steps: 2/3." in summary, summary


@pytest.mark.parametrize(
    "status", ["pending", "running", "cancelled", "refused", "failed"]
)
def test_non_success_step_statuses_are_not_counted(status):
    results = _restored(["success", status])
    summary = _deterministic_task_summary(_state(results, R1_PLAN[:2]))
    assert "Completed steps: 1/2." in summary, summary


@pytest.mark.parametrize("status", ["", None, "unknown", "SUCCESS ", "ok", "passed"])
def test_unknown_step_statuses_are_not_counted(status):
    results = [StepResult(step_number=1, status=status)]
    summary = _deterministic_task_summary(_state(results, R1_PLAN[:1]))
    assert "Completed steps: 0/1." in summary, summary


def test_missing_persisted_status_restores_as_failed_and_is_not_counted():
    restored = restore_step_result({"step_number": 1})
    assert restored.status == "failed"
    summary = _deterministic_task_summary(_state([restored], R1_PLAN[:1]))
    assert "Completed steps: 0/1." in summary, summary


def test_raw_channel_completed_is_not_a_step_result_success_status():
    # "completed" is raw channel/runtime vocabulary. No StepResult producer
    # persists it (every producer normalizes to success|failed first), so the
    # summary does not accept it as a step success.
    results = [StepResult(step_number=1, status="completed")]
    summary = _deterministic_task_summary(_state(results, R1_PLAN[:1]))
    assert "Completed steps: 0/1." in summary, summary


# --- 5-6. Persistence round trip and empty collections -----------------------------------


def test_serialize_restore_round_trip_preserves_success_count():
    original = [restore_step_result(item) for item in R1_STEP_RESULTS]
    round_tripped = [restore_step_result(serialize_step_result(r)) for r in original]
    summary = _deterministic_task_summary(_state(round_tripped, R1_PLAN))
    assert "Completed steps: 3/3." in summary, summary


def test_empty_step_collection_summary_is_unchanged():
    summary = _deterministic_task_summary(_state([], []))
    assert summary == (
        "Task execution finished. " "Completed steps: 0/0. Changed files: none."
    )
