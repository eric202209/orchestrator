"""P47-CORE-25 — baseline-aware Python contract findings for existing-file appends.

The undefined test-name and decorator-root rules scan the file an append
produces.  Findings already present in the version-fenced pre-Plan file are
the baseline's; an occurrence on an appended line is always the Plan's, even
when the baseline has the same name.  Without fenced baseline evidence, or
after another operation changed the path, the rules keep their unattributed
whole-file scan.

Provider-free: production functions over isolated temporary workspaces.  The
historical more-itertools replay lives in the CORE-25 evidence probe; the
baseline here reproduces the same detector limitation (nested-scope names).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.services.orchestration.phases.post_plan_source_grounding import (
    ground_post_plan_source_materialization,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_path_authority_from_verdict,
    accepted_plan_identity,
)
from app.services.orchestration.validation.path_authority import GrantClass, declare
from app.services.orchestration.validation.rules.contract_python import (
    _introduced_python_occurrences,
    _plan_writes_obvious_undefined_python_decorators,
    _plan_writes_obvious_undefined_python_test_names,
    _undefined_python_test_name_occurrences,
)
from app.services.orchestration.validation.validator import ValidatorService

IMPL = "pkg/core.py"
TEST = "tests/test_core.py"
TASK = "Add a focused regression test for the add helper in pkg/core.py."

# The detector does not bind lambda parameters or names defined in a nested
# scope, so this valid baseline already yields undefined-name findings (``x``,
# ``helper``) and an undefined decorator root (``wrap``).
BASELINE_FALSE_POSITIVES = """
def test_lambda_parameter():
    assert list(map(lambda x: x + 1, [1])) == [2]


def test_nested_decorator():
    def wrap(func):
        return func

    @wrap
    def helper():
        return add(1, 1)

    assert helper() == 2
