"""P51-CORE-53: one way to correct a rejected Plan, and it keeps what was right.

The flow cases run the real Planning phase (Discovery reader, materializer,
Validator, correction, terminal failure); only the provider answers are given.
"""

from __future__ import annotations

import copy
import json

import pytest

from app.services.orchestration.phases.planning_support import MAX_PLANNING_RETRIES
from app.services.orchestration.planning.plan_correction import (
    PlanCorrectionError,
    dropped_change_paths,
    leading_steps,
    merge_plan_correction,
    replace_mismatch_reasons,
)
from app.services.orchestration.validation.parsing import parse_planning_json_document
from app.services.orchestration.validation.validator import ValidatorService
from app.tests import test_p43_product02_requested_test_repair_path as flow
from app.tests.test_p43_product02_requested_test_repair_path import (
    FINDING,
    NEW_TEST,
    V17W_TASK,
    _plan_with_new_test_file,
    _source_only_plan,
)

SERVICE = "inventory/service.py"


def _plan() -> list[dict]:
    return _plan_with_new_test_file()


def _run(tmp_path, monkeypatch, initial, *answers):
    given = list(answers)
    return flow._run(
        tmp_path, monkeypatch, V17W_TASK, initial, lambda number: given[number - 1]
    )


# --- The flow -------------------------------------------------------------


def test_one_wrong_step_is_corrected_and_the_others_stay_byte_identical(
    tmp_path, monkeypatch
):
    plan = _plan()
    right = copy.deepcopy(plan[1]["ops"])
    plan[1]["ops"][0]["old"] = "        return self._stock[sku]\n"

    _, ctx, calls, result = _run(
        tmp_path, monkeypatch, plan, [{"step_number": 2, "ops": right}]
    )

    assert result == {"status": "completed"}, calls.terminal
    assert len(calls.repair_prompts) == 1
    accepted = ctx.orchestration_state.plan
    assert [step["ops"] for step in accepted if step.get("ops")] == [
        step["ops"] for step in _plan() if step.get("ops")
    ]


def test_a_correction_that_moves_on_to_the_next_problem_may_be_followed_by_one_more(
    tmp_path, monkeypatch
):
    plan = _plan()
    first, second = (copy.deepcopy(plan[number]["ops"]) for number in (0, 1))
    plan[0]["ops"][0]["old"] = "    amount: int = 0\n"
    plan[1]["ops"][0]["old"] = "        return self._stock[sku]\n"

    _, _, calls, result = _run(
        tmp_path,
        monkeypatch,
        plan,
        [{"step_number": 1, "ops": first}],
        [{"step_number": 2, "ops": second}],
    )

    assert result == {"status": "completed"}, calls.terminal
    assert len(calls.repair_prompts) == 2
    assert "Step 1, operation 1" not in calls.repair_prompts[1].split("## PROBLEMS")[1]


def test_the_same_problem_again_ends_planning_without_another_request(
    tmp_path, monkeypatch
):
    plan = _source_only_plan()
    root, _, calls, result = _run(
        tmp_path, monkeypatch, plan, [{"step_number": 3, "description": "Run tests"}]
    )

    assert result["status"] == "failed"
    assert len(calls.repair_prompts) == 1
    assert FINDING in calls.terminal[0]["failure_reason"]
    assert "reserved_stock" not in (root / "inventory/models.py").read_text()


def test_no_plan_gets_more_than_two_corrections(tmp_path, monkeypatch):
    answers = [
        [{"step_number": 2, "ops": [{**_plan()[1]["ops"][0], "old": f"nothing {i}"}]}]
        for i in range(MAX_PLANNING_RETRIES + 2)
    ]
    _, _, calls, result = _run(tmp_path, monkeypatch, _source_only_plan(), *answers)

    assert result["status"] == "failed"
    assert len(calls.repair_prompts) <= 2


def test_a_correction_may_not_give_up_a_change_to_get_accepted(tmp_path, monkeypatch):
    added = {**_plan()[2], "step_number": 4}
    answer = [{"step_number": 2, "remove": True}, added]
    _, _, calls, result = _run(
        tmp_path, monkeypatch, _source_only_plan(), answer, answer
    )

    assert result["status"] == "failed"
    assert "gave up changes" in calls.repair_prompts[1]
    assert SERVICE in calls.terminal[-1]["failure_reason"]
    assert not any(verdict.accepted for verdict in calls.verdicts)


def test_a_correction_cannot_reach_a_protected_test(tmp_path, monkeypatch):
    protected = "tests/test_inventory_acceptance.py"
    added = {
        "step_number": 3,
        "expected_files": [protected],
        "ops": [{"op": "write_file", "path": protected, "content": "assert True\n"}],
    }
    root, _, _, result = _run(
        tmp_path, monkeypatch, _source_only_plan(), [added], [added]
    )

    assert result["status"] == "failed"
    assert "assert True" not in (root / protected).read_text(encoding="utf-8")


