"""P47-CORE-25 — baseline-aware Python contract findings for existing-file appends.

The undefined test-name and decorator-root rules scan the file an append
produces.  Findings already present in the version-fenced pre-Plan file are
the baseline's; an occurrence on an appended line is always the Plan's, even
when the baseline has the same name.  Without fenced baseline evidence, or
after another operation changed the path, the rules keep their unattributed
whole-file scan.

Provider-free: production functions over isolated temporary workspaces.  The
historical more-itertools replay lives in the CORE-25 evidence probe.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.services.orchestration.phases.post_plan_source_grounding import (
    ground_post_plan_source_materialization,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.validation.validator import ValidatorService

IMPL = "pkg/core.py"
TEST = "tests/test_core.py"
TASK = "Add a focused regression test for the add helper in pkg/core.py."

# Names the pre-Plan file really leaves undefined (P47-OPTIMIZATION-01: the
# nested-scope names this baseline used before are no longer findings).
BASELINE_UNDEFINED = """
def test_legacy_names():
    assert x == helper()


def test_legacy_decorator():
    @wrap
    def inner():
        return add(1, 1)

    assert inner() == helper()
"""
VALID = "\n\ndef test_added_case():\n    assert add(2, 3) == 5\n"


def _test_source(cases: int) -> str:
    return (
        "from pkg.core import add\n"
        + BASELINE_UNDEFINED
        + "".join(
            f"\ndef test_case_{index}():\n    assert add({index}, 1) == {index + 1}\n"
            for index in range(cases)
        )
    )


def _workspace(tmp_path: Path, *, cases: int = 10) -> Path:
    root = (tmp_path / "ws").resolve()
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg/__init__.py").write_text("", encoding="utf-8")
    (root / IMPL).write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (root / TEST).write_text(_test_source(cases), encoding="utf-8")
    return root


def _plan(*steps: list[dict]) -> list[dict]:
    return [
        {
            "step_number": index + 1,
            "description": f"Change the regression tests (step {index + 1}).",
            "commands": [],
            "verification": f"python3 -m pytest -q {TEST}",
            "rollback": None,
            "expected_files": [TEST],
            "ops": ops,
        }
        for index, ops in enumerate(steps)
    ]


def _append(content: str, path: str = TEST) -> dict:
    return {"op": "append_file", "path": path, "content": content}


def _materialization(root: Path, plan: list[dict]):
    initial = materialize_planner_source_context(
        root,
        task_description=TASK,
        planner_contract=None,
        expected_paths=[IMPL],
        supporting_paths=(),
    )
    grounded = ground_post_plan_source_materialization(
        plan, project_dir=root, source_materialization=initial
    )
    assert grounded.ok, grounded.to_dict()
    return grounded.materialization


def _validate(plan, root: Path, materialization):
    return ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=TASK,
        execution_profile="full_lifecycle",
        project_dir=root,
        source_materialization=materialization,
    )


# A / B / K -------------------------------------------------------------------


# C / D -----------------------------------------------------------------------


# E ---------------------------------------------------------------------------


# F ---------------------------------------------------------------------------


# G ---------------------------------------------------------------------------


# H ---------------------------------------------------------------------------


# I / J -----------------------------------------------------------------------


# N: Execution source fencing ---------------------------------------------------

NOTES = "notes.txt"


def _append_loop(db, tmp_path, steps_ops):
    from app.models import TaskCheckpoint
    from app.tests.phase33c4_test_helpers import executor_test_authority
    from app.tests.test_post33_exec2_structured_orchestrator_consumption import (
        DirectRuntimeStub,
        _make_loop_context,
        _persist_authority,
        _step,
    )

    first = _step(description="Append step 1", ops=steps_ops[0], expected_files=[NOTES])
    runtime = DirectRuntimeStub({"status": "completed", "output": "not called"})
    ctx, _, workspace = _make_loop_context(db, tmp_path, step=first, runtime=runtime)
    plan = [
        dict(first, step_number=index + 1, description=f"Append step {index + 1}")
        | {"ops": ops}
        for index, ops in enumerate(steps_ops)
    ]
    ctx.orchestration_state.plan = plan
    ctx.orchestration_state.reasoning_artifact["planned_actions"] = [
        step["description"] for step in plan
    ]
    (workspace / NOTES).write_text("baseline\n", encoding="utf-8")
    # The accepted authority observes the file as it is at acceptance.
    db.query(TaskCheckpoint).delete()
    _persist_authority(
        db,
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        authority=executor_test_authority(
            workspace, [op for ops in steps_ops for op in ops], plan=plan
        ),
    )
    return ctx, runtime, workspace


def _run_production_loop(ctx):
    from app.services.orchestration.phases.execution_loop import execute_step_loop

    return execute_step_loop(
        ctx=ctx,
        extract_structured_text=lambda value: str(value),
        normalize_step=lambda raw_step, project_dir, logger_obj, step_number: dict(
            raw_step
        ),
        normalize_plan_with_live_logging=lambda *args, **kwargs: [],
        workspace_violation_error_cls=RuntimeError,
        write_project_state_snapshot_fn=lambda *args, **kwargs: None,
        record_live_log_fn=lambda *args, **kwargs: None,
    )


def _notes_append(text: str) -> list[dict]:
    return [{"op": "append_file", "path": NOTES, "content": text}]


def test_first_mutation_of_a_target_that_drifted_after_acceptance_is_refused(
    db_session, tmp_path
):
    ctx, runtime, workspace = _append_loop(db_session, tmp_path, [_notes_append("a\n")])
    with (workspace / NOTES).open("a", encoding="utf-8") as handle:
        handle.write("external drift\n")

    result = _run_production_loop(ctx)

    assert result["status"] == "failed"
    assert result["reason"] == "execution_authority_admission_failed"
    assert result["authority_error"]["code"] == "execution_baseline_drift"
    assert (workspace / NOTES).read_text() == "baseline\nexternal drift\n"
    assert runtime.calls == []


def test_sequential_authorized_appends_to_one_file_execute(db_session, tmp_path):
    ctx, runtime, workspace = _append_loop(
        db_session, tmp_path, [_notes_append("a\n"), _notes_append("b\n")]
    )

    assert _run_production_loop(ctx) == {"status": "completed"}
    assert (workspace / NOTES).read_text() == "baseline\na\nb\n"
    assert runtime.calls == []


def test_a_continuation_after_an_executed_step_is_not_compared(db_session, tmp_path):
    # A continuation in a reused workspace carries the earlier step's bytes;
    # only a fresh attempt (no executed step) is compared with acceptance.
    ctx, _, workspace = _append_loop(
        db_session, tmp_path, [_notes_append("a\n"), _notes_append("b\n")]
    )
    with (workspace / NOTES).open("a", encoding="utf-8") as handle:
        handle.write("a\n")
    ctx.orchestration_state.current_step_index = 1

    assert _run_production_loop(ctx) == {"status": "completed"}
    assert (workspace / NOTES).read_text() == "baseline\na\nb\n"


def test_baseline_fence_compares_only_existing_mutable_grants(tmp_path):
    import pytest

    from app.services.orchestration.validation.path_authority import (
        PathGrantError,
        require_unchanged_mutation_baselines,
    )
    from app.tests.phase33c4_test_helpers import executor_test_authority

    root = tmp_path.resolve()
    (root / NOTES).write_text("baseline\n", encoding="utf-8")
    authority = executor_test_authority(
        root,
        _notes_append("a\n")
        + [{"op": "write_file", "path": "created.txt", "content": "x\n"}],
    )
    require_unchanged_mutation_baselines(authority, root)

    (root / "created.txt").write_text("unrelated\n", encoding="utf-8")
    require_unchanged_mutation_baselines(authority, root)

    (root / NOTES).write_text("baseline\nchanged\n", encoding="utf-8")
    with pytest.raises(PathGrantError) as drift:
        require_unchanged_mutation_baselines(authority, root)
    assert drift.value.code == "execution_baseline_drift"

    (root / NOTES).unlink()
    with pytest.raises(PathGrantError):
        require_unchanged_mutation_baselines(authority, root)