"""
VALID = "\n\ndef test_added_case():\n    assert add(2, 3) == 5\n"


def _test_source(cases: int) -> str:
    return (
        "from pkg.core import add\n"
        + BASELINE_FALSE_POSITIVES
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


def _rules(plan, root, materialization):
    return (
        _plan_writes_obvious_undefined_python_test_names(plan, root, materialization),
        _plan_writes_obvious_undefined_python_decorators(plan, root, materialization),
    )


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


def test_baseline_findings_are_not_attributed_to_a_valid_large_file_append(
    tmp_path,
):
    root = _workspace(tmp_path, cases=1500)
    original = (root / TEST).read_bytes()
    plan = _plan([_append(VALID)])
    materialization = _materialization(root, plan)
    assert materialization.file_map()[TEST].truncated

    # The unchanged baseline carries the findings; the unattributed scan
    # (no fenced baseline) still reports them.
    assert _rules(plan, root, None) == ([TEST], [TEST])
    assert _rules(plan, root, materialization) == ([], [])

    outcome = _validate(plan, root, materialization)
    assert outcome.verdict.status == "accepted", outcome.verdict.reasons
    authority = accepted_path_authority_from_verdict(outcome.verdict)
    grant = authority.grant_for(declare(TEST))
    assert grant.grant_class is GrantClass.EXISTING_MUTABLE
    assert grant.baseline_content_hash == hashlib.sha256(original).hexdigest()
    assert authority.accepted_plan_identity == accepted_plan_identity(plan)
    assert (root / TEST).read_bytes() == original


# C / D -----------------------------------------------------------------------


def test_introduced_undefined_name_is_still_rejected(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan(
        [_append("\n\ndef test_new():\n    assert add(missing_helper(), 1) == 2\n")]
    )
    materialization = _materialization(root, plan)

    assert _rules(plan, root, materialization) == ([TEST], [])
    outcome = _validate(plan, root, materialization)
    assert outcome.verdict.status != "accepted"
    assert outcome.verdict.details["undefined_python_test_name_materializations"] == [
        TEST
    ]


def test_new_occurrence_of_a_baseline_undefined_name_is_detected(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan([_append("\n\ndef test_new():\n    assert add(x, 1) == 2\n")])
    materialization = _materialization(root, plan)

    assert _rules(plan, root, materialization) == ([TEST], [])


def test_appended_line_inside_a_baseline_function_is_not_concealed(tmp_path):
    # The integrity scan names ``helper`` once per test function, at its first
    # (baseline) use; the appended use in the same function must still count.
    root = _workspace(tmp_path, cases=0)
    plan = _plan([_append("    assert helper() + helper() == 4\n")])
    materialization = _materialization(root, plan)

    assert _rules(plan, root, materialization)[0] == [TEST]


# E ---------------------------------------------------------------------------


def test_introduced_decorator_roots_are_rejected_including_baseline_names(
    tmp_path,
):
    root = _workspace(tmp_path)
    for root_name in ("missing_marker", "wrap"):
        plan = _plan(
            [
                _append(
                    f"\n\n@{root_name}\ndef test_decorated():\n"
                    "    assert add(1, 1) == 2\n"
                )
            ]
        )
        materialization = _materialization(root, plan)
        assert _rules(plan, root, materialization)[1] == [TEST], root_name


# F ---------------------------------------------------------------------------


def test_unchanged_line_that_becomes_invalid_is_reported():
    # An append only adds module bindings, so these detectors cannot turn an
    # unchanged line invalid; the shared attribution still reports it when a
    # change does (here a removed import), instead of trusting the line.
    baseline = "from pkg.core import add\n\ndef test_a():\n    assert add(1, 1) == 2\n"
    candidate = "\n\ndef test_a():\n    assert add(1, 1) == 2\n"
    introduced = _introduced_python_occurrences(
        baseline, candidate, _undefined_python_test_name_occurrences(TEST)
    )
    assert introduced == [("add", 4)]


# G ---------------------------------------------------------------------------


def test_new_files_and_complete_replacements_keep_the_whole_file_scan(tmp_path):
    root = _workspace(tmp_path)
    new_file = _plan(
        [
            {
                "op": "write_file",
                "path": "tests/test_new.py",
                "content": "def test_new():\n    assert missing_helper() == 1\n",
            }
        ]
    )
    assert _rules(new_file, root, None)[0] == ["tests/test_new.py"]

    replacement = _plan(
        [{"op": "write_file", "path": TEST, "content": _test_source(1) + VALID}]
    )
    materialization = materialize_planner_source_context(
        root,
        task_description=TASK,
        planner_contract=None,
        expected_paths=[IMPL, TEST],
        supporting_paths=(),
    )
    assert _rules(replacement, root, materialization) == ([TEST], [TEST])


# H ---------------------------------------------------------------------------


def test_sequential_appends_are_judged_in_plan_order(tmp_path):
    root = _workspace(tmp_path)
    second = VALID.replace("test_added_case", "test_added_case_2")
    valid = _plan([_append(VALID)], [_append(second)])
    materialization = _materialization(root, valid)
    assert _rules(valid, root, materialization) == ([], [])
    assert _validate(valid, root, materialization).verdict.status == "accepted"

    # Step 1's test needs a helper only step 2 defines: the state step 1
    # verifies is invalid, so the use is reported.
    early_use = _plan(
        [_append("\n\ndef test_uses_later():\n    assert later() == 1\n")],
        [_append("\n\ndef later():\n    return 1\n")],
    )
    materialization = _materialization(root, early_use)
    assert _rules(early_use, root, materialization)[0] == [TEST]

    # Defined first, used later: valid in every intermediate state.
    ordered = _plan(
        [_append("\n\ndef later():\n    return 1\n")],
        [_append("\n\ndef test_uses_later():\n    assert later() == 1\n")],
    )
    materialization = _materialization(root, ordered)
    assert _rules(ordered, root, materialization) == ([], [])


def test_append_after_another_operation_on_the_path_keeps_the_whole_file_scan(
    tmp_path,
):
    root = _workspace(tmp_path)
    mixed = _plan(
        [
            {
                "op": "replace_in_file",
                "path": TEST,
                "old": "def test_case_0():",
                "new": "def test_case_zero():",
            }
        ],
        [_append(VALID)],
    )
    materialization = materialize_planner_source_context(
        root,
        task_description=TASK,
        planner_contract=None,
        expected_paths=[IMPL, TEST],
        supporting_paths=(),
    )
    assert _rules(mixed, root, materialization) == ([TEST], [TEST])


# I / J -----------------------------------------------------------------------


def test_stale_or_missing_baseline_keeps_the_whole_file_scan(tmp_path):
    root = _workspace(tmp_path)
    plan = _plan([_append(VALID)])
    materialization = _materialization(root, plan)
    assert _rules(plan, root, materialization) == ([], [])

    with (root / TEST).open("a", encoding="utf-8") as handle:
        handle.write("\n# drift after Planning\n")
    assert _rules(plan, root, materialization) == ([TEST], [TEST])
    assert _rules(plan, root, None) == ([TEST], [TEST])


def test_a_baseline_already_containing_the_append_does_not_hide_it(tmp_path):
    # A re-validation over a workspace where the same append already ran (a
    # reused workspace) must still attribute the re-appended text to the Plan.
    root = _workspace(tmp_path)
    content = "\n\ndef test_new():\n    assert missing_helper() == 1\n"
    with (root / TEST).open("a", encoding="utf-8") as handle:
        handle.write(content)
    plan = _plan([_append(content)])
    materialization = _materialization(root, plan)

    assert _rules(plan, root, materialization)[0] == [TEST]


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