def test_the_steps_before_a_broken_end_are_not_written_again(tmp_path, monkeypatch):
    plan = _plan()
    broken = json.dumps(plan[:2])[:-1] + ', {"step_number": 3, "ops": [{"op": wri'
    missing = [{**step, "step_number": step["step_number"]} for step in plan[2:]]

    _, ctx, calls, result = _run(tmp_path, monkeypatch, broken, missing)

    assert result == {"status": "completed"}, calls.terminal
    assert "could not be read after step 2" in calls.repair_prompts[0]
    assert ctx.orchestration_state.plan[0]["ops"] == plan[0]["ops"]
    assert flow._plan_paths(ctx.orchestration_state.plan)[-1] == (
        "write_file",
        NEW_TEST,
    )


def test_an_unusable_answer_is_kept_as_evidence(tmp_path, monkeypatch):
    from app.services.orchestration.types import OrchestrationRunContext

    control = tmp_path / "control-state"
    monkeypatch.setattr(
        OrchestrationRunContext, "control_state_location", property(lambda _: control)
    )
    _, _, calls, result = _run(
        tmp_path, monkeypatch, _source_only_plan(), "I cannot do that.", "Sorry."
    )

    assert result["reason"] == "repair_output_contract_violation"
    (artifact,) = control.rglob("*_failed.json")
    kept = json.loads(artifact.read_text(encoding="utf-8"))
    assert kept["repair_prompt"] == calls.repair_prompts[-1]
    assert kept["repaired_plan_raw"] == "Sorry."


# --- Merging --------------------------------------------------------------


def test_kept_operations_are_copied_and_replaced_ones_change():
    plan = [{"ops": [{"op": "a", "new": "1"}, {"op": "b", "new": "2"}], "x": 1}]
    merged, changed = merge_plan_correction(
        plan, [{"step_number": 1, "ops": [{"keep": 1}, {"n": 2, "op": "c"}]}]
    )
    assert merged == [
        {"step_number": 1, "x": 1, "ops": [{"op": "a", "new": "1"}, {"op": "c"}]}
    ]
    assert changed == [1]


@pytest.mark.parametrize(
    "answer",
    [
        [],
        ["text"],
        [{"step_number": 1, "ops": [{"keep": 3}]}],
        [{"step_number": 1, "ops": [{"keep": True}]}],
        [{"step_number": 0}],
        [{"step_number": 7, "remove": True}],
        [{"step_number": 1}, {"step_number": 1}],
        [{"ops": [{"keep": 1}]}],
    ],
)
def test_an_ambiguous_correction_changes_nothing(answer):
    plan = [{"ops": [{"op": "a"}]}]
    with pytest.raises(PlanCorrectionError):
        merge_plan_correction(plan, answer)
    assert plan == [{"ops": [{"op": "a"}]}]


def test_dropped_paths_are_the_ones_no_reason_named(tmp_path):
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text("", encoding="utf-8")
    (tmp_path / "read.py").write_text("", encoding="utf-8")
    before = [
        {"ops": [{"op": "write_file", "path": f"{n}.py"} for n in ("a", "b", "new")]},
        {"ops": [{"op": "read_file", "path": "read.py"}]},
    ]
    assert dropped_change_paths(
        before, [{"ops": []}], project_dir=tmp_path, reasons=["b.py may not change"]
    ) == ["a.py"]
    # The fix belongs into another source file: moved, not given up.
    moved = [{"ops": [{"op": "write_file", "path": "read.py"}]}]
    assert dropped_change_paths(before, moved, project_dir=tmp_path, reasons=[]) == []


# --- Reading answers ------------------------------------------------------


STEP = (
    '{"description": "d", "ops": [{"op": "append_file", "path": "a", "content": "}]"}'
)


@pytest.mark.parametrize(
    "answer",
    [
        # The step is closed before its last keys.
        f'[{STEP}]}}, "expected_files": ["a"]}}]',
        # The step is closed before its next operation.
        f'[{STEP}]}}, {{"op": "write_file", "path": "b", "content": ""}}],'
        ' "expected_files": ["a", "b"]}]',
    ],
)
def test_a_step_that_was_closed_too_early_is_read_whole(answer):
    with pytest.raises(json.JSONDecodeError):
        json.loads(answer)
    read = parse_planning_json_document(answer)
    assert read.success and read.failure_category == "early_step_end"
    assert len(read.parsed) == 1
    assert read.parsed[0]["expected_files"][0] == "a"
    assert read.parsed[0]["ops"][0]["content"] == "}]"


@pytest.mark.parametrize("answer", [f"[{STEP}", f"[{STEP}]}}, nonsense", '[{"a": }]'])
def test_other_broken_answers_are_still_unreadable(answer):
    assert not parse_planning_json_document(answer).success


def test_leading_steps_stop_at_the_first_thing_that_is_no_step():
    steps, rest = leading_steps('```json\n[{"ops": []}, {"op": "x"}, {"ops": []}]')
    assert steps == [{"ops": []}]
    assert rest.startswith('{"op": "x"}')
    assert leading_steps("no plan")[0] == []


# --- What the model is told about a wrong ``old`` ---------------------------


SOURCE = (
    "def total(items):\n"
    "    result = 0\n"
    "    for item in items:\n"
    "        result += item.price * item.count\n"
    "    return result\n"
)


def _mismatch(tmp_path, old: str) -> list[str]:
    (tmp_path / "shop.py").write_text(SOURCE, encoding="utf-8")
    operation = {"op": "replace_in_file", "path": "shop.py", "old": old, "new": "x"}
    return replace_mismatch_reasons([{"ops": [operation]}], tmp_path)


def test_an_exact_old_is_no_problem(tmp_path):
    assert _mismatch(tmp_path, "    result = 0\n") == []


def test_wrong_indentation_is_answered_with_the_exact_string(tmp_path):
    (reason,) = _mismatch(
        tmp_path, "for item in items:\n    result += item.price * item.count\n"
    )
    assert "only in its indentation" in reason
    given = json.loads(reason[reason.index(': "') + 2 :])
    assert SOURCE.count(given) == 1


def test_a_miscopied_line_is_named(tmp_path):
    (reason,) = _mismatch(tmp_path, SOURCE.replace("item.count", "item.amount"))
    assert "result += item.price * item.count" in reason
    assert "Step 1, operation 1" in reason


def test_an_old_that_occurs_twice_asks_for_more_lines(tmp_path):
    (reason,) = _mismatch(tmp_path, "result")
    assert "occurs" in reason and "times" in reason


# --- Names nothing defines --------------------------------------------------


def _names(tmp_path, *operations) -> tuple[list, list]:
    """Names the Plan removed while they are used, and other unresolved ones."""

    (tmp_path / "shop.py").write_text(
        "from decimal import Decimal\n\n\n" + SOURCE + "\nTAX = Decimal(1)\n",
        encoding="utf-8",
    )
    _, removed, unresolved = ValidatorService._plan_python_result_issues(
        [{"ops": list(operations)}], tmp_path
    )
    return removed, unresolved


def test_a_removed_import_that_is_still_used_is_the_plans_mistake(tmp_path):
    drop = {
        "op": "replace_in_file",
        "path": "shop.py",
        "old": "from decimal import Decimal\n",
        "new": "",
    }
    stop_using = {
        "op": "replace_in_file",
        "path": "shop.py",
        "old": "Decimal(1)",
        "new": "1",
    }
    lost = [{"path": "shop.py", "names": ["Decimal"]}]
    assert _names(tmp_path, drop) == (lost, [])
    assert _names(tmp_path, drop, stop_using) == ([], [])


def test_a_name_that_is_only_not_visible_is_an_observation(tmp_path):
    """Python can bind it at run time; the tests of the change tell."""

    use = {"op": "append_file", "path": "shop.py", "content": "\nX = _(1)\n"}
    assert _names(tmp_path, use) == ([], [{"path": "shop.py", "names": ["_"]}])
    use["content"] = "\nX = injected(1)\n"
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Use the injected name",
                "commands": [],
                "ops": [use],
                "verification": "python -m pytest -q tests",
                "expected_files": ["shop.py"],
            }
        ],
        output_text="[]",
        task_prompt="Add X to shop.py",
        execution_profile="implementation",
        project_dir=tmp_path,
    )
    verdict = getattr(verdict, "verdict", verdict)
    assert "undefined_python_names" not in verdict.details
    assert any("injected" in item for item in verdict.details["observations"])
    assert not any("injected" in reason for reason in verdict.reasons)


def test_a_name_the_file_already_used_undefined_is_not_the_plans_fault(tmp_path):
    (tmp_path / "shop.py").write_text(SOURCE + "\nprint(injected)\n", encoding="utf-8")
    change = {"op": "append_file", "path": "shop.py", "content": "\nX = injected\n"}
    result = ValidatorService._plan_python_result_issues([{"ops": [change]}], tmp_path)
    assert result == ([], [], [])


def test_only_the_finished_file_has_to_compile(tmp_path):
    (tmp_path / "a.py").write_text("x = compute(1)\n", encoding="utf-8")
    ops = [
        {"op": "replace_in_file", "path": "a.py", "old": "compute(1)", "new": "((1)"},
        {"op": "replace_in_file", "path": "a.py", "old": "((1)", "new": "((1))"},
    ]
    issues = ValidatorService._plan_python_result_issues
    assert issues([{"ops": ops}], tmp_path) == ([], [], [])
    broken, _, _ = issues([{"ops": ops[:1]}], tmp_path)
    assert broken[0]["lines"] == "x = ((1)"
